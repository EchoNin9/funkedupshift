"""
Posting-slot assignment for approved drafts. Pure functions (no boto3, no
clock reads) so every rule -- including both DST transitions -- is unit
tested in isolation (tests/test_content_slots.py). The rule is documented
for users in docs/content/README.md ("Slot assignment"); keep them in sync.

The rule
--------
- Slot TIMES are the START of each `schedule.reels.windows` entry
  ("11:00-12:00" -> 11:00), as wall-clock time in `schedule.timezone`
  (default America/Vancouver).
- Slot DAYS:
    REELS / CAROUSEL / IMAGE  -> `schedule.reels.days` (the account's post days)
    STORIES                   -> post days when `stories.onPostDays` is true,
                                 otherwise every day of the week
- Two lanes. REELS, CAROUSEL and IMAGE share the FEED lane: one feed post per
  slot. STORIES use their own STORY lane, so a Story may share a slot time
  with a feed post but never with another Story.
- Weekly caps: CAROUSEL and IMAGE may each occupy at most
  `carousels.perWeek` / `images.perWeek` slots per local ISO week
  (Monday 00:00 - Sunday 24:00 in the schedule timezone). A cap of 0 means
  that format can never be scheduled. REELS and STORIES are capped only by
  the slots themselves.
- `taken` is every slot already used by the account (approved, scheduled or
  published drafts); published ones still count towards the weekly cap.
- Never in the past: a slot must be at least `minLeadSeconds` after `now`
  (EventBridge Scheduler needs >= 1 minute; we keep a margin for the
  content -> social hand-off). A slot that already passed, or is too close,
  is skipped and the next free one is used.
- DST: a wall time that does not exist (spring-forward gap, e.g. 02:30 on
  2027-03-14 in Vancouver) resolves with the pre-transition offset, i.e. it
  moves FORWARD by the gap (02:30 PST == 03:30 PDT). A wall time that
  happens twice (fall-back overlap, e.g. 01:30 on 2026-11-01) uses the FIRST
  occurrence (PDT). Candidate slots are de-duplicated by their UTC instant,
  so a window shifted onto another window's instant is offered once.

tzdata caveat: offsets come from the runtime's IANA tzdata via zoneinfo.
tzdata 2026f moves America/Vancouver to permanent UTC-7 from 2026-11-01
(no more transitions), while older tzdata keeps PST/PDT. The code is the
same either way; the tests pin the gap/overlap mechanics on
America/Los_Angeles (unchanged US rules) and accept either Vancouver variant.
"""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

DEFAULT_TIMEZONE = "America/Vancouver"
DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")

LANE_FEED = "feed"
LANE_STORY = "story"

# EventBridge Scheduler's minimum lead is 1 minute (social/scheduling.py
# MIN_LEAD_SECONDS publishes "now" below that); 2 minutes leaves room for the
# hand-off itself.
MIN_LEAD_SECONDS = 120

# How far ahead to search before giving up (covers a perWeek cap of 1 with a
# year of backlog).
HORIZON_DAYS = 400


class NoSlotError(Exception):
    """No free slot within HORIZON_DAYS (empty schedule, a 0 cap, or a full
    backlog). The message is user-facing."""


def laneFor(fmt):
    return LANE_STORY if fmt == "STORIES" else LANE_FEED


def toUtc(value):
    """Aware UTC datetime from an aware datetime or an ISO-8601 string
    (trailing Z allowed). Naive values are taken as UTC."""
    if isinstance(value, str):
        s = value.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        value = datetime.fromisoformat(s)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def isoUtc(dt):
    return toUtc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def isoLocal(dt, tzName=DEFAULT_TIMEZONE):
    return toUtc(dt).astimezone(ZoneInfo(tzName)).isoformat(timespec="seconds")


