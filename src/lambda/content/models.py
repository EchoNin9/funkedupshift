"""
Content Studio domain model: the shared Idea/Draft status machine, the
default posting schedule, and input validation for IGAccount writes.

Pure functions only (no boto3) so later tasks (generation, approval /
publishing, analytics) can import the status table without dragging in
storage, and so every rule here is unit-testable in isolation.
"""
import copy
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# --- Idea / Draft status machine ---------------------------------------------------

STATUS_IDEA = "idea"
STATUS_GENERATING = "generating"
STATUS_PENDING_APPROVAL = "pending_approval"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_SCHEDULED = "scheduled"
STATUS_PUBLISHED = "published"
STATUS_FAILED = "failed"

STATUSES = (
    STATUS_IDEA,
    STATUS_GENERATING,
    STATUS_PENDING_APPROVAL,
    STATUS_APPROVED,
    STATUS_REJECTED,
    STATUS_SCHEDULED,
    STATUS_PUBLISHED,
    STATUS_FAILED,
)

# idea -> generating -> pending_approval -> approved | rejected
#      approved -> scheduled -> published | failed
# A failed generation drops back to `failed`; a rejected or failed item may be
# re-queued as a fresh `idea` (regenerate). Anything not listed is illegal.
#
# JIN-13 additions:
#   approved -> pending_approval  the hand-off to the social publisher failed
#                                 (nothing is scheduled), so the draft goes
#                                 back to the queue and can be approved again.
#   scheduled -> rejected         reject after scheduling; routes.py cancels the
#                                 social post + EventBridge schedule FIRST.
#   approved -> rejected          same, for a draft stranded mid hand-off
#                                 (cancel by its socialPostId first).
#   approved -> published|failed  the publish result of a post whose approve
#                                 invocation died after social stored it.
#   failed -> published           an admin retried the post in the social UI.
ALLOWED_TRANSITIONS = {
    STATUS_IDEA: frozenset({STATUS_GENERATING}),
    STATUS_GENERATING: frozenset({STATUS_PENDING_APPROVAL, STATUS_FAILED}),
    STATUS_PENDING_APPROVAL: frozenset({STATUS_APPROVED, STATUS_REJECTED}),
    STATUS_APPROVED: frozenset({
        STATUS_SCHEDULED, STATUS_PENDING_APPROVAL, STATUS_REJECTED, STATUS_PUBLISHED, STATUS_FAILED,
    }),
    STATUS_REJECTED: frozenset({STATUS_IDEA}),
    STATUS_SCHEDULED: frozenset({STATUS_PUBLISHED, STATUS_FAILED, STATUS_REJECTED}),
    STATUS_PUBLISHED: frozenset(),
    STATUS_FAILED: frozenset({STATUS_IDEA, STATUS_PUBLISHED}),
}

# Statuses that block a plain (non-force) account delete -- work in flight.
NON_TERMINAL_STATUSES = frozenset({
    STATUS_IDEA,
    STATUS_GENERATING,
    STATUS_PENDING_APPROVAL,
    STATUS_APPROVED,
    STATUS_SCHEDULED,
})
TERMINAL_STATUSES = frozenset({STATUS_PUBLISHED, STATUS_REJECTED, STATUS_FAILED})


def canTransition(fromStatus, toStatus):
    """True iff `fromStatus -> toStatus` is a legal move. Unknown statuses
    (either side) and self-transitions are never legal."""
    return toStatus in ALLOWED_TRANSITIONS.get(fromStatus, frozenset())


def isPending(status):
    """True when an Idea/Draft in this status blocks a non-force account
    delete. Unknown statuses count as pending (fail safe: never silently
    delete something we can't classify)."""
    return status not in TERMINAL_STATUSES


# --- schedule ----------------------------------------------------------------------

DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")

DEFAULT_SCHEDULE = {
    "timezone": "America/Vancouver",
    "reels": {"days": ["TUE", "THU", "SAT", "SUN"], "windows": ["11:00-12:00", "18:00-19:00"]},
    "carousels": {"perWeek": 2},
    "images": {"perWeek": 2},
    "stories": {"onPostDays": True},
}


def defaultSchedule():
    return copy.deepcopy(DEFAULT_SCHEDULE)


_WINDOW_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
MAX_WINDOWS = 12
MAX_PER_WEEK = 50


