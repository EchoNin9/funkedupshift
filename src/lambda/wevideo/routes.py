"""
API Gateway HTTP API (payload 2.0) dispatch for the WeVideo module.
Lambda entrypoint: wevideo.routes.handler (infra/wevideo.tf).

Every route except GET /wevideo/status requires membership in one of the
Cognito groups user/manager/admin (read from the JWT `cognito:groups` claim;
a signed-in account with none of them -- the frontend's "guest" role -- gets
403). Every record is stored in the caller's own DynamoDB partition
(USER#<sub>, see storage.py), so another user's project/media/render id
simply 404s.

NOTE: every literal `method == ... and path == ...` dispatch below must have a
matching aws_apigatewayv2_route in infra/wevideo.tf (tests/test_route_coverage.py).
The {id}/{jobId} routes are dispatched by path-splitting.
"""
import json
import logging
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from common.response import jsonResponse
except ImportError:  # pragma: no cover - mirrors lipsync/routes.py
    def jsonResponse(body, statusCode=200):
        return {
            "statusCode": statusCode,
            "headers": {"Content-Type": "application/json", "Access-Control-Allow-Origin": "*"},
            "body": json.dumps(body) if not isinstance(body, str) else body,
        }

from wevideo import client as wclient
from wevideo import media, secrets, storage, timeline

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

NOT_CONFIGURED = {"error": "WeVideo is not configured"}
MEMBER_GROUPS = {"user", "manager", "admin"}

# Per-user upload caps, enforced when an upload URL is issued. Pending
# (not yet completed) uploads count at their declared size.
MAX_MEDIA_ITEMS_PER_USER = 200
MAX_MEDIA_BYTES_PER_USER = 20 * 1024 ** 3  # 20 GiB
# Matches the S3 lifecycle rule in infra/wevideo.tf that expires objects still
# tagged wevideo-state=pending after 2 days; such records no longer have bytes.
STALE_PENDING_AFTER = timedelta(days=2)


def _pruneStalePending(sub, items):
    """Drop (and delete) pending media records whose upload was abandoned long
    enough ago that S3 has expired the object, so they stop counting against
    the caller's quota."""
    cutoff = (datetime.now(timezone.utc) - STALE_PENDING_AFTER).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    kept = []
    for m in items:
        if m.get("status") == "pending" and (m.get("createdAt") or "") < cutoff:
            # Delete the object too: if /complete re-tagged it but then failed to
            # save the record, the lifecycle rule would never expire it.
            if m.get("s3Key"):
                media.deleteObject(m["s3Key"])
            storage.deleteMedia(sub, m["mediaId"])
            continue
        kept.append(m)
    return kept

MAX_TITLE_LEN = 200
MAX_CLIPS = 200
MIN_CLIP_MS = 100
MAX_CLIP_MS = 60 * 60 * 1000
MAX_PROJECTS = 500
DEFAULT_RESOLUTION = "480p"
DEFAULT_FPS = 25
DEFAULT_CRF = 20
RESOLUTION_PRESETS = ("240p", "360p", "480p", "720p", "1080p", "2160p")
COPY_CLAIM_STALE_MIN = 10

STATUS_PROCESSING = "PROCESSING"
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"
STATUS_NOT_FOUND = "NOT_FOUND"
TERMINAL = {STATUS_COMPLETED, STATUS_FAILED, STATUS_NOT_FOUND}

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_MEDIA_REF_RE = re.compile(r"media://([A-Za-z0-9_-]{1,64})")


# --- auth / helpers ---------------------------------------------------------------


def _getClaims(event):
    return event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims") or {}


def _parseGroups(rawGroups):
    """cognito:groups arrives as a list, a JSON string, or Cognito's
    '[a b]' stringification. Copied from lipsync/routes.py (zip isolation)."""
    if isinstance(rawGroups, list):
        return [str(g) for g in rawGroups]
    if not isinstance(rawGroups, str) or not rawGroups.strip():
        return []
    raw = rawGroups.strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(g) for g in parsed]
        return [str(parsed)]
    except (ValueError, TypeError):
        pass
    stripped = raw.strip("[]")
    if not stripped:
        return []
    parts = stripped.split(",") if "," in stripped else stripped.split()
    return [p.strip().strip("\"'") for p in parts if p.strip().strip("\"'")]


