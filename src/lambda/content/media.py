"""
Content Studio media in S3 (bucket fus-content-media-{account}, env
CONTENT_MEDIA_BUCKET). JIN-12.

Key layout (everything under the owner's prefix; the owner is always the
caller's Cognito sub, or the owner a machine token belongs to):

    content/{sub}/ideas/{ideaId}/media/{mediaId}     idea media (uploads, Drive, sonovid)
    content/{sub}/music/{trackId}                    owner-uploaded music beds
    content/{sub}/drafts/{draftId}/{file}            rendered Draft outputs

Uploads go straight from the client to S3 with a presigned POST whose policy
pins the exact key, the Content-Type, a content-length-range (size limit
enforced BY S3, server-side) and the x-amz-meta-* fields that record where
the media came from. The confirm step HEADs the object and re-checks size
and type before attaching it to the idea, so a too-big or wrong-type object
is never attached (and is deleted).
"""
import logging
import os
import re
from urllib.parse import quote, unquote

from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

BUCKET = os.environ.get("CONTENT_MEDIA_BUCKET", "")

UPLOAD_EXPIRES = 900
VIEW_EXPIRES = 3600

MB = 1024 * 1024
IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
VIDEO_TYPES = {"video/mp4": "mp4", "video/quicktime": "mov"}
AUDIO_TYPES = {"audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/aac": "aac", "audio/wav": "wav", "audio/x-wav": "wav"}
MAX_BYTES = {"image": 25 * MB, "video": 300 * MB, "audio": 30 * MB}

SOURCES_OWNER = ("owner", "gemini")            # what a signed-in owner may label an upload as
SOURCES_MACHINE = ("owner", "gemini", "sonovid")  # what a machine token may label an upload as
SOURCE_DRIVE = "drive"
AI_SOURCES = frozenset({"gemini", "sonovid"})  # always AI-generated, whatever the flag says

MAX_DESCRIPTION = 300
# S3 user metadata is limited to 2 KB in total. The description travels
# URL-encoded (x-amz-meta-description), so non-ASCII text can grow up to 12x;
# cap the ENCODED form (the filename is ASCII-only, <= 360 bytes encoded).
MAX_DESCRIPTION_ENCODED = 1200
MAX_FILENAME = 120
MAX_MEDIA_PER_IDEA = 40
MAX_MUSIC_TRACKS = 20

_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]")

_s3 = None


def _client():
    global _s3
    if _s3 is None:
        import boto3
        from botocore.config import Config
        # SigV4 is required for presigned POST policies with x-amz-meta fields.
        _s3 = boto3.client("s3", config=Config(signature_version="s3v4"))
    return _s3


def kindOf(contentType):
    if contentType in IMAGE_TYPES:
        return "image"
    if contentType in VIDEO_TYPES:
        return "video"
    if contentType in AUDIO_TYPES:
        return "audio"
    return None


def ideaMediaKey(ownerSub, ideaId, mediaId):
    return f"content/{ownerSub}/ideas/{ideaId}/media/{mediaId}"


def musicPrefix(ownerSub):
    return f"content/{ownerSub}/music/"


def musicKey(ownerSub, trackId):
    return f"{musicPrefix(ownerSub)}{trackId}"


def draftKey(ownerSub, draftId, filename):
    return f"content/{ownerSub}/drafts/{draftId}/{filename}"


def cleanFilename(name):
    name = _FILENAME_RE.sub("_", str(name or "")).strip()
    return name[:MAX_FILENAME]


def validateUploadRequest(body, allowedSources, allowedKinds=("image", "video")):
    """Normalised {contentType, kind, size, source, isAiGenerated,
    description, filename} or a list of errors. `size` is the client's
    declared size -- only used for an early, friendly 400; S3 enforces the
    real limit through the POST policy."""
    errors = []
    if not isinstance(body, dict):
        return None, ["body must be a JSON object."]
    ct = body.get("contentType")
    kind = kindOf(ct) if isinstance(ct, str) else None
    if kind not in allowedKinds:
        types = sorted(t for t in {**IMAGE_TYPES, **VIDEO_TYPES, **AUDIO_TYPES} if kindOf(t) in allowedKinds)
        errors.append(f"contentType must be one of: {', '.join(types)}.")
    size = body.get("size")
    if size is not None:
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            errors.append("size must be a positive integer (bytes).")
        elif kind and size > MAX_BYTES[kind]:
            errors.append(f"{kind} uploads are limited to {MAX_BYTES[kind] // MB} MB.")
    source = body.get("source", allowedSources[0])
    if source not in allowedSources:
        errors.append(f"source must be one of: {', '.join(allowedSources)}.")
    ai = body.get("isAiGenerated", False)
    if not isinstance(ai, bool):
        errors.append("isAiGenerated must be true or false.")
    desc = body.get("description", "")
    if desc is None:
        desc = ""
    if not isinstance(desc, str) or len(desc.strip()) > MAX_DESCRIPTION:
        errors.append(f"description must be text of at most {MAX_DESCRIPTION} characters.")
    elif len(quote(desc.strip(), safe="")) > MAX_DESCRIPTION_ENCODED:
        errors.append("description is too long once encoded for storage; shorten it or use fewer "
                      "non-ASCII characters.")
    filename = body.get("filename", "")
    if filename is not None and not isinstance(filename, str):
        errors.append("filename must be text.")
    if errors:
        return None, errors
    return {
        "contentType": ct,
        "kind": kind,
        "size": size,
        "source": source,
        # gemini / sonovid media is AI-generated by definition.
        "isAiGenerated": bool(ai) or source in AI_SOURCES,
        "description": desc.strip(),
        "filename": cleanFilename(filename),
    }, None