class ValidationError(Exception):
    """Carries a list of human-readable problems; routes turn it into a 400."""

    def __init__(self, errors):
        super().__init__("; ".join(errors))
        self.errors = list(errors)


def _isInt(v):
    return isinstance(v, int) and not isinstance(v, bool)


def isValidTimezone(name):
    if not isinstance(name, str) or not name.strip() or len(name) > 64:
        return False
    try:
        ZoneInfo(name.strip())
        return True
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return False


def validateSchedule(raw):
    """Return a normalized copy of `raw` or raise ValidationError. Every key
    is required (PUT sends the full object; the SPA starts from the
    default)."""
    errors = []
    if not isinstance(raw, dict):
        raise ValidationError(["schedule must be an object."])

    tz = raw.get("timezone")
    if not isValidTimezone(tz):
        errors.append("schedule.timezone must be a valid IANA timezone (e.g. America/Vancouver).")

    reels = raw.get("reels")
    days, windows = [], []
    if not isinstance(reels, dict):
        errors.append("schedule.reels must be an object with days and windows.")
    else:
        rawDays = reels.get("days")
        if not isinstance(rawDays, list):
            errors.append("schedule.reels.days must be a list.")
        else:
            for d in rawDays:
                if not isinstance(d, str) or d.strip().upper() not in DAYS:
                    errors.append(f"schedule.reels.days has an invalid day: {str(d)[:20]!r} (use {', '.join(DAYS)}).")
                elif d.strip().upper() not in days:
                    days.append(d.strip().upper())
        rawWindows = reels.get("windows")
        if not isinstance(rawWindows, list):
            errors.append("schedule.reels.windows must be a list.")
        elif len(rawWindows) > MAX_WINDOWS:
            errors.append(f"schedule.reels.windows allows at most {MAX_WINDOWS} entries.")
        else:
            for w in rawWindows:
                m = _WINDOW_RE.fullmatch(w.strip()) if isinstance(w, str) else None
                if not m:
                    errors.append(f"schedule.reels.windows has an invalid window: {str(w)[:20]!r} (use HH:MM-HH:MM, 24h).")
                    continue
                start = int(m.group(1)) * 60 + int(m.group(2))
                end = int(m.group(3)) * 60 + int(m.group(4))
                if end <= start:
                    errors.append(f"schedule.reels.windows {w.strip()!r} must end after it starts.")
                    continue
                if w.strip() not in windows:
                    windows.append(w.strip())

    perWeek = {}
    for key in ("carousels", "images"):
        block = raw.get(key)
        val = block.get("perWeek") if isinstance(block, dict) else None
        if not _isInt(val) or val < 0 or val > MAX_PER_WEEK:
            errors.append(f"schedule.{key}.perWeek must be an integer 0-{MAX_PER_WEEK}.")
        else:
            perWeek[key] = val

    stories = raw.get("stories")
    onPostDays = stories.get("onPostDays") if isinstance(stories, dict) else None
    if not isinstance(onPostDays, bool):
        errors.append("schedule.stories.onPostDays must be true or false.")

    if errors:
        raise ValidationError(errors)
    return {
        "timezone": tz.strip(),
        "reels": {"days": [d for d in DAYS if d in days], "windows": windows},
        "carousels": {"perWeek": perWeek["carousels"]},
        "images": {"perWeek": perWeek["images"]},
        "stories": {"onPostDays": onPostDays},
    }


# --- IGAccount fields --------------------------------------------------------------

# Instagram usernames: letters, digits, period, underscore; max 30 chars.
_HANDLE_RE = re.compile(r"^[a-z0-9._]{1,30}$")
_IG_USER_ID_RE = re.compile(r"^\d{1,32}$")
_DRIVE_FOLDER_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
MAX_DISPLAY_NAME = 100
MAX_STYLE_NOTES = 4000
MAX_REFERENCE_URLS = 20
MAX_URL_LEN = 2048

SOURCE_MANUAL = "manual"
SOURCE_SOCIAL_IMPORT = "social-import"


def normalizeHandle(raw):
    """Strip whitespace and one leading '@', lowercase. Returns the
    normalized handle or None when it isn't a valid Instagram username."""
    if not isinstance(raw, str):
        return None
    h = raw.strip()
    if h.startswith("@"):
        h = h[1:]
    h = h.lower()
    return h if _HANDLE_RE.fullmatch(h) else None