def _isMember(claims):
    return bool(MEMBER_GROUPS.intersection(_parseGroups((claims or {}).get("cognito:groups"))))


def _jsonBody(event):
    body = event.get("body")
    if not body:
        return {}
    if event.get("isBase64Encoded"):
        import base64
        try:
            body = base64.b64decode(body).decode("utf-8")
        except Exception:
            return None
    if isinstance(body, str):
        try:
            parsed = json.loads(body)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return body if isinstance(body, dict) else None


def _bad(msg, status=400):
    return jsonResponse({"error": msg}, status)


def _notFound():
    return jsonResponse({"error": "not found"}, 404)


def _client():
    """Returns a WeVideoClient, or raises SecretNotFoundError."""
    secret, apiKey = secrets.getCredentials()
    return wclient.WeVideoClient(secret, apiKey)


def _wevideoError(e):
    # Never pass WeVideo's raw status through as ours: a WeVideo 401 means
    # OUR credentials are wrong, not the caller's.
    logger.warning("WeVideo call failed: status=%s", e.status)
    return jsonResponse({"error": f"WeVideo request failed: {e.message}", "wevideoStatus": e.status}, 502)


def _validId(v):
    return isinstance(v, str) and bool(_ID_RE.match(v))


# --- status -----------------------------------------------------------------------


def getStatus(event, claims):
    try:
        _, apiKey = secrets.getCredentials()
    except secrets.SecretNotFoundError:
        return jsonResponse({"configured": False, "authMode": None})
    except Exception:
        logger.exception("reading WeVideo credentials failed")
        return jsonResponse({"configured": False, "authMode": None})
    return jsonResponse({"configured": True, "authMode": secrets.authModeFor(apiKey)})


# --- media ------------------------------------------------------------------------


def _publicMedia(m):
    return {k: m.get(k) for k in ("mediaId", "filename", "contentType", "kind", "size", "status", "createdAt")}


def createUploadUrl(event, claims):
    body = _jsonBody(event)
    if body is None:
        return _bad("invalid JSON body")
    filename = body.get("filename")
    ct = media.normalizeContentType(body.get("contentType"))
    size = body.get("size")
    if not isinstance(filename, str) or not filename.strip():
        return _bad("filename is required")
    err = media.contentTypeError(ct)
    if err:
        return _bad(err)
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        return _bad("size must be a positive integer (bytes)")
    if size > media.MAX_UPLOAD_BYTES:
        return _bad(f"File too large (max {media.MAX_UPLOAD_BYTES // (1024 ** 3)} GiB)")

    sub = claims["sub"]
    existing = _pruneStalePending(sub, storage.listMedia(sub))
    if len(existing) >= MAX_MEDIA_ITEMS_PER_USER:
        return _bad(f"Media library is full ({MAX_MEDIA_ITEMS_PER_USER} items); delete something first", 409)
    usedBytes = sum(int(m.get("size") or 0) for m in existing)
    if usedBytes + size > MAX_MEDIA_BYTES_PER_USER:
        return _bad(f"Storage quota exceeded ({MAX_MEDIA_BYTES_PER_USER // 1024 ** 3} GiB per user); delete something first", 409)

    mediaId = uuid.uuid4().hex
    key = media.uploadKey(sub, mediaId, filename)
    item = {
        "mediaId": mediaId, "s3Key": key, "filename": media.sanitizeFilename(filename),
        "contentType": ct, "kind": media.kindFor(ct), "size": size, "status": "pending",
        "createdAt": storage.nowIso(),
    }
    storage.createMedia(sub, item)
    url = media.presignPut(key, ct)
    return jsonResponse({"mediaId": mediaId, "uploadUrl": url, "method": "PUT",
                         "headers": {"Content-Type": ct, media.TAGGING_HEADER: media.PENDING_TAGGING,
                                     "If-None-Match": "*"},
                         "expiresIn": media.UPLOAD_URL_EXPIRES_IN}, 201)


