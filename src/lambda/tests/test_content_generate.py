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
    def __init__(self, tts=None, brollProvider=None, brollWarning=None, music=(), failOn=None, probe=2.0,
                 failWhen=None, failDownload=None):
        self.argvs, self.uploads, self.downloads, self.timeouts = [], [], [], []
        self.failOn = failOn
        self.failWhen = failWhen  # argv -> bool
        self.failDownload = failDownload

        def download(key, path):
            if self.failDownload and self.failDownload in key:
                raise IOError("s3 read failed")
            self.downloads.append(key)
            open(path, "wb").close()

        self.deps = generate.Deps(
            tts=tts or FakeTTS(),
            loadBroll=lambda: (brollProvider, brollWarning),
            run=self.run, probe=lambda p: probe,
            download=download,
            upload=lambda path, key, ct: self.uploads.append((key, ct)),
            listMusic=lambda sub: list(music),
        )

    def run(self, argv, timeout=None):
        self.timeouts.append(timeout)
        if (self.failOn and self.failOn in argv[-1]) or (self.failWhen and self.failWhen(argv)):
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
    monkeypatch.setattr(generate, "process",
                        lambda msg, context=None: (_ for _ in ()).throw(RuntimeError("x")) if msg.get("boom") else "ok")
    resp = generate.handler({"Records": [{"messageId": "1", "body": json.dumps({"boom": 1})},
                                         {"messageId": "2", "body": json.dumps({"ideaId": "a"})}]}, None)
    assert resp == {"batchItemFailures": [{"itemIdentifier": "1"}]}


def test_crash_after_claim_marks_idea_failed(genEnv, monkeypatch):
    idea = _seedIdea({"angle": "a", "story": {"text": "x"}, "caption": "", "hashtags": []})
    monkeypatch.setattr(generate, "_render", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full")))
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


# --- JIN-12 review fixes ---------------------------------------------------------------


class FakeContext:
    """Lambda context whose clock advances `stepMs` on every read."""

    def __init__(self, remainingMs, stepMs=0):
        self.remaining = remainingMs
        self.stepMs = stepMs

    def get_remaining_time_in_millis(self):
        r = self.remaining
        self.remaining -= self.stepMs
        return r


def test_out_of_time_fails_remaining_drafts_and_settles_the_idea(genEnv):
    idea = _seedIdea(FULL, MEDIA)
    rec = Recorder(brollProvider=FakeBroll())
    ctx = FakeContext(generate.TIME_SAFETY_MS - 1)  # already below the safety margin
    out = generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps, context=ctx)
    assert out == "failed:all-drafts"
    d = _drafts()
    assert set(d) == {"REELS", "CAROUSEL", "IMAGE", "STORIES"}
    assert all(x["status"] == models.STATUS_FAILED and x["failureReason"] == generate.REASON_TIMEOUT for x in d.values())
    stored = ideas.getIdea(ALICE, idea["ideaId"])
    assert stored["status"] == models.STATUS_FAILED and "timed out" in stored["failureReason"]
    assert rec.argvs == []  # nothing was started


def test_time_runs_out_midway_keeps_finished_drafts(genEnv):
    pack = {"angle": "a", "image": {"heading": "y"}, "story": {"text": "x"}, "caption": "", "hashtags": []}
    idea = _seedIdea(pack)
    # plenty of time for the image, then the clock jumps past the margin
    ctx = FakeContext(generate.TIME_SAFETY_MS + 200_000, stepMs=100_000)
    rec = Recorder()
    out = generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps, context=ctx)
    assert out == "done:1/2"
    d = _drafts()
    assert d["IMAGE"]["status"] == models.STATUS_PENDING_APPROVAL
    assert d["STORIES"]["status"] == models.STATUS_FAILED and d["STORIES"]["failureReason"] == generate.REASON_TIMEOUT
    stored = ideas.getIdea(ALICE, idea["ideaId"])
    assert stored["status"] == models.STATUS_PENDING_APPROVAL
    assert any("timed out" in w for w in stored["warnings"])


