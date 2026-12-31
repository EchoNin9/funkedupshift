"""Site health checker (JIN-599): common/sitehealth.py, sitehealth/handler.py, api/site_health_admin.py.

No network: the checker's three network functions (_resolve_a, _has_aaaa, _http_get) and its clock
are replaced by fakes. DynamoDB is a tiny in-memory typed fake.
"""
import copy
import datetime
import json
import socket
import ssl
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

from common import sitehealth
from sitehealth import handler as cron

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 30, 7, 0, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Fake network + clock
# ---------------------------------------------------------------------------
class Clock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


class Net:
    """routes: "scheme://host/target" -> list of responses consumed in order (last one repeats).
    A response is (status, headers) / (status, headers, body) / an Exception instance.
    dns: host -> list of IPv4 (default ["93.184.216.34"]); aaaa: set of hosts with AAAA."""

    def __init__(self, routes, dns=None, aaaa=(), latency=0.1, clock=None):
        self.routes = {k: list(v) if isinstance(v, list) else [v] for k, v in routes.items()}
        self.dns = dns or {}
        self.aaaa = set(aaaa)
        self.latency = latency
        self.clock = clock or Clock()
        self.calls = []
        self.dns_calls = []

    def resolve(self, host):
        self.dns_calls.append(host)
        v = self.dns.get(host, ["93.184.216.34"])
        if isinstance(v, list) and v and isinstance(v[0], list):  # per-call sequence
            return v.pop(0) if len(v) > 1 else v[0]
        if isinstance(v, Exception):
            raise v
        return v

    def has_aaaa(self, host):
        return host in self.aaaa

    def get(self, scheme, host, port, target, timeout, deadline):
        key = f"{scheme}://{host}{'' if port in (80, 443) else ':' + str(port)}{target}"
        self.calls.append(key)
        self.clock.t += self.latency
        seq = self.routes[key]
        r = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(r, Exception):
            raise r
        status, headers = r[0], {k.lower(): v for k, v in r[1].items()}
        return status, headers, (r[2] if len(r) > 2 else b"")

    def __enter__(self):
        self._p = [patch.object(sitehealth, "_resolve_a", self.resolve),
                   patch.object(sitehealth, "_has_aaaa", self.has_aaaa),
                   patch.object(sitehealth, "_http_get", self.get),
                   patch.object(sitehealth.time, "monotonic", self.clock.monotonic),
                   patch.object(sitehealth.time, "sleep", self.clock.sleep)]
        for p in self._p:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self._p:
            p.stop()


def check(url, routes, deadline=25, allow_retry=True, **kw):
    with Net(routes, **kw) as net:
        return sitehealth.check_url(url, deadline, allow_retry=allow_retry), net


# ---------------------------------------------------------------------------
# check_url classification matrix
# ---------------------------------------------------------------------------
def test_200_ok():
    r, net = check("https://a.com/", {"https://a.com/": (200, {})})
    assert r["status"] == "ok" and r["httpStatus"] == 200 and r["finalUrl"] == "https://a.com/"
    assert r["failure"] is False and r["networkFailure"] is False
    assert isinstance(r["latencyMs"], int)


def test_bare_host_defaults_to_https():
    r, net = check("a.com", {"https://a.com/": (200, {})})
    assert r["status"] == "ok" and net.calls == ["https://a.com/"]


def test_same_domain_redirect_ok():
    r, net = check("https://a.com/", {
        "https://a.com/": (301, {"Location": "https://www.a.com/home"}),
        "https://www.a.com/home": (200, {}),
    })
    assert r["status"] == "ok" and r["finalUrl"] == "https://www.a.com/home"


def test_http_to_https_same_host_ok():
    r, _ = check("http://a.com/", {
        "http://a.com/": (301, {"Location": "https://a.com/"}),
        "https://a.com/": (200, {}),
    })
    assert r["status"] == "ok"


def test_cross_domain_redirect_warns():
    r, _ = check("https://a.com/", {
        "https://a.com/": (302, {"Location": "https://parked.example.net/x"}),
        "https://parked.example.net/x": (200, {}),
    })
    assert r["status"] == "warn" and r["reason"] == "redirects to parked.example.net"
    assert r["failure"] is False


def test_https_to_http_downgrade_warns():
    r, _ = check("https://a.com/", {
        "https://a.com/": (301, {"Location": "http://a.com/"}),
        "http://a.com/": (200, {}),
    })
    assert r["status"] == "warn" and "insecure http" in r["reason"]


@pytest.mark.parametrize("code", [401, 403, 429, 418])
def test_4xx_warns(code):
    r, _ = check("https://a.com/", {"https://a.com/": (code, {})})
    assert r["status"] == "warn" and str(code) in r["reason"] and r["failure"] is False


@pytest.mark.parametrize("headers,body", [
    ({"cf-mitigated": "challenge"}, b""),
    ({}, b"<html>Please complete the CAPTCHA</html>"),
    ({}, b'<script src="/cdn-cgi/challenge-platform/h/b/orchestrate"></script>'),
    ({}, b'<div id="cf-challenge-running"></div>'),
])
def test_bot_wall_503_warns(headers, body):
    r, net = check("https://a.com/", {"https://a.com/": (503, headers, body)})
    assert r["status"] == "warn" and "bot" in r["reason"]
    assert len(net.calls) == 1  # no retry for a warn


@pytest.mark.parametrize("headers,body", [
    ({}, b"<h1>Down for maintenance</h1><p>We like a challenge.</p>"),  # bare word is not a bot wall
    ({"Server": "cloudflare"}, b""),          # Cloudflare adds these to every proxied response,
    ({"CF-RAY": "abc"}, b""),                 # real origin 503s included
    ({"Server": "cloudflare", "CF-RAY": "abc"}, b"<h1>Service Unavailable</h1>"),
])
def test_503_without_bot_wall_signals_fails(headers, body):
    r, _ = check("https://a.com/", {"https://a.com/": (503, headers, body)})
    assert r["status"] == "fail" and r["reason"] == "HTTP 503"


def test_404_and_410_fail_without_retry():
    for code in (404, 410):
        r, net = check("https://a.com/", {"https://a.com/": (code, {})})
        assert r["status"] == "fail" and r["failure"] is True and r["networkFailure"] is False
        assert r["httpStatus"] == code and len(net.calls) == 1


def test_500_retried_then_fails():
    r, net = check("https://a.com/", {"https://a.com/": (500, {})})
    assert r["status"] == "fail" and r["reason"] == "HTTP 500"
    assert len(net.calls) == 2 and net.clock.sleeps == [2.0] and r["attempts"] == 2


def test_500_then_200_ok():
    r, net = check("https://a.com/", {"https://a.com/": [(500, {}), (200, {})]})
    assert r["status"] == "ok" and len(net.calls) == 2


def test_plain_503_fails():
    r, _ = check("https://a.com/", {"https://a.com/": (503, {}, b"maintenance")})
    assert r["status"] == "fail"