def completeUpload(event, claims, mediaId):
    sub = claims["sub"]
    m = storage.getMedia(sub, mediaId) if _validId(mediaId) else None
    if not m:
        return _notFound()
    if m.get("status") == "ready":
        return jsonResponse(_publicMedia(m))
    head = media.headObject(m["s3Key"])
    if head is None:
        return _bad("Upload not found -- PUT the file to uploadUrl first", 409)
    declared = int(m.get("size") or 0)
    if head["size"] <= 0 or head["size"] > declared or head["size"] > media.MAX_UPLOAD_BYTES:
        # Presigned PUTs can't enforce a size, so this is where an upload
        # larger than what was declared (and counted against the quota) dies.
        media.deleteObject(m["s3Key"])
        storage.deleteMedia(sub, mediaId)
        return _bad("Uploaded file is empty or larger than the declared size")
    if head["contentType"] != m["contentType"]:
        # The presigned PUT pins Content-Type, so a mismatch means tampering.
        media.deleteObject(m["s3Key"])
        storage.deleteMedia(sub, mediaId)
        return _bad("Uploaded content type does not match the declared type")
    # Drop the pending tag so the 2-day lifecycle expiry no longer applies.
    media.markComplete(m["s3Key"])
    m = {**m, "status": "ready", "size": head["size"], "completedAt": storage.nowIso()}
    storage.putMedia(sub, m)
    return jsonResponse(_publicMedia(m))


def listMedia(event, claims):
    items = sorted(storage.listMedia(claims["sub"]), key=lambda m: m.get("createdAt", ""), reverse=True)
    out = []
    for m in items:
        pub = _publicMedia(m)
        if m.get("status") == "ready":
            pub["previewUrl"] = media.presignGet(m["s3Key"])
        out.append(pub)
    return jsonResponse({"media": out})


def deleteMediaRoute(event, claims, mediaId):
    sub = claims["sub"]
    m = storage.getMedia(sub, mediaId) if _validId(mediaId) else None
    if not m:
        return _notFound()
    media.deleteObject(m.get("s3Key"))
    storage.deleteMedia(sub, mediaId)
    return jsonResponse({"deleted": True, "mediaId": mediaId})


# --- projects ---------------------------------------------------------------------


def _validateResolution(v):
    if v in (None, ""):
        return DEFAULT_RESOLUTION, None
    if not isinstance(v, str):
        return None, "resolution must be a string"
    v = v.strip()
    if v in RESOLUTION_PRESETS:
        return v, None
    m = re.match(r"^(\d{3,4})x(\d{3,4})$", v)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        if 200 <= w <= 4000 and 200 <= h <= 4000 and w % 2 == 0 and h % 2 == 0:
            return v, None
    return None, "resolution must be one of 240p..2160p or WIDTHxHEIGHT (even, 200-4000)"


def _validateClips(sub, rawClips):
    """Returns (clips, error). Every clip must reference the caller's own media."""
    if rawClips is None:
        return [], None
    if not isinstance(rawClips, list):
        return None, "clips must be a list"
    if len(rawClips) > MAX_CLIPS:
        return None, f"at most {MAX_CLIPS} clips"
    mediaById = {}
    clips = []
    for i, c in enumerate(rawClips):
        if not isinstance(c, dict):
            return None, f"clip {i} must be an object"
        mediaId = c.get("mediaId")
        if not _validId(mediaId):
            return None, f"clip {i}: mediaId is required"
        if mediaId not in mediaById:
            mediaById[mediaId] = storage.getMedia(sub, mediaId)
        m = mediaById[mediaId]
        if not m:
            return None, f"clip {i}: media not found"
        d = c.get("durationMs")
        if isinstance(d, bool) or not isinstance(d, (int, float)) or d != d:
            return None, f"clip {i}: durationMs must be a number"
        d = int(d)
        if d < MIN_CLIP_MS or d > MAX_CLIP_MS:
            return None, f"clip {i}: durationMs must be between {MIN_CLIP_MS} and {MAX_CLIP_MS}"
        clips.append({"mediaId": mediaId, "durationMs": d, "kind": m.get("kind") or media.kindFor(m.get("contentType"))})
    return clips, None