def test_ffmpeg_timeout_is_capped_by_the_lambda_deadline(genEnv):
    idea = _seedIdea({"angle": "a", "image": {"heading": "y"}, "caption": "", "hashtags": []})
    rec = Recorder()
    ctx = FakeContext(200_000)  # 200 s left
    generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps, context=ctx)
    assert rec.timeouts == [200 - generate.STEP_SAFETY_S]
    rec2 = Recorder()
    idea2 = _seedIdea({"angle": "a", "image": {"heading": "y"}, "caption": "", "hashtags": []})
    generate.process({"ownerSub": ALICE, "ideaId": idea2["ideaId"], "attempt": 1}, deps=rec2.deps)
    assert rec2.timeouts == [generate.FFMPEG_STEP_TIMEOUT_S]  # no context: the normal cap


def test_ffmpeg_killed_at_the_deadline_reports_render_timed_out(genEnv):
    idea = _seedIdea({"angle": "a", "image": {"heading": "y"}, "caption": "", "hashtags": []})
    ctx = FakeContext(generate.TIME_SAFETY_MS + 1000, stepMs=40_000)  # time drains while ffmpeg runs
    rec = Recorder(failOn="image.jpg")
    generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps, context=ctx)
    assert _drafts()["IMAGE"]["failureReason"] == generate.REASON_TIMEOUT


def test_regenerate_fails_drafts_left_generating_by_a_dead_attempt(genEnv):
    pack = {"angle": "a", "story": {"text": "x"}, "image": {"heading": "y"}, "caption": "", "hashtags": []}
    idea = _seedIdea(pack)
    # attempt 1's worker created its drafts and died (timeout / OOM)
    for fmt in ("STORIES", "IMAGE"):
        generate._ensureDraft(ALICE, idea, 1, fmt, generate.draftIdFor(ALICE, idea["ideaId"], 1, fmt))
    stored = storage.getItem(ALICE, storage.ideaSk(idea["ideaId"]))
    stored["generateRequestedAt"] = "2026-01-01T00:00:00Z"  # stale -> regenerate allowed
    storage.putItem(stored)
    ideas.requestGenerate(ALICE, idea["ideaId"])
    old = [d for d in storage.queryOwner(ALICE, "DRAFT#") if int(d["attempt"]) == 1]
    assert len(old) == 2
    assert all(d["status"] == models.STATUS_FAILED and d["failureReason"] == ideas.REASON_SUPERSEDED for d in old)
    assert int(ideas.getIdea(ALICE, idea["ideaId"])["generateAttempt"]) == 2


def test_regenerate_leaves_finished_drafts_alone(genEnv):
    pack = {"angle": "a", "story": {"text": "x"}, "caption": "", "hashtags": []}
    idea = _seedIdea(pack)
    did = generate.draftIdFor(ALICE, idea["ideaId"], 1, "STORIES")
    generate._ensureDraft(ALICE, idea, 1, "STORIES", did)
    generate._finishDraft(ALICE, did, {"mediaKeys": ["k"], "usedMedia": [], "warnings": []}, [])
    assert ideas.failSupersededDrafts(ALICE, idea, 2) == 0
    assert storage.getItem(ALICE, storage.draftSk(did))["status"] == models.STATUS_PENDING_APPROVAL


def test_handler_cleans_stale_workdirs_and_passes_context(genEnv, monkeypatch):
    root = genEnv.workRoot  # genEnv points CONTENT_WORK_DIR here, never at the real /tmp
    (root / "gen-dead1").mkdir()
    (root / "gen-dead1" / "seg.mp4").write_bytes(b"x" * 10)
    (root / "keep-me").mkdir()
    seen = []
    monkeypatch.setattr(generate, "process", lambda msg, context=None: seen.append(context) or "ok")
    ctx = FakeContext(500_000)
    generate.handler({"Records": [{"messageId": "1", "body": json.dumps({"ideaId": "a"})}]}, ctx)
    assert not (root / "gen-dead1").exists() and (root / "keep-me").exists()
    assert seen == [ctx]


