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
from decimal import Decimal

from boto3.dynamodb.conditions import Attr, Key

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


def putItem(item, mustNotExist=False, mustExist=False):
    kwargs = {"Item": toDynamo(item)}
    if mustNotExist:
        kwargs["ConditionExpression"] = "attribute_not_exists(PK)"
    elif mustExist:
        kwargs["ConditionExpression"] = "attribute_exists(PK)"
    _tbl().put_item(**kwargs)


def getItem(ownerSub, sk):
    if not ownerSub or not sk:
        return None
    resp = _tbl().get_item(Key={"PK": ownerPk(ownerSub), "SK": sk})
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


def driveFileSk(accountId, fileId):
    """Idempotency marker for one Google Drive file copied into an idea."""
    return f"DRIVEFILE#{accountId}#{fileId}"


def updateItem(ownerSub, sk, **kwargs):
    """Thin pass-through to Table.update_item on one owner's item. Callers
    pass UpdateExpression / ConditionExpression (boto3 conditions objects) /
    ExpressionAttributeValues; values go through toDynamo (no raw floats)."""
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
