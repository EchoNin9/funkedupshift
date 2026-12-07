"""
Lambda handler for social publishing/scheduling.

Serves TWO invocation shapes from the same entrypoint:
  - API Gateway HTTP API v2 events (phase 4, socialApi Lambda routed through
    aws_apigatewayv2_api.main -- see infra/social.tf) -- detected via
    event["requestContext"]["http"], delegated to social/routes.py, which
    returns a full statusCode/body/headers envelope.
  - Direct invokes (phases 1-2, still used by scripts/social_schedule.py and
    scripts/social_invoke_bluesky.py) -- returns a plain dict, NEVER an API
    Gateway envelope. This path is unchanged by phase 4.

Default direct-invoke behaviour (no "action" key in the event) is the
phase-1 immediate-publish path, preserved verbatim. Phase 2 added an
"action" field for create/get/listMonth/cancel/retry against the
DynamoDB-backed scheduler -- those functions (_actionCreate etc.) are also
the shared core social/routes.py calls for the HTTP path, so business logic
lives in exactly one place.
"""
import base64
import logging
import re
import uuid
from datetime import datetime, timezone

from social import media, publisher, scheduling, secrets, storage
from social.publishers import PublishRequest, UnknownPublisherError, getPublisher

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


def _decodeMedia(media):
    """Event media items carry base64-encoded image bytes (JSON can't carry
    raw bytes); decode each item's "bytes" field before it reaches the
    publisher, which expects real bytes."""
    decoded = []
    for item in media or []:
        item = dict(item)
        raw = item.get("bytes")
        item["bytes"] = base64.b64decode(raw) if raw else b""
        decoded.append(item)
    return decoded


def _immediatePublish(event):
    """Phase-1 behaviour, unchanged: single-platform, synchronous publish."""
    accountId = event.get("accountId")
    platform = event.get("platform") or "bluesky"
    text = event.get("text") or ""
    media = _decodeMedia(event.get("media"))
    links = event.get("links") or []

    try:
        PublisherClass = getPublisher(platform)
    except UnknownPublisherError as e:
        return {"ok": False, "error": str(e)}

    pub = PublisherClass()
    request = PublishRequest(accountId=accountId, text=text, media=media, links=links)

    # Validate first -- never attempt to publish (i.e. never make an HTTP
    # call) if the request is invalid.
    errors = pub.validate(request)
    if errors:
        return {"ok": False, "errors": errors}

    result = pub.publish(request)
    return {
        "ok": result.ok,
        "permalink": result.permalink,
        "platformPostId": result.platformPostId,
        "error": result.error,
    }


# --- phase-2 scheduling actions ------------------------------------------------


def _actionCreate(event):
    """Validate every target via its publisher's validate() BEFORE writing
    anything, then write DDB, then create the EventBridge schedule (or
    publish immediately if scheduledAt is at/near now)."""
    text = event.get("text") or ""
    links = event.get("links") or []
    mediaKeys = event.get("mediaKeys") or []
    scheduledAt = event.get("scheduledAt")
    createdBy = event.get("createdBy") or ""
    accounts = event.get("accounts") or []  # [{"platform":, "accountId":, "overrides": {}}]

    if not scheduledAt:
        return {"ok": False, "error": "scheduledAt is required"}
    if not accounts:
        return {"ok": False, "error": "at least one account target is required"}

    allErrors = []
    for acc in accounts:
        try:
            PublisherClass = getPublisher(acc["platform"])
        except UnknownPublisherError as e:
            allErrors.append(str(e))
            continue
        overrideText = (acc.get("overrides") or {}).get("text", text)
        # Media BYTES aren't fetched at validation time (they're referenced by
        # S3 key and pulled lazily at publish time), but the media LIST must
        # still reflect what was attached: Instagram requires at least one
        # item, so passing media=[] here made every Instagram post
        # unschedulable regardless of what the caller attached.
        #
        # Descriptors carry the key and a mime type guessed from the
        # extension -- enough for count and type rules (e.g. Instagram's
        # JPEG-only images) to run at schedule time. Size and aspect-ratio
        # checks need real bytes and are skipped here; both validators read
        # "bytes" defensively and treat a missing value as size 0.
        mediaForValidation = [
            {"key": key, "mimeType": publisher._guessMimeType(key), "alt": ""}
            for key in mediaKeys
        ]
        request = PublishRequest(
            accountId=acc["accountId"], text=overrideText, media=mediaForValidation, links=links
        )
        allErrors.extend(PublisherClass().validate(request))
    if allErrors:
        return {"ok": False, "errors": allErrors}

    postId = event.get("postId") or uuid.uuid4().hex

    try:
        outcome = scheduling.createOneShot(postId, scheduledAt)
    except Exception as e:
        logger.exception("createOneShot failed for postId=%s", postId)
        return {"ok": False, "error": f"Could not create schedule: {e}"}

    try:
        post = storage.createPost(
            postId=postId,
            text=text,
            mediaKeys=mediaKeys,
            links=links,
            scheduledAt=scheduledAt,
            createdBy=createdBy,
            targets=accounts,
            scheduleName=outcome.get("scheduleName") or "",
        )
    except storage.PostAlreadyExistsError as e:
        return {"ok": False, "error": str(e)}

    if outcome.get("immediate"):
        publishResult = publisher.processPost(postId)
        return {"ok": True, "postId": postId, "immediate": True, "publishResult": publishResult}

    return {
        "ok": True,
        "postId": postId,
        "immediate": False,
        "scheduleName": outcome.get("scheduleName"),
        "post": post,
    }


