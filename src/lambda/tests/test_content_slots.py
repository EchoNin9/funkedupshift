"""Slot assignment (content/slots.py): pure, clock-free, DST-safe.

tzdata note: IANA tzdata 2026f puts America/Vancouver on permanent UTC-7 from
2026-11-01, so on an up-to-date system Vancouver has NO transitions on the
brief's example dates (2026-11-01 fall-back, 2027-03-14 spring-forward).
The gap/overlap mechanics are therefore pinned on America/Los_Angeles (same
US rules Vancouver followed before 2026f), and the Vancouver tests accept
either tzdata variant with hand-written expectations for each.
"""
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from content import models, slots

VAN = "America/Vancouver"
LA = "America/Los_Angeles"


def _utc(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _sched(days=("TUE", "THU", "SAT", "SUN"), windows=("11:00-12:00", "18:00-19:00"), tz=VAN,
           carousels=2, images=2, onPostDays=True):
    return {
        "timezone": tz,
        "reels": {"days": list(days), "windows": list(windows)},
        "carousels": {"perWeek": carousels},
        "images": {"perWeek": images},
        "stories": {"onPostDays": onPostDays},
    }


def _vancouverIsPermanentUtcMinus7():
    return datetime(2027, 1, 15, 12, tzinfo=ZoneInfo(VAN)).utcoffset().total_seconds() == -7 * 3600


# --- basics ------------------------------------------------------------------------


def test_default_schedule_next_reel_is_next_post_day_window_start():
    # Mon 2026-12-07 09:00 UTC -> next post day is Tue 12-08, 11:00 local.
    now = _utc("2026-12-07T09:00:00Z")
    at = slots.nextSlot(models.defaultSchedule(), "REELS", now)
    local = at.astimezone(ZoneInfo(VAN))
    assert (local.date(), local.hour, local.minute) == (date(2026, 12, 8), 11, 0)
    assert at.tzinfo == timezone.utc


def test_result_is_aware_utc_and_never_in_the_past():
    now = _utc("2026-12-08T20:00:00Z")  # Tue, after both windows started locally (12:00/... depends)
    at = slots.nextSlot(models.defaultSchedule(), "REELS", now)
    assert at.utcoffset().total_seconds() == 0
    assert at >= now


def test_taken_slot_is_skipped_same_lane():
    s = _sched(tz=LA)
    now = _utc("2026-12-07T09:00:00Z")
    first = slots.nextSlot(s, "REELS", now)
    second = slots.nextSlot(s, "REELS", now, taken=[(first, "REELS")])
    assert second > first
    assert second.astimezone(ZoneInfo(LA)).hour == 18  # Tue evening window


def test_feed_formats_share_the_feed_lane():
    s = _sched(tz=LA)
    now = _utc("2026-12-07T09:00:00Z")
    first = slots.nextSlot(s, "REELS", now)
    assert slots.nextSlot(s, "CAROUSEL", now, taken=[(first, "REELS")]) != first
    assert slots.nextSlot(s, "IMAGE", now, taken=[(slots.isoUtc(first), "CAROUSEL")]) != first


def test_story_lane_is_separate_from_feed():
    s = _sched(tz=LA)
    now = _utc("2026-12-07T09:00:00Z")
    first = slots.nextSlot(s, "REELS", now)
    assert slots.nextSlot(s, "STORIES", now, taken=[(first, "REELS")]) == first
    assert slots.nextSlot(s, "STORIES", now, taken=[(first, "STORIES")]) != first


def test_stories_on_post_days_only_vs_every_day():
    now = _utc("2026-12-07T09:00:00Z")  # Monday (not a post day)
    onPost = slots.nextSlot(_sched(tz=LA), "STORIES", now)
    anyDay = slots.nextSlot(_sched(tz=LA, onPostDays=False), "STORIES", now)
    assert onPost.astimezone(ZoneInfo(LA)).strftime("%a") == "Tue"
    assert anyDay.astimezone(ZoneInfo(LA)).date() == date(2026, 12, 7)  # Monday 11:00 still ahead


# --- never in the past / EventBridge lead -----------------------------------------------


def test_approve_after_slot_passed_picks_next_future_slot():
    # Tue 2026-12-08 11:30 LA (19:30Z): the 11:00 slot already passed.
    now = _utc("2026-12-08T19:30:00Z")
    at = slots.nextSlot(_sched(tz=LA), "REELS", now)
    local = at.astimezone(ZoneInfo(LA))
    assert (local.date(), local.hour) == (date(2026, 12, 8), 18)
    assert at > now


def test_slot_within_min_lead_is_skipped():
    # 10:59:30 local, slot at 11:00 is 30s away (< EventBridge minimum).
    now = _utc("2026-12-08T18:59:30Z")
    at = slots.nextSlot(_sched(tz=LA), "REELS", now)
    assert at.astimezone(ZoneInfo(LA)).hour == 18


def test_slot_exactly_at_min_lead_is_allowed():
    now = _utc("2026-12-08T18:58:00Z")  # exactly 120s before 11:00 LA
    at = slots.nextSlot(_sched(tz=LA), "REELS", now)
    assert at == _utc("2026-12-08T19:00:00Z")


def test_all_slots_taken_today_moves_to_next_post_day():
    now = _utc("2026-12-08T09:00:00Z")
    taken = [("2026-12-08T19:00:00Z", "REELS"), ("2026-12-09T02:00:00Z", "IMAGE")]
    at = slots.nextSlot(_sched(tz=LA), "REELS", now, taken)
    assert at.astimezone(ZoneInfo(LA)).date() == date(2026, 12, 10)  # Thu


# --- weekly caps ---------------------------------------------------------------------


def test_carousel_per_week_cap_pushes_to_next_week():
    s = _sched(tz=LA, carousels=1)
    now = _utc("2026-12-07T09:00:00Z")  # Mon of ISO week 2026-12-07..13
    taken = [("2026-12-08T19:00:00Z", "CAROUSEL")]
    at = slots.nextSlot(s, "CAROUSEL", now, taken)
    local = at.astimezone(ZoneInfo(LA))
    assert local.date() >= date(2026, 12, 14)
    assert local.strftime("%a") == "Tue"


def test_cap_counts_published_slots_in_the_same_week_even_if_past():
    s = _sched(tz=LA, images=2)
    now = _utc("2026-12-12T09:00:00Z")  # Sat
    taken = [("2026-12-08T19:00:00Z", "IMAGE"), ("2026-12-10T19:00:00Z", "IMAGE")]
    at = slots.nextSlot(s, "IMAGE", now, taken)
    assert at.astimezone(ZoneInfo(LA)).date() >= date(2026, 12, 14)


def test_caps_are_per_format():
    s = _sched(tz=LA, carousels=1, images=1)
    now = _utc("2026-12-07T09:00:00Z")
    taken = [("2026-12-08T19:00:00Z", "CAROUSEL")]
    at = slots.nextSlot(s, "IMAGE", now, taken)
    assert at.astimezone(ZoneInfo(LA)).date() == date(2026, 12, 8)  # evening slot, same week


def test_zero_cap_raises():
    with pytest.raises(slots.NoSlotError, match="0 carousel"):
        slots.nextSlot(_sched(carousels=0), "CAROUSEL", _utc("2026-12-07T09:00:00Z"))


def test_reels_and_stories_are_not_capped():
    s = _sched(tz=LA, days=("TUE",), windows=("11:00-12:00",))
    now = _utc("2026-12-07T09:00:00Z")
    taken = [("2026-12-08T19:00:00Z", "REELS")]
    at = slots.nextSlot(s, "REELS", now, taken)
    assert at.astimezone(ZoneInfo(LA)).date() == date(2026, 12, 15)


@pytest.mark.parametrize("sched", [
    _sched(days=()),
    _sched(windows=()),
])
def test_empty_schedule_raises(sched):
    with pytest.raises(slots.NoSlotError):
        slots.nextSlot(sched, "REELS", _utc("2026-12-07T09:00:00Z"))


# --- DST mechanics (America/Los_Angeles: stable US rules) ------------------------------


def test_spring_forward_gap_moves_forward_by_the_gap():
    # 2027-03-14 02:30 does not exist in LA -> 03:30 PDT == 10:30Z.
    s = _sched(tz=LA, days=("SUN",), windows=("02:30-03:00",))
    at = slots.nextSlot(s, "REELS", _utc("2027-03-13T00:00:00Z"))
    assert at == _utc("2027-03-14T10:30:00Z")
    local = at.astimezone(ZoneInfo(LA))
    assert (local.hour, local.minute, local.tzname()) == (3, 30, "PDT")


def test_spring_forward_gap_does_not_duplicate_a_slot():
    # 02:30 (shifted to 03:30 PDT) and 03:30 are the same instant: offered once.
    s = _sched(tz=LA, days=("SUN",), windows=("02:30-03:00", "03:30-04:00"))
    now = _utc("2027-03-13T00:00:00Z")
    first = slots.nextSlot(s, "REELS", now)
    second = slots.nextSlot(s, "REELS", now, taken=[(first, "REELS")])
    assert first == _utc("2027-03-14T10:30:00Z")
    assert second.astimezone(ZoneInfo(LA)).date() == date(2027, 3, 21)


def test_fall_back_overlap_uses_first_occurrence():
    # 2026-11-01 01:30 happens twice in LA; use the first (PDT, 08:30Z).
    s = _sched(tz=LA, days=("SUN",), windows=("01:30-02:00",))
    at = slots.nextSlot(s, "REELS", _utc("2026-10-31T00:00:00Z"))
    assert at == _utc("2026-11-01T08:30:00Z")
    assert at.astimezone(ZoneInfo(LA)).tzname() == "PDT"


def test_fall_back_overlap_does_not_offer_the_repeat_hour_twice():
    s = _sched(tz=LA, days=("SUN",), windows=("01:30-02:00",))
    now = _utc("2026-10-31T00:00:00Z")
    first = slots.nextSlot(s, "REELS", now)
    second = slots.nextSlot(s, "REELS", now, taken=[(first, "REELS")])
    assert second.astimezone(ZoneInfo(LA)).date() == date(2026, 11, 8)


def test_dst_day_normal_windows_keep_wall_clock_time():
    # Default 11:00 / 18:00 windows on both transition Sundays stay at 11:00 local.
    # `now` = Saturday ~20:00 local, after Saturday's last window.
    for nowIso, day in (("2026-11-01T03:00:00Z", date(2026, 11, 1)), ("2027-03-14T04:00:00Z", date(2027, 3, 14))):
        at = slots.nextSlot(_sched(tz=LA), "REELS", _utc(nowIso))
        local = at.astimezone(ZoneInfo(LA))
        assert (local.date(), local.hour, local.minute) == (day, 11, 0)


def test_local_to_utc_resolution_table():
    tz = ZoneInfo(LA)
    assert slots.localToUtc(date(2027, 3, 14), 2, 30, tz) == _utc("2027-03-14T10:30:00Z")   # gap -> forward
    assert slots.localToUtc(date(2026, 11, 1), 1, 30, tz) == _utc("2026-11-01T08:30:00Z")   # overlap -> first
    assert slots.localToUtc(date(2026, 12, 1), 11, 0, tz) == _utc("2026-12-01T19:00:00Z")   # normal (PST)
    assert slots.localToUtc(date(2026, 7, 1), 11, 0, tz) == _utc("2026-07-01T18:00:00Z")    # normal (PDT)


# --- Vancouver on the brief's dates (either tzdata variant) -------------------------------


def test_vancouver_2027_03_14_spring_forward_window():
    s = _sched(tz=VAN, days=("SUN",), windows=("02:30-03:00",))
    at = slots.nextSlot(s, "REELS", _utc("2027-03-13T00:00:00Z"))
    if _vancouverIsPermanentUtcMinus7():
        assert at == _utc("2027-03-14T09:30:00Z")  # 02:30 at fixed UTC-7: no gap
    else:
        assert at == _utc("2027-03-14T10:30:00Z")  # gap: 03:30 PDT
    assert at > _utc("2027-03-13T00:00:00Z")


def test_vancouver_2026_11_01_fall_back_window():
    s = _sched(tz=VAN, days=("SUN",), windows=("01:30-02:00",))
    at = slots.nextSlot(s, "REELS", _utc("2026-10-31T00:00:00Z"))
    # Old rules: first occurrence (PDT); 2026f: UTC-7 from 02:00 -> same instant.
    assert at == _utc("2026-11-01T08:30:00Z")


def test_vancouver_default_schedule_across_2026_11_01():
    # Sat 10-31 evening -> Sun 11-01 11:00 local, whatever the tzdata.
    at = slots.nextSlot(models.defaultSchedule(), "REELS", _utc("2026-11-01T06:00:00Z"))
    local = at.astimezone(ZoneInfo(VAN))
    assert (local.date(), local.hour, local.minute) == (date(2026, 11, 1), 11, 0)
    expected = "2026-11-01T18:00:00Z" if _vancouverIsPermanentUtcMinus7() else "2026-11-01T19:00:00Z"
    assert at == _utc(expected)


def test_iso_helpers():
    at = _utc("2026-12-08T19:00:00Z")
    assert slots.isoUtc(at) == "2026-12-08T19:00:00Z"
    assert slots.isoLocal(at, LA) == "2026-12-08T11:00:00-08:00"
    assert slots.toUtc("2026-12-08T11:00:00-08:00") == at