def _isHttpsUrl(u):
    if not isinstance(u, str) or not u or len(u) > MAX_URL_LEN or any(c.isspace() for c in u):
        return False
    try:
        parts = urlsplit(u)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname)


def validateStyleProfile(raw):
    if not isinstance(raw, dict):
        raise ValidationError(["styleProfile must be an object."])
    errors = []
    notes = raw.get("notes", "")
    if notes is None:
        notes = ""
    if not isinstance(notes, str) or len(notes) > MAX_STYLE_NOTES:
        errors.append(f"styleProfile.notes must be text of at most {MAX_STYLE_NOTES} characters.")
    urls = raw.get("referencePostUrls", [])
    if urls is None:
        urls = []
    cleaned = []
    if not isinstance(urls, list):
        errors.append("styleProfile.referencePostUrls must be a list.")
    elif len(urls) > MAX_REFERENCE_URLS:
        errors.append(f"styleProfile.referencePostUrls allows at most {MAX_REFERENCE_URLS} URLs.")
    else:
        for u in urls:
            u = u.strip() if isinstance(u, str) else u
            if not _isHttpsUrl(u):
                errors.append(f"styleProfile.referencePostUrls must be https URLs: {str(u)[:80]!r}.")
            elif u not in cleaned:
                cleaned.append(u)
    if errors:
        raise ValidationError(errors)
    return {"notes": notes, "referencePostUrls": cleaned}


# Fields a caller may set. Everything else in a body (ownerSub, accountId,
# hasToken, source, socialAccountRef, createdAt, ...) is ignored -- owner and
# ids are server-controlled.
EDITABLE_FIELDS = ("handle", "igUserId", "displayName", "styleProfile", "schedule", "autoPublish", "driveFolderId")


def validateAccountInput(body, partial):
    """Validate an IGAccount create (partial=False) or update (partial=True)
    body. Returns a dict holding only the editable fields that were supplied
    (normalized); raises ValidationError listing every problem at once.

    For an update, a supplied `null`/"" on an optional field means "clear
    it" and comes back as None; callers REMOVE those attributes."""
    if not isinstance(body, dict):
        raise ValidationError(["body must be a JSON object."])
    errors = []
    out = {}

    if "handle" in body or not partial:
        h = normalizeHandle(body.get("handle"))
        if h is None:
            errors.append("handle is required: 1-30 letters, digits, '.' or '_' (a leading '@' is fine).")
        else:
            out["handle"] = h

    if "igUserId" in body:
        v = body.get("igUserId")
        if v is None or v == "":
            out["igUserId"] = None
        else:
            if _isInt(v) and v >= 0:
                v = str(v)
            if not isinstance(v, str) or not _IG_USER_ID_RE.fullmatch(v.strip()):
                errors.append("igUserId must be a string of digits.")
            else:
                out["igUserId"] = v.strip()

    if "displayName" in body:
        v = body.get("displayName")
        if v is None or v == "":
            out["displayName"] = None
        elif not isinstance(v, str) or len(v.strip()) > MAX_DISPLAY_NAME:
            errors.append(f"displayName must be text of at most {MAX_DISPLAY_NAME} characters.")
        else:
            out["displayName"] = v.strip() or None

    if "styleProfile" in body:
        try:
            out["styleProfile"] = validateStyleProfile(body.get("styleProfile"))
        except ValidationError as e:
            errors.extend(e.errors)

    if "schedule" in body:
        try:
            out["schedule"] = validateSchedule(body.get("schedule"))
        except ValidationError as e:
            errors.extend(e.errors)

    if "autoPublish" in body:
        v = body.get("autoPublish")
        if not isinstance(v, bool):
            errors.append("autoPublish must be true or false.")
        else:
            out["autoPublish"] = v

    if "driveFolderId" in body:
        v = body.get("driveFolderId")
        if v is None or v == "":
            out["driveFolderId"] = None
        elif not isinstance(v, str) or not _DRIVE_FOLDER_RE.fullmatch(v.strip()):
            errors.append("driveFolderId must be a Google Drive folder id (letters, digits, '-' or '_').")
        else:
            out["driveFolderId"] = v.strip()

    if errors:
        raise ValidationError(errors)
    return out


