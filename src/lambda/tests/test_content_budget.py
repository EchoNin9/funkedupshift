"""Per-user MONTHLY budget guard (content/budget.py) and the lip-sync
wrapper that must go through it (content/providers/lipsync.py)."""
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from content import budget, storage
from content.providers import lipsync
from tests.fake_content_gen import FakeGenTable

ALICE = "11111111-aaaa-4aaa-8aaa-111111111111"
NOV = datetime(2026, 11, 20, tzinfo=timezone.utc)
DEC = datetime(2026, 12, 2, tzinfo=timezone.utc)


@pytest.fixture
def table(monkeypatch):
    t = FakeGenTable()
    monkeypatch.setattr(storage, "_tbl", lambda: t)
    return t


def _item(table):
    return table.items[(storage.ownerPk(ALICE), budget.budgetSk(budget.PROVIDER_LIPSYNC))]


def test_zero_default_refuses_and_creates_nothing(table):
    assert budget.reserve(ALICE, 0, now=DEC) is False
    assert budget.reserve(ALICE, 50, now=DEC) is False
    assert table.items == {}
    b = budget.getBudget(ALICE, now=DEC)
    assert b["exists"] is False and b["remainingCents"] == 0


def test_reserve_is_atomic_and_never_overdraws(table):
    budget.setMonthlyLimit(ALICE, 100, now=DEC)
    assert budget.reserve(ALICE, 60, now=DEC) is True
    assert budget.reserve(ALICE, 60, now=DEC) is False  # only 40 left
    assert budget.reserve(ALICE, 40, now=DEC) is True
    assert budget.reserve(ALICE, 1, now=DEC) is False
    it = _item(table)
    assert int(it["availableCents"]) == 0 and int(it["reservedCents"]) == 100
    # The guard is a single conditional update, not read-then-write.
    reserveUpdates = [u for u in table.updates if "reservedCents = reservedCents + :a" in u["UpdateExpression"]]
    assert len(reserveUpdates) == 2


def test_values_written_are_decimal_not_float(table):
    budget.setMonthlyLimit(ALICE, 250, now=DEC)
    budget.reserve(ALICE, 100, now=DEC)
    budget.settle(ALICE, 100, 75, "2026-12")
    it = _item(table)
    for k in ("limitCents", "spentCents", "reservedCents", "availableCents"):
        assert isinstance(it[k], Decimal), k  # a bare float would pass == but fail in prod
    assert (int(it["spentCents"]), int(it["reservedCents"]), int(it["availableCents"])) == (75, 0, 175)
    for u in table.updates:
        for v in (u["Values"] or {}).values():
            assert not isinstance(v, float)


def test_fractional_or_negative_cents_rejected(table):
    budget.setMonthlyLimit(ALICE, 100, now=DEC)
    with pytest.raises(ValueError):
        budget.reserve(ALICE, 1.5, now=DEC)
    with pytest.raises(ValueError):
        budget.reserve(ALICE, -1, now=DEC)
    with pytest.raises(ValueError):
        budget.setMonthlyLimit(ALICE, 0.5)


def test_month_rollover_resets_allowance(table):
    budget.setMonthlyLimit(ALICE, 100, now=NOV)
    assert budget.reserve(ALICE, 100, now=NOV) is True
    budget.settle(ALICE, 100, 100, "2026-11")
    assert budget.reserve(ALICE, 1, now=NOV) is False
    assert budget.getBudget(ALICE, now=DEC)["remainingCents"] == 100  # stale month reads as fresh
    assert budget.reserve(ALICE, 30, now=DEC) is True
    it = _item(table)
    assert it["month"] == "2026-12"
    assert (int(it["spentCents"]), int(it["reservedCents"]), int(it["availableCents"])) == (0, 30, 70)


def test_rollover_happens_once_even_if_raced(table):
    budget.setMonthlyLimit(ALICE, 100, now=NOV)
    budget.reserve(ALICE, 100, now=NOV)
    budget._rollover(ALICE, budget.PROVIDER_LIPSYNC, "2026-12")
    assert budget.reserve(ALICE, 40, now=DEC) is True
    budget._rollover(ALICE, budget.PROVIDER_LIPSYNC, "2026-12")  # late racer: condition fails, no reset
    assert int(_item(table)["reservedCents"]) == 40


def test_settle_and_release_after_rollover(table):
    budget.setMonthlyLimit(ALICE, 100, now=NOV)
    assert budget.reserve(ALICE, 50, now=NOV)
    budget.reserve(ALICE, 10, now=DEC)  # triggers December rollover (drops the Nov hold)
    budget.release(ALICE, 50, "2026-11")  # no-op: hold already dropped
    it = _item(table)
    assert (int(it["reservedCents"]), int(it["availableCents"])) == (10, 90)
    budget.settle(ALICE, 50, 20, "2026-11")  # late November charge lands in December
    it = _item(table)
    assert (int(it["spentCents"]), int(it["availableCents"])) == (20, 70)


def test_release_returns_hold(table):
    budget.setMonthlyLimit(ALICE, 100, now=DEC)
    budget.reserve(ALICE, 80, now=DEC)
    budget.release(ALICE, 80, "2026-12")
    assert budget.getBudget(ALICE, now=DEC)["remainingCents"] == 100


def test_lipsync_off_by_default_and_null_provider(monkeypatch):
    monkeypatch.delenv("CONTENT_LIPSYNC_ENABLED", raising=False)
    assert lipsync.isEnabled() is False
    monkeypatch.setenv("CONTENT_LIPSYNC_ENABLED", "true")
    assert lipsync.isEnabled() is False  # no provider shipped
    with pytest.raises(RuntimeError):
        lipsync.getProvider().lipsync("a", "b", "c")


def test_run_with_budget_refuses_without_allowance(table):
    called = []
    with pytest.raises(lipsync.BudgetExceeded):
        lipsync.runWithBudget(ALICE, 10, lambda: called.append(1) or ("x", 10), now=DEC)
    assert called == []


def test_run_with_budget_settles_or_releases(table):
    budget.setMonthlyLimit(ALICE, 100, now=DEC)
    assert lipsync.runWithBudget(ALICE, 40, lambda: ("ok", 25), now=DEC) == "ok"
    b = budget.getBudget(ALICE, now=DEC)
    assert (b["spentCents"], b["reservedCents"], b["remainingCents"]) == (25, 0, 75)

    def boom():
        raise RuntimeError("provider down")
    with pytest.raises(RuntimeError):
        lipsync.runWithBudget(ALICE, 40, boom, now=DEC)
    b = budget.getBudget(ALICE, now=DEC)
    assert (b["spentCents"], b["reservedCents"], b["remainingCents"]) == (25, 0, 75)
