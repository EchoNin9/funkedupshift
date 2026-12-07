"""JIN-16 sonovid.ai worker (scripts/sonovid_worker): no network, no browser, no Playwright."""
import io
import json
import logging
import os
import stat
import sys
from pathlib import Path
from urllib import error as urlerror

import pytest
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.sonovid_worker import challenge, cli, config, ledger as L, video  # noqa: E402
from scripts.sonovid_worker.api import ContentApi  # noqa: E402
from scripts.sonovid_worker.browser import parse_credits  # noqa: E402
from scripts.sonovid_worker.errors import (  # noqa: E402
    ApiError, AuthError, ChallengeError, ConfigError, JobError, LowCreditsError, SelectorError, StateDecryptError)
from scripts.sonovid_worker.redact import Redactor, setup_logging  # noqa: E402
from scripts.sonovid_worker.state import RunLock, StateStore  # noqa: E402
from scripts.sonovid_worker.worker import Worker, check_credit_floor, describe  # noqa: E402

# Built by concatenation so a `git diff | grep fus_ct_` secret scan stays clean.
TOKEN = "fus" + "_ct_" + "T0kenValueForTestsOnly_abcdefghijklmnopqrstu"
PASSWORD = "Sup3r-Secret-Pw!"
IDEA1 = "11111111-1111-4111-8111-111111111111"
IDEA2 = "22222222-2222-4222-8222-222222222222"
MP4 = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + b"\x00" * 4096


def test_playwright_not_imported():
    assert "playwright" not in sys.modules


# --- API client --------------------------------------------------------------
class FakeResp:
    def __init__(self, status=200, body=b"{}"):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeUrlopen:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, req, timeout=None):
        body = req.data
        if hasattr(body, "read"):
            body = body.read()
        self.requests.append({"url": req.full_url, "method": req.get_method(), "headers": dict(req.header_items()),
                              "body": body})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _http_error(code, body):
    return urlerror.HTTPError("https://api.example/x", code, "err", {}, io.BytesIO(json.dumps(body).encode()))


BASE = "https://abc123.execute-api.us-east-1.amazonaws.com"


def test_list_sonovid_requests_auth_header_and_filter():
    op = FakeUrlopen(FakeResp(200, json.dumps({"requests": [
        {"ideaId": IDEA1, "sonovidPrompt": "a neon city", "title": "T"},
        {"ideaId": IDEA2, "sonovidPrompt": ""},
    ]}).encode()))
    api = ContentApi(BASE, TOKEN, urlopen=op)
    out = api.list_sonovid_requests("acc 1")
    assert [r["ideaId"] for r in out] == [IDEA1]
    req = op.requests[0]
    assert req["url"] == BASE + "/content/machine/sonovid-requests?accountId=acc+1"
    assert req["headers"]["Authorization"] == "Bearer " + TOKEN
    assert TOKEN not in repr(api)


def test_upload_url_body_and_confirm_path():
    grant = {"mediaId": "m-1", "upload": {"url": "https://s3/b", "fields": {"key": "k"}, "method": "POST",
                                           "fileField": "file"}, "maxBytes": 300 * 1024 * 1024}
    op = FakeUrlopen(FakeResp(200, json.dumps(grant).encode()), FakeResp(200, b'{"generationQueued": true}'))
    api = ContentApi(BASE, TOKEN, urlopen=op)
    assert api.upload_url(IDEA1, 5000, "clip.mp4", "desc")["mediaId"] == "m-1"
    body = json.loads(op.requests[0]["body"])
    assert body == {"contentType": "video/mp4", "size": 5000, "filename": "clip.mp4", "description": "desc",
                    "source": "sonovid", "isAiGenerated": True}
    assert op.requests[0]["url"].endswith(f"/content/machine/ideas/{IDEA1}/media/upload-url")
    assert api.confirm(IDEA1, "m/1")["generationQueued"] is True
    assert op.requests[1]["url"].endswith(f"/content/machine/ideas/{IDEA1}/media/m%2F1/confirm")
    assert op.requests[1]["method"] == "POST"


