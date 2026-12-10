"""
Idea operations shared by the owner (JWT) routes, the machine (token)
routes, the Drive poller and the generate worker (JIN-12).

Idea item (PK=OWNER#{sub}, SK=IDEA#{ideaId}), fields added by JIN-12:

    title, notes, links[]           owner input
    origin                          "owner" | "drive"
    media[]                         attached media descriptors (see below)
    mediaIds[]                      ids of media[] (list of strings; used for
                                    an atomic "not already attached" check)
    scriptPack                      validated pack (content/scriptpack.py)
    scriptPackSubmittedAt/By        By = "token:{tokenId}"
    awaitingSonovid                 pack wants a sonovid clip not attached yet
    generateAttempt                 increments on every enqueue
    generateRequestedAt
    failureReason, warnings[]       last attempt's outcome
    draftIds[]                      drafts of the last attempt

Media descriptor: {mediaId, key, kind (image|video), contentType, size,
source (owner|gemini|sonovid|drive), isAiGenerated, description, filename,
driveFileId?, createdAt}.

Status follows content/models.py (canTransition); every status write is a
conditional update on the status we read, so two racing requests can't
both move the same idea.
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

from content import media, models, queue, scriptpack, storage

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

MAX_TITLE = 200
MAX_NOTES = 4000
MAX_LINKS = 20

ORIGIN_OWNER = "owner"
ORIGIN_DRIVE = "drive"

# Media can be attached / a script submitted only before generation starts
# or after an attempt ended without drafts awaiting approval.
EDITABLE_STATUSES = frozenset({models.STATUS_IDEA, models.STATUS_FAILED, models.STATUS_REJECTED})

# A `generating` idea older than this may be regenerated (the worker died,
# or the message went to the DLQ). The Lambda timeout is 15 min.
STALE_GENERATING = timedelta(minutes=30)

_INTERNAL = ("PK", "SK", "entityType")


class IdeaError(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validateIdeaInput(body):
    """{accountId, title, notes, links} or raise models.ValidationError."""
    if not isinstance(body, dict):
        raise models.ValidationError(["body must be a JSON object."])
    errors = []
    accountId = body.get("accountId")
    if not isinstance(accountId, str) or not accountId.strip():
        errors.append("accountId is required.")
    title = body.get("title")
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > MAX_TITLE:
        errors.append(f"title is required (at most {MAX_TITLE} characters).")
    notes = body.get("notes") or ""
    if not isinstance(notes, str) or len(notes) > MAX_NOTES:
        errors.append(f"notes must be text of at most {MAX_NOTES} characters.")
    links = body.get("links") or []
    cleaned = []
    if not isinstance(links, list) or len(links) > MAX_LINKS:
        errors.append(f"links must be a list of at most {MAX_LINKS} https URLs.")
    else:
        for u in links:
            u = u.strip() if isinstance(u, str) else u
            if not models._isHttpsUrl(u):
                errors.append(f"links must be https URLs: {str(u)[:80]!r}.")
            elif u not in cleaned:
                cleaned.append(u)
    if errors:
        raise models.ValidationError(errors)
    return {"accountId": accountId.strip(), "title": title.strip(), "notes": notes.strip(), "links": cleaned}


def newIdeaItem(ownerSub, accountId, title, notes="", links=None, origin=ORIGIN_OWNER):
    now = _now()
    ideaId = str(uuid.uuid4())
    return {
        "PK": storage.ownerPk(ownerSub),
        "SK": storage.ideaSk(ideaId),
        "entityType": storage.ENTITY_IDEA,
        "ideaId": ideaId,
        "accountId": accountId,
        "ownerSub": ownerSub,
        "title": title,
        "notes": notes,
        "links": list(links or []),
        "origin": origin,
        "status": models.STATUS_IDEA,
        "media": [],
        "mediaIds": [],
        "generateAttempt": 0,
        "createdAt": now,
        "updatedAt": now,
    }


def getIdea(ownerSub, ideaId):
    item = storage.getItem(ownerSub, storage.ideaSk(ideaId))
    if not item or item.get("entityType") != storage.ENTITY_IDEA:
        return None
    return item


def mediaPublic(m, withUrl=False):
    out = {k: m.get(k) for k in (
        "mediaId", "kind", "contentType", "size", "source", "isAiGenerated", "description", "filename", "createdAt",
    ) if k in m}
    if withUrl and m.get("key"):
        out["url"] = media.viewUrl(m["key"])
    return out


def publicIdea(item, withUrls=False):
    out = {k: v for k, v in item.items() if k not in _INTERNAL and k not in ("media", "mediaIds")}
    out["media"] = [mediaPublic(m, withUrls) for m in item.get("media") or []]
    out["hasScriptPack"] = bool(item.get("scriptPack"))
    return out


def awaitingScript(idea):
    return idea.get("status") == models.STATUS_IDEA and not idea.get("scriptPack")


def hasSonovidClip(idea):
    return any(m.get("source") == "sonovid" for m in idea.get("media") or [])


def wantsSonovidClip(idea):
    """Pack asks for a sonovid clip, none attached yet, still editable."""
    return (idea.get("status") in EDITABLE_STATUSES
            and scriptpack.wantsSonovid(idea.get("scriptPack"))
            and not hasSonovidClip(idea))


def draftsForIdea(ownerSub, idea):
    drafts = storage.queryOwner(ownerSub, "DRAFT#", accountId=idea.get("accountId"))
    drafts = [d for d in drafts if d.get("ideaId") == idea.get("ideaId")]
    drafts.sort(key=lambda d: (int(d.get("attempt") or 0), d.get("createdAt", "")), reverse=True)
    return drafts


# --- media -----------------------------------------------------------------------


def attachMedia(ownerSub, ideaId, descriptor):
    """Append one media descriptor (must carry mediaId) to the idea.
    Atomic: fails if the idea is gone, not editable, or the mediaId is
    already attached. Returns the updated idea."""
    entry = dict(descriptor)
    entry.setdefault("createdAt", _now())
    try:
        resp = storage.updateItem(
            ownerSub, storage.ideaSk(ideaId),
            UpdateExpression=(
                "SET media = list_append(if_not_exists(media, :empty), :entry), "
                "mediaIds = list_append(if_not_exists(mediaIds, :empty), :ids), updatedAt = :now"
            ),
            ConditionExpression=(
                Attr("entityType").eq(storage.ENTITY_IDEA)
                & Attr("status").is_in(sorted(EDITABLE_STATUSES))
                & ~Attr("mediaIds").contains(entry["mediaId"])
                # The cap is enforced here, atomically, not only when an
                # upload URL is issued (several URLs can be outstanding).
                & (Attr("mediaIds").not_exists() | Attr("mediaIds").size().lt(media.MAX_MEDIA_PER_IDEA))
            ),
            ExpressionAttributeValues={":empty": [], ":entry": [entry], ":ids": [entry["mediaId"]], ":now": _now()},
            ReturnValues="ALL_NEW",
        )
    except ClientError as e:
        if not storage.isConditionFailed(e):
            raise
        idea = getIdea(ownerSub, ideaId)
        if not idea:
            raise IdeaError("not found", 404)
        if entry["mediaId"] in (idea.get("mediaIds") or []):
            return idea  # idempotent re-confirm
        if idea.get("status") in EDITABLE_STATUSES and len(idea.get("mediaIds") or []) >= media.MAX_MEDIA_PER_IDEA:
            raise IdeaError(f"an idea can have at most {media.MAX_MEDIA_PER_IDEA} media files", 400)
        raise IdeaError(f"media can't be added while the idea is {idea.get('status')}", 409)
    return resp.get("Attributes") or getIdea(ownerSub, ideaId)


def checkCanUpload(ownerSub, ideaId):
    """The idea (for an upload-URL request) or IdeaError."""
    idea = getIdea(ownerSub, ideaId)
    if not idea:
        raise IdeaError("not found", 404)
    if idea.get("status") not in EDITABLE_STATUSES:
        raise IdeaError(f"media can't be added while the idea is {idea.get('status')}", 409)
    if len(idea.get("media") or []) >= media.MAX_MEDIA_PER_IDEA:
        raise IdeaError(f"an idea can have at most {media.MAX_MEDIA_PER_IDEA} media files", 409)
    return idea


def afterMediaAttached(ownerSub, idea, descriptor):
    """A sonovid clip arriving for an idea whose pack is waiting on one
    triggers generation. Returns True if it queued an attempt."""
    if descriptor.get("source") != "sonovid":
        return False
    if not (idea.get("awaitingSonovid") and idea.get("status") == models.STATUS_IDEA and idea.get("scriptPack")):
        return False
    try:
        requestGenerate(ownerSub, idea["ideaId"], trigger="sonovid-attached")
        return True
    except IdeaError as e:
        logger.info("content auto-generate after sonovid skipped: %s", e)
        return False


# --- script pack -----------------------------------------------------------------


def submitScriptPack(ownerSub, ideaId, rawPack, submittedBy):
    """Validate + store a pack, then queue generation unless the pack is
    waiting for a sonovid clip. Returns (idea, queued). Raises
    models.ValidationError (400) or IdeaError."""
    pack = scriptpack.validateScriptPack(rawPack)
    idea = getIdea(ownerSub, ideaId)
    if not idea:
        raise IdeaError("not found", 404)
    if idea.get("status") != models.STATUS_IDEA:
        raise IdeaError(f"a script pack can only be submitted while the idea is 'idea' (it is {idea.get('status')})", 409)
    attached = set(idea.get("mediaIds") or [])
    unknown = [m for m in scriptpack.referencedMediaIds(pack) if m not in attached]
    if unknown:
        raise models.ValidationError([f"mediaId {m} is not attached to this idea." for m in unknown])

    waiting = scriptpack.wantsSonovid(pack) and not hasSonovidClip(idea)
    now = _now()
    try:
        storage.updateItem(
            ownerSub, storage.ideaSk(ideaId),
            UpdateExpression=(
                "SET scriptPack = :p, scriptPackSubmittedAt = :now, scriptPackSubmittedBy = :by, "
                "awaitingSonovid = :w, updatedAt = :now"
            ),
            ConditionExpression=Attr("status").eq(models.STATUS_IDEA),
            ExpressionAttributeValues={":p": pack, ":now": now, ":by": submittedBy, ":w": waiting},
        )
    except ClientError as e:
        if storage.isConditionFailed(e):
            raise IdeaError("the idea changed status while the script pack was being saved; retry", 409)
        raise
    queued = False
    if not waiting:
        requestGenerate(ownerSub, ideaId, trigger="script-pack")
        queued = True
    return getIdea(ownerSub, ideaId), queued


# --- generation ------------------------------------------------------------------


def _isStale(idea, now):
    ts = idea.get("generateRequestedAt") or idea.get("updatedAt") or ""
    try:
        started = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return now - started >= STALE_GENERATING


def _generatePath(status, idea, now):
    """The legal status path from `status` into `generating`, or None.
    Each hop is checked against models.canTransition."""
    if status == models.STATUS_IDEA:
        path = [models.STATUS_GENERATING]
    elif status in (models.STATUS_FAILED, models.STATUS_REJECTED):
        path = [models.STATUS_IDEA, models.STATUS_GENERATING]
    elif status == models.STATUS_GENERATING and _isStale(idea, now):
        path = [models.STATUS_FAILED, models.STATUS_IDEA, models.STATUS_GENERATING]
    else:
        return None
    cur = status
    for nxt in path:
        if not models.canTransition(cur, nxt):
            return None
        cur = nxt
    return path


def requestGenerate(ownerSub, ideaId, trigger="owner", now=None):
    """Move the idea into `generating` (attempt += 1) and enqueue it.
    Raises IdeaError 404 / 409. Returns the updated idea."""
    now = now or datetime.now(timezone.utc)
    idea = getIdea(ownerSub, ideaId)
    if not idea:
        raise IdeaError("not found", 404)
    if not idea.get("scriptPack"):
        raise IdeaError("this idea has no script pack yet; generation starts once one is submitted", 409)
    status = idea.get("status")
    path = _generatePath(status, idea, now)
    if path is None:
        if status == models.STATUS_GENERATING:
            raise IdeaError("this idea is already generating", 409)
        raise IdeaError(f"an idea in status '{status}' can't be regenerated", 409)

    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        resp = storage.updateItem(
            ownerSub, storage.ideaSk(ideaId),
            UpdateExpression=(
                "SET #s = :gen, generateAttempt = if_not_exists(generateAttempt, :zero) + :one, "
                "generateRequestedAt = :now, generateTrigger = :trigger, awaitingSonovid = :false, "
                "updatedAt = :now REMOVE failureReason"
            ),
            ConditionExpression=Attr("status").eq(status) & Attr("scriptPack").exists(),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":gen": models.STATUS_GENERATING, ":zero": 0, ":one": 1, ":now": stamp,
                ":trigger": trigger, ":false": False,
            },
            ReturnValues="ALL_NEW",
        )
    except ClientError as e:
        if storage.isConditionFailed(e):
            raise IdeaError("the idea changed while queueing; refresh and retry", 409)
        raise
    updated = resp.get("Attributes") or getIdea(ownerSub, ideaId)
    attempt = int(updated.get("generateAttempt") or 0)
    failSupersededDrafts(ownerSub, updated, attempt)
    try:
        queue.enqueueGenerate(ownerSub, ideaId, attempt)
    except Exception as e:
        logger.error("content generate enqueue failed for idea %s: %s", ideaId, type(e).__name__)
        markIdeaFailed(ownerSub, ideaId, attempt, "could not queue generation; try again")
        raise IdeaError("could not queue generation; try again", 503)
    return updated


REASON_SUPERSEDED = "superseded: a newer generate attempt was started before this draft finished"


def failSupersededDrafts(ownerSub, idea, newAttempt):
    """generating -> failed for drafts of OLDER attempts of this idea (their
    worker died, so nothing else will ever settle them). Best effort: never
    fails the regenerate. Returns the number of drafts failed."""
    if not models.canTransition(models.STATUS_GENERATING, models.STATUS_FAILED):
        return 0
    try:
        stuck = [d for d in draftsForIdea(ownerSub, idea)
                 if d.get("status") == models.STATUS_GENERATING and int(d.get("attempt") or 0) < int(newAttempt)]
    except Exception as e:
        logger.warning("content superseded-draft lookup failed: %s", type(e).__name__)
        return 0
    n = 0
    for d in stuck:
        try:
            storage.updateItem(
                ownerSub, storage.draftSk(d["draftId"]),
                UpdateExpression="SET #s = :failed, failureReason = :r, updatedAt = :now",
                ConditionExpression=Attr("status").eq(models.STATUS_GENERATING) & Attr("attempt").eq(d.get("attempt")),
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":failed": models.STATUS_FAILED, ":r": REASON_SUPERSEDED, ":now": _now()},
            )
            n += 1
        except ClientError as e:
            if not storage.isConditionFailed(e):
                logger.warning("content superseded-draft update failed: %s", type(e).__name__)
    return n


def markIdeaFailed(ownerSub, ideaId, attempt, reason, warnings=None, draftIds=None):
    """generating -> failed for THIS attempt only (a newer attempt wins)."""
    if not models.canTransition(models.STATUS_GENERATING, models.STATUS_FAILED):
        return
    values = {":failed": models.STATUS_FAILED, ":reason": str(reason)[:500], ":now": _now(),
              ":gen": models.STATUS_GENERATING, ":attempt": int(attempt)}
    expr = "SET #s = :failed, failureReason = :reason, updatedAt = :now"
    if warnings is not None:
        expr += ", warnings = :w"
        values[":w"] = list(warnings)
    if draftIds is not None:
        expr += ", draftIds = :d"
        values[":d"] = list(draftIds)
    try:
        storage.updateItem(
            ownerSub, storage.ideaSk(ideaId),
            UpdateExpression=expr,
            ConditionExpression=Attr("status").eq(models.STATUS_GENERATING) & Attr("generateAttempt").eq(int(attempt)),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues=values,
        )
    except ClientError as e:
        if not storage.isConditionFailed(e):
            raise