def _actionGet(event):
    postId = event.get("postId")
    if not postId:
        return {"ok": False, "error": "postId is required"}
    post = storage.getPost(postId)
    if post["parent"] is None:
        return {"ok": False, "error": "not found"}
    return {"ok": True, "post": post}


def _actionListMonth(event):
    monthKey = event.get("month")
    if not monthKey:
        return {"ok": False, "error": "month is required"}
    return {"ok": True, "items": storage.listPostsByMonth(monthKey)}


def _actionCancel(event):
    postId = event.get("postId")
    if not postId:
        return {"ok": False, "error": "postId is required"}
    post = storage.getPost(postId)
    if post["parent"] is None:
        return {"ok": False, "error": "not found"}

    scheduleName = post["parent"].get("scheduleName")
    if scheduleName:
        try:
            scheduling.cancelOneShot(scheduleName)
        except Exception as e:
            logger.exception("cancelOneShot failed for postId=%s", postId)
            return {"ok": False, "error": f"Could not cancel schedule: {e}"}

    updated = storage.cancelPost(postId)
    return {"ok": True, "postId": postId, "post": updated}


def _actionRetry(event):
    """Reset one failed target back to pending and republish the whole post
    now (processPost skips every other target -- it's already terminal or
    still legitimately pending -- so this only touches the target being
    retried)."""
    postId = event.get("postId")
    platform = event.get("platform")
    accountId = event.get("accountId")
    if not (postId and platform and accountId):
        return {"ok": False, "error": "postId, platform, and accountId are required"}

    post = storage.getPost(postId)
    if post["parent"] is None:
        return {"ok": False, "error": "not found"}

    target = next(
        (t for t in post["targets"] if t["platform"] == platform and t["accountId"] == accountId), None
    )
    if target is None:
        return {"ok": False, "error": "target not found"}
    if target["status"] != storage.STATUS_FAILED:
        return {"ok": False, "error": f"target is not in a failed state (status={target['status']})"}

    storage.updateTargetStatus(postId, platform, accountId, storage.STATUS_PENDING, lastError="")

    result = publisher.processPost(postId)
    return {"ok": True, "postId": postId, "publishResult": result}


# --- Content Studio actions (JIN-13) ---------------------------------------------
#
# Invoked ONLY by the content Lambda (its role may lambda:InvokeFunction this
# function; API Gateway events never reach _ACTIONS because they carry
# requestContext.http). The content Lambda has already authorised the owner
# and assigned the slot; these actions re-validate everything they write.

_CONTENT_POST_ID_RE = re.compile(r"[0-9a-f]{32}")
_CONTENT_ID_RE = re.compile(r"[0-9A-Za-z-]{1,64}")
_SOCIAL_ACCOUNT_ID_RE = re.compile(r"[0-9A-Za-z._-]{1,64}")
_IG_USER_ID_RE = re.compile(r"\d{1,32}")
CONTENT_MEDIA_TYPES = ("REELS", "CAROUSEL", "IMAGE", "STORIES")


def _contentRef(event):
    ref = event.get("contentRef") if isinstance(event.get("contentRef"), dict) else {}
    out = {k: str(ref.get(k) or "") for k in ("ownerSub", "accountId", "draftId")}
    if not all(_CONTENT_ID_RE.fullmatch(v) for v in out.values()):
        return None
    return out


