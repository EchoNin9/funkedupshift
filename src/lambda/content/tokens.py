"""
Per-user machine API tokens for Content Studio (JIN-12).

Machine clients (the JIN-17 script-writing routine, the JIN-16 sonovid
browser worker) call /content/machine/* with

    Authorization: Bearer fus_ct_<43 url-safe base64 chars>    (32 random bytes)

Why per-user tokens and not Cognito client credentials: a client-credentials
access token carries no user `sub`, so scoping it to one owner's data would
need a separate mapping anyway. A token here IS that mapping.

Storage (fus-content table):

    PK=OWNER#{sub}               SK=APITOKEN#{tokenId}   the token record:
        tokenId, name, scopes, tokenHash, createdAt, lastUsedAt, revoked
    PK=APITOKENHASH#{sha256hex}  SK=LOOKUP               hash -> {ownerSub, tokenId}
    PK=OWNER#{sub}               SK=APITOKENCOUNT        activeTokens (the cap)

The MAX_ACTIVE_TOKENS cap is atomic: create() increments the per-owner
counter (conditional on it being below the cap) in the SAME transaction as
the two token puts, and revoke() decrements it in the same transaction that
flips `revoked`, so parallel creates can't exceed the cap.

Only the SHA-256 of the token is stored; the plaintext is returned ONCE by
create() and never logged. Authentication hashes the presented token and
does a keyed GetItem on the hash (no scan, no per-token string compare),
then compares hashes with hmac.compare_digest. The owner's record is the
source of truth: a revoked or deleted record fails even if a lookup item
lingers.

Every machine call ALSO re-checks that the owner may still use Content
Studio (ownerStillAllowed): the Cognito user must exist, be enabled and
still have this sub, and must be either in the `Content` group (the same
access.isContentMember check the JWT routes use) or in the Cognito `admin`
group. Removing someone from Content (or disabling them) kills their tokens
on the next call.
"""
import base64
import hashlib
import hmac
import logging
import os
import random
import re
import secrets as pysecrets
import time
import uuid
from datetime import datetime, timezone

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

from content import access, storage

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

TOKEN_PREFIX = "fus_ct_"
TOKEN_BYTES = 32
_TOKEN_RE = re.compile(r"fus_ct_[A-Za-z0-9_-]{43}")

SCOPE_IDEAS_READ = "ideas:read"
SCOPE_SCRIPTS_WRITE = "scripts:write"
SCOPE_MEDIA_WRITE = "media:write"
SCOPES = (SCOPE_IDEAS_READ, SCOPE_SCRIPTS_WRITE, SCOPE_MEDIA_WRITE)

MAX_ACTIVE_TOKENS = 5
MAX_NAME = 60

# Parallel transactions on the same counter item can be cancelled with
# TransactionConflict (botocore doesn't retry a cancelled transaction).
TX_ATTEMPTS = 3
TX_BACKOFF_S = 0.05

COGNITO_USER_POOL_ID = os.environ.get("COGNITO_USER_POOL_ID", "")

_cognito = None


