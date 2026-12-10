"""
DynamoDB access for the Content Studio table (fus-content, infra/content.tf).

Single-table layout, every item partitioned by its OWNER (the caller's
Cognito `sub`, always taken from the JWT -- never from a request):

    IGAccount  PK=OWNER#{sub}  SK=ACCOUNT#{accountId}
    Idea       PK=OWNER#{sub}  SK=IDEA#{ideaId}     (accountId)
    Draft      PK=OWNER#{sub}  SK=DRAFT#{draftId}   (accountId, ideaId)

Every item also carries `entityType` (ACCOUNT | IDEA | DRAFT), `ownerSub`
and `createdAt`. Two GSIs (both ALL-projection):

  - byEntity (entityType, createdAt): admin "view all" lists without a Scan.
  - byId (SK): admin lookup of any single item by id when the owner isn't
    known. SK embeds a server-generated uuid4, so it is globally unique.

Uses the boto3 resource Table API (auto marshalling), same as
lipsync/storage.py and social/storage.py.
"""
import os
import re
from decimal import Decimal

from boto3.dynamodb.conditions import Attr, ConditionBase, Key

CONTENT_TABLE = os.environ.get("CONTENT_TABLE", "")

ENTITY_ACCOUNT = "ACCOUNT"
ENTITY_IDEA = "IDEA"
ENTITY_DRAFT = "DRAFT"

INDEX_BY_ENTITY = "byEntity"
INDEX_BY_ID = "byId"

_dynamodb = None
_table = None


def _resource():
    global _dynamodb
    if _dynamodb is None:
        import boto3
        _dynamodb = boto3.resource("dynamodb")
    return _dynamodb


def _tbl():
    """Cached Table resource. A function (not a constant) so tests can
    `patch.object(storage, "_tbl", return_value=fake)`."""
    global _table
    if _table is None:
        _table = _resource().Table(CONTENT_TABLE)
    return _table


def ownerPk(ownerSub):
    return f"OWNER#{ownerSub}"


def accountSk(accountId):
    return f"ACCOUNT#{accountId}"


def ideaSk(ideaId):
    return f"IDEA#{ideaId}"


def draftSk(draftId):
    return f"DRAFT#{draftId}"