def _actionCreateContentPost(event):
    """Schedule one Instagram post for a Content Studio draft.

    event: {postId (32 hex), scheduledAt (UTC ISO), createdBy, contentRef
    {ownerSub, accountId, draftId}, target {kind: "content", igUserId} |
    {kind: "social", socialAccountId}, format, caption, mediaKeys
    (content bucket, under content/{ownerSub}/), isAiGenerated}.
    Never publishes synchronously: a scheduledAt under the EventBridge lead
    is rejected (content picks the slot, so this means a clock/latency
    problem -- publishing while content still thinks the draft is
    'approved' would lose the result callback)."""
    postId = str(event.get("postId") or "")
    if not _CONTENT_POST_ID_RE.fullmatch(postId):
        return {"ok": False, "error": "postId must be 32 lowercase hex characters"}
    ref = _contentRef(event)
    if ref is None:
        return {"ok": False, "error": "contentRef {ownerSub, accountId, draftId} is required"}
    scheduledAt = str(event.get("scheduledAt") or "")
    try:
        when = scheduling._parseIsoToUtc(scheduledAt)
    except ValueError:
        return {"ok": False, "error": "scheduledAt must be an ISO-8601 timestamp"}
    if (when - datetime.now(timezone.utc)).total_seconds() < scheduling.MIN_LEAD_SECONDS:
        return {"ok": False, "error": f"scheduledAt must be at least {scheduling.MIN_LEAD_SECONDS}s in the future"}

    fmt = event.get("format")
    if fmt not in CONTENT_MEDIA_TYPES:
        return {"ok": False, "error": f"format must be one of {', '.join(CONTENT_MEDIA_TYPES)}"}
    overrides = {"igMediaType": fmt, "isAiGenerated": event.get("isAiGenerated") is True}

    target = event.get("target") if isinstance(event.get("target"), dict) else {}
    kind = target.get("kind")
    if kind == "content":
        igUserId = str(target.get("igUserId") or "")
        if not _IG_USER_ID_RE.fullmatch(igUserId):
            return {"ok": False, "error": "target.igUserId must be digits"}
        accountId = secrets.contentAccountKey(ref["ownerSub"], ref["accountId"])
        overrides["igUserId"] = igUserId
    elif kind == "social":
        accountId = str(target.get("socialAccountId") or "")
        if not _SOCIAL_ACCOUNT_ID_RE.fullmatch(accountId):
            return {"ok": False, "error": "target.socialAccountId is invalid"}
    else:
        return {"ok": False, "error": "target.kind must be 'content' or 'social'"}

    mediaKeys = event.get("mediaKeys")
    prefix = f"content/{ref['ownerSub']}/"
    if (
        not isinstance(mediaKeys, list) or not mediaKeys
        or not all(isinstance(k, str) and k.startswith(prefix) and ".." not in k for k in mediaKeys)
    ):
        return {"ok": False, "error": f"mediaKeys must be a non-empty list of keys under {prefix}"}
    caption = event.get("caption") or ""
    if not isinstance(caption, str):
        return {"ok": False, "error": "caption must be a string"}

    PublisherClass = getPublisher("instagram")
    request = PublishRequest(
        accountId=accountId, text=caption, links=[], overrides=overrides,
        media=[{"key": k, "mimeType": publisher._guessMimeType(k), "alt": ""} for k in mediaKeys],
    )
    errors = PublisherClass().validate(request)
    if errors:
        return {"ok": False, "errors": errors}

    # The post is written BEFORE its schedule, with attribute_not_exists:
    # a cancelContentPost that ran first (e.g. content's invoke timed out
    # and its cleanup cancel landed in another container) left a cancelled
    # tombstone under this postId, so this create fails and nothing is
    # scheduled. A cancel landing after this put finds the post and cancels
    # it; a schedule created afterwards then fires on cancelled targets.
    scheduleName = scheduling.scheduleNameFor(postId)
    try:
        storage.createPost(
            postId=postId,
            text=caption,
            mediaKeys=mediaKeys,
            links=[],
            scheduledAt=scheduledAt,
            createdBy=str(event.get("createdBy") or f"content:{ref['ownerSub']}"),
            targets=[{"platform": "instagram", "accountId": accountId, "overrides": overrides}],
            scheduleName=scheduleName,
            extra={"contentRef": ref, "mediaSource": media.MEDIA_SOURCE_CONTENT},
        )
    except storage.PostAlreadyExistsError:
        return {"ok": False, "error": "this post already exists or was cancelled"}
    except Exception as e:
        logger.exception("createPost failed for content postId=%s", postId)
        _cancelStoredContentPost(postId)  # a partial write must never publish
        return {"ok": False, "error": f"Could not store the post: {type(e).__name__}"}

    try:
        outcome = scheduling.createOneShot(postId, scheduledAt)
    except Exception as e:
        logger.exception("createOneShot failed for content postId=%s", postId)
        try:
            scheduling.cancelOneShot(scheduleName)  # in case it exists after all
        except Exception:  # noqa: BLE001
            logger.exception("cleanup cancelOneShot failed for content postId=%s", postId)
        _cancelStoredContentPost(postId)
        return {"ok": False, "error": f"Could not create schedule: {type(e).__name__}"}
    if outcome.get("immediate"):  # lead shrank between the check and here
        _cancelStoredContentPost(postId)
        return {"ok": False, "error": "scheduledAt is too close to now; pick a later slot"}
    return {"ok": True, "postId": postId, "scheduleName": scheduleName, "scheduledAt": scheduledAt}


