"""
Per-user MONTHLY spend guard for paid generation providers (fal lip-sync).

Modelled on lipsync/budget.py (integer cents, atomic conditional reserve,
$0 default) with one difference: the allowance resets every calendar month
(UTC), keyed on "YYYY-MM".

    PK = OWNER#{sub}   SK = BUDGET#{provider}      (fus-content table)
    limitCents      monthly allowance; set by an admin (setMonthlyLimit)
    month           "YYYY-MM" the counters below belong to
    spentCents, reservedCents
    availableCents  == limitCents - spentCents - reservedCents (invariant)

Why availableCents is stored: DynamoDB conditions can't do arithmetic
between attributes, so the balance is materialised and the reserve is a
single conditional update `availableCents >= :amount` (see lipsync/budget.py).

$0 default: no item -> reserve() is refused and nothing is created. A new
month is detected inside reserve(): a conditional "rollover" update resets
the counters (only if `month` is still the old value, so two racing calls
can't both reset), then the reserve is retried once.

Every number written is a Decimal (CLAUDE.md lipsync gotcha #3); every
number read back goes through _asInt.
"""
from datetime import datetime, timezone
from decimal import Decimal

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

from content import storage

PROVIDER_LIPSYNC = "LIPSYNC"


def budgetSk(provider):
    return f"BUDGET#{provider}"


def currentMonth(now=None):
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m")


def _asInt(value):
    if value is None:
        return 0
    return int(Decimal(str(value)))


def _cents(value):
    d = Decimal(str(value))
    if d != d.to_integral_value():
        raise ValueError(f"cents must be a whole number, got {value!r}")
    if d < 0:
        raise ValueError(f"cents must not be negative, got {value!r}")
    return d


def _isCondFail(e):
    return isinstance(e, ClientError) and e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def getBudget(ownerSub, provider=PROVIDER_LIPSYNC, now=None):
    """Public shape; counters read as 0 when the stored month is stale."""
    item = storage.getItem(ownerSub, budgetSk(provider)) or {}
    month = currentMonth(now)
    limit = _asInt(item.get("limitCents"))
    fresh = item.get("month") == month
    spent = _asInt(item.get("spentCents")) if fresh else 0
    reserved = _asInt(item.get("reservedCents")) if fresh else 0
    return {
        "provider": provider, "month": month, "exists": bool(item),
        "limitCents": limit, "spentCents": spent, "reservedCents": reserved,
        "remainingCents": max(0, limit - spent - reserved),
    }


def setMonthlyLimit(ownerSub, limitCents, provider=PROVIDER_LIPSYNC, now=None):
    """Admin action: create/replace the monthly allowance, keeping this
    month's spend and holds."""
    limit = _cents(limitCents)
    month = currentMonth(now)
    item = storage.getItem(ownerSub, budgetSk(provider)) or {}
    fresh = item.get("month") == month
    spent = _asInt(item.get("spentCents")) if fresh else 0
    reserved = _asInt(item.get("reservedCents")) if fresh else 0
    storage.putItem({
        "PK": storage.ownerPk(ownerSub),
        "SK": budgetSk(provider),
        "ownerSub": ownerSub,
        "provider": provider,
        "month": month,
        "limitCents": limit,
        "spentCents": Decimal(spent),
        "reservedCents": Decimal(reserved),
        "availableCents": Decimal(max(0, int(limit) - spent - reserved)),
        "updatedAt": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    })


def _rollover(ownerSub, provider, month):
    """Reset the counters for a new month. Conditional on the stored month
    being different, so concurrent callers reset at most once. No-op (and
    no item created) when there is no allowance at all."""
    try:
        storage.updateItem(
            ownerSub, budgetSk(provider),
            UpdateExpression="SET #m = :m, spentCents = :zero, reservedCents = :zero, availableCents = limitCents",
            ConditionExpression=Attr("limitCents").exists() & Attr("month").ne(month),
            ExpressionAttributeNames={"#m": "month"},
            ExpressionAttributeValues={":m": month, ":zero": Decimal(0)},
        )
    except ClientError as e:
        if not _isCondFail(e):
            raise


def reserve(ownerSub, cents, provider=PROVIDER_LIPSYNC, now=None):
    """Atomically hold `cents` of this month's allowance. True = held; False
    = no allowance / not enough left (the caller MUST NOT call the paid
    provider). Returns the month the hold belongs to via holdMonth()."""
    amount = _cents(cents)
    month = currentMonth(now)
    for attempt in range(2):
        try:
            storage.updateItem(
                ownerSub, budgetSk(provider),
                UpdateExpression="SET availableCents = availableCents - :a, reservedCents = reservedCents + :a",
                ConditionExpression=Attr("month").eq(month) & Attr("availableCents").gte(amount),
                ExpressionAttributeValues={":a": amount},
            )
            return True
        except ClientError as e:
            if not _isCondFail(e):
                raise
        if attempt == 0:
            item = storage.getItem(ownerSub, budgetSk(provider))
            if not item or item.get("month") == month:
                return False  # no allowance, or this month's is used up
            _rollover(ownerSub, provider, month)
    return False


def settle(ownerSub, heldCents, actualCents, holdMonth, provider=PROVIDER_LIPSYNC):
    """Convert a hold into spend. If the month rolled over since the hold
    was taken, the rollover already dropped the hold, so the actual cost is
    charged to the month it lands in."""
    hold, cost = _cents(heldCents), _cents(actualCents)
    try:
        storage.updateItem(
            ownerSub, budgetSk(provider),
            UpdateExpression=(
                "SET reservedCents = reservedCents - :h, spentCents = spentCents + :c, "
                "availableCents = availableCents + :r"
            ),
            ConditionExpression=Attr("month").eq(holdMonth),
            ExpressionAttributeValues={":h": hold, ":c": cost, ":r": Decimal(int(hold) - int(cost))},
        )
    except ClientError as e:
        if not _isCondFail(e):
            raise
        storage.updateItem(
            ownerSub, budgetSk(provider),
            UpdateExpression="SET spentCents = spentCents + :c, availableCents = availableCents - :c",
            ConditionExpression=Attr("limitCents").exists(),
            ExpressionAttributeValues={":c": cost},
        )


def release(ownerSub, heldCents, holdMonth, provider=PROVIDER_LIPSYNC):
    """Return a hold (provider failed / not called). A hold from a previous
    month was already dropped by the rollover: nothing to do."""
    amount = _cents(heldCents)
    try:
        storage.updateItem(
            ownerSub, budgetSk(provider),
            UpdateExpression="SET reservedCents = reservedCents - :a, availableCents = availableCents + :a",
            ConditionExpression=Attr("month").eq(holdMonth),
            ExpressionAttributeValues={":a": amount},
        )
    except ClientError as e:
        if not _isCondFail(e):
            raise
