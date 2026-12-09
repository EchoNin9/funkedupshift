"""
Server-side client for the WeVideo partner API (https://www.wevideo.com/api/5).

Verified against https://www.wevideo.com/documentation/ (Dec 2026):
  * Simple auth:  Authorization: WEVSIMPLE <secret>
  * HMAC auth:    StringToSign = VERB + "\\n" + hexMD5(body) + "\\n" + Date + "\\n" + FullRequestPath
                  Signature    = Base64(HMAC-SHA256(secret, utf8(StringToSign)))
                  Authorization: WEV <apiKey>:<Signature>, plus a Date header in
                  RFC 1123 form with a literal "UTC" zone ("Wed, 16 Jul 2014 16:50:40 UTC").
    The docs call the last component "FullRequestPath", but every official
    code sample (Java/Python/PHP/C#) signs the FULL URL
    ("https://www.wevideo.com/api/5/public/users"). We follow the samples:
    the signed value is the exact absolute URL we request, query string included.
  * POST /public/users {email, firstName, lastName, externalUserId?} -> 201 {userId, ...}
    (400 on duplicate email; GET /public/users?query=&page=&size= searches)
  * POST /login-token/{userId} -> {token}; browser redeems at
    https://www.wevideo.com/api/5/login-token/login/{token} (single use).
  * POST /public/videos {version, content, resolution?, fps?, crf?, ...} -> 201 {jobId}
    (fps/crf are typed as strings in WeVideo's OpenAPI schema).
  * GET /public/videos/{jobId} -> {status, url?, thumbnailUrl?, errors?, message?, destinations?}

Secrets are never logged and never included in WeVideoError messages.
"""
import base64
import hashlib
import hmac
import json
import logging
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

BASE_URL = "https://www.wevideo.com/api/5"
# Browser-side SSO handoff (redeem a one-time login token for a session cookie).
LOGIN_TOKEN_CREATE_PATH = "/login-token/{userId}"
LOGIN_TOKEN_REDEEM_URL = BASE_URL + "/login-token/login/{token}"
EDITOR_URL = "https://www.wevideo.com/class"

DEFAULT_TIMEOUT_SEC = 20
RETRY_BACKOFF_SEC = 0.5
MAX_RESPONSE_BYTES = 2 * 1024 * 1024

_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class WeVideoError(Exception):
    """A failed WeVideo call. `status` is WeVideo's HTTP status (0 for a
    network error/timeout); `message` is safe to show (no secrets)."""

    def __init__(self, status, message):
        super().__init__(f"WeVideo error {status}: {message}")
        self.status = status
        self.message = message


