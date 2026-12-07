"""scripts/content_scriptwriter.py (JIN-17): local validation + house rules, base-URL
resolution, token hygiene, submit guards, HTTP retry policy. No network: the
transport (`_urlopen`) is replaced in every test that reaches the HTTP layer."""
import copy
import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src" / "lambda"))

EXAMPLE = ROOT / "docs" / "content" / "examples" / "script-pack-example.json"
TOKEN = "fus_ct_SECRETsecretSECRETsecretSECRETsecret12345"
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


def _run(argv, env=None, fetchText=None):
    out, err = io.StringIO(), io.StringIO()
    code = CS.main(argv, env=env if env is not None else {}, out=out, err=err, fetchText=fetchText)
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
    idea = _idea(media=[{"mediaId": MEDIA_ID, "isAiGenerated": True}])["idea"]
    errors, _ = _rules(pack, idea)
    assert any("disclose AI visuals" in e for e in errors)
    idea["media"][0]["isAiGenerated"] = False
    assert not _rules(pack, idea)[0]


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


# --- config / base URL ----------------------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    ('window.API_BASE_URL = "https://abc.execute-api.us-east-1.amazonaws.com/";', "https://abc.execute-api.us-east-1.amazonaws.com/"),
    ("window.SOMETHING='x';\nwindow.API_BASE_URL='https://x.example/';\n", "https://x.example/"),
    ("window.OTHER = 1;", None),
    ("", None),
])
def test_parse_config_js(text, expected):
    assert CS.parseConfigJs(text) == expected


def test_resolve_base_prefers_env_and_strips_slash():
    assert CS.resolveBase({CS.BASE_ENV: "https://api.example.test/"},
                          fetchText=lambda u: pytest.fail("should not fetch")) == BASE


def test_resolve_base_from_config_js():
    seen = []

    def fetch(url):
        seen.append(url)
        return 'window.API_BASE_URL = "https://gd.example.test/";'
    assert CS.resolveBase({}, fetchText=fetch) == "https://gd.example.test"
    assert seen == [CS.CONFIG_JS_URL]


def test_resolve_base_fails_clearly():
    with pytest.raises(CS.CliError) as e:
        CS.resolveBase({}, fetchText=lambda u: "nothing here")
    assert e.value.code == 2 and "API_BASE_URL" in str(e.value)

    def down(url):
        raise CS.CliError("network error", 2)
    with pytest.raises(CS.CliError) as e:
        CS.resolveBase({}, fetchText=down)
    assert e.value.code == 2 and "could not be read" in str(e.value)


def test_resolve_base_requires_https():
    with pytest.raises(CS.CliError) as e:
        CS.resolveBase({CS.BASE_ENV: "http://api.example.test"})
    assert e.value.code == 2


def test_resolve_base_fetches_config_js_over_http_layer(monkeypatch):
    srv = FakeServer((200, 'window.API_BASE_URL = "https://gd.example.test/";'))
    monkeypatch.setattr(CS, "_urlopen", srv)
    assert CS.resolveBase({}) == "https://gd.example.test"
    assert "Authorization" not in srv.calls[0]["headers"]


# --- token hygiene ---------------------------------------------------------------------


def test_missing_token_exits_2_before_any_network():
    code, out, err = _run(["list"], env={}, fetchText=lambda u: pytest.fail("no fetch without a token"))
    assert code == 2
    assert "FUS_CONTENT_API_TOKEN not set" in err


def test_token_is_not_a_cli_argument():
    with pytest.raises(SystemExit):
        CS.buildParser().parse_args(["list", "--token", TOKEN])


@pytest.mark.parametrize("status,phrase", [(401, "missing, invalid or revoked"), (403, "lacks the needed scope")])
def test_auth_errors_explain_and_never_echo_token(monkeypatch, status, phrase):
    # A server that (wrongly) echoes the token must still not leak it.
    srv = FakeServer((status, {"error": f"bad token {TOKEN}"}))
    monkeypatch.setattr(CS, "_urlopen", srv)
    code, out, err = _run(["list"], env=ENV)
    assert code == 1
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


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409])
def test_never_retries_4xx(monkeypatch, status):
    srv = FakeServer((status, {"error": "no"}))
    monkeypatch.setattr(CS, "_urlopen", srv)
    assert _run(["list"], env=ENV)[0] == 1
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
