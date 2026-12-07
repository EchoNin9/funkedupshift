"""Generate worker (content/generate.py) with fake TTS / b-roll / ffmpeg /
S3: draft creation and status machine, idempotency, warnings for missing
optional pieces, AI flag, and the Pexels provider's "not configured" path."""
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from content import generate, ideas, integrations, models, render, storage
from content.providers import broll
from tests.content_gen_env import ALICE, BOB, genEnv, jwtCall, machineCall, makeIdea, makeToken  # noqa: F401

IMG = "11111111-1111-4111-8111-111111111111"
CLIP = "22222222-2222-4222-8222-222222222222"


class FakeTTS:
    voiceId = "Matthew"

    def __init__(self, fail=False):
        self.lines = []
        self.fail = fail

    def synthesize(self, text):
        if self.fail:
            raise RuntimeError("polly is down")
        self.lines.append(text)
        return b"ID3fake"


class FakeBroll:
    def __init__(self, clip=True):
        self.queries = []
        self.clip = clip

    def search(self, q):
        self.queries.append(q)
        if not self.clip:
            return None
        return {"url": "https://videos.pexels.com/v.mp4", "width": 1080, "height": 1920,
                "attribution": {"provider": "pexels", "videoId": 7, "photographer": "Ana",
                                "photographerUrl": "https://www.pexels.com/@ana",
                                "sourceUrl": "https://www.pexels.com/video/7/", "query": q}}

    def download(self, url, path):
        open(path, "wb").close()


class Recorder:
    def __init__(self, tts=None, brollProvider=None, brollWarning=None, music=(), failOn=None):
        self.argvs, self.uploads, self.downloads = [], [], []
        self.failOn = failOn
        self.deps = generate.Deps(
            tts=tts or FakeTTS(),
            loadBroll=lambda: (brollProvider, brollWarning),
            run=self.run, probe=lambda p: 2.0,
            download=lambda key, path: (self.downloads.append(key), open(path, "wb").close()),
            upload=lambda path, key, ct: self.uploads.append((key, ct)),
            listMusic=lambda sub: list(music),
        )

    def run(self, argv):
        if self.failOn and self.failOn in argv[-1]:
            raise render.RenderError("ffmpeg failed (1): boom")
        self.argvs.append(argv)
        open(argv[-1], "wb").close()
        return ""


def _seedIdea(pack, media=(), status="generating", attempt=1, sub=ALICE):
    idea = ideas.newIdeaItem(sub, "acct-1", "t")
    idea.update({"status": status, "generateAttempt": attempt, "scriptPack": pack,
                 "media": list(media), "mediaIds": [m["mediaId"] for m in media],
                 "generateRequestedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    storage.putItem(idea)
    return idea


FULL = {
    "angle": "a",
    "reel": {"voiceover": [{"text": "Hook", "durationSec": 2}, {"text": "Payoff", "durationSec": 2}],
             "shots": [{"description": "hands", "durationSec": 2, "mediaId": IMG},
                       {"description": "city", "durationSec": 2, "brollQuery": "city night"},
                       {"description": "crowd", "durationSec": 1}]},
    "carousel": {"slides": [{"heading": "One", "body": "b"}, {"heading": "Two", "mediaId": CLIP}]},
    "image": {"heading": "Single"},
    "story": {"text": "Out now"},
    "caption": "Caption",
    "hashtags": ["#funk"],
    "imagePrompts": [],
}
MEDIA = [
    {"mediaId": IMG, "key": f"content/{ALICE}/ideas/x/media/{IMG}", "kind": "image", "source": "owner",
     "isAiGenerated": False},
    {"mediaId": CLIP, "key": f"content/{ALICE}/ideas/x/media/{CLIP}", "kind": "video", "source": "sonovid",
     "isAiGenerated": True},
]


def _drafts(sub=ALICE):
    return {d["format"]: d for d in storage.queryOwner(sub, "DRAFT#")}


def test_full_pack_renders_all_four_formats(genEnv):
    idea = _seedIdea(FULL, MEDIA)
    rec = Recorder(brollProvider=FakeBroll(), music=[{"key": f"content/{ALICE}/music/t1"}])
    out = generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps)
    assert out == "done:4/4"
    d = _drafts()
    assert set(d) == {"REELS", "CAROUSEL", "IMAGE", "STORIES"}
    for draft in d.values():
        assert draft["status"] == models.STATUS_PENDING_APPROVAL
        assert draft["caption"] == "Caption" and draft["hashtags"] == ["#funk"]
        assert draft["captionFull"] == "Caption\n\n#funk"
        assert all(k.startswith(f"content/{ALICE}/drafts/{draft['draftId']}/") for k in draft["mediaKeys"])
    reel = d["REELS"]
    assert reel["mediaKeys"][0].endswith("reel.mp4") and reel["width"] == 1080 and reel["height"] == 1920
    assert reel["brollAttribution"][0]["photographer"] == "Ana"
    assert reel["is_ai_generated"] is True  # third shot fell back to the sonovid clip
    assert reel["warnings"] == []
    assert len(d["CAROUSEL"]["mediaKeys"]) == 2 and d["CAROUSEL"]["is_ai_generated"] is True
    assert d["IMAGE"]["is_ai_generated"] is False  # image background = owner photo
    stored = ideas.getIdea(ALICE, idea["ideaId"])
    assert stored["status"] == models.STATUS_PENDING_APPROVAL
    assert sorted(stored["draftIds"]) == sorted(x["draftId"] for x in d.values())
    # voiceover + music made it into the final mux
    final = [a for a in rec.argvs if a[-1].endswith("reel.mp4")][0]
    assert "amix" in final[final.index("-filter_complex") + 1]


def test_pexels_not_configured_skips_broll_with_warning(genEnv):
    pack = {**FULL, "carousel": None, "image": None, "story": None}
    pack = {k: v for k, v in pack.items() if v is not None}
    idea = _seedIdea(pack, [])
    rec = Recorder(brollProvider=None, brollWarning=broll.WARNING_NOT_CONFIGURED)
    assert generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps) == "done:1/1"
    reel = _drafts()["REELS"]
    assert reel["status"] == models.STATUS_PENDING_APPROVAL
    assert broll.WARNING_NOT_CONFIGURED in reel["warnings"]
    assert generate.WARN_NO_MUSIC in reel["warnings"]  # no music bed either
    assert reel["brollAttribution"] == []
    final = [a for a in rec.argvs if a[-1].endswith("reel.mp4")][0]
    assert "amix" not in final[final.index("-filter_complex") + 1]
    # every segment fell back to a plain background
    assert sum(1 for a in rec.argvs if "lavfi" in a) == 3