def test_nxdomain_confirmed_fails():
    r, net = check("https://gone.com/", {}, dns={"gone.com": []})
    assert r["status"] == "fail" and "not found" in r["reason"] and r["networkFailure"] is True
    assert net.dns_calls == ["gone.com", "gone.com"]  # re-resolved once to confirm, no retry
    assert net.calls == []


def test_nxdomain_not_confirmed_proceeds():
    r, net = check("https://flaky.com/", {"https://flaky.com/": (200, {})},
                   dns={"flaky.com": [[], ["93.184.216.34"]]})
    assert r["status"] == "ok"


def test_dns_temporary_failure_is_transient():
    r, net = check("https://a.com/", {}, dns={"a.com": sitehealth._DnsTempError("SERVFAIL")})
    assert r["status"] == "fail" and r["networkFailure"] is True and r["attempts"] == 2


def test_aaaa_only_warns():
    r, _ = check("https://v6.com/", {}, dns={"v6.com": []}, aaaa={"v6.com"})
    assert r["status"] == "warn" and r["reason"] == "IPv6-only, not checkable"


def test_private_address_warns():
    r, net = check("https://intra.com/", {}, dns={"intra.com": ["10.0.0.5"]})
    assert r["status"] == "warn" and r["reason"] == "blocked/private address" and net.calls == []


def test_private_redirect_target_warns():
    r, _ = check("https://a.com/", {"https://a.com/": (302, {"Location": "http://internal.a.com/"})},
                 dns={"internal.a.com": ["127.0.0.1"]})
    assert r["status"] == "warn" and r["reason"] == "blocked/private address"


def test_netguard_refusal_at_connect_warns():
    r, _ = check("https://a.com/", {"https://a.com/": ValueError("URL points to a non-public address")})
    assert r["status"] == "warn" and r["reason"] == "blocked/private address"


def test_tls_cert_error_warns():
    r, net = check("https://a.com/", {"https://a.com/": ssl.SSLCertVerificationError("cert expired")})
    assert r["status"] == "warn" and r["reason"] == "TLS certificate error" and len(net.calls) == 1


@pytest.mark.parametrize("exc,reason", [
    (socket.timeout("timed out"), "connection timed out"),
    (ConnectionRefusedError(), "connection refused"),
    (ConnectionResetError(), "connection reset"),
])
def test_tcp_failures_fail_after_retry(exc, reason):
    r, net = check("https://a.com/", {"https://a.com/": exc})
    assert r["status"] == "fail" and r["reason"] == reason and r["networkFailure"] is True
    assert len(net.calls) == 2


def test_slow_warns():
    r, _ = check("https://a.com/", {"https://a.com/": (200, {})}, latency=9.0)
    assert r["status"] == "warn" and r["reason"].startswith("slow") and r["latencyMs"] == 9000


@pytest.mark.parametrize("url", ["ftp://a.com/", "https://a.com:22/", "javascript:alert(1)", "", "https://u:p@a.com/"])
def test_bad_scheme_or_port_warns(url):
    r, net = check(url, {})
    assert r["status"] == "warn" and r["reason"].startswith("invalid URL") and net.calls == []


def test_redirect_to_disallowed_port_warns():
    r, _ = check("https://a.com/", {"https://a.com/": (302, {"Location": "https://a.com:2222/"})})
    assert r["status"] == "warn" and r["reason"].startswith("invalid URL")


def test_too_many_redirects_and_loop_warn():
    routes = {f"https://a.com/{i}": (302, {"Location": f"/{i + 1}"}) for i in range(10)}
    r, net = check("https://a.com/0", routes)
    assert r["status"] == "warn" and r["reason"] == "too many redirects" and len(net.calls) == 6
    r, _ = check("https://a.com/x", {"https://a.com/x": (302, {"Location": "/y"}),
                                     "https://a.com/y": (302, {"Location": "/x"})})
    assert r["reason"] == "redirect loop"


def test_no_retry_when_near_deadline():
    # First attempt eats most of the budget: no 2 s sleep + retry when it would not fit.
    r, net = check("https://a.com/", {"https://a.com/": (500, {})}, deadline=5, latency=2.5)
    assert r["status"] == "fail" and len(net.calls) == 1 and net.clock.sleeps == []


def test_no_retry_when_disallowed():
    r, net = check("https://a.com/", {"https://a.com/": (500, {})}, allow_retry=False)
    assert len(net.calls) == 1 and r["attempts"] == 1


def test_deadline_checked_between_hops():
    routes = {"https://a.com/": (302, {"Location": "/b"}), "https://a.com/b": (200, {})}
    r, net = check("https://a.com/", routes, deadline=3, latency=3.0, allow_retry=False)
    assert r["status"] == "fail" and "deadline" in r["reason"] and net.calls == ["https://a.com/"]


# ---------------------------------------------------------------------------
# apply_result
# ---------------------------------------------------------------------------
FAIL_R = {"status": "fail", "reason": "HTTP 404", "httpStatus": 404, "finalUrl": "https://a.com/",
          "latencyMs": 120, "failure": True, "networkFailure": False}
OK_R = {"status": "ok", "reason": "", "httpStatus": 200, "finalUrl": "https://a.com/",
        "latencyMs": 80, "failure": False, "networkFailure": False}


def _assert_types(h):
    for k in ("latencyMs", "failCount", "httpStatus"):
        if k in h:
            assert type(h[k]) is int, k
    assert type(h["suspectRun"]) is bool
    sitehealth.to_ddb(h)  # would raise on a float


def test_first_fail_warns_with_next_due():
    h = sitehealth.apply_result(None, FAIL_R, "https://a.com/", NOW, False)
    assert h["status"] == "warn" and h["failCount"] == 1
    assert h["reason"] == "failing (1st time): HTTP 404"
    assert h["nextDue"] == "2026-12-31T03:00:00Z"  # now + 20 h, safely before tomorrow's 07:00 run
    assert h["checkedAt"] == "2026-12-30T07:00:00Z" and h["changedAt"] == h["checkedAt"]
    assert h["checkedUrl"] == "https://a.com/"
    _assert_types(h)


def test_second_fail_same_day_still_warn():
    h1 = sitehealth.apply_result(None, FAIL_R, "u", NOW, False)
    h2 = sitehealth.apply_result(h1, FAIL_R, "u", NOW + datetime.timedelta(hours=3), False)
    assert h2["status"] == "warn" and h2["failCount"] == 2 and "2nd" in h2["reason"]
    assert h2["nextDue"] == h1["nextDue"]  # not re-armed
    assert h2["changedAt"] == h1["changedAt"]


