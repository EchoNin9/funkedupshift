"""
S3 helpers for the WeVideo module (bucket fus-wevideo-media-<account>, infra/wevideo.tf).

Keys:
    media/<sub>/<mediaId>/<sanitized filename>     user uploads (presigned PUT)
    renders/<sub>/<projectId>/<jobId>.mp4          finished renders copied from WeVideo
    renders/<sub>/<projectId>/<jobId>.jpg          their thumbnails
"""
import os
import re
import unicodedata
import urllib.parse

WEVIDEO_MEDIA_BUCKET = os.environ.get("WEVIDEO_MEDIA_BUCKET", "")

MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
MAX_RENDER_BYTES = 5 * 1024 * 1024 * 1024  # 5 GiB safety cap on a copied render
UPLOAD_URL_EXPIRES_IN = 3600
DOWNLOAD_URL_EXPIRES_IN = 3600
RENDER_SRC_EXPIRES_IN = 24 * 3600  # WeVideo fetches sources asynchronously
FETCH_TIMEOUT_SEC = 60

# Uploads are tagged pending at PUT time (the tag is signed into the presigned
# URL, so the browser must send it) and re-tagged complete by /complete. A
# bucket lifecycle rule (infra/wevideo.tf) expires objects still tagged
# pending after 2 days, so abandoned uploads don't linger.
TAG_KEY = "wevideo-state"
TAGGING_HEADER = "x-amz-tagging"
PENDING_TAGGING = f"{TAG_KEY}=pending"

ALLOWED_TYPE_PREFIXES = ("video/", "image/", "audio/")
# Scriptable/odd types that start with an allowed prefix but are not real
# timeline media (SVG can carry script when opened via the presigned URL).
BLOCKED_TYPES = {"image/svg+xml"}
_MIME_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}$")

# Hosts WeVideo's signed render URLs are allowed to point at. Anything else is
# refused before we connect (plus common.netguard refuses non-public IPs).
ALLOWED_RENDER_HOST_SUFFIXES = (".amazonaws.com", ".cloudfront.net", ".wevideo.com")

_s3 = None


def _client():
    global _s3
    if _s3 is None:
        import boto3
        from botocore.config import Config
        _s3 = boto3.client("s3", config=Config(signature_version="s3v4"))
    return _s3


def normalizeContentType(ct):
    return (ct or "").split(";")[0].strip().lower()


def contentTypeError(ct):
    """None if the content type is acceptable, else a user-facing message."""
    ct = normalizeContentType(ct)
    if not ct or not _MIME_RE.match(ct):
        return "contentType is required and must be a valid MIME type"
    if not ct.startswith(ALLOWED_TYPE_PREFIXES) or ct in BLOCKED_TYPES:
        return "Only video, image and audio files are allowed"
    return None


def kindFor(ct):
    return normalizeContentType(ct).split("/", 1)[0]


def sanitizeFilename(name, maxLen=100):
    """Basename only, ASCII-ish, no path separators/control chars, bounded."""
    name = str(name or "")
    name = name.replace("\\", "/").split("/")[-1]
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    if not name:
        name = "file"
    if len(name) > maxLen:
        base, dot, ext = name.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            name = base[: maxLen - len(ext) - 1] + "." + ext
        else:
            name = name[:maxLen]
    return name


def uploadKey(sub, mediaId, filename):
    return f"media/{sub}/{mediaId}/{sanitizeFilename(filename)}"


def renderKeys(sub, projectId, jobId):
    safeJob = re.sub(r"[^A-Za-z0-9_-]", "_", str(jobId))[:128]
    base = f"renders/{sub}/{projectId}/{safeJob}"
    return base + ".mp4", base + ".jpg"


def presignPut(key, contentType, expiresIn=UPLOAD_URL_EXPIRES_IN):
    # ContentType is part of the signature, so the browser must send exactly
    # the type it declared -- the stored object can't silently become e.g. text/html.
    # IfNoneMatch="*" makes the URL create-only (S3 conditional write): once the
    # object exists the URL can't be reused to swap in a bigger file after
    # /complete has checked the size.
    return _client().generate_presigned_url(
        "put_object",
        Params={"Bucket": WEVIDEO_MEDIA_BUCKET, "Key": key, "ContentType": contentType,
                "Tagging": PENDING_TAGGING, "IfNoneMatch": "*"},
        ExpiresIn=expiresIn,
    )


def markComplete(key):
    _client().put_object_tagging(
        Bucket=WEVIDEO_MEDIA_BUCKET, Key=key,
        Tagging={"TagSet": [{"Key": TAG_KEY, "Value": "complete"}]},
    )


def presignGet(key, expiresIn=DOWNLOAD_URL_EXPIRES_IN, downloadName=None):
    params = {"Bucket": WEVIDEO_MEDIA_BUCKET, "Key": key}
    if downloadName:
        params["ResponseContentDisposition"] = f'attachment; filename="{sanitizeFilename(downloadName)}"'
    return _client().generate_presigned_url("get_object", Params=params, ExpiresIn=expiresIn)


def headObject(key):
    """Returns {size, contentType} or None if missing."""
    from botocore.exceptions import ClientError
    try:
        r = _client().head_object(Bucket=WEVIDEO_MEDIA_BUCKET, Key=key)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return None
        raise
    return {"size": int(r.get("ContentLength", 0)), "contentType": normalizeContentType(r.get("ContentType"))}


def deleteObject(key):
    if key:
        _client().delete_object(Bucket=WEVIDEO_MEDIA_BUCKET, Key=key)


def isAllowedRenderUrl(url):
    try:
        p = urllib.parse.urlparse(url or "")
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    return p.scheme == "https" and bool(host) and (
        host == "wevideo.com" or host.endswith(ALLOWED_RENDER_HOST_SUFFIXES)
    )


class _LimitedReader:
    """File-like wrapper that refuses to stream more than `limit` bytes."""

    def __init__(self, fp, limit):
        self._fp = fp
        self._left = limit

    def read(self, size=-1):
        if size is None or size < 0:
            size = 1024 * 1024
        chunk = self._fp.read(min(size, self._left + 1))
        self._left -= len(chunk)
        if self._left < 0:
            raise ValueError("remote file exceeds the size cap")
        return chunk


def _openRemote(url):
    """Seam for tests: SSRF-guarded streaming GET."""
    from common.netguard import safe_open
    # allow_url is re-checked on every redirect hop, not just the first URL.
    return safe_open(url, timeout=FETCH_TIMEOUT_SEC, allow_url=isAllowedRenderUrl)


def copyUrlToS3(url, key, contentType, maxBytes=MAX_RENDER_BYTES):
    """Stream a remote (WeVideo-signed) URL into our bucket without holding
    the whole file in memory."""
    if not isAllowedRenderUrl(url):
        raise ValueError("refusing to fetch from an unexpected host")
    resp = _openRemote(url)
    try:
        _client().upload_fileobj(
            _LimitedReader(resp, maxBytes), WEVIDEO_MEDIA_BUCKET, key,
            ExtraArgs={"ContentType": contentType},
        )
    finally:
        try:
            resp.close()
        except Exception:
            pass
    return key