def _cancelStoredContentPost(postId):
    """Cleanup after a failed createContentPost: the stored post (if any)
    is cancelled so neither a stray schedule nor the overdue sweep can
    publish it -- the content side treats an ok:false create as 'nothing
    scheduled'. Never raises."""
    try:
        storage.cancelPost(postId)
    except Exception:  # noqa: BLE001
        logger.exception("cleanup cancelPost failed for content postId=%s", postId)


_CANCELLABLE = (storage.STATUS_PENDING, storage.STATUS_PROCESSING)


def _actionCancelContentPost(event):
    """Cancel a Content Studio post: delete its schedule (a fired/missing
    schedule is fine) and cancel its targets -- including a 'processing'
    one, whose container-check schedule then finds it terminal and stops.
    ok:true when cancelled or already gone/failed; ok:false + state when it
    is too late (published / publishing right now)."""
    postId = str(event.get("postId") or "")
    ref = _contentRef(event)
    if not _CONTENT_POST_ID_RE.fullmatch(postId) or ref is None:
        return {"ok": False, "error": "postId and contentRef are required"}
    post = storage.getPost(postId)
    parent = post["parent"]
    if parent is None:
        # Nothing stored (yet): leave a cancelled tombstone so a create for
        # this postId that is still in flight can never write it later.
        if storage.putCancelTombstone(postId, createdBy=f"content:{ref['ownerSub']}", extra={"contentRef": ref}):
            return {"ok": True, "postId": postId, "notFound": True}
        post = storage.getPost(postId)  # the create landed just now
        parent = post["parent"]
        if parent is None:
            return {"ok": False, "postId": postId, "error": "post state unknown; retry"}
    pref = parent.get("contentRef") or {}
    if pref.get("ownerSub") != ref["ownerSub"] or pref.get("draftId") != ref["draftId"]:
        return {"ok": False, "error": "not a Content Studio post for this draft"}
    if parent.get("tombstone"):
        return {"ok": True, "postId": postId, "notFound": True}

    def tooLate(targets):
        for state in (storage.STATUS_PUBLISHED, storage.STATUS_PUBLISHING):
            if any(t["status"] == state for t in targets):
                return {"ok": False, "postId": postId, "state": state}
        return None

    late = tooLate(post["targets"])
    if late:
        return late
    try:
        scheduling.cancelOneShot(parent.get("scheduleName") or scheduling.scheduleNameFor(postId))
    except Exception as e:
        logger.exception("cancelOneShot failed for content postId=%s", postId)
        return {"ok": False, "postId": postId, "error": f"Could not cancel schedule: {type(e).__name__}"}
    for t in post["targets"]:
        if t["status"] in _CANCELLABLE and not storage.cancelTargetIfStatusIn(
            postId, t["platform"], t["accountId"], _CANCELLABLE
        ):
            # Claimed by a publisher between our read and the write.
            return tooLate(storage.getPost(postId)["targets"]) or {
                "ok": False, "postId": postId, "state": storage.STATUS_PUBLISHING,
            }
    storage.updateParentStatus(postId, storage.STATUS_CANCELLED)
    return {"ok": True, "postId": postId, "cancelled": True}


_ACTIONS = {
    "create": _actionCreate,
    "get": _actionGet,
    "listMonth": _actionListMonth,
    "cancel": _actionCancel,
    "retry": _actionRetry,
    "createContentPost": _actionCreateContentPost,
    "cancelContentPost": _actionCancelContentPost,
}


def handler(event, context):
    event = event or {}

    # API Gateway HTTP API v2 events always carry requestContext.http;
    # direct invokes (scripts, EventBridge-adjacent callers) never do.
    if event.get("requestContext", {}).get("http"):
        from social import routes
        return routes.route(event)

    action = event.get("action")
    if not action:
        return _immediatePublish(event)

    fn = _ACTIONS.get(action)
    if fn is None:
        return {"ok": False, "error": f"unknown action: {action}"}
    return fn(event)