def test_second_fail_next_day_offline_no_next_due():
    h1 = sitehealth.apply_result(None, FAIL_R, "u", NOW, False)
    h2 = sitehealth.apply_result(h1, FAIL_R, "u", NOW + datetime.timedelta(days=1), False)
    assert h2["status"] == "offline" and h2["failCount"] == 2 and "nextDue" not in h2
    assert h2["reason"] == "HTTP 404" and h2["changedAt"] == "2026-12-31T07:00:00Z"
    _assert_types(h2)
    # an offline site that fails again (even same day) stays offline; changedAt kept
    h3 = sitehealth.apply_result(h2, FAIL_R, "u", NOW + datetime.timedelta(days=1, hours=1), False)
    assert h3["status"] == "offline" and h3["changedAt"] == h2["changedAt"]


def test_ok_resets():
    h1 = sitehealth.apply_result(None, FAIL_R, "u", NOW, False)
    h2 = sitehealth.apply_result(h1, OK_R, "u", NOW + datetime.timedelta(days=1), False)
    assert h2["status"] == "ok" and h2["failCount"] == 0 and "nextDue" not in h2
    assert h2["changedAt"] == "2026-12-31T07:00:00Z" and h2["httpStatus"] == 200
    h3 = sitehealth.apply_result(h2, OK_R, "u", NOW + datetime.timedelta(days=8), False)
    assert h3["changedAt"] == h2["changedAt"] and h3["checkedAt"] == "2027-01-07T07:00:00Z"


def test_warn_result_resets_fail_count():
    h1 = sitehealth.apply_result(None, FAIL_R, "u", NOW, False)
    w = dict(OK_R, status="warn", reason="HTTP 403 (bot wall or auth)", httpStatus=403)
    h2 = sitehealth.apply_result(h1, w, "u", NOW, False)
    assert h2["status"] == "warn" and h2["failCount"] == 0 and "nextDue" not in h2
    assert h2["changedAt"] == h1["changedAt"]  # warn -> warn: unchanged


def test_suspect_run_does_not_increment():
    prev = sitehealth.apply_result(None, OK_R, "u", NOW - datetime.timedelta(days=7), False)
    h = sitehealth.apply_result(prev, FAIL_R, "u", NOW, True)
    assert h["status"] == "ok" and h["failCount"] == 0 and h["suspectRun"] is True
    assert h["reason"].startswith("(checker run suspect)")
    assert h["changedAt"] == prev["changedAt"]
    h0 = sitehealth.apply_result(None, FAIL_R, "u", NOW, True)
    assert h0["status"] == "warn" and h0["failCount"] == 0 and "nextDue" not in h0


def test_no_http_status_omitted():
    r = dict(FAIL_R, httpStatus=None, reason="connection refused", networkFailure=True)
    h = sitehealth.apply_result(None, r, "u", NOW, False)
    assert "httpStatus" not in h


def test_to_ddb_refuses_float():
    with pytest.raises(TypeError):
        sitehealth.to_ddb({"latencyMs": 1.5})
    assert sitehealth.to_ddb({"a": 1, "b": True, "c": "x", "d": None}) == {
        "a": {"N": "1"}, "b": {"BOOL": True}, "c": {"S": "x"}}


# ---------------------------------------------------------------------------
# batch sizing + selection
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("n,expected", [(0, 0), (10, 10), (133, 25), (300, 43), (2000, 150)])
def test_batch_size(n, expected):
    assert cron.batch_size(n, 150, 25, 7) == expected


def _h(checked, url, next_due=None):
    h = {"checkedAt": checked, "checkedUrl": url, "status": "ok"}
    if next_due:
        h["nextDue"] = next_due
    return h


def test_select_batch_order_and_due_cap():
    sites = [{"pk": f"SITE#{i:02d}", "url": f"https://s{i}.com/"} for i in range(20)]
    health = {}
    for i in range(20):
        health[f"SITE#{i:02d}"] = _h(f"2026-12-{10 + i:02d}T07:00:00Z", f"https://s{i}.com/")
    del health["SITE#15"]                                   # never checked
    health["SITE#12"]["checkedUrl"] = "https://old.com/"     # url changed
    for i in (16, 17, 18):                                  # due re-checks (recent checkedAt)
        health[f"SITE#{i:02d}"]["nextDue"] = f"2026-12-29T0{i - 10}:00:00Z"
    health["SITE#19"]["nextDue"] = "2027-01-05T00:00:00Z"   # not yet due
    batch = cron.select_batch(sites, health, NOW, 8)
    pks = [s["pk"] for s in batch]
    # (a) fresh by pk, (b) due capped at ceil(8*0.2)=2 oldest-due first, (c) oldest checkedAt
    assert pks == ["SITE#12", "SITE#15", "SITE#16", "SITE#17", "SITE#00", "SITE#01", "SITE#02", "SITE#03"]
    assert cron.select_batch(sites, health, NOW, 8) == batch  # deterministic


def test_select_batch_tiebreak_and_overflow_due():
    sites = [{"pk": p, "url": "u"} for p in ("SITE#b", "SITE#a", "SITE#c")]
    health = {p: _h("2026-12-01T00:00:00Z", "u", "2026-12-02T00:00:00Z") for p in ("SITE#a", "SITE#b", "SITE#c")}
    # all three due, cap ceil(3*0.2)=1; overflow falls back to checkedAt order with pk tiebreak
    assert [s["pk"] for s in cron.select_batch(sites, health, NOW, 3)] == ["SITE#a", "SITE#b", "SITE#c"]


# ---------------------------------------------------------------------------
# In-memory DynamoDB (typed) for handler/API tests
# ---------------------------------------------------------------------------
class FakeDdb:
    def __init__(self):
        self.items = {}
        self.ops = []

    def add_site(self, pk, url, title="T", **extra):
        it = {"PK": {"S": pk}, "SK": {"S": "METADATA"}, "entityType": {"S": "SITE"}, "entitySk": {"S": pk},
              "url": {"S": url}, "title": {"S": title}, "scrapedContent": {"S": "x" * 100},
              "updatedAt": {"S": "2026-01-01T00:00:00Z"}}
        it.update(extra)
        self.items[(pk, "METADATA")] = it

    def query(self, TableName, IndexName, KeyConditionExpression, ExpressionAttributeValues,
              ProjectionExpression=None, ExpressionAttributeNames=None, ExclusiveStartKey=None, **kw):
        et = ExpressionAttributeValues[":et"]["S"]
        out = [copy.deepcopy(i) for _, i in sorted(self.items.items()) if i.get("entityType", {}).get("S") == et]
        if ProjectionExpression:
            names = ExpressionAttributeNames or {}
            keep = {names.get(a.strip(), a.strip()) for a in ProjectionExpression.split(",")}
            out = [{k: v for k, v in i.items() if k in keep} for i in out]
        # paginate one item at a time to exercise LastEvaluatedKey handling
        start = ExclusiveStartKey["i"] if ExclusiveStartKey else 0
        page = out[start:start + 1]
        resp = {"Items": page}
        if start + 1 < len(out):
            resp["LastEvaluatedKey"] = {"i": start + 1}
        return resp

    def get_item(self, TableName, Key, **kw):
        it = self.items.get((Key["PK"]["S"], Key["SK"]["S"]))
        return {"Item": copy.deepcopy(it)} if it else {}

    def put_item(self, TableName, Item, **kw):
        self.ops.append(("put", Item["PK"]["S"], Item["SK"]["S"]))
        for v in Item.values():
            assert set(v) <= {"S", "N", "BOOL"}
        self.items[(Item["PK"]["S"], Item["SK"]["S"])] = copy.deepcopy(Item)

    def update_item(self, TableName, Key, UpdateExpression, ExpressionAttributeValues, ConditionExpression=None, **kw):
        k = (Key["PK"]["S"], Key["SK"]["S"])
        self.ops.append(("update", *k))
        assert ConditionExpression == "attribute_exists(PK)"
        if k not in self.items:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        assert UpdateExpression == "SET healthCheckedAt = :t"
        self.items[k]["healthCheckedAt"] = ExpressionAttributeValues[":t"]

    def delete_item(self, TableName, Key, **kw):
        self.ops.append(("delete", Key["PK"]["S"], Key["SK"]["S"]))
        self.items.pop((Key["PK"]["S"], Key["SK"]["S"]), None)

    def health(self, pk):
        it = self.items.get((pk, "HEALTH"))
        return sitehealth.from_ddb(it) if it else None