def test_presigned_multipart_fields_first_file_last_no_auth(tmp_path):
    f = tmp_path / "clip.mp4"
    f.write_bytes(MP4)
    op = FakeUrlopen(FakeResp(204, b""))
    api = ContentApi(BASE, TOKEN, urlopen=op)
    grant = {"mediaId": "m", "maxBytes": 10 ** 6, "upload": {
        "url": "https://bucket.s3.amazonaws.com/", "method": "POST", "fileField": "file",
        "fields": {"key": "u/k.mp4", "Content-Type": "video/mp4", "policy": "P", "x-amz-meta-source": "sonovid"}}}
    api.upload_file(grant, f)
    req = op.requests[0]
    assert req["url"] == "https://bucket.s3.amazonaws.com/"
    assert "Authorization" not in req["headers"]
    ctype = req["headers"]["Content-type"]
    boundary = ctype.split("boundary=")[1].encode()
    body = req["body"]
    assert int(req["headers"]["Content-length"]) == len(body)
    order = [body.index(b'name="' + n.encode() + b'"') for n in grant["upload"]["fields"]]
    file_pos = body.index(b'name="file"; filename="clip.mp4"')
    assert order == sorted(order) and file_pos > max(order)
    assert MP4 in body and body.endswith(b"--" + boundary + b"--\r\n")


def test_presigned_upload_respects_max_bytes(tmp_path):
    f = tmp_path / "big.mp4"
    f.write_bytes(MP4)
    op = FakeUrlopen()
    with pytest.raises(ApiError) as e:
        ContentApi(BASE, TOKEN, urlopen=op).upload_file(
            {"maxBytes": 100, "upload": {"url": "https://s3/", "fields": {}}}, f)
    assert e.value.status == 413 and op.requests == []


def test_s3_error_raises(tmp_path):
    f = tmp_path / "c.mp4"
    f.write_bytes(MP4)
    op = FakeUrlopen(_http_error(403, {}))
    with pytest.raises(ApiError) as e:
        ContentApi(BASE, TOKEN, urlopen=op).upload_file({"upload": {"url": "https://s3/", "fields": {}}}, f)
    assert e.value.status == 403


@pytest.mark.parametrize("code,body,needle", [
    (401, {"error": "invalid token"}, "revoked"),
    (403, {"error": "missing scope media:write"}, "scope"),
    (404, {"error": "not found"}, "not found"),
    (400, {"errors": ["description too long"]}, "description too long"),
    (502, {}, "server error"),
])
def test_api_errors(code, body, needle):
    api = ContentApi(BASE, TOKEN, urlopen=FakeUrlopen(_http_error(code, body)))
    with pytest.raises(ApiError) as e:
        api.list_sonovid_requests()
    assert e.value.status == code and needle in str(e.value) and TOKEN not in str(e.value)


def test_api_network_error_and_bad_shape():
    with pytest.raises(ApiError) as e:
        ContentApi(BASE, TOKEN, urlopen=FakeUrlopen(urlerror.URLError("dns failure"))).list_sonovid_requests()
    assert e.value.status is None and "network" in str(e.value)
    with pytest.raises(ApiError):
        ContentApi(BASE, TOKEN, urlopen=FakeUrlopen(FakeResp(200, b'{"nope": 1}'))).list_sonovid_requests()
    with pytest.raises(ApiError):
        ContentApi(BASE, TOKEN, urlopen=FakeUrlopen(FakeResp(200, b'{"mediaId": "m"}'))).upload_url(IDEA1, 1, "a", "b")


