"""JIN-13: Content Studio approval queue, scheduling hand-off to social, and
the social -> content result callback. In-memory DynamoDB/SSM fakes
(tests/fake_content.py) plus a fake social bridge; the clock is pinned."""
import json
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from content import access, media, models, publishing, routes, secrets, social_bridge, storage
from tests.fake_content import FakeContentTable, FakeSSM
from tests.test_content_routes import ADMIN, ALICE, BOB, TOKEN, FakeMainTable, _event

# Monday 2026-12-07 09:00 UTC (01:00/02:00 in Vancouver depending on tzdata).
NOW = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
VAN = ZoneInfo("America/Vancouver")


class FakeSocial:
    """Stands in for social_bridge: records payloads, scripted answers."""

    def __init__(self):
        self.created = []
        self.cancelled = []
        self.createError = None
        self.cancelResponse = {"ok": True, "cancelled": True}
        self.cancelError = None

    def createContentPost(self, payload):
        self.created.append(payload)
        if self.createError:
            raise self.createError
        return {"ok": True, "postId": payload["postId"], "scheduleName": f"social-post-{payload['postId']}"}

    def cancelContentPost(self, postId, contentRef):
        self.cancelled.append((postId, dict(contentRef)))
        if self.cancelError:
            raise self.cancelError
        return dict(self.cancelResponse)


class FakeS3:
    def generate_presigned_url(self, op, Params, ExpiresIn):
        assert op == "get_object"
        return f"https://s3.example/{Params['Bucket']}/{Params['Key']}?X-Amz-Expires={ExpiresIn}"


@pytest.fixture
def env(monkeypatch):
    table, ssm, main, social = FakeContentTable(), FakeSSM(), FakeMainTable({ALICE, BOB}), FakeSocial()
    monkeypatch.setattr(storage, "_tbl", lambda: table)
    monkeypatch.setattr(secrets, "_client", lambda: ssm)
    monkeypatch.setattr(access, "_client", lambda: main)
    monkeypatch.setattr(access, "MAIN_TABLE", "fus-main")
    monkeypatch.setattr(media, "_client", lambda: FakeS3())
    monkeypatch.setattr(media, "BUCKET", "fus-content-media-test")
    monkeypatch.setattr(social_bridge, "createContentPost", social.createContentPost)
    monkeypatch.setattr(social_bridge, "cancelContentPost", social.cancelContentPost)
    clock = {"now": NOW}
    monkeypatch.setattr(publishing, "_nowUtc", lambda: clock["now"])
    return type("Env", (), {"table": table, "ssm": ssm, "main": main, "social": social, "clock": clock})


def call(method, path, sub=ALICE, **kw):
    resp = routes.handler(_event(method, path, sub=sub, **kw), None)
    return resp["statusCode"], json.loads(resp["body"])


def admin(method, path, **kw):
    return call(method, path, sub=ADMIN, groups="[admin]", **kw)


def _account(env, sub=ALICE, handle="alice.ig", token=True, igUserId="17841400000000001", **extra):
    body = {"handle": handle, **extra}
    if igUserId:
        body["igUserId"] = igUserId
    status, data = call("POST", "/content/accounts", sub=sub, body=body)
    assert status == 201, data
    acc = data["account"]
    if token:
        status, _ = call("PUT", f"/content/accounts/{acc['accountId']}/token", sub=sub, body={"accessToken": TOKEN})
        assert status == 200
    return acc


def _draft(env, owner, accountId, status="pending_approval", fmt="REELS", keys=None, ideaId=None, **extra):
    draftId = str(uuid.uuid4())
    if keys is None:
        keys = {
            "REELS": [f"content/{owner}/{draftId}/reel.mp4"],
            "IMAGE": [f"content/{owner}/{draftId}/img.jpg"],
            "STORIES": [f"content/{owner}/{draftId}/story.jpg"],
            "CAROUSEL": [f"content/{owner}/{draftId}/{i}.jpg" for i in range(3)],
        }[fmt]
    item = {
        "PK": f"OWNER#{owner}", "SK": f"DRAFT#{draftId}", "entityType": "DRAFT",
        "ownerSub": owner, "accountId": accountId, "draftId": draftId, "status": status,
        "format": fmt, "mediaKeys": keys, "caption": "Fresh drop", "hashtags": ["#funk", "#shift"],
        "is_ai_generated": True, "createdAt": "2026-12-01T00:00:00Z",
    }
    if ideaId:
        item["ideaId"] = ideaId
    item.update(extra)
    env.table.items[(item["PK"], item["SK"])] = item
    return draftId


def _idea(env, owner, accountId, status="pending_approval"):
    ideaId = str(uuid.uuid4())
    env.table.items[(f"OWNER#{owner}", f"IDEA#{ideaId}")] = {
        "PK": f"OWNER#{owner}", "SK": f"IDEA#{ideaId}", "entityType": "IDEA", "ownerSub": owner,
        "accountId": accountId, "ideaId": ideaId, "status": status, "createdAt": "2026-12-01T00:00:00Z",
    }
    return ideaId


def _stored(env, owner, draftId):
    return env.table.items[(f"OWNER#{owner}", f"DRAFT#{draftId}")]


def _slotClaims(env, owner):
    return [i for (pk, sk), i in env.table.items.items() if pk == f"OWNER#{owner}" and sk.startswith("SLOT#")]