def test_missing_sonovid_clip_is_a_warning(genEnv):
    idea = _seedIdea({"angle": "a", "story": {"text": "x"}, "caption": "", "hashtags": [], "sonovidPrompt": "p"})
    rec = Recorder()
    generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps)
    assert generate.WARN_SONOVID_MISSING in _drafts()["STORIES"]["warnings"]


def test_one_failed_format_fails_only_that_draft(genEnv):
    idea = _seedIdea(FULL, MEDIA)
    rec = Recorder(brollProvider=FakeBroll(), failOn="image.jpg")
    assert generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps) == "done:3/4"
    d = _drafts()
    assert d["IMAGE"]["status"] == models.STATUS_FAILED and "boom" in d["IMAGE"]["failureReason"]
    stored = ideas.getIdea(ALICE, idea["ideaId"])
    assert stored["status"] == models.STATUS_PENDING_APPROVAL
    assert any("IMAGE" in w for w in stored["warnings"])


def test_all_failed_marks_idea_failed_with_reason(genEnv):
    idea = _seedIdea({**FULL, "carousel": {"slides": [{"heading": "x"}]}}, MEDIA)
    rec = Recorder(tts=FakeTTS(fail=True), failOn=".jpg")
    assert generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps) == "failed:all-drafts"
    stored = ideas.getIdea(ALICE, idea["ideaId"])
    assert stored["status"] == models.STATUS_FAILED
    assert "polly is down" in stored["failureReason"]
    assert all(d["status"] == models.STATUS_FAILED for d in _drafts().values())


@pytest.mark.parametrize("msg", [
    {"ownerSub": ALICE, "attempt": 1}, {"ideaId": "x", "attempt": 1}, {"ownerSub": ALICE, "ideaId": "x", "attempt": "z"},
])
def test_bad_messages_are_skipped(genEnv, msg):
    assert generate.process(msg, deps=Recorder().deps).startswith("skipped")


def test_stale_attempt_and_wrong_status_are_noops(genEnv):
    idea = _seedIdea(FULL, MEDIA, attempt=2)
    rec = Recorder()
    assert generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps) == "skipped:stale-attempt"
    idea2 = _seedIdea(FULL, MEDIA, status="idea")
    assert generate.process({"ownerSub": ALICE, "ideaId": idea2["ideaId"], "attempt": 1}, deps=rec.deps) == "skipped:stale-attempt"
    assert rec.argvs == [] and _drafts() == {}


def test_other_owner_message_cannot_touch_idea(genEnv):
    idea = _seedIdea(FULL, MEDIA)
    assert generate.process({"ownerSub": BOB, "ideaId": idea["ideaId"], "attempt": 1},
                            deps=Recorder().deps) == "skipped:no-idea"


def test_duplicate_delivery_is_claimed_once(genEnv):
    idea = _seedIdea({"angle": "a", "story": {"text": "x"}, "caption": "", "hashtags": []})
    now = datetime.now(timezone.utc)
    assert generate._claim(ALICE, idea["ideaId"], 1, now) is True
    assert generate._claim(ALICE, idea["ideaId"], 1, now) is False
    assert generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1},
                            deps=Recorder().deps, now=now) == "skipped:claimed"
    # ...but a crashed worker's claim goes stale and can be retaken
    assert generate._claim(ALICE, idea["ideaId"], 1, now + timedelta(minutes=17)) is True