def _cognitoClient():
    global _cognito
    if _cognito is None:
        import boto3
        _cognito = boto3.client("cognito-idp")
    return _cognito


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hashToken(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def newToken():
    raw = base64.urlsafe_b64encode(pysecrets.token_bytes(TOKEN_BYTES)).decode("ascii").rstrip("=")
    return TOKEN_PREFIX + raw


def publicToken(item):
    """Never includes the hash (or, obviously, the token)."""
    return {
        "tokenId": item.get("tokenId"),
        "name": item.get("name", ""),
        "scopes": list(item.get("scopes") or []),
        "createdAt": item.get("createdAt", ""),
        "lastUsedAt": item.get("lastUsedAt"),
        "revoked": bool(item.get("revoked")),
        "revokedAt": item.get("revokedAt"),
        "prefix": item.get("displayPrefix", TOKEN_PREFIX),
    }


class TokenError(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def validateCreate(body):
    """(name, scopes) or raise TokenError(400)."""
    if not isinstance(body, dict):
        raise TokenError("body must be a JSON object.", 400)
    name = body.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_NAME:
        raise TokenError(f"name is required (at most {MAX_NAME} characters).", 400)
    scopes = body.get("scopes")
    if not isinstance(scopes, list) or not scopes:
        raise TokenError(f"scopes must be a non-empty list of: {', '.join(SCOPES)}.", 400)
    bad = [str(s)[:30] for s in scopes if s not in SCOPES]
    if bad:
        raise TokenError(f"unknown scope(s): {', '.join(bad)}. Allowed: {', '.join(SCOPES)}.", 400)
    return name.strip(), [s for s in SCOPES if s in scopes]


def listTokens(ownerSub):
    items = storage.queryOwner(ownerSub, "APITOKEN#")
    items.sort(key=lambda t: t.get("createdAt", ""), reverse=True)
    return items


def _busyError():
    return TokenError("another token change for this account is in progress; please try again.", 409)


def _transact(ops):
    """storage.transactWrite with a short jittered retry on
    TransactionConflict. One ClientRequestToken per logical write, reused
    across the retries, so an SDK retry after a lost response is
    idempotent. Raises TokenError(409) if it still conflicts; any other
    ClientError (incl. ConditionalCheckFailed) propagates."""
    clientToken = str(uuid.uuid4())
    for attempt in range(1, TX_ATTEMPTS + 1):
        try:
            storage.transactWrite(ops, clientRequestToken=clientToken)
            return
        except ClientError as e:
            if not storage.isTransactionConflict(e):
                raise
            if attempt == TX_ATTEMPTS:
                logger.warning("token transaction still conflicting after %d attempts", TX_ATTEMPTS)
                raise _busyError()
            time.sleep(random.uniform(0.5, 1.5) * TX_BACKOFF_S * attempt)


def _capError():
    return TokenError(f"you already have {MAX_ACTIVE_TOKENS} active tokens; revoke one first "
                      f"(limit {MAX_ACTIVE_TOKENS}).", 409)


def create(ownerSub, name, scopes):
    """(publicRecord, plaintextToken). Raises TokenError(409) beyond the
    active-token cap (or if the write keeps conflicting with a concurrent
    one). The plaintext is returned to the caller exactly once."""
    token = newToken()
    h = hashToken(token)
    tokenId = str(uuid.uuid4())
    now = _now()
    lookup = {
        "PK": storage.tokenHashPk(h), "SK": storage.TOKEN_HASH_SK,
        "ownerSub": ownerSub, "tokenId": tokenId, "tokenHash": h, "createdAt": now,
    }
    item = {
        "PK": storage.ownerPk(ownerSub),
        "SK": storage.tokenSk(tokenId),
        "entityType": storage.ENTITY_TOKEN,
        "ownerSub": ownerSub,
        "tokenId": tokenId,
        "name": name,
        "scopes": scopes,
        "tokenHash": h,
        "displayPrefix": token[:len(TOKEN_PREFIX) + 4],
        "revoked": False,
        "createdAt": now,
    }
    try:
        _transact([
            {"Update": {
                "Key": {"PK": storage.ownerPk(ownerSub), "SK": storage.TOKEN_COUNT_SK},
                "UpdateExpression": "SET activeTokens = if_not_exists(activeTokens, :zero) + :one, updatedAt = :now",
                "ConditionExpression": Attr("activeTokens").not_exists() | Attr("activeTokens").lt(MAX_ACTIVE_TOKENS),
                "ExpressionAttributeValues": {":zero": 0, ":one": 1, ":now": now},
            }},
            {"Put": {"Item": lookup, "ConditionExpression": Attr("PK").not_exists()}},
            {"Put": {"Item": item, "ConditionExpression": Attr("PK").not_exists()}},
        ])
    except ClientError as e:
        reasons = storage.cancellationReasons(e)
        if reasons and reasons[0] == "ConditionalCheckFailed":
            raise _capError()
        raise
    return publicToken(item), token


def revoke(ownerSub, tokenId):
    """True if revoked (or already revoked); False if no such token for
    this owner (-> 404). Raises TokenError(409) if the write keeps
    conflicting with a concurrent one."""
    item = storage.getItem(ownerSub, storage.tokenSk(tokenId))
    if not item or item.get("entityType") != storage.ENTITY_TOKEN:
        return False
    if not item.get("revoked"):
        now = _now()
        revokeOp = {"Update": {
            "Key": {"PK": storage.ownerPk(ownerSub), "SK": storage.tokenSk(tokenId)},
            "UpdateExpression": "SET revoked = :t, revokedAt = :now",
            "ConditionExpression": Attr("entityType").eq(storage.ENTITY_TOKEN) & Attr("revoked").ne(True),
            "ExpressionAttributeValues": {":t": True, ":now": now},
        }}
        countOp = {"Update": {
            "Key": {"PK": storage.ownerPk(ownerSub), "SK": storage.TOKEN_COUNT_SK},
            "UpdateExpression": "SET activeTokens = activeTokens - :one, updatedAt = :now",
            "ConditionExpression": Attr("activeTokens").gt(0),
            "ExpressionAttributeValues": {":one": 1, ":now": now},
        }}
        try:
            _transact([revokeOp, countOp])
        except ClientError as e:
            reasons = storage.cancellationReasons(e)
            if not reasons:
                raise
            if reasons[0] == "ConditionalCheckFailed":
                pass  # a concurrent revoke already did it (and decremented)
            elif reasons[1:2] == ["ConditionalCheckFailed"]:
                # No counter to decrement (never expected): still revoke.
                logger.warning("token counter missing or zero for an active token; revoking anyway")
                try:
                    _transact([revokeOp])
                except ClientError as e2:
                    if storage.cancellationReasons(e2)[:1] != ["ConditionalCheckFailed"]:
                        raise
            else:
                raise
    if item.get("tokenHash"):
        storage.deleteRaw(storage.tokenHashPk(item["tokenHash"]), storage.TOKEN_HASH_SK)
    return True


def _bearer(event):
    headers = event.get("headers") or {}
    for k, v in headers.items():
        if str(k).lower() == "authorization" and isinstance(v, str):
            parts = v.strip().split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                return parts[1].strip()
    return None


def ownerStillAllowed(ownerSub):
    """The Content access gate, re-run for a token's owner on every call.
    Fails closed on any error."""
    if not ownerSub or not COGNITO_USER_POOL_ID:
        return False
    try:
        # username_attributes = ["email"] (infra/main.tf): the Cognito
        # username is the sub, so the sub addresses the user directly.
        user = _cognitoClient().admin_get_user(UserPoolId=COGNITO_USER_POOL_ID, Username=ownerSub)
        attrs = {a.get("Name"): a.get("Value") for a in user.get("UserAttributes", [])}
        if not user.get("Enabled", False) or attrs.get("sub") != ownerSub:
            return False
    except Exception as e:
        logger.info("machine token owner lookup failed (%s); denying", type(e).__name__)
        return False
    if access.isContentMember(ownerSub):
        return True
    try:
        groups = _cognitoClient().admin_list_groups_for_user(UserPoolId=COGNITO_USER_POOL_ID, Username=ownerSub)
        return any(g.get("GroupName") == "admin" for g in groups.get("Groups", []))
    except Exception as e:
        logger.info("machine token owner group lookup failed (%s); denying", type(e).__name__)
        return False


def authenticate(event, scope):
    """(ownerSub, tokenRecord) or raise TokenError(401 / 403).

    401: header missing/malformed, unknown, revoked or deleted token.
    403: valid token without `scope`, or the owner no longer passes the
         Content gate."""
    token = _bearer(event)
    if not token or not _TOKEN_RE.fullmatch(token):
        raise TokenError("missing or malformed bearer token", 401)
    h = hashToken(token)
    lookup = storage.getRaw(storage.tokenHashPk(h), storage.TOKEN_HASH_SK)
    if not lookup or not hmac.compare_digest(str(lookup.get("tokenHash", "")), h):
        raise TokenError("invalid token", 401)
    ownerSub = str(lookup.get("ownerSub") or "")
    record = storage.getItem(ownerSub, storage.tokenSk(str(lookup.get("tokenId") or "")))
    if (not record or record.get("revoked") or record.get("entityType") != storage.ENTITY_TOKEN
            or not hmac.compare_digest(str(record.get("tokenHash", "")), h)):
        raise TokenError("invalid token", 401)
    if scope not in (record.get("scopes") or []):
        raise TokenError(f"token lacks the {scope} scope", 403)
    if not ownerStillAllowed(ownerSub):
        raise TokenError("token owner no longer has Content Studio access", 403)
    _touch(ownerSub, record)
    return ownerSub, record


def _touch(ownerSub, record):
    """Best-effort lastUsedAt (at most once a minute per token)."""
    now = _now()
    if (record.get("lastUsedAt") or "")[:16] == now[:16]:
        return
    try:
        storage.updateItem(
            ownerSub, storage.tokenSk(record["tokenId"]),
            UpdateExpression="SET lastUsedAt = :now",
            ConditionExpression=Attr("PK").exists(),
            ExpressionAttributeValues={":now": now},
        )
    except Exception as e:
        logger.info("token lastUsedAt update failed: %s", type(e).__name__)
