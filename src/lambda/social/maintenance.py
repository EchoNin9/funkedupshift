"""
Scheduled maintenance for the social scheduling module: a reconciliation
sweep (safety net for a lost/never-fired EventBridge one-shot schedule) plus
a daily heartbeat so operational silence itself is visible.
"""
import logging
from datetime import datetime, timedelta, timezone

from social import alerts, content_bridge, publisher, storage
from social.publishers import (
    VERIFY_NOT_PUBLISHED, VERIFY_PUBLISHED, VERIFY_UNKNOWN, PublishRequest, UnknownPublisherError, VerifyResult,
    getPublisher,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

DEFAULT_GRACE_MINUTES = 15

# A processing target is invisible to the overdue-pending sweep (it never
# carries statusKey), so it needs its own recovery path.
STUCK_PROCESSING_GRACE_MINUTES = 30  # updatedAt this stale -> its check schedule was likely lost
# Meta documents container validity as 24 hours after creation; past that
# the platform container can no longer be published to, no matter how many
# times we poll it.
CONTAINER_VALIDITY_HOURS = 24

# A target is 'publishing' only while one publisher invocation (max a few
# minutes) holds its claim; one this stale was abandoned mid-publish.
STALE_PUBLISHING_GRACE_MINUTES = 15
# A stale 'publishing' target whose outcome can't be verified (platform API
# down, or a platform without verifyPublished) is re-checked every sweep and
# only given up on -- marked failed -- after this long.
UNVERIFIED_PUBLISHING_GIVE_UP_HOURS = 24


def _isoNowUtc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _isoSinceHours(hours):
    when = datetime.now(timezone.utc) - timedelta(hours=hours)
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _notifyContentFailed(postId, error, parent=None):
    """Content Studio posts (parent.contentRef) learn about failures the
    sweep decides, too. Never raises."""
    try:
        if parent is None:
            parent = storage.getPost(postId)["parent"]
        content_bridge.notifyResult(parent, storage.STATUS_FAILED, error=error)
    except Exception:  # noqa: BLE001
        logger.exception("content failure callback for postId=%s failed", postId)


def _recoverStrandedContainers():
    """Two independent recovery checks for targets stuck in the non-terminal
    'processing' status (async-container publish in progress):

      - updatedAt stale (STUCK_PROCESSING_GRACE_MINUTES) -> its container-
        check schedule was probably lost; re-run checkContainer once to
        resume it.
      - containerCreatedAt past CONTAINER_VALIDITY_HOURS -> the platform
        container has expired and can never be published; mark the target
        failed and alert. Checked independently of updatedAt because
        containerCreatedAt is set once and never advances, so a target can
        look "fresh" by updatedAt while still sitting on an expired
        container.

    Order matters: stale targets are resumed first (a fresh scan for
    expired containers afterwards means one that just got resolved won't
    be double-counted as expired).
    """
    resumed = []

    staleTargets = storage.findStuckProcessingTargets(STUCK_PROCESSING_GRACE_MINUTES)
    for t in staleTargets:
        postId, targetPlatform, accountId = t["postId"], t["platform"], t["accountId"]
        checkCount = t.get("containerCheckCount", 1)
        publisher.checkContainer(postId, targetPlatform, accountId, checkCount)
        resumed.append({"postId": postId, "platform": targetPlatform, "accountId": accountId})

    expired = []
    expiredTargets = storage.findExpiredContainerTargets(CONTAINER_VALIDITY_HOURS)
    for t in expiredTargets:
        postId, targetPlatform, accountId = t["postId"], t["platform"], t["accountId"]
        lastError = f"Container expired (exceeded {CONTAINER_VALIDITY_HOURS}h validity window)"
        marked = storage.updateTargetStatus(
            postId, targetPlatform, accountId, storage.STATUS_FAILED,
            expectedNotStatus=(storage.STATUS_PUBLISHED, storage.STATUS_CANCELLED),
            lastError=lastError,
        )
        storage.rollupParentStatus(postId)
        if marked:
            _notifyContentFailed(postId, lastError)
        expired.append({"postId": postId, "platform": targetPlatform, "accountId": accountId})

    if expired:
        names = [f"{e['postId']}/{e['platform']}/{e['accountId']}" for e in expired]
        alerts.sendAlert(
            "Social reconcile: expired containers marked failed",
            f"{len(expired)} target(s) exceeded the {CONTAINER_VALIDITY_HOURS}h container validity "
            f"window: {', '.join(names)}",
        )

    return {"resumed": resumed, "expired": expired}


def _olderThanHours(iso, hours):
    try:
        when = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - when > timedelta(hours=hours)


def _verify(target):
    """Ask the target's publisher whether it actually went live. Read-only;
    never raises (any error -> VERIFY_UNKNOWN via the publisher default)."""
    try:
        PublisherClass = getPublisher(target["platform"])
        request = PublishRequest(
            accountId=target["accountId"], text="", media=[], links=[],
            overrides=target.get("overrides") or {},
        )
        return PublisherClass().verifyPublished(request, target.get("containerId") or "")
    except UnknownPublisherError as e:
        return VerifyResult(VERIFY_UNKNOWN, error=str(e))
    except Exception as e:  # noqa: BLE001
        logger.exception("verifyPublished crashed for postId=%s", target.get("postId"))
        return VerifyResult(VERIFY_UNKNOWN, error=type(e).__name__)


def _recoverStalePublishing():
    """Targets stuck in 'publishing': a publisher invocation claimed them
    (the initial publish, or checkContainer's processing -> publishing
    claim right before media_publish) and then died or timed out before
    recording the outcome. Neither the overdue-pending sweep (pending
    parents only) nor the processing sweeps see them.

    Each one is VERIFIED with the platform (read-only -- this never
    publishes, so it can't double-post):
      - published     -> mark published (+ permalink), notify Content Studio
      - not published -> mark failed + alert + notify; EXCEPT while the
                         parent is still 'pending' (the first publish attempt
                         died): the overdue-pending sweep that runs next
                         re-attempts it, now known to be safe
      - unknown       -> leave it for the next sweep; if the parent is still
                         'pending', the overdue-pending sweep keeps its
                         pre-existing behaviour; otherwise mark failed + alert
                         + notify after UNVERIFIED_PUBLISHING_GIVE_UP_HOURS.
    Every write is conditional on the target still being 'publishing' with
    the updatedAt read here, so a live invocation's own outcome wins."""
    published, failed, left = [], [], []
    for t in storage.findStalePublishingTargets(STALE_PUBLISHING_GRACE_MINUTES):
        postId, platform, accountId = t["postId"], t["platform"], t["accountId"]
        ref = {"postId": postId, "platform": platform, "accountId": accountId}
        parent = storage.getPost(postId)["parent"]
        if parent is None:
            continue
        parentPending = parent.get("status") == storage.STATUS_PENDING
        verdict = _verify(t)

        if verdict.state == VERIFY_PUBLISHED:
            if storage.resolveStalePublishingTarget(
                postId, platform, accountId, storage.STATUS_PUBLISHED, t.get("updatedAt"),
                permalink=verdict.permalink, platformPostId=verdict.platformPostId, lastError="",
            ):
                storage.rollupParentStatus(postId)
                content_bridge.notifyResult(
                    parent, storage.STATUS_PUBLISHED, permalink=verdict.permalink,
                    platformPostId=verdict.platformPostId,
                )
                published.append(ref)
            continue

        if parentPending:
            left.append(ref)  # the overdue-pending sweep below handles it
            continue
        if verdict.state == VERIFY_NOT_PUBLISHED:
            lastError = f"Publish was interrupted and nothing was published ({verdict.error})"
        elif _olderThanHours(t.get("updatedAt"), UNVERIFIED_PUBLISHING_GIVE_UP_HOURS):
            lastError = (f"Publish was interrupted and its outcome could not be verified for "
                         f"{UNVERIFIED_PUBLISHING_GIVE_UP_HOURS}h ({verdict.error}); check the account by hand")
        else:
            logger.warning("stale publishing target %s/%s/%s unverified: %s",
                           postId, platform, accountId, verdict.error)
            left.append(ref)
            continue
        lastError = lastError[:1000]
        if storage.resolveStalePublishingTarget(
            postId, platform, accountId, storage.STATUS_FAILED, t.get("updatedAt"), lastError=lastError,
        ):
            storage.rollupParentStatus(postId)
            _notifyContentFailed(postId, lastError, parent=parent)
            failed.append(dict(ref, error=lastError))

    if published or failed:
        lines = []
        if published:
            names = [f"{r['postId']}/{r['platform']}/{r['accountId']}" for r in published]
            lines.append(f"Recovered {len(published)} target(s) that had published: {', '.join(names)}")
        for r in failed:
            lines.append(f"Marked failed {r['postId']}/{r['platform']}/{r['accountId']}: {r['error']}")
        alerts.sendAlert("Social reconcile: targets stuck in 'publishing' resolved", "\n".join(lines))
    return {"published": published, "failed": failed, "left": left}


def _reconcile(graceMinutes=DEFAULT_GRACE_MINUTES):
    # First: targets abandoned mid-publish. Runs BEFORE the overdue-pending
    # sweep so a first attempt that did go live is marked published (and so
    # skipped) instead of being re-published by processPost.
    stalePublishing = _recoverStalePublishing()

    nowIso = _isoNowUtc()
    overdueParents = storage.findOverduePending(nowIso, graceMinutes)

    retriedPostIds = []
    cappedTargets = []

    for parent in overdueParents:
        postId = parent["postId"]
        post = storage.getPost(postId)
        targets = post["targets"]
        # A target that already burned all its attempts but is still not
        # terminal can happen if a prior publisher invocation crashed after
        # incrementAttempt/updateTargetStatus but before the parent rollup --
        # mark it failed directly rather than handing it back to
        # processPost(), which would just re-attempt it past the cap.
        overCap = [
            t for t in targets
            if t["status"] not in storage.TARGET_TERMINAL_STATUSES
            and t.get("attemptCount", 0) >= publisher.MAX_ATTEMPTS
        ]
        if overCap:
            for t in overCap:
                lastError = t.get("lastError") or "Exceeded retry attempts (reconciliation sweep)"
                storage.updateTargetStatus(
                    postId, t["platform"], t["accountId"], storage.STATUS_FAILED,
                    lastError=lastError,
                )
                cappedTargets.append({"postId": postId, "platform": t["platform"], "accountId": t["accountId"]})
                _notifyContentFailed(postId, lastError, parent=post["parent"] or parent)
            storage.rollupParentStatus(postId)
        else:
            publisher.processPost(postId)
            retriedPostIds.append(postId)

    if retriedPostIds or cappedTargets:
        lines = []
        if retriedPostIds:
            lines.append(f"Retried {len(retriedPostIds)} overdue post(s): {', '.join(retriedPostIds)}")
        if cappedTargets:
            names = [f"{t['postId']}/{t['platform']}/{t['accountId']}" for t in cappedTargets]
            lines.append(f"Marked {len(cappedTargets)} target(s) failed (exceeded retry cap): {', '.join(names)}")
        alerts.sendAlert("Social reconcile: overdue work found", "\n".join(lines))

    stranded = _recoverStrandedContainers()
    stuckProcessingCount = len(stranded["resumed"]) + len(stranded["expired"])

    counts = storage.countHeartbeat(_isoSinceHours(24))
    alerts.sendHeartbeat(
        "Social scheduler daily heartbeat",
        f"pending={counts['pending']} published_last_24h={counts['publishedLast24h']} "
        f"failed={counts['failed']} stuck_processing={stuckProcessingCount} "
        f"stuck_publishing_unresolved={len(stalePublishing['left'])}",
    )

    return {
        "ok": True,
        "overdueCount": len(overdueParents),
        "retried": retriedPostIds,
        "cappedFailed": cappedTargets,
        "resumedProcessing": stranded["resumed"],
        "expiredContainers": stranded["expired"],
        "stalePublishing": stalePublishing,
        "heartbeat": counts,
    }


def handler(event, context):
    event = event or {}
    job = event.get("job", "reconcile")
    if job == "reconcile":
        return _reconcile()
    logger.error("maintenance handler: unknown job=%s", job)
    return {"ok": False, "error": f"unknown job: {job}"}