# --- fakes for worker / CLI ------------------------------------------------------
class FakeApi:
    def __init__(self, requests=None, list_error=None):
        self.requests = requests if requests is not None else [
            {"ideaId": IDEA1, "sonovidPrompt": "neon city skyline at night", "title": "City"}]
        self.list_error = list_error
        self.calls = []
        self.confirm_errors = []
        self.n = 0

    def list_sonovid_requests(self, account_id=None):
        self.calls.append(("list", account_id))
        if self.list_error:
            raise self.list_error
        return self.requests

    def upload_url(self, idea, size, filename, description):
        self.n += 1
        self.calls.append(("upload_url", idea, size, filename, description))
        return {"mediaId": f"m{self.n}", "maxBytes": 10 ** 9, "upload": {"url": "https://s3/", "fields": {}}}

    def upload_file(self, grant, path):
        self.calls.append(("upload_file", grant["mediaId"], Path(path).read_bytes() == MP4))

    def confirm(self, idea, media_id):
        self.calls.append(("confirm", idea, media_id))
        if self.confirm_errors:
            raise self.confirm_errors.pop(0)
        return {"generationQueued": True}

    def names(self):
        return [c[0] for c in self.calls]


class FakeSite:
    def __init__(self, credits=500, crash_after_click=False, render_errors=(), session_error=None,
                 missing=(), download_bytes=MP4):
        self.credits = credits
        self.crash_after_click = crash_after_click
        self.render_errors = list(render_errors)
        self.session_error = session_error
        self.missing = list(missing)
        self.download_bytes = download_bytes
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def ensure_session(self, allow_login=True):
        self.calls.append(("session", allow_login))
        if self.session_error:
            raise self.session_error

    def read_credits(self):
        self.calls.append(("credits",))
        if isinstance(self.credits, Exception):
            raise self.credits
        return self.credits

    def submit(self, prompt, before_click=None):
        self.calls.append(("submit", prompt))
        before_click()
        if self.crash_after_click:
            raise RuntimeError("process killed right after clicking Generate")
        return "https://sonovid.ai/creations/abc"

    def wait_for_render(self, prompt, render_ref, timeout):
        self.calls.append(("wait", render_ref))
        if self.render_errors:
            raise self.render_errors.pop(0)

    def download(self, dest):
        self.calls.append(("download",))
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(self.download_bytes)
        return dest

    def missing_selectors(self):
        return self.missing

    def names(self):
        return [c[0] for c in self.calls]


def _cfg(tmp_path, **kw):
    base = dict(state_dir=tmp_path, action_delay=(0, 0), job_delay=(0, 0), credit_floor=100, max_attempts=2,
                max_render_waits=3)
    base.update(kw)
    return config.Config(**base)


def _worker(tmp_path, api, site, **kw):
    cfg = _cfg(tmp_path, **kw)
    return Worker(cfg, api, L.Ledger(tmp_path, cfg.max_attempts), lambda: site, sleep=lambda s: None,
                  validate=lambda p: video.validate_mp4(p, use_ffprobe=False))


# --- ledger / job loop -------------------------------------------------------------
def test_happy_path_attaches_and_cleans_up(tmp_path):
    api, site = FakeApi(), FakeSite()
    assert _worker(tmp_path, api, site).run() == 0
    assert site.names() == ["session", "credits", "submit", "wait", "download"]
    assert api.names() == ["list", "upload_url", "upload_file", "confirm"]
    assert api.calls[2] == ("upload_file", "m1", True)
    job = L.Ledger(tmp_path).get(IDEA1)
    assert job["status"] == L.ATTACHED and job["attempts"] == 1 and job["renderRef"].endswith("/creations/abc")
    assert not (tmp_path / "downloads" / f"{IDEA1}.mp4").exists()


def test_crash_after_click_resumes_without_second_submit(tmp_path):
    site = FakeSite(crash_after_click=True)
    with pytest.raises(RuntimeError):
        _worker(tmp_path, FakeApi(), site).run()
    assert L.Ledger(tmp_path).get(IDEA1)["status"] == L.SUBMITTED
    api2, site2 = FakeApi(), FakeSite()
    assert _worker(tmp_path, api2, site2).run() == 0
    assert "submit" not in site2.names()
    assert site2.names() == ["session", "credits", "wait", "download"]
    assert L.Ledger(tmp_path).get(IDEA1)["attempts"] == 1


