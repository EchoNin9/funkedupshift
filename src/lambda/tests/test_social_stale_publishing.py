"""JIN-30 (PR #211 review M3): recovery of social targets stuck in
'publishing' -- a publisher invocation claimed the target (initial publish,
or checkContainer's processing -> publishing claim right before
media_publish) and died before recording the outcome. The sweep VERIFIES
with the platform (read-only) and never publishes. Also: the Content Studio
cancel tombstone storage helper. No network, no AWS."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from social import alerts, content_bridge, maintenance, publisher, storage
from social.publishers import VERIFY_NOT_PUBLISHED, VERIFY_PUBLISHED, VERIFY_UNKNOWN, VerifyResult
from social.publishers.base import PublishRequest
from social.publishers.bluesky import BlueskyPublisher
from social.publishers.instagram import InstagramPublisher
from tests.test_social_instagram import _httpError

POST_ID = "0123456789abcdef0123456789abcdef"
OWNER = "11111111-aaaa-4aaa-8aaa-111111111111"
REF = {"ownerSub": OWNER, "accountId": "99999999-9999-4999-8999-999999999999",
       "draftId": "88888888-8888-4888-8888-888888888888"}


def _iso(dt):
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _ago(**kw):
    return _iso(datetime.now(timezone.utc) - timedelta(**kw))


def _target(containerId="c1", updatedAt=None, platform="instagram", accountId="funkedupshift"):
    return {
        "PK": f"POST#{POST_ID}", "SK": f"TARGET#{platform}#{accountId}", "entityType": "socialTarget",
        "postId": POST_ID, "platform": platform, "accountId": accountId, "status": "publishing",
        "containerId": containerId, "updatedAt": updatedAt or _ago(minutes=20), "overrides": {},
    }


def _parent(status="publishing", contentRef=None):
    p = {"PK": f"POST#{POST_ID}", "SK": "META", "postId": POST_ID, "status": status, "scheduleName": "s"}
    if contentRef:
        p["contentRef"] = dict(contentRef)
    return p


class _Verifier:
    """Publisher class stand-in: returns a scripted verdict and fails the
    test if anything tries to publish."""

    def __init__(self, verdict):
        self.verdict = verdict
        self.requests = []

    def __call__(self):
        return self

    def verifyPublished(self, request, containerId):
        self.requests.append((request, containerId))
        return self.verdict

    def publish(self, *a, **kw):
        raise AssertionError("the stale-publishing sweep must never publish")

    checkPending = publish


def _sweep(targets, parent, verdict, resolved=True):
    verifier = _Verifier(verdict)
    with patch.object(storage, "findStalePublishingTargets", return_value=targets) as find, \
         patch.object(storage, "getPost", return_value={"parent": parent, "targets": targets}), \
         patch.object(storage, "resolveStalePublishingTarget", return_value=resolved) as resolve, \
         patch.object(storage, "rollupParentStatus", return_value="x") as rollup, \
         patch.object(maintenance, "getPublisher", return_value=verifier), \
         patch.object(content_bridge, "notifyResult") as notify, \
         patch.object(publisher, "processPost", side_effect=AssertionError("no republish")), \
         patch.object(publisher, "checkContainer", side_effect=AssertionError("no republish")), \
         patch.object(alerts, "sendAlert") as alert:
        out = maintenance._recoverStalePublishing()
    find.assert_called_once_with(maintenance.STALE_PUBLISHING_GRACE_MINUTES)
    return out, resolve, rollup, notify, alert, verifier


# --- the sweep ---------------------------------------------------------------------------


def test_admin_post_that_did_publish_is_marked_published_not_republished():
    t = _target()
    out, resolve, rollup, notify, alert, verifier = _sweep(
        [t], _parent(), VerifyResult(VERIFY_PUBLISHED, permalink="https://www.instagram.com/p/x/", platformPostId="c1"))
    resolve.assert_called_once_with(
        POST_ID, "instagram", "funkedupshift", "published", t["updatedAt"],
        permalink="https://www.instagram.com/p/x/", platformPostId="c1", lastError="")
    rollup.assert_called_once_with(POST_ID)
    # notifyResult is a no-op for admin posts (no contentRef) -- still called uniformly.
    assert notify.call_args.args[1] == "published"
    assert out["published"] and not out["failed"]
    assert verifier.requests[0][1] == "c1"
    alert.assert_called_once()


def test_admin_post_that_did_not_publish_is_failed_and_alerted():
    out, resolve, rollup, notify, alert, _ = _sweep(
        [_target()], _parent(), VerifyResult(VERIFY_NOT_PUBLISHED, error="Instagram container status FINISHED"))
    args, kw = resolve.call_args
    assert args[3] == "failed" and "nothing was published" in kw["lastError"]
    rollup.assert_called_once_with(POST_ID)
    assert out["failed"] and not out["published"]
    assert "publishing" in alert.call_args.args[0]


def test_content_post_did_publish_reports_published_to_content():
    parent = _parent(contentRef=REF)
    _, _, _, notify, _, _ = _sweep(
        [_target(accountId=f"content:{OWNER}:x")], parent,
        VerifyResult(VERIFY_PUBLISHED, permalink="https://www.instagram.com/reel/r/", platformPostId="c1"))
    notify.assert_called_once_with(parent, "published", permalink="https://www.instagram.com/reel/r/",
                                   platformPostId="c1")


def test_content_post_not_published_reports_failed_to_content():
    parent = _parent(contentRef=REF)
    _, _, _, notify, alert, _ = _sweep(
        [_target(accountId=f"content:{OWNER}:x")], parent, VerifyResult(VERIFY_NOT_PUBLISHED, error="x"))
    assert notify.call_args.args[:2] == (parent, "failed")
    assert "nothing was published" in notify.call_args.kwargs["error"]
    alert.assert_called_once()


def test_content_callback_really_reaches_the_content_lambda(monkeypatch):
    """End-to-end through the real content_bridge (fake Lambda client)."""
    lam = MagicMock()
    monkeypatch.setattr(content_bridge, "_client", lambda: lam)
    monkeypatch.setattr(content_bridge, "CONTENT_API_FUNCTION", "fus-content-api")
    parent = _parent(contentRef=REF)
    verifier = _Verifier(VerifyResult(VERIFY_NOT_PUBLISHED, error="x"))
    with patch.object(storage, "findStalePublishingTargets", return_value=[_target()]), \
         patch.object(storage, "getPost", return_value={"parent": parent, "targets": []}), \
         patch.object(storage, "resolveStalePublishingTarget", return_value=True), \
         patch.object(storage, "rollupParentStatus"), \
         patch.object(maintenance, "getPublisher", return_value=verifier), \
         patch.object(alerts, "sendAlert"):
        maintenance._recoverStalePublishing()
    ev = json.loads(lam.invoke.call_args.kwargs["Payload"])
    assert ev["status"] == "failed" and ev["postId"] == POST_ID and ev["contentRef"] == REF


def test_pending_parent_not_published_is_left_for_the_overdue_sweep():
    """First publish attempt died: the overdue-pending sweep re-attempts it
    (pre-existing behaviour), now known to be safe."""
    out, resolve, _, notify, alert, _ = _sweep(
        [_target()], _parent(status="pending"), VerifyResult(VERIFY_NOT_PUBLISHED, error="x"))
    resolve.assert_not_called()
    notify.assert_not_called()
    alert.assert_not_called()
    assert out["left"] and not out["failed"]


def test_pending_parent_that_did_publish_is_marked_published_so_it_is_not_reposted():
    out, resolve, _, _, _, _ = _sweep(
        [_target()], _parent(status="pending"), VerifyResult(VERIFY_PUBLISHED, platformPostId="c1"))
    assert resolve.call_args.args[3] == "published"
    assert out["published"]


def test_unverifiable_target_is_retried_until_the_give_up_window():
    out, resolve, _, notify, alert, _ = _sweep(
        [_target(updatedAt=_ago(hours=2))], _parent(), VerifyResult(VERIFY_UNKNOWN, error="Graph API 500"))
    resolve.assert_not_called()
    notify.assert_not_called()
    alert.assert_not_called()
    assert out["left"]


def test_unverifiable_target_is_failed_after_the_give_up_window():
    out, resolve, _, notify, alert, _ = _sweep(
        [_target(updatedAt=_ago(hours=maintenance.UNVERIFIED_PUBLISHING_GIVE_UP_HOURS + 1))], _parent(),
        VerifyResult(VERIFY_UNKNOWN, error="Graph API 500"))
    assert resolve.call_args.args[3] == "failed"
    assert "could not be verified" in resolve.call_args.kwargs["lastError"]
    alert.assert_called_once()
    assert out["failed"]


def test_lost_condition_means_a_live_invocation_won_and_nothing_is_reported():
    out, resolve, rollup, notify, alert, _ = _sweep(
        [_target()], _parent(), VerifyResult(VERIFY_PUBLISHED, platformPostId="c1"), resolved=False)
    resolve.assert_called_once()
    rollup.assert_not_called()
    notify.assert_not_called()
    alert.assert_not_called()
    assert out == {"published": [], "failed": [], "left": []}


def test_reconcile_runs_the_publishing_sweep_before_the_overdue_sweep():
    order = []
    with patch.object(maintenance, "_recoverStalePublishing",
                      side_effect=lambda: order.append("stale") or {"published": [], "failed": [], "left": []}), \
         patch.object(storage, "findOverduePending", side_effect=lambda *a: order.append("overdue") or []), \
         patch.object(storage, "findStuckProcessingTargets", return_value=[]), \
         patch.object(storage, "findExpiredContainerTargets", return_value=[]), \
         patch.object(storage, "countHeartbeat", return_value={"pending": 0, "publishedLast24h": 0, "failed": 0}), \
         patch.object(alerts, "sendHeartbeat") as hb:
        out = maintenance._reconcile()
    assert order == ["stale", "overdue"]
    assert "stalePublishing" in out
    assert "stuck_publishing_unresolved=0" in hb.call_args.args[1]


# --- Instagram verifyPublished (read-only) ---------------------------------------------------


def _ig(statusCode=None, error=None):
    pub = InstagramPublisher()
    pub._getContainerStatus = MagicMock(side_effect=error) if error else MagicMock(return_value=(statusCode, None))
    pub._fetchPermalinkSafe = MagicMock(return_value="https://www.instagram.com/p/z/")
    pub._mediaPublish = MagicMock(side_effect=AssertionError("must never publish"))
    pub._post = MagicMock(side_effect=AssertionError("must never POST"))
    return pub


_REQ = PublishRequest(accountId="funkedupshift", text="", media=[], links=[])


@pytest.fixture
def creds():
    with patch("social.publishers.instagram.getInstagramCredentials", return_value=("17841400000000001", "tok")):
        yield


def test_ig_verify_published_container(creds):
    pub = _ig("PUBLISHED")
    v = pub.verifyPublished(_REQ, "c1")
    assert v.state == VERIFY_PUBLISHED and v.platformPostId == "c1" and v.permalink.startswith("https://")


@pytest.mark.parametrize("code", ["FINISHED", "IN_PROGRESS", "ERROR", "EXPIRED"])
def test_ig_verify_unpublished_container(creds, code):
    assert _ig(code).verifyPublished(_REQ, "c1").state == VERIFY_NOT_PUBLISHED


def test_ig_verify_no_container_or_unassembled_carousel_is_not_published(creds):
    pub = _ig("PUBLISHED")
    assert pub.verifyPublished(_REQ, "").state == VERIFY_NOT_PUBLISHED
    carousel = json.dumps({"childIds": ["a", "b"], "videoChildIds": ["b"]})
    assert pub.verifyPublished(_REQ, carousel).state == VERIFY_NOT_PUBLISHED
    pub._getContainerStatus.assert_not_called()


def test_ig_verify_api_error_is_unknown(creds):
    assert _ig(error=_httpError(500, "boom")).verifyPublished(_REQ, "c1").state == VERIFY_UNKNOWN
    assert _ig("WEIRD").verifyPublished(_REQ, "c1").state == VERIFY_UNKNOWN


def test_bluesky_default_verify_is_unknown():
    assert BlueskyPublisher().verifyPublished(_REQ, "").state == VERIFY_UNKNOWN


# --- storage helpers ------------------------------------------------------------------------


def _condFailed():
    return ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")


def test_resolve_stale_publishing_is_conditional_on_status_and_updated_at():
    table = MagicMock()
    with patch.object(storage, "_tbl", return_value=table):
        assert storage.resolveStalePublishingTarget(POST_ID, "instagram", "a", "published", "T0",
                                                    permalink="p", platformPostId="m", lastError="") is True
    kw = table.update_item.call_args.kwargs
    assert kw["ConditionExpression"] == "#s = :pub AND updatedAt = :seen"
    assert kw["ExpressionAttributeValues"][":pub"] == "publishing"
    assert kw["ExpressionAttributeValues"][":seen"] == "T0"
    assert kw["ExpressionAttributeValues"][":s"] == "published"
    assert "permalink = :permalink" in kw["UpdateExpression"]
    table.update_item.side_effect = _condFailed()
    with patch.object(storage, "_tbl", return_value=table):
        assert storage.resolveStalePublishingTarget(POST_ID, "instagram", "a", "failed", "T0", lastError="x") is False


def test_find_stale_publishing_targets_scans_publishing_only_and_paginates():
    table = MagicMock()
    table.scan.side_effect = [{"Items": [{"a": 1}], "LastEvaluatedKey": {"k": 1}}, {"Items": [{"b": 2}]}]
    with patch.object(storage, "_tbl", return_value=table):
        assert storage.findStalePublishingTargets(15) == [{"a": 1}, {"b": 2}]
    from boto3.dynamodb.conditions import ConditionExpressionBuilder
    built = ConditionExpressionBuilder().build_expression(table.scan.call_args_list[0].kwargs["FilterExpression"])
    assert "publishing" in built.attribute_value_placeholders.values()


def test_cancel_tombstone_is_conditional_and_stays_out_of_the_gsis():
    table = MagicMock()
    with patch.object(storage, "_tbl", return_value=table):
        assert storage.putCancelTombstone(POST_ID, createdBy="content:x", extra={"contentRef": REF}) is True
    kw = table.put_item.call_args.kwargs
    assert kw["ConditionExpression"] == "attribute_not_exists(PK)"
    item = kw["Item"]
    assert item["status"] == "cancelled" and item["tombstone"] is True and item["contentRef"] == REF
    assert "statusKey" not in item and "monthKey" not in item
    table.put_item.side_effect = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
    with patch.object(storage, "_tbl", return_value=table):
        assert storage.putCancelTombstone(POST_ID) is False
