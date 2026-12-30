"""Site health checker core (JIN-599), shared by the daily cron Lambda (sitehealth/handler.py)
and the superadmin recheck route (api/site_health_admin.py). See docs/site-health.md.

check_url(url, deadline_s, hop_timeout_s=5, allow_retry=True) -> result dict:
  {"status": "ok"|"warn"|"fail", "reason": str, "httpStatus": int|None, "finalUrl": str|None,
   "latencyMs": int, "failure": bool, "networkFailure": bool, "attempts": int}

Only strong signals are "fail" (DNS host not found, TCP refused/reset/timeout, HTTP 404/410,
HTTP 5xx other than a bot-wall 503). Anything ambiguous (bot walls, auth, TLS, IPv6-only,
private address, odd redirects, slowness) is "warn". Networking goes through common.netguard's
pinned connections (IPv4, public addresses only, TLS verified against the real hostname);
redirects are followed by hand, one fresh connection per hop.

apply_result(prev, result, site_url, now, suspect) -> new health record (pure, see docstring).

Store helpers (typed low-level DynamoDB client; ints only, never floats) write the
SITE#<id>/HEALTH item, stamp healthCheckedAt on METADATA, and read/write the
SITEHEALTH/LASTRUN run summary.
"""
import datetime
import http.client
import socket
import ssl
import time
from decimal import Decimal
from urllib.parse import urljoin

from common.netguard import PinnedHTTPConnection, PinnedHTTPSConnection, is_public_ip
from common.urlcheck import DEFAULT_PORTS, parseUrl

MAX_HOPS = 5
BODY_LIMIT = 64 * 1024
SLOW_MS = 8000
RETRY_DELAY_S = 2.0
RETRY_MIN_REMAINING_S = 1.0  # need this much left AFTER the retry delay to bother retrying
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "identity",
    "Connection": "close",
}

OK, WARN, FAIL = "ok", "warn", "fail"


class _DnsTempError(Exception):
    """Resolver failure that is not an authoritative 'no such host' (SERVFAIL, timeout)."""


# ---------------------------------------------------------------------------
# Network layer (tests monkeypatch these three functions; nothing else touches the network)
# ---------------------------------------------------------------------------
_NXDOMAIN_CODES = {c for c in (getattr(socket, "EAI_NONAME", None), getattr(socket, "EAI_NODATA", None)) if c is not None}


