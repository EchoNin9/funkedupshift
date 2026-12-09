"""
Social -> Content Studio publish-result callback (JIN-13).

The social module can't touch the content table (isolation: see the header
of infra/social.tf), so when a post created by Content Studio
(parent.contentRef present) reaches a terminal outcome, the publisher
directly invokes the content Lambda with a NON-API-Gateway event:

    {"source": "fus-social", "action": "contentPublishResult",
     "postId", "contentRef": {ownerSub, accountId, draftId},
     "status": "published" | "failed",
     "permalink", "igMediaId", "publishedAt", "error"}

content/routes.py only accepts that shape when the event has no
requestContext (i.e. it can only come from an IAM principal allowed to
lambda:InvokeFunction the content Lambda -- the social role). The invoke is
asynchronous (InvocationType=Event: Lambda retries delivery twice). It
never raises: a failed callback is logged and alerted (the draft would
otherwise sit in `scheduled`) but never fails the publish itself.
"""
import json
import logging
import os
from datetime import datetime, timezone

from social import alerts

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

CONTENT_API_FUNCTION = os.environ.get("CONTENT_API_FUNCTION", "")
MAX_ERROR_LEN = 1000

_lambda = None


def _client():
    global _lambda
    if _lambda is None:
        import boto3
        _lambda = boto3.client("lambda")
    return _lambda


def _isoNowUtc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def notifyResult(parent, status, permalink="", platformPostId="", error=""):
    """Report a terminal outcome of a Content Studio post. No-op for every
    other post (no contentRef on the parent)."""
    ref = (parent or {}).get("contentRef")
    if not isinstance(ref, dict) or not ref.get("draftId"):
        return False
    postId = parent.get("postId", "")
    event = {
        "source": "fus-social",
        "action": "contentPublishResult",
        "postId": postId,
        "contentRef": {k: str(ref.get(k) or "") for k in ("ownerSub", "accountId", "draftId")},
        "status": status,
        "permalink": permalink or "",
        "igMediaId": platformPostId or "",
        "publishedAt": _isoNowUtc() if status == "published" else "",
        "error": (error or "")[:MAX_ERROR_LEN],
    }
    if not CONTENT_API_FUNCTION:
        logger.warning("CONTENT_API_FUNCTION not set; content result for post %s not delivered", postId)
        return False
    try:
        _client().invoke(
            FunctionName=CONTENT_API_FUNCTION,
            InvocationType="Event",
            Payload=json.dumps(event).encode("utf-8"),
        )
        return True
    except Exception as e:  # noqa: BLE001 -- must never break the publisher
        code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
        logger.error("content callback for post %s failed: %s %s", postId, type(e).__name__, code)
        try:
            alerts.sendAlert(
                f"Content post {postId}: result callback failed",
                f"Publish outcome '{status}' could not be reported to Content Studio "
                f"({type(e).__name__} {code}). The draft will stay 'scheduled' until fixed by hand.",
            )
        except Exception:  # noqa: BLE001
            logger.exception("alert for failed content callback also failed")
        return False
