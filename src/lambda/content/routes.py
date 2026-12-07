"""
API Gateway HTTP API (payload 2.0) dispatch for the Content Studio module.
This module's `handler` IS the Lambda entrypoint (infra/content.tf,
handler = "content.routes.handler"), same shape as lipsync/routes.py.

Security model
--------------
- Every route needs a JWT (aws_apigatewayv2_authorizer.cognito) AND the
  `Content` access gate (content/access.py: Cognito `admin` OR the custom
  group membership item in the main table). The one exception is
  GET /content/me, which only reports the caller's OWN access
  ({canAccess, isAdmin}) and therefore answers 200 even when access is
  false -- that is how a client learns it is not allowed in.
- Owner is ALWAYS the JWT `sub`. Any ownerSub in a body is ignored; an
  ownerSub / all=true query parameter is honoured for admins only and
  silently ignored for everyone else (they get their own data).
- Another owner's item answers 404, never 403, so ids can't be probed.
- Access tokens are write-only (PUT .../token -> SSM SecureString). No route
  ever returns a token or token-derived value other than `hasToken`, and no
  log line ever contains one.

NOTE: every literal `method == ... and path == ...` dispatch below must have
a matching aws_apigatewayv2_route in infra/content.tf --
tests/test_route_coverage.py enforces it. The {accountId}/{ideaId}/{draftId}
routes are dispatched by path-splitting (same convention as lipsync) and
also have gateway routes in content.tf.
"""
import json
import logging
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from common.response import jsonResponse
except ImportError:  # pragma: no cover - mirrors lipsync/routes.py fallback
    def jsonResponse(body, statusCode=200):
        return {
            "statusCode": statusCode,
            "headers": {"Content-Type": "application/json", "Access-Control-Allow-Origin": "*"},
            "body": json.dumps(body) if not isinstance(body, str) else body,
        }

from botocore.exceptions import ClientError

from content import access, models, secrets, storage
from content import idea_routes, machine  # JIN-12: ideas/media/generate/tokens + machine API

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Matched with fullmatch(): `$` would also accept a trailing newline.
_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_IG_USER_ID_RE = re.compile(r"\d{1,32}")

# Per-owner cap on IGAccounts (manual + imported). Enforced on create and on
# admin import (excess imports are skipped with a reason).
MAX_ACCOUNTS_PER_OWNER = 25

# Whitelist of IGAccount fields a response may contain. Anything else on the
# item (PK/SK/entityType, or any future internal field) is dropped.
ACCOUNT_PUBLIC_FIELDS = (
    "accountId", "ownerSub", "handle", "igUserId", "displayName", "styleProfile", "schedule",
    "autoPublish", "driveFolderId", "source", "socialAccountRef", "createdAt", "updatedAt",
)
_INTERNAL_FIELDS = ("PK", "SK", "entityType")


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _newId():
    return str(uuid.uuid4())


def _qs(event):
    return event.get("queryStringParameters") or {}


def _truthy(v):
    return str(v or "").strip().lower() in ("1", "true", "yes")


def _jsonBody(event):
    """{} for empty, dict for a JSON object, None for anything invalid."""
    body = event.get("body")
    if not body:
        return {}
    if event.get("isBase64Encoded"):
        import base64
        try:
            body = base64.b64decode(body).decode("utf-8")
        except Exception:
            return None
    if isinstance(body, str):
        try:
            parsed = json.loads(body)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return body if isinstance(body, dict) else None


def _notFound():
    return jsonResponse({"error": "not found"}, 404)


def _badRequest(errors):
    return jsonResponse({"errors": list(errors)}, 400)


# --- scoping ---------------------------------------------------------------------


class _Ctx:
    def __init__(self, sub, admin):
        self.sub = sub
        self.admin = admin


def _listOwner(event, ctx):
    """Owner whose partition a list reads. Admins may pass ?ownerSub=;
    everyone else always reads their own."""
    if ctx.admin:
        target = str(_qs(event).get("ownerSub") or "").strip()
        if target:
            return target
    return ctx.sub


def _wantsAll(event, ctx):
    return ctx.admin and _truthy(_qs(event).get("all"))