def toDynamo(value):
    """Recursively convert floats to Decimal(str(v)). boto3's serializer
    rejects raw floats ("Float types are not supported") but MagicMock-backed
    tests never notice -- CLAUDE.md lipsync gotcha #3. Every write goes
    through here."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: toDynamo(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [toDynamo(v) for v in value]
    return value


_NO_REV_CHECK = object()


def putItem(item, mustNotExist=False, mustExist=False, expectedStatus=None, expectedRev=_NO_REV_CHECK):
    """`expectedStatus`: only write if the stored item's status is exactly
    this (optimistic lock for Draft status transitions); a mismatch -- or a
    missing item -- raises ClientError ConditionalCheckFailedException.

    `expectedRev` (with expectedStatus): ALSO require the stored item's `rev`
    to equal this value (None = the item has no `rev` yet). Draft mutations
    pass the rev they read and write rev+1 (see nextRev), so a write based on
    a stale read -- e.g. an approve racing the PATCH that just edited the
    caption -- fails instead of silently overwriting the newer item. A
    counter rather than updatedAt: updatedAt has 1-second resolution, so two
    writes in the same second would be indistinguishable."""
    kwargs = {"Item": toDynamo(item)}
    if expectedStatus is not None:
        cond = Attr("status").eq(expectedStatus)
        if expectedRev is not _NO_REV_CHECK:
            cond = cond & (Attr("rev").not_exists() if expectedRev is None else Attr("rev").eq(expectedRev))
        kwargs["ConditionExpression"] = cond
    elif mustNotExist:
        kwargs["ConditionExpression"] = "attribute_not_exists(PK)"
    elif mustExist:
        kwargs["ConditionExpression"] = "attribute_exists(PK)"
    _tbl().put_item(**kwargs)


def isConditionFailed(err):
    return getattr(err, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException"


# --- slot claims ---------------------------------------------------------------
#
#   SlotClaim  PK=OWNER#{sub}  SK=SLOT#{accountId}#{lane}#{utcIso}
#              (draftId, format, at)
#
# One item per occupied posting slot, written with attribute_not_exists so two
# concurrent approvals can never take the same slot. The claims are also the
# "taken slots" input to content/slots.py (published ones keep counting
# towards weekly caps). No entityType/createdAt, so claims stay out of the
# byEntity GSI (and every list). Released when a scheduled draft is rejected
# or its hand-off fails; deleted with the account.


def slotSk(accountId, lane, atIso):
    return f"SLOT#{accountId}#{lane}#{atIso}"


def claimSlot(ownerSub, accountId, lane, atIso, draftId, fmt):
    """True if claimed, False if someone else already holds the slot."""
    from botocore.exceptions import ClientError

    try:
        putItem(
            {
                "PK": ownerPk(ownerSub), "SK": slotSk(accountId, lane, atIso),
                "ownerSub": ownerSub, "accountId": accountId, "draftId": draftId,
                "format": fmt, "at": atIso,
            },
            mustNotExist=True,
        )
        return True
    except ClientError as e:
        if isConditionFailed(e):
            return False
        raise


def releaseSlot(ownerSub, accountId, lane, atIso, draftId=None):
    """Delete a slot claim. With `draftId`, only if that draft still holds
    it: a late release must never free a slot another draft has claimed
    since. Returns True if deleted (or nothing to do), False if the claim
    belongs to someone else."""
    if not (ownerSub and accountId and lane and atIso):
        return True
    if not draftId:
        deleteItem(ownerSub, slotSk(accountId, lane, atIso))
        return True
    from botocore.exceptions import ClientError

    try:
        _tbl().delete_item(
            Key={"PK": ownerPk(ownerSub), "SK": slotSk(accountId, lane, atIso)},
            ConditionExpression=Attr("draftId").eq(draftId) | Attr("PK").not_exists(),
        )
        return True
    except ClientError as e:
        if isConditionFailed(e):
            return False
        raise


def nextRev(item):
    """(rev the stored item has now, rev to write next) for an optimistic-
    locked update of `item` as read (see putItem expectedRev)."""
    cur = item.get("rev")
    cur = None if cur is None else int(cur)
    return cur, (cur or 0) + 1


def getItem(ownerSub, sk, consistent=False):
    """`consistent=True` for reads that feed a conditional write (draft
    mutations): an eventually-consistent read can return the item as it
    was before a write that just succeeded."""
    if not ownerSub or not sk:
        return None
    kwargs = {"Key": {"PK": ownerPk(ownerSub), "SK": sk}}
    if consistent:
        kwargs["ConsistentRead"] = True
    resp = _tbl().get_item(**kwargs)
    return resp.get("Item")


def deleteItem(ownerSub, sk):
    _tbl().delete_item(Key={"PK": ownerPk(ownerSub), "SK": sk})


def _queryAll(**kwargs):
    items = []
    while True:
        resp = _tbl().query(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return items
        kwargs["ExclusiveStartKey"] = lek


def queryOwner(ownerSub, skPrefix, accountId=None):
    """Every item of one type in one owner's partition, optionally filtered
    to a single accountId."""
    kwargs = {
        "KeyConditionExpression": Key("PK").eq(ownerPk(ownerSub)) & Key("SK").begins_with(skPrefix),
    }
    if accountId:
        kwargs["FilterExpression"] = Attr("accountId").eq(accountId)
    return _queryAll(**kwargs)


def queryEntity(entityType, accountId=None):
    """Admin view-all: every owner's items of one type, newest first."""
    kwargs = {
        "IndexName": INDEX_BY_ENTITY,
        "KeyConditionExpression": Key("entityType").eq(entityType),
        "ScanIndexForward": False,
    }
    if accountId:
        kwargs["FilterExpression"] = Attr("accountId").eq(accountId)
    return _queryAll(**kwargs)