def presignUpload(key, req):
    """Presigned POST for exactly this key / type / size range / metadata.
    Returns {"url": ..., "fields": {...}} -- the client posts the fields
    plus a final `file` field as multipart/form-data."""
    meta = {
        "x-amz-meta-source": req["source"],
        "x-amz-meta-ai": "true" if req["isAiGenerated"] else "false",
        "x-amz-meta-description": quote(req.get("description") or "", safe=""),
        "x-amz-meta-filename": quote(req.get("filename") or "", safe=""),
    }
    fields = {"Content-Type": req["contentType"], **meta}
    conditions = [
        {"Content-Type": req["contentType"]},
        ["content-length-range", 1, MAX_BYTES[req["kind"]]],
        *({k: v} for k, v in meta.items()),
    ]
    return _client().generate_presigned_post(
        Bucket=BUCKET, Key=key, Fields=fields, Conditions=conditions, ExpiresIn=UPLOAD_EXPIRES,
    )


class UploadError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def inspectUpload(key, allowedKinds=("image", "video")):
    """HEAD the uploaded object and return its media descriptor fields.
    Raises UploadError if it's missing, too big or the wrong type (and
    deletes a bad object so it can't be attached later)."""
    try:
        head = _client().head_object(Bucket=BUCKET, Key=key)
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        # The API role's ListBucket is prefix-conditioned, so S3 may answer a
        # HEAD on a missing object with 403 instead of 404.
        if code in ("404", "NoSuchKey", "NotFound", "403", "AccessDenied", "Forbidden"):
            raise UploadError("upload not found: POST the file to the upload URL first, then confirm", 400)
        raise
    ct = head.get("ContentType", "")
    kind = kindOf(ct)
    size = int(head.get("ContentLength") or 0)
    if kind not in allowedKinds or size <= 0 or size > MAX_BYTES[kind]:
        deleteObject(key)
        raise UploadError("uploaded file has an unsupported type or size and was discarded", 400)
    meta = {k.lower(): v for k, v in (head.get("Metadata") or {}).items()}
    return {
        "key": key,
        "contentType": ct,
        "kind": kind,
        "size": size,
        "source": meta.get("source") or "owner",
        "isAiGenerated": meta.get("ai") == "true",
        "description": unquote(meta.get("description") or "")[:MAX_DESCRIPTION],
        "filename": cleanFilename(unquote(meta.get("filename") or "")),
    }


def deleteObject(key):
    try:
        _client().delete_object(Bucket=BUCKET, Key=key)
    except ClientError as e:
        logger.warning("content media delete failed for %s: %s", key, e.response.get("Error", {}).get("Code", ""))


def viewUrl(key, expires=VIEW_EXPIRES):
    """Short-lived presigned GET for showing media in the SPA. None on error."""
    try:
        return _client().generate_presigned_url(
            "get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=expires,
        )
    except Exception as e:  # never fail a read because a preview couldn't be signed
        logger.warning("content media presign failed: %s", type(e).__name__)
        return None


def listMusic(ownerSub):
    """[{trackId, key, size, lastModified}] of the owner's music beds."""
    prefix = musicPrefix(ownerSub)
    out = []
    kwargs = {"Bucket": BUCKET, "Prefix": prefix}
    while True:
        resp = _client().list_objects_v2(**kwargs)
        for obj in resp.get("Contents", []) or []:
            key = obj.get("Key", "")
            trackId = key[len(prefix):]
            if not trackId or "/" in trackId:
                continue
            lm = obj.get("LastModified")
            out.append({
                "trackId": trackId,
                "key": key,
                "size": int(obj.get("Size") or 0),
                "lastModified": lm.isoformat() if hasattr(lm, "isoformat") else str(lm or ""),
            })
        if not resp.get("IsTruncated"):
            break
        kwargs["ContinuationToken"] = resp.get("NextContinuationToken")
    out.sort(key=lambda t: t["key"])
    return out


def putBytes(key, data, contentType):
    _client().put_object(Bucket=BUCKET, Key=key, Body=data, ContentType=contentType)


def uploadFile(path, key, contentType):
    _client().upload_file(path, BUCKET, key, ExtraArgs={"ContentType": contentType})


def downloadFile(key, path):
    _client().download_file(BUCKET, key, path)


def uploadStream(fileobj, key, contentType, metadata=None):
    extra = {"ContentType": contentType}
    if metadata:
        extra["Metadata"] = metadata
    _client().upload_fileobj(fileobj, BUCKET, key, ExtraArgs=extra)


# --- Draft media previews for the approval queue (JIN-13) ------------------------


def isOwnedKey(ownerSub, key):
    """Media keys must live under content/{ownerSub}/ and contain no '..'
    -- the same check the social side repeats before publishing."""
    return (
        isinstance(key, str) and bool(ownerSub)
        and key.startswith(f"content/{ownerSub}/") and ".." not in key
    )


def previewMedia(draft):
    """[{key, url, mimeType}] for the draft's mediaKeys (owner-scoped keys
    only; anything else, or a key that can't be signed, is skipped)."""
    from content import models  # local: models has no media dependency

    out = []
    owner = draft.get("ownerSub")
    if not BUCKET:
        return out
    for key in draft.get("mediaKeys") or []:
        if not isOwnedKey(owner, key):
            continue
        url = viewUrl(key)
        if url:
            out.append({"key": key, "url": url, "mimeType": models.mimeTypeForKey(key)})
    return out