class Ctx:
    def __init__(self, ms=900_000, step=0):
        self.ms, self.step = ms, step

    def get_remaining_time_in_millis(self):
        self.ms -= self.step
        return self.ms


def run_cron(ddb, results, monkeypatch, ctx=None, env=None):
    """results: url -> check_url result dict, or an Exception to raise."""
    monkeypatch.setenv("TABLE_NAME", "t")
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)

    def fake_check(url, deadline_s, **kw):
        r = results[url]
        if isinstance(r, Exception):
            raise r
        return dict(r)

    with patch("boto3.client", return_value=ddb), patch.object(sitehealth, "check_url", fake_check):
        return cron.handler({}, ctx or Ctx())


def _net_fail(url):
    return {"status": "fail", "reason": "connection timed out", "httpStatus": None, "finalUrl": url,
            "latencyMs": 5000, "failure": True, "networkFailure": True}


def test_handler_writes_health_and_summary(monkeypatch):
    ddb = FakeDdb()
    ddb.add_site("SITE#a", "https://a.com/")
    ddb.add_site("SITE#b", "https://b.com/")
    out = run_cron(ddb, {"https://a.com/": OK_R, "https://b.com/": FAIL_R}, monkeypatch)
    assert out["checked"] == 2 and out["ok"] == 1 and out["warn"] == 1 and out["suspect"] is False
    ha = ddb.health("SITE#a")
    assert ha["status"] == "ok" and ha["checkedUrl"] == "https://a.com/"
    assert ddb.items[("SITE#a", "HEALTH")]["entityType"] == {"S": "SITEHEALTH"}
    assert ddb.items[("SITE#a", "HEALTH")]["latencyMs"] == {"N": "80"}
    meta = ddb.items[("SITE#a", "METADATA")]
    assert meta["healthCheckedAt"]["S"] == ha["checkedAt"]
    assert meta["updatedAt"]["S"] == "2026-01-01T00:00:00Z"  # untouched
    assert ddb.health("SITE#b")["nextDue"]
    s = sitehealth.get_summary(ddb, "t")
    assert s["checked"] == 2 and s["totalSites"] == 2 and s["batchSize"] == 2 and s["stoppedEarly"] is False
    assert type(s["checked"]) is int and s["finishedAt"].endswith("Z")


def test_handler_deleted_site_cleans_health(monkeypatch):
    ddb = FakeDdb()
    ddb.add_site("SITE#a", "https://a.com/")
    ddb.add_site("SITE#b", "https://b.com/")

    def check_and_delete(url, deadline_s, **kw):
        if url == "https://b.com/":
            ddb.items.pop(("SITE#b", "METADATA"))  # deleted while the run was in flight
        return dict(OK_R)

    monkeypatch.setenv("TABLE_NAME", "t")
    with patch("boto3.client", return_value=ddb), patch.object(sitehealth, "check_url", check_and_delete):
        out = cron.handler({}, Ctx())
    assert ("SITE#b", "HEALTH") not in ddb.items and ("delete", "SITE#b", "HEALTH") in ddb.ops
    assert ("SITE#b", "METADATA") not in ddb.items  # update never recreated it
    assert ddb.health("SITE#a")["status"] == "ok" and out["checked"] == 1


def test_handler_summary_written_when_a_check_raises(monkeypatch):
    ddb = FakeDdb()
    ddb.add_site("SITE#a", "https://a.com/")
    ddb.add_site("SITE#b", "https://b.com/")
    out = run_cron(ddb, {"https://a.com/": RuntimeError("bug"), "https://b.com/": OK_R}, monkeypatch)
    assert out["errors"] == 1 and out["checked"] == 1
    assert sitehealth.get_summary(ddb, "t")["errors"] == 1
    assert ddb.health("SITE#a") is None and ddb.health("SITE#b")["status"] == "ok"


def test_handler_summary_written_when_loading_fails(monkeypatch):
    ddb = FakeDdb()
    monkeypatch.setenv("TABLE_NAME", "t")
    with patch("boto3.client", return_value=ddb), \
            patch.object(sitehealth, "load_sites", side_effect=RuntimeError("ddb down")):
        with pytest.raises(RuntimeError):
            cron.handler({}, Ctx())
    assert sitehealth.get_summary(ddb, "t")["finishedAt"]


def test_handler_dry_run_writes_nothing(monkeypatch):
    ddb = FakeDdb()
    ddb.add_site("SITE#a", "https://a.com/")
    before = copy.deepcopy(ddb.items)
    out = run_cron(ddb, {"https://a.com/": FAIL_R}, monkeypatch, env={"DRY_RUN": "1"})
    assert out["checked"] == 1 and out["warn"] == 1
    assert ddb.ops == [] and ddb.items == before


def test_handler_suspect_run(monkeypatch):
    ddb = FakeDdb()
    results = {}
    for i in range(10):
        url = f"https://s{i}.com/"
        ddb.add_site(f"SITE#{i}", url)
        results[url] = _net_fail(url) if i < 8 else OK_R
    out = run_cron(ddb, results, monkeypatch)
    assert out["suspect"] is True
    h = ddb.health("SITE#0")
    assert h["failCount"] == 0 and h["status"] == "warn" and h["suspectRun"] is True
    assert h["reason"].startswith("(checker run suspect)")


def test_is_suspect_thresholds():
    fails = [({}, {"networkFailure": True})] * 7
    assert cron.is_suspect(fails) is False                                  # < 8
    assert cron.is_suspect(fails + [({}, {"networkFailure": True})]) is True  # 8 of 8
    assert cron.is_suspect(fails + [({}, {"networkFailure": True})] + [({}, {})] * 13) is False  # 8/21 < 40%