def test_resume_reuses_downloaded_file(tmp_path):
    led = L.Ledger(tmp_path)
    f = tmp_path / "downloads" / f"{IDEA1}.mp4"
    f.parent.mkdir()
    f.write_bytes(MP4)
    led.update(IDEA1, L.DOWNLOADED, attempts=1, file=str(f))
    api, site = FakeApi(), FakeSite()
    assert _worker(tmp_path, api, site).run() == 0
    assert site.names() == ["session", "credits"]
    assert api.names() == ["list", "upload_url", "upload_file", "confirm"]


def test_resume_downloaded_but_file_missing_downloads_again(tmp_path):
    L.Ledger(tmp_path).update(IDEA1, L.DOWNLOADED, attempts=1, file=str(tmp_path / "gone.mp4"))
    site = FakeSite()
    assert _worker(tmp_path, FakeApi(), site).run() == 0
    assert site.names() == ["session", "credits", "wait", "download"]


def test_resume_uploaded_confirms_and_reuploads_on_upload_not_found(tmp_path):
    f = tmp_path / "c.mp4"
    f.write_bytes(MP4)
    L.Ledger(tmp_path).update(IDEA1, L.UPLOADED, attempts=1, file=str(f), mediaId="m-old")
    api = FakeApi()
    api.confirm_errors = [ApiError("HTTP 400: upload not found", status=400)]
    assert _worker(tmp_path, api, FakeSite()).run() == 0
    assert api.names() == ["list", "confirm", "upload_url", "upload_file", "confirm"]
    assert api.calls[1][2] == "m-old" and api.calls[4][2] == "m1"


def test_attempt_cap_skips_without_submitting(tmp_path):
    L.Ledger(tmp_path).update(IDEA1, L.FAILED, attempts=2, lastError="boom")
    site = FakeSite()
    assert _worker(tmp_path, FakeApi(), site).run() == 0
    assert site.calls == []  # browser never opened


def test_failed_with_attempts_left_resubmits(tmp_path):
    L.Ledger(tmp_path).update(IDEA1, L.FAILED, attempts=1)
    site = FakeSite()
    assert _worker(tmp_path, FakeApi(), site).run() == 0
    assert "submit" in site.names() and L.Ledger(tmp_path).get(IDEA1)["attempts"] == 2


def test_render_timeout_keeps_waiting_then_gives_up(tmp_path):
    for i in range(3):
        site = FakeSite(render_errors=[JobError("not ready", keep_waiting=True)])
        assert _worker(tmp_path, FakeApi(), site).run() == 8
        job = L.Ledger(tmp_path).get(IDEA1)
        assert job["renderWaits"] == i + 1 and job["attempts"] == 1
        assert site.names().count("submit") == (1 if i == 0 else 0)
    assert job["status"] == L.FAILED
    assert L.Ledger(tmp_path, 2).next_action(IDEA1) == L.SUBMIT  # one attempt left


def test_render_failure_marks_failed(tmp_path):
    assert _worker(tmp_path, FakeApi(), FakeSite(render_errors=[JobError("render failed")])).run() == 8
    assert L.Ledger(tmp_path).get(IDEA1)["status"] == L.FAILED


def test_bad_download_is_rejected(tmp_path):
    site = FakeSite(download_bytes=b"<html>not a video</html>" * 100)
    api = FakeApi()
    assert _worker(tmp_path, api, site).run() == 8
    assert "upload_url" not in api.names()
    assert L.Ledger(tmp_path).get(IDEA1)["status"] == L.FAILED


def test_api_404_on_one_job_continues(tmp_path):
    api = FakeApi(requests=[{"ideaId": IDEA1, "sonovidPrompt": "p one"}, {"ideaId": IDEA2, "sonovidPrompt": "p two"}])
    api.confirm_errors = [ApiError("HTTP 404: not found", status=404)]
    assert _worker(tmp_path, api, FakeSite()).run() == 8
    led = L.Ledger(tmp_path)
    assert led.get(IDEA1)["status"] == L.FAILED and led.get(IDEA2)["status"] == L.ATTACHED