def _resolve_a(host):
    """IPv4 addresses for host; [] when the name has no A record / does not exist.
    Raises _DnsTempError for temporary resolver failures."""
    try:
        infos = socket.getaddrinfo(host, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        if e.errno in _NXDOMAIN_CODES:
            return []
        raise _DnsTempError(str(e)) from e
    return sorted({i[4][0] for i in infos})


def _has_aaaa(host):
    try:
        return bool(socket.getaddrinfo(host, None, family=socket.AF_INET6, type=socket.SOCK_STREAM))
    except (socket.gaierror, OSError):
        return False


def _http_get(scheme, host, port, target, timeout, deadline):
    """One GET on a fresh netguard-pinned connection. Returns (status, {lower-name: value}, body<=64KB)."""
    cls = PinnedHTTPSConnection if scheme == "https" else PinnedHTTPConnection
    conn = cls(host, port, timeout=timeout)
    try:
        headers = dict(_REQUEST_HEADERS)
        headers["Host"] = host if port == DEFAULT_PORTS[scheme] else f"{host}:{port}"
        conn.request("GET", target, headers=headers)
        resp = conn.getresponse()
        hdrs = {}
        for k, v in resp.getheaders():
            k = k.lower()
            hdrs[k] = (hdrs[k] + ", " + v) if k in hdrs else v
        body = b""
        # Chunked read so a trickling server cannot hold us past the wall-clock deadline.
        while len(body) < BODY_LIMIT and time.monotonic() < deadline:
            try:
                chunk = resp.read(min(8192, BODY_LIMIT - len(body)))
            except (OSError, http.client.HTTPException):
                break  # status and headers are what matter; a broken body is not a failure
            if not chunk:
                break
            body += chunk
        return resp.status, hdrs, body
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Classification helpers
# ---------------------------------------------------------------------------
def _site_domain(host):
    """Crude registrable domain: last two labels, www. ignored (example.co.uk -> co.uk, accepted)."""
    host = (host or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    try:
        is_public_ip(host)  # raises ValueError unless host is an IP literal
        return host
    except ValueError:
        pass
    labels = host.split(".")
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def _is_bot_wall(headers, body):
    server = (headers.get("server") or "").lower()
    if "cloudflare" in server or "cf-ray" in headers or "cf-mitigated" in headers:
        return True
    text = body[:BODY_LIMIT].decode("utf-8", "replace").lower()
    return "captcha" in text or "challenge" in text


def _res(status, reason, http_status=None, final_url=None, transient=False, network=False):
    return {"status": status, "reason": reason, "httpStatus": http_status, "finalUrl": final_url,
            "transient": transient, "networkFailure": network}


def _classify_exception(e, url):
    if isinstance(e, ssl.SSLCertVerificationError):
        return _res(WARN, "TLS certificate error", final_url=url)
    if isinstance(e, ssl.SSLError):
        return _res(WARN, "TLS error", final_url=url)
    if isinstance(e, (socket.timeout, TimeoutError)):
        return _res(FAIL, "connection timed out", final_url=url, transient=True, network=True)
    if isinstance(e, ConnectionRefusedError):
        return _res(FAIL, "connection refused", final_url=url, transient=True, network=True)
    if isinstance(e, ConnectionResetError):
        return _res(FAIL, "connection reset", final_url=url, transient=True, network=True)
    if isinstance(e, ValueError):  # netguard refusal at connect time (DNS answer changed since our lookup)
        if "non-public" in str(e):
            return _res(WARN, "blocked/private address", final_url=url)
        return _res(FAIL, "DNS lookup failed", final_url=url, transient=True, network=True)
    return _res(FAIL, "connection error", final_url=url, transient=True, network=True)


def _attempt(url, deadline, hop_timeout_s):
    """One redirect chain. Returns the internal result (+ transient flag) without latency."""
    first, err = parseUrl(url)
    if err:
        return _res(WARN, "invalid URL: " + err)
    parts, visited, hops = first, {(first[1], first[2].lower(), first[3], first[4])}, 0
    while True:
        cur_url, scheme, host, port, target = parts
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            return _res(FAIL, "timed out (check deadline)", final_url=cur_url, transient=False, network=True)

        # DNS: decide the DNS-level verdicts ourselves; the pinned connection re-resolves and re-checks.
        try:
            ips = _resolve_a(host)
            if not ips:
                if _has_aaaa(host):
                    return _res(WARN, "IPv6-only, not checkable", final_url=cur_url)
                ips = _resolve_a(host)  # confirm NXDOMAIN once before calling it a failure
                if not ips:
                    return _res(FAIL, "DNS: host not found", final_url=cur_url, network=True)
        except _DnsTempError:
            return _res(FAIL, "DNS lookup failed (temporary)", final_url=cur_url, transient=True, network=True)
        if not all(is_public_ip(ip) for ip in ips):
            return _res(WARN, "blocked/private address", final_url=cur_url)

        try:
            status, headers, body = _http_get(scheme, host, port, target,
                                              max(0.1, min(hop_timeout_s, deadline - time.monotonic())), deadline)
        except Exception as e:  # every network failure mode is data, never an exception
            return _classify_exception(e, cur_url)

        loc = headers.get("location")
        if status in REDIRECT_STATUSES and loc:
            next_url = urljoin(cur_url, loc.strip())
            hops += 1
            if hops > MAX_HOPS:
                return _res(WARN, "too many redirects", status, cur_url)
            nxt, err = parseUrl(next_url)
            if err:
                return _res(WARN, f"invalid URL: redirect not followed ({err})", status, next_url)
            key = (nxt[1], nxt[2].lower(), nxt[3], nxt[4])
            if key in visited:
                return _res(WARN, "redirect loop", status, cur_url)
            visited.add(key)
            parts = nxt
            continue

        if 200 <= status < 300:
            reasons = []
            if _site_domain(host) != _site_domain(first[2]):
                reasons.append("redirects to " + host)
            if first[1] == "https" and scheme == "http":
                reasons.append("redirects to insecure http")
            if reasons:
                return _res(WARN, "; ".join(reasons), status, cur_url)
            return _res(OK, "", status, cur_url)
        if status in (404, 410):
            return _res(FAIL, f"HTTP {status}", status, cur_url)
        if status == 503 and _is_bot_wall(headers, body):
            return _res(WARN, "bot protection (HTTP 503)", status, cur_url)
        if status >= 500:
            return _res(FAIL, f"HTTP {status}", status, cur_url, transient=True)
        if status in (401, 403, 429) or 400 <= status < 500:
            return _res(WARN, f"HTTP {status} (bot wall or auth)", status, cur_url)
        return _res(WARN, f"unexpected HTTP {status}", status, cur_url)


def check_url(url, deadline_s, hop_timeout_s=5, allow_retry=True):
    """Check one URL within deadline_s seconds wall clock (see module docstring for the result shape)."""
    start = time.monotonic()
    deadline = start + deadline_s
    attempts = 1
    t0 = time.monotonic()
    r = _attempt(url, deadline, hop_timeout_s)
    if (r["status"] == FAIL and r["transient"] and allow_retry
            and deadline - time.monotonic() > RETRY_DELAY_S + RETRY_MIN_REMAINING_S):
        time.sleep(RETRY_DELAY_S)
        attempts = 2
        t0 = time.monotonic()
        r = _attempt(url, deadline, hop_timeout_s)
    latency = int((time.monotonic() - t0) * 1000)
    if r["status"] == OK and latency > SLOW_MS:
        r["status"], r["reason"] = WARN, f"slow ({latency / 1000:.1f}s)"
    elif r["status"] == WARN and r["httpStatus"] is not None and 200 <= r["httpStatus"] < 300 and latency > SLOW_MS:
        r["reason"] += f"; slow ({latency / 1000:.1f}s)"
    return {
        "status": r["status"],
        "reason": r["reason"],
        "httpStatus": r["httpStatus"],
        "finalUrl": r["finalUrl"],
        "latencyMs": latency,
        "failure": r["status"] == FAIL,
        "networkFailure": bool(r["networkFailure"]) and r["status"] == FAIL,
        "attempts": attempts,
    }


# ---------------------------------------------------------------------------
# State transition
# ---------------------------------------------------------------------------
def iso_z(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ordinal(n):
    return {1: "1st", 2: "2nd", 3: "3rd"}.get(n, f"{n}th")


def apply_result(prev, result, site_url, now, suspect):
    """New HEALTH record (no keys) from the previous one (or None) and a check_url result.

    - fail, suspect run: failCount unchanged, status = previous status (or "warn"),
      reason prefixed "(checker run suspect)".
    - fail: failCount += 1. "offline" once failCount >= 2 AND the previous check was on a different
      UTC day (or the site was already offline); otherwise "warn" "failing (Nth time): ...",
      with nextDue = now + 1 day set on the FIRST failure (kept as-is on later same-day failures).
      Offline has no nextDue (back to the normal cadence).
    - ok / warn: failCount 0, nextDue removed.
    changedAt moves only when status changes. Every number is an int.
    """
    prev = prev or {}
    prev_status = prev.get("status")
    fail_count = int(prev.get("failCount") or 0)
    now_s = iso_z(now)
    next_due = None
    reason = result.get("reason") or ""
    if result.get("failure"):
        if suspect:
            status = prev_status or WARN
            reason = "(checker run suspect) " + reason
            next_due = prev.get("nextDue")
        else:
            fail_count += 1
            prev_day = (prev.get("checkedAt") or "")[:10]
            if prev_status == "offline" or (fail_count >= 2 and prev_day and prev_day != now_s[:10]):
                status = "offline"
            else:
                status = WARN
                reason = f"failing ({_ordinal(fail_count)} time): {reason}"
                if fail_count == 1:
                    next_due = iso_z(now + datetime.timedelta(days=1))
                else:
                    next_due = prev.get("nextDue")
    else:
        status = result.get("status") if result.get("status") in (OK, WARN) else WARN
        fail_count = 0

    out = {
        "status": status,
        "reason": reason,
        "finalUrl": result.get("finalUrl") or "",
        "latencyMs": int(result.get("latencyMs") or 0),
        "checkedAt": now_s,
        "checkedUrl": site_url or "",
        "failCount": int(fail_count),
        "changedAt": now_s if status != prev_status else (prev.get("changedAt") or now_s),
        "suspectRun": bool(suspect),
    }
    if result.get("httpStatus") is not None:
        out["httpStatus"] = int(result["httpStatus"])
    if next_due:
        out["nextDue"] = next_due
    return out


# ---------------------------------------------------------------------------
# DynamoDB store (low-level typed client)
# ---------------------------------------------------------------------------
SUMMARY_KEY = {"PK": {"S": "SITEHEALTH"}, "SK": {"S": "LASTRUN"}}


def to_ddb(d):
    """Plain dict -> typed DynamoDB item. Refuses floats (DynamoDB rejects them in production)."""
    out = {}
    for k, v in d.items():
        if v is None:
            continue
        if isinstance(v, bool):
            out[k] = {"BOOL": v}
        elif isinstance(v, int):
            out[k] = {"N": str(v)}
        elif isinstance(v, float):
            raise TypeError(f"float not allowed for {k}; use int")
        else:
            out[k] = {"S": str(v)}
    return out


def from_ddb(item):
    out = {}
    for k, v in (item or {}).items():
        if "S" in v:
            out[k] = v["S"]
        elif "N" in v:
            n = Decimal(v["N"])
            out[k] = int(n) if n == n.to_integral_value() else float(n)
        elif "BOOL" in v:
            out[k] = v["BOOL"]
    return out


def _query_all(ddb, table, entity_type, projection=None, names=None):
    kw = {
        "TableName": table,
        "IndexName": "byEntity",
        "KeyConditionExpression": "entityType = :et",
        "ExpressionAttributeValues": {":et": {"S": entity_type}},
    }
    if projection:
        kw["ProjectionExpression"] = projection
        kw["ExpressionAttributeNames"] = names
    items = []
    while True:
        resp = ddb.query(**kw)
        items.extend(resp.get("Items", []))
        if not resp.get("LastEvaluatedKey"):
            return items
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def load_sites(ddb, table):
    """All sites, slim: [{"pk", "url", "title", "healthCheckedAt"}] (never pulls scrapedContent)."""
    items = _query_all(ddb, table, "SITE", "#pk, #url, #title, #hca",
                       {"#pk": "PK", "#url": "url", "#title": "title", "#hca": "healthCheckedAt"})
    out = []
    for it in items:
        d = from_ddb(it)
        if d.get("PK"):
            out.append({"pk": d["PK"], "url": d.get("url") or "", "title": d.get("title") or "",
                        "healthCheckedAt": d.get("healthCheckedAt")})
    return out


def load_health(ddb, table):
    """{site PK: health dict} from every SITEHEALTH item."""
    out = {}
    for it in _query_all(ddb, table, "SITEHEALTH"):
        d = from_ddb(it)
        if d.get("PK"):
            out[d["PK"]] = d
    return out


def get_health(ddb, table, pk):
    resp = ddb.get_item(TableName=table, Key={"PK": {"S": pk}, "SK": {"S": "HEALTH"}})
    return from_ddb(resp["Item"]) if resp.get("Item") else None


def write_health(ddb, table, pk, health):
    """Put SITE#<id>/HEALTH, then stamp METADATA.healthCheckedAt (only if the site still exists).
    Returns False (and removes the HEALTH item again) when the site was deleted mid-run."""
    from botocore.exceptions import ClientError

    item = dict(health)
    item.update({"PK": pk, "SK": "HEALTH", "entityType": "SITEHEALTH", "entitySk": pk})
    ddb.put_item(TableName=table, Item=to_ddb(item))
    try:
        ddb.update_item(
            TableName=table,
            Key={"PK": {"S": pk}, "SK": {"S": "METADATA"}},
            UpdateExpression="SET healthCheckedAt = :t",
            ConditionExpression="attribute_exists(PK)",
            ExpressionAttributeValues={":t": {"S": health["checkedAt"]}},
        )
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        ddb.delete_item(TableName=table, Key={"PK": {"S": pk}, "SK": {"S": "HEALTH"}})
        return False
    return True


def write_summary(ddb, table, summary):
    item = dict(summary)
    item.update({"PK": "SITEHEALTH", "SK": "LASTRUN"})
    ddb.put_item(TableName=table, Item=to_ddb(item))


def get_summary(ddb, table):
    resp = ddb.get_item(TableName=table, Key=SUMMARY_KEY)
    if not resp.get("Item"):
        return None
    d = from_ddb(resp["Item"])
    d.pop("PK", None)
    d.pop("SK", None)
    return d