def _applyProjectFields(sub, project, body, partial):
    """Validates body fields onto project (in place). Returns error or None."""
    if "title" in body or not partial:
        title = body.get("title")
        if not isinstance(title, str) or not title.strip():
            return "title is required"
        if len(title) > MAX_TITLE_LEN:
            return f"title must be at most {MAX_TITLE_LEN} characters"
        project["title"] = title.strip()
    if "clips" in body or not partial:
        clips, err = _validateClips(sub, body.get("clips"))
        if err:
            return err
        project["clips"] = clips
    if "resolution" in body or not partial:
        res, err = _validateResolution(body.get("resolution"))
        if err:
            return err
        project["resolution"] = res
    if "timelineXml" in body:
        raw = body.get("timelineXml")
        if raw in (None, ""):
            project.pop("timelineXml", None)
        else:
            try:
                project["timelineXml"] = timeline.validateRawTimelineXml(raw)
            except timeline.TimelineError as e:
                return str(e)
    return None


def listProjects(event, claims):
    items = sorted(storage.listProjects(claims["sub"]), key=lambda p: p.get("updatedAt", ""), reverse=True)
    return jsonResponse({"projects": items})


def createProjectRoute(event, claims):
    body = _jsonBody(event)
    if body is None:
        return _bad("invalid JSON body")
    sub = claims["sub"]
    if len(storage.listProjects(sub)) >= MAX_PROJECTS:
        return _bad(f"project limit reached ({MAX_PROJECTS})", 409)
    now = storage.nowIso()
    project = {"projectId": uuid.uuid4().hex, "createdAt": now, "updatedAt": now}
    err = _applyProjectFields(sub, project, body, partial=False)
    if err:
        return _bad(err)
    return jsonResponse(storage.createProject(sub, project), 201)


def getProjectRoute(event, claims, projectId):
    sub = claims["sub"]
    p = storage.getProject(sub, projectId) if _validId(projectId) else None
    if not p:
        return _notFound()
    renders = sorted(storage.listRenders(sub, projectId), key=lambda r: r.get("createdAt", ""), reverse=True)
    return jsonResponse({**p, "renders": [_publicRender(r) for r in renders]})


def updateProjectRoute(event, claims, projectId):
    sub = claims["sub"]
    p = storage.getProject(sub, projectId) if _validId(projectId) else None
    if not p:
        return _notFound()
    body = _jsonBody(event)
    if body is None:
        return _bad("invalid JSON body")
    err = _applyProjectFields(sub, p, body, partial=True)
    if err:
        return _bad(err)
    p["updatedAt"] = storage.nowIso()
    try:
        return jsonResponse(storage.putProject(sub, p))
    except storage.ConditionFailedError:
        return _notFound()


def deleteProjectRoute(event, claims, projectId):
    sub = claims["sub"]
    p = storage.getProject(sub, projectId) if _validId(projectId) else None
    if not p:
        return _notFound()
    for r in storage.listRenders(sub, projectId):
        for key in (r.get("outputKey"), r.get("thumbnailKey")):
            if key:
                try:
                    media.deleteObject(key)
                except Exception:
                    logger.warning("could not delete render object for project %s", projectId)
    storage.deleteProject(sub, projectId)
    return jsonResponse({"deleted": True, "projectId": projectId})


# --- render -----------------------------------------------------------------------