def test_gen_env_never_uses_the_real_temp_dir(genEnv):
    import os
    import tempfile
    root = os.environ["CONTENT_WORK_DIR"]
    assert root == str(genEnv.workRoot) and os.path.realpath(root) != os.path.realpath(tempfile.gettempdir())


def test_render_workdir_is_removed_after_a_normal_run(genEnv):
    idea = _seedIdea({"angle": "a", "story": {"text": "x"}, "caption": "", "hashtags": []})
    generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=Recorder().deps)
    assert list(genEnv.workRoot.iterdir()) == []


@pytest.mark.parametrize("body", ["[1, 2]", "\"text\"", "null", "{not json", "42"])
def test_non_object_bodies_are_dropped_not_retried(genEnv, monkeypatch, body):
    called = []
    monkeypatch.setattr(generate, "process", lambda msg, context=None: called.append(msg) or "ok")
    assert generate.handler({"Records": [{"messageId": "m", "body": body}]}, None) == {"batchItemFailures": []}
    assert called == []


REEL_ONLY = {"angle": "a", "caption": "", "hashtags": [],
             "reel": {"voiceover": [{"text": "Hook", "durationSec": 2}],
                      "shots": [{"description": "x", "durationSec": 2}]}}


def test_music_bed_mux_failure_rerenders_without_music_with_warning(genEnv):
    idea = _seedIdea(REEL_ONLY)
    music = [{"key": f"content/{ALICE}/music/t1"}]
    finalWithMusic = lambda argv: argv[-1].endswith("reel.mp4") and "amix" in argv[argv.index("-filter_complex") + 1]  # noqa: E731
    rec = Recorder(music=music, failWhen=finalWithMusic)
    out = generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps)
    assert out == "done:1/1"
    reel = _drafts()["REELS"]
    assert reel["status"] == models.STATUS_PENDING_APPROVAL
    assert generate.WARN_MUSIC_FAILED in reel["warnings"]
    final = [a for a in rec.argvs if a[-1].endswith("reel.mp4")]
    assert len(final) == 1 and "amix" not in final[0][final[0].index("-filter_complex") + 1]


def test_music_bed_download_failure_is_a_warning(genEnv):
    idea = _seedIdea(REEL_ONLY)
    rec = Recorder(music=[{"key": f"content/{ALICE}/music/t1"}], failDownload="/music/")
    assert generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps) == "done:1/1"
    reel = _drafts()["REELS"]
    assert generate.WARN_MUSIC_FAILED in reel["warnings"] and reel["status"] == models.STATUS_PENDING_APPROVAL


def test_reel_failure_without_music_still_fails_the_draft(genEnv):
    idea = _seedIdea(REEL_ONLY)
    rec = Recorder(failOn="reel.mp4")
    generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps)
    assert _drafts()["REELS"]["status"] == models.STATUS_FAILED


def test_voiceover_cut_by_the_60s_cap_is_a_warning(genEnv):
    pack = {**REEL_ONLY, "reel": {"voiceover": [{"text": f"line {i}", "durationSec": 10} for i in range(5)],
                                  "shots": [{"description": "x", "durationSec": 10}]}}
    idea = _seedIdea(pack)
    rec = Recorder(probe=14.0)  # Polly read slower than scripted: 70 s of voice
    generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps)
    reel = _drafts()["REELS"]
    assert reel["status"] == models.STATUS_PENDING_APPROVAL and float(reel["durationSec"]) == 60.0
    assert any("capped at 60s" in w and "10.0s were cut" in w for w in reel["warnings"])
    rec2 = Recorder(probe=2.0)
    idea2 = _seedIdea(pack)
    generate.process({"ownerSub": ALICE, "ideaId": idea2["ideaId"], "attempt": 1}, deps=rec2.deps)
    assert not any("cut" in w for w in [w for d in storage.queryOwner(ALICE, "DRAFT#")
                                        if d["ideaId"] == idea2["ideaId"] for w in d["warnings"]])