def _findOwned(event, ctx, sk):
    """The item at `sk` if the caller may see it, else None.

    Non-admins: a GetItem on their OWN partition only (ownerSub ignored).
    Admins: ?ownerSub= partition if given, else their own, else the byId GSI.
    """
    if not ctx.admin:
        return storage.getItem(ctx.sub, sk)
    target = str(_qs(event).get("ownerSub") or "").strip()
    if target:
        return storage.getItem(target, sk)
    return storage.getItem(ctx.sub, sk) or storage.getById(sk)


def _resolveAccount(event, ctx, accountId):
    if not accountId or not _ID_RE.fullmatch(accountId):
        return None
    item = _findOwned(event, ctx, storage.accountSk(accountId))
    if not item or item.get("entityType") != storage.ENTITY_ACCOUNT:
        return None
    return item


_LOOKUP = object()


def _publicAccount(item, hasToken=_LOOKUP):
    """Whitelisted account fields plus hasToken: True / False, or None
    (JSON null) when the SSM existence check failed -- "unknown", never a
    false "no token"."""
    out = {k: item[k] for k in ACCOUNT_PUBLIC_FIELDS if k in item}
    if hasToken is _LOOKUP:
        hasToken = secrets.hasAccessToken(item["ownerSub"], item["accountId"])
    out["hasToken"] = None if hasToken is None else bool(hasToken)
    return out


def _publicAccounts(items):
    """_publicAccount for a list, with ONE batched token check
    (GetParameters, 10 names per call) instead of one call per account."""
    tokens = secrets.hasAccessTokens([(a["ownerSub"], a["accountId"]) for a in items])
    return [_publicAccount(a, tokens.get((a["ownerSub"], a["accountId"]))) for a in items]


def _publicItem(item):
    return {k: v for k, v in item.items() if k not in _INTERNAL_FIELDS}


def _handleTaken(ownerSub, handle, exceptAccountId=None, accounts=None):
    """`accounts`: the owner's already-loaded accounts, to skip the Query."""
    if accounts is None:
        accounts = storage.queryOwner(ownerSub, "ACCOUNT#")
    for acc in accounts:
        if acc.get("handle") == handle and acc.get("accountId") != exceptAccountId:
            return True
    return False


# --- /content/me -----------------------------------------------------------------


def getMe(allowed, admin):
    return jsonResponse({"canAccess": bool(allowed), "isAdmin": bool(admin)})


# --- accounts --------------------------------------------------------------------


def listAccounts(event, ctx):
    if _wantsAll(event, ctx):
        items = storage.queryEntity(storage.ENTITY_ACCOUNT)
    else:
        items = storage.queryOwner(_listOwner(event, ctx), "ACCOUNT#")
        items.sort(key=lambda a: a.get("createdAt", ""))
    return jsonResponse({"accounts": _publicAccounts(items)})


def createAccount(event, ctx):
    body = _jsonBody(event)
    if body is None:
        return _badRequest(["body must be a JSON object."])
    try:
        fields = models.validateAccountInput(body, partial=False)
    except models.ValidationError as e:
        return _badRequest(e.errors)

    owned = storage.queryOwner(ctx.sub, "ACCOUNT#")
    if len(owned) >= MAX_ACCOUNTS_PER_OWNER:
        return jsonResponse({
            "error": (
                f"you already have {len(owned)} accounts; the limit is {MAX_ACCOUNTS_PER_OWNER}. "
                "Delete one before adding another."
            ),
            "limit": MAX_ACCOUNTS_PER_OWNER,
        }, 409)
    if _handleTaken(ctx.sub, fields["handle"], accounts=owned):
        return jsonResponse({"error": f"you already have an account for @{fields['handle']}"}, 409)

    now = _now()
    accountId = _newId()
    item = {
        "PK": storage.ownerPk(ctx.sub),
        "SK": storage.accountSk(accountId),
        "entityType": storage.ENTITY_ACCOUNT,
        "accountId": accountId,
        "ownerSub": ctx.sub,
        "styleProfile": {"notes": "", "referencePostUrls": []},
        "schedule": models.defaultSchedule(),
        "autoPublish": False,
        "source": models.SOURCE_MANUAL,
        "createdAt": now,
        "updatedAt": now,
    }
    item.update({k: v for k, v in fields.items() if v is not None})
    storage.putItem(item, mustNotExist=True)
    return jsonResponse({"account": _publicAccount(item, hasToken=False)}, 201)