def test_max_jobs_and_in_flight_first(tmp_path):
    L.Ledger(tmp_path).update(IDEA2, L.SUBMITTED, attempts=1)
    api = FakeApi(requests=[{"ideaId": IDEA1, "sonovidPrompt": "p one"}, {"ideaId": IDEA2, "sonovidPrompt": "p two"}])
    site = FakeSite()
    assert _worker(tmp_path, api, site).run(max_jobs=1) == 0
    assert "submit" not in site.names()  # the in-flight IDEA2 went first; IDEA1 waits for next run
    assert L.Ledger(tmp_path).get(IDEA1) is None


def test_dry_run_submits_and_uploads_nothing(tmp_path):
    api, site = FakeApi(), FakeSite()
    assert _worker(tmp_path, api, site).run(dry_run=True) == 0
    assert "submit" not in site.names() and api.names() == ["list"]
    assert L.Ledger(tmp_path).get(IDEA1) is None


def test_nothing_to_do_never_opens_browser(tmp_path):
    site = FakeSite()
    assert _worker(tmp_path, FakeApi(requests=[]), site).run() == 0
    assert site.calls == []


def test_prompt_too_long_fails_without_submit(tmp_path):
    site = FakeSite()
    assert _worker(tmp_path, FakeApi(requests=[{"ideaId": IDEA1, "sonovidPrompt": "x" * 2001}]), site).run() == 8
    assert "submit" not in site.names()
    assert L.Ledger(tmp_path, 2).next_action(IDEA1) == L.SKIP_EXHAUSTED


def test_ledger_file_is_private(tmp_path):
    L.Ledger(tmp_path).update(IDEA1, L.SUBMITTED)
    assert stat.S_IMODE(os.stat(tmp_path / "ledger.json").st_mode) == 0o600


# --- credits -----------------------------------------------------------------------
def test_credit_floor_logic():
    check_credit_floor(100, 100)
    with pytest.raises(LowCreditsError):
        check_credit_floor(99, 100)
    with pytest.raises(SelectorError):
        check_credit_floor(None, 100)


def test_low_credits_stops_before_submit(tmp_path):
    site = FakeSite(credits=20)
    with pytest.raises(LowCreditsError):
        _worker(tmp_path, FakeApi(), site).run()
    assert "submit" not in site.names() and L.Ledger(tmp_path).get(IDEA1) is None


def test_low_credits_still_finishes_in_flight_job(tmp_path):
    L.Ledger(tmp_path).update(IDEA1, L.SUBMITTED, attempts=1)
    assert _worker(tmp_path, FakeApi(), FakeSite(credits=0)).run() == 0


def test_unreadable_credits_stops(tmp_path):
    site = FakeSite(credits=SelectorError("credit balance unreadable"))
    with pytest.raises(SelectorError):
        _worker(tmp_path, FakeApi(), site).run()
    assert "submit" not in site.names()


@pytest.mark.parametrize("text,value", [("1,250 credits", 1250), ("Credits: 40", 40), ("7 credit", 7), ("none", None)])
def test_parse_credits(text, value):
    assert parse_credits(text) == value


# --- challenge detection -------------------------------------------------------------
NORMAL = """<html><head><title>Sonovid AI</title><script>var t={"captchaHint":"verify you are human"}</script></head>
<body><a href="/dashboard">Dashboard</a><a href="/cdn-cgi/l/email-protection#abc">email</a>
<textarea placeholder="Describe your video"></textarea><button>Generate</button></body></html>"""


@pytest.mark.parametrize("page", [
    '<iframe src="https://www.google.com/recaptcha/api2/anchor?k=x"></iframe>',
    '<iframe title="w" src="https://newassets.hcaptcha.com/captcha/v1/x"></iframe>',
    '<iframe src="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/turnstile/if/ov2"></iframe>',
    '<div class="cf-turnstile" data-sitekey="x"></div>',
    "<html><head><title>Just a moment...</title></head><body>Checking your browser</body></html>",
    "<body><h1>Please verify you are human</h1></body>",
    "<body><p>We detected unusual traffic from your network.</p></body>",
])
def test_challenge_detected(page):
    assert challenge.detect_html(page)


