"""wevideo/client.py: auth headers (simple + HMAC), error mapping, retry policy.

The HMAC vector below is computed independently in the test from WeVideo's
documented formula (https://www.wevideo.com/documentation/docs/concepts/authentication)
-- not by calling the implementation's own helper.
"""
import base64
import hashlib
import hmac
import io
import json
import sys
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wevideo import client as wc  # noqa: E402


class _Resp:
    def __init__(self, body, status=200):
        self._b = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.status = status

    def read(self, n=-1):
        return self._b.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _httpError(code, body=b""):
    return urllib.error.HTTPError("https://www.wevideo.com/api/5/x", code, "err", {}, io.BytesIO(body))


# --- signing ------------------------------------------------------------------


def test_rfc1123_date_uses_literal_utc():
    assert wc.rfc1123Utc(datetime(2014, 7, 16, 16, 50, 40, tzinfo=timezone.utc)) == "Wed, 16 Jul 2014 16:50:40 UTC"


def test_hmac_signature_matches_documented_formula_for_get():
    secret, date = "my-secret", "Wed, 16 Jul 2014 16:50:40 UTC"
    url = "https://www.wevideo.com/api/5/public/users"
    # Independent computation, straight from the docs (empty body MD5 is the documented constant).
    sts = "GET\nd41d8cd98f00b204e9800998ecf8427e\n" + date + "\n" + url
    expected = base64.b64encode(hmac.new(b"my-secret", sts.encode(), hashlib.sha256).digest()).decode()
    assert wc.hmacSignature(secret, "GET", b"", date, url) == expected


def test_hmac_headers_for_post_with_body():
    now = datetime(2014, 7, 16, 16, 50, 40, tzinfo=timezone.utc)
    body = b'{"email":"a@b.c"}'
    url = "https://www.wevideo.com/api/5/public/users"
    h = wc.authHeaders("s3cr3t", "KEY123", "POST", body, url, now=now)
    sts = "POST\n" + hashlib.md5(body).hexdigest() + "\nWed, 16 Jul 2014 16:50:40 UTC\n" + url
    sig = base64.b64encode(hmac.new(b"s3cr3t", sts.encode(), hashlib.sha256).digest()).decode()
    assert h == {"Authorization": f"WEV KEY123:{sig}", "Date": "Wed, 16 Jul 2014 16:50:40 UTC"}


def test_simple_auth_header():
    assert wc.authHeaders("s3cr3t", None, "GET", b"", "https://x") == {"Authorization": "WEVSIMPLE s3cr3t"}


def test_request_signs_exact_body_and_full_url_with_query():
    seen = []

    def fake(req, timeout):
        seen.append(req)
        return _Resp({"results": []})

    cli = wc.WeVideoClient("sec", "key")
    with patch.object(wc, "_urlopen", side_effect=fake):
        cli.findUserIdByEmail("A@B.com")
    req = seen[0]
    assert req.full_url == "https://www.wevideo.com/api/5/public/users?query=a%40b.com&page=0&size=50"
    date = req.get_header("Date")
    expected = wc.hmacSignature("sec", "GET", b"", date, req.full_url)
    assert req.get_header("Authorization") == f"WEV key:{expected}"


# --- endpoints / parsing -------------------------------------------------------


def test_create_video_posts_payload_and_returns_job_id():
    seen = []

    def fake(req, timeout):
        seen.append(req)
        return _Resp({"jobId": "2026_05_12_abc"}, 201)

    with patch.object(wc, "_urlopen", side_effect=fake):
        jobId = wc.WeVideoClient("sec").createVideo({"version": "1", "content": "<timeline/>"})
    assert jobId == "2026_05_12_abc"
    assert seen[0].get_method() == "POST"
    assert seen[0].full_url.endswith("/api/5/public/videos")
    assert json.loads(seen[0].data) == {"version": "1", "content": "<timeline/>"}
    assert seen[0].get_header("Authorization") == "WEVSIMPLE sec"


@pytest.mark.parametrize("body", [{"token": "t1"}, {"loginToken": "t1"}, {"data": {"token": "t1"}}])
def test_login_token_field_variants(body):
    with patch.object(wc, "_urlopen", return_value=_Resp(body)):
        assert wc.WeVideoClient("sec").createLoginToken("42") == "t1"


def test_login_token_missing_is_error():
    with patch.object(wc, "_urlopen", return_value=_Resp({})):
        with pytest.raises(wc.WeVideoError) as ei:
            wc.WeVideoClient("sec").createLoginToken("42")
    assert ei.value.status == 502


def test_find_user_exact_email_match_only():
    data = {"results": [{"userId": 1, "email": "xa@b.com"}, {"userId": 7, "email": "A@b.com"}]}
    with patch.object(wc, "_urlopen", return_value=_Resp(data)):
        assert wc.WeVideoClient("sec").findUserIdByEmail("a@b.com") == "7"


# --- errors / retry --------------------------------------------------------------


def test_4xx_maps_to_wevideo_error_without_retry():
    calls = []

    def fake(req, timeout):
        calls.append(1)
        raise _httpError(400, b'{"message":"duplicate email"}')

    with patch.object(wc, "_urlopen", side_effect=fake), patch.object(wc.time, "sleep"):
        with pytest.raises(wc.WeVideoError) as ei:
            wc.WeVideoClient("sec").createUser("a@b.c", "A", "B")
    assert len(calls) == 1
    assert ei.value.status == 400
    assert ei.value.message == "duplicate email"


def test_5xx_retried_once_then_succeeds():
    responses = [_httpError(503), _Resp({"status": "PROCESSING"})]

    def fake(req, timeout):
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    with patch.object(wc, "_urlopen", side_effect=fake), patch.object(wc.time, "sleep") as sl:
        assert wc.WeVideoClient("sec").getVideoStatus("j1") == {"status": "PROCESSING"}
    assert sl.call_count == 1
    assert responses == []


def test_5xx_twice_raises():
    calls = []

    def fake(req, timeout):
        calls.append(1)
        raise _httpError(500, b"<html>oops</html>")

    with patch.object(wc, "_urlopen", side_effect=fake), patch.object(wc.time, "sleep"):
        with pytest.raises(wc.WeVideoError) as ei:
            wc.WeVideoClient("sec").getVideoStatus("j1")
    assert len(calls) == 2
    assert ei.value.status == 500
    assert "HTTP 500" in ei.value.message


def test_timeout_on_get_retried_but_not_on_post():
    calls = []

    def fake(req, timeout):
        calls.append(req.get_method())
        raise urllib.error.URLError(TimeoutError("timed out"))

    with patch.object(wc, "_urlopen", side_effect=fake), patch.object(wc.time, "sleep"):
        with pytest.raises(wc.WeVideoError) as ei:
            wc.WeVideoClient("sec").getVideoStatus("j1")
        assert ei.value.status == 0
        with pytest.raises(wc.WeVideoError):
            wc.WeVideoClient("sec").createVideo({"version": "1", "content": "x"})
    assert calls == ["GET", "GET", "POST"]


def test_error_message_never_contains_secret():
    def fake(req, timeout):
        raise _httpError(401, b"")

    with patch.object(wc, "_urlopen", side_effect=fake):
        with pytest.raises(wc.WeVideoError) as ei:
            wc.WeVideoClient("super-secret-value").getVideoStatus("j")
    assert "super-secret-value" not in str(ei.value)


def test_non_json_success_is_error():
    with patch.object(wc, "_urlopen", return_value=_Resp(b"<html/>")):
        with pytest.raises(wc.WeVideoError):
            wc.WeVideoClient("sec").getVideoStatus("j")
