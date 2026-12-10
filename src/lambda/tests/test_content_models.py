"""Content Studio pure-model tests: status machine + IGAccount validation."""
import pytest

from content import models
from content.models import ValidationError, canTransition


# --- status transitions ----------------------------------------------------------

LEGAL = {
    ("idea", "generating"),
    ("generating", "pending_approval"),
    ("generating", "failed"),
    ("pending_approval", "approved"),
    ("pending_approval", "rejected"),
    ("approved", "scheduled"),
    ("approved", "pending_approval"),  # JIN-13: social hand-off failed, back to the queue
    ("rejected", "idea"),
    ("scheduled", "published"),
    ("scheduled", "failed"),
    ("scheduled", "rejected"),  # JIN-13: reject after scheduling (cancel first)
    ("failed", "idea"),
    ("approved", "rejected"),  # JIN-30: way out of a draft stranded mid hand-off
    ("approved", "published"),  # JIN-30: result for a post whose approve died after social stored it
    ("approved", "failed"),
    ("failed", "published"),  # JIN-30: admin retried the post in the social UI
}


@pytest.mark.parametrize("src", models.STATUSES)
@pytest.mark.parametrize("dst", models.STATUSES)
def test_transition_table_is_exactly_the_documented_set(src, dst):
    assert canTransition(src, dst) is ((src, dst) in LEGAL)


def test_unknown_statuses_never_transition():
    assert not canTransition("bogus", "idea")
    assert not canTransition("idea", "bogus")
    assert not canTransition(None, "idea")


def test_published_is_final():
    assert models.ALLOWED_TRANSITIONS["published"] == frozenset()


def test_every_status_has_a_transition_row():
    assert set(models.ALLOWED_TRANSITIONS) == set(models.STATUSES)
    assert models.TERMINAL_STATUSES | models.NON_TERMINAL_STATUSES == set(models.STATUSES)
    assert not (models.TERMINAL_STATUSES & models.NON_TERMINAL_STATUSES)


def test_isPending():
    for s in ("idea", "generating", "pending_approval", "approved", "scheduled"):
        assert models.isPending(s)
    for s in ("published", "rejected", "failed"):
        assert not models.isPending(s)
    assert models.isPending("something-new")  # fail safe


# --- handle ----------------------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    ("@FunkedUpShift", "funkedupshift"),
    ("  some.user_1 ", "some.user_1"),
    ("a" * 30, "a" * 30),
])
def test_normalizeHandle_ok(raw, expected):
    assert models.normalizeHandle(raw) == expected


@pytest.mark.parametrize("raw", ["", "@", "a" * 31, "bad handle", "bad-handle", "@@x", "émoji", None, 12])
def test_normalizeHandle_rejects(raw):
    assert models.normalizeHandle(raw) is None


# --- schedule --------------------------------------------------------------------


def test_default_schedule_validates_and_is_a_copy():
    s = models.defaultSchedule()
    assert models.validateSchedule(s) == models.DEFAULT_SCHEDULE
    s["reels"]["days"].append("MON")
    assert "MON" not in models.DEFAULT_SCHEDULE["reels"]["days"]


def test_schedule_normalizes_days_case_and_order():
    s = models.defaultSchedule()
    s["reels"]["days"] = ["sun", "mon", "MON"]
    assert models.validateSchedule(s)["reels"]["days"] == ["MON", "SUN"]


@pytest.mark.parametrize("mutate", [
    lambda s: s.__setitem__("timezone", "Mars/Olympus"),
    lambda s: s.__setitem__("timezone", "../../etc/passwd"),
    lambda s: s.__setitem__("timezone", ""),
    lambda s: s["reels"].__setitem__("days", ["FUNDAY"]),
    lambda s: s["reels"].__setitem__("days", "MON"),
    lambda s: s["reels"].__setitem__("windows", ["25:00-26:00"]),
    lambda s: s["reels"].__setitem__("windows", ["12:00-11:00"]),
    lambda s: s["reels"].__setitem__("windows", ["noon"]),
    lambda s: s["carousels"].__setitem__("perWeek", -1),
    lambda s: s["carousels"].__setitem__("perWeek", 2.5),
    lambda s: s["images"].__setitem__("perWeek", True),
    lambda s: s["stories"].__setitem__("onPostDays", "yes"),
    lambda s: s.pop("reels"),
])
def test_schedule_rejects(mutate):
    s = models.defaultSchedule()
    mutate(s)
    with pytest.raises(ValidationError):
        models.validateSchedule(s)


# --- account input ---------------------------------------------------------------


def test_create_requires_handle():
    with pytest.raises(ValidationError) as e:
        models.validateAccountInput({}, partial=False)
    assert any("handle" in m for m in e.value.errors)


def test_partial_update_without_handle_ok():
    assert models.validateAccountInput({"displayName": "Hi"}, partial=True) == {"displayName": "Hi"}


def test_non_editable_fields_are_dropped():
    out = models.validateAccountInput(
        {"handle": "x", "ownerSub": "evil", "accountId": "a", "hasToken": True, "source": "social-import"},
        partial=False,
    )
    assert out == {"handle": "x"}


def test_igUserId_digits_only():
    assert models.validateAccountInput({"igUserId": 1784}, partial=True) == {"igUserId": "1784"}
    assert models.validateAccountInput({"igUserId": ""}, partial=True) == {"igUserId": None}
    with pytest.raises(ValidationError):
        models.validateAccountInput({"igUserId": "12ab"}, partial=True)


def test_reference_urls_must_be_https():
    ok = models.validateAccountInput(
        {"styleProfile": {"notes": "n", "referencePostUrls": ["https://instagram.com/p/1", "https://instagram.com/p/1"]}},
        partial=True,
    )
    assert ok["styleProfile"]["referencePostUrls"] == ["https://instagram.com/p/1"]
    for bad in ["http://instagram.com/p/1", "javascript:alert(1)", "https://", "https://a b.com", 5]:
        with pytest.raises(ValidationError):
            models.validateAccountInput({"styleProfile": {"referencePostUrls": [bad]}}, partial=True)


def test_reference_urls_capped():
    urls = [f"https://instagram.com/p/{i}" for i in range(models.MAX_REFERENCE_URLS + 1)]
    with pytest.raises(ValidationError):
        models.validateAccountInput({"styleProfile": {"referencePostUrls": urls}}, partial=True)


def test_lengths_and_types():
    with pytest.raises(ValidationError):
        models.validateAccountInput({"displayName": "x" * 101}, partial=True)
    with pytest.raises(ValidationError):
        models.validateAccountInput({"styleProfile": {"notes": "x" * 4001}}, partial=True)
    with pytest.raises(ValidationError):
        models.validateAccountInput({"autoPublish": "true"}, partial=True)
    with pytest.raises(ValidationError):
        models.validateAccountInput({"driveFolderId": "../etc"}, partial=True)
    with pytest.raises(ValidationError):
        models.validateAccountInput([], partial=True)


def test_validateAccessToken_never_echoes_value():
    secret = "EAAB secret value"
    with pytest.raises(ValidationError) as e:
        models.validateAccessToken({"accessToken": secret})
    assert secret not in str(e.value) and "EAAB" not in " ".join(e.value.errors)
    with pytest.raises(ValidationError):
        models.validateAccessToken({})
    assert models.validateAccessToken({"accessToken": "  EAABtoken  "}) == "EAABtoken"