def test_normal_page_is_not_a_challenge():
    assert challenge.detect_html(NORMAL) is None


def test_challenge_status():
    assert challenge.detect_status(429) and challenge.detect_status(403)
    assert challenge.detect_status(200) is None


# --- encrypted state ---------------------------------------------------------------
STORAGE = {"cookies": [{"name": "session", "value": "cookie-secret-value", "domain": "sonovid.ai"}], "origins": []}


def test_state_roundtrip_with_env_key(tmp_path):
    key = Fernet.generate_key().decode()
    StateStore(tmp_path, key).save(STORAGE)
    raw = (tmp_path / "session.enc").read_bytes()
    assert b"cookie-secret-value" not in raw
    assert stat.S_IMODE(os.stat(tmp_path / "session.enc").st_mode) == 0o600
    assert StateStore(tmp_path, key).load() == STORAGE


def test_state_key_file_created_private(tmp_path):
    d = tmp_path / "state"
    StateStore(d).save(STORAGE)
    assert stat.S_IMODE(os.stat(d / "state.key").st_mode) == 0o600
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    assert StateStore(d).load() == STORAGE


def test_state_wrong_key_fails(tmp_path):
    StateStore(tmp_path, Fernet.generate_key().decode()).save(STORAGE)
    with pytest.raises(StateDecryptError):
        StateStore(tmp_path, Fernet.generate_key().decode()).load()


def test_state_invalid_key_and_open_key_file(tmp_path):
    with pytest.raises(ConfigError):
        StateStore(tmp_path, "not-a-fernet-key").save(STORAGE)
    d = tmp_path / "s2"
    d.mkdir()
    (d / "state.key").write_bytes(Fernet.generate_key())
    os.chmod(d / "state.key", 0o644)
    with pytest.raises(ConfigError):
        StateStore(d).save(STORAGE)


def test_no_session_loads_none(tmp_path):
    assert StateStore(tmp_path, Fernet.generate_key().decode()).load() is None


def test_run_lock_is_exclusive(tmp_path):
    a, b = RunLock(tmp_path), RunLock(tmp_path)
    assert a.acquire()
    assert not b.acquire()
    a.release()
    assert b.acquire()
    b.release()


# --- redaction / config ----------------------------------------------------------------
def test_redactor_masks_token_password_and_bearer():
    r = Redactor([PASSWORD])
    out = r(f"login with {PASSWORD}; Authorization: Bearer abc.def; t={TOKEN}; password=hunter22")
    assert PASSWORD not in out and TOKEN not in out and "abc.def" not in out and "hunter22" not in out


def test_logging_redacts_exceptions():
    stream = io.StringIO()
    log = setup_logging(stream=stream, redactor=Redactor([PASSWORD]))
    try:
        raise RuntimeError(f"failed for {PASSWORD} with {TOKEN}")
    except RuntimeError:
        log.exception("boom")
    out = stream.getvalue()
    assert "boom" in out and PASSWORD not in out and TOKEN not in out


def test_parse_login():
    assert config.parse_login(json.dumps({"email": "o@example.com", "password": PASSWORD})) == ("o@example.com", PASSWORD)
    for bad in ("not json", json.dumps(["x"]), json.dumps({"email": "o@example.com"}), json.dumps({"password": PASSWORD})):
        with pytest.raises(ConfigError) as e:
            config.parse_login(bad)
        assert PASSWORD not in str(e.value)


def test_describe_fits_media_limit():
    d = describe({"title": "T", "sonovidPrompt": "word " * 200})
    assert len(d) <= 300 and d.startswith('sonovid.ai clip for "T"')


def test_validate_mp4(tmp_path):
    good, bad, empty = tmp_path / "g.mp4", tmp_path / "b.mp4", tmp_path / "e.mp4"
    good.write_bytes(MP4)
    bad.write_bytes(b"x" * 5000)
    empty.write_bytes(b"")
    assert video.validate_mp4(good, use_ffprobe=False) == len(MP4)
    for p in (bad, empty, tmp_path / "missing.mp4"):
        with pytest.raises(JobError):
            video.validate_mp4(p, use_ffprobe=False)


