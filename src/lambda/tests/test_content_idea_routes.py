"""Owner (JWT) routes added by JIN-12: ideas, uploads, Generate /
Regenerate, music, plus owner isolation and route registration."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from content import ideas, media, models, storage
from tests.content_gen_env import (  # noqa: F401
    ALICE, BOB, OUTSIDER, genEnv, jwtCall, machineCall, makeAccount, makeIdea, makeToken,
)

PACK = {"angle": "a", "story": {"text": "hello"}, "caption": "c", "hashtags": []}


def _withPack(idea, sub=ALICE):
    token, _ = makeToken(sub=sub, name=f"t{len(idea['ideaId'])}{idea['ideaId'][:4]}")
    return token


def test_create_and_list_idea(genEnv):
    acct = makeAccount()
    status, body = jwtCall("POST", "/content/ideas", body={
        "accountId": acct["accountId"], "title": " Bass line ", "notes": "n",
        "links": ["https://example.com/a", "https://example.com/a"]})
    assert status == 201
    idea = body["idea"]
    assert idea["title"] == "Bass line" and idea["links"] == ["https://example.com/a"]
    assert idea["status"] == "idea" and idea["media"] == [] and idea["hasScriptPack"] is False
    listed = jwtCall("GET", "/content/ideas", qs={"accountId": acct["accountId"]})[1]["ideas"]
    assert [i["ideaId"] for i in listed] == [idea["ideaId"]]
    json.dumps(listed)  # serialisable (no sets)


@pytest.mark.parametrize("body", [
    {"title": "x"}, {"accountId": "x", "title": ""}, {"accountId": "x", "title": "t", "links": ["http://insecure"]},
    {"accountId": "x", "title": "t" * 201},
])
def test_create_idea_validation(genEnv, body):
    assert jwtCall("POST", "/content/ideas", body=body)[0] == 400


def test_create_idea_on_other_owners_account_is_404(genEnv):
    bobAcct = makeAccount(sub=BOB, handle="bob")
    assert jwtCall("POST", "/content/ideas", body={"accountId": bobAcct["accountId"], "title": "t"})[0] == 404


def test_outsider_is_403(genEnv):
    assert jwtCall("POST", "/content/ideas", sub=OUTSIDER, body={"accountId": "x", "title": "t"})[0] == 403


def test_owner_upload_confirm_and_detail(genEnv):
    idea = makeIdea()
    status, up = jwtCall("POST", f"/content/ideas/{idea['ideaId']}/media/upload-url",
                         body={"contentType": "image/png", "size": 10, "filename": "My pic!.png", "source": "gemini"})
    assert status == 200
    assert up["upload"]["method"] == "POST" and up["upload"]["fileField"] == "file"
    # owners may not label uploads as sonovid
    assert jwtCall("POST", f"/content/ideas/{idea['ideaId']}/media/upload-url",
                   body={"contentType": "video/mp4", "source": "sonovid"})[0] == 400
    genEnv.s3.simulatePost(up["upload"]["fields"]["key"])
    status, body = jwtCall("POST", f"/content/ideas/{idea['ideaId']}/media/{up['mediaId']}/confirm", body={})
    assert status == 200
    assert body["media"]["source"] == "gemini" and body["media"]["isAiGenerated"] is True
    assert body["media"]["filename"] == "My pic_.png"
    status, detail = jwtCall("GET", f"/content/ideas/{idea['ideaId']}/detail")
    assert status == 200
    assert detail["idea"]["media"][0]["url"].startswith("https://signed/content/")
    assert detail["drafts"] == [] and detail["account"]["handle"]


def _upload(idea, **body):
    status, up = jwtCall("POST", f"/content/ideas/{idea['ideaId']}/media/upload-url",
                         body={"contentType": "image/png", **body})
    assert status == 200, up
    return up


def test_media_cap_enforced_at_confirm_not_only_upload_url(genEnv, monkeypatch):
    """Several upload URLs can be issued while under the cap; the confirm
    (attach) is where the cap must hold."""
    monkeypatch.setattr(media, "MAX_MEDIA_PER_IDEA", 2)
    idea = makeIdea()
    ups = [_upload(idea) for _ in range(3)]  # all issued while the idea is empty
    for up in ups:
        genEnv.s3.simulatePost(up["upload"]["fields"]["key"])
    confirm = lambda up: jwtCall("POST", f"/content/ideas/{idea['ideaId']}/media/{up['mediaId']}/confirm", body={})  # noqa: E731
    assert confirm(ups[0])[0] == 200 and confirm(ups[1])[0] == 200
    status, body = confirm(ups[2])
    assert status == 400 and "at most 2" in body["error"]
    assert ups[2]["upload"]["fields"]["key"] in genEnv.s3.deleted  # orphan removed
    assert len(storage.getItem(ALICE, storage.ideaSk(idea["ideaId"]))["mediaIds"]) == 2
    # re-confirming an already attached one at the cap stays idempotent
    assert confirm(ups[0])[0] == 200
    # the upload-URL check still refuses early
    assert jwtCall("POST", f"/content/ideas/{idea['ideaId']}/media/upload-url",
                   body={"contentType": "image/png"})[0] == 409


def test_attach_media_cap_tolerates_legacy_idea_without_media_ids(genEnv):
    idea = makeIdea()
    stored = storage.getItem(ALICE, storage.ideaSk(idea["ideaId"]))
    stored.pop("mediaIds")
    stored.pop("media")
    storage.putItem(stored)
    out = ideas.attachMedia(ALICE, idea["ideaId"], {"mediaId": "m1", "key": "k", "kind": "image"})
    assert out["mediaIds"] == ["m1"]


@pytest.mark.parametrize("code", ["403", "AccessDenied", "404", "NoSuchKey"])
def test_confirm_before_upload_is_400_even_when_s3_says_403(genEnv, code):
    genEnv.s3.missingHeadCode = code
    idea = makeIdea()
    up = _upload(idea)
    status, body = jwtCall("POST", f"/content/ideas/{idea['ideaId']}/media/{up['mediaId']}/confirm", body={})
    assert status == 400 and "upload not found" in body["error"]


def test_head_other_errors_still_raise(genEnv):
    genEnv.s3.missingHeadCode = "SlowDown"
    with pytest.raises(Exception):
        media.inspectUpload("content/x/ideas/y/media/z")


def test_description_metadata_is_capped_once_encoded(genEnv):
    idea = makeIdea()
    # 300 characters of 4-byte UTF-8 -> 3,600 bytes URL-encoded: over S3's 2 KB metadata limit
    status, body = jwtCall("POST", f"/content/ideas/{idea['ideaId']}/media/upload-url",
                           body={"contentType": "image/png", "description": "\U0001F600" * 300})
    assert status == 400 and any("encoded" in e for e in body["errors"])
    up = _upload(idea, description="plain words " * 25)  # 300 ASCII chars is fine
    assert up["mediaId"]


def test_other_owners_idea_routes_are_404(genEnv):
    bobIdea = makeIdea(sub=BOB)
    iid = bobIdea["ideaId"]
    assert jwtCall("GET", f"/content/ideas/{iid}/detail")[0] == 404
    assert jwtCall("POST", f"/content/ideas/{iid}/generate")[0] == 404
    assert jwtCall("POST", f"/content/ideas/{iid}/media/upload-url", body={"contentType": "image/png"})[0] == 404
    assert jwtCall("POST", f"/content/ideas/{iid}/media/{iid}/confirm", body={})[0] == 404


def test_generate_requires_script_pack(genEnv):
    idea = makeIdea()
    status, body = jwtCall("POST", f"/content/ideas/{idea['ideaId']}/generate")
    assert status == 409 and "script pack" in body["error"]
    assert genEnv.sqs.sent == []


def _submitted(genEnv):
    idea = makeIdea()
    token = _withPack(idea)
    machineCall("PUT", f"/content/machine/ideas/{idea['ideaId']}/script-pack", token, body=PACK)
    return idea


def test_generate_and_regenerate_follow_status_machine(genEnv):
    idea = _submitted(genEnv)  # submit queued attempt 1 -> generating
    iid = idea["ideaId"]
    status, body = jwtCall("POST", f"/content/ideas/{iid}/generate")
    assert status == 409 and "already generating" in body["error"]

    ideas.markIdeaFailed(ALICE, iid, 1, "render failed")
    status, body = jwtCall("POST", f"/content/ideas/{iid}/generate")
    assert status == 202 and body["idea"]["status"] == "generating" and body["idea"]["generateAttempt"] == 2
    assert "failureReason" not in body["idea"]
    assert [json.loads(m["MessageBody"])["attempt"] for m in genEnv.sqs.sent] == [1, 2]

    for st in ("pending_approval", "approved", "scheduled", "published"):
        item = storage.getItem(ALICE, storage.ideaSk(iid))
        item["status"] = st
        storage.putItem(item)
        assert jwtCall("POST", f"/content/ideas/{iid}/generate")[0] == 409

    item["status"] = "rejected"
    storage.putItem(item)
    assert jwtCall("POST", f"/content/ideas/{iid}/generate")[0] == 202


def test_stuck_generating_can_be_regenerated_after_30_min(genEnv):
    idea = _submitted(genEnv)
    iid = idea["ideaId"]
    item = storage.getItem(ALICE, storage.ideaSk(iid))
    old = datetime.now(timezone.utc) - timedelta(minutes=31)
    item["generateRequestedAt"] = old.strftime("%Y-%m-%dT%H:%M:%SZ")
    storage.putItem(item)
    status, body = jwtCall("POST", f"/content/ideas/{iid}/generate")
    assert status == 202 and body["idea"]["generateAttempt"] == 2


def test_generate_path_only_uses_legal_transitions():
    now = datetime.now(timezone.utc)
    for status in models.STATUSES:
        path = ideas._generatePath(status, {"generateRequestedAt": "2000-01-01T00:00:00Z"}, now)
        if path:
            cur = status
            for nxt in path:
                assert models.canTransition(cur, nxt), (cur, nxt)
                cur = nxt
            assert cur == models.STATUS_GENERATING


def test_queue_failure_marks_idea_failed(genEnv):
    idea = makeIdea()
    token = _withPack(idea)
    genEnv.sqs.fail = RuntimeError("sqs down")
    status, body, _ = machineCall("PUT", f"/content/machine/ideas/{idea['ideaId']}/script-pack", token, body=PACK)
    assert status == 503
    stored = storage.getItem(ALICE, storage.ideaSk(idea["ideaId"]))
    assert stored["status"] == "failed" and "could not queue" in stored["failureReason"]
    genEnv.sqs.fail = None
    assert jwtCall("POST", f"/content/ideas/{idea['ideaId']}/generate")[0] == 202


def _putDraft(idea, draftId, mediaKeys):
    storage.putItem({"PK": storage.ownerPk(ALICE), "SK": storage.draftSk(draftId), "entityType": "DRAFT",
                     "draftId": draftId, "ideaId": idea["ideaId"], "accountId": idea["accountId"], "attempt": 1,
                     "format": "STORIES", "status": "pending_approval", "mediaKeys": mediaKeys,
                     "createdAt": "2026-12-01T00:00:00Z"})


def test_detail_includes_drafts_with_urls(genEnv):
    idea = makeIdea()
    key = f"content/{ALICE}/drafts/d1/story.jpg"
    _putDraft(idea, "d1", [key])
    detail = jwtCall("GET", f"/content/ideas/{idea['ideaId']}/detail")[1]
    assert detail["drafts"][0]["mediaUrls"] == [f"https://signed/{key}?op=get_object"]
    assert detail["drafts"][0]["mediaKeys"] == [key]
    assert "PK" not in detail["drafts"][0]


def test_detail_media_urls_only_for_owned_key_lists(genEnv):
    # JIN-90: a draft stored with mediaKeys="generating" must not be signed
    # one character at a time; keys outside the owner's prefix are dropped
    # from both lists so mediaUrls[i] still matches mediaKeys[i].
    idea = makeIdea()
    owned = f"content/{ALICE}/drafts/d2/story.jpg"
    _putDraft(idea, "d1", "generating")
    _putDraft(idea, "d2", ["content/someone-else/story.jpg", owned, f"content/{ALICE}/../x.jpg", 7])
    drafts = {d["draftId"]: d for d in jwtCall("GET", f"/content/ideas/{idea['ideaId']}/detail")[1]["drafts"]}
    assert drafts["d1"]["mediaUrls"] == [] and drafts["d1"]["mediaKeys"] == []
    assert drafts["d2"]["mediaUrls"] == [f"https://signed/{owned}?op=get_object"]
    assert drafts["d2"]["mediaKeys"] == [owned]


def test_music_upload_list_delete(genEnv):
    status, up = jwtCall("POST", "/content/music/upload-url", body={"contentType": "audio/mpeg", "filename": "bed.mp3"})
    assert status == 200
    key = up["upload"]["fields"]["key"]
    assert key == f"content/{ALICE}/music/{up['trackId']}"
    assert jwtCall("POST", "/content/music/upload-url", body={"contentType": "video/mp4"})[0] == 400
    genEnv.s3.simulatePost(key)
    tracks = jwtCall("GET", "/content/music")[1]["tracks"]
    assert [t["trackId"] for t in tracks] == [up["trackId"]]
    assert jwtCall("GET", "/content/music", sub=BOB)[1]["tracks"] == []
    assert jwtCall("DELETE", f"/content/music/{up['trackId']}")[0] == 200
    assert key in genEnv.s3.deleted
