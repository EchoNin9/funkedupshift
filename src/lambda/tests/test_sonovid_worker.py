"""JIN-16 sonovid.ai worker (scripts/sonovid_worker): no network, no browser, no Playwright.

Browser-driver tests against a fake page live in test_sonovid_worker_browser.py.
"""
import io
import json
import logging
import os
import stat
import sys
from pathlib import Path
from urllib import error as urlerror
from urllib.parse import unquote, urlsplit

import pytest
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from content import machine as server_machine  # noqa: E402  (the real server code: contract tests)
from content import media as server_media  # noqa: E402
from scripts.sonovid_worker import challenge, cli, config, ledger as L, video  # noqa: E402
from scripts.sonovid_worker.api import ContentApi  # noqa: E402
from scripts.sonovid_worker.browser import (  # noqa: E402
    NOT_FOUND, READY, RENDERING, parse_credit_allowance, parse_credits, session_expired_message)
from scripts.sonovid_worker.errors import (  # noqa: E402
    ApiError, AuthError, ChallengeError, ConfigError, JobError, LowCreditsError, PromptNotTyped, RenderFailed,
    SelectorError, StateDecryptError)
from scripts.sonovid_worker.redact import Redactor, setup_logging  # noqa: E402
from scripts.sonovid_worker.state import RunLock, StateStore, write_private  # noqa: E402
from scripts.sonovid_worker.worker import Worker, check_credit_floor, describe, is_uuid  # noqa: E402

# Built by concatenation so a `git diff | grep fus_ct_` secret scan stays clean.
TOKEN = "fus" + "_ct_" + "T0kenValueForTestsOnly_abcdefghijklmnopqrstu"
PASSWORD = "Sup3r-Secret-Pw!"
IDEA1 = "11111111-1111-4111-8111-111111111111"
IDEA2 = "22222222-2222-4222-8222-222222222222"
MEDIA1 = "33333333-3333-4333-8333-333333333333"
IDEA3 = "55555555-5555-4555-8555-555555555555"
IDEA4 = "66666666-6666-4666-8666-666666666666"
MP4 = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + b"\x00" * 4096
NEW_REF = "https://sonovid.ai/creations/new1"
JAPANESE = "東京の夜景、ネオンが輝く街並み、ゆっくりとしたドリー撮影、雨上がりの路面に映る光。" * 4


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
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return urlerror.HTTPError("https://api.example/x", code, "err", {}, io.BytesIO(raw))


BASE = "https://abc123.execute-api.us-east-1.amazonaws.com"
GRANT = {"mediaId": MEDIA1, "upload": {"url": "https://s3/b", "fields": {"key": "k"}, "method": "POST",
                                        "fileField": "file"}, "maxBytes": 300 * 1024 * 1024}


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
    boundary = req["headers"]["Content-type"].split("boundary=")[1].encode()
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


def test_s3_403_hint_is_about_the_signed_policy_not_the_token(tmp_path):
    f = tmp_path / "c.mp4"
    f.write_bytes(MP4)
    xml = b"<?xml version='1.0'?><Error><Code>AccessDenied</Code><Message>Policy expired</Message></Error>"
    op = FakeUrlopen(_http_error(403, xml))
    with pytest.raises(ApiError) as e:
        ContentApi(BASE, TOKEN, urlopen=op).upload_file({"upload": {"url": "https://s3/", "fields": {}}}, f)
    msg = str(e.value)
    assert e.value.status == 403 and "S3" in msg and "AccessDenied" in msg and "scope" not in msg