def localToUtc(day, hour, minute, tz):
    """Wall-clock `day hour:minute` in `tz` -> aware UTC, resolving DST
    explicitly rather than trusting fold semantics (zoneinfo maps a gap time
    with fold=0 BACKWARDS, e.g. 02:30 -> 01:30 PST):
      - normal time: both folds agree;
      - overlap (wall time occurs twice): the EARLIER instant;
      - gap (wall time never occurs): the LATER instant, i.e. shifted
        forward by the gap (02:30 -> 03:30 PDT)."""
    wall = datetime.combine(day, time(hour, minute))
    first = wall.replace(tzinfo=tz, fold=0).astimezone(timezone.utc)
    second = wall.replace(tzinfo=tz, fold=1).astimezone(timezone.utc)
    if first == second:
        return first
    exists = first.astimezone(tz).replace(tzinfo=None) == wall
    return min(first, second) if exists else max(first, second)


def _windowStarts(schedule):
    starts = set()
    for w in ((schedule.get("reels") or {}).get("windows") or []):
        try:
            hh, mm = w.split("-", 1)[0].strip().split(":")
            starts.add((int(hh), int(mm)))
        except (ValueError, AttributeError):
            continue
    return sorted(starts)


def _weekStart(localDate):
    return localDate - timedelta(days=localDate.weekday())


def nextSlot(schedule, fmt, now, taken=(), minLeadSeconds=MIN_LEAD_SECONDS):
    """Next free slot for a draft of `fmt` as an aware UTC datetime.

    schedule: models.DEFAULT_SCHEDULE shape.
    fmt:      REELS | CAROUSEL | IMAGE | STORIES
    now:      aware datetime (or ISO string)
    taken:    iterable of (at, fmt) -- `at` an aware datetime or ISO string
    Raises NoSlotError when nothing is free within HORIZON_DAYS."""
    schedule = schedule or {}
    tz = ZoneInfo(schedule.get("timezone") or DEFAULT_TIMEZONE)
    now = toUtc(now)
    earliest = now + timedelta(seconds=minLeadSeconds)
    lane = laneFor(fmt)

    starts = _windowStarts(schedule)
    if not starts:
        raise NoSlotError("the account schedule has no posting windows")

    postDays = {d for d in ((schedule.get("reels") or {}).get("days") or []) if d in DAYS}
    if fmt == "STORIES" and not (schedule.get("stories") or {}).get("onPostDays", True):
        days = set(DAYS)
    else:
        days = postDays
    if not days:
        raise NoSlotError("the account schedule has no posting days")

    cap = None
    if fmt == "CAROUSEL":
        cap = (schedule.get("carousels") or {}).get("perWeek")
    elif fmt == "IMAGE":
        cap = (schedule.get("images") or {}).get("perWeek")
    if cap is not None:
        cap = int(cap)
        if cap <= 0:
            raise NoSlotError(f"the account schedule allows 0 {fmt.lower()} posts per week")

    takenInLane = set()
    perWeek = {}
    for at, takenFmt in taken or ():
        atUtc = toUtc(at)
        if laneFor(takenFmt) == lane:
            takenInLane.add(atUtc)
        if takenFmt == fmt:
            wk = _weekStart(atUtc.astimezone(tz).date())
            perWeek[wk] = perWeek.get(wk, 0) + 1

    startDay = now.astimezone(tz).date()
    for offset in range(HORIZON_DAYS):
        day = startDay + timedelta(days=offset)
        if DAYS[day.weekday()] not in days:
            continue
        if cap is not None and perWeek.get(_weekStart(day), 0) >= cap:
            continue
        for hour, minute in starts:
            at = localToUtc(day, hour, minute, tz)
            if at < earliest or at in takenInLane:
                continue
            # A DST-shifted wall time can land on a different local date than
            # `day`; the weekly cap is charged to the slot's real local week.
            if cap is not None and perWeek.get(_weekStart(at.astimezone(tz).date()), 0) >= cap:
                continue
            return at
    raise NoSlotError(f"no free {fmt.lower()} slot in the next {HORIZON_DAYS} days")