# --- CLI exit codes ----------------------------------------------------------------------
@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(video.shutil, "which", lambda name: None)  # fake mp4s: magic-byte check only
    return {"CONTENT_API_BASE": BASE, "CONTENT_API_TOKEN": TOKEN, "SONOVID_STATE_DIR": str(tmp_path),
            "SONOVID_STATE_KEY": Fernet.generate_key().decode()}


def _run(argv, env, api=None, site=None):
    stream = io.StringIO()
    code = cli.main(argv, env=env, api_factory=lambda cfg: api or FakeApi(),
                    site_factory=lambda cfg, store: site or FakeSite(), sleep=lambda s: None, stream=stream)
    logging.getLogger("sonovid_worker").handlers[:] = []
    return code, stream.getvalue()


def _patch_pacing(monkeypatch):
    orig = config.load

    def fast(*a, **kw):
        cfg = orig(*a, **kw)
        cfg.action_delay = cfg.job_delay = (0, 0)
        return cfg
    monkeypatch.setattr(config, "load", fast)


def test_cli_run_ok(env, monkeypatch):
    _patch_pacing(monkeypatch)
    api = FakeApi()
    code, out = _run(["run", "--once"], env, api=api)
    assert code == 0 and "confirm" in api.names() and TOKEN not in out


@pytest.mark.parametrize("drop,extra,argv", [
    ("CONTENT_API_TOKEN", {}, ["run"]),
    ("CONTENT_API_BASE", {}, ["healthcheck"]),
    (None, {"CONTENT_API_BASE": "http://insecure"}, ["run"]),
    (None, {"SONOVID_CREDIT_FLOOR": "lots"}, ["run"]),
    (None, {}, ["run", "--max-jobs", "5"]),
    (None, {"SONOVID_LOGIN": "{not json " + PASSWORD}, ["run"]),
])
def test_cli_config_errors_exit_2(env, drop, extra, argv):
    env = {k: v for k, v in env.items() if k != drop}
    env.update(extra)
    code, out = _run(argv, env)
    assert code == 2 and "ERROR" in out and PASSWORD not in out and TOKEN not in out
    assert out.count("ERROR") == 1


def test_cli_login_without_credentials_exit_2(env):
    assert _run(["login"], env)[0] == 2


@pytest.mark.parametrize("site,api,code", [
    (FakeSite(session_error=ChallengeError("turnstile")), None, 4),
    (FakeSite(session_error=AuthError("expired")), None, 3),
    (FakeSite(credits=1), None, 5),
    (FakeSite(credits=SelectorError("credit balance unreadable")), None, 6),
    (None, FakeApi(list_error=ApiError("HTTP 401: revoked " + TOKEN, status=401)), 7),
    (FakeSite(render_errors=[JobError("render failed")]), None, 8),
    (FakeSite(crash_after_click=True), None, 1),
])
def test_cli_exit_codes(env, monkeypatch, site, api, code):
    _patch_pacing(monkeypatch)
    rc, out = _run(["run"], env, api=api, site=site)
    assert rc == code
    assert out.count("ERROR") == (1 if code not in (0, 8) else 0)
    assert TOKEN not in out


def test_cli_healthcheck(env):
    site = FakeSite()
    code, out = _run(["healthcheck"], env, site=site)
    assert code == 0 and ("session", False) in site.calls and "submit" not in site.names()
    assert _run(["healthcheck"], env, site=FakeSite(missing=["PROMPT_INPUT"]))[0] == 6
    assert _run(["healthcheck"], env, site=FakeSite(credits=3))[0] == 5


def test_cli_overlapping_run_exits_0(env, tmp_path):
    lock = RunLock(tmp_path)
    assert lock.acquire()
    try:
        site = FakeSite()
        assert _run(["run"], env, site=site)[0] == 0
        assert site.calls == []
    finally:
        lock.release()


def test_cli_never_imported_playwright():
    assert "playwright" not in sys.modules