@pytest.mark.parametrize("code,body,needle", [
    (401, {"error": "invalid token"}, "revoked"),
    (403, {"error": "missing scope media:write"}, "scope"),
    (404, {"error": "not found"}, "not found"),
    (400, {"errors": ["description too long"]}, "description too long"),
    (409, {"error": "idea is generating"}, "conflict"),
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


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_api_never_follows_a_redirect_so_the_token_stays_put(code):
    # urllib's default redirect handler copies Authorization onto the redirect target (any host).
    # A real local server and the default opener (no urlopen fake): the redirect target is never hit.
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path.startswith("/content/"):
                self.send_response(code)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                body = b'{"requests": [], "generationQueued": false}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        do_GET = do_POST = _answer  # noqa: N815

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        api = ContentApi(f"http://127.0.0.1:{srv.server_port}", TOKEN, timeout=5)
        with pytest.raises(ApiError) as e:
            api.list_sonovid_requests()
        assert e.value.status == code and "redirect" in str(e.value) and TOKEN not in str(e.value)
        with pytest.raises(ApiError) as e:
            api.confirm(IDEA1, MEDIA1)  # a POST
        assert e.value.status == code and e.value.exit_code == 7
    finally:
        srv.shutdown()
        srv.server_close()
    assert [p for p, _ in seen] == ["/content/machine/sonovid-requests",
                                    f"/content/machine/ideas/{IDEA1}/media/{MEDIA1}/confirm"]  # /elsewhere never hit
    assert all(auth == "Bearer " + TOKEN for _, auth in seen)



# --- contract: the worker's requests against the REAL server code (CLAUDE.md lipsync gotcha #2) -------
def _server_route(req):
    parts = urlsplit(req["url"])
    assert req["url"].startswith(BASE)
    path = parts.path
    return server_machine._match(req["method"], path, [unquote(p) for p in path.split("/") if p])


@pytest.mark.parametrize("prompt", [
    "slow dolly through a neon city at night",
    JAPANESE,
    "🎉🔥🌃 " * 120,
    "x" * 2000,
])
def test_upload_url_body_passes_server_validation(prompt):
    op = FakeUrlopen(FakeResp(200, json.dumps(GRANT).encode()))
    ContentApi(BASE, TOKEN, urlopen=op).upload_url(IDEA1, 5000, f"sonovid-{IDEA1[:8]}.mp4",
                                                    describe({"title": "City night", "sonovidPrompt": prompt}))
    body = json.loads(op.requests[0]["body"])
    norm, errors = server_media.validateUploadRequest(body, server_media.SOURCES_MACHINE)
    assert errors is None, errors
    assert norm["source"] == "sonovid" and norm["isAiGenerated"] is True and norm["kind"] == "video"
    assert _server_route(op.requests[0]) == ("upload-url", {"ideaId": IDEA1})


def test_old_300_char_cut_was_rejected_by_the_server():
    """Regression for the review's blocker: a 300-char cut of a non-ASCII prompt is over 1,200 bytes encoded."""
    body = {"contentType": "video/mp4", "size": 5000, "source": "sonovid", "isAiGenerated": True,
            "description": ("sonovid.ai clip: " + JAPANESE)[:300]}
    _, errors = server_media.validateUploadRequest(body, server_media.SOURCES_MACHINE)
    assert errors and "encoded" in errors[0]


def test_client_paths_match_server_routes():
    op = FakeUrlopen(FakeResp(200, b'{"requests": []}'), FakeResp(200, b'{"requests": []}'),
                     FakeResp(200, b'{"generationQueued": true}'))
    api = ContentApi(BASE, TOKEN, urlopen=op)
    api.list_sonovid_requests()
    api.list_sonovid_requests("acc-1")
    api.confirm(IDEA1, MEDIA1)
    assert [_server_route(r) for r in op.requests] == [
        ("sonovid", {}), ("sonovid", {}), ("confirm", {"ideaId": IDEA1, "mediaId": MEDIA1})]
    assert urlsplit(op.requests[1]["url"]).query == "accountId=acc-1"


# --- fakes for worker / CLI ------------------------------------------------------
class FakeApi:
    def __init__(self, requests=None, list_error=None):
        self.requests = requests if requests is not None else [
            {"ideaId": IDEA1, "sonovidPrompt": "neon city skyline at night", "title": "City"}]
        self.list_error = list_error
        self.calls = []
        self.upload_url_errors = []
        self.confirm_errors = []
        self.n = 0

    def list_sonovid_requests(self, account_id=None):
        self.calls.append(("list", account_id))
        if self.list_error:
            raise self.list_error
        return self.requests

    def upload_url(self, idea, size, filename, description):
        self.calls.append(("upload_url", idea, size, filename, description))
        if self.upload_url_errors:
            raise self.upload_url_errors.pop(0)
        self.n += 1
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
    """Same methods as browser.SonovidSite. `renders`: wait_for_render outcomes (tuples or exceptions)."""

    def __init__(self, credits=5000, crash_after_click=False, renders=(), session_error=None, missing=(),
                 downloads=(MP4,), existing=(), submit_ref=NEW_REF, low_after_click=False, allowance=None,
                 submit_error=None):
        self.credits = credits
        self.submit_error = submit_error  # raised BEFORE before_click (e.g. PromptNotTyped)
        self.allowance = allowance
        self.crash_after_click = crash_after_click
        self.renders = list(renders)
        self.session_error = session_error
        self.missing = list(missing)
        self.downloads = list(downloads)
        self.existing = list(existing)
        self.submit_ref = submit_ref
        self.low_after_click = low_after_click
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

    def read_credit_allowance(self):
        self.calls.append(("allowance",))
        return self.allowance

    def matching_creations(self, prompt):
        self.calls.append(("matching", prompt))
        return list(self.existing)

    def submit(self, prompt, before_click=None):
        self.calls.append(("submit", prompt))
        if self.submit_error:
            raise self.submit_error
        before_click()
        if self.crash_after_click:
            raise RuntimeError("process killed right after clicking Generate")
        if self.low_after_click:
            raise LowCreditsError("sonovid.ai says: Insufficient credits (after Generate)")
        return self.submit_ref

    def wait_for_render(self, prompt, render_ref, timeout, exclude_refs=()):
        self.calls.append(("wait", prompt, render_ref, tuple(exclude_refs)))
        r = self.renders.pop(0) if self.renders else (READY, render_ref or NEW_REF)
        if isinstance(r, Exception):
            raise r
        return r

    def download(self, dest):
        self.calls.append(("download",))
        data = self.downloads.pop(0) if len(self.downloads) > 1 else self.downloads[0]
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(data)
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


def _job(tmp_path, idea=IDEA1):
    return L.Ledger(tmp_path).get(idea)


def _next_run_does_not_submit(tmp_path, **site_kw):
    site = FakeSite(**site_kw)
    try:
        _worker(tmp_path, FakeApi(), site).run()
    except (JobError, SelectorError):
        pass
    assert "submit" not in site.names()
    return site


# --- ledger / job loop -------------------------------------------------------------
def test_happy_path_attaches_and_cleans_up(tmp_path):
    api, site = FakeApi(), FakeSite()
    assert _worker(tmp_path, api, site).run() == 0
    assert site.names() == ["session", "credits", "matching", "submit", "wait", "download"]
    assert api.names() == ["list", "upload_url", "upload_file", "confirm"]
    assert api.calls[2] == ("upload_file", "m1", True)
    job = _job(tmp_path)
    assert job["status"] == L.ATTACHED and job["attempts"] == 1 and job["renderRef"] == NEW_REF
    assert not (tmp_path / "downloads" / f"{IDEA1}.mp4").exists()


def test_crash_after_click_resumes_without_second_submit(tmp_path):
    with pytest.raises(RuntimeError):
        _worker(tmp_path, FakeApi(), FakeSite(crash_after_click=True)).run()
    assert _job(tmp_path)["status"] == L.SUBMITTED
    site2 = FakeSite()
    assert _worker(tmp_path, FakeApi(), site2).run() == 0
    assert site2.names() == ["session", "credits", "wait", "download"]
    assert _job(tmp_path)["attempts"] == 1


def test_preexisting_matches_are_excluded_and_saved_prompt_is_used(tmp_path):
    old = "https://sonovid.ai/creations/old"
    with pytest.raises(RuntimeError):
        _worker(tmp_path, FakeApi(), FakeSite(crash_after_click=True, existing=[old])).run()
    assert _job(tmp_path)["excludeRefs"] == [old]
    # the pack's prompt changed meanwhile: the render is still looked up by the prompt we submitted
    site2 = FakeSite()
    api2 = FakeApi(requests=[{"ideaId": IDEA1, "sonovidPrompt": "a different prompt", "title": "City"}])
    assert _worker(tmp_path, api2, site2).run() == 0
    assert site2.calls[2] == ("wait", "neon city skyline at night", None, (old,))


def test_resume_reuses_downloaded_file(tmp_path):
    f = tmp_path / "downloads" / f"{IDEA1}.mp4"
    f.parent.mkdir()
    f.write_bytes(MP4)
    L.Ledger(tmp_path).update(IDEA1, L.DOWNLOADED, attempts=1, file=str(f), prompt="p")
    api, site = FakeApi(), FakeSite()
    assert _worker(tmp_path, api, site).run() == 0
    assert site.names() == ["session", "credits"]
    assert api.names() == ["list", "upload_url", "upload_file", "confirm"]


def test_resume_downloaded_but_file_missing_downloads_again(tmp_path):
    L.Ledger(tmp_path).update(IDEA1, L.DOWNLOADED, attempts=1, file=str(tmp_path / "gone.mp4"), prompt="p")
    site = FakeSite()
    assert _worker(tmp_path, FakeApi(), site).run() == 0
    assert site.names() == ["session", "credits", "wait", "download"]


def test_resume_uploaded_confirms_and_reuploads_on_upload_not_found(tmp_path):
    f = tmp_path / "c.mp4"
    f.write_bytes(MP4)
    L.Ledger(tmp_path).update(IDEA1, L.UPLOADED, attempts=1, file=str(f), mediaId="m-old", prompt="p")
    api = FakeApi()
    api.confirm_errors = [ApiError("HTTP 400: upload not found", status=400)]
    assert _worker(tmp_path, api, FakeSite()).run() == 0
    assert api.names() == ["list", "confirm", "upload_url", "upload_file", "confirm"]
    assert api.calls[1][2] == "m-old" and api.calls[4][2] == "m1"


# Blocker 1: nothing after a paid render may lead to a second submission.
@pytest.mark.parametrize("where,status", [("upload_url", 400), ("upload_url", 404), ("upload_url", 413),
                                          ("confirm", 404)])
def test_api_rejection_after_render_flags_and_never_resubmits(tmp_path, where, status):
    api = FakeApi()
    getattr(api, f"{where}_errors").append(ApiError(f"HTTP {status}: rejected", status=status))
    with pytest.raises(JobError):
        _worker(tmp_path, api, FakeSite()).run()
    job = _job(tmp_path)
    assert job["needsAttention"] and job["status"] in (L.DOWNLOADED, L.UPLOADED) and job["attempts"] == 1
    assert L.Ledger(tmp_path, 2).next_action(IDEA1) == L.SKIP_ATTENTION
    assert _next_run_does_not_submit(tmp_path).calls == []  # skipped: browser never opened


def test_api_409_skips_job_keeps_step_and_retries_next_run(tmp_path):
    api = FakeApi(requests=[{"ideaId": IDEA1, "sonovidPrompt": "p one"}, {"ideaId": IDEA2, "sonovidPrompt": "p two"}])
    api.upload_url_errors = [ApiError("HTTP 409: conflict", status=409)]
    with pytest.raises(JobError):
        _worker(tmp_path, api, FakeSite()).run()
    led = L.Ledger(tmp_path)
    assert led.get(IDEA2)["status"] == L.ATTACHED  # the run carried on
    assert led.get(IDEA1)["status"] == L.DOWNLOADED and not led.get(IDEA1).get("needsAttention")
    api2, site2 = FakeApi(), FakeSite()
    assert _worker(tmp_path, api2, site2).run() == 0
    assert "submit" not in site2.names() and _job(tmp_path)["status"] == L.ATTACHED


def test_bad_download_goes_back_to_rendered_then_flags_never_resubmits(tmp_path):
    bad = b"<html>not a video</html>" * 100
    api = FakeApi()
    with pytest.raises(JobError):
        _worker(tmp_path, api, FakeSite(downloads=[bad])).run()
    job = _job(tmp_path)
    assert job["status"] == L.RENDERED and job["downloadAttempts"] == 1 and "upload_url" not in api.names()
    assert not (tmp_path / "downloads" / f"{IDEA1}.mp4").exists()
    for n in (2, 3):
        site = _next_run_does_not_submit(tmp_path, downloads=[bad])
        assert "download" in site.names() and _job(tmp_path)["downloadAttempts"] == n
    assert _job(tmp_path)["needsAttention"]
    assert _next_run_does_not_submit(tmp_path).calls == []


def test_bad_download_then_good_download_attaches(tmp_path):
    with pytest.raises(JobError):
        _worker(tmp_path, FakeApi(), FakeSite(downloads=[b"x" * 5000])).run()
    site = FakeSite()
    assert _worker(tmp_path, FakeApi(), site).run() == 0
    assert "submit" not in site.names() and _job(tmp_path)["status"] == L.ATTACHED


def test_render_not_found_is_info_then_flags_never_resubmits(tmp_path):
    with pytest.raises(RuntimeError):
        _worker(tmp_path, FakeApi(), FakeSite(crash_after_click=True, submit_ref=None)).run()
    for n in (1, 2):
        site = FakeSite(renders=[(NOT_FOUND, None)])
        assert _worker(tmp_path, FakeApi(), site).run() == 0
        assert "submit" not in site.names() and _job(tmp_path)["renderMisses"] == n
        assert not _job(tmp_path).get("needsAttention")
    with pytest.raises(JobError, match="not found on /creations after 3 runs") as e:
        _worker(tmp_path, FakeApi(), FakeSite(renders=[(NOT_FOUND, None)])).run()
    assert e.value.exit_code == 8
    job = _job(tmp_path)
    assert job["status"] == L.SUBMITTED and job["attempts"] == 1 and job["renderMisses"] == 3
    assert "/creations" in job["needsAttention"] and job["flag"] == "not_found"
    assert L.Ledger(tmp_path, 2).next_action(IDEA1) == L.SKIP_ATTENTION
    site = _next_run_does_not_submit(tmp_path, renders=[(NOT_FOUND, None)])
    assert "wait" not in site.names()  # flagged: skipped, no render_timeout wait on /creations


def _flag(tmp_path, idea, flag):
    L.Ledger(tmp_path).update(idea, L.SUBMITTED if flag == "not_found" else None, attempts=1, prompt="p",
                              needsAttention="flagged", flag=flag)


def _listing(*ideas):
    return FakeApi(requests=[{"ideaId": i, "sonovidPrompt": f"p {i[:4]}"} for i in ideas])


@pytest.mark.parametrize("flags", [("not_found", "not_found"), ("not_found", "prompt_not_typed"),
                                   ("prompt_not_typed", "prompt_not_typed")])
def test_two_unresolved_systemic_flags_pause_new_submissions(tmp_path, flags):
    # matching (or typing) may be broken for every job: no new paid submission until the owner looks
    _flag(tmp_path, IDEA2, flags[0])
    _flag(tmp_path, IDEA3, flags[1])
    site = FakeSite()
    with pytest.raises(JobError, match="new submissions paused") as e:
        _worker(tmp_path, _listing(IDEA1, IDEA2, IDEA3), site).run()
    assert e.value.exit_code == 8 and IDEA2 in str(e.value) and IDEA3 in str(e.value)
    assert site.calls == [] and _job(tmp_path) is None  # browser never opened, IDEA1 not submitted


def test_paused_submissions_still_finish_in_flight_jobs(tmp_path):
    _flag(tmp_path, IDEA2, "not_found")
    _flag(tmp_path, IDEA3, "not_found")
    L.Ledger(tmp_path).update(IDEA4, L.SUBMITTED, attempts=1, prompt="p four")
    site = FakeSite()
    with pytest.raises(JobError, match="1 idea\\(s\\) not submitted") as e:
        _worker(tmp_path, _listing(IDEA1, IDEA4, IDEA2, IDEA3), site).run()
    assert "submit" not in site.names() and _job(tmp_path, IDEA4)["status"] == L.ATTACHED
    assert site.names().count("session") == 1 and "job(s) failed" not in str(e.value)


def test_one_flag_does_not_pause_and_other_kinds_never_do(tmp_path):
    _flag(tmp_path, IDEA2, "not_found")
    L.Ledger(tmp_path).update(IDEA3, L.RENDERED, attempts=1, prompt="p", needsAttention="bad download x3")
    site = FakeSite()
    assert _worker(tmp_path, _listing(IDEA1, IDEA2, IDEA3), site).run() == 0
    assert site.names().count("submit") == 1


def test_second_flag_in_the_same_run_holds_the_new_idea(tmp_path):
    _flag(tmp_path, IDEA3, "not_found")
    L.Ledger(tmp_path).update(IDEA2, L.SUBMITTED, attempts=1, prompt="p two", renderMisses=2)
    site = FakeSite(renders=[(NOT_FOUND, None)])
    with pytest.raises(JobError, match="new submissions paused") as e:
        _worker(tmp_path, _listing(IDEA1, IDEA2, IDEA3), site).run()
    assert "not found on /creations after 3 runs" in str(e.value)
    assert "1 of 1 job(s) failed" in str(e.value)  # IDEA2 ran (and was flagged); IDEA1 was held, not "failed"
    assert "submit" not in site.names() and _job(tmp_path) is None


def test_clearing_the_flags_resumes_submissions(tmp_path):
    _flag(tmp_path, IDEA2, "not_found")
    _flag(tmp_path, IDEA3, "prompt_not_typed")
    led = L.Ledger(tmp_path)
    led.jobs[IDEA3].pop("needsAttention")
    led.save()
    site = FakeSite()
    assert _worker(tmp_path, _listing(IDEA1, IDEA2, IDEA3), site).run() == 0
    # IDEA1, and IDEA3 again (its prompt-not-typed flag was cleared: never clicked, so a fresh attempt)
    assert sorted(c[1] for c in site.calls if c[0] == "submit") == sorted([f"p {IDEA1[:4]}", f"p {IDEA3[:4]}"])


def test_flags_on_ideas_no_longer_listed_do_not_pause(tmp_path):
    # e.g. the owner found both clips on /creations and attached them by hand: the API stops listing them
    _flag(tmp_path, IDEA2, "not_found")
    _flag(tmp_path, IDEA3, "not_found")
    site = FakeSite()
    assert _worker(tmp_path, _listing(IDEA1, IDEA2), site).run() == 0
    assert site.names().count("submit") == 1


def test_a_flag_never_outlives_its_needs_attention(tmp_path):
    # IDEA2: prompt not typed -> owner clears needsAttention -> resubmitted -> later 3 bad downloads.
    # That is not a "systemic" flag: with one real not-found idea, the queue must not pause.
    _flag(tmp_path, IDEA3, "not_found")
    _flag(tmp_path, IDEA2, "prompt_not_typed")
    led = L.Ledger(tmp_path)
    led.jobs[IDEA2].pop("needsAttention")
    led.save()
    led.mark_submitted(IDEA2, "p two")
    assert L.Ledger(tmp_path).get(IDEA2)["flag"] is None
    led.update(IDEA2, L.RENDERED, needsAttention="download was not a valid MP4 3 times")
    assert L.Ledger(tmp_path).get(IDEA2)["flag"] is None
    site = FakeSite()
    assert _worker(tmp_path, _listing(IDEA1, IDEA2, IDEA3), site).run() == 0
    assert site.names().count("submit") == 1


def test_dry_run_while_paused_still_checks_session_and_credits(tmp_path, caplog):
    _flag(tmp_path, IDEA2, "not_found")
    _flag(tmp_path, IDEA3, "not_found")
    before = (tmp_path / "ledger.json").read_bytes()
    site = FakeSite()
    with caplog.at_level(logging.INFO, logger="sonovid_worker"):
        assert _worker(tmp_path, _listing(IDEA1, IDEA2, IDEA3), site).run(dry_run=True) == 0
    assert site.names() == ["session", "credits"]
    msgs = [r.getMessage() for r in caplog.records]
    assert any("would NOT submit" in m and "paused" in m for m in msgs)
    assert not any("would submit" in m for m in msgs)
    assert (tmp_path / "ledger.json").read_bytes() == before


def test_paused_with_max_jobs_holds_only_planned_ideas(tmp_path):
    _flag(tmp_path, IDEA2, "not_found")
    _flag(tmp_path, IDEA3, "not_found")
    L.Ledger(tmp_path).update(IDEA4, L.SUBMITTED, attempts=1, prompt="p four")
    site = FakeSite()
    # max_jobs=1: in-flight IDEA4 goes first and fills the slot; IDEA1 isn't planned, so nothing is held
    assert _worker(tmp_path, _listing(IDEA1, IDEA4, IDEA2, IDEA3), site).run(max_jobs=1) == 0
    assert _job(tmp_path, IDEA4)["status"] == L.ATTACHED and "submit" not in site.names()
    site = FakeSite()
    with pytest.raises(JobError, match="1 idea\\(s\\) not submitted"):  # next run: IDEA1 planned and held
        _worker(tmp_path, _listing(IDEA1, IDEA4, IDEA2, IDEA3), site).run(max_jobs=1)
    assert site.calls == []


def test_unreadable_creations_page_stops_the_run_before_a_new_submission(tmp_path):
    # browser.wait_for_render raises SelectorError when /creations shows no readable card (a selector
    # broke): in-flight jobs go first, so no new idea is submitted (and paid for) while that lasts
    L.Ledger(tmp_path).update(IDEA2, L.SUBMITTED, attempts=1, prompt="p two")
    api = FakeApi(requests=[{"ideaId": IDEA1, "sonovidPrompt": "p one"}, {"ideaId": IDEA2, "sonovidPrompt": "p two"}])
    for _ in range(3):
        site = FakeSite(renders=[SelectorError("no card on /creations shows an ID and a prompt")])
        with pytest.raises(SelectorError):
            _worker(tmp_path, api, site).run()
        assert "submit" not in site.names() and _job(tmp_path) is None
    assert not _job(tmp_path, IDEA2).get("needsAttention")


def test_render_not_found_at_the_cap_does_not_block_other_jobs(tmp_path):
    # in-flight jobs go first: an unflagged miss used to stop every run before any other idea ran
    L.Ledger(tmp_path).update(IDEA2, L.SUBMITTED, attempts=1, prompt="p two", renderMisses=2)
    api = FakeApi(requests=[{"ideaId": IDEA1, "sonovidPrompt": "p one"}, {"ideaId": IDEA2, "sonovidPrompt": "p two"}])
    site = FakeSite(renders=[(NOT_FOUND, None), (READY, NEW_REF)])
    with pytest.raises(JobError) as e:
        _worker(tmp_path, api, site).run()
    assert e.value.exit_code == 8 and IDEA2 in str(e.value) and "1 of 2" in str(e.value)
    assert _job(tmp_path, IDEA2)["needsAttention"] and _job(tmp_path, IDEA2)["status"] == L.SUBMITTED
    assert _job(tmp_path)["status"] == L.ATTACHED  # the other idea was processed in the same run
    # next run: IDEA2 is skipped, nothing waits on it
    site = FakeSite()
    api = FakeApi(requests=[{"ideaId": IDEA2, "sonovidPrompt": "p two"}])
    assert _worker(tmp_path, api, site).run() == 0 and site.calls == []


def test_still_rendering_is_exit_0_then_flags_never_resubmits(tmp_path):
    for n in (1, 2):
        site = FakeSite(renders=[(RENDERING, NEW_REF)])
        assert _worker(tmp_path, FakeApi(), site).run() == 0
        assert site.names().count("submit") == (1 if n == 1 else 0)
        assert _job(tmp_path)["renderWaits"] == n and _job(tmp_path)["status"] == L.SUBMITTED
    with pytest.raises(JobError):
        _worker(tmp_path, FakeApi(), FakeSite(renders=[(RENDERING, NEW_REF)])).run()
    assert _job(tmp_path)["needsAttention"] and _job(tmp_path)["attempts"] == 1
    assert _next_run_does_not_submit(tmp_path).calls == []


def test_render_failed_on_our_creation_is_the_only_resubmit(tmp_path):
    with pytest.raises(JobError):
        _worker(tmp_path, FakeApi(), FakeSite(renders=[RenderFailed("sonovid.ai reported the render failed")])).run()
    assert _job(tmp_path)["status"] == L.FAILED
    site = FakeSite(existing=[NEW_REF])
    assert _worker(tmp_path, FakeApi(), site).run() == 0
    assert site.names().count("submit") == 1 and _job(tmp_path)["attempts"] == 2
    assert NEW_REF in _job(tmp_path)["excludeRefs"]  # our failed render can never be picked up again


def test_attempt_cap_skips_and_deletes_leftover_file(tmp_path):
    f = tmp_path / "left.mp4"
    f.write_bytes(MP4)
    L.Ledger(tmp_path).update(IDEA1, L.FAILED, attempts=2, lastError="boom", file=str(f))
    site = FakeSite()
    assert _worker(tmp_path, FakeApi(), site).run() == 0
    assert site.calls == [] and not f.exists()


def test_insufficient_credits_after_click_rolls_back_submitted(tmp_path):
    with pytest.raises(LowCreditsError):
        _worker(tmp_path, FakeApi(), FakeSite(low_after_click=True)).run()
    assert _job(tmp_path) is None  # back to "never submitted"
    L.Ledger(tmp_path).update(IDEA1, L.FAILED, attempts=1)
    with pytest.raises(LowCreditsError):
        _worker(tmp_path, FakeApi(), FakeSite(low_after_click=True)).run()
    assert _job(tmp_path)["status"] == L.FAILED and _job(tmp_path)["attempts"] == 1


def test_max_jobs_and_in_flight_first(tmp_path):
    L.Ledger(tmp_path).update(IDEA2, L.SUBMITTED, attempts=1, prompt="p two")
    api = FakeApi(requests=[{"ideaId": IDEA1, "sonovidPrompt": "p one"}, {"ideaId": IDEA2, "sonovidPrompt": "p two"}])
    site = FakeSite()
    assert _worker(tmp_path, api, site).run(max_jobs=1) == 0
    assert "submit" not in site.names()  # the in-flight IDEA2 went first; IDEA1 waits for next run
    assert _job(tmp_path) is None


def test_dry_run_is_read_only(tmp_path):
    L.Ledger(tmp_path).update(IDEA2, L.SUBMITTED, attempts=1, prompt="p two")
    f = tmp_path / "left.mp4"
    f.write_bytes(MP4)
    L.Ledger(tmp_path).update("exhausted", L.FAILED, attempts=9, file=str(f))
    before = (tmp_path / "ledger.json").read_bytes()
    api = FakeApi(requests=[{"ideaId": IDEA1, "sonovidPrompt": "p one"}, {"ideaId": IDEA2, "sonovidPrompt": "p two"},
                            {"ideaId": "exhausted", "sonovidPrompt": "p"}])
    site = FakeSite()
    assert _worker(tmp_path, api, site).run(dry_run=True) == 0
    assert site.names() == ["session", "credits", "credits"]  # no matching/submit/wait/download
    assert api.names() == ["list"]
    assert (tmp_path / "ledger.json").read_bytes() == before and f.exists()


def test_nothing_to_do_never_opens_browser(tmp_path):
    site = FakeSite()
    assert _worker(tmp_path, FakeApi(requests=[]), site).run() == 0
    assert site.calls == []


@pytest.mark.parametrize("prompt", ["   ", "\n\t ", "ab", " a \n "])
def test_blank_or_too_short_prompt_flags_without_submit(tmp_path, prompt):
    site = FakeSite()
    with pytest.raises(JobError, match="blank or under 3"):
        _worker(tmp_path, FakeApi(requests=[{"ideaId": IDEA1, "sonovidPrompt": prompt}]), site).run()
    assert "submit" not in site.names() and "matching" not in site.names()
    assert L.Ledger(tmp_path, 2).next_action(IDEA1) == L.SKIP_ATTENTION


def test_prompt_box_mismatch_flags_the_idea_and_frees_the_queue(tmp_path):
    site = FakeSite(submit_error=PromptNotTyped("the prompt box holds 50 chars; Generate not clicked"))
    with pytest.raises(JobError) as e:
        _worker(tmp_path, FakeApi(), site).run()
    assert e.value.exit_code == 8
    job = _job(tmp_path)
    assert "Generate not clicked" in job["needsAttention"] and job["attempts"] == 0 and not job.get("status")
    assert job["flag"] == "prompt_not_typed"
    site = FakeSite()
    assert _worker(tmp_path, FakeApi(), site).run() == 0 and site.calls == []  # skipped, not retried every run
    led = L.Ledger(tmp_path)  # the owner deletes needsAttention: a fresh submission, still attempt 1
    led.jobs[IDEA1].pop("needsAttention")
    led.save()
    site = FakeSite()
    assert _worker(tmp_path, FakeApi(), site).run() == 0
    assert site.names().count("submit") == 1 and _job(tmp_path)["attempts"] == 1


def test_prompt_length_is_checked_on_what_is_typed(tmp_path):
    # 2,050 chars raw, 1,950 once whitespace is collapsed (what submit() types): fits
    prompt = ("x" * 38 + "\n\n\n") * 50
    assert len(prompt) > 2000 and len(" ".join(prompt.split())) <= 2000
    site = FakeSite()
    assert _worker(tmp_path, FakeApi(requests=[{"ideaId": IDEA1, "sonovidPrompt": prompt}]), site).run() == 0
    assert site.names().count("submit") == 1


def test_prompt_too_long_flags_without_submit(tmp_path):
    site = FakeSite()
    with pytest.raises(JobError):
        _worker(tmp_path, FakeApi(requests=[{"ideaId": IDEA1, "sonovidPrompt": "x" * 2001}]), site).run()
    assert "submit" not in site.names() and "matching" not in site.names()
    assert L.Ledger(tmp_path, 2).next_action(IDEA1) == L.SKIP_ATTENTION


@pytest.mark.parametrize("idea", ["../../etc/x", "a/b", "not-a-uuid", IDEA1 + "/..", IDEA1[:-1], IDEA1 + "\n", 12345])
def test_non_uuid_idea_id_is_skipped_and_never_takes_a_job_slot(tmp_path, caplog, idea):
    site = FakeSite()
    api = FakeApi(requests=[{"ideaId": idea, "sonovidPrompt": "p one"}, {"ideaId": IDEA2, "sonovidPrompt": "p two"}])
    with caplog.at_level(logging.WARNING, logger="sonovid_worker"):
        assert _worker(tmp_path, api, site).run(max_jobs=1) == 0  # --once: the bad id first still lets IDEA2 run
    assert [c[1] for c in site.calls if c[0] == "submit"] == ["p two"]
    assert set(L.Ledger(tmp_path).jobs) == {IDEA2} and _job(tmp_path, IDEA2)["status"] == L.ATTACHED
    warnings = [r.getMessage() for r in caplog.records if "not a UUID" in r.getMessage()]
    assert len(warnings) == 1 and "\n" not in warnings[0]


def test_non_uuid_idea_id_dry_run_says_nothing_about_submitting(tmp_path, caplog):
    api = FakeApi(requests=[{"ideaId": "../x", "sonovidPrompt": "p one"}])
    site = FakeSite()
    with caplog.at_level(logging.INFO, logger="sonovid_worker"):
        assert _worker(tmp_path, api, site).run(dry_run=True) == 0
    assert site.calls == [] and not any("would submit" in r.getMessage() for r in caplog.records)


def test_process_refuses_a_non_uuid_idea_id_even_if_called_directly(tmp_path):
    site = FakeSite()
    with pytest.raises(JobError, match="not a UUID"):
        _worker(tmp_path, FakeApi(), site).process(site, {"ideaId": "../../x", "sonovidPrompt": "p"})
    assert site.calls == [] and L.Ledger(tmp_path).jobs == {}


def test_is_uuid():
    assert is_uuid(IDEA1) and is_uuid(IDEA1.upper())
    assert not any(is_uuid(v) for v in (None, 1, "", IDEA1 + "\n", " " + IDEA1, IDEA1.replace("-", ""), "../x"))


def test_ledger_file_is_private_and_writes_leave_no_temp_files(tmp_path):
    led = L.Ledger(tmp_path)
    for i in range(3):
        led.update(IDEA1, L.SUBMITTED, n=i)
    assert stat.S_IMODE(os.stat(tmp_path / "ledger.json").st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["ledger.json"]


def test_write_private_cleans_up_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        write_private(tmp_path / "x.json", b"{}")
    assert list(tmp_path.iterdir()) == []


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
    assert "submit" not in site.names() and _job(tmp_path) is None


def test_low_credits_still_finishes_in_flight_job(tmp_path):
    L.Ledger(tmp_path).update(IDEA1, L.SUBMITTED, attempts=1, prompt="p")
    assert _worker(tmp_path, FakeApi(), FakeSite(credits=0)).run() == 0


def test_unreadable_credits_stops(tmp_path):
    site = FakeSite(credits=SelectorError("credit balance unreadable"))
    with pytest.raises(SelectorError):
        _worker(tmp_path, FakeApi(), site).run()
    assert "submit" not in site.names()


@pytest.mark.parametrize("text,value", [("1,250 credits", 1250), ("7 credit", 7), ("Credits: 40", None),
                                        ("Plan renews on 2027-01-01", None), ("none", None)])
def test_parse_credits_needs_the_credits_shape(text, value):
    assert parse_credits(text) == value


@pytest.mark.parametrize("text,balance,allowance", [
    ("750 / 7,500 credits", 750, 7500), ("750/7500 credits", 750, 7500), ("1,200 of 18,000 credits", 1200, 18000),
    ("1,250 credits", 1250, None), ("0 / 0 credits", 0, None), ("Credits: 40", None, None)])
def test_parse_credit_allowance_reads_the_total_not_as_the_balance(text, balance, allowance):
    assert parse_credits(text) == balance  # "N / M credits" must not read M as the balance
    assert parse_credit_allowance(text) == allowance


@pytest.mark.parametrize("text", ["6,750 / 7,500 credits used", "6,750 / 7,500 Credits Used",
                                  "6750/7500 credits  USED", "6,750 of 7,500 credit used", "6,750 credits used"])
def test_parse_credits_never_reads_used_as_the_balance(text):
    # used/total is usage, not balance/allowance: neither number is a balance, and no total is read
    assert parse_credits(text) is None
    assert parse_credit_allowance(text) is None


# --- regex hardening (JIN-33) ----------------------------------------------------------
@pytest.mark.parametrize("text,balance,allowance", [
    # existing shapes: unchanged
    ("1,250 credits", 1250, None), ("1 credit", 1, None), ("1250 credits.", 1250, None),
    ("1250 credits left", 1250, None),
    ("750 / 7,500 credits", 750, 7500), ("750 of 7,500 credits", 750, 7500),
    ("750 / 7,500 credits remaining", 750, 7500),
    # text glued to the next word parses again (a \b after "credits?" made these None -> exit 6)
    ("1,250 creditsTop up", 1250, None), ("1,250 creditsleft", 1250, None),
    ("750 / 7,500 creditsUpgrade", 750, 7500), ("1 creditTop up", 1, None),
    # lowercase glued text: only the small allowlist (left, remaining) parses
    ("750 / 7,500 creditsremaining", 750, 7500), ("1 creditleft", 1, None),
])
def test_parse_credits_shapes(text, balance, allowance):
    assert parse_credits(text) == balance
    assert parse_credit_allowance(text) == allowance


@pytest.mark.parametrize("text", [
    "6,750 / 7,500 credits used", "6,750 credits used of 7,500",
    # "used" BEFORE the numbers: usage, not balance/allowance (read as 6750/7500 before -> below the reserve)
    "Used 6,750 / 7,500 credits", "Used: 6,750 of 7,500 credits", "used 6,750 credits", "USED6,750 / 7,500 credits",
    "Credits used: 6,750 / 7,500 credits", "6,750 / 7,500 creditsused", "6,750 / 7,500 creditsUsed",
    # "used" anywhere fails closed, even after a real balance (chosen over parsing "750": simpler, safe)
    "750 credits\nused this month: 6,750", "750 / 7,500 credits (6,750 used)",
])
def test_parse_credits_any_used_text_is_unreadable(text):
    assert parse_credits(text) is None
    assert parse_credit_allowance(text) is None


@pytest.mark.parametrize("text", [
    # usage / spent / consumed wording: usage, not balance/allowance -> unreadable
    "Usage: 6,750 / 7,500 credits", "Spent 6,750 / 7,500 credits", "6,750 / 7,500 credits spent",
    "6,750 of 7,500 credits consumed", "CONSUMED 6,750 credits", "Credit usage 6,750 / 7,500 credits",
    # a lowercase letter glued after "credit(s)" is another word, not the credits unit -> unreadable
    "+5,000 credited to your balance", "750 / 7,500 credited", "1 creditor",
    "6,750 / 7,500 creditsusedup", "1,250 creditsleftover", "1,250 creditsx",
    # a usage word glued straight after "credits" (camelCase or all caps) is still usage -> unreadable
    "6,750 / 7,500 creditsSpent", "6,750 / 7,500 creditsConsumed", "1,250 creditsUsage", "1,250 creditsSpent",
    "1,250 creditsUsed", "1,250 CREDITSUSED", "6,750 / 7,500 CREDITSSPENT", "1,250 credits usedup",
    # ... or glued after any other lowercase word
    "totalUsed 6,750 / 7,500 credits", "monthlySpent: 6,750 of 7,500 credits",
])
def test_parse_credits_usage_words_and_lowercase_glue_are_unreadable(text):
    assert parse_credits(text) is None
    assert parse_credit_allowance(text) is None


@pytest.mark.parametrize("text,balance", [("1,250 credits unused", 1250), ("750 / 7,500 credits, reused", 750),
                                          ("1,250 credits, unspent", 1250), ("1,250 credits misusage", 1250),
                                          ("unused 1,250 credits", 1250), ("1,250 creditsTop up", 1250),
                                          ("1,250 creditsUpgrade", 1250), ("1,250 creditsSpend more", 1250),
                                          ("MISUSAGE 1,250 credits", 1250)])
def test_parse_credits_used_must_be_a_whole_word(text, balance):
    assert parse_credits(text) == balance


# --- plan labels, several numbers, negatives (JIN-95) -----------------------------------
@pytest.mark.parametrize("text", [
    # a plan allowance is not a balance: per / month / year / plan wording fails closed
    "7,500 credits per month", "7,500 credits/month", "7,500 credits / mo", "7,500 credits/mo",
    "7,500 credits monthly", "Monthly: 7,500 credits", "90,000 credits per year", "90,000 credits/yr",
    "90,000 credits yearly", "Plus plan 7,500 credits", "PLUS PLAN \u00b7 7,500 CREDITS", "7,500 creditsMonthly",
    "7,500 creditsPer month", "750 / 7,500 credits per month", "750 of 7,500 credits this month",
    "7,500 credits annually",
    # more than one "N credits": which one is the balance is a guess (the first one used to win)
    "Plus 7,500 credits monthly \u00b7 300 credits", "7,500 credits \u00b7 300 credits", "300 credits\n1,250 credits",
    "750 / 7,500 credits \u00b7 300 credits", "1 credit 2 credits",
    # a minus sign before a number: a debt, never a balance (it used to read "-50 credits" as 50)
    "-50 credits", "- 50 credits", "Balance: - 1,250 credits", "\u2212\u00a01,250 credits", "\u221250 credits", "Balance: -1,250 credits", "-750 / 7,500 credits",
    "750 / -7,500 credits", "\u201350 credits", "\u201150 credits", "\uff0d50 credits", "\u201450 credits",
    # any number besides the balance (and the total in "N / M credits"): which one is the balance is a guess
    "1,250 left of 7,500 credits", "1,250 out of 7,500 credits", "1,250 remaining / 7,500 credits",
    "Balance 1,250 \u00b7 Allowance 7,500 credits", "Balance 1,250 \u00b7 7,500 credits", "Renews 2026-12-10 \u00b7 1,250 credits",
    "Bonus 500 credited \u00b7 750 credits", "750 / 7,500 credits, 0 reused", "1,250.5 credits",
    # more plan / period / quota wording, and rates written with a slash
    "7,500 credits / week", "7,500 credits weekly", "7,500 credits daily", "7,500 credits/wk", "7,500 credits/day",
    "7,500 credits/m", "7,500 credits p/m", "7,500 credits pm", "7,500 credits total", "7,500 credits included",
    "Max 7,500 credits", "Up to 7,500 credits", "Allowance: 7,500 credits", "Quota 7,500 credits",
    "Pro 7,500 credits", "Plus \u00b7 7,500 credits", "7,500 credits every 30 days", "7,500 creditsPERMONTH",
    "7,500 creditspermonth", "7,500 CREDITSWEEKLY", "Starter tier: 7,500 credits", "7,500 creditsPerMonth",
    "7,500 creditsPro", "1,250 creditsPermonth",
    # a total smaller than the balance: the numbers are the other way round, or not what they seem
    "7,500 / 750 credits", "751 of 750 credits",
])
def test_parse_credits_plan_wording_several_numbers_and_negatives_are_unreadable(text):
    assert parse_credits(text) is None
    assert parse_credit_allowance(text) is None


@pytest.mark.parametrize("text,balance,allowance", [
    # still read: no plan word, one "N credits", no minus (words that merely contain a plan word)
    ("1,250 credits", 1250, None), ("750 / 7,500 credits", 750, 7500), ("1,250 credits remaining", 1250, None),
    ("1,250 credits \u00b7 Top up", 1250, None), ("1,250 credits, more soon", 1250, None),
    ("1,250 credits \u00b7 Promo", 1250, None), ("1,250 credits \u00b7 Explanation", 1250, None),
    ("1,250 credits \u00b7 Super", 1250, None), ("1,250 credits \u2014 Upgrade", 1250, None),
    ("1,250 creditsTop up", 1250, None), ("750 of 7,500 credits", 750, 7500), ("7,500 / 7,500 credits", 7500, 7500),
    # a dash with a space before the number is a separator, not a minus sign
    ("Balance \u2014 1,250 credits", 1250, None), ("Balance - 1,250 credits", 1250, None),
    ("Balance \u2013 750 / 7,500 credits", 750, 7500),
    # a glued UI label that merely starts like a plan word ("Mo-re", "Pro-file") is still a label
    ("1,250 creditsMore", 1250, None), ("1,250 creditsProfile", 1250, None), ("1,250 creditsPersonal", 1250, None),
])
def test_parse_credits_plain_balances_still_read(text, balance, allowance):
    assert parse_credits(text) == balance
    assert parse_credit_allowance(text) == allowance


# --- 20% credit reserve (owner decision 2026-12-07) -----------------------------------
def _reserve_cfg(**kw):
    return config.Config(**kw)


def test_reserve_defaults_to_20_pct_of_the_public_plus_allowance():
    f = config.resolve_credit_floor(_reserve_cfg())
    assert (f.floor, f.allowance, f.pct) == (1500, 7500, 20)
    assert f.describe().startswith("floor 1500 = 20% of 7500") and "pricing" in f.describe()


def test_reserve_allowance_from_ui_beats_env_beats_default():
    cfg = _reserve_cfg(credit_allowance=1000)
    ui = config.resolve_credit_floor(cfg, ui_allowance=18000)
    assert (ui.floor, ui.allowance) == (3600, 18000) and "balance" in ui.source
    env = config.resolve_credit_floor(cfg, ui_allowance=None)
    assert (env.floor, env.allowance, env.source) == (200, 1000, "SONOVID_CREDIT_ALLOWANCE")


def test_reserve_rounds_up_and_is_exact():
    assert config.resolve_credit_floor(_reserve_cfg(credit_allowance=999)).floor == 200      # 199.8 -> 200
    assert config.resolve_credit_floor(_reserve_cfg(credit_allowance=7500, credit_reserve_pct=20.0)).floor == 1500
    assert config.resolve_credit_floor(_reserve_cfg(credit_allowance=100, credit_reserve_pct=33.3)).floor == 34
    assert config.resolve_credit_floor(_reserve_cfg(credit_allowance=100, credit_reserve_pct=0)).floor == 0
    assert config.resolve_credit_floor(_reserve_cfg(credit_allowance=100, credit_reserve_pct=100)).floor == 100
    assert "33.3% of 100" in config.resolve_credit_floor(_reserve_cfg(credit_allowance=100,
                                                                      credit_reserve_pct=33.3)).describe()


def test_reserve_explicit_absolute_floor_overrides_everything():
    f = config.resolve_credit_floor(_reserve_cfg(credit_floor=42, credit_allowance=1000), ui_allowance=18000)
    assert (f.floor, f.allowance) == (42, None) and "SONOVID_CREDIT_FLOOR" in f.describe()


def test_reserve_missing_allowance_is_a_config_error(monkeypatch):
    monkeypatch.setattr(config, "PLUS_PLAN_CREDIT_ALLOWANCE", None)
    with pytest.raises(ConfigError) as e:
        config.resolve_credit_floor(_reserve_cfg())
    assert e.value.exit_code == 2 and "SONOVID_CREDIT_ALLOWANCE" in str(e.value)


def test_floor_with_per_render_cost():
    check_credit_floor(1600, 1500, cost=100)           # 1600 - 100 = 1500: still at the floor
    with pytest.raises(LowCreditsError) as e:
        check_credit_floor(1599, 1500, cost=100)        # would leave 1499
    assert "minus one render (100)" in str(e.value)
    check_credit_floor(1500, 1500)                      # no cost known: balance itself vs floor
    with pytest.raises(LowCreditsError):
        check_credit_floor(1499, 1500)


def test_worker_keeps_the_20_pct_reserve(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="sonovid_worker")
    site = FakeSite(credits=1499)                       # Plus default: floor 1500
    with pytest.raises(LowCreditsError) as e:
        _worker(tmp_path, FakeApi(), site, credit_floor=None).run()
    assert "submit" not in site.names() and _job(tmp_path) is None
    assert "floor 1500 = 20% of 7500" in str(e.value)
    assert "credit balance 1499 (floor 1500 = 20% of 7500" in caplog.text


def test_worker_uses_ui_allowance_and_per_render_cost(tmp_path):
    # UI says 1000 total -> floor 200; one render costs 50: 260 - 50 = 210 >= 200 -> submits
    site = FakeSite(credits=260, allowance=1000)
    assert _worker(tmp_path, FakeApi(), site, credit_floor=None, credits_per_render=50).run() == 0
    assert "submit" in site.names()
    # 240 - 50 = 190 < 200 -> skipped although 240 >= 200
    site2 = FakeSite(credits=240, allowance=1000)
    with pytest.raises(LowCreditsError):
        _worker(tmp_path / "b", FakeApi(), site2, credit_floor=None, credits_per_render=50).run()
    assert "submit" not in site2.names()


def test_worker_absolute_floor_does_not_read_allowance(tmp_path):
    site = FakeSite(credits=150, allowance=1000)
    assert _worker(tmp_path, FakeApi(), site, credit_floor=100).run() == 0
    assert "allowance" not in site.names()


def test_worker_missing_allowance_exit_2_before_submit(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PLUS_PLAN_CREDIT_ALLOWANCE", None)
    site = FakeSite(credits=10**6)
    with pytest.raises(ConfigError):
        _worker(tmp_path, FakeApi(), site, credit_floor=None).run()
    assert "submit" not in site.names() and _job(tmp_path) is None


def test_worker_in_flight_job_needs_no_allowance(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PLUS_PLAN_CREDIT_ALLOWANCE", None)
    L.Ledger(tmp_path).update(IDEA1, L.SUBMITTED, attempts=1, prompt="p")
    assert _worker(tmp_path, FakeApi(), FakeSite(credits=0), credit_floor=None).run() == 0


def test_dry_run_checks_the_reserve(tmp_path):
    with pytest.raises(LowCreditsError):
        _worker(tmp_path, FakeApi(), FakeSite(credits=10), credit_floor=None).run(dry_run=True)


# --- balance above the allowance (yearly plan / top-ups) --------------------------------
def test_default_allowance_below_balance_is_a_config_error():
    with pytest.raises(ConfigError) as e:
        config.resolve_credit_floor(_reserve_cfg(), balance=90000)
    msg = str(e.value)
    assert e.value.exit_code == 2 and "SONOVID_CREDIT_ALLOWANCE" in msg and "SONOVID_CREDIT_FLOOR" in msg
    assert "90000" in msg and "nothing submitted" in msg
    # at (not above) the default allowance: fine
    assert config.resolve_credit_floor(_reserve_cfg(), balance=7500).floor == 1500


@pytest.mark.parametrize("cfg_kw,ui,source", [({"credit_allowance": 1000}, None, "SONOVID_CREDIT_ALLOWANCE"),
                                              ({}, 1000, "sonovid.ai balance")])
def test_env_or_ui_allowance_below_balance_warns(caplog, cfg_kw, ui, source):
    caplog.set_level(logging.INFO, logger="sonovid_worker")
    f = config.resolve_credit_floor(_reserve_cfg(**cfg_kw), ui_allowance=ui, balance=5000)
    assert (f.floor, f.allowance) == (200, 1000)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "SONOVID_CREDIT_ALLOWANCE" in warnings[0].getMessage()
    assert source in warnings[0].getMessage()


def test_absolute_floor_skips_the_balance_sanity_check(caplog):
    caplog.set_level(logging.INFO, logger="sonovid_worker")
    f = config.resolve_credit_floor(_reserve_cfg(credit_floor=10), balance=10**6)
    assert f.floor == 10 and not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_worker_default_allowance_below_balance_exit_2_before_submit(tmp_path):
    site = FakeSite(credits=90000)                      # yearly Plus, SONOVID_CREDIT_ALLOWANCE unset
    with pytest.raises(ConfigError) as e:
        _worker(tmp_path, FakeApi(), site, credit_floor=None).run()
    assert e.value.exit_code == 2 and "SONOVID_CREDIT_ALLOWANCE" in str(e.value)
    assert "submit" not in site.names() and _job(tmp_path) is None
    with pytest.raises(ConfigError):                    # dry-run stops the same way
        _worker(tmp_path / "d", FakeApi(), FakeSite(credits=90000), credit_floor=None).run(dry_run=True)


@pytest.mark.parametrize("worker_kw,site_kw", [({"credit_allowance": 1000}, {}), ({}, {"allowance": 1000})])
def test_worker_env_or_ui_allowance_below_balance_warns_and_submits(tmp_path, caplog, worker_kw, site_kw):
    caplog.set_level(logging.INFO, logger="sonovid_worker")
    site = FakeSite(credits=5000, **site_kw)
    assert _worker(tmp_path, FakeApi(), site, credit_floor=None, **worker_kw).run() == 0
    assert "submit" in site.names()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "SONOVID_CREDIT_ALLOWANCE" in warnings[0]


def test_worker_absolute_floor_no_balance_sanity_check(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="sonovid_worker")
    site = FakeSite(credits=10**6)
    assert _worker(tmp_path, FakeApi(), site, credit_floor=100).run() == 0
    assert "submit" in site.names() and not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize("extra,attr,value", [
    ({}, "credit_reserve_pct", 20), ({}, "credit_allowance", None), ({}, "credit_floor", None),
    ({}, "credits_per_render", None),
    ({"SONOVID_CREDIT_RESERVE_PCT": "12.5"}, "credit_reserve_pct", 12.5),
    ({"SONOVID_CREDIT_RESERVE_PCT": " 0 "}, "credit_reserve_pct", 0),
    ({"SONOVID_CREDIT_RESERVE_PCT": "100"}, "credit_reserve_pct", 100),
    ({"SONOVID_CREDIT_ALLOWANCE": "90000"}, "credit_allowance", 90000),
    ({"SONOVID_CREDIT_FLOOR": "0"}, "credit_floor", 0),
    ({"SONOVID_CREDITS_PER_RENDER": "120"}, "credits_per_render", 120),
])
def test_config_credit_env(extra, attr, value):
    assert getattr(config.load(extra), attr) == value


@pytest.mark.parametrize("extra", [
    {"SONOVID_CREDIT_RESERVE_PCT": "-1"}, {"SONOVID_CREDIT_RESERVE_PCT": "100.5"},
    {"SONOVID_CREDIT_RESERVE_PCT": "twenty"}, {"SONOVID_CREDIT_RESERVE_PCT": "nan"},
    {"SONOVID_CREDIT_RESERVE_PCT": "inf"}, {"SONOVID_CREDIT_ALLOWANCE": "0"},
    {"SONOVID_CREDIT_ALLOWANCE": "7.5k"}, {"SONOVID_CREDIT_ALLOWANCE": "7500.5"},
    {"SONOVID_CREDITS_PER_RENDER": "0"}, {"SONOVID_CREDIT_FLOOR": "-5"},
])
def test_config_credit_env_invalid(extra):
    with pytest.raises(ConfigError):
        config.load(extra)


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


def test_redactor_masks_short_password_when_asked():
    r = Redactor()
    r.add("q7", min_len=1)
    r.add("ab")  # default min_len: short tokens are not masked
    assert r("pw q7 ok ab") == "pw *** ok ab"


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


def test_describe_fits_media_limits():
    d = describe({"title": "T", "sonovidPrompt": "word " * 200})
    assert len(d) <= 300 and d.startswith('sonovid.ai clip for "T"')
    assert describe({"sonovidPrompt": "short"}) == "sonovid.ai clip: short"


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


@pytest.fixture
def fast(monkeypatch):
    orig = config.load

    def load(*a, **kw):
        cfg = orig(*a, **kw)
        cfg.action_delay = cfg.job_delay = (0, 0)
        return cfg
    monkeypatch.setattr(config, "load", load)


def test_cli_run_ok(env, fast):
    api = FakeApi()
    code, out = _run(["run", "--once"], env, api=api)
    assert code == 0 and "confirm" in api.names() and TOKEN not in out and "ERROR" not in out


@pytest.mark.parametrize("drop,extra,argv", [
    ("CONTENT_API_TOKEN", {}, ["run"]),
    ("CONTENT_API_BASE", {}, ["healthcheck"]),
    (None, {"CONTENT_API_BASE": "http://insecure"}, ["run"]),
    (None, {"SONOVID_CREDIT_FLOOR": "lots"}, ["run"]),
    (None, {}, ["run", "--max-jobs", "5"]),
    (None, {"SONOVID_LOGIN": "{not json " + PASSWORD}, ["run"]),
    (None, {"SONOVID_CREDIT_RESERVE_PCT": "120"}, ["run"]),
    (None, {"SONOVID_CREDIT_ALLOWANCE": "lots"}, ["healthcheck"]),
    (None, {"SONOVID_CREDITS_PER_RENDER": "-1"}, ["run"]),
])
def test_cli_config_errors_exit_2(env, drop, extra, argv):
    env = {k: v for k, v in env.items() if k != drop}
    env.update(extra)
    code, out = _run(argv, env)
    assert code == 2 and out.count("ERROR") == 1 and PASSWORD not in out and TOKEN not in out


def test_cli_login_without_credentials_exit_2(env):
    assert _run(["login"], env)[0] == 2


@pytest.mark.parametrize("site,api,extra_env,code", [
    (FakeSite(session_error=ChallengeError("turnstile")), None, {}, 4),
    (FakeSite(session_error=AuthError("expired")), None, {}, 3),
    (FakeSite(credits=1), None, {}, 5),
    (FakeSite(credits=SelectorError("credit balance unreadable")), None, {}, 6),
    (None, FakeApi(list_error=ApiError("HTTP 401: revoked " + TOKEN, status=401)), {}, 7),
    (FakeSite(renders=[RenderFailed("render failed")]), None, {}, 8),
    (FakeSite(renders=[(RENDERING, NEW_REF)]), None, {}, 0),
    (FakeSite(renders=[(NOT_FOUND, None)]), None, {"SONOVID_MAX_RENDER_WAITS": "1"}, 8),
    (FakeSite(crash_after_click=True), None, {}, 1),
])
def test_cli_exit_codes_and_one_error_line(env, fast, site, api, extra_env, code):
    rc, out = _run(["run"], {**env, **extra_env}, api=api, site=site)
    assert rc == code
    assert out.count("ERROR") == (0 if code == 0 else 1), out
    assert TOKEN not in out


def test_cli_still_rendering_logs_info(env, fast):
    rc, out = _run(["run"], env, site=FakeSite(renders=[(RENDERING, NEW_REF)]))
    assert rc == 0 and "INFO" in out and "still rendering" in out


def test_cli_password_of_any_length_is_redacted(env, fast):
    short = "Zq9"
    env = {**env, "SONOVID_LOGIN": json.dumps({"email": "o@example.com", "password": short})}
    rc, out = _run(["run"], env, site=FakeSite(session_error=AuthError(f"bad password {short}")))
    assert rc == 3 and short not in out


def test_cli_healthcheck(env):
    site = FakeSite()
    code, out = _run(["healthcheck"], env, site=site)
    assert code == 0 and ("session", False) in site.calls and "submit" not in site.names()
    assert _run(["healthcheck"], env, site=FakeSite(missing=["PROMPT_INPUT"]))[0] == 6
    assert _run(["healthcheck"], env, site=FakeSite(credits=3))[0] == 5


@pytest.mark.parametrize("argv", [["run"], ["healthcheck"]])
def test_cli_expired_sso_session_exit_3_names_the_interactive_login(env, fast, tmp_path, argv):
    # No SONOVID_LOGIN (SSO): the driver raises this when the saved session is gone or expired.
    site = FakeSite(session_error=AuthError(session_expired_message(tmp_path)))
    rc, out = _run(argv, env, site=site)
    errors = [line for line in out.splitlines() if "ERROR" in line]
    assert rc == 3 and len(errors) == 1, out
    assert "python -m scripts.sonovid_worker login --interactive" in errors[0]
    assert str(tmp_path) in errors[0] and "SONOVID_STATE_DIR" in errors[0] and "[exit 3 auth]" in errors[0]
    assert env["SONOVID_STATE_KEY"] not in out


def test_cli_healthcheck_logs_state_dir_and_reserve(env, tmp_path):
    code, out = _run(["healthcheck"], env, site=FakeSite(credits=1600))
    assert code == 0, out
    assert f"state dir {tmp_path}" in out and env["SONOVID_STATE_KEY"] not in out
    assert "credit balance 1600 (floor 1500 = 20% of 7500" in out
    assert _run(["healthcheck"], env, site=FakeSite(credits=1499))[0] == 5
    # UI total wins; an explicit absolute floor wins over everything
    assert "floor 200 = 20% of 1000" in _run(["healthcheck"], env, site=FakeSite(credits=300, allowance=1000))[1]
    code, out = _run(["healthcheck"], {**env, "SONOVID_CREDIT_FLOOR": "10"}, site=FakeSite(credits=11))
    assert code == 0 and "floor 10 = SONOVID_CREDIT_FLOOR" in out


@pytest.mark.parametrize("argv", [["run"], ["run", "--dry-run"], ["healthcheck"]])
def test_cli_balance_above_default_allowance_exit_2(env, fast, argv):
    site = FakeSite(credits=90000)                      # yearly Plus with SONOVID_CREDIT_ALLOWANCE unset
    code, out = _run(argv, env, site=site)
    errors = [line for line in out.splitlines() if "ERROR" in line]
    assert code == 2 and len(errors) == 1, out
    assert "SONOVID_CREDIT_ALLOWANCE" in errors[0] and "nothing submitted" in errors[0]
    assert "submit" not in site.names() and TOKEN not in out


@pytest.mark.parametrize("argv", [["run"], ["healthcheck"]])
def test_cli_balance_above_env_allowance_warns_and_continues(env, fast, argv):
    site = FakeSite(credits=90000)
    code, out = _run(argv, {**env, "SONOVID_CREDIT_ALLOWANCE": "7500"}, site=site)
    assert code == 0 and out.count("WARNING") == 1 and "SONOVID_CREDIT_ALLOWANCE" in out and "ERROR" not in out
    assert ("submit" in site.names()) == (argv == ["run"])
    assert "exceeds the allowance 7500" in out
    code, out = _run(argv, {**env, "SONOVID_CREDIT_FLOOR": "100"}, site=FakeSite(credits=90000))
    assert code == 0 and "exceeds the" not in out      # absolute floor: no sanity check


def test_cli_healthcheck_balance_above_ui_allowance_warns(env):
    # allowance read from the sonovid.ai UI (1000 -> floor 200), balance above it: one WARNING, exit 0
    site = FakeSite(credits=5000, allowance=1000)
    code, out = _run(["healthcheck"], env, site=site)
    warnings = [line for line in out.splitlines() if "WARNING" in line]
    assert code == 0 and len(warnings) == 1 and "ERROR" not in out, out
    assert "exceeds the allowance 1000 from the sonovid.ai balance" in warnings[0]
    assert "SONOVID_CREDIT_ALLOWANCE" in warnings[0] and "floor 200 = 20% of 1000" in out
    assert ("allowance",) in site.calls and "submit" not in site.names()


def test_cli_healthcheck_unknown_allowance_exit_2(env, monkeypatch):
    monkeypatch.setattr(config, "PLUS_PLAN_CREDIT_ALLOWANCE", None)
    code, out = _run(["healthcheck"], env, site=FakeSite())
    assert code == 2 and out.count("ERROR") == 1 and "SONOVID_CREDIT_ALLOWANCE" in out
    code, out = _run(["healthcheck"], {**env, "SONOVID_CREDIT_ALLOWANCE": "1000"}, site=FakeSite(credits=200))
    assert code == 0 and "floor 200 = 20% of 1000, allowance from SONOVID_CREDIT_ALLOWANCE" in out


@pytest.mark.parametrize("argv", [["run"], ["healthcheck"]])
def test_cli_overlapping_run_exits_0(env, tmp_path, argv):
    lock = RunLock(tmp_path)
    assert lock.acquire()
    try:
        site = FakeSite()
        assert _run(argv, env, site=site)[0] == 0
        assert site.calls == []
    finally:
        lock.release()


def test_cli_never_imported_playwright():
    assert "playwright" not in sys.modules