def test_story_and_captions_use_layout_sizes(genEnv):
    idea = _seedIdea({**REEL_ONLY, "story": {"text": "Out now"}})
    rec = Recorder()
    generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}, deps=rec.deps)
    story = [a for a in rec.argvs if a[-1].endswith("story.jpg")][0]
    assert f"fontsize={render.STORY_FONT_SIZE}" in story[story.index("-vf") + 1]
    final = [a for a in rec.argvs if a[-1].endswith("reel.mp4")][0]
    assert f"fontsize={render.CAPTION_FONT_SIZE}" in final[final.index("-filter_complex") + 1]


# --- JIN-13 auto-publish hand-off ---------------------------------------------------------


class _FakeLambda:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def invoke(self, **kw):
        if self.fail:
            raise RuntimeError("lambda down")
        self.calls.append(kw)
        return {"StatusCode": 202}


def _seedAccount(autoPublish, sub=ALICE, accountId="acct-1"):
    storage.putItem({"PK": storage.ownerPk(sub), "SK": storage.accountSk(accountId), "entityType": storage.ENTITY_ACCOUNT,
                     "accountId": accountId, "ownerSub": sub, "autoPublish": autoPublish})


def test_auto_publish_account_sends_draft_ready_ids_only(genEnv, monkeypatch):
    _seedAccount(True)
    lam = _FakeLambda()
    monkeypatch.setattr(generate, "CONTENT_API_FUNCTION", "fus-content-api")
    monkeypatch.setattr(generate, "_lambdaClient", lambda: lam)
    idea = _seedIdea(FULL, MEDIA)
    out = generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1},
                           deps=Recorder(brollProvider=FakeBroll()).deps)
    assert out == "done:4/4"
    assert len(lam.calls) == 4
    sent = {json.loads(c["Payload"])["draftId"] for c in lam.calls}
    assert sent == {d["draftId"] for d in _drafts().values()}
    for c in lam.calls:
        assert c["FunctionName"] == "fus-content-api" and c["InvocationType"] == "Event"
        assert set(json.loads(c["Payload"])) == {"source", "action", "ownerSub", "draftId"}


@pytest.mark.parametrize("autoPublish", [False, "true", None])
def test_no_draft_ready_unless_auto_publish_is_exactly_true(genEnv, monkeypatch, autoPublish):
    if autoPublish is not None:
        _seedAccount(autoPublish)
    lam = _FakeLambda()
    monkeypatch.setattr(generate, "CONTENT_API_FUNCTION", "fus-content-api")
    monkeypatch.setattr(generate, "_lambdaClient", lambda: lam)
    idea = _seedIdea(FULL, MEDIA)
    generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1},
                     deps=Recorder(brollProvider=FakeBroll()).deps)
    assert lam.calls == []