def _publicRender(r):
    out = {k: r.get(k) for k in ("jobId", "projectId", "status", "createdAt", "updatedAt",
                                  "completedAt", "resolution", "error")}
    if r.get("outputKey"):
        out["downloadUrl"] = media.presignGet(r["outputKey"], downloadName=f"{r.get('jobId')}.mp4")
    if r.get("thumbnailKey"):
        out["thumbnailUrl"] = media.presignGet(r["thumbnailKey"])
    if r.get("youtubeUrl"):
        out["youtubeUrl"] = r["youtubeUrl"]
    return out


def _readyMediaSrc(sub, mediaId, cache):
    if mediaId not in cache:
        m = storage.getMedia(sub, mediaId)
        if not m or m.get("status") != "ready":
            cache[mediaId] = None
        else:
            cache[mediaId] = media.presignGet(m["s3Key"], expiresIn=media.RENDER_SRC_EXPIRES_IN)
    return cache[mediaId]


def _buildContent(sub, project):
    """Returns (xml, error)."""
    cache = {}
    raw = project.get("timelineXml")
    if raw:
        missing = []

        def sub_ref(m):
            url = _readyMediaSrc(sub, m.group(1), cache)
            if not url:
                missing.append(m.group(1))
                return m.group(0)
            # The reference sits inside an attribute value: XML-escape it.
            return url.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")

        xml = _MEDIA_REF_RE.sub(sub_ref, raw)
        if missing:
            return None, f"timelineXml references unknown or unfinished media: {', '.join(sorted(set(missing)))}"
        return xml, None

    clips = project.get("clips") or []
    if not clips:
        return None, "Add at least one clip (or a raw timeline) before rendering"
    items = []
    for c in clips:
        src = _readyMediaSrc(sub, c["mediaId"], cache)
        if not src:
            return None, "A clip references media that is missing or not finished uploading"
        items.append({"kind": c["kind"], "src": src, "durationMs": c["durationMs"]})
    try:
        return timeline.buildTimelineXml(items), None
    except timeline.TimelineError as e:
        return None, str(e)


def renderProject(event, claims, projectId):
    sub = claims["sub"]
    p = storage.getProject(sub, projectId) if _validId(projectId) else None
    if not p:
        return _notFound()
    body = _jsonBody(event)
    if body is None:
        return _bad("invalid JSON body")

    resolution, err = _validateResolution(body.get("resolution") or p.get("resolution"))
    if err:
        return _bad(err)
    fps = body.get("fps", DEFAULT_FPS)
    if isinstance(fps, bool) or not isinstance(fps, int) or not 1 <= fps <= 60:
        return _bad("fps must be an integer between 1 and 60")

    content, err = _buildContent(sub, p)
    if err:
        return _bad(err)

    try:
        cli = _client()
    except secrets.SecretNotFoundError:
        return jsonResponse(NOT_CONFIGURED, 503)

    # fps/crf are strings in WeVideo's published OpenAPI schema (VideoCreationDTO).
    payload = {"version": "1", "content": content, "resolution": resolution,
               "fps": str(fps), "crf": str(DEFAULT_CRF)}
    try:
        jobId = cli.createVideo(payload)
    except wclient.WeVideoError as e:
        return _wevideoError(e)

    now = storage.nowIso()
    render = {"jobId": jobId, "projectId": projectId, "status": STATUS_PROCESSING,
              "resolution": resolution, "fps": fps, "createdAt": now, "updatedAt": now}
    storage.createRender(sub, render)
    return jsonResponse(_publicRender(render), 201)