def rfc1123Utc(now=None):
    """'Wed, 16 Jul 2014 16:50:40 UTC' -- locale-independent, literal UTC."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return "%s, %02d %s %04d %02d:%02d:%02d UTC" % (
        _DAYS[now.weekday()], now.day, _MONTHS[now.month - 1], now.year,
        now.hour, now.minute, now.second,
    )


def hmacSignature(secret, method, bodyBytes, date, fullUrl):
    bodyMd5 = hashlib.md5(bodyBytes or b"").hexdigest()
    stringToSign = f"{method.upper()}\n{bodyMd5}\n{date}\n{fullUrl}"
    digest = hmac.new(secret.encode("utf-8"), stringToSign.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def authHeaders(secret, apiKey, method, bodyBytes, fullUrl, now=None):
    """Authorization (+ Date for HMAC) headers for one request."""
    if apiKey:
        date = rfc1123Utc(now)
        sig = hmacSignature(secret, method, bodyBytes, date, fullUrl)
        return {"Authorization": f"WEV {apiKey}:{sig}", "Date": date}
    return {"Authorization": f"WEVSIMPLE {secret}"}


def _urlopen(req, timeout):
    """Seam for tests."""
    return urllib.request.urlopen(req, timeout=timeout)


def _safeMessage(status, raw):
    """Pull a short human message out of an error body without echoing
    anything large (or anything that could contain our own headers)."""
    msg = ""
    try:
        data = json.loads(raw.decode("utf-8", "replace")) if raw else None
        if isinstance(data, dict):
            msg = str(data.get("message") or data.get("error") or data.get("detail") or "")
    except ValueError:
        msg = ""
    msg = msg.strip()[:300]
    return msg or f"WeVideo request failed (HTTP {status})"


class WeVideoClient:
    def __init__(self, secret, apiKey=None, baseUrl=BASE_URL, timeout=DEFAULT_TIMEOUT_SEC):
        if not secret:
            raise ValueError("secret is required")
        self._secret = secret
        self._apiKey = apiKey or None
        self.baseUrl = baseUrl.rstrip("/")
        self.timeout = timeout

    @property
    def authMode(self):
        return "hmac" if self._apiKey else "simple"

    def _url(self, path, query=None):
        url = self.baseUrl + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        return url

    def request(self, method, path, body=None, query=None):
        """JSON request with one retry on 5xx (and on network errors for GETs).
        Returns parsed JSON (dict/list) or {} for an empty body."""
        method = method.upper()
        url = self._url(path, query)
        bodyBytes = b"" if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
        attempts = 2
        lastErr = None
        for attempt in range(attempts):
            # Re-sign every attempt: the Date header is part of the signature.
            headers = {"Accept": "application/json"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            headers.update(authHeaders(self._secret, self._apiKey, method, bodyBytes, url))
            req = urllib.request.Request(url, data=bodyBytes if body is not None else None,
                                         headers=headers, method=method)
            try:
                with _urlopen(req, self.timeout) as resp:
                    raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise WeVideoError(502, "WeVideo response too large")
                if not raw.strip():
                    return {}
                try:
                    return json.loads(raw.decode("utf-8"))
                except ValueError:
                    raise WeVideoError(502, "WeVideo returned a non-JSON response")
            except urllib.error.HTTPError as e:
                try:
                    raw = e.read(64 * 1024)
                except Exception:
                    raw = b""
                err = WeVideoError(e.code, _safeMessage(e.code, raw))
                logger.warning("WeVideo %s %s -> HTTP %s", method, path, e.code)
                if e.code >= 500 and attempt + 1 < attempts:
                    lastErr = err
                    time.sleep(RETRY_BACKOFF_SEC)
                    continue
                raise err
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
                logger.warning("WeVideo %s %s network error: %s", method, path, type(e).__name__)
                err = WeVideoError(0, "Could not reach WeVideo (network error or timeout)")
                # Only retry idempotent requests on a network error: a timed-out
                # POST may have been processed (e.g. a render queued twice).
                if method == "GET" and attempt + 1 < attempts:
                    lastErr = err
                    time.sleep(RETRY_BACKOFF_SEC)
                    continue
                raise err
        raise lastErr or WeVideoError(0, "WeVideo request failed")

    # --- users -------------------------------------------------------------

    def createUser(self, email, firstName, lastName, externalUserId=None):
        body = {"email": email, "firstName": firstName, "lastName": lastName}
        if externalUserId:
            body["externalUserId"] = externalUserId
        data = self.request("POST", "/public/users", body)
        userId = _pick(data, ("userId", "id"))
        if userId in (None, ""):
            raise WeVideoError(502, "WeVideo did not return a user id")
        return str(userId)

    def findUserIdByEmail(self, email, pageSize=50):
        """Exact (case-insensitive) email match via the free-text search."""
        want = (email or "").strip().lower()
        data = self.request("GET", "/public/users", query={"query": want, "page": 0, "size": pageSize})
        results = data.get("results") if isinstance(data, dict) else None
        for u in results or []:
            if isinstance(u, dict) and str(u.get("email", "")).strip().lower() == want:
                uid = u.get("userId")
                if uid not in (None, ""):
                    return str(uid)
        return None

    def createLoginToken(self, userId):
        path = LOGIN_TOKEN_CREATE_PATH.format(userId=urllib.parse.quote(str(userId), safe=""))
        data = self.request("POST", path, {})
        token = _pick(data, ("token", "loginToken"))
        if not token and isinstance(data, dict) and isinstance(data.get("data"), dict):
            token = data["data"].get("token")
        if not token or not isinstance(token, str):
            raise WeVideoError(502, "WeVideo did not return a login token")
        return token

    # --- video creation ------------------------------------------------------

    def createVideo(self, payload):
        data = self.request("POST", "/public/videos", payload)
        jobId = _pick(data, ("jobId", "id"))
        if not jobId:
            raise WeVideoError(502, "WeVideo did not return a job id")
        return str(jobId)

    def getVideoStatus(self, jobId):
        data = self.request("GET", "/public/videos/" + urllib.parse.quote(str(jobId), safe=""))
        return data if isinstance(data, dict) else {}


def _pick(data, keys):
    if not isinstance(data, dict):
        return None
    for k in keys:
        if data.get(k) not in (None, ""):
            return data[k]
    return None


def loginUrlFor(token):
    return LOGIN_TOKEN_REDEEM_URL.format(token=urllib.parse.quote(token, safe=""))