def getById(sk):
    """Admin lookup by SK across all owners (byId GSI). Returns the item or
    None. GSI reads are eventually consistent -- fine for an admin view."""
    if not sk:
        return None
    items = _queryAll(IndexName=INDEX_BY_ID, KeyConditionExpression=Key("SK").eq(sk))
    return items[0] if items else None


# --- JIN-12 additions (generate pipeline) ----------------------------------------
# Kept additive and below the foundation helpers so parallel work on this file
# merges cleanly.

ENTITY_TOKEN = "APITOKEN"


def tokenSk(tokenId):
    return f"APITOKEN#{tokenId}"


def tokenHashPk(tokenHash):
    """Lookup item PK=APITOKENHASH#{sha256hex}, SK=LOOKUP -> {ownerSub, tokenId}.
    No entityType, so it never shows up in the byEntity admin lists."""
    return f"APITOKENHASH#{tokenHash}"


TOKEN_HASH_SK = "LOOKUP"

# Per-owner active-token counter (PK=OWNER#{sub}). Not "APITOKEN#..." so it
# never shows up in queryOwner(sub, "APITOKEN#"); no entityType.
TOKEN_COUNT_SK = "APITOKENCOUNT"


def driveFileSk(accountId, fileId):
    """Idempotency marker for one Google Drive file copied into an idea."""
    return f"DRIVEFILE#{accountId}#{fileId}"


_BUILDER_PLACEHOLDER = re.compile(r"^(#n|:v)\d+$")


def _assertNoBuilderPlaceholders(kwargs):
    if not isinstance(kwargs.get("ConditionExpression"), ConditionBase):
        return
    clash = sorted(k for k in list(kwargs.get("ExpressionAttributeNames") or {})
                   + list(kwargs.get("ExpressionAttributeValues") or {}) if _BUILDER_PLACEHOLDER.match(k))
    if clash:
        raise ValueError(f"expression placeholder(s) {clash} collide with the condition "
                         "builder's #n*/:v* names; rename them")


def updateItem(ownerSub, sk, **kwargs):
    """Thin pass-through to Table.update_item on one owner's item. Callers
    pass UpdateExpression / ConditionExpression (boto3 conditions objects) /
    ExpressionAttributeValues; values go through toDynamo (no raw floats).

    With a condition OBJECT, boto3 names its placeholders #n0.. / :v0.. and
    merges them over the caller's, so a caller `:v0` is silently replaced
    (JIN-90). Such names are refused here instead."""
    _assertNoBuilderPlaceholders(kwargs)
    if "ExpressionAttributeValues" in kwargs:
        kwargs["ExpressionAttributeValues"] = toDynamo(kwargs["ExpressionAttributeValues"])
    return _tbl().update_item(Key={"PK": ownerPk(ownerSub), "SK": sk}, **kwargs)


def getRaw(pk, sk):
    resp = _tbl().get_item(Key={"PK": pk, "SK": sk})
    return resp.get("Item")


def putRaw(item, mustNotExist=False):
    kwargs = {"Item": toDynamo(item)}
    if mustNotExist:
        kwargs["ConditionExpression"] = "attribute_not_exists(PK)"
    _tbl().put_item(**kwargs)


def deleteRaw(pk, sk):
    _tbl().delete_item(Key={"PK": pk, "SK": sk})


def queryEntityWithAttr(entityType, attrName):
    """Every item of one entity type that has `attrName` set (e.g. accounts
    with a driveFolderId) -- byEntity GSI, no Scan."""
    return _queryAll(
        IndexName=INDEX_BY_ENTITY,
        KeyConditionExpression=Key("entityType").eq(entityType),
        FilterExpression=Attr(attrName).exists(),
    )


def isConditionFailed(err):
    resp = getattr(err, "response", None) or {}
    return resp.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


# --- transactions (JIN-12 review: atomic token cap) -------------------------------