# --- Draft fields publishing uses (generation, JIN-12, writes them) ---------------
#
# A Draft item carries, besides the common keys (draftId, ownerSub, accountId,
# ideaId, status, createdAt, updatedAt):
#   format        one of FORMATS
#   mediaKeys     [str] keys in the content media bucket, all under
#                 content/{ownerSub}/ (images JPEG, video MP4). REELS: one
#                 video; IMAGE: one image; CAROUSEL: 2-10 items; STORIES: one
#                 image or video.
#   caption       str (without the hashtags)
#   hashtags      [str] stored as "#tag" (normalizeHashtags strips the '#')
#   captionFull   str  caption + blank line + hashtags (PATCH refreshes it)
#   is_ai_generated bool -> Instagram `is_ai_generated` on the container
#   storyText     str, optional (shown in the Story preview; Instagram's API
#                 has no caption for Stories, so it is not sent)
# Approval / publishing adds: scheduledAt (UTC ISO "Z"), scheduledAtLocal (ISO
# with offset in the account timezone), scheduleTimezone, slotLane,
# socialPostId, scheduleName, publishTarget, approvedAt, approvedBy
# ("user" | "auto"), rejectedAt, rejectNote, publishedAt, permalink,
# igMediaId, error, failedAt.

FORMAT_REELS = "REELS"
FORMAT_CAROUSEL = "CAROUSEL"
FORMAT_IMAGE = "IMAGE"
FORMAT_STORIES = "STORIES"
FORMATS = (FORMAT_REELS, FORMAT_CAROUSEL, FORMAT_IMAGE, FORMAT_STORIES)

MAX_CAPTION_CHARS = 2200  # Instagram caption limit, hashtags included
MAX_HASHTAGS = 30         # Instagram limit per caption
MAX_HASHTAG_LEN = 100
MAX_REJECT_NOTE = 1000
MIN_CAROUSEL_ITEMS = 2
MAX_CAROUSEL_ITEMS = 10

# Same rule as generation's scriptpack (letters, digits, '_'; Unicode \w):
# "#foo-bar" would only link "#foo" on Instagram, so it is rejected.
_HASHTAG_BODY_RE = re.compile(r"\w{1,%d}" % MAX_HASHTAG_LEN, re.UNICODE)
_INLINE_HASHTAG_RE = re.compile(r"#[^\s#@]+")
_VIDEO_EXTS = (".mp4", ".mov", ".m4v")
_IMAGE_EXTS = (".jpg", ".jpeg")


def isVideoKey(key):
    return isinstance(key, str) and key.lower().endswith(_VIDEO_EXTS)


def mimeTypeForKey(key):
    k = (key or "").lower()
    if k.endswith(".mp4") or k.endswith(".m4v"):
        return "video/mp4"
    if k.endswith(".mov"):
        return "video/quicktime"
    if k.endswith(".png"):
        return "image/png"
    if k.endswith(".webp"):
        return "image/webp"
    return "image/jpeg"