def getAccount(event, ctx, accountId):
    item = _resolveAccount(event, ctx, accountId)
    if not item:
        return _notFound()
    return jsonResponse({"account": _publicAccount(item)})


def updateAccount(event, ctx, accountId):
    item = _resolveAccount(event, ctx, accountId)
    if not item:
        return _notFound()
    body = _jsonBody(event)
    if body is None:
        return _badRequest(["body must be a JSON object."])
    try:
        fields = models.validateAccountInput(body, partial=True)
    except models.ValidationError as e:
        return _badRequest(e.errors)

    newHandle = fields.get("handle")
    if newHandle and newHandle != item.get("handle") and _handleTaken(item["ownerSub"], newHandle, accountId):
        return jsonResponse({"error": f"this owner already has an account for @{newHandle}"}, 409)

    for k, v in fields.items():
        if v is None:
            item.pop(k, None)
        else:
            item[k] = v
    item["updatedAt"] = _now()
    try:
        storage.putItem(item, mustExist=True)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return _notFound()
        raise
    return jsonResponse({"account": _publicAccount(item)})


def _childrenOf(ownerSub, accountId):
    ideas = storage.queryOwner(ownerSub, "IDEA#", accountId=accountId)
    drafts = storage.queryOwner(ownerSub, "DRAFT#", accountId=accountId)
    return ideas, drafts


def deleteAccount(event, ctx, accountId):
    item = _resolveAccount(event, ctx, accountId)
    if not item:
        return _notFound()
    owner = item["ownerSub"]
    ideas, drafts = _childrenOf(owner, accountId)
    pendingIdeas = sum(1 for i in ideas if models.isPending(i.get("status")))
    pendingDrafts = sum(1 for d in drafts if models.isPending(d.get("status")))
    pending = pendingIdeas + pendingDrafts
    if pending and not _truthy(_qs(event).get("force")):
        return jsonResponse({
            "error": (
                f"account has {pending} idea(s)/draft(s) still in progress; "
                "retry with ?force=true to delete the account and all of its ideas and drafts"
            ),
            "pendingCount": pending,
            "pendingIdeas": pendingIdeas,
            "pendingDrafts": pendingDrafts,
        }, 409)

    # Children first, then the token, then the account itself: a failure
    # part-way leaves the account visible so the delete can simply be retried.
    for child in ideas + drafts:
        storage.deleteItem(owner, child["SK"])
    secrets.deleteAccessToken(owner, accountId)
    storage.deleteItem(owner, item["SK"])
    return jsonResponse({
        "deleted": True,
        "accountId": accountId,
        "deletedIdeas": len(ideas),
        "deletedDrafts": len(drafts),
    })


def setAccountToken(event, ctx, accountId):
    item = _resolveAccount(event, ctx, accountId)
    if not item:
        return _notFound()
    body = _jsonBody(event)
    if body is None:
        return _badRequest(["body must be a JSON object."])
    try:
        token = models.validateAccessToken(body)
    except models.ValidationError as e:
        return _badRequest(e.errors)
    try:
        secrets.putAccessToken(item["ownerSub"], accountId, token)
    except Exception as e:
        # Deliberately log only the exception TYPE / AWS error code: some
        # botocore/SSM error messages echo request parameters.
        code = e.response.get("Error", {}).get("Code", "") if isinstance(e, ClientError) else ""
        logger.error("content set-token failed for account %s: %s %s", accountId, type(e).__name__, code)
        return jsonResponse({"error": "could not store the access token"}, 502)
    return jsonResponse({"hasToken": True})


# --- admin import ----------------------------------------------------------------


