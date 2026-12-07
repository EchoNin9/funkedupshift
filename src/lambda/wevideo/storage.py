"""
DynamoDB access for the WeVideo module (table fus-wevideo, infra/wevideo.tf).

Everything a user owns lives in their own partition, so ownership is enforced
by construction -- a lookup with another user's id simply finds nothing:

    PK = USER#<sub>   SK = WEVIDEO_USER                 -> {wevideoUserId}
    PK = USER#<sub>   SK = PROJECT#<projectId>          -> project
    PK = USER#<sub>   SK = MEDIA#<mediaId>              -> media
    PK = USER#<sub>   SK = RENDER#<projectId>#<jobId>   -> render

Uses the boto3 resource Table API. Every write goes through _clean(), which
turns floats into Decimal (boto3 rejects floats -- see CLAUDE.md gotcha) and
drops None values.
"""
import os
from datetime import datetime, timezone
from decimal import Decimal

from botocore.exceptions import ClientError

WEVIDEO_TABLE = os.environ.get("WEVIDEO_TABLE", "")

_dynamodb = None
_table = None


class AlreadyExistsError(Exception):
    pass


class ConditionFailedError(Exception):
    pass


def _resource():
    global _dynamodb
    if _dynamodb is None:
        import boto3
        _dynamodb = boto3.resource("dynamodb")
    return _dynamodb


def _tbl():
    """Cached Table; a function so tests can patch it with a fake."""
    global _table
    if _table is None:
        _table = _resource().Table(WEVIDEO_TABLE)
    return _table


def nowIso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _clean(v):
    if isinstance(v, float):
        return Decimal(str(v))
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items() if x is not None}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    return v


def _plain(v):
    """Decimal -> int/float for API responses and internal math."""
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_plain(x) for x in v]
    return v


def _pk(sub):
    if not sub:
        raise ValueError("sub is required")
    return f"USER#{sub}"


def _isConditionFailure(e):
    return e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _get(sub, sk):
    resp = _tbl().get_item(Key={"PK": _pk(sub), "SK": sk})
    item = resp.get("Item")
    return _plain(item) if item else None


def _put(item, condition=None, values=None):
    kwargs = {"Item": _clean(item)}
    if condition:
        kwargs["ConditionExpression"] = condition
    if values:
        kwargs["ExpressionAttributeValues"] = _clean(values)
    try:
        _tbl().put_item(**kwargs)
    except ClientError as e:
        if _isConditionFailure(e):
            raise ConditionFailedError() from e
        raise


def _query(sub, prefix):
    items, start = [], None
    while True:
        kwargs = {
            "KeyConditionExpression": "PK = :pk AND begins_with(SK, :sk)",
            "ExpressionAttributeValues": {":pk": _pk(sub), ":sk": prefix},
        }
        if start:
            kwargs["ExclusiveStartKey"] = start
        resp = _tbl().query(**kwargs)
        items.extend(_plain(i) for i in resp.get("Items", []))
        start = resp.get("LastEvaluatedKey")
        if not start:
            return items


def _delete(sub, sk):
    _tbl().delete_item(Key={"PK": _pk(sub), "SK": sk})


def _strip(item):
    return {k: v for k, v in (item or {}).items() if k not in ("PK", "SK")}


# --- WeVideo user mapping -----------------------------------------------------


def getWeVideoUserId(sub):
    item = _get(sub, "WEVIDEO_USER")
    return str(item["wevideoUserId"]) if item and item.get("wevideoUserId") else None


def putWeVideoUserIdIfAbsent(sub, wevideoUserId, email):
    """Conditional create. Returns the id that is now stored (ours, or the one
    a concurrent request stored first)."""
    try:
        _put({"PK": _pk(sub), "SK": "WEVIDEO_USER", "wevideoUserId": str(wevideoUserId),
              "email": email, "createdAt": nowIso()},
             condition="attribute_not_exists(PK)")
        return str(wevideoUserId)
    except ConditionFailedError:
        existing = getWeVideoUserId(sub)
        return existing or str(wevideoUserId)


# --- projects -----------------------------------------------------------------


def createProject(sub, project):
    item = {"PK": _pk(sub), "SK": f"PROJECT#{project['projectId']}", **project}
    try:
        _put(item, condition="attribute_not_exists(PK)")
    except ConditionFailedError as e:
        raise AlreadyExistsError() from e
    return _strip(item)


def getProject(sub, projectId):
    return _strip(_get(sub, f"PROJECT#{projectId}")) or None


def putProject(sub, project):
    item = {"PK": _pk(sub), "SK": f"PROJECT#{project['projectId']}", **project}
    _put(item, condition="attribute_exists(PK)")
    return _strip(item)


def listProjects(sub):
    return [_strip(i) for i in _query(sub, "PROJECT#")]


def deleteProject(sub, projectId):
    _delete(sub, f"PROJECT#{projectId}")
    for r in listRenders(sub, projectId):
        _delete(sub, f"RENDER#{projectId}#{r['jobId']}")


# --- media --------------------------------------------------------------------


def createMedia(sub, media):
    item = {"PK": _pk(sub), "SK": f"MEDIA#{media['mediaId']}", **media}
    _put(item, condition="attribute_not_exists(PK)")
    return _strip(item)


def getMedia(sub, mediaId):
    return _strip(_get(sub, f"MEDIA#{mediaId}")) or None


def putMedia(sub, media):
    item = {"PK": _pk(sub), "SK": f"MEDIA#{media['mediaId']}", **media}
    _put(item)
    return _strip(item)


def listMedia(sub):
    return [_strip(i) for i in _query(sub, "MEDIA#")]


def deleteMedia(sub, mediaId):
    _delete(sub, f"MEDIA#{mediaId}")


# --- renders ------------------------------------------------------------------


def createRender(sub, render):
    item = {"PK": _pk(sub), "SK": f"RENDER#{render['projectId']}#{render['jobId']}", **render}
    _put(item)
    return _strip(item)


def getRender(sub, projectId, jobId):
    return _strip(_get(sub, f"RENDER#{projectId}#{jobId}")) or None


def putRender(sub, render):
    item = {"PK": _pk(sub), "SK": f"RENDER#{render['projectId']}#{render['jobId']}", **render}
    _put(item)
    return _strip(item)


def claimRenderCopy(sub, render, now, staleBefore):
    """Atomically mark a render as 'copy in progress' so two concurrent polls
    don't both download the MP4. Succeeds if nobody holds the claim, or the
    existing claim is older than staleBefore (a crashed copier). Returns the
    claimed render dict, or None if someone else holds a fresh claim."""
    claimed = {**render, "copyStartedAt": now}
    item = {"PK": _pk(sub), "SK": f"RENDER#{render['projectId']}#{render['jobId']}", **claimed}
    try:
        _put(item, condition="attribute_not_exists(copyStartedAt) OR copyStartedAt < :stale",
             values={":stale": staleBefore})
    except ConditionFailedError:
        return None
    return claimed


def listRenders(sub, projectId):
    return [_strip(i) for i in _query(sub, f"RENDER#{projectId}#")]