def normalizeHashtags(raw):
    """List of hashtag bodies (no '#'), de-duplicated case-insensitively, in
    order. Raises ValidationError for a non-list or an invalid tag."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValidationError(["hashtags must be a list of strings."])
    out, seen, errors = [], set(), []
    for h in raw:
        if not isinstance(h, str):
            errors.append("hashtags must be strings.")
            continue
        body = h.strip().lstrip("#")
        if not body:
            continue
        if not _HASHTAG_BODY_RE.fullmatch(body):
            errors.append(f"invalid hashtag: {h[:40]!r} (letters, digits, '_'; max {MAX_HASHTAG_LEN} chars).")
            continue
        if body.lower() not in seen:
            seen.add(body.lower())
            out.append(body)
    if errors:
        raise ValidationError(errors)
    return out


def composeCaption(caption, hashtags):
    """The exact text posted to Instagram: caption, blank line, hashtags."""
    caption = (caption or "").strip()
    tags = " ".join(f"#{h}" for h in hashtags or [])
    if caption and tags:
        return f"{caption}\n\n{tags}"
    return caption or tags


def validateCaption(caption, hashtags):
    """Errors (list) for a caption + hashtags pair against Instagram's limits:
    composed text <= MAX_CAPTION_CHARS, total hashtags (list + inline '#' in
    the caption) <= MAX_HASHTAGS."""
    errors = []
    composed = composeCaption(caption, hashtags)
    if len(composed) > MAX_CAPTION_CHARS:
        errors.append(
            f"caption plus hashtags is {len(composed)} characters; Instagram allows at most {MAX_CAPTION_CHARS}."
        )
    total = len(_INLINE_HASHTAG_RE.findall(composed))
    if total > MAX_HASHTAGS:
        errors.append(f"{total} hashtags; Instagram allows at most {MAX_HASHTAGS}.")
    return errors


def validateDraftEdit(body):
    """PATCH /content/drafts/{id} body -> {caption?, hashtags?} (only the
    supplied ones). Combined limits are checked by the caller against the
    merged draft (validateCaption)."""
    if not isinstance(body, dict):
        raise ValidationError(["body must be a JSON object."])
    out, errors = {}, []
    if "caption" in body:
        v = body.get("caption")
        if v is None:
            v = ""
        if not isinstance(v, str):
            errors.append("caption must be text.")
        else:
            out["caption"] = v.strip()
    if "hashtags" in body:
        try:
            out["hashtags"] = normalizeHashtags(body.get("hashtags"))
        except ValidationError as e:
            errors.extend(e.errors)
    if not out and not errors:
        errors.append("nothing to update: send caption and/or hashtags.")
    if errors:
        raise ValidationError(errors)
    return out


def validateRejectNote(body):
    if body is None or not isinstance(body, dict):
        raise ValidationError(["body must be a JSON object."])
    note = body.get("note")
    if note is None:
        return ""
    if not isinstance(note, str) or len(note.strip()) > MAX_REJECT_NOTE:
        raise ValidationError([f"note must be text of at most {MAX_REJECT_NOTE} characters."])
    return note.strip()


def validateDraftForPublish(draft):
    """Errors (list) that make a draft impossible to publish: unknown format,
    wrong media count/type for the format, caption limits."""
    errors = []
    fmt = draft.get("format")
    keys = draft.get("mediaKeys") or []
    if fmt not in FORMATS:
        errors.append(f"draft format must be one of {', '.join(FORMATS)}.")
    if not isinstance(keys, list) or not all(isinstance(k, str) and k for k in keys):
        errors.append("draft mediaKeys must be a list of S3 keys.")
        keys = []
    if not keys:
        errors.append("draft has no media.")
    elif fmt == FORMAT_REELS and (len(keys) != 1 or not isVideoKey(keys[0])):
        errors.append("a REELS draft needs exactly one MP4 video.")
    elif fmt == FORMAT_IMAGE and (len(keys) != 1 or isVideoKey(keys[0])):
        errors.append("an IMAGE draft needs exactly one JPEG image.")
    elif fmt == FORMAT_STORIES and len(keys) != 1:
        errors.append("a STORIES draft needs exactly one image or video.")
    elif fmt == FORMAT_CAROUSEL and not (MIN_CAROUSEL_ITEMS <= len(keys) <= MAX_CAROUSEL_ITEMS):
        errors.append(f"a CAROUSEL draft needs {MIN_CAROUSEL_ITEMS}-{MAX_CAROUSEL_ITEMS} media items.")
    for k in keys:
        if not isVideoKey(k) and not k.lower().endswith(_IMAGE_EXTS):
            errors.append(f"media {k.rsplit('/', 1)[-1][:60]!r}: Instagram needs JPEG images or MP4 video.")
    try:
        tags = normalizeHashtags(draft.get("hashtags"))
    except ValidationError as e:
        errors.extend(e.errors)
        tags = []
    if fmt != FORMAT_STORIES:
        errors.extend(validateCaption(draft.get("caption"), tags))
    return errors


def canRequeueIdea(status):
    """Regenerate re-queues the draft's Idea to `idea`. Refused only while
    the idea is mid-generation (a second generation would race it)."""
    return status != STATUS_GENERATING


MAX_TOKEN_LEN = 4096  # bytes (UTF-8)


def validateAccessToken(body):
    """Returns the token string or raises ValidationError. NEVER include the
    value in the error message."""
    if not isinstance(body, dict):
        raise ValidationError(["body must be a JSON object."])
    tok = body.get("accessToken")
    if not isinstance(tok, str) or not tok.strip():
        raise ValidationError(["accessToken is required."])
    tok = tok.strip()
    # SSM's 4 KB standard-tier value limit is in BYTES, so measure UTF-8.
    if len(tok.encode("utf-8")) > MAX_TOKEN_LEN or any(c.isspace() for c in tok):
        raise ValidationError([f"accessToken must be a single line of at most {MAX_TOKEN_LEN} bytes."])
    return tok
