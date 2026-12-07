"""JIN-13: the social module's side of Content Studio publishing --
createContentPost / cancelContentPost direct-invoke actions, per-user
content-account credentials, explicit Instagram media types (STORIES etc.)
and is_ai_generated, the publish-result callback to content, and the
token-expired / 24h-quota failure paths. No network, no AWS."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from social import alerts, content_bridge, handler, maintenance, media, publisher, scheduling, secrets, storage
from social.publishers.base import PublishRequest, PublishResult
from social.publishers.instagram import InstagramPublisher
from tests.test_social_instagram import _httpError, _jpegItem, _mockResponse, _mp4Item, _quotaOk

OWNER = "11111111-aaaa-4aaa-8aaa-111111111111"
ACCOUNT = "99999999-9999-4999-8999-999999999999"
DRAFT = "88888888-8888-4888-8888-888888888888"
POST_ID = "0123456789abcdef0123456789abcdef"
REF = {"ownerSub": OWNER, "accountId": ACCOUNT, "draftId": DRAFT}
CONTENT_KEY = f"content:{OWNER}:{ACCOUNT}"
TOKEN = "EAAGcontentTOKENvalue987"


def _future(minutes=60):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _createEvent(**kw):
    ev = {
        "action": "createContentPost",
        "postId": POST_ID,
        "scheduledAt": _future(),
        "createdBy": f"content:{OWNER}",
        "contentRef": dict(REF),
        "target": {"kind": "content", "igUserId": "17841400000000001"},
        "format": "REELS",
        "caption": "Fresh drop\n\n#funk",
        "mediaKeys": [f"content/{OWNER}/{DRAFT}/reel.mp4"],
        "isAiGenerated": True,
    }
    ev.update(kw)
    return ev


# --- createContentPost -----------------------------------------------------------------


def test_create_content_post_schedules_and_stores_with_content_ref():
    calls = []
    name = scheduling.scheduleNameFor(POST_ID)
    with patch.object(scheduling, "createOneShot", side_effect=lambda *a: calls.append("schedule") or
                      {"immediate": False, "scheduleName": name}) as cs, \
         patch.object(storage, "createPost", side_effect=lambda **kw: calls.append("store")) as cp:
        out = handler.handler(_createEvent(), None)
    assert out["ok"] is True and out["postId"] == POST_ID and out["scheduleName"] == name
    cs.assert_called_once()
    # JIN-30 M1: the post is stored BEFORE its schedule exists.
    assert calls == ["store", "schedule"]
    kw = cp.call_args.kwargs
    assert kw["postId"] == POST_ID and kw["scheduleName"] == name
    assert kw["targets"] == [{
        "platform": "instagram", "accountId": CONTENT_KEY,
        "overrides": {"igMediaType": "REELS", "isAiGenerated": True, "igUserId": "17841400000000001"},
    }]
    assert kw["extra"] == {"contentRef": REF, "mediaSource": "content"}
    assert kw["mediaKeys"] == [f"content/{OWNER}/{DRAFT}/reel.mp4"]


def test_create_content_post_social_target_uses_admin_account():
    with patch.object(scheduling, "createOneShot", return_value={"immediate": False, "scheduleName": "s"}), \
         patch.object(storage, "createPost") as cp:
        out = handler.handler(_createEvent(target={"kind": "social", "socialAccountId": "funkedupshift"}), None)
    assert out["ok"] is True
    target = cp.call_args.kwargs["targets"][0]
    assert target["accountId"] == "funkedupshift" and "igUserId" not in target["overrides"]


@pytest.mark.parametrize("override,needle", [
    ({"postId": "not-hex"}, "postId"),
    ({"contentRef": {"ownerSub": "a/b", "accountId": ACCOUNT, "draftId": DRAFT}}, "contentRef"),
    ({"mediaKeys": ["content/someone-else/x.mp4"]}, "mediaKeys"),
    ({"mediaKeys": [f"content/{OWNER}/../x.mp4"]}, "mediaKeys"),
    ({"mediaKeys": []}, "mediaKeys"),
    ({"format": "VIDEO"}, "format"),
    ({"target": {"kind": "content", "igUserId": "abc"}}, "igUserId"),
    ({"target": {"kind": "other"}}, "target.kind"),
    ({"scheduledAt": "2020-01-01T00:00:00Z"}, "future"),
    ({"scheduledAt": "nope"}, "ISO"),
])
def test_create_content_post_rejects_bad_input_before_writing(override, needle):
    with patch.object(scheduling, "createOneShot") as cs, patch.object(storage, "createPost") as cp:
        out = handler.handler(_createEvent(**override), None)
    assert out["ok"] is False and needle in out["error"]
    cs.assert_not_called()
    cp.assert_not_called()


def test_create_content_post_runs_instagram_validation():
    with patch.object(scheduling, "createOneShot") as cs:
        out = handler.handler(_createEvent(format="REELS", mediaKeys=[f"content/{OWNER}/{DRAFT}/a.jpg"]), None)
    assert out["ok"] is False and any("REELS" in e for e in out["errors"])
    cs.assert_not_called()


def test_create_content_post_store_failure_schedules_nothing():
    with patch.object(scheduling, "createOneShot") as cs, \
         patch.object(storage, "createPost", side_effect=RuntimeError("ddb down")), \
         patch.object(storage, "cancelPost") as cancelPost:
        out = handler.handler(_createEvent(), None)
    assert out["ok"] is False and "store" in out["error"]
    cs.assert_not_called()
    cancelPost.assert_called_once_with(POST_ID)  # a partial write must never publish


def test_create_content_post_schedule_failure_cancels_the_stored_post():
    with patch.object(storage, "createPost"), \
         patch.object(scheduling, "createOneShot", side_effect=RuntimeError("scheduler down")), \
         patch.object(scheduling, "cancelOneShot") as cancelSched, \
         patch.object(storage, "cancelPost") as cancelPost:
        out = handler.handler(_createEvent(), None)
    assert out["ok"] is False and "schedule" in out["error"]
    cancelSched.assert_called_once_with(scheduling.scheduleNameFor(POST_ID))
    cancelPost.assert_called_once_with(POST_ID)


def test_create_content_post_refuses_a_postid_that_was_already_cancelled():
    """JIN-30 M1: content's cleanup cancel landed first (tombstone) -> the
    late create fails its conditional put and schedules nothing."""
    with patch.object(storage, "createPost", side_effect=storage.PostAlreadyExistsError("x")), \
         patch.object(scheduling, "createOneShot") as cs:
        out = handler.handler(_createEvent(), None)
    assert out["ok"] is False and "cancelled" in out["error"]
    cs.assert_not_called()


# --- cancelContentPost -----------------------------------------------------------------


def _post(targetStatus="pending", ref=None, scheduleName="social-post-x"):
    return {
        "parent": {"postId": POST_ID, "scheduleName": scheduleName, "contentRef": ref or dict(REF)},
        "targets": [{"platform": "instagram", "accountId": CONTENT_KEY, "status": targetStatus}],
    }


def _cancelEvent(**kw):
    ev = {"action": "cancelContentPost", "postId": POST_ID, "contentRef": dict(REF)}
    ev.update(kw)
    return ev


@pytest.mark.parametrize("status", ["pending", "processing"])
def test_cancel_content_post_deletes_schedule_and_cancels_target(status):
    with patch.object(storage, "getPost", return_value=_post(status)), \
         patch.object(scheduling, "cancelOneShot") as cancel, \
         patch.object(storage, "cancelTargetIfStatusIn", return_value=True) as ct, \
         patch.object(storage, "updateParentStatus") as ups:
        out = handler.handler(_cancelEvent(), None)
    assert out == {"ok": True, "postId": POST_ID, "cancelled": True}
    cancel.assert_called_once_with("social-post-x")
    ct.assert_called_once_with(POST_ID, "instagram", CONTENT_KEY, ("pending", "processing"))
    ups.assert_called_once_with(POST_ID, "cancelled")


def test_cancel_content_post_tolerates_already_fired_schedule():
    """A fired one-shot self-deletes: ResourceNotFound from DeleteSchedule is fine."""
    sched = MagicMock()
    sched.delete_schedule.side_effect = ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "DeleteSchedule")
    with patch.object(storage, "getPost", return_value=_post()), \
         patch.object(scheduling, "_client", return_value=sched), \
         patch.object(storage, "cancelTargetIfStatusIn", return_value=True), \
         patch.object(storage, "updateParentStatus"):
        out = handler.handler(_cancelEvent(), None)
    assert out["ok"] is True
    sched.delete_schedule.assert_called_once()


def test_cancel_content_post_missing_post_is_ok_and_leaves_a_tombstone():
    with patch.object(storage, "getPost", return_value={"parent": None, "targets": []}), \
         patch.object(storage, "putCancelTombstone", return_value=True) as tomb:
        out = handler.handler(_cancelEvent(), None)
    assert out["ok"] is True and out["notFound"] is True
    tomb.assert_called_once()
    assert tomb.call_args.args == (POST_ID,) and tomb.call_args.kwargs["extra"] == {"contentRef": REF}


def test_cancel_content_post_create_landing_during_cancel_is_cancelled():
    """No post on the first read, but the tombstone put loses to a create
    that just landed: the cancel re-reads and cancels the real post."""
    reads = iter([{"parent": None, "targets": []}, _post()])
    with patch.object(storage, "getPost", side_effect=lambda pid: next(reads)), \
         patch.object(storage, "putCancelTombstone", return_value=False), \
         patch.object(scheduling, "cancelOneShot"), \
         patch.object(storage, "cancelTargetIfStatusIn", return_value=True) as ct, \
         patch.object(storage, "updateParentStatus"):
        out = handler.handler(_cancelEvent(), None)
    assert out == {"ok": True, "postId": POST_ID, "cancelled": True}
    ct.assert_called_once()


def test_cancel_content_post_repeat_cancel_of_tombstone_is_ok():
    post = {"parent": {"postId": POST_ID, "contentRef": dict(REF), "tombstone": True, "status": "cancelled"},
            "targets": []}
    with patch.object(storage, "getPost", return_value=post), \
         patch.object(scheduling, "cancelOneShot") as cancel:
        out = handler.handler(_cancelEvent(), None)
    assert out["ok"] is True and out["notFound"] is True
    cancel.assert_not_called()


@pytest.mark.parametrize("state", ["published", "publishing"])
def test_cancel_content_post_too_late(state):
    with patch.object(storage, "getPost", return_value=_post(state)), \
         patch.object(scheduling, "cancelOneShot") as cancel:
        out = handler.handler(_cancelEvent(), None)
    assert out == {"ok": False, "postId": POST_ID, "state": state}
    cancel.assert_not_called()


def test_cancel_content_post_lost_race_reports_publishing():
    with patch.object(storage, "getPost", side_effect=[_post("pending"), _post("publishing")]), \
         patch.object(scheduling, "cancelOneShot"), \
         patch.object(storage, "cancelTargetIfStatusIn", return_value=False), \
         patch.object(storage, "updateParentStatus") as ups:
        out = handler.handler(_cancelEvent(), None)
    assert out["ok"] is False and out["state"] == "publishing"
    ups.assert_not_called()


def test_cancel_content_post_refuses_other_drafts_or_admin_posts():
    other = dict(REF, draftId="77777777-7777-4777-8777-777777777777")
    for parentRef in (other, {}):
        post = _post()
        post["parent"]["contentRef"] = parentRef
        with patch.object(storage, "getPost", return_value=post), patch.object(scheduling, "cancelOneShot") as c:
            out = handler.handler(_cancelEvent(), None)
        assert out["ok"] is False and "not a Content Studio post" in out["error"]
        c.assert_not_called()


def test_cancel_target_if_status_in_is_conditional():
    table = MagicMock()
    table.update_item.side_effect = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
    with patch.object(storage, "_tbl", return_value=table):
        assert storage.cancelTargetIfStatusIn(POST_ID, "instagram", CONTENT_KEY, ("pending",)) is False
    assert "ConditionExpression" in table.update_item.call_args.kwargs


def test_create_post_extra_fields_cannot_override_core_fields():
    table = MagicMock()
    table.query.return_value = {"Items": []}
    with patch.object(storage, "_tbl", return_value=table):
        storage.createPost(POST_ID, "t", [], [], "2026-12-08T19:00:00Z", "c", [],
                           extra={"contentRef": REF, "status": "published", "mediaSource": "content"})
    parent = table.put_item.call_args_list[0].kwargs["Item"]
    assert parent["status"] == "pending" and parent["contentRef"] == REF and parent["mediaSource"] == "content"


# --- credentials for content accounts -----------------------------------------------------


class _Ssm:
    def __init__(self, params):
        self.params = params
        self.calls = []

    def get_parameter(self, Name, WithDecryption):
        self.calls.append((Name, WithDecryption))
        if Name not in self.params:
            raise ClientError({"Error": {"Code": "ParameterNotFound"}}, "GetParameter")
        return {"Parameter": {"Value": self.params[Name]}}


@pytest.fixture
def ssm(monkeypatch):
    fake = _Ssm({f"/funkedupshift/content/{OWNER}/{ACCOUNT}/access-token": TOKEN,
                 "/funkedupshift/social/instagram/funkedupshift/ig-user-id": "1784",
                 "/funkedupshift/social/instagram/funkedupshift/access-token": "admin-token"})
    monkeypatch.setattr(secrets, "_client", lambda: fake)
    monkeypatch.setattr(secrets, "_cache", {})
    return fake


def test_content_account_credentials_read_content_token_uncached(ssm):
    assert secrets.getInstagramCredentials(CONTENT_KEY, igUserId="17841400000000001") == ("17841400000000001", TOKEN)
    secrets.getInstagramCredentials(CONTENT_KEY, igUserId="17841400000000001")
    name = f"/funkedupshift/content/{OWNER}/{ACCOUNT}/access-token"
    assert ssm.calls == [(name, True), (name, True)]  # not cached: a replaced token is picked up
    assert not any(k[0] == name for k in secrets._cache)


def test_content_account_credentials_need_ig_user_id(ssm):
    with pytest.raises(secrets.SecretNotFoundError, match="igUserId"):
        secrets.getInstagramCredentials(CONTENT_KEY)
    assert ssm.calls == []


@pytest.mark.parametrize("bad", ["content:a/b:c", "content:only", "content:a:b:c", "content::x", "content:a:..%2F"])
def test_malformed_content_account_keys_never_reach_ssm(ssm, bad):
    with pytest.raises(secrets.SecretNotFoundError):
        secrets.getInstagramCredentials(bad, igUserId="1")
    assert ssm.calls == []


def test_admin_social_account_credentials_unchanged(ssm):
    assert secrets.getInstagramCredentials("funkedupshift") == ("1784", "admin-token")
    assert ssm.calls == [
        ("/funkedupshift/social/instagram/funkedupshift/ig-user-id", False),
        ("/funkedupshift/social/instagram/funkedupshift/access-token", True),
    ]


def test_missing_content_token_is_a_clear_failure(ssm):
    with patch("social.publishers.instagram.urlopen") as uo:
        result = InstagramPublisher().publish(_contentRequest(accountId=f"content:{OWNER}:other-account"))
    assert result.ok is False and "access-token" in result.error
    uo.assert_not_called()


# --- Instagram media types + is_ai_generated ---------------------------------------------


def _contentRequest(media=None, mediaType="REELS", ai=True, text="cap #tag", accountId=CONTENT_KEY):
    return PublishRequest(
        accountId=accountId, text=text, media=media or [_mp4Item()], links=[],
        overrides={"igMediaType": mediaType, "isAiGenerated": ai, "igUserId": "17841400000000001"},
    )


def _form(call_):
    from urllib.parse import parse_qs
    return {k: v[0] for k, v in parse_qs(call_[0][0].data.decode("utf-8")).items()}


@patch("social.publishers.instagram.getInstagramCredentials", return_value=("1784", "tok"))
@patch("social.publishers.instagram.urlopen")
def test_image_story_container_and_publish(uo, creds):
    uo.side_effect = [_quotaOk(), _mockResponse({"id": "c1"}), _mockResponse({"id": "m1"}),
                      _mockResponse({"permalink": "https://instagram.com/stories/x/1"})]
    result = InstagramPublisher().publish(_contentRequest(media=[_jpegItem()], mediaType="STORIES"))
    assert result.ok and result.platformPostId == "m1"
    form = _form(uo.call_args_list[1])
    assert form["media_type"] == "STORIES" and "image_url" in form
    assert "caption" not in form and "alt_text" not in form
    assert form["is_ai_generated"] == "true"
    creds.assert_called_with(CONTENT_KEY, igUserId="17841400000000001")


@patch("social.publishers.instagram.getInstagramCredentials", return_value=("1784", "tok"))
@patch("social.publishers.instagram.urlopen")
def test_video_story_goes_pending_like_a_reel(uo, creds):
    uo.side_effect = [_quotaOk(), _mockResponse({"id": "c1"})]
    result = InstagramPublisher().publish(_contentRequest(media=[_mp4Item()], mediaType="STORIES"))
    assert result.pending is True and result.containerId == "c1"
    form = _form(uo.call_args_list[1])
    assert form["media_type"] == "STORIES" and "video_url" in form


@patch("social.publishers.instagram.getInstagramCredentials", return_value=("1784", "tok"))
@patch("social.publishers.instagram.urlopen")
def test_reel_and_image_carry_ai_flag_only_when_set(uo, creds):
    uo.side_effect = [_quotaOk(), _mockResponse({"id": "c1"})]
    InstagramPublisher().publish(_contentRequest(mediaType="REELS", ai=True))
    form = _form(uo.call_args_list[1])
    assert form["media_type"] == "REELS" and form["is_ai_generated"] == "true" and form["caption"] == "cap #tag"

    uo.reset_mock()
    uo.side_effect = [_quotaOk(), _mockResponse({"id": "c2"}), _mockResponse({"id": "m2"}), _mockResponse({})]
    InstagramPublisher().publish(_contentRequest(media=[_jpegItem()], mediaType="IMAGE", ai=False))
    assert "is_ai_generated" not in _form(uo.call_args_list[1])


@patch("social.publishers.instagram.getInstagramCredentials", return_value=("1784", "tok"))
@patch("social.publishers.instagram.urlopen")
def test_carousel_ai_flag_on_parent_not_children(uo, creds):
    uo.side_effect = [_quotaOk(), _mockResponse({"id": "k1"}), _mockResponse({"id": "k2"}),
                      _mockResponse({"id": "parent"}), _mockResponse({"id": "m"}), _mockResponse({})]
    result = InstagramPublisher().publish(
        _contentRequest(media=[_jpegItem(), _jpegItem()], mediaType="CAROUSEL", ai=True))
    assert result.ok
    child, parent = _form(uo.call_args_list[1]), _form(uo.call_args_list[3])
    assert "is_ai_generated" not in child and child["is_carousel_item"] == "true"
    assert parent["media_type"] == "CAROUSEL" and parent["is_ai_generated"] == "true"


@pytest.mark.parametrize("mediaType,media,needle", [
    ("STORIES", [_jpegItem(), _jpegItem()], "exactly one"),
    ("REELS", [_jpegItem()], "needs a video"),
    ("IMAGE", [_mp4Item()], "not a video"),
    ("CAROUSEL", [_jpegItem()], "2-10"),
    ("BOGUS", [_jpegItem()], "Unsupported"),
])
def test_explicit_media_type_validation(mediaType, media, needle):
    errors = InstagramPublisher().validate(_contentRequest(media=media, mediaType=mediaType))
    assert any(needle in e for e in errors), errors


def test_admin_posts_without_media_type_keep_inferred_behaviour():
    req = PublishRequest(accountId="funkedupshift", text="x", media=[_jpegItem()], links=[])
    assert InstagramPublisher().validate(req) == []


# --- publisher: content bucket + result callback -----------------------------------------


class _Lambda:
    def __init__(self, error=None):
        self.invocations = []
        self.error = error

    def invoke(self, **kw):
        if self.error:
            raise self.error
        self.invocations.append(kw)
        return {"StatusCode": 202}


@pytest.fixture
def lam(monkeypatch):
    fake = _Lambda()
    monkeypatch.setattr(content_bridge, "_client", lambda: fake)
    monkeypatch.setattr(content_bridge, "CONTENT_API_FUNCTION", "fus-content-api")
    return fake


def _contentPost(status="pending"):
    parent = {
        "postId": POST_ID, "text": "cap", "mediaKeys": [f"content/{OWNER}/{DRAFT}/reel.mp4"],
        "links": [], "scheduledAt": "2026-12-08T19:00:00Z", "scheduleName": "social-post-x",
        "contentRef": dict(REF), "mediaSource": "content",
    }
    target = {"platform": "instagram", "accountId": CONTENT_KEY, "status": status, "attemptCount": 0,
              "overrides": {"igMediaType": "IMAGE", "isAiGenerated": False, "igUserId": "17841400000000001"}}
    return parent, target


def test_content_media_is_presigned_from_content_bucket(monkeypatch):
    parent, target = _contentPost()
    s3 = MagicMock()
    s3.generate_presigned_url.return_value = "https://signed"
    monkeypatch.setattr(media, "_client", lambda: s3)
    monkeypatch.setattr(media, "CONTENT_MEDIA_BUCKET", "fus-content-media-1")
    req = publisher._buildPublishRequest(parent, target, InstagramPublisher)
    assert req.media[0]["url"] == "https://signed"
    assert s3.generate_presigned_url.call_args.kwargs["Params"]["Bucket"] == "fus-content-media-1"
    assert req.overrides["igUserId"] == "17841400000000001"


def test_successful_publish_reports_back_to_content(lam):
    parent, target = _contentPost()
    Cls = MagicMock(return_value=MagicMock(publish=MagicMock(return_value=PublishResult(
        ok=True, permalink="https://www.instagram.com/p/abc/", platformPostId="1789"))))
    Cls.needsMediaBytes = False
    with patch.object(storage, "getPost", return_value={"parent": parent, "targets": [target]}), \
         patch.object(storage, "updateTargetStatus", return_value=True), \
         patch.object(storage, "rollupParentStatus", return_value="published"), \
         patch.object(publisher, "getPublisher", return_value=Cls), \
         patch.object(media, "presignGet", return_value="https://signed"):
        publisher.processPost(POST_ID)
    [inv] = lam.invocations
    assert inv["FunctionName"] == "fus-content-api" and inv["InvocationType"] == "Event"
    ev = json.loads(inv["Payload"])
    assert ev["source"] == "fus-social" and ev["action"] == "contentPublishResult"
    assert ev["postId"] == POST_ID and ev["contentRef"] == REF and ev["status"] == "published"
    assert ev["permalink"] == "https://www.instagram.com/p/abc/" and ev["igMediaId"] == "1789"
    assert ev["publishedAt"].endswith("Z")


def test_non_content_posts_never_call_back(lam):
    assert content_bridge.notifyResult({"postId": "p"}, "published") is False
    assert lam.invocations == []


def test_callback_failure_alerts_but_never_raises(monkeypatch):
    monkeypatch.setattr(content_bridge, "_client", lambda: _Lambda(error=RuntimeError("throttled")))
    monkeypatch.setattr(content_bridge, "CONTENT_API_FUNCTION", "fus-content-api")
    with patch.object(alerts, "sendAlert") as alert:
        assert content_bridge.notifyResult(_contentPost()[0], "failed", error="x") is False
    assert "callback failed" in alert.call_args[0][0]


def _runFinalAttempt(urlopenSide, ssmFake, monkeypatch):
    """processPost on the LAST attempt with the real InstagramPublisher."""
    parent, target = _contentPost()
    monkeypatch.setattr(secrets, "_client", lambda: ssmFake)
    monkeypatch.setattr(secrets, "_cache", {})
    with patch.object(storage, "getPost", return_value={"parent": parent, "targets": [target]}), \
         patch.object(storage, "updateTargetStatus", return_value=True) as uts, \
         patch.object(storage, "incrementAttempt", return_value=publisher.MAX_ATTEMPTS), \
         patch.object(storage, "rollupParentStatus", return_value="failed"), \
         patch.object(media, "presignGet", return_value="https://signed/img.jpg"), \
         patch.object(alerts, "sendAlert") as alert, \
         patch("social.publishers.instagram.urlopen", side_effect=urlopenSide):
        parent["mediaKeys"] = [f"content/{OWNER}/{DRAFT}/img.jpg"]
        out = publisher.processPost(POST_ID)
    return out, uts, alert


def test_expired_token_fails_draft_with_clear_error_and_alerts(lam, monkeypatch, ssm):
    expired = _httpError(400, message="Error validating access token: Session has expired",
                         err_code=190, subcode=463)
    out, uts, alert = _runFinalAttempt([_quotaOk(), expired], ssm, monkeypatch)
    assert out["results"][0]["status"] == "failed"
    lastError = uts.call_args_list[-1].kwargs["lastError"]
    assert "expired or invalid" in lastError and TOKEN not in lastError
    alert.assert_called_once()
    assert "failed permanently" in alert.call_args[0][0]
    ev = json.loads(lam.invocations[0]["Payload"])
    assert ev["status"] == "failed" and "expired or invalid" in ev["error"] and TOKEN not in ev["error"]


def test_quota_exhausted_fails_with_clear_error(lam, monkeypatch, ssm):
    out, uts, alert = _runFinalAttempt([_quotaOk(usage=100, total=100)], ssm, monkeypatch)
    ev = json.loads(lam.invocations[0]["Payload"])
    assert ev["status"] == "failed" and "quota exhausted: 100/100" in ev["error"]
    alert.assert_called_once()


def test_earlier_attempt_failure_retries_without_callback(lam, monkeypatch, ssm):
    parent, target = _contentPost()
    monkeypatch.setattr(secrets, "_client", lambda: ssm)
    with patch.object(storage, "getPost", return_value={"parent": parent, "targets": [target]}), \
         patch.object(storage, "updateTargetStatus", return_value=True), \
         patch.object(storage, "incrementAttempt", return_value=1), \
         patch.object(storage, "rollupParentStatus", return_value="publishing"), \
         patch.object(scheduling, "rescheduleOneShot") as resched, \
         patch.object(media, "presignGet", return_value="https://signed/img.jpg"), \
         patch("social.publishers.instagram.urlopen", side_effect=[_quotaOk(usage=100, total=100)]):
        parent["mediaKeys"] = [f"content/{OWNER}/{DRAFT}/img.jpg"]
        publisher.processPost(POST_ID)
    resched.assert_called_once()
    assert lam.invocations == []


def test_check_container_publish_reports_back(lam):
    parent, target = _contentPost("processing")
    target["containerId"] = "c1"
    Cls = MagicMock(return_value=MagicMock(checkPending=MagicMock(return_value=PublishResult(
        ok=True, permalink="https://www.instagram.com/reel/r/", platformPostId="m9"))))
    Cls.needsMediaBytes = False
    with patch.object(storage, "getPost", return_value={"parent": parent, "targets": [target]}), \
         patch.object(storage, "updateTargetStatus", return_value=True), \
         patch.object(storage, "rollupParentStatus", return_value="published"), \
         patch.object(publisher, "getPublisher", return_value=Cls), \
         patch.object(media, "presignGet", return_value="https://signed"):
        publisher.checkContainer(POST_ID, "instagram", CONTENT_KEY, 2)
    ev = json.loads(lam.invocations[0]["Payload"])
    assert ev["status"] == "published" and ev["igMediaId"] == "m9"


def test_maintenance_expired_container_reports_failure_to_content(lam):
    parent, target = _contentPost("processing")
    target.update(postId=POST_ID)
    with patch.object(storage, "findStuckProcessingTargets", return_value=[]), \
         patch.object(storage, "findExpiredContainerTargets", return_value=[target]), \
         patch.object(storage, "updateTargetStatus", return_value=True), \
         patch.object(storage, "rollupParentStatus"), \
         patch.object(storage, "getPost", return_value={"parent": parent, "targets": [target]}), \
         patch.object(alerts, "sendAlert"):
        maintenance._recoverStrandedContainers()
    ev = json.loads(lam.invocations[0]["Payload"])
    assert ev["status"] == "failed" and "Container expired" in ev["error"]


# --- cancel vs in-flight publisher/container-check races (Codex P2 on #211) ---------------
#
# These run the REAL storage conditional writes against a tiny in-memory
# table that evaluates boto3 condition objects, so the interleavings below
# exercise the actual DynamoDB condition logic, not mocks of it.

from boto3.dynamodb.conditions import And, Equals, In, NotEquals  # noqa: E402


class _CondTable:
    """Minimal DynamoDB Table stand-in: query by PK, update_item with SET
    (REMOVE ignored) and ConditionExpression (Equals/NotEquals/In/And)."""

    def __init__(self, items):
        self.items = {(i["PK"], i["SK"]): dict(i) for i in items}

    def _ok(self, cond, item):
        if cond is None:
            return True
        if isinstance(cond, And):
            return all(self._ok(c, item) for c in cond._values)
        attr, val = cond._values
        cur = item.get(attr.name)
        if isinstance(cond, Equals):
            return cur == val
        if isinstance(cond, NotEquals):
            return cur != val
        if isinstance(cond, In):
            return cur in val
        raise AssertionError(f"unsupported condition {cond!r}")

    def query(self, KeyConditionExpression):
        pk = KeyConditionExpression._values[1]
        return {"Items": [dict(v) for (p, _), v in self.items.items() if p == pk]}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues=None,
                    ExpressionAttributeNames=None, ConditionExpression=None, **_):
        item = self.items.setdefault((Key["PK"], Key["SK"]), dict(Key))
        if not self._ok(ConditionExpression, item):
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        names = ExpressionAttributeNames or {}
        setPart = UpdateExpression.split(" REMOVE ")[0]
        assert setPart.startswith("SET ")
        for assign in setPart[4:].split(","):
            lhs, rhs = (s.strip() for s in assign.split("="))
            item[names.get(lhs, lhs)] = ExpressionAttributeValues[rhs]
        return {}

    def status(self):
        return self.items[(f"POST#{POST_ID}", f"TARGET#instagram#{CONTENT_KEY}")]["status"]


def _raceTable(targetStatus):
    parent = {
        "PK": f"POST#{POST_ID}", "SK": "META", "postId": POST_ID, "text": "cap", "mediaKeys": [],
        "links": [], "scheduledAt": "2026-12-08T19:00:00Z", "scheduleName": "social-post-x",
        "contentRef": dict(REF), "mediaSource": "content", "status": "pending",
    }
    target = {
        "PK": f"POST#{POST_ID}", "SK": f"TARGET#instagram#{CONTENT_KEY}", "platform": "instagram",
        "accountId": CONTENT_KEY, "status": targetStatus, "attemptCount": 0, "containerId": "c-1",
        "overrides": {"igMediaType": "REELS", "isAiGenerated": False, "igUserId": "17841400000000001"},
    }
    return _CondTable([parent, target])


def _cancelNow():
    with patch.object(scheduling, "cancelOneShot"):
        return handler._actionCancelContentPost(_cancelEvent())


def test_cancel_during_container_poll_wins_and_nothing_is_published():
    """Codex P2: checkContainer read 'processing', the user rejects while the
    container is being polled, then the poll comes back FINISHED. The cancel
    must stand and media_publish must never be called."""
    table = _raceTable("processing")
    cancelResults = []

    def pollThenCancel(*_a, **_k):
        cancelResults.append(_cancelNow())
        return "FINISHED", "Finished"

    with patch.object(storage, "_tbl", return_value=table), \
         patch("social.publishers.instagram._credentials", return_value=("17841400000000001", TOKEN)), \
         patch.object(InstagramPublisher, "_getContainerStatus", side_effect=pollThenCancel), \
         patch.object(InstagramPublisher, "_publishAndFetchPermalink") as goLive, \
         patch.object(scheduling, "createContainerCheck") as recheck, \
         patch.object(content_bridge, "notifyResult") as notify, \
         patch.object(alerts, "sendAlert") as alert:
        out = publisher.checkContainer(POST_ID, "instagram", CONTENT_KEY, 2)

    assert cancelResults == [{"ok": True, "postId": POST_ID, "cancelled": True}]
    goLive.assert_not_called()
    recheck.assert_not_called()
    notify.assert_not_called()
    alert.assert_not_called()
    assert out["skipped"] is True and out.get("aborted") is True
    assert table.status() == "cancelled"


def test_claim_before_cancel_makes_cancel_report_too_late():
    """The other interleaving: the publisher claims first, so the cancel
    arriving mid-publish must refuse (content keeps the draft scheduled)."""
    table = _raceTable("processing")
    cancelResults = []

    def publishWhileCancelArrives(*_a, **_k):
        cancelResults.append(_cancelNow())
        return PublishResult(ok=True, permalink="https://instagram.com/p/x", platformPostId="m1")

    with patch.object(storage, "_tbl", return_value=table), \
         patch("social.publishers.instagram._credentials", return_value=("17841400000000001", TOKEN)), \
         patch.object(InstagramPublisher, "_getContainerStatus", return_value=("FINISHED", "Finished")), \
         patch.object(InstagramPublisher, "_publishAndFetchPermalink", side_effect=publishWhileCancelArrives), \
         patch.object(content_bridge, "notifyResult"):
        out = publisher.checkContainer(POST_ID, "instagram", CONTENT_KEY, 2)

    assert cancelResults[0]["ok"] is False and cancelResults[0]["state"] == "publishing"
    assert out["status"] == "published"
    assert table.status() == "published"


def test_cancel_during_in_progress_poll_stops_the_check_loop():
    """Poll comes back IN_PROGRESS after a cancel: the target must not be
    flipped back to processing and no further check may be scheduled."""
    table = _raceTable("processing")

    def pollThenCancel(*_a, **_k):
        _cancelNow()
        return "IN_PROGRESS", "In progress"

    with patch.object(storage, "_tbl", return_value=table), \
         patch("social.publishers.instagram._credentials", return_value=("17841400000000001", TOKEN)), \
         patch.object(InstagramPublisher, "_getContainerStatus", side_effect=pollThenCancel), \
         patch.object(scheduling, "createContainerCheck") as recheck:
        out = publisher.checkContainer(POST_ID, "instagram", CONTENT_KEY, 2)

    recheck.assert_not_called()
    assert out["skipped"] is True
    assert table.status() == "cancelled"


def test_cancel_during_failed_poll_is_not_revived_by_the_retry_ladder():
    """Poll fails (e.g. container ERROR) after a cancel: the failure ladder
    must not flip the target back to pending and reschedule the post."""
    table = _raceTable("processing")

    def pollThenCancel(*_a, **_k):
        _cancelNow()
        return "ERROR", "boom"

    with patch.object(storage, "_tbl", return_value=table), \
         patch.object(storage, "incrementAttempt", return_value=1), \
         patch("social.publishers.instagram._credentials", return_value=("17841400000000001", TOKEN)), \
         patch.object(InstagramPublisher, "_getContainerStatus", side_effect=pollThenCancel), \
         patch.object(scheduling, "rescheduleOneShot") as resched, \
         patch.object(content_bridge, "notifyResult") as notify, \
         patch.object(alerts, "sendAlert") as alert:
        publisher.checkContainer(POST_ID, "instagram", CONTENT_KEY, 2)

    resched.assert_not_called()
    notify.assert_not_called()
    alert.assert_not_called()
    assert table.status() == "cancelled"


def test_final_attempt_failure_does_not_overwrite_cancelled_or_notify():
    table = _raceTable("cancelled")
    parent = table.items[(f"POST#{POST_ID}", "META")]
    with patch.object(storage, "_tbl", return_value=table), \
         patch.object(storage, "incrementAttempt", return_value=publisher.MAX_ATTEMPTS), \
         patch.object(content_bridge, "notifyResult") as notify:
        out = publisher._handleFailure(parent, "instagram", CONTENT_KEY, "boom")
    notify.assert_not_called()
    assert out["skipped"] is True and table.status() == "cancelled"


def test_scheduled_publish_claim_refuses_a_target_cancelled_after_the_read():
    """_processTarget read 'pending', then the cancel landed before its
    claim: the claim must fail and the platform must never be called."""
    table = _raceTable("pending")
    parent = table.items[(f"POST#{POST_ID}", "META")]
    staleTarget = dict(table.items[(f"POST#{POST_ID}", f"TARGET#instagram#{CONTENT_KEY}")])
    with patch.object(storage, "_tbl", return_value=table):
        assert _cancelNow()["cancelled"] is True
    getPub = MagicMock()
    with patch.object(storage, "_tbl", return_value=table), patch.object(publisher, "getPublisher", getPub):
        out = publisher._processTarget(parent, staleTarget)
    getPub.assert_not_called()
    assert out["skipped"] is True and table.status() == "cancelled"


def test_carousel_parent_not_created_when_claim_refused():
    request = PublishRequest(accountId=CONTENT_KEY, text="cap", beforePublish=lambda: False)
    parsed = {"kind": "carousel", "childIds": ["a", "b"], "videoChildIds": ["b"]}
    with patch.object(InstagramPublisher, "_getContainerStatus", return_value=("FINISHED", "Finished")), \
         patch.object(InstagramPublisher, "_createCarouselParent") as mkParent, \
         patch.object(InstagramPublisher, "_publishAndFetchPermalink") as goLive:
        out = InstagramPublisher()._checkPendingCarousel("ig", TOKEN, parsed, "{}", 2, request)
    mkParent.assert_not_called()
    goLive.assert_not_called()
    assert out.ok is False and out.aborted is True


def test_mark_target_processing_and_claim_are_conditional():
    table = _raceTable("cancelled")
    with patch.object(storage, "_tbl", return_value=table):
        assert storage.markTargetProcessing(POST_ID, "instagram", CONTENT_KEY, "c-1", checkCount=3) is False
        assert storage.claimProcessingTarget(POST_ID, "instagram", CONTENT_KEY) is False
    assert table.status() == "cancelled"
    table = _raceTable("processing")
    with patch.object(storage, "_tbl", return_value=table):
        assert storage.claimProcessingTarget(POST_ID, "instagram", CONTENT_KEY) is True
    assert table.status() == "publishing"