def test_handler_stops_submitting_near_timeout(monkeypatch):
    ddb = FakeDdb()
    results = {}
    for i in range(30):
        url = f"https://s{i}.com/"
        ddb.add_site(f"SITE#{i:02d}", url)
        results[url] = OK_R
    out = run_cron(ddb, results, monkeypatch, ctx=Ctx(ms=125_000, step=1_000), env={"CONCURRENCY": "1"})
    assert out["stoppedEarly"] is True and 0 < out["checked"] < 25


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------
from api import handler as api  # noqa: E402

ADMIN = {"userId": "u1", "groups": ["admin"]}
USER = {"userId": "u2", "groups": ["user"]}


def call(method, path, ddb, user=ADMIN, body=None, qs=None):
    ev = {"rawPath": path, "requestContext": {"http": {"method": method, "path": path}},
          "queryStringParameters": qs, "body": json.dumps(body) if body is not None else None}
    with patch.object(api, "TABLE_NAME", "t"), patch.dict("os.environ", {"TABLE_NAME": "t"}), \
            patch.object(api, "getEffectiveUserInfo", return_value=dict(user)), \
            patch("boto3.client", return_value=ddb):
        r = api.handler(ev, None)
    return r["statusCode"], json.loads(r["body"])


def _seed_admin_ddb():
    ddb = FakeDdb()
    ddb.add_site("SITE#a", "https://a.com/", "Alpha")
    ddb.add_site("SITE#b", "https://b.com/", "Bravo")
    ddb.add_site("SITE#c", "https://c-new.com/", "Charlie")
    ddb.add_site("SITE#d", "https://d.com/", "Delta")
    ddb.add_site("SITE#e", "https://e.com/", "Echo")
    for pk, url, h in [
        ("SITE#a", "https://a.com/", sitehealth.apply_result(None, OK_R, "https://a.com/", NOW, False)),
        ("SITE#b", "https://b.com/", {**sitehealth.apply_result(None, FAIL_R, "https://b.com/", NOW, False),
                                      "status": "offline", "failCount": 2}),
        ("SITE#c", "https://c-old.com/", sitehealth.apply_result(None, OK_R, "https://c-old.com/", NOW, False)),
        ("SITE#d", "https://d.com/", sitehealth.apply_result(None, FAIL_R, "https://d.com/", NOW, False)),
        ("SITE#zz", "https://orphan.com/", sitehealth.apply_result(None, OK_R, "https://orphan.com/", NOW, False)),
    ]:
        item = sitehealth.to_ddb({**h, "PK": pk, "SK": "HEALTH", "entityType": "SITEHEALTH", "entitySk": pk})
        ddb.items[(pk, "HEALTH")] = item
    sitehealth.write_summary(ddb, "t", {"startedAt": "2026-12-30T07:00:00Z", "checked": 4, "suspect": False})
    return ddb


def test_admin_routes_require_superadmin():
    ddb = _seed_admin_ddb()
    assert call("GET", "/admin/site-health", ddb, user=USER)[0] == 403
    assert call("POST", "/admin/site-health/check", ddb, user=USER, body={"siteId": "SITE#a"})[0] == 403


def test_admin_list_summary_and_url_changed():
    code, body = call("GET", "/admin/site-health", _seed_admin_ddb())
    assert code == 200
    assert body["summary"] == {"ok": 1, "warn": 1, "offline": 1, "unchecked": 2, "total": 5}
    rows = {r["id"]: r for r in body["sites"]}
    assert set(rows) == {"SITE#a", "SITE#b", "SITE#c", "SITE#d", "SITE#e"}  # orphan ignored
    assert rows["SITE#c"]["urlChanged"] is True and rows["SITE#c"]["status"] == "ok"
    assert rows["SITE#e"]["status"] is None and rows["SITE#e"]["urlChanged"] is False
    assert rows["SITE#e"]["failCount"] == 0
    assert rows["SITE#d"]["httpStatus"] == 404 and rows["SITE#d"]["failCount"] == 1
    assert set(rows["SITE#a"]) == {"id", "title", "url", "status", "reason", "httpStatus", "finalUrl",
                                   "latencyMs", "checkedAt", "changedAt", "failCount", "urlChanged"}
    assert body["sites"][0]["id"] == "SITE#b"  # offline first
    assert body["lastRun"]["checked"] == 4


def test_admin_recheck_validation():
    ddb = _seed_admin_ddb()
    assert call("POST", "/admin/site-health/check", ddb, body={})[0] == 400
    assert call("POST", "/admin/site-health/check", ddb, body={"siteId": "SITE#nope"})[0] == 404


def test_admin_recheck_happy_path():
    ddb = _seed_admin_ddb()
    seen = {}

    def fake_check(url, deadline_s, **kw):
        seen.update(url=url, deadline=deadline_s, **kw)
        return dict(OK_R, finalUrl=url)

    with patch.object(sitehealth, "check_url", fake_check):
        code, body = call("POST", "/admin/site-health/check", ddb, body={"siteId": "d"})  # bare id accepted
    assert code == 200
    assert seen == {"url": "https://d.com/", "deadline": 15, "allow_retry": False}
    assert body["site"]["id"] == "SITE#d" and body["site"]["status"] == "ok" and body["site"]["failCount"] == 0
    assert ddb.health("SITE#d")["status"] == "ok"
    assert "healthCheckedAt" in ddb.items[("SITE#d", "METADATA")]


def test_public_list_sites_has_checked_at_but_no_status():
    ddb = _seed_admin_ddb()
    ddb.items[("SITE#a", "METADATA")]["healthCheckedAt"] = {"S": "2026-12-30T07:00:00Z"}
    with patch.object(api, "_resolveCategoriesForSites"), patch.object(api, "_addLogoUrls"):
        code, body = call("GET", "/sites", ddb, user={})
    assert code == 200
    rows = {s["PK"]: s for s in body["sites"]}
    assert rows["SITE#a"]["healthCheckedAt"] == "2026-12-30T07:00:00Z"
    for s in body["sites"]:
        assert not {"status", "reason", "failCount", "health"} & set(s)
        assert "scrapedContent" not in s
    assert "SITE#zz" not in rows  # HEALTH items never leak into the site list


def test_public_latest_sites_has_checked_at():
    ddb = _seed_admin_ddb()
    ddb.items[("SITE#a", "METADATA")]["healthCheckedAt"] = {"S": "2026-12-30T07:00:00Z"}
    with patch.object(api, "_addLogoUrls"), \
            patch("api.themes.get_settings_safe", return_value={"latestSitesCount": 10}):
        code, body = call("GET", "/sites/latest", ddb, user={})
    assert code == 200
    rows = {s["PK"]: s for s in body["sites"]}
    assert rows["SITE#a"]["healthCheckedAt"] == "2026-12-30T07:00:00Z"
    assert all("status" not in s for s in body["sites"])