def importSocial(event, ctx):
    """Upsert one IGAccount (owned by the calling admin) per social-module
    Instagram account, keyed on socialAccountRef so re-running never
    duplicates. Only String params are read; tokens are never copied.

    Skipped (reported in `skipped` with a reason, nothing written):
      - no valid Instagram handle;
      - the admin already has a different account (e.g. a manual one) with
        the same handle -- never two accounts for one handle per owner;
      - creating it would exceed MAX_ACCOUNTS_PER_OWNER.
    Updates of an already-imported account are written with
    attribute_exists(PK), so an account deleted concurrently stays deleted
    (reported as skipped)."""
    social = secrets.listSocialInstagramAccounts()
    owned = storage.queryOwner(ctx.sub, "ACCOUNT#")
    existing = {a.get("socialAccountRef"): a for a in owned if a.get("socialAccountRef")}
    created, updated, skipped = [], [], []
    now = _now()
    for s in social:
        ref = f"{secrets.SOCIAL_INSTAGRAM_PREFIX}/{s['socialAccountId']}"
        handle = models.normalizeHandle(s.get("handle") or s["socialAccountId"])
        if handle is None:
            skipped.append({"socialAccountRef": ref, "reason": "no valid Instagram handle"})
            continue
        igUserId = s.get("igUserId") or ""
        igUserId = igUserId if _IG_USER_ID_RE.fullmatch(igUserId) else None

        item = existing.get(ref)
        if item:
            changed = False
            if item.get("handle") != handle:
                if _handleTaken(ctx.sub, handle, exceptAccountId=item["accountId"], accounts=owned):
                    skipped.append({
                        "socialAccountRef": ref,
                        "accountId": item["accountId"],
                        "reason": f"you already have another account for @{handle}",
                    })
                    continue
                item["handle"] = handle
                changed = True
            if igUserId and item.get("igUserId") != igUserId:
                item["igUserId"] = igUserId
                changed = True
            if changed:
                item["updatedAt"] = now
                try:
                    storage.putItem(item, mustExist=True)
                except ClientError as e:
                    if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                        raise
                    skipped.append({
                        "socialAccountRef": ref,
                        "accountId": item["accountId"],
                        "reason": "account was deleted while importing",
                    })
                    continue
                updated.append(item["accountId"])
            continue

        if _handleTaken(ctx.sub, handle, accounts=owned):
            skipped.append({"socialAccountRef": ref, "reason": f"you already have an account for @{handle}"})
            continue
        if len(owned) >= MAX_ACCOUNTS_PER_OWNER:
            skipped.append({
                "socialAccountRef": ref,
                "reason": f"account limit reached ({MAX_ACCOUNTS_PER_OWNER} per owner)",
            })
            continue

        accountId = _newId()
        item = {
            "PK": storage.ownerPk(ctx.sub),
            "SK": storage.accountSk(accountId),
            "entityType": storage.ENTITY_ACCOUNT,
            "accountId": accountId,
            "ownerSub": ctx.sub,
            "handle": handle,
            "styleProfile": {"notes": "", "referencePostUrls": []},
            "schedule": models.defaultSchedule(),
            "autoPublish": False,
            "source": models.SOURCE_SOCIAL_IMPORT,
            "socialAccountRef": ref,
            "createdAt": now,
            "updatedAt": now,
        }
        if igUserId:
            item["igUserId"] = igUserId
        storage.putItem(item, mustNotExist=True)
        existing[ref] = item
        owned.append(item)
        created.append(accountId)
    return jsonResponse({"created": created, "updated": updated, "skipped": skipped})


# --- ideas / drafts --------------------------------------------------------------


def _listChildren(event, ctx, entityType, skPrefix, key):
    accountId = str(_qs(event).get("accountId") or "").strip() or None
    if _wantsAll(event, ctx):
        items = storage.queryEntity(entityType, accountId=accountId)
    else:
        items = storage.queryOwner(_listOwner(event, ctx), skPrefix, accountId=accountId)
        items.sort(key=lambda i: i.get("createdAt", ""), reverse=True)
    return jsonResponse({key: [_publicItem(i) for i in items]})


def _getChild(event, ctx, entityType, sk, itemId, key):
    if not itemId or not _ID_RE.fullmatch(itemId):
        return _notFound()
    item = _findOwned(event, ctx, sk)
    if not item or item.get("entityType") != entityType:
        return _notFound()
    return jsonResponse({key: _publicItem(item)})


# --- dispatch --------------------------------------------------------------------


