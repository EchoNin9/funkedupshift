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


def putItem(item, mustNotExist=False, mustExist=False, expectedStatus=None):
    """`expectedStatus`: only write if the stored item's status is exactly
    this (optimistic lock for Draft status transitions); a mismatch -- or a
    missing item -- raises ClientError ConditionalCheckFailedException."""
    kwargs = {"Item": toDynamo(item)}
    if expectedStatus is not None:
        kwargs["ConditionExpression"] = Attr("status").eq(expectedStatus)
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


def releaseSlot(ownerSub, accountId, lane, atIso):
    if ownerSub and accountId and lane and atIso:
        deleteItem(ownerSub, slotSk(accountId, lane, atIso))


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
