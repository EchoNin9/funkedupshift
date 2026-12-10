"""scripts/content_scriptwriter.py (JIN-17): local validation + house rules, base-URL
resolution, token hygiene, submit guards, HTTP retry policy. No network: the
transport (`_urlopen`) is replaced in every test that reaches the HTTP layer."""
import copy
import importlib.util
import io
import json
import sys
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src" / "lambda"))

EXAMPLE = ROOT / "docs" / "content" / "examples" / "script-pack-example.json"
TOKEN = "fus_ct_SECRETsecretSECRETsecretSECRETsecret1234567"
BASE = "https://api.example.test"
IDEA_ID = "11111111-2222-4333-8444-555555555555"
MEDIA_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


def _load():
    spec = importlib.util.spec_from_file_location("content_scriptwriter", ROOT / "scripts" / "content_scriptwriter.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CS = _load()


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("network access in a test")
    monkeypatch.setattr(CS, "_urlopen", boom)
    monkeypatch.setattr(CS, "_sleep", lambda s: None)


def _pack():
    return json.loads(EXAMPLE.read_text())


def _write(tmp_path, pack, name="pack.json"):
    p = tmp_path / name
    p.write_text(json.dumps(pack))
    return str(p)


def _run(argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    code = CS.main(argv, env=env if env is not None else {}, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


ENV = {CS.TOKEN_ENV: TOKEN, CS.BASE_ENV: BASE}


class _Resp:
    def __init__(self, status, body):
        self.status = status
        self._body = json.dumps(body).encode() if not isinstance(body, (bytes, str)) else (
            body.encode() if isinstance(body, str) else body)

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _httpError(url, status, body):
    return urllib.error.HTTPError(url, status, "err", {}, io.BytesIO(json.dumps(body).encode()))


class FakeServer:
    """Scripted transport: a list of (status, body) or Exception per call."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, req, timeout=None):
        assert timeout, "every request needs a timeout"
        self.calls.append({"method": req.get_method(), "url": req.full_url, "headers": dict(req.header_items()),
                           "body": json.loads(req.data) if req.data else None})
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        status, body = a
        if status >= 400:
            raise _httpError(req.full_url, status, body)
        return _Resp(status, body)


def _idea(**kw):
    idea = {"ideaId": IDEA_ID, "status": "idea", "title": "t", "media": [],
            "account": {"handle": "funkedupshift", "styleProfile": {"notes": "", "referencePostUrls": []}}}
    idea.update(kw)
    return {"idea": idea}


# --- validate -----------------------------------------------------------------


def test_worked_example_passes_validate_with_no_warnings(tmp_path):
    code, out, err = _run(["validate", str(EXAMPLE)])
    assert code == 0, err
    assert "OK:" in out and "reel, carousel, story" in out
    assert "ERROR" not in err and "WARNING" not in err


def test_prompt_template_example_matches_committed_example():
    text = (ROOT / "docs" / "content" / "scriptwriter-prompt.md").read_text(encoding="utf-8")
    block = text.rsplit("```json\n", 1)[1].split("\n```", 1)[0]
    assert json.loads(block) == json.loads(EXAMPLE.read_text(encoding="utf-8"))


def test_validate_reports_schema_errors(tmp_path):
    pack = _pack()
    pack["story"]["text"] = "x" * 251
    pack["surprise"] = 1
    code, out, err = _run(["validate", _write(tmp_path, pack)])
    assert code == 1
    assert "story.text must be at most 250" in err
    assert "unknown field 'surprise'" in err


def test_validate_reel_over_60s_is_an_error(tmp_path):
    pack = _pack()
    pack["reel"]["shots"].append({"description": "long", "durationSec": 40})
    code, _, err = _run(["validate", _write(tmp_path, pack)])
    assert code == 1 and "a Reel may be at most 60s" in err


def test_validate_bad_json_and_missing_file(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{nope")
    assert _run(["validate", str(p)])[0] == 1
    code, _, err = _run(["validate", str(tmp_path / "missing.json")])
    assert code == 1 and "cannot read" in err


def test_validate_needs_no_token_or_network(tmp_path):
    assert _run(["validate", str(EXAMPLE)], env={})[0] == 0


# --- house rules ----------------------------------------------------------------


def _rules(pack, idea=None):
    norm = CS.scriptpack.validateScriptPack(pack)
    return CS.houseRules(norm, idea)


@pytest.mark.parametrize("n,ok", [(14, False), (15, True), (25, True), (26, False), (0, False)])
def test_hashtag_count_house_rule(n, ok):
    pack = _pack()
    pack["hashtags"] = ["#funkedupshift"] + [f"#tag{i}" for i in range(n - 1)] if n else []
    errors, _ = _rules(pack)
    assert any("15-25" in e for e in errors) is (not ok)


def test_hashtag_count_is_after_dedupe():
    pack = _pack()
    pack["hashtags"] = ["#funkedupshift"] + ["#Same", "same", "#same"] * 5 + [f"#t{i}" for i in range(10)]
    errors, _ = _rules(pack)
    assert any("got 12" in e for e in errors)


def test_brand_hashtag_missing_is_a_warning():
    pack = _pack()
    pack["hashtags"] = [h for h in pack["hashtags"] if h != "#funkedupshift"] + ["#extra"]
    errors, warnings = _rules(pack)
    assert not errors
    assert any("#funkedupshift" in w for w in warnings)


@pytest.mark.parametrize("caption,ok", [
    ("Body.\n\nMore at funkedupshift.com", True),
    ("Body.\n\nMore at FunkedUpShift.com\nVisuals: AI-generated.", True),
    ("Body.\nfunkedupshift.com\n\n", True),
    ("funkedupshift.com\n\nThen some other closing line.", False),
    ("No call to action at all.", False),
    ("", False),
])
def test_caption_must_end_with_cta(caption, ok):
    pack = _pack()
    pack["caption"] = caption + ("" if "AI-generated" in caption else "\nVisuals: AI-generated")
    errors, _ = _rules(pack)
    assert any("call to action" in e for e in errors) is (not ok)


def test_ai_disclosure_required_with_image_prompts():
    pack = _pack()
    pack["caption"] = "Body.\n\nMore at funkedupshift.com"
    errors, _ = _rules(pack)
    assert any("disclose AI visuals" in e for e in errors)
    pack["imagePrompts"] = []
    errors, _ = _rules(pack)
    assert not any("disclose AI visuals" in e for e in errors)


def test_ai_disclosure_required_with_sonovid_prompt_and_warns_about_wait():
    pack = _pack()
    pack["imagePrompts"] = []
    pack["caption"] = "Body.\n\nMore at funkedupshift.com"
    pack["sonovidPrompt"] = "A 5 second clip of a robot juggling teacups, 9:16."
    errors, warnings = _rules(pack)
    assert any("disclose AI visuals" in e for e in errors)
    assert any("sonovid worker" in w for w in warnings)


def test_ai_disclosure_required_for_ai_idea_media():
    pack = _pack()
    pack["imagePrompts"] = []
    pack["caption"] = "Body.\n\nMore at funkedupshift.com"
    pack["image"] = {"heading": "h", "mediaId": MEDIA_ID}
    idea = _idea(media=[{"mediaId": MEDIA_ID, "kind": "image", "isAiGenerated": True}])["idea"]
    errors, _ = _rules(pack, idea)
    assert any("disclose AI visuals" in e for e in errors)
    idea["media"][0]["isAiGenerated"] = False
    assert not _rules(pack, idea)[0]


@pytest.mark.parametrize("kind,required", [("image", True), ("video", True), ("music", False)])
def test_ai_disclosure_required_for_unreferenced_ai_idea_media(kind, required):
    # The renderer fills slides/shots that name no mediaId with the idea's own
    # images and videos, so an AI visual attached to the idea needs the
    # disclosure even when the pack never references it.
    pack = _pack()
    pack["imagePrompts"] = []
    pack["caption"] = "Body.\n\nMore at funkedupshift.com"
    assert not CS.scriptpack.referencedMediaIds(pack)
    idea = _idea(media=[{"mediaId": MEDIA_ID, "kind": kind, "isAiGenerated": True}])["idea"]
    errors, _ = _rules(pack, idea)
    assert any("disclose AI visuals" in e for e in errors) is required
    pack["caption"] += "\nVisuals: AI-generated."
    assert not _rules(pack, idea)[0]


def test_submit_refuses_unreferenced_ai_media_without_disclosure(monkeypatch, tmp_path):
    pack = _pack()
    pack["imagePrompts"] = []
    pack["caption"] = "Body.\n\nMore at funkedupshift.com"
    srv = FakeServer((200, _idea(media=[{"mediaId": MEDIA_ID, "kind": "image", "isAiGenerated": True}])))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, out, err = _run(["submit", IDEA_ID, _write(tmp_path, pack)], env=ENV)
    assert code == 1 and "disclose AI visuals" in err and "NOT SUBMITTED" in out
    assert [c["method"] for c in srv.calls] == ["GET"]


@pytest.mark.parametrize("content", [
    {"ideas": [{"ideaId": IDEA_ID, "media": []}]},   # whole `list` output
    {"ideaId": IDEA_ID},                               # no media list
    {"idea": {"media": []}},                           # no ideaId
    [1, 2],
])
def test_validate_idea_file_must_be_one_idea(tmp_path, content):
    code, out, err = _run(["validate", str(EXAMPLE), "--idea", _write(tmp_path, content, "idea.json")])
    assert code == 1 and "is not one idea" in err


def test_validate_with_idea_file_runs_media_checks(tmp_path):
    pack = _pack()
    pack["imagePrompts"] = []
    pack["caption"] = "Body.\n\nMore at funkedupshift.com"
    packPath = _write(tmp_path, pack)
    code, _, err = _run(["validate", packPath])
    assert code == 0 and "--idea" in err
    ideaPath = _write(tmp_path, _idea(media=[{"mediaId": MEDIA_ID, "kind": "video", "isAiGenerated": True}]),
                      "idea.json")
    code, out, err = _run(["validate", packPath, "--idea", ideaPath])
    assert code == 1 and "disclose AI visuals" in err


def test_media_not_attached_to_idea_is_an_error():
    pack = _pack()
    pack["image"] = {"heading": "h", "mediaId": MEDIA_ID}
    errors, _ = _rules(pack, _idea()["idea"])
    assert any("not attached" in e for e in errors)


def test_engagement_bait_is_an_error():
    pack = _pack()
    pack["caption"] = "Tag a friend who needs this!\n\nMore at funkedupshift.com\nVisuals: AI-generated"
    errors, _ = _rules(pack)
    assert any("engagement bait" in e for e in errors)


@pytest.mark.parametrize("line", [
    "Tag your files automatically with one prompt.",
    "Here's what it would look like if AI ran your inbox.",
    "Share your results with your team.",
    "Comment on any doc in seconds.",
])
def test_ordinary_captions_are_not_engagement_bait(line):
    pack = _pack()
    pack["caption"] = f"{line}\n\nMore at funkedupshift.com\nVisuals: AI-generated."
    errors, _ = _rules(pack)
    assert not any("engagement bait" in e for e in errors), errors


@pytest.mark.parametrize("line", [
    "Tag someone who needs this.", "Like if you agree!", "Comment YES for the prompt.",
    "Comment \"yes\" below", "Double tap if this helped", "Share this if you learned something",
    "Tag your bestie.",
])
def test_engagement_bait_phrases(line):
    pack = _pack()
    pack["caption"] = f"{line}\n\nMore at funkedupshift.com\nVisuals: AI-generated."
    errors, _ = _rules(pack)
    assert any("engagement bait" in e for e in errors)


@pytest.mark.parametrize("disclosure,ok", [
    ("Visuals: AI-generated.", True),
    ("Visual: AI generated", True),
    ("visuals: partly AI-generated", True),
    ("Visuals: not AI-generated.", False),
    ("These visuals are not AI-generated.", False),
    ("Not AI-generated, promise.", False),
])
def test_ai_disclosure_must_be_a_positive_visuals_line(disclosure, ok):
    pack = _pack()  # has imagePrompts, so the disclosure is required
    pack["caption"] = f"Body.\n\nMore at funkedupshift.com\n{disclosure}"
    errors, _ = _rules(pack)
    assert any("disclose AI visuals" in e for e in errors) is (not ok)


def test_warnings_for_inline_hashtags_aspect_ratio_and_reel_mismatch():
    pack = _pack()
    pack["caption"] = "Body #ai\n\nMore at funkedupshift.com\nVisuals: AI-generated"
    pack["imagePrompts"] = ["A cat in a hat, flat illustration, no logos."]
    pack["reel"]["voiceover"] = [{"text": "short", "durationSec": 3}]
    errors, warnings = _rules(pack)
    assert not errors
    text = " ".join(warnings)
    assert "caption contains #hashtags" in text
    assert "aspect ratio" in text
    assert "voiceover totals 3s" in text


@pytest.mark.parametrize("keep,feedWarn,reelWarn", [
    (("reel", "carousel", "story"), False, False),
    (("reel", "image", "story"), False, False),  # slop: Reel + single image + Story
    (("reel", "carousel"), False, False),
    (("reel", "story"), True, False),  # the JIN-14 slop pack: no feed post
    (("reel",), True, False),
    (("carousel", "story"), False, True),
])
def test_pack_without_reel_or_feed_post_is_a_warning_not_an_error(keep, feedWarn, reelWarn):
    pack = _pack()
    pack.setdefault("image", {"heading": "One still", "body": "b"})
    for k in ("reel", "carousel", "image", "story"):
        if k not in keep:
            pack.pop(k, None)
    errors, warnings = _rules(pack)
    assert not errors
    assert any("no feed post" in w for w in warnings) is feedWarn
    assert any("include a `reel`" in w for w in warnings) is reelWarn


# --- base URL (env only) ---------------------------------------------------------


def test_resolve_base_from_env_strips_slash():
    assert CS.resolveBase({CS.BASE_ENV: "https://api.example.test/"}) == BASE


def test_resolve_base_is_required_no_fallback():
    with pytest.raises(CS.CliError) as e:
        CS.resolveBase({})
    assert e.value.code == 2 and "FUS_CONTENT_API_BASE not set" in str(e.value)


def test_list_without_base_exits_2_before_any_network():
    code, out, err = _run(["list"], env={CS.TOKEN_ENV: TOKEN})
    assert code == 2 and "FUS_CONTENT_API_BASE not set" in err
    assert TOKEN not in out + err


def test_resolve_base_requires_https():
    with pytest.raises(CS.CliError) as e:
        CS.resolveBase({CS.BASE_ENV: "http://api.example.test"})
    assert e.value.code == 2


# --- token hygiene ---------------------------------------------------------------------


def test_missing_token_exits_2_before_any_network():
    code, out, err = _run(["list"], env={CS.BASE_ENV: BASE})
    assert code == 2
    assert "FUS_CONTENT_API_TOKEN not set" in err


def test_token_format_mirrors_the_server():
    from content import tokens
    assert CS._TOKEN_RE.pattern == tokens._TOKEN_RE.pattern
    assert CS._TOKEN_RE.fullmatch(TOKEN)


@pytest.mark.parametrize("bad", [
    "fus_ct_SECRETabc\ndef",                      # control character: http.client would repr it in a ValueError
    TOKEN + "\r\nX-Injected: 1",
    "fus_ct_SECRETtooshort",
    TOKEN[:-1] + "!",
    "Bearer " + TOKEN,
])
def test_malformed_token_rejected_without_echo_or_network(bad):
    code, out, err = _run(["list"], env={CS.TOKEN_ENV: bad, CS.BASE_ENV: BASE})
    assert code == 2 and "is not a machine token" in err
    assert "SECRET" not in out + err


def test_scrub_masks_repr_forms_of_the_token():
    tok = "fus_ct_SECRETabc\ndef"
    msg = f"Invalid header value {('Bearer ' + tok).encode()!r} and {tok!r} and {tok}"
    scrubbed = CS._scrub(msg, tok)
    assert "SECRETabc" not in scrubbed and "def" not in scrubbed.replace("undef", "")


def test_usage_errors_exit_1_not_2():
    with pytest.raises(SystemExit) as e:
        CS.main(["submit"], env={}, out=io.StringIO(), err=io.StringIO())
    assert e.value.code == 1


def test_token_is_not_a_cli_argument():
    with pytest.raises(SystemExit):
        CS.buildParser().parse_args(["list", "--token", TOKEN])


@pytest.mark.parametrize("status,phrase", [(401, "missing, invalid or revoked"), (403, "lacks the needed scope")])
def test_auth_errors_explain_and_never_echo_token(monkeypatch, status, phrase):
    # A server that (wrongly) echoes the token must still not leak it.
    srv = FakeServer((status, {"error": f"bad token {TOKEN}"}))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, out, err = _run(["list"], env=ENV)
    assert code == CS.EXIT_AUTH == 3
    assert phrase in err
    assert TOKEN not in out + err
    assert srv.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"


def test_network_error_never_echoes_token(monkeypatch):
    srv = FakeServer(urllib.error.URLError(f"boom {TOKEN}"), urllib.error.URLError(f"boom {TOKEN}"))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, out, err = _run(["list"], env=ENV)
    assert code == 2
    assert "network error" in err and TOKEN not in out + err


def test_api_error_exception_text_has_no_token(monkeypatch):
    monkeypatch.setattr(CS, "_urlopen", FakeServer((500, {"error": TOKEN}), (500, {"error": TOKEN})))
    client = CS.Client(BASE, TOKEN)
    with pytest.raises(CS.ApiError) as e:
        client.listIdeas()
    assert TOKEN not in str(e.value) and TOKEN not in repr(client)


def test_unexpected_exception_is_scrubbed(monkeypatch):
    def explode(*a, **kw):
        raise RuntimeError(f"weird {TOKEN}")
    monkeypatch.setattr(CS, "cmdList", explode)
    monkeypatch.setitem(CS.COMMANDS, "list", explode)
    code, out, err = _run(["list"], env=ENV)
    assert code == 2 and TOKEN not in err and "RuntimeError" in err


# --- HTTP layer: retry policy -------------------------------------------------------------


def test_list_prints_json_and_passes_account_filter(monkeypatch):
    srv = FakeServer((200, {"ideas": [{"ideaId": IDEA_ID}]}))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, out, err = _run(["list", "--account-id", "acc 1"], env=ENV)
    assert code == 0
    assert json.loads(out) == {"ideas": [{"ideaId": IDEA_ID}]}
    assert srv.calls[0]["url"] == f"{BASE}/content/machine/ideas?accountId=acc+1"
    assert srv.calls[0]["method"] == "GET"


def test_get_quotes_the_id(monkeypatch):
    srv = FakeServer((404, {"error": "not found"}))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, _, err = _run(["get", "../tokens"], env=ENV)
    assert code == 1 and "HTTP 404" in err
    assert srv.calls[0]["url"] == f"{BASE}/content/machine/ideas/..%2Ftokens"


def test_retries_once_on_5xx_then_succeeds(monkeypatch):
    sleeps = []
    monkeypatch.setattr(CS, "_sleep", sleeps.append)
    srv = FakeServer((502, {"message": "bad gateway"}), (200, {"ideas": []}))
    monkeypatch.setattr(CS, "_urlopen", srv)
    assert _run(["list"], env=ENV)[0] == 0
    assert len(srv.calls) == 2 and sleeps == [CS.RETRY_BACKOFF_S]


def test_retries_once_on_network_error_then_exits_2(monkeypatch):
    srv = FakeServer(TimeoutError("timed out"), TimeoutError("timed out"))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, _, err = _run(["list"], env=ENV)
    assert code == 2 and len(srv.calls) == 2


def test_persistent_5xx_exits_2(monkeypatch):
    srv = FakeServer((503, {"error": "down"}), (503, {"error": "down"}))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, _, err = _run(["list"], env=ENV)
    assert code == 2 and "HTTP 503" in err and len(srv.calls) == 2


@pytest.mark.parametrize("status,code", [(400, 1), (401, 3), (403, 3), (404, 1), (409, 1)])
def test_never_retries_4xx(monkeypatch, status, code):
    srv = FakeServer((status, {"error": "no"}))
    monkeypatch.setattr(CS, "_urlopen", srv)
    assert _run(["list"], env=ENV)[0] == code
    assert len(srv.calls) == 1


# --- submit -------------------------------------------------------------------------------


def test_submit_refuses_invalid_pack_without_network(tmp_path):
    pack = _pack()
    pack["hashtags"] = ["#funkedupshift"]
    code, out, err = _run(["submit", IDEA_ID, _write(tmp_path, pack)], env=ENV)
    assert code == 1 and "NOT SUBMITTED" in out and "15-25" in err


def test_submit_refuses_schema_invalid_pack(tmp_path):
    pack = _pack()
    del pack["angle"]
    code, out, err = _run(["submit", IDEA_ID, _write(tmp_path, pack)], env=ENV)
    assert code == 1 and "angle is required" in err


def test_submit_dry_run_is_local_only(tmp_path):
    code, out, _ = _run(["submit", IDEA_ID, str(EXAMPLE), "--dry-run"], env={})
    assert code == 0 and "DRY RUN" in out


def test_submit_happy_path(monkeypatch):
    srv = FakeServer((200, _idea()), (200, {"ideaId": IDEA_ID, "status": "generating",
                                            "generationQueued": True, "awaitingSonovid": False}))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, out, err = _run(["submit", IDEA_ID, str(EXAMPLE)], env=ENV)
    assert code == 0, err
    assert json.loads(out)["generationQueued"] is True
    assert [c["method"] for c in srv.calls] == ["GET", "PUT"]
    put = srv.calls[1]
    assert put["url"] == f"{BASE}/content/machine/ideas/{IDEA_ID}/script-pack"
    assert put["body"] == _pack()
    assert put["headers"]["Content-type"] == "application/json"


@pytest.mark.parametrize("idea,phrase", [
    (_idea(status="generating"), "packs are only accepted in 'idea'"),
    (_idea(scriptPack={"angle": "x"}), "already has a script pack"),
])
def test_submit_refuses_non_idea_status_or_existing_pack(monkeypatch, idea, phrase):
    srv = FakeServer((200, idea))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, _, err = _run(["submit", IDEA_ID, str(EXAMPLE)], env=ENV)
    assert code == 1 and phrase in err
    assert [c["method"] for c in srv.calls] == ["GET"]


def test_submit_checks_media_against_idea(monkeypatch, tmp_path):
    pack = _pack()
    pack["image"] = {"heading": "h", "mediaId": MEDIA_ID}
    srv = FakeServer((200, _idea()))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, _, err = _run(["submit", IDEA_ID, _write(tmp_path, pack)], env=ENV)
    assert code == 1 and "not attached" in err and len(srv.calls) == 1


def test_submit_prints_server_400_errors(monkeypatch):
    srv = FakeServer((200, _idea()), (400, {"errors": ["mediaId x is not attached to this idea.", "other"]}))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, _, err = _run(["submit", IDEA_ID, str(EXAMPLE)], env=ENV)
    assert code == 1
    assert "SERVER ERROR: mediaId x is not attached" in err and "SERVER ERROR: other" in err
    assert len(srv.calls) == 2  # no retry on 400


def test_submit_409_hints_not_to_resubmit(monkeypatch):
    srv = FakeServer((200, _idea()), (409, {"error": "a script pack can only be submitted while the idea is 'idea'"}))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, _, err = _run(["submit", IDEA_ID, str(EXAMPLE)], env=ENV)
    assert code == 1 and "Do not resubmit" in err


def test_submit_5xx_on_put_retries_once_then_exits_2(monkeypatch):
    srv = FakeServer((200, _idea()), (500, {"error": "x"}), (500, {"error": "x"}))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, _, _ = _run(["submit", IDEA_ID, str(EXAMPLE)], env=ENV)
    assert code == 2 and [c["method"] for c in srv.calls] == ["GET", "PUT", "PUT"]


def test_example_is_untouched_by_tests():
    # guard: tests deep-copy; the committed example must stay valid on its own
    pack = _pack()
    assert CS.validatePack(copy.deepcopy(pack))[1] == []


# --- redirects (real urllib opener against a local server) -------------------------


@pytest.fixture
def redirectServer():
    import http.server
    import threading

    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append((self.path, self.headers.get("Authorization")))
            if self.path.startswith("/content"):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}", hits
    srv.shutdown()
    srv.server_close()


def test_redirect_is_refused_and_token_not_resent(monkeypatch, redirectServer):
    base, hits = redirectServer
    monkeypatch.setattr(CS, "_urlopen", CS._openUrl)  # the real transport, local server only
    with pytest.raises(CS.ApiError) as e:
        CS.request("GET", base + "/content/machine/ideas", token=TOKEN)
    assert e.value.code == 2 and "redirect" in str(e.value)
    assert TOKEN not in str(e.value)
    assert hits == [("/content/machine/ideas", f"Bearer {TOKEN}")]  # /elsewhere never requested


def test_redirect_exits_2_through_cli(monkeypatch):
    srv = FakeServer(urllib.error.HTTPError(BASE + "/content/machine/ideas", 302, "Found",
                                            {"Location": "http://evil.example/x"}, io.BytesIO(b"")))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, out, err = _run(["list"], env=ENV)
    assert code == 2 and "refusing to follow" in err and "evil.example" in err
    assert len(srv.calls) == 1 and TOKEN not in out + err


def test_redirect_refused_even_without_token(monkeypatch, redirectServer):
    base, hits = redirectServer
    monkeypatch.setattr(CS, "_urlopen", CS._openUrl)
    with pytest.raises(CS.ApiError) as e:
        CS.request("GET", base + "/content/x")
    assert e.value.code == 2
    assert [h[0] for h in hits] == ["/content/x"]


# --- contract: the CLI's requests through the real machine API router -------------

from tests.content_gen_env import _event, genEnv, makeIdea, makeToken  # noqa: E402,F401


class RouterTransport:
    """Turns the CLI's urllib.Request into an API Gateway event for the real
    content.routes.handler (and so content.machine.route)."""

    def __init__(self):
        from content import routes
        self.routes = routes
        self.calls = []

    def __call__(self, req, timeout=None):
        assert timeout
        parts = urllib.parse.urlsplit(req.full_url)
        assert parts.scheme + "://" + parts.netloc == BASE
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()} or None
        headers = {k.lower(): v for k, v in req.header_items()}
        raw = req.data.decode() if req.data else None
        path = urllib.parse.unquote(parts.path)
        self.calls.append((req.get_method(), path, qs))
        resp = self.routes.handler(_event(req.get_method(), path, sub=None, qs=qs, headers=headers, raw=raw), None)
        body = resp["body"].encode() if isinstance(resp["body"], str) else resp["body"]
        if resp["statusCode"] >= 400:
            raise urllib.error.HTTPError(req.full_url, resp["statusCode"], "err", {}, io.BytesIO(body))
        return _Resp(resp["statusCode"], body)


def test_contract_list_get_submit_through_machine_router(monkeypatch, genEnv):  # noqa: F811
    token, _ = makeToken(scopes=("ideas:read", "scripts:write"))
    idea = makeIdea(title="Voice note to to-do list")
    env = {CS.TOKEN_ENV: token, CS.BASE_ENV: BASE}
    transport = RouterTransport()
    monkeypatch.setattr(CS, "_urlopen", transport)

    code, out, err = _run(["list", "--account-id", idea["accountId"]], env=env)
    assert code == 0, err
    listed = json.loads(out)["ideas"]
    assert [i["ideaId"] for i in listed] == [idea["ideaId"]]
    assert listed[0]["account"]["accountId"] == idea["accountId"]

    code, out, err = _run(["get", idea["ideaId"]], env=env)
    assert code == 0, err
    assert json.loads(out)["idea"]["status"] == "idea"

    code, out, err = _run(["submit", idea["ideaId"], str(EXAMPLE)], env=env)
    assert code == 0, err
    result = json.loads(out)
    assert result["ideaId"] == idea["ideaId"] and result["awaitingSonovid"] is False
    assert [c[0] for c in transport.calls] == ["GET", "GET", "GET", "PUT"]

    # Once submitted, the idea is no longer listed and a resubmit is refused before any PUT.
    assert json.loads(_run(["list"], env=env)[1])["ideas"] == []
    n = len(transport.calls)
    code, out, err = _run(["submit", idea["ideaId"], str(EXAMPLE)], env=env)
    assert code == 1 and "NOT SUBMITTED" in err
    assert [c[0] for c in transport.calls[n:]] == ["GET"]
    assert TOKEN not in out + err and token not in out + err


def test_contract_wrong_scope_exits_3(monkeypatch, genEnv):  # noqa: F811
    token, _ = makeToken(scopes=("media:write",))
    monkeypatch.setattr(CS, "_urlopen", RouterTransport())
    code, out, err = _run(["list"], env={CS.TOKEN_ENV: token, CS.BASE_ENV: BASE})
    assert code == 3 and "403" in err and token not in out + err