def test_draft_ready_skips_failed_drafts_and_never_fails_generation(genEnv, monkeypatch):
    _seedAccount(True)
    lam = _FakeLambda()
    monkeypatch.setattr(generate, "CONTENT_API_FUNCTION", "fus-content-api")
    monkeypatch.setattr(generate, "_lambdaClient", lambda: lam)
    idea = _seedIdea(FULL, MEDIA)
    generate.process({"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1},
                     deps=Recorder(brollProvider=FakeBroll(), failOn="story.jpg").deps)
    pending = {d["draftId"] for d in _drafts().values() if d["status"] == models.STATUS_PENDING_APPROVAL}
    assert len(pending) == 3 and {json.loads(c["Payload"])["draftId"] for c in lam.calls} == pending

    # An unreachable content API leaves the drafts in the queue; generation still succeeds.
    monkeypatch.setattr(generate, "_lambdaClient", lambda: _FakeLambda(fail=True))
    idea2 = _seedIdea(FULL, MEDIA)
    out = generate.process({"ownerSub": ALICE, "ideaId": idea2["ideaId"], "attempt": 1},
                           deps=Recorder(brollProvider=FakeBroll()).deps)
    assert out == "done:4/4"


# --- JIN-90: placeholders must survive REAL boto3 expression building ---------------
#
# The fakes above take the condition object as-is, so they never saw boto3
# name its placeholders #n0/:v0 and merge them over the caller's: `:v0`
# (mediaKeys) went out as "generating". These tests run boto3's own
# condition builder and serializer and capture the wire request at
# before-send (no network, no credentials used).


def _realTable(captured):
    import boto3
    from botocore.awsrequest import AWSResponse

    class _Body:
        def stream(self, **kw):
            yield b"{}"

    def send(request, **kw):
        captured.append(json.loads(request.body))
        return AWSResponse(request.url, 200, {}, _Body())

    # An isolated session with explicit credentials: the default session would
    # resolve AWS_PROFILE from the environment and fail on a missing profile.
    session = boto3.session.Session(aws_access_key_id="testing", aws_secret_access_key="testing",
                                    region_name="us-east-1")
    res = session.resource("dynamodb")
    res.meta.client.meta.events.register("before-send.dynamodb", send)
    return res.Table("fus-content-test")


@pytest.fixture
def _noAwsProfile(monkeypatch):
    for var in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(var, raising=False)


def test_finish_draft_sends_media_keys_list_through_real_boto3(monkeypatch, _noAwsProfile):
    captured = []
    monkeypatch.setattr(storage, "_tbl", lambda: _realTable(captured))
    keys = [f"content/{ALICE}/drafts/d1/reel.mp4"]
    generate._finishDraft(ALICE, "d1", {"mediaKeys": keys, "usedMedia": [], "warnings": []}, [])

    [req] = captured
    names, values = req["ExpressionAttributeNames"], req["ExpressionAttributeValues"]
    sets = dict(part.split(" = ") for part in req["UpdateExpression"].split(" REMOVE ")[0][4:].split(", "))
    byAttr = {names[n]: values[v] for n, v in sets.items()}
    assert byAttr["mediaKeys"] == {"L": [{"S": keys[0]}]}
    assert byAttr["status"] == {"S": models.STATUS_PENDING_APPROVAL}
    # The condition still checks status == generating, with its own value.
    condName, condValue = req["ConditionExpression"].split(" = ")
    assert names[condName] == "status" and values[condValue] == {"S": models.STATUS_GENERATING}
    assert len(set(names)) == len(sets) + 1 and len(set(values)) == len(sets) + 1


def test_update_item_refuses_placeholders_the_condition_builder_owns(monkeypatch, _noAwsProfile):
    from boto3.dynamodb.conditions import Attr

    captured = []
    monkeypatch.setattr(storage, "_tbl", lambda: _realTable(captured))
    for kwargs in ({"ExpressionAttributeValues": {":v0": ["k"]}, "UpdateExpression": "SET mediaKeys = :v0"},
                   {"ExpressionAttributeNames": {"#n1": "mediaKeys"}, "ExpressionAttributeValues": {":k": ["k"]},
                    "UpdateExpression": "SET #n1 = :k"}):
        with pytest.raises(ValueError, match="collide"):
            storage.updateItem(ALICE, "DRAFT#d1", ConditionExpression=Attr("status").eq("generating"), **kwargs)
    assert captured == []
    # A string condition has no generated placeholders: :v0 is the caller's own.
    storage.updateItem(ALICE, "DRAFT#d1", UpdateExpression="SET mediaKeys = :v0",
                       ConditionExpression="attribute_exists(PK)", ExpressionAttributeValues={":v0": ["k"]})
    assert captured[0]["ExpressionAttributeValues"] == {":v0": {"L": [{"S": "k"}]}}
