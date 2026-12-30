"""Superadmin site health routes (JIN-599). Dispatched from api/handler.py.

GET  /admin/site-health        -> {"summary", "lastRun", "sites": [row, ...]}
POST /admin/site-health/check  -> body {"siteId"}; checks now (single attempt), returns {"site": row}

Health status is admin-only: public site responses expose only METADATA.healthCheckedAt.
"""
import datetime
import json
import logging
import os

from common import sitehealth
from common.response import jsonResponse

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

RECHECK_DEADLINE_S = 15  # hard wall-clock bound (see check_url); API Gateway's integration timeout is 30 s
_ORDER = {"offline": 0, "warn": 1, None: 2, "ok": 3}


def _table():
    return os.environ.get("TABLE_NAME", "")


def _client():
    import boto3
    return boto3.client("dynamodb", region_name=os.environ.get("AWS_REGION", "us-east-1"))


def _row(site, health):
    h = health or {}
    url_changed = bool(health) and (h.get("checkedUrl") or "") != (site.get("url") or "")
    return {
        "id": site["pk"],
        "title": site.get("title") or "",
        "url": site.get("url") or "",
        "status": h.get("status"),
        "reason": h.get("reason"),
        "httpStatus": h.get("httpStatus"),
        "finalUrl": h.get("finalUrl"),
        "latencyMs": h.get("latencyMs"),
        "checkedAt": h.get("checkedAt"),
        "changedAt": h.get("changedAt"),
        "failCount": h.get("failCount", 0) if health else 0,
        "urlChanged": url_changed,
    }


def _requireSuperAdmin(event):
    from api.handler import _requireSuperAdmin as req  # lazy: api.handler imports this module lazily
    return req(event)


def getSiteHealth(event):
    _, err = _requireSuperAdmin(event)
    if err:
        return err
    table = _table()
    if not table:
        return jsonResponse({"error": "TABLE_NAME not set"}, 500)
    try:
        ddb = _client()
        sites = sitehealth.load_sites(ddb, table)
        health = sitehealth.load_health(ddb, table)  # orphans (no SITE) are simply never joined
        rows = [_row(s, health.get(s["pk"])) for s in sites]
        summary = {"ok": 0, "warn": 0, "offline": 0, "unchecked": 0, "total": len(rows)}
        for r in rows:
            if r["status"] is None or r["urlChanged"]:
                summary["unchecked"] += 1
            elif r["status"] in summary:
                summary[r["status"]] += 1
        rows.sort(key=lambda r: (_ORDER.get(None if r["urlChanged"] else r["status"], 2),
                                 r["title"].lower(), r["id"]))
        return jsonResponse({"summary": summary, "lastRun": sitehealth.get_summary(ddb, table), "sites": rows})
    except Exception as e:
        logger.exception("getSiteHealth error")
        return jsonResponse({"error": str(e)}, 500)


def postSiteHealthCheck(event):
    _, err = _requireSuperAdmin(event)
    if err:
        return err
    table = _table()
    if not table:
        return jsonResponse({"error": "TABLE_NAME not set"}, 500)
    try:
        body = json.loads(event.get("body") or "{}")
    except (TypeError, ValueError):
        body = {}
    site_id = str((body or {}).get("siteId") or "").strip() if isinstance(body, dict) else ""
    if not site_id:
        return jsonResponse({"error": "siteId is required"}, 400)
    pk = site_id if site_id.startswith("SITE#") else "SITE#" + site_id
    try:
        ddb = _client()
        resp = ddb.get_item(TableName=table, Key={"PK": {"S": pk}, "SK": {"S": "METADATA"}},
                            ProjectionExpression="#pk, #url, #title",
                            ExpressionAttributeNames={"#pk": "PK", "#url": "url", "#title": "title"})
        if not resp.get("Item"):
            return jsonResponse({"error": "Site not found"}, 404)
        meta = sitehealth.from_ddb(resp["Item"])
        site = {"pk": pk, "url": meta.get("url") or "", "title": meta.get("title") or ""}
        prev = sitehealth.get_health(ddb, table, pk)
        result = sitehealth.check_url(site["url"], RECHECK_DEADLINE_S, allow_retry=False)
        now = datetime.datetime.now(datetime.timezone.utc)
        new = sitehealth.apply_result(prev, result, site["url"], now, False)
        if not sitehealth.write_health(ddb, table, pk, new):
            return jsonResponse({"error": "Site not found"}, 404)
        return jsonResponse({"site": _row(site, new)})
    except Exception as e:
        logger.exception("postSiteHealthCheck error")
        return jsonResponse({"error": str(e)}, 500)