def test_delete_site_removes_health():
    ddb = _seed_admin_ddb()

    def pk_query(TableName, KeyConditionExpression, ExpressionAttributeValues, **kw):
        pk = ExpressionAttributeValues[":pk"]["S"]
        return {"Items": [{"PK": {"S": p}, "SK": {"S": s}} for (p, s) in ddb.items if p == pk]}

    ddb.query = pk_query
    with patch.object(api, "MEDIA_BUCKET", ""):
        code, _ = call("DELETE", "/sites", ddb, qs={"id": "SITE#d"})
    assert code == 200
    assert ("SITE#d", "HEALTH") not in ddb.items and ("SITE#d", "METADATA") not in ddb.items


# ---------------------------------------------------------------------------
# Hard deadline (real sockets via socketpair, real clock): trickling / silent peers
# ---------------------------------------------------------------------------
import http.client  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402


class PairConn:
    """Stands in for the pinned connection: a socketpair whose far end is driven by `serve(sock, stop)`."""

    def __init__(self, serve, watchdog):
        self.a, self.b = socket.socketpair()
        self.watchdog, self.sock, self.stop = watchdog, None, threading.Event()
        self.t = threading.Thread(target=self._run, args=(serve,), daemon=True)

    def _run(self, serve):
        try:
            serve(self.b, self.stop)
        except OSError:
            pass

    def connect(self):
        self.sock = self.a
        self.watchdog.set_socket(self.a)
        self.t.start()

    def request(self, method, target, headers):
        pass

    def getresponse(self):
        r = http.client.HTTPResponse(self.a, method="GET")
        r.begin()
        return r

    def close(self):
        self.stop.set()
        self.a.close()
        self.t.join(2)
        self.b.close()


def _silent(b, stop):
    stop.wait(10)


def _trickle_headers(b, stop):
    for ch in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"a" * 100000:
        if stop.wait(0.02):
            return
        b.send(bytes([ch]))


def _trickle_body(b, stop, status=200):
    b.sendall(b"HTTP/1.1 %d X\r\nContent-Length: 1000000\r\n\r\n" % status)
    while not stop.wait(0.02):
        b.send(b"x")


def _trickle_body_503(b, stop):
    _trickle_body(b, stop, 503)


def _fast(b, stop):
    b.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi")
    stop.wait(10)


def _pair(serve):
    return lambda scheme, host, port, timeout, watchdog: PairConn(serve, watchdog)


@pytest.mark.parametrize("serve", [_silent, _trickle_headers], ids=["silent", "headers"])
def test_http_get_hard_deadline(serve):
    with patch.object(sitehealth, "_open_connection", _pair(serve)):
        t0 = time.monotonic()
        with pytest.raises(sitehealth._DeadlineExceeded):
            sitehealth._http_get("https", "a.com", 443, "/", 5, time.monotonic() + 0.5)
        assert time.monotonic() - t0 < 2.0  # per-byte socket timeouts (5 s) never fired


def test_http_get_slow_body_after_headers_is_not_a_failure():
    # 200: the body is never read, so a trickling body costs nothing.
    with patch.object(sitehealth, "_open_connection", _pair(_trickle_body)):
        t0 = time.monotonic()
        status, hdrs, body = sitehealth._http_get("https", "a.com", 443, "/", 5, time.monotonic() + 0.5)
        assert (status, body) == (200, b"") and time.monotonic() - t0 < 0.4
    # 503: best-effort body read for bot-wall markers; returns the partial body at the deadline.
    with patch.object(sitehealth, "_open_connection", _pair(_trickle_body_503)):
        t0 = time.monotonic()
        status, hdrs, body = sitehealth._http_get("https", "a.com", 443, "/", 5, time.monotonic() + 0.5)
        elapsed = time.monotonic() - t0
    assert status == 503 and 0 < len(body) < 1000 and set(body) == {ord("x")}
    assert 0.4 < elapsed < 2.0


def test_http_get_normal_response_unaffected():
    with patch.object(sitehealth, "_open_connection", _pair(_fast)):
        assert sitehealth._http_get("https", "a.com", 443, "/", 5, time.monotonic() + 5) == (200, {"content-length": "2"}, b"")


def test_http_get_reads_503_body():
    def fast503(b, stop):
        b.sendall(b"HTTP/1.1 503 X\r\nContent-Length: 9\r\n\r\n<captcha>")
        stop.wait(10)
    with patch.object(sitehealth, "_open_connection", _pair(fast503)):
        assert sitehealth._http_get("https", "a.com", 443, "/", 5, time.monotonic() + 5)[2] == b"<captcha>"


