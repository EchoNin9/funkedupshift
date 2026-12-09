"""
Content -> social hand-off: direct Lambda invokes of the social API Lambda
(fus-social-api) using its existing non-API-Gateway "action" interface
(social/handler.py). The content role may ONLY lambda:InvokeFunction that
one function (infra/content.tf); it has no access to the social table,
bucket or scheduler.

Two actions, both synchronous (RequestResponse):
  createContentPost  write the social post + one-shot EventBridge schedule
  cancelContentPost  delete the schedule + cancel the post (reject after
                     scheduling / account force-delete)

Results come back the other way via social -> content direct invoke (see
content/routes.py handleSocialEvent).
"""
import json
import logging
import os

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

SOCIAL_API_FUNCTION = os.environ.get("SOCIAL_API_FUNCTION", "")

# See _client(): sized so create + cleanup cancel fit well under 30s.
CONNECT_TIMEOUT_SEC = 2
READ_TIMEOUT_SEC = 8

_lambda = None


class BridgeError(Exception):
    """The social Lambda could not be reached or answered with an error.
    The message is safe to show to the caller (never contains a token: the
    payloads carry none)."""


def _client():
    global _lambda
    if _lambda is None:
        import boto3
        from botocore.config import Config

        # An approve may make TWO back-to-back invokes (create, then a
        # cleanup cancel when the create failed or timed out), and both plus
        # the DynamoDB work must finish inside this Lambda's 30s timeout and
        # API Gateway's ~30s limit: 2 x (CONNECT + READ) = 20s worst case.
        # No automatic retries: a hung or retried invoke must surface as a
        # BridgeError we can clean up after. (social's create/cancel are a
        # few DynamoDB + Scheduler calls -- well under READ_TIMEOUT_SEC.)
        _lambda = boto3.client(
            "lambda",
            config=Config(connect_timeout=CONNECT_TIMEOUT_SEC, read_timeout=READ_TIMEOUT_SEC,
                          retries={"total_max_attempts": 1}),
        )
    return _lambda


def _invoke(payload):
    if not SOCIAL_API_FUNCTION:
        raise BridgeError("social publisher is not configured (SOCIAL_API_FUNCTION unset)")
    try:
        resp = _client().invoke(
            FunctionName=SOCIAL_API_FUNCTION,
            InvocationType="RequestResponse",
            Payload=json.dumps(payload).encode("utf-8"),
        )
    except Exception as e:  # botocore errors: never echo the payload
        code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
        logger.error("social invoke %s failed: %s %s", payload.get("action"), type(e).__name__, code)
        raise BridgeError("could not reach the social publisher") from e
    raw = resp.get("Payload")
    body = raw.read() if hasattr(raw, "read") else (raw or b"")
    try:
        data = json.loads(body.decode("utf-8") if isinstance(body, bytes) else body or "{}")
    except ValueError:
        data = {}
    if resp.get("FunctionError"):
        logger.error("social %s raised: %s", payload.get("action"), str(data.get("errorType", ""))[:100])
        raise BridgeError("the social publisher failed")
    if not isinstance(data, dict):
        raise BridgeError("unexpected response from the social publisher")
    return data


def createContentPost(payload):
    """Returns the social response dict ({ok:true, postId, scheduleName}).
    Raises BridgeError when the call fails or social answers ok:false."""
    data = _invoke({"action": "createContentPost", **payload})
    if not data.get("ok"):
        errs = data.get("errors") or ([data["error"]] if data.get("error") else [])
        raise BridgeError("social publisher rejected the post: " + "; ".join(str(e) for e in errs)[:500])
    return data


def cancelContentPost(postId, contentRef):
    """Returns the social response dict. ok:true when cancelled or already
    gone; ok:false with `state` = published|publishing when it is too late.
    Raises BridgeError only when social could not be reached."""
    return _invoke({"action": "cancelContentPost", "postId": postId, "contentRef": contentRef})