def _local(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(VAN)


# --- queue listing ------------------------------------------------------------------


def test_queue_lists_only_pending_with_media_previews(env):
    acc = _account(env)
    pending = _draft(env, ALICE, acc["accountId"])
    _draft(env, ALICE, acc["accountId"], status="scheduled")
    status, body = call("GET", "/content/drafts", qs={"status": "pending_approval"})
    assert status == 200
    assert [d["draftId"] for d in body["drafts"]] == [pending]
    m = body["drafts"][0]["media"]
    assert len(m) == 1 and m[0]["mimeType"] == "video/mp4"
    assert m[0]["url"].startswith("https://s3.example/fus-content-media-test/content/")
    assert "PK" not in body["drafts"][0]


def test_queue_status_list_and_account_filter(env):
    a1 = _account(env)
    a2 = _account(env, handle="alice.two")
    _draft(env, ALICE, a1["accountId"], status="scheduled")
    d2 = _draft(env, ALICE, a2["accountId"], status="published")
    _draft(env, ALICE, a2["accountId"], status="pending_approval")
    status, body = call("GET", "/content/drafts", qs={"status": "scheduled,published", "accountId": a2["accountId"]})
    assert [d["draftId"] for d in body["drafts"]] == [d2]


def test_media_outside_owner_prefix_is_never_presigned(env):
    acc = _account(env)
    _draft(env, ALICE, acc["accountId"], keys=[f"content/{BOB}/x/reel.mp4"])
    _, body = call("GET", "/content/drafts")
    assert body["drafts"][0]["media"] == []


def test_queue_is_owner_scoped(env):
    acc = _account(env)
    _draft(env, ALICE, acc["accountId"])
    _, body = call("GET", "/content/drafts", sub=BOB, qs={"status": "pending_approval", "ownerSub": ALICE})
    assert body["drafts"] == []


# --- edit (PATCH) --------------------------------------------------------------------


def test_patch_caption_and_hashtags(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    status, body = call("PATCH", f"/content/drafts/{d}", body={"caption": " New caption ", "hashtags": ["#One", "two", "one"]})
    assert status == 200, body
    assert body["draft"]["caption"] == "New caption"
    assert body["draft"]["hashtags"] == ["#One", "#two"]
    assert body["draft"]["captionFull"] == "New caption\n\n#One #two"
    assert _stored(env, ALICE, d)["caption"] == "New caption"


def test_patch_rejects_caption_over_2200(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    status, body = call("PATCH", f"/content/drafts/{d}", body={"caption": "x" * 2190})
    assert status == 400
    assert "2200" in body["errors"][0]
    assert _stored(env, ALICE, d)["caption"] == "Fresh drop"


def test_patch_rejects_more_than_30_hashtags_including_inline(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    inline = " ".join(f"#in{i}" for i in range(10))
    status, body = call("PATCH", f"/content/drafts/{d}",
                        body={"caption": inline, "hashtags": [f"t{i}" for i in range(21)]})
    assert status == 400
    assert any("31 hashtags" in e for e in body["errors"])
    status, _ = call("PATCH", f"/content/drafts/{d}", body={"hashtags": [f"t{i}" for i in range(30)]})
    assert status == 200


def test_patch_invalid_hashtag(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    status, _ = call("PATCH", f"/content/drafts/{d}", body={"hashtags": ["two words"]})
    assert status == 400


def test_patch_only_while_pending(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"], status="scheduled")
    status, _ = call("PATCH", f"/content/drafts/{d}", body={"caption": "x"})
    assert status == 409


# --- authz: owner-only mutations ---------------------------------------------------------


@pytest.mark.parametrize("method,suffix,body", [
    ("PATCH", "", {"caption": "hijack"}),
    ("POST", "/approve", None),
    ("POST", "/reject", {"note": "no"}),
    ("POST", "/regenerate", None),
])
def test_other_user_and_admin_cannot_mutate_a_draft(env, method, suffix, body):
    acc = _account(env)
    ideaId = _idea(env, ALICE, acc["accountId"])
    d = _draft(env, ALICE, acc["accountId"], ideaId=ideaId)
    before = dict(_stored(env, ALICE, d))
    status, _ = call(method, f"/content/drafts/{d}{suffix}", sub=BOB, body=body)
    assert status == 404
    status, _ = admin(method, f"/content/drafts/{d}{suffix}", body=body, qs={"ownerSub": ALICE})
    assert status == 404
    assert _stored(env, ALICE, d) == before
    assert env.social.created == [] and env.social.cancelled == []


def test_admin_can_still_view_another_users_draft(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    status, body = admin("GET", f"/content/drafts/{d}", qs={"ownerSub": ALICE})
    assert status == 200 and body["draft"]["draftId"] == d


# --- approve -----------------------------------------------------------------------------


def test_approve_schedules_next_slot_and_hands_off_to_social(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    status, body = call("POST", f"/content/drafts/{d}/approve")
    assert status == 200, body
    draft = body["draft"]
    assert draft["status"] == "scheduled"
    # Tue 2026-12-08 11:00 Vancouver (first post day/window after Monday).
    local = _local(draft["scheduledAt"])
    assert (local.date().isoformat(), local.hour, local.minute) == ("2026-12-08", 11, 0)
    assert draft["scheduledAt"].endswith("Z")
    assert draft["scheduledAtLocal"].startswith("2026-12-08T11:00:00")
    assert draft["scheduleTimezone"] == "America/Vancouver"
    assert draft["approvedBy"] == "user" and draft["publishTarget"] == "content"

    [payload] = env.social.created
    assert payload["postId"] == draft["socialPostId"] and len(payload["postId"]) == 32
    assert draft["scheduleName"] == f"social-post-{payload['postId']}"
    assert payload["scheduledAt"] == draft["scheduledAt"]
    assert payload["contentRef"] == {"ownerSub": ALICE, "accountId": acc["accountId"], "draftId": d}
    assert payload["target"] == {"kind": "content", "igUserId": "17841400000000001"}
    assert payload["format"] == "REELS"
    assert payload["caption"] == "Fresh drop\n\n#funk #shift"
    assert payload["mediaKeys"] == _stored(env, ALICE, d)["mediaKeys"]
    assert payload["isAiGenerated"] is True
    assert TOKEN not in json.dumps(payload)

    [claim] = _slotClaims(env, ALICE)
    assert claim["at"] == draft["scheduledAt"] and claim["draftId"] == d and claim["format"] == "REELS"
    assert _stored(env, ALICE, d)["status"] == "scheduled"


def test_second_approval_gets_the_next_free_slot(env):
    acc = _account(env)
    d1 = _draft(env, ALICE, acc["accountId"])
    d2 = _draft(env, ALICE, acc["accountId"], fmt="IMAGE")
    _, b1 = call("POST", f"/content/drafts/{d1}/approve")
    _, b2 = call("POST", f"/content/drafts/{d2}/approve")
    assert b2["draft"]["scheduledAt"] > b1["draft"]["scheduledAt"]
    assert _local(b2["draft"]["scheduledAt"]).hour == 18


def test_approve_after_the_slot_passed_picks_the_next_future_slot(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    # Tue 2026-12-08 12:30 Vancouver: the 11:00 slot is gone.
    env.clock["now"] = datetime(2026, 12, 8, 12, 30, tzinfo=VAN).astimezone(timezone.utc)
    _, body = call("POST", f"/content/drafts/{d}/approve")
    at = _local(body["draft"]["scheduledAt"])
    assert (at.date().isoformat(), at.hour) == ("2026-12-08", 18)
    assert datetime.fromisoformat(body["draft"]["scheduledAt"].replace("Z", "+00:00")) > env.clock["now"]


def test_story_uses_its_own_lane_and_sends_no_caption(env):
    acc = _account(env)
    reel = _draft(env, ALICE, acc["accountId"])
    story = _draft(env, ALICE, acc["accountId"], fmt="STORIES", storyText="swipe up")
    _, b1 = call("POST", f"/content/drafts/{reel}/approve")
    _, b2 = call("POST", f"/content/drafts/{story}/approve")
    assert b2["draft"]["scheduledAt"] == b1["draft"]["scheduledAt"]
    assert env.social.created[1]["caption"] == "" and env.social.created[1]["format"] == "STORIES"


def test_approve_requires_a_token(env):
    acc = _account(env, token=False)
    d = _draft(env, ALICE, acc["accountId"])
    status, body = call("POST", f"/content/drafts/{d}/approve")
    assert status == 409 and "access token" in body["error"]
    assert _stored(env, ALICE, d)["status"] == "pending_approval"
    assert env.social.created == []


def test_approve_requires_ig_user_id(env):
    acc = _account(env, igUserId=None)
    d = _draft(env, ALICE, acc["accountId"])
    status, body = call("POST", f"/content/drafts/{d}/approve")
    assert status == 409 and "igUserId" in body["error"]


def test_imported_account_without_own_token_uses_social_account(env):
    acc = _account(env, token=False)
    item = env.table.items[(f"OWNER#{ALICE}", f"ACCOUNT#{acc['accountId']}")]
    item.update(source="social-import", socialAccountRef="/funkedupshift/social/instagram/funkedupshift")
    d = _draft(env, ALICE, acc["accountId"])
    status, body = call("POST", f"/content/drafts/{d}/approve")
    assert status == 200, body
    assert env.social.created[0]["target"] == {"kind": "social", "socialAccountId": "funkedupshift"}


def test_approve_handoff_failure_returns_draft_to_queue_and_cleans_up(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    env.social.createError = social_bridge.BridgeError("could not reach the social publisher")
    status, body = call("POST", f"/content/drafts/{d}/approve")
    assert status == 502
    stored = _stored(env, ALICE, d)
    assert stored["status"] == "pending_approval"
    assert "social publisher" in stored["error"]
    assert _slotClaims(env, ALICE) == []
    # A timed-out invoke may still have created the post: cancelled by postId.
    assert env.social.cancelled == [(env.social.created[0]["postId"], env.social.created[0]["contentRef"])]
    # ...and approving again works.
    env.social.createError = None
    status, body = call("POST", f"/content/drafts/{d}/approve")
    assert status == 200 and "error" not in body["draft"]


def test_approve_wrong_status_and_unpublishable_draft(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"], status="scheduled")
    assert call("POST", f"/content/drafts/{d}/approve")[0] == 409
    bad = _draft(env, ALICE, acc["accountId"], fmt="REELS", keys=[f"content/{ALICE}/x/still.jpg"])
    status, body = call("POST", f"/content/drafts/{bad}/approve")
    assert status == 400 and any("REELS" in e for e in body["errors"])
    foreign = _draft(env, ALICE, acc["accountId"], keys=[f"content/{BOB}/x/reel.mp4"])
    status, body = call("POST", f"/content/drafts/{foreign}/approve")
    assert status == 400
    assert env.social.created == []


@pytest.mark.parametrize("keys", ["generating", [], [""], [None], {"0": "reel.mp4"}])
def test_approve_refuses_draft_without_a_media_key_list(env, keys):
    # JIN-90: a generate bug stored mediaKeys="generating". Approve (and
    # auto-approve) must refuse it, never hand it to social.
    acc = _account(env)
    call("PUT", f"/content/accounts/{acc['accountId']}", body={"autoPublish": True})
    d = _draft(env, ALICE, acc["accountId"], keys=keys)
    status, body = call("POST", f"/content/drafts/{d}/approve")
    assert status == 400, body
    assert any("mediaKeys" in e or "no media" in e for e in body["errors"])
    out = publishing.onDraftReady(_stored(env, ALICE, d))
    assert out["autoApproved"] is False and "can't be published" in out["error"]
    assert env.social.created == [] and _slotClaims(env, ALICE) == []
    assert _stored(env, ALICE, d)["status"] == "pending_approval"


def test_approve_with_zero_cap_is_a_clear_409(env):
    acc = _account(env)
    sched = models.defaultSchedule()
    sched["carousels"]["perWeek"] = 0
    call("PUT", f"/content/accounts/{acc['accountId']}", body={"schedule": sched})
    d = _draft(env, ALICE, acc["accountId"], fmt="CAROUSEL")
    status, body = call("POST", f"/content/drafts/{d}/approve")
    assert status == 409 and "0 carousel" in body["error"]
    assert _stored(env, ALICE, d)["status"] == "pending_approval"


def test_concurrent_slot_claim_moves_to_next_slot(env, monkeypatch):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    real = storage.claimSlot
    calls = []

    def racing(owner, accountId, lane, atIso, draftId, fmt):
        calls.append(atIso)
        if len(calls) == 1:
            return False  # someone else grabbed the first slot meanwhile
        return real(owner, accountId, lane, atIso, draftId, fmt)

    monkeypatch.setattr(storage, "claimSlot", racing)
    _, body = call("POST", f"/content/drafts/{d}/approve")
    assert len(calls) == 2 and body["draft"]["scheduledAt"] == calls[1] != calls[0]


# --- reject ------------------------------------------------------------------------------


def test_reject_pending_with_note(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    status, body = call("POST", f"/content/drafts/{d}/reject", body={"note": "off brand"})
    assert status == 200
    assert body["draft"]["status"] == "rejected" and body["draft"]["rejectNote"] == "off brand"
    assert env.social.cancelled == []


def test_reject_note_too_long(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    assert call("POST", f"/content/drafts/{d}/reject", body={"note": "x" * 1001})[0] == 400


def test_reject_after_scheduled_cancels_social_post_first(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    _, body = call("POST", f"/content/drafts/{d}/approve")
    postId = body["draft"]["socialPostId"]
    status, body = call("POST", f"/content/drafts/{d}/reject", body={"note": "changed my mind"})
    assert status == 200
    assert env.social.cancelled == [(postId, {"ownerSub": ALICE, "accountId": acc["accountId"], "draftId": d})]
    assert body["draft"]["status"] == "rejected"
    assert _slotClaims(env, ALICE) == []  # slot freed for the next approval


def test_reject_after_scheduled_tolerates_already_gone_post(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    call("POST", f"/content/drafts/{d}/approve")
    env.social.cancelResponse = {"ok": True, "notFound": True}
    status, body = call("POST", f"/content/drafts/{d}/reject", body={})
    assert status == 200 and body["draft"]["status"] == "rejected"


@pytest.mark.parametrize("state", ["published", "publishing"])
def test_reject_too_late_keeps_draft_scheduled(env, state):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    call("POST", f"/content/drafts/{d}/approve")
    env.social.cancelResponse = {"ok": False, "state": state}
    status, body = call("POST", f"/content/drafts/{d}/reject", body={"note": "x"})
    assert status == 409 and state in body["error"]
    assert _stored(env, ALICE, d)["status"] == "scheduled"
    assert len(_slotClaims(env, ALICE)) == 1


def test_reject_scheduled_social_unreachable_is_502_and_nothing_changes(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    call("POST", f"/content/drafts/{d}/approve")
    env.social.cancelError = social_bridge.BridgeError("could not reach the social publisher")
    status, _ = call("POST", f"/content/drafts/{d}/reject", body={})
    assert status == 502
    assert _stored(env, ALICE, d)["status"] == "scheduled"


def test_reject_published_draft_is_409(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"], status="published")
    assert call("POST", f"/content/drafts/{d}/reject", body={})[0] == 409


# --- regenerate --------------------------------------------------------------------------


def test_regenerate_rejects_draft_and_requeues_idea(env):
    acc = _account(env)
    ideaId = _idea(env, ALICE, acc["accountId"], status="pending_approval")
    d = _draft(env, ALICE, acc["accountId"], ideaId=ideaId)
    status, body = call("POST", f"/content/drafts/{d}/regenerate")
    assert status == 200, body
    assert body["draft"]["status"] == "rejected"
    assert body["idea"]["status"] == "idea" and body["idea"]["regenerateCount"] == 1
    assert env.table.items[(f"OWNER#{ALICE}", f"IDEA#{ideaId}")]["status"] == "idea"


def test_regenerate_from_failed_keeps_draft_failed(env):
    acc = _account(env)
    ideaId = _idea(env, ALICE, acc["accountId"], status="failed")
    d = _draft(env, ALICE, acc["accountId"], status="failed", ideaId=ideaId)
    status, body = call("POST", f"/content/drafts/{d}/regenerate")
    assert status == 200 and body["draft"]["status"] == "failed" and body["idea"]["status"] == "idea"


def test_regenerate_guards(env):
    acc = _account(env)
    ideaId = _idea(env, ALICE, acc["accountId"])
    scheduled = _draft(env, ALICE, acc["accountId"], status="scheduled", ideaId=ideaId)
    assert call("POST", f"/content/drafts/{scheduled}/regenerate")[0] == 409
    orphan = _draft(env, ALICE, acc["accountId"])
    assert call("POST", f"/content/drafts/{orphan}/regenerate")[0] == 409
    busy = _idea(env, ALICE, acc["accountId"], status="generating")
    d = _draft(env, ALICE, acc["accountId"], ideaId=busy)
    assert call("POST", f"/content/drafts/{d}/regenerate")[0] == 409
    assert _stored(env, ALICE, d)["status"] == "pending_approval"


def test_regenerate_sends_the_idea_back_awaiting_a_new_script(env):
    """JIN-12's scriptwriter only picks up ideas in `idea` WITHOUT a pack, so
    regenerate clears it (kept as previousScriptPack for reference)."""
    acc = _account(env)
    ideaId = _idea(env, ALICE, acc["accountId"], status="pending_approval")
    key = (f"OWNER#{ALICE}", f"IDEA#{ideaId}")
    env.table.items[key].update(scriptPack={"angle": "old"}, scriptPackSubmittedAt="2026-12-01T00:00:00Z",
                                scriptPackSubmittedBy="token:t1", awaitingSonovid=False)
    d = _draft(env, ALICE, acc["accountId"], ideaId=ideaId)
    status, body = call("POST", f"/content/drafts/{d}/regenerate")
    assert status == 200, body
    stored = env.table.items[key]
    assert stored["status"] == "idea" and "scriptPack" not in stored
    assert stored["previousScriptPack"] == {"angle": "old"}
    assert not {"scriptPackSubmittedAt", "scriptPackSubmittedBy", "awaitingSonovid"} & set(stored)


def test_regenerate_never_overwrites_an_idea_that_changed_meanwhile(env, monkeypatch):
    acc = _account(env)
    ideaId = _idea(env, ALICE, acc["accountId"], status="pending_approval")
    key = (f"OWNER#{ALICE}", f"IDEA#{ideaId}")
    d = _draft(env, ALICE, acc["accountId"], ideaId=ideaId)
    realGet = storage.getItem

    def staleRead(owner, sk, **kw):
        item = realGet(owner, sk, **kw)
        if sk.startswith("IDEA#"):
            # A generation starts right after our read.
            env.table.items[key]["status"] = "generating"
        return item

    monkeypatch.setattr(storage, "getItem", staleRead)
    status, body = call("POST", f"/content/drafts/{d}/regenerate")
    assert status == 409 and "not re-queued" in body["error"]
    assert env.table.items[key]["status"] == "generating"
    # The idea is re-queued FIRST, so its failure leaves the draft untouched.
    assert _stored(env, ALICE, d)["status"] == "pending_approval"


# --- autoPublish -------------------------------------------------------------------------


def test_owner_can_flip_auto_publish(env):
    acc = _account(env)
    status, body = call("PUT", f"/content/accounts/{acc['accountId']}", body={"autoPublish": True})
    assert status == 200 and body["account"]["autoPublish"] is True


def test_admin_cannot_flip_another_users_auto_publish(env):
    acc = _account(env)
    path = f"/content/accounts/{acc['accountId']}"
    status, body = admin("PUT", path, body={"autoPublish": True}, qs={"ownerSub": ALICE})
    assert status == 403 and "owner" in body["error"]
    item = env.table.items[(f"OWNER#{ALICE}", f"ACCOUNT#{acc['accountId']}")]
    assert item["autoPublish"] is False
    # Re-sending the unchanged value with other edits is fine.
    status, _ = admin("PUT", path, body={"autoPublish": False, "displayName": "Al"}, qs={"ownerSub": ALICE})
    assert status == 200


def test_non_owner_user_cannot_touch_auto_publish(env):
    acc = _account(env)
    status, _ = call("PUT", f"/content/accounts/{acc['accountId']}", sub=BOB, body={"autoPublish": True})
    assert status == 404


def test_auto_publish_must_be_boolean(env):
    acc = _account(env)
    assert call("PUT", f"/content/accounts/{acc['accountId']}", body={"autoPublish": "yes"})[0] == 400


# --- onDraftReady (JIN-12 hook) ---------------------------------------------------------


def test_on_draft_ready_does_nothing_when_auto_publish_off(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    out = publishing.onDraftReady(_stored(env, ALICE, d))
    assert out["autoApproved"] is False
    assert env.social.created == [] and _stored(env, ALICE, d)["status"] == "pending_approval"


def test_on_draft_ready_auto_approves_when_on(env):
    acc = _account(env)
    call("PUT", f"/content/accounts/{acc['accountId']}", body={"autoPublish": True})
    d = _draft(env, ALICE, acc["accountId"])
    out = publishing.onDraftReady(_stored(env, ALICE, d))
    assert out["autoApproved"] is True
    stored = _stored(env, ALICE, d)
    assert stored["status"] == "scheduled" and stored["approvedBy"] == "auto"
    assert len(env.social.created) == 1


def test_on_draft_ready_failure_leaves_draft_in_queue(env):
    acc = _account(env, token=False)
    call("PUT", f"/content/accounts/{acc['accountId']}", body={"autoPublish": True})
    d = _draft(env, ALICE, acc["accountId"])
    out = publishing.onDraftReady(_stored(env, ALICE, d))
    assert out["autoApproved"] is False and "access token" in out["error"]
    assert _stored(env, ALICE, d)["status"] == "pending_approval"


def test_on_draft_ready_ignores_non_pending(env):
    acc = _account(env)
    call("PUT", f"/content/accounts/{acc['accountId']}", body={"autoPublish": True})
    d = _draft(env, ALICE, acc["accountId"], status="generating")
    assert publishing.onDraftReady(_stored(env, ALICE, d))["autoApproved"] is False
    assert env.social.created == []


def _readyEvent(draftId, owner=ALICE):
    return {"source": "fus-content-generate", "action": "draftReady", "ownerSub": owner, "draftId": draftId}


def test_generate_draft_ready_event_auto_approves_on_auto_publish_account(env):
    acc = _account(env)
    call("PUT", f"/content/accounts/{acc['accountId']}", body={"autoPublish": True})
    d = _draft(env, ALICE, acc["accountId"])
    out = routes.handler(_readyEvent(d), None)
    assert out["ok"] is True and out["autoApproved"] is True
    assert out["draft"] == {"draftId": d, "status": "scheduled"}
    assert _stored(env, ALICE, d)["approvedBy"] == "auto" and len(env.social.created) == 1


def test_generate_draft_ready_event_respects_auto_publish_off(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    out = routes.handler(_readyEvent(d), None)
    assert out["autoApproved"] is False and env.social.created == []
    assert _stored(env, ALICE, d)["status"] == "pending_approval"


def test_generate_draft_ready_event_rereads_ids_and_ignores_bad_ones(env):
    acc = _account(env)
    call("PUT", f"/content/accounts/{acc['accountId']}", body={"autoPublish": True})
    d = _draft(env, ALICE, acc["accountId"])
    # Wrong owner for the draft id -> not found, nothing happens.
    assert routes.handler(_readyEvent(d, owner=BOB), None)["ok"] is False
    assert routes.handler(_readyEvent("not-a-uuid"), None)["error"] == "malformed event"
    assert env.social.created == [] and _stored(env, ALICE, d)["status"] == "pending_approval"


def test_draft_ready_shape_via_api_gateway_is_not_accepted(env):
    acc = _account(env)
    call("PUT", f"/content/accounts/{acc['accountId']}", body={"autoPublish": True})
    d = _draft(env, ALICE, acc["accountId"])
    ev = _event("POST", "/content/internal", sub=ALICE)
    ev.update(_readyEvent(d))
    assert routes.handler(ev, None)["statusCode"] == 404
    assert env.social.created == [] and _stored(env, ALICE, d)["status"] == "pending_approval"


# --- social -> content result callback ---------------------------------------------------


def _scheduled(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    _, body = call("POST", f"/content/drafts/{d}/approve")
    return acc, d, body["draft"]["socialPostId"]


def _result(postId, acc, d, **kw):
    ev = {
        "source": "fus-social", "action": "contentPublishResult", "postId": postId,
        "contentRef": {"ownerSub": ALICE, "accountId": acc["accountId"], "draftId": d},
        "status": "published", "permalink": "https://www.instagram.com/reel/abc/",
        "igMediaId": "1789", "publishedAt": "2026-12-08T19:00:05Z", "error": "",
    }
    ev.update(kw)
    return ev


def test_callback_marks_published(env):
    acc, d, postId = _scheduled(env)
    out = routes.handler(_result(postId, acc, d), None)
    assert out == {"ok": True, "status": "published"}
    stored = _stored(env, ALICE, d)
    assert stored["status"] == "published"
    assert stored["permalink"] == "https://www.instagram.com/reel/abc/" and stored["igMediaId"] == "1789"
    assert stored["publishedAt"] == "2026-12-08T19:00:05Z"
    # duplicate delivery (async invoke retry) is idempotent
    assert routes.handler(_result(postId, acc, d), None)["duplicate"] is True


def test_callback_marks_failed_with_error(env):
    acc, d, postId = _scheduled(env)
    routes.handler(_result(postId, acc, d, status="failed", permalink="", error="token expired | fbtrace_id=x"), None)
    stored = _stored(env, ALICE, d)
    assert stored["status"] == "failed" and "token expired" in stored["error"]


def test_callback_with_wrong_post_id_is_ignored(env):
    acc, d, _ = _scheduled(env)
    out = routes.handler(_result(uuid.uuid4().hex, acc, d), None)
    assert out["ok"] is False and _stored(env, ALICE, d)["status"] == "scheduled"


def test_callback_after_reject_is_ignored(env):
    acc, d, postId = _scheduled(env)
    call("POST", f"/content/drafts/{d}/reject", body={})
    out = routes.handler(_result(postId, acc, d), None)
    assert out["ok"] is False and _stored(env, ALICE, d)["status"] == "rejected"


def test_callback_shape_via_api_gateway_is_not_accepted(env):
    """The same body arriving through API Gateway (requestContext present)
    must go through normal auth/routing, never the internal callback."""
    acc, d, postId = _scheduled(env)
    ev = _event("POST", "/content/internal", sub=BOB)
    ev.update(_result(postId, acc, d))
    resp = routes.handler(ev, None)
    assert resp["statusCode"] == 404
    assert _stored(env, ALICE, d)["status"] == "scheduled"


def test_callback_malformed_is_ignored(env):
    out = routes.handler({"source": "fus-social", "action": "contentPublishResult", "postId": "x"}, None)
    assert out["ok"] is False


# --- account force-delete cancels scheduled posts ------------------------------------------


def test_force_delete_cancels_scheduled_posts_and_slot_claims(env):
    acc, d, postId = _scheduled(env)
    status, _ = call("DELETE", f"/content/accounts/{acc['accountId']}", qs={"force": "true"})
    assert status == 200
    assert env.social.cancelled[0][0] == postId
    assert _slotClaims(env, ALICE) == []


def test_force_delete_aborts_when_a_post_cannot_be_cancelled(env):
    acc, d, _ = _scheduled(env)
    env.social.cancelResponse = {"ok": False, "state": "publishing"}
    status, _ = call("DELETE", f"/content/accounts/{acc['accountId']}", qs={"force": "true"})
    assert status == 409
    assert (f"OWNER#{ALICE}", f"ACCOUNT#{acc['accountId']}") in env.table.items


# --- content/social_bridge.py invoke handling ----------------------------------------------


class _FakeLambda:
    def __init__(self, payload=None, functionError=None, raises=None):
        self.payload, self.functionError, self.raises = payload, functionError, raises
        self.calls = []

    def invoke(self, **kw):
        self.calls.append(kw)
        if self.raises:
            raise self.raises
        import io
        resp = {"StatusCode": 200, "Payload": io.BytesIO(json.dumps(self.payload or {}).encode())}
        if self.functionError:
            resp["FunctionError"] = self.functionError
        return resp


@pytest.fixture
def bridge(monkeypatch):
    def install(**kw):
        fake = _FakeLambda(**kw)
        monkeypatch.setattr(social_bridge, "_client", lambda: fake)
        monkeypatch.setattr(social_bridge, "SOCIAL_API_FUNCTION", "fus-social-api")
        return fake
    return install


def test_bridge_create_sends_action_and_returns_response(bridge):
    fake = bridge(payload={"ok": True, "postId": "p", "scheduleName": "s"})
    out = social_bridge.createContentPost({"postId": "p"})
    assert out["scheduleName"] == "s"
    [c] = fake.calls
    assert c["FunctionName"] == "fus-social-api" and c["InvocationType"] == "RequestResponse"
    assert json.loads(c["Payload"]) == {"action": "createContentPost", "postId": "p"}


@pytest.mark.parametrize("kw,needle", [
    ({"payload": {"ok": False, "errors": ["too many hashtags"]}}, "too many hashtags"),
    ({"payload": {"errorType": "KeyError"}, "functionError": "Unhandled"}, "failed"),
    ({"raises": RuntimeError("connect timeout")}, "could not reach"),
])
def test_bridge_create_failures_raise_bridge_error(bridge, kw, needle):
    bridge(**kw)
    with pytest.raises(social_bridge.BridgeError, match=needle):
        social_bridge.createContentPost({"postId": "p"})


def test_bridge_cancel_returns_too_late_answer_without_raising(bridge):
    bridge(payload={"ok": False, "state": "published"})
    assert social_bridge.cancelContentPost("p", {"draftId": "d"}) == {"ok": False, "state": "published"}


def test_bridge_unconfigured(monkeypatch):
    monkeypatch.setattr(social_bridge, "SOCIAL_API_FUNCTION", "")
    with pytest.raises(social_bridge.BridgeError, match="not configured"):
        social_bridge.createContentPost({})


# === JIN-30: PR #211 fresh-context review fixes =============================================


# --- M1: approve never strands a draft / never lets an orphan post publish ------------------


def test_approved_write_carries_post_id_and_slot_before_social_is_called(env, monkeypatch):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    seen = {}
    realCreate = env.social.createContentPost

    def create(payload):
        seen.update(_stored(env, ALICE, d))
        return realCreate(payload)

    monkeypatch.setattr(social_bridge, "createContentPost", create)
    status, body = call("POST", f"/content/drafts/{d}/approve")
    assert status == 200, body
    assert seen["status"] == "approved"
    assert seen["socialPostId"] == env.social.created[0]["postId"]
    assert seen["scheduledAt"] == env.social.created[0]["scheduledAt"] and seen["slotLane"]
    [claim] = _slotClaims(env, ALICE)
    assert claim["draftId"] == d


def test_handoff_outcome_unknown_keeps_draft_approved_with_its_post_id(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    env.social.createError = social_bridge.BridgeError("could not reach the social publisher")
    env.social.cancelError = social_bridge.BridgeError("could not reach the social publisher")
    status, body = call("POST", f"/content/drafts/{d}/approve")
    assert status == 502 and "kept as approved" in body["error"]
    stored = _stored(env, ALICE, d)
    assert stored["status"] == "approved"
    assert stored["socialPostId"] == env.social.created[0]["postId"]
    assert len(_slotClaims(env, ALICE)) == 1  # still holds its slot: the post may publish


def _strandedApproved(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    env.social.createError = social_bridge.BridgeError("timeout")
    env.social.cancelError = social_bridge.BridgeError("timeout")
    call("POST", f"/content/drafts/{d}/approve")
    env.social.createError = env.social.cancelError = None
    env.social.cancelled.clear()
    return acc, d, _stored(env, ALICE, d)["socialPostId"]


def test_a_stranded_approved_draft_can_be_rejected_by_post_id(env):
    acc, d, postId = _strandedApproved(env)
    env.social.cancelResponse = {"ok": True, "postId": postId, "notFound": True}
    status, body = call("POST", f"/content/drafts/{d}/reject", body={"note": "stuck"})
    assert status == 200, body
    assert env.social.cancelled == [(postId, {"ownerSub": ALICE, "accountId": acc["accountId"], "draftId": d})]
    assert _stored(env, ALICE, d)["status"] == "rejected"
    assert _slotClaims(env, ALICE) == []


def test_reject_of_approved_draft_too_late_keeps_it(env):
    acc, d, postId = _strandedApproved(env)
    env.social.cancelResponse = {"ok": False, "state": "publishing"}
    status, body = call("POST", f"/content/drafts/{d}/reject", body={})
    assert status == 409 and "too late" in body["error"]
    assert _stored(env, ALICE, d)["status"] == "approved"


def test_publish_result_lands_on_a_stranded_approved_draft(env):
    acc, d, postId = _strandedApproved(env)
    out = routes.handler(_result(postId, acc, d), None)
    assert out == {"ok": True, "status": "published"}
    assert _stored(env, ALICE, d)["status"] == "published"


def test_reject_racing_an_inflight_approve_ends_rejected_with_nothing_scheduled(env, monkeypatch):
    """The owner rejects while the approve's create invoke is in flight:
    reject cancels by postId; the approve then can't record `scheduled`,
    cancels again and gives up -- the draft stays rejected."""
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    realCreate = env.social.createContentPost
    rejected = {}

    def create(payload):
        out = realCreate(payload)
        rejected["status"], _ = call("POST", f"/content/drafts/{d}/reject", body={"note": "changed my mind"})
        return out

    monkeypatch.setattr(social_bridge, "createContentPost", create)
    status, body = call("POST", f"/content/drafts/{d}/approve")
    assert rejected["status"] == 200
    assert status == 409 and "nothing was scheduled" in body["error"]
    postId = env.social.created[0]["postId"]
    assert [c[0] for c in env.social.cancelled] == [postId, postId]
    assert _stored(env, ALICE, d)["status"] == "rejected"
    assert _slotClaims(env, ALICE) == []


def test_reject_lands_even_if_the_inflight_approve_just_recorded_scheduled(env, monkeypatch):
    """Reject read `approved`; by its write the approve had moved it to
    `scheduled` (same socialPostId, already cancelled) -> still rejected."""
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    call("POST", f"/content/drafts/{d}/approve")
    stale = dict(_stored(env, ALICE, d), status="approved", rev=1)
    realGet = storage.getItem
    reads = {"n": 0}

    def getItem(owner, sk, **kw):
        if sk == f"DRAFT#{d}" and reads["n"] == 0:
            reads["n"] += 1
            return dict(stale)
        return realGet(owner, sk, **kw)

    monkeypatch.setattr(storage, "getItem", getItem)
    status, body = call("POST", f"/content/drafts/{d}/reject", body={})
    assert status == 200, body
    assert _stored(env, ALICE, d)["status"] == "rejected"
    assert _slotClaims(env, ALICE) == []


def test_bridge_timeouts_fit_create_plus_cleanup_in_the_lambda_budget(monkeypatch):
    import boto3
    captured = {}
    monkeypatch.setattr(social_bridge, "_lambda", None)
    monkeypatch.setattr(boto3, "client", lambda svc, config=None: captured.setdefault("config", config) or object())
    social_bridge._client()
    cfg = captured["config"]
    assert 2 * (cfg.connect_timeout + cfg.read_timeout) <= 20  # two invokes, 30s Lambda / API GW limit
    assert cfg.retries == {"total_max_attempts": 1}
    monkeypatch.setattr(social_bridge, "_lambda", None)


# --- M2: stale reads never overwrite a newer edit -------------------------------------------


def test_mutations_use_consistent_reads(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    env.table.gets.clear()
    call("PATCH", f"/content/drafts/{d}", body={"caption": "New caption"})
    call("POST", f"/content/drafts/{d}/approve")
    draftGets = [g for g in env.table.gets if g["Key"]["SK"] == f"DRAFT#{d}"]
    accountGets = [g for g in env.table.gets if g["Key"]["SK"].startswith("ACCOUNT#")]
    assert draftGets and all(g["ConsistentRead"] for g in draftGets)
    assert accountGets and all(g["ConsistentRead"] for g in accountGets)


def test_save_then_approve_on_a_stale_read_never_publishes_the_old_caption(env, monkeypatch):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    before = dict(_stored(env, ALICE, d))
    status, _ = call("PATCH", f"/content/drafts/{d}", body={"caption": "New caption"})
    assert status == 200 and _stored(env, ALICE, d)["rev"] == 1
    realGet = storage.getItem
    monkeypatch.setattr(storage, "getItem",
                        lambda owner, sk, **kw: dict(before) if sk == f"DRAFT#{d}" else realGet(owner, sk, **kw))
    status, body = call("POST", f"/content/drafts/{d}/approve")
    assert status == 409 and "changed meanwhile" in body["error"]
    assert env.social.created == []
    stored = _stored(env, ALICE, d)
    assert stored["caption"] == "New caption" and stored["status"] == "pending_approval"
    assert _slotClaims(env, ALICE) == []  # the reserved slot was given back


def test_stale_patch_never_overwrites_a_newer_edit(env, monkeypatch):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    before = dict(_stored(env, ALICE, d))
    call("PATCH", f"/content/drafts/{d}", body={"caption": "First edit"})
    realGet = storage.getItem
    monkeypatch.setattr(storage, "getItem",
                        lambda owner, sk, **kw: dict(before) if sk == f"DRAFT#{d}" else realGet(owner, sk, **kw))
    status, _ = call("PATCH", f"/content/drafts/{d}", body={"hashtags": ["other"]})
    assert status == 409
    assert _stored(env, ALICE, d)["caption"] == "First edit"


def test_stale_reject_never_overwrites_a_newer_edit(env, monkeypatch):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    before = dict(_stored(env, ALICE, d))
    call("PATCH", f"/content/drafts/{d}", body={"caption": "Edited"})
    realGet = storage.getItem
    monkeypatch.setattr(storage, "getItem",
                        lambda owner, sk, **kw: dict(before) if sk == f"DRAFT#{d}" else realGet(owner, sk, **kw))
    status, _ = call("POST", f"/content/drafts/{d}/reject", body={})
    assert status == 409
    assert _stored(env, ALICE, d)["status"] == "pending_approval"


def test_social_callback_on_a_stale_read_is_ignored(env, monkeypatch):
    acc, d, postId = _scheduled(env)
    stale = dict(_stored(env, ALICE, d))
    _stored(env, ALICE, d)["rev"] = 99  # someone wrote the draft since that read
    realGet = storage.getItem
    monkeypatch.setattr(storage, "getItem",
                        lambda owner, sk, **kw: dict(stale) if sk == f"DRAFT#{d}" else realGet(owner, sk, **kw))
    out = routes.handler(_result(postId, acc, d), None)
    assert out["ok"] is False and _stored(env, ALICE, d)["status"] == "scheduled"


# --- m1: failed drafts give their slot back; old claims are pruned --------------------------


def test_failed_callback_releases_the_slot_and_a_later_publish_reclaims_it(env):
    acc, d, postId = _scheduled(env)
    assert len(_slotClaims(env, ALICE)) == 1
    routes.handler(_result(postId, acc, d, status="failed", permalink="", error="boom"), None)
    assert _stored(env, ALICE, d)["status"] == "failed"
    assert _slotClaims(env, ALICE) == []
    # m4: an admin retry in the social UI published it after all.
    out = routes.handler(_result(postId, acc, d), None)
    assert out == {"ok": True, "status": "published"}
    assert _stored(env, ALICE, d)["status"] == "published"
    assert [c["draftId"] for c in _slotClaims(env, ALICE)] == [d]


def test_release_never_frees_a_slot_another_draft_claimed(env):
    acc, d, postId = _scheduled(env)
    [claim] = _slotClaims(env, ALICE)
    claim["draftId"] = str(uuid.uuid4())  # slot re-used by another draft meanwhile
    routes.handler(_result(postId, acc, d, status="failed", permalink="", error="boom"), None)
    assert len(_slotClaims(env, ALICE)) == 1


def test_slot_claims_older_than_a_week_are_ignored_and_pruned(env):
    acc = _account(env)
    old = "2026-11-20T19:00:00Z"
    sk = f"SLOT#{acc['accountId']}#feed#{old}"
    env.table.items[(f"OWNER#{ALICE}", sk)] = {
        "PK": f"OWNER#{ALICE}", "SK": sk, "ownerSub": ALICE, "accountId": acc["accountId"],
        "draftId": str(uuid.uuid4()), "format": "REELS", "at": old,
    }
    d = _draft(env, ALICE, acc["accountId"])
    status, _ = call("POST", f"/content/drafts/{d}/approve")
    assert status == 200
    assert (f"OWNER#{ALICE}", sk) not in env.table.items
    assert [c["draftId"] for c in _slotClaims(env, ALICE)] == [d]


# --- m5: account force-delete cancels approved drafts too -----------------------------------


def test_force_delete_cancels_approved_drafts_by_post_id(env):
    acc, d, postId = _strandedApproved(env)
    status, _ = call("DELETE", f"/content/accounts/{acc['accountId']}", qs={"force": "true"})
    assert status == 200
    assert [c[0] for c in env.social.cancelled] == [postId]


def test_force_delete_aborts_when_an_approved_draft_cannot_be_cancelled(env):
    acc, d, postId = _strandedApproved(env)
    env.social.cancelError = social_bridge.BridgeError("timeout")
    status, _ = call("DELETE", f"/content/accounts/{acc['accountId']}", qs={"force": "true"})
    assert status == 502
    assert _stored(env, ALICE, d)["status"] == "approved"


# --- m6: regenerate never half-applies ------------------------------------------------------


def test_regenerate_draft_write_failure_restores_the_idea(env, monkeypatch):
    acc = _account(env)
    ideaId = _idea(env, ALICE, acc["accountId"], status="pending_approval")
    ideaKey = (f"OWNER#{ALICE}", f"IDEA#{ideaId}")
    ideaBefore = dict(env.table.items[ideaKey])
    d = _draft(env, ALICE, acc["accountId"], ideaId=ideaId)
    stale = dict(_stored(env, ALICE, d))
    _stored(env, ALICE, d)["rev"] = 5  # the draft changed after our read
    realGet = storage.getItem
    monkeypatch.setattr(storage, "getItem",
                        lambda owner, sk, **kw: dict(stale) if sk == f"DRAFT#{d}" else realGet(owner, sk, **kw))
    status, body = call("POST", f"/content/drafts/{d}/regenerate")
    assert status == 409 and "draft changed" in body["error"]
    assert env.table.items[ideaKey] == ideaBefore
    assert _stored(env, ALICE, d)["status"] == "pending_approval"


def test_regenerate_refuses_an_approved_draft(env):
    acc, d, _ = _strandedApproved(env)
    status, body = call("POST", f"/content/drafts/{d}/regenerate")
    assert status == 409 and "reject the approved draft" in body["error"]


# --- nit: PATCH hashtags follow generation's rule -------------------------------------------


@pytest.mark.parametrize("tag", ["foo-bar", "a.b", "café!"])
def test_patch_rejects_hashtags_generation_would_reject(env, tag):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    status, body = call("PATCH", f"/content/drafts/{d}", body={"hashtags": [tag]})
    assert status == 400 and "letters, digits" in body["errors"][0]


def test_patch_accepts_unicode_word_hashtags(env):
    acc = _account(env)
    d = _draft(env, ALICE, acc["accountId"])
    status, body = call("PATCH", f"/content/drafts/{d}", body={"hashtags": ["café_2026", "#funk"]})
    assert status == 200, body
