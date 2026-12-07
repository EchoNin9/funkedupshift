"""
Access gate for Content Studio: the custom group `Content`, mirroring the
main API's `Expenses` gate (api/handler.py _requireExpensesGroup).

Allowed when EITHER
  - the JWT `cognito:groups` claim contains `admin`, OR
  - the MAIN table holds the membership item PK=USER#{sub},
    SK=MEMBERSHIP#Content written by SOMEONE ELSE: its `addedBy` must be
    present and differ from {sub}. The admin add-member endpoint
    (POST /admin/users/{username}/groups, api/handler.py addUserToGroup)
    sets addedBy to the acting admin/manager's sub; the self-service
    POST /me/groups sets addedBy to the caller's own sub. `Content` is in
    handler.py ADMIN_MANAGED_GROUPS so self-join is refused (403), and this
    check additionally rejects any self-added row written before that fix
    or by any other path.

The membership check is ONE GetItem against the main table. This Lambda's
IAM role may only call dynamodb:GetItem on that table, and only for keys
whose partition starts with USER# (dynamodb:LeadingKeys condition, see
infra/content.tf) -- it can't Query/Scan/write anything there.

Fails CLOSED: any error (missing table name, throttling, AccessDenied,
malformed response) is treated as "not a member".
"""
import json
import logging
import os

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

CONTENT_GROUP = "Content"
MAIN_TABLE = os.environ.get("MAIN_TABLE", "")

_ddbClient = None


def _client():
    global _ddbClient
    if _ddbClient is None:
        import boto3
        _ddbClient = boto3.client("dynamodb")
    return _ddbClient


def getClaims(event):
    return (event or {}).get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims") or {}


def parseGroups(rawGroups):
    """cognito:groups arrives as a list, a JSON-array string, or Cognito's
    `[admin manager]` (space separated) stringification. Copied from
    lipsync/routes.py::_parseGroups (package isolation: this Lambda's zip
    excludes lipsync/ and social/, see infra/content.tf)."""
    if isinstance(rawGroups, list):
        return [str(g) for g in rawGroups]
    if not isinstance(rawGroups, str) or not rawGroups.strip():
        return []

    raw = rawGroups.strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(g) for g in parsed]
        return [str(parsed)]
    except (ValueError, TypeError):
        pass

    stripped = raw.strip("[]")
    if not stripped:
        return []
    parts = stripped.split(",") if "," in stripped else stripped.split()
    return [p.strip().strip("\"'") for p in parts if p.strip().strip("\"'")]


def isAdmin(claims):
    return "admin" in parseGroups((claims or {}).get("cognito:groups"))


def isContentMember(sub):
    """Single GetItem on the main table; False on ANY failure. A row the
    member added themselves (addedBy missing or == sub) does not count."""
    if not sub or not MAIN_TABLE:
        return False
    try:
        resp = _client().get_item(
            TableName=MAIN_TABLE,
            Key={"PK": {"S": f"USER#{sub}"}, "SK": {"S": f"MEMBERSHIP#{CONTENT_GROUP}"}},
        )
        item = resp.get("Item") or {}
        if not item:
            return False
        addedBy = str((item.get("addedBy") or {}).get("S") or "").strip()
        if not addedBy or addedBy == sub:
            logger.info("content membership row for a user is self-added or has no addedBy; denying")
            return False
        return True
    except Exception as e:  # fail closed
        logger.warning("content membership check failed (%s); denying", type(e).__name__)
        return False


def canAccess(claims):
    """(allowed, isAdmin) for these JWT claims."""
    admin = isAdmin(claims)
    if admin:
        return True, True
    return isContentMember((claims or {}).get("sub")), False