def test_http_get_real_connection_close_response():
    """Regression: a complete Content-Length + Connection: close response makes http.client close the
    socket after the body is read; re-arming its timeout must not turn a 200 into 'connection error'."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        c, _ = srv.accept()
        c.recv(65536)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi")
        time.sleep(0.5)
        c.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()

    def plain(scheme, host, p, timeout, watchdog):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.watchdog = watchdog
        return conn

    try:
        with patch.object(sitehealth, "_open_connection", plain):
            status, hdrs, body = sitehealth._http_get("http", "a.com", 80, "/", 5, time.monotonic() + 5)
        assert (status, body, hdrs["connection"]) == (200, b"", "close")
    finally:
        t.join(2)
        srv.close()


def test_check_url_slow_body_is_ok():
    with patch.object(sitehealth, "_open_connection", _pair(_trickle_body)), \
            patch.object(sitehealth, "_resolve_a", lambda h: ["93.184.216.34"]):
        r = sitehealth.check_url("https://a.com/", 0.6)
    assert r["status"] == "ok" and r["httpStatus"] == 200 and r["failure"] is False


def test_check_url_header_trickle_is_deadline_network_failure():
    with patch.object(sitehealth, "_open_connection", _pair(_trickle_headers)), \
            patch.object(sitehealth, "_resolve_a", lambda h: ["93.184.216.34"]):
        t0 = time.monotonic()
        r = sitehealth.check_url("https://a.com/", 0.6)
    assert time.monotonic() - t0 < 2.0
    assert r["status"] == "fail" and r["reason"] == "timed out (check deadline)"
    assert r["networkFailure"] is True and r["attempts"] == 1


def test_watchdog_finish_leaves_real_socket_alone():
    a, b = socket.socketpair()
    try:
        wd = sitehealth._Watchdog(0.05)
        wd.set_socket(a)
        wd.finish()
        time.sleep(0.2)  # past the would-be deadline
        b.sendall(b"ping")
        assert a.recv(4) == b"ping"
        a.sendall(b"pong")
        assert b.recv(4) == b"pong"
    finally:
        a.close()
        b.close()


def test_watchdog_shuts_down_at_deadline():
    a, b = socket.socketpair()
    try:
        wd = sitehealth._Watchdog(0.05)
        wd.set_socket(a)
        time.sleep(0.2)
        assert a.recv(10) == b""
        wd.finish()
    finally:
        a.close()
        b.close()


def test_tls_handshake_stall_exits_at_deadline(monkeypatch):
    """Real _WatchedHTTPSConnection.connect against a local server that accepts TCP and never answers
    the ClientHello. 127.0.0.1 is allowed only inside this test."""
    from common import netguard
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def serve():
        try:
            c, _ = srv.accept()
            stop.wait(10)
            c.close()
        except OSError:
            pass

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    monkeypatch.setattr(netguard, "public_ip", lambda host, p: "127.0.0.1")
    try:
        t0 = time.monotonic()
        with pytest.raises(sitehealth._DeadlineExceeded):
            sitehealth._http_get("https", "stall.test", port, "/", 5, time.monotonic() + 0.5)
        assert time.monotonic() - t0 < 2.0
    finally:
        stop.set()
        srv.close()
        t.join(2)


def test_503_body_read_capped(monkeypatch):
    monkeypatch.setattr(sitehealth, "BODY_READ_MAX_S", 0.3)
    with patch.object(sitehealth, "_open_connection", _pair(_trickle_body_503)):
        t0 = time.monotonic()
        status, _, body = sitehealth._http_get("https", "a.com", 443, "/", 5, time.monotonic() + 10)
    assert status == 503 and body and time.monotonic() - t0 < 1.5


def test_dns_extra_lookups_skipped_without_budget():
    clock = Clock()
    lookups = []

    def resolve(host):
        lookups.append(host)
        clock.t += 24.5  # the first lookup ate nearly all of the 25 s budget
        return []

    with patch.object(sitehealth, "_resolve_a", resolve), \
            patch.object(sitehealth, "_has_aaaa", side_effect=AssertionError("no budget for AAAA")), \
            patch.object(sitehealth.time, "monotonic", clock.monotonic), \
            patch.object(sitehealth.time, "sleep", clock.sleep):
        r = sitehealth.check_url("https://gone.com/", 25)
    # never confirmed (no budget, no room to retry) -> warn, not a failure
    assert lookups == ["gone.com"] and r["status"] == "warn" and r["reason"] == "DNS: host not found (unconfirmed)"
    assert r["failure"] is False and r["networkFailure"] is False


def _slow_first_aaaa(clock, cost):
    calls = []

    def has_aaaa(host):
        calls.append(host)
        if len(calls) == 1:
            clock.t += cost
        return False
    return has_aaaa


def test_unconfirmed_nxdomain_retry_final_verdicts(monkeypatch):
    monkeypatch.setattr(sitehealth, "DNS_EXTRA_MIN_S", 10.0)
    # attempt 1: the AAAA lookup leaves < 10 s -> unconfirmed (transient) -> retry
    # still unconfirmed on the retry -> final verdict warn
    clock = Clock()
    with patch.object(sitehealth, "_resolve_a", lambda h: []), \
            patch.object(sitehealth, "_has_aaaa", _slow_first_aaaa(clock, 16)), \
            patch.object(sitehealth.time, "monotonic", clock.monotonic), \
            patch.object(sitehealth.time, "sleep", clock.sleep):
        r = sitehealth.check_url("https://gone.com/", 25)
    assert r["attempts"] == 2 and r["status"] == "warn" and r["reason"] == "DNS: host not found (unconfirmed)"
    # the name resolves on the retry -> final verdict from the real check
    clock = Clock()
    answers = [[], ["93.184.216.34"]]
    with Net({"https://back.com/": (200, {})}, clock=clock) as net, \
            patch.object(sitehealth, "_resolve_a", lambda h: answers.pop(0) if len(answers) > 1 else answers[0]), \
            patch.object(sitehealth, "_has_aaaa", _slow_first_aaaa(clock, 16)):
        r = sitehealth.check_url("https://back.com/", 25)
    assert r["attempts"] == 2 and r["status"] == "ok" and net.calls == ["https://back.com/"]


def test_nxdomain_unconfirmed_after_aaaa_is_transient():
    clock = Clock()

    def slow_aaaa(host):
        clock.t += 24.5  # the AAAA lookup used up the budget: no confirming lookup
        return False

    with patch.object(sitehealth, "_resolve_a", lambda h: []), patch.object(sitehealth, "_has_aaaa", slow_aaaa), \
            patch.object(sitehealth.time, "monotonic", clock.monotonic):
        r = sitehealth._attempt("https://gone.com/", clock.t + 25, 5)
    assert r["status"] == "fail" and r["reason"] == "DNS: host not found (unconfirmed)" and r["transient"] is True
    with Net({}, dns={"gone.com": []}) as net:
        r = sitehealth._attempt("https://gone.com/", net.clock.t + 25, 5)
    assert r["reason"] == "DNS: host not found" and r["transient"] is False  # confirmed


# ---------------------------------------------------------------------------
# Cron: bounded by the Lambda clock, results durable as they complete
# ---------------------------------------------------------------------------
class RealCtx:
    """Lambda context whose remaining time runs out `budget_s` after the STOP margin is reached."""

    def __init__(self, budget_s):
        self.end = time.monotonic() + budget_s

    def get_remaining_time_in_millis(self):
        return int(cron.STOP_MARGIN_MS + (self.end - time.monotonic()) * 1000)


def test_hung_check_does_not_block_run(monkeypatch):
    ddb = FakeDdb()
    for p in ("a", "b", "c"):
        ddb.add_site(f"SITE#{p}", f"https://{p}.com/")
    # b failed once yesterday; being abandoned today must not confirm it offline
    yesterday = sitehealth.apply_result(None, FAIL_R, "https://b.com/", datetime.datetime.now(UTC)
                                        - datetime.timedelta(days=1), False)
    ddb.items[("SITE#b", "HEALTH")] = sitehealth.to_ddb(
        {**yesterday, "PK": "SITE#b", "SK": "HEALTH", "entityType": "SITEHEALTH", "entitySk": "SITE#b"})
    monkeypatch.setattr(cron, "CHECK_DEADLINE_S", 0)
    monkeypatch.setattr(cron, "SUBMIT_HEADROOM_S", 0)
    release = threading.Event()

    def fake_check(url, deadline_s, **kw):
        if url == "https://b.com/":
            release.wait(30)  # never returns within the run
        return dict(OK_R, finalUrl=url)

    monkeypatch.setenv("TABLE_NAME", "t")
    try:
        with patch("boto3.client", return_value=ddb), patch.object(sitehealth, "check_url", fake_check):
            t0 = time.monotonic()
            out = cron.handler({}, RealCtx(0.5))
            elapsed = time.monotonic() - t0
    finally:
        release.set()
    assert elapsed < 3.0
    assert out["stoppedEarly"] is True
    assert ddb.health("SITE#a")["status"] == "ok" and ddb.health("SITE#c")["status"] == "ok"
    hb = ddb.health("SITE#b")  # abandoned: recorded (fresh checkedAt) but never escalated
    assert hb["status"] == "warn" and hb["failCount"] == 1 and "nextDue" in hb
    assert hb["reason"] == "check did not finish within the run's time budget"
    assert hb["checkedAt"] != yesterday["checkedAt"]
    # it measured nothing: the previous measurement is kept
    assert (hb["httpStatus"], hb["latencyMs"], hb["finalUrl"]) == (404, 120, "https://a.com/")
    s = sitehealth.get_summary(ddb, "t")
    assert s["stoppedEarly"] is True and s["finishedAt"]
    assert s["checked"] == 2 and s["ok"] == 2 and s["warn"] == 0 and s["abandoned"] == 1


def test_ok_results_written_before_deferred_failures(monkeypatch):
    ddb = FakeDdb()
    ddb.add_site("SITE#a", "https://a.com/")
    ddb.add_site("SITE#b", "https://b.com/")
    run_cron(ddb, {"https://a.com/": FAIL_R, "https://b.com/": OK_R}, monkeypatch, env={"CONCURRENCY": "1"})
    puts = [pk for op, pk, sk in ddb.ops if op == "put" and sk == "HEALTH"]
    assert puts == ["SITE#b", "SITE#a"]  # a failed first but waits for the suspect verdict


def test_ok_result_durable_even_if_run_dies_before_end(monkeypatch):
    ddb = FakeDdb()
    ddb.add_site("SITE#a", "https://a.com/")
    ddb.add_site("SITE#b", "https://b.com/")
    with patch.object(cron, "is_suspect", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            run_cron(ddb, {"https://a.com/": OK_R, "https://b.com/": OK_R}, monkeypatch)
    assert ddb.health("SITE#a")["status"] == "ok" and ddb.health("SITE#b")["status"] == "ok"
    assert sitehealth.get_summary(ddb, "t")["finishedAt"]


def test_abandoned_never_escalates():
    h1 = sitehealth.apply_result(None, FAIL_R, "u", NOW, False)
    ab = cron._abandoned_result({"pk": "SITE#x", "url": "u"})
    h2 = sitehealth.apply_result(h1, ab, "u", NOW + datetime.timedelta(days=1), False)
    assert h2["status"] == "warn" and h2["failCount"] == 1
    off = {**h1, "status": "offline", "failCount": 2}
    h3 = sitehealth.apply_result(off, ab, "u", NOW + datetime.timedelta(days=1), False)
    assert h3["status"] == "offline" and h3["failCount"] == 2
    h4 = sitehealth.apply_result(None, ab, "u", NOW, False)
    assert h4["status"] == "warn" and h4["failCount"] == 0 and "nextDue" not in h4


def test_submits_only_when_full_deadline_fits(monkeypatch):
    ddb = FakeDdb()
    ddb.add_site("SITE#a", "https://a.com/")
    budget_ms = (cron.CHECK_DEADLINE_S + cron.SUBMIT_HEADROOM_S) * 1000 - 1
    out = run_cron(ddb, {"https://a.com/": OK_R}, monkeypatch, ctx=Ctx(ms=cron.STOP_MARGIN_MS + budget_ms))
    assert out["checked"] == 0 and out["stoppedEarly"] is True


def test_record_exception_does_not_skip_deferred_failures(monkeypatch):
    ddb = FakeDdb()
    ddb.add_site("SITE#a", "https://a.com/")
    ddb.add_site("SITE#b", "https://b.com/")
    real = sitehealth.apply_result

    def flaky(prev, result, url, now, suspect):
        if url == "https://a.com/":
            raise RuntimeError("bad record")
        return real(prev, result, url, now, suspect)

    with patch.object(sitehealth, "apply_result", flaky):
        out = run_cron(ddb, {"https://a.com/": FAIL_R, "https://b.com/": FAIL_R}, monkeypatch)
    assert out["errors"] == 1 and ddb.health("SITE#b")["failCount"] == 1 and ddb.health("SITE#a") is None


def test_url_change_drops_old_failure_history():
    d = NOW
    h1 = sitehealth.apply_result(None, FAIL_R, "https://old.com/", d, False)
    h2 = sitehealth.apply_result(h1, FAIL_R, "https://new.com/", d + datetime.timedelta(days=1), False)
    assert h2["status"] == "warn" and h2["failCount"] == 1 and h2["checkedUrl"] == "https://new.com/"
    off = {**h1, "status": "offline", "failCount": 2}
    h3 = sitehealth.apply_result(off, FAIL_R, "https://new.com/", d + datetime.timedelta(days=1), False)
    assert h3["status"] == "warn" and h3["failCount"] == 1


@pytest.mark.parametrize("kind", ["abandoned", "suspect"])
def test_in_doubt_check_on_changed_url_keeps_old_checked_url(kind):
    h1 = sitehealth.apply_result(None, OK_R, "https://old.com/", NOW, False)
    later = NOW + datetime.timedelta(days=1)
    if kind == "abandoned":
        h2 = sitehealth.apply_result(h1, cron._abandoned_result({"pk": "SITE#x", "url": "https://new.com/"}),
                                     "https://new.com/", later, False)
    else:
        h2 = sitehealth.apply_result(h1, FAIL_R, "https://new.com/", later, True)
    assert h2["checkedUrl"] == "https://old.com/" and h2["failCount"] == 0
    site = {"pk": "SITE#x", "url": "https://new.com/"}
    assert cron.select_batch([{"pk": "SITE#a", "url": "u"}, site],
                             {"SITE#a": _h("2026-01-01T00:00:00Z", "u"), "SITE#x": h2}, later, 1) == [site]


def test_cron_ddb_client_is_bounded(monkeypatch):
    ddb = FakeDdb()
    monkeypatch.setenv("TABLE_NAME", "t")
    with patch("boto3.client", return_value=ddb) as mk, patch.object(sitehealth, "check_url"):
        cron.handler({}, Ctx())
    cfg = mk.call_args.kwargs["config"]
    assert (cfg.connect_timeout, cfg.read_timeout, cfg.retries) == (3, 5, {"max_attempts": 3})


def test_deferred_writes_stop_before_summary_budget(monkeypatch):
    ddb = FakeDdb()
    results = {}
    for i in range(3):
        ddb.add_site(f"SITE#{i}", f"https://s{i}.com/")
        results[f"https://s{i}.com/"] = FAIL_R
    ctx = Ctx()

    def low_time(res):
        ctx.ms = 10_000  # checks are done; now under WRITE_STOP_MS
        return False

    with patch.object(cron, "is_suspect", low_time):
        out = run_cron(ddb, results, monkeypatch, ctx=ctx)
    assert out["errors"] == 3 and out["checked"] == 0
    assert all(ddb.health(f"SITE#{i}") is None for i in range(3))
    assert sitehealth.get_summary(ddb, "t")["errors"] == 3
