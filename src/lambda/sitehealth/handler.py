"""Daily site health cron (JIN-599): checks a batch of site URLs and records SITE#<id>/HEALTH.

EventBridge `site-health-daily` -> handler(event, context). See docs/site-health.md.
Env: TABLE_NAME, MAX_BATCH (150), MIN_BATCH (25), TARGET_DAYS (7), CONCURRENCY (10),
DRY_RUN=1 (check and log, write nothing).
"""
import datetime
import json
import logging
import math
import os
import sys
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common import sitehealth  # noqa: E402

logger = logging.getLogger()
logger.setLevel(logging.INFO)

CHECK_DEADLINE_S = 25
STOP_MARGIN_MS = 90_000
DUE_SHARE = 0.2
SUSPECT_MIN_FAILURES = 8
SUSPECT_MIN_SHARE = 0.4


def _env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


def batch_size(n, max_batch=150, min_batch=25, target_days=7):
    """min(MAX, max(MIN, ceil(n / TARGET_DAYS))), never more than n."""
    if n <= 0:
        return 0
    return min(n, max_batch, max(min_batch, math.ceil(n / max(1, target_days))))


def select_batch(sites, health_by_id, now, size):
    """Deterministic pick of `size` sites (dicts with "pk" and "url"):
    (a) never checked, or URL changed since the last check (by pk);
    (b) re-check due (nextDue <= now), at most ceil(20% of size), oldest due first;
    (c) everything else by oldest checkedAt, tiebreak pk."""
    if size <= 0:
        return []
    now_s = sitehealth.iso_z(now)
    fresh, due, rest = [], [], []
    for s in sites:
        h = health_by_id.get(s["pk"])
        if h is None or (h.get("checkedUrl") or "") != (s.get("url") or ""):
            fresh.append(s)
        elif h.get("nextDue") and h["nextDue"] <= now_s:
            due.append(s)
        else:
            rest.append(s)
    fresh.sort(key=lambda s: s["pk"])
    due.sort(key=lambda s: (health_by_id[s["pk"]]["nextDue"], s["pk"]))
    cap = math.ceil(size * DUE_SHARE)
    rest.extend(due[cap:])
    rest.sort(key=lambda s: (health_by_id[s["pk"]].get("checkedAt") or "", s["pk"]))
    return (fresh + due[:cap] + rest)[:size]


def is_suspect(results):
    """The checker itself looks broken: many network-level failures in one run."""
    checked = len(results)
    net = sum(1 for _, r in results if r.get("networkFailure"))
    return checked > 0 and net >= SUSPECT_MIN_FAILURES and net >= SUSPECT_MIN_SHARE * checked


def _remaining_ms(context):
    try:
        return context.get_remaining_time_in_millis()
    except Exception:
        return 10 ** 9


def run_checks(batch, context, concurrency):
    """Check every site in batch with a thread pool. Returns (results, stoppedEarly, errors);
    results = [(site, result)]. Stops submitting new checks when < 90 s of Lambda time remain."""
    results, errors, stopped = [], 0, False
    queue = list(batch)
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        inflight = {}
        while queue or inflight:
            while queue and len(inflight) < concurrency:
                if _remaining_ms(context) < STOP_MARGIN_MS:
                    stopped = True
                    queue = []
                    break
                site = queue.pop(0)
                inflight[pool.submit(sitehealth.check_url, site["url"], CHECK_DEADLINE_S)] = site
            if not inflight:
                break
            done, _ = wait(list(inflight), return_when=FIRST_COMPLETED)
            for fut in done:
                site = inflight.pop(fut)
                try:
                    results.append((site, fut.result()))
                except Exception:
                    errors += 1
                    logger.exception("site health check raised for %s", site["pk"])
    return results, stopped, errors


def handler(event, context):
    import boto3

    table = os.environ.get("TABLE_NAME", "")
    dry_run = os.environ.get("DRY_RUN") == "1"
    max_batch = _env_int("MAX_BATCH", 150)
    min_batch = _env_int("MIN_BATCH", 25)
    target_days = _env_int("TARGET_DAYS", 7)
    concurrency = _env_int("CONCURRENCY", 10)

    now = datetime.datetime.now(datetime.timezone.utc)
    summary = {"startedAt": sitehealth.iso_z(now), "checked": 0, "ok": 0, "warn": 0, "offline": 0,
               "batchSize": 0, "totalSites": 0, "suspect": False, "stoppedEarly": False, "errors": 0}
    ddb = boto3.client("dynamodb")
    try:
        sites = sitehealth.load_sites(ddb, table)
        health = sitehealth.load_health(ddb, table)
        size = batch_size(len(sites), max_batch, min_batch, target_days)
        summary["totalSites"], summary["batchSize"] = len(sites), size
        batch = select_batch(sites, health, now, size)
        results, stopped, errors = run_checks(batch, context, concurrency)
        summary["stoppedEarly"], summary["errors"] = stopped, errors
        suspect = is_suspect(results)
        summary["suspect"] = suspect
        if suspect:
            logger.warning("site health run suspect: %d network failures of %d checks",
                           sum(1 for _, r in results if r.get("networkFailure")), len(results))
        for site, result in results:
            new = sitehealth.apply_result(health.get(site["pk"]), result, site["url"], now, suspect)
            logger.info(json.dumps({"site": site["pk"], "url": site["url"], "result": result,
                                    "status": new["status"], "failCount": new["failCount"]}))
            if not dry_run:
                try:
                    if not sitehealth.write_health(ddb, table, site["pk"], new):
                        logger.info("site %s deleted mid-run; health discarded", site["pk"])
                        continue
                except Exception:
                    summary["errors"] += 1
                    logger.exception("site health write failed for %s", site["pk"])
                    continue
            summary["checked"] += 1
            summary[new["status"]] = summary.get(new["status"], 0) + 1
    finally:
        summary["finishedAt"] = sitehealth.iso_z(datetime.datetime.now(datetime.timezone.utc))
        logger.info("site health summary %s", json.dumps(summary))
        if not dry_run:
            sitehealth.write_summary(ddb, table, summary)
    return summary