def lowerTransactItems(ops, tableName=None):
    """TransactItems for the low-level client from high-level ops:

        {"Put":    {"Item": {...}, "ConditionExpression": cond}}
        {"Update": {"Key": {...}, "UpdateExpression": "...", "ConditionExpression": cond,
                    "ExpressionAttributeNames": {...}, "ExpressionAttributeValues": {...}}}
        {"Delete": {"Key": {...}, "ConditionExpression": cond}}

    `cond` may be a boto3 conditions object (Attr(...)): boto3's automatic
    condition injection puts placeholders at the TOP level of the request,
    which TransactWriteItems rejects, so each condition is built into its
    own item here. Values go through toDynamo (no raw floats)."""
    from boto3.dynamodb.conditions import ConditionBase, ConditionExpressionBuilder

    builder = ConditionExpressionBuilder()  # one builder => placeholders unique across items
    out = []
    for op in ops:
        (kind, body), = op.items()
        body = dict(body)
        body["TableName"] = tableName or CONTENT_TABLE
        if "Item" in body:
            body["Item"] = toDynamo(body["Item"])
        cond = body.get("ConditionExpression")
        if cond is None:
            body.pop("ConditionExpression", None)
        elif isinstance(cond, ConditionBase):
            built = builder.build_expression(cond)
            clash = (set(body.get("ExpressionAttributeNames") or {}) & set(built.attribute_name_placeholders)) | \
                (set(body.get("ExpressionAttributeValues") or {}) & set(built.attribute_value_placeholders))
            if clash:
                # The builder names its placeholders #n0.. / :v0..; a caller
                # key with the same name would be silently overwritten.
                raise ValueError(f"expression placeholder(s) {sorted(clash)} collide with the condition "
                                 "builder's #n*/:v* names; rename them")
            body["ConditionExpression"] = built.condition_expression
            body["ExpressionAttributeNames"] = {**body.get("ExpressionAttributeNames", {}),
                                                **built.attribute_name_placeholders}
            body["ExpressionAttributeValues"] = {**body.get("ExpressionAttributeValues", {}),
                                                 **built.attribute_value_placeholders}
        if "ExpressionAttributeValues" in body:
            body["ExpressionAttributeValues"] = toDynamo(body["ExpressionAttributeValues"])
        for k in ("ExpressionAttributeNames", "ExpressionAttributeValues"):
            if k in body and not body[k]:
                del body[k]
        out.append({kind: body})
    return out


def _txWrite(ops, clientRequestToken=None):
    """The impure part of transactWrite (tests swap it for a fake). The
    resource's client still serializes native Python values."""
    kwargs = {"TransactItems": lowerTransactItems(ops)}
    if clientRequestToken:
        kwargs["ClientRequestToken"] = clientRequestToken
    _resource().meta.client.transact_write_items(**kwargs)


def transactWrite(ops, clientRequestToken=None):
    """All-or-nothing write of several items (see lowerTransactItems for
    the op format). Raises ClientError TransactionCanceledException if any
    condition fails; use cancellationReasons() to see which.

    `clientRequestToken` makes the call idempotent for 10 minutes: an SDK
    retry after a lost response doesn't apply the writes twice. Reuse it
    only for the SAME ops."""
    _txWrite(ops, clientRequestToken=clientRequestToken)


def cancellationReasons(err):
    """['None' | 'ConditionalCheckFailed' | ...] per op of a cancelled
    transaction, or [] for any other error."""
    resp = getattr(err, "response", None) or {}
    if resp.get("Error", {}).get("Code") != "TransactionCanceledException":
        return []
    return [str((r or {}).get("Code") or "None") for r in resp.get("CancellationReasons") or []]


def isTransactionConflict(err):
    """A transaction cancelled ONLY because another transaction was
    touching the same item (retryable), not because a condition failed."""
    reasons = cancellationReasons(err)
    return "TransactionConflict" in reasons and "ConditionalCheckFailed" not in reasons