def _copyCompletedRender(sub, render, status):
    """Copy WeVideo's signed MP4 (+thumbnail) into our bucket exactly once."""
    now = datetime.now(timezone.utc)
    nowIso = storage.nowIso()
    stale = (now - timedelta(minutes=COPY_CLAIM_STALE_MIN)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    claimed = storage.claimRenderCopy(sub, render, nowIso, stale)
    if claimed is None:
        return render  # another poll is copying it right now
    outKey, thumbKey = media.renderKeys(sub, render["projectId"], render["jobId"])
    try:
        media.copyUrlToS3(status.get("url"), outKey, "video/mp4")
    except Exception as e:
        logger.warning("render copy failed for job %s: %s", render["jobId"], type(e).__name__)
        failed = {**claimed, "error": "Could not copy the finished video; it will be retried on the next poll"}
        failed.pop("copyStartedAt", None)
        storage.putRender(sub, failed)
        return failed
    done = {**claimed, "status": STATUS_COMPLETED, "outputKey": outKey,
            "completedAt": nowIso, "updatedAt": nowIso, "error": None}
    thumb = status.get("thumbnailUrl")
    if thumb:
        try:
            media.copyUrlToS3(thumb, thumbKey, "image/jpeg", maxBytes=20 * 1024 * 1024)
            done["thumbnailKey"] = thumbKey
        except Exception as e:
            logger.warning("thumbnail copy failed for job %s: %s", render["jobId"], type(e).__name__)
    yt = (status.get("destinations") or {}).get("youtube") if isinstance(status.get("destinations"), dict) else None
    if isinstance(yt, str) and yt.startswith("https://"):
        done["youtubeUrl"] = yt
    done.pop("copyStartedAt", None)
    storage.putRender(sub, {k: v for k, v in done.items() if v is not None})
    return done


def getRenderRoute(event, claims, projectId, jobId):
    sub = claims["sub"]
    if not _validId(projectId) or not isinstance(jobId, str) or not _JOB_ID_RE.match(jobId):
        return _notFound()
    render = storage.getRender(sub, projectId, jobId)
    if not render:
        return _notFound()
    if render.get("status") in TERMINAL:
        return jsonResponse(_publicRender(render))

    try:
        cli = _client()
    except secrets.SecretNotFoundError:
        return jsonResponse(NOT_CONFIGURED, 503)
    try:
        st = cli.getVideoStatus(jobId)
    except wclient.WeVideoError as e:
        return _wevideoError(e)

    wstatus = str(st.get("status") or "").upper()
    now = storage.nowIso()
    if wstatus == STATUS_COMPLETED:
        if not st.get("url"):
            return jsonResponse(_publicRender(render))
        render = _copyCompletedRender(sub, render, st)
    elif wstatus in (STATUS_FAILED, STATUS_NOT_FOUND):
        msg = st.get("message")
        if not msg and isinstance(st.get("errors"), list) and st["errors"]:
            msg = json.dumps(st["errors"][:3])
        if not msg:
            msg = "Render failed" if wstatus == STATUS_FAILED else "WeVideo no longer knows this job"
        render = {**render, "status": wstatus, "error": str(msg)[:500], "updatedAt": now}
        storage.putRender(sub, render)
    elif render.get("status") != STATUS_PROCESSING:
        render = {**render, "status": STATUS_PROCESSING, "updatedAt": now}
        storage.putRender(sub, render)
    return jsonResponse(_publicRender(render))


# --- embedded editor ---------------------------------------------------------------


def _names(claims, email):
    first = (claims.get("given_name") or "").strip()
    last = (claims.get("family_name") or "").strip()
    if not first and claims.get("name"):
        parts = str(claims["name"]).strip().split(None, 1)
        first = parts[0] if parts else ""
        last = last or (parts[1] if len(parts) > 1 else "")
    if not first:
        local = email.split("@", 1)[0]
        first = re.sub(r"[^A-Za-z0-9]+", " ", local).strip()[:50] or "User"
    return first[:100], (last or "User")[:100]


def _isFederated(claims):
    return bool(claims.get("identities"))


def _emailVerified(claims):
    return str(claims.get("email_verified")).lower() == "true"


DUPLICATE_ACCOUNT = {"error": "A WeVideo account with this email already exists; contact an admin"}


class _AdoptionRefused(Exception):
    pass


def createEmbedSession(event, claims):
    sub = claims["sub"]
    email = (claims.get("email") or "").strip()
    if not email or "@" not in email:
        return _bad("Your account has no email address; WeVideo needs one")
    # Native Cognito users can't sign in before confirming their email, but be
    # explicit: never hand out a WeVideo session for an unverified address.
    verified = claims.get("email_verified")
    if not _isFederated(claims) and str(verified).lower() == "false":
        return _bad("Verify your email address before opening WeVideo", 403)

    try:
        cli = _client()
    except secrets.SecretNotFoundError:
        return jsonResponse(NOT_CONFIGURED, 503)

    try:
        wevUserId = storage.getWeVideoUserId(sub)
        if not wevUserId:
            first, last = _names(claims, email)
            try:
                wevUserId = cli.createUser(email, first, last, externalUserId=sub)
            except wclient.WeVideoError as e:
                if e.status != 400:
                    raise
                # 400 covers "duplicate email". Adopting the existing WeVideo
                # user hands this caller an SSO session into that account, so
                # only do it for a NATIVE Cognito user whose email Cognito has
                # verified. A federated (Google) identity is never trusted to
                # take over a pre-existing WeVideo account.
                existingId = cli.findUserIdByEmail(email)
                if not existingId:
                    raise
                if _isFederated(claims) or not _emailVerified(claims):
                    raise _AdoptionRefused()
                wevUserId = existingId
            wevUserId = storage.putWeVideoUserIdIfAbsent(sub, wevUserId, email)
        token = cli.createLoginToken(wevUserId)
    except _AdoptionRefused:
        return jsonResponse(DUPLICATE_ACCOUNT, 409)
    except wclient.WeVideoError as e:
        return _wevideoError(e)

    return jsonResponse({"loginUrl": wclient.loginUrlFor(token), "editorUrl": wclient.EDITOR_URL})


# --- dispatch -----------------------------------------------------------------------


def route(event):
    path = event.get("rawPath", "") or event.get("requestContext", {}).get("http", {}).get("path", "")
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")

    claims = _getClaims(event)
    if not claims or not claims.get("sub"):
        return jsonResponse({"error": "unauthorized"}, 401)

    if method == "GET" and path == "/wevideo/status":
        return getStatus(event, claims)

    if not _isMember(claims):
        return jsonResponse({"error": "WeVideo Studio requires a member account"}, 403)

    if method == "GET" and path == "/wevideo/projects":
        return listProjects(event, claims)
    if method == "POST" and path == "/wevideo/projects":
        return createProjectRoute(event, claims)
    if method == "GET" and path == "/wevideo/media":
        return listMedia(event, claims)
    if method == "POST" and path == "/wevideo/media/upload-url":
        return createUploadUrl(event, claims)
    if method == "POST" and path == "/wevideo/embed/session":
        return createEmbedSession(event, claims)

    params = event.get("pathParameters") or {}
    parts = [p for p in path.split("/") if p]

    # /wevideo/projects/{id}[/render | /renders/{jobId}]
    if len(parts) >= 3 and parts[0] == "wevideo" and parts[1] == "projects":
        projectId = params.get("id") or parts[2]
        if len(parts) == 3:
            if method == "GET":
                return getProjectRoute(event, claims, projectId)
            if method == "PUT":
                return updateProjectRoute(event, claims, projectId)
            if method == "DELETE":
                return deleteProjectRoute(event, claims, projectId)
        if len(parts) == 4 and parts[3] == "render" and method == "POST":
            return renderProject(event, claims, projectId)
        if len(parts) == 5 and parts[3] == "renders" and method == "GET":
            return getRenderRoute(event, claims, projectId, params.get("jobId") or parts[4])

    # /wevideo/media/{id}[/complete]
    if len(parts) >= 3 and parts[0] == "wevideo" and parts[1] == "media":
        mediaId = params.get("id") or parts[2]
        if len(parts) == 3 and method == "DELETE":
            return deleteMediaRoute(event, claims, mediaId)
        if len(parts) == 4 and parts[3] == "complete" and method == "POST":
            return completeUpload(event, claims, mediaId)

    return _notFound()


def handler(event, context):
    try:
        return route(event)
    except Exception:
        logger.exception("unhandled error in wevideo handler")
        return jsonResponse({"error": "internal error"}, 500)