def route(event):
    path = event.get("rawPath", "") or event.get("requestContext", {}).get("http", {}).get("path", "")
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")

    # JIN-12: /content/machine/* is the machine-client API. Its gateway
    # routes are authorization NONE; content/machine.py authenticates every
    # call with a per-user API token (scope + Content gate re-check) and
    # never looks at JWT claims.
    if path.startswith("/content/machine/"):
        return machine.route(event)

    claims = access.getClaims(event)
    sub = str(claims.get("sub") or "").strip()
    if not sub:
        return jsonResponse({"error": "unauthorized"}, 401)

    allowed, admin = access.canAccess(claims)

    if method == "GET" and path == "/content/me":
        return getMe(allowed, admin)

    if not allowed:
        return jsonResponse({"error": "Forbidden: Content group membership required"}, 403)
    ctx = _Ctx(sub, admin)

    # Admin-only surface, checked before dispatch so a new /content/admin/*
    # route can't be added without inheriting the check.
    if path.startswith("/content/admin/") and not admin:
        return jsonResponse({"error": "forbidden"}, 403)

    if method == "GET" and path == "/content/accounts":
        return listAccounts(event, ctx)
    if method == "POST" and path == "/content/accounts":
        return createAccount(event, ctx)
    if method == "POST" and path == "/content/admin/import-social":
        return importSocial(event, ctx)
    if method == "GET" and path == "/content/ideas":
        return _listChildren(event, ctx, storage.ENTITY_IDEA, "IDEA#", "ideas")
    if method == "GET" and path == "/content/drafts":
        return _listChildren(event, ctx, storage.ENTITY_DRAFT, "DRAFT#", "drafts")

    # JIN-12 owner routes (content/idea_routes.py)
    if method == "POST" and path == "/content/ideas":
        return idea_routes.createIdea(event, ctx)
    if method == "GET" and path == "/content/tokens":
        return idea_routes.listTokens(event, ctx)
    if method == "POST" and path == "/content/tokens":
        return idea_routes.createToken(event, ctx)
    if method == "GET" and path == "/content/integrations":
        return idea_routes.integrationStatus(event, ctx)
    if method == "GET" and path == "/content/music":
        return idea_routes.listMusic(event, ctx)
    if method == "POST" and path == "/content/music/upload-url":
        return idea_routes.musicUploadUrl(event, ctx)

    pathParams = event.get("pathParameters") or {}
    parts = [p for p in path.split("/") if p]

    # /content/accounts/{accountId}
    if len(parts) == 3 and parts[0] == "content" and parts[1] == "accounts":
        accountId = pathParams.get("accountId") or parts[2]
        if method == "GET":
            return getAccount(event, ctx, accountId)
        if method == "PUT":
            return updateAccount(event, ctx, accountId)
        if method == "DELETE":
            return deleteAccount(event, ctx, accountId)

    # /content/accounts/{accountId}/token
    if len(parts) == 4 and parts[0] == "content" and parts[1] == "accounts" and parts[3] == "token":
        accountId = pathParams.get("accountId") or parts[2]
        if method == "PUT":
            return setAccountToken(event, ctx, accountId)

    # /content/ideas/{ideaId}
    if len(parts) == 3 and parts[0] == "content" and parts[1] == "ideas" and method == "GET":
        ideaId = pathParams.get("ideaId") or parts[2]
        return _getChild(event, ctx, storage.ENTITY_IDEA, storage.ideaSk(ideaId), ideaId, "idea")

    # /content/drafts/{draftId}
    if len(parts) == 3 and parts[0] == "content" and parts[1] == "drafts" and method == "GET":
        draftId = pathParams.get("draftId") or parts[2]
        return _getChild(event, ctx, storage.ENTITY_DRAFT, storage.draftSk(draftId), draftId, "draft")

    # JIN-12 parameterised owner routes (ideas/{id}/..., tokens/{id}, music/{id})
    resp = idea_routes.dispatch(method, path, parts, event, ctx)
    if resp is not None:
        return resp

    return _notFound()


def handler(event, context):
    method = event.get("requestContext", {}).get("http", {}).get("method", "")
    path = event.get("rawPath", "")
    try:
        return route(event)
    except Exception:
        # Never log the event (a PUT .../token body carries a token). The
        # traceback is safe: the only call that receives the token value
        # (secrets.putAccessToken) has its own catch in setAccountToken that
        # logs the exception type only, so it never propagates here.
        logger.exception("content %s %s failed", method, path)
        return jsonResponse({"error": "internal error"}, 500)
