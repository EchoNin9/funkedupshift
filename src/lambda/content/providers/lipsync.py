"""
Optional fal.ai lip-sync for Content Studio -- OFF by default.

Enabled only when CONTENT_LIPSYNC_ENABLED=true (infra pins it to "false" in
this release) AND a real provider is plugged in here. No provider ships:
getProvider() returns NullLipsync, the generate role has NO access to the
lipsync fal key (/funkedupshift/lipsync/fal/api-key), and the pipeline
never calls this module while the flag is off.

Any future paid call MUST go through runWithBudget(): it takes an atomic
hold on the owner's MONTHLY allowance (content/budget.py, $0 default) before
the call and settles or releases it afterwards.
"""
from content import budget, integrations


class BudgetExceeded(Exception):
    pass


class LipsyncProvider:
    name = "base"

    def estimateCents(self, durationSec):
        raise NotImplementedError

    def lipsync(self, videoPath, audioPath, outPath):
        """Returns (outPath, actualCents)."""
        raise NotImplementedError


class NullLipsync(LipsyncProvider):
    name = "none"

    def estimateCents(self, durationSec):
        return 0

    def lipsync(self, videoPath, audioPath, outPath):
        raise RuntimeError("no lip-sync provider is configured")


def getProvider():
    return NullLipsync()


def isEnabled():
    return integrations.lipsyncEnabled() and not isinstance(getProvider(), NullLipsync)


def runWithBudget(ownerSub, estimateCents, call, now=None):
    """Reserve -> call() -> settle at its actual cost, or release on error.
    call() returns (result, actualCents). Raises BudgetExceeded when the
    owner's monthly allowance can't cover the estimate (nothing is called)."""
    month = budget.currentMonth(now)
    if not budget.reserve(ownerSub, estimateCents, budget.PROVIDER_LIPSYNC, now=now):
        raise BudgetExceeded("monthly lip-sync budget exhausted or not set")
    try:
        result, actual = call()
    except Exception:
        budget.release(ownerSub, estimateCents, month, budget.PROVIDER_LIPSYNC)
        raise
    budget.settle(ownerSub, estimateCents, actual, month, budget.PROVIDER_LIPSYNC)
    return result