def test_retry_reuses_drafts_and_skips_finished_ones(genEnv):
    pack = {"angle": "a", "story": {"text": "x"}, "image": {"heading": "y"}, "caption": "", "hashtags": []}
    idea = _seedIdea(pack)
    storyId = generate.draftIdFor(ALICE, idea["ideaId"], 1, "STORIES")
    assert storyId == generate.draftIdFor(ALICE, idea["ideaId"], 1, "STORIES")  # deterministic
    assert storyId != generate.draftIdFor(ALICE, idea["ideaId"], 2, "STORIES")
    generate._ensureDraft(ALICE, idea, 1, "STORIES", storyId)
    generate._finishDraft(ALICE, storyId, {"mediaKeys": ["k"], "usedMedia": [], "warnings": []}, [])
    rec = Recorder()
    assert generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps) == "done:2/2"
    assert [a[-1] for a in rec.argvs if a[-1].endswith(".jpg")] and not any(a[-1].endswith("story.jpg") for a in rec.argvs)
    assert len(_drafts()) == 2


def test_handler_reports_batch_failures_only_for_crashes(genEnv, monkeypatch):
    monkeypatch.setattr(generate, "process", lambda msg: (_ for _ in ()).throw(RuntimeError("x")) if msg.get("boom") else "ok")
    resp = generate.handler({"Records": [{"messageId": "1", "body": json.dumps({"boom": 1})},
                                         {"messageId": "2", "body": json.dumps({"ideaId": "a"})}]}, None)
    assert resp == {"batchItemFailures": [{"itemIdentifier": "1"}]}


def test_crash_after_claim_marks_idea_failed(genEnv, monkeypatch):
    idea = _seedIdea({"angle": "a", "story": {"text": "x"}, "caption": "", "hashtags": []})
    monkeypatch.setattr(generate, "_render", lambda *a: (_ for _ in ()).throw(RuntimeError("disk full")))
    assert generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}) == "failed:error"
    stored = ideas.getIdea(ALICE, idea["ideaId"])
    assert stored["status"] == models.STATUS_FAILED and "disk full" in stored["failureReason"]


# --- Pexels provider -----------------------------------------------------------------


def test_pexels_load_not_configured_never_raises(genEnv):
    provider, warning = broll.loadProvider()
    assert provider is None and warning == broll.WARNING_NOT_CONFIGURED
    genEnv.ssm.params[integrations.PEXELS_API_KEY_PARAM] = {"Type": "SecureString", "Value": "   "}
    assert broll.loadProvider()[0] is None  # blank == not configured
    genEnv.ssm.params[integrations.PEXELS_API_KEY_PARAM] = {"Type": "SecureString", "Value": "pk"}
    provider, warning = broll.loadProvider()
    assert isinstance(provider, broll.PexelsBroll) and warning is None


def test_pexels_ssm_error_degrades_to_warning(genEnv, monkeypatch):
    def boom():
        raise RuntimeError("throttled")
    monkeypatch.setattr(integrations, "_client", boom)
    provider, warning = broll.loadProvider()
    assert provider is None and "could not be read" in warning


class _Resp:
    def __init__(self, data):
        self.data = data

    def read(self, n=-1):
        d, self.data = self.data, b""
        return d

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_pexels_search_picks_portrait_mp4_and_attribution():
    seen = []
    payload = {"videos": [{"id": 9, "url": "https://www.pexels.com/video/9/", "user": {"name": "Bo", "url": "https://www.pexels.com/@bo"},
                           "video_files": [
                               {"file_type": "video/mp4", "width": 1920, "height": 1080, "link": "https://videos.pexels.com/land.mp4"},
                               {"file_type": "video/mp4", "width": 720, "height": 1280, "link": "https://videos.pexels.com/sd.mp4"},
                               {"file_type": "video/mp4", "width": 1080, "height": 1920, "link": "https://videos.pexels.com/hd.mp4"},
                           ]}]}

    def opener(req, timeout):
        seen.append(req)
        return _Resp(json.dumps(payload).encode())
    clip = broll.PexelsBroll("secret-key", opener=opener).search("city night")
    assert clip["url"] == "https://videos.pexels.com/hd.mp4"
    assert clip["attribution"] == {"provider": "pexels", "videoId": 9, "sourceUrl": "https://www.pexels.com/video/9/",
                                   "photographer": "Bo", "photographerUrl": "https://www.pexels.com/@bo", "query": "city night"}
    assert seen[0].get_header("Authorization") == "secret-key"
    assert "orientation=portrait" in seen[0].full_url


def test_pexels_refuses_foreign_download_hosts(tmp_path):
    p = broll.PexelsBroll("k", opener=lambda req, timeout: _Resp(b"x"))
    with pytest.raises(ValueError):
        p.download("https://evil.example.com/v.mp4", str(tmp_path / "v.mp4"))
    with pytest.raises(ValueError):
        p.download("http://videos.pexels.com/v.mp4", str(tmp_path / "v.mp4"))
    p.download("https://videos.pexels.com/v.mp4", str(tmp_path / "v.mp4"))
    assert os.path.getsize(tmp_path / "v.mp4") == 1
