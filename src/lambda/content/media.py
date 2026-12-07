"""
Presigned GET URLs for Draft media previews in the SPA (content media
bucket, keys content/{ownerSub}/...). Presigning is local signing -- no
network call -- so attaching URLs to list responses is cheap.
"""
import logging
import os

from content import models

logger = logging.getLogger(__name__)

CONTENT_MEDIA_BUCKET = os.environ.get("CONTENT_MEDIA_BUCKET", "")
PREVIEW_URL_EXPIRES_SEC = 3600

_s3 = None


def _client():
    global _s3
    if _s3 is None:
        import boto3
        _s3 = boto3.client("s3")
    return _s3


def isOwnedKey(ownerSub, key):
    """Media keys must live under content/{ownerSub}/ and contain no '..'
    -- the same check the social side repeats before publishing."""
    return (
        isinstance(key, str) and bool(ownerSub)
        and key.startswith(f"content/{ownerSub}/") and ".." not in key
    )


def previewMedia(draft):
    """[{key, url, mimeType}] for the draft's mediaKeys (owner-scoped keys
    only; anything else is skipped)."""
    out = []
    owner = draft.get("ownerSub")
    if not CONTENT_MEDIA_BUCKET:
        return out
    for key in draft.get("mediaKeys") or []:
        if not isOwnedKey(owner, key):
            continue
        try:
            url = _client().generate_presigned_url(
                "get_object",
                Params={"Bucket": CONTENT_MEDIA_BUCKET, "Key": key},
                ExpiresIn=PREVIEW_URL_EXPIRES_SEC,
            )
        except Exception as e:  # noqa: BLE001 -- a preview must never break a list
            logger.warning("content presign failed: %s", type(e).__name__)
            continue
        out.append({"key": key, "url": url, "mimeType": models.mimeTypeForKey(key)})
    return out
