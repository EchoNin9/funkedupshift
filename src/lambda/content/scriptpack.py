"""
Script-pack schema for Content Studio (JIN-12).

A script pack is what a Claude routine (JIN-17) submits for one Idea through
the machine API (PUT /content/machine/ideas/{ideaId}/script-pack). The
generate pipeline (content/generate.py) renders Drafts from it.

Pure functions only (no boto3) so the schema is unit-testable in isolation
and so the SPA / docs can mirror it exactly. validateScriptPack() returns a
normalised copy or raises models.ValidationError with EVERY problem listed
(the route turns that into a 400 with {"errors": [...]}).

Strict: unknown keys at any level are rejected, every string is
length-capped, every list is count-capped.

Shape (see docs/content/README.md, "Script pack"):

    {
      "angle": str,                                  required
      "reel": {                                      optional
        "voiceover": [{"text": str, "durationSec": num}],   1-20 lines
        "shots": [{"description": str, "durationSec": num,
                   "mediaId"?: uuid, "brollQuery"?: str}],   1-30 shots
      },
      "carousel": {"slides": [{"heading": str, "body"?: str,
                               "mediaId"?: uuid}]},          1-10 slides
      "image": {"heading": str, "body"?: str, "mediaId"?: uuid},  optional
      "story": {"text": str, "mediaId"?: uuid},                   optional
      "caption": str,                                required
      "hashtags": [str],                             required (may be [])
      "imagePrompts": [str],                         optional
      "sonovidPrompt": str                           optional
    }

At least one of reel / carousel / image / story is required; a Draft is
rendered for each one present. The Reel's voiceover and shot durations must
each total <= 60 s. caption + hashtags must fit Instagram's 2,200-character
caption limit once the hashtags are appended.
"""
import json
import re

from content.models import ValidationError

MAX_PACK_BYTES = 64 * 1024

MAX_ANGLE = 300
MAX_REEL_SECONDS = 60
MIN_LINE_SECONDS = 0.5
MAX_VOICEOVER_LINES = 20
MAX_VOICEOVER_TEXT = 300
MAX_SHOTS = 30
MAX_SHOT_DESCRIPTION = 500
MAX_BROLL_QUERY = 100
MIN_SLIDES = 1
MAX_SLIDES = 10
MAX_HEADING = 120
MAX_BODY = 600
MAX_STORY_TEXT = 250
IG_CAPTION_MAX = 2200
MAX_HASHTAGS = 30
MAX_HASHTAG_LEN = 100
MAX_IMAGE_PROMPTS = 10
MAX_IMAGE_PROMPT = 1000
MAX_SONOVID_PROMPT = 1000

FORMAT_KEYS = ("reel", "carousel", "image", "story")
TOP_KEYS = frozenset({"angle", "caption", "hashtags", "imagePrompts", "sonovidPrompt", *FORMAT_KEYS})

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Instagram hashtags: letters (any script), digits and underscore. Matched
# after the leading '#' is stripped.
_HASHTAG_RE = re.compile(r"[^\W]+", re.UNICODE)


def _isNum(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _unknown(obj, allowed, where, errors):
    for k in obj:
        if k not in allowed:
            errors.append(f"{where}: unknown field {str(k)[:40]!r}.")


def _text(obj, key, where, maxLen, errors, required=True):
    """Stripped string or None. Appends an error when invalid."""
    if key not in obj or obj.get(key) is None:
        if required:
            errors.append(f"{where}.{key} is required.")
        return None
    v = obj.get(key)
    if not isinstance(v, str):
        errors.append(f"{where}.{key} must be text.")
        return None
    v = v.strip()
    if required and not v:
        errors.append(f"{where}.{key} must not be empty.")
        return None
    if len(v) > maxLen:
        errors.append(f"{where}.{key} must be at most {maxLen} characters (got {len(v)}).")
        return None
    return v


def _mediaId(obj, where, errors):
    if "mediaId" not in obj or obj.get("mediaId") is None:
        return None
    v = obj.get("mediaId")
    if not isinstance(v, str) or not _UUID_RE.fullmatch(v):
        errors.append(f"{where}.mediaId must be a media id (uuid) attached to this idea.")
        return None
    return v


def _seconds(obj, key, where, errors):
    v = obj.get(key)
    if not _isNum(v) or v != v or v < MIN_LINE_SECONDS or v > MAX_REEL_SECONDS:
        errors.append(f"{where}.{key} must be a number of seconds between {MIN_LINE_SECONDS} and {MAX_REEL_SECONDS}.")
        return None
    return round(float(v), 2)


def _list(obj, key, where, lo, hi, errors):
    v = obj.get(key)
    if not isinstance(v, list):
        errors.append(f"{where}.{key} must be a list.")
        return None
    if len(v) < lo or len(v) > hi:
        errors.append(f"{where}.{key} must have {lo}-{hi} entries (got {len(v)}).")
        return None
    return v


def _validateReel(raw, errors):
    where = "reel"
    if not isinstance(raw, dict):
        errors.append("reel must be an object.")
        return None
    _unknown(raw, {"voiceover", "shots"}, where, errors)
    out = {"voiceover": [], "shots": []}

    lines = _list(raw, "voiceover", where, 1, MAX_VOICEOVER_LINES, errors)
    if lines is not None:
        total = 0.0
        for i, line in enumerate(lines):
            w = f"reel.voiceover[{i}]"
            if not isinstance(line, dict):
                errors.append(f"{w} must be an object with text and durationSec.")
                continue
            _unknown(line, {"text", "durationSec"}, w, errors)
            text = _text(line, "text", w, MAX_VOICEOVER_TEXT, errors)
            secs = _seconds(line, "durationSec", w, errors)
            if secs is not None:
                total += secs
            if text is not None and secs is not None:
                out["voiceover"].append({"text": text, "durationSec": secs})
        if total > MAX_REEL_SECONDS:
            errors.append(f"reel.voiceover totals {total:g}s; a Reel script may be at most {MAX_REEL_SECONDS}s.")

    shots = _list(raw, "shots", where, 1, MAX_SHOTS, errors)
    if shots is not None:
        total = 0.0
        for i, shot in enumerate(shots):
            w = f"reel.shots[{i}]"
            if not isinstance(shot, dict):
                errors.append(f"{w} must be an object.")
                continue
            _unknown(shot, {"description", "durationSec", "mediaId", "brollQuery"}, w, errors)
            desc = _text(shot, "description", w, MAX_SHOT_DESCRIPTION, errors)
            secs = _seconds(shot, "durationSec", w, errors)
            mediaId = _mediaId(shot, w, errors)
            query = _text(shot, "brollQuery", w, MAX_BROLL_QUERY, errors, required=False)
            if secs is not None:
                total += secs
            if desc is not None and secs is not None:
                s = {"description": desc, "durationSec": secs}
                if mediaId:
                    s["mediaId"] = mediaId
                if query:
                    s["brollQuery"] = query
                out["shots"].append(s)
        if total > MAX_REEL_SECONDS:
            errors.append(f"reel.shots total {total:g}s; a Reel may be at most {MAX_REEL_SECONDS}s.")
    return out


def _validateCard(raw, where, errors):
    """{heading, body?, mediaId?} -- one carousel slide or the single image."""
    if not isinstance(raw, dict):
        errors.append(f"{where} must be an object.")
        return None
    _unknown(raw, {"heading", "body", "mediaId"}, where, errors)
    heading = _text(raw, "heading", where, MAX_HEADING, errors)
    body = _text(raw, "body", where, MAX_BODY, errors, required=False)
    mediaId = _mediaId(raw, where, errors)
    if heading is None:
        return None
    out = {"heading": heading, "body": body or ""}
    if mediaId:
        out["mediaId"] = mediaId
    return out


def _validateCarousel(raw, errors):
    if not isinstance(raw, dict):
        errors.append("carousel must be an object with slides.")
        return None
    _unknown(raw, {"slides"}, "carousel", errors)
    slides = _list(raw, "slides", "carousel", MIN_SLIDES, MAX_SLIDES, errors)
    if slides is None:
        return None
    out = []
    for i, s in enumerate(slides):
        card = _validateCard(s, f"carousel.slides[{i}]", errors)
        if card:
            out.append(card)
    return {"slides": out}


def _validateStory(raw, errors):
    if not isinstance(raw, dict):
        errors.append("story must be an object.")
        return None
    _unknown(raw, {"text", "mediaId"}, "story", errors)
    text = _text(raw, "text", "story", MAX_STORY_TEXT, errors)
    mediaId = _mediaId(raw, "story", errors)
    if text is None:
        return None
    out = {"text": text}
    if mediaId:
        out["mediaId"] = mediaId
    return out


def normalizeHashtag(raw):
    """'#Funky_Shift ' -> '#funky_shift'. None when not a valid hashtag."""
    if not isinstance(raw, str):
        return None
    h = raw.strip()
    while h.startswith("#"):
        h = h[1:]
    h = h.lower()
    if not h or len(h) > MAX_HASHTAG_LEN or not _HASHTAG_RE.fullmatch(h):
        return None
    return "#" + h


def _validateHashtags(raw, errors):
    if not isinstance(raw, list):
        errors.append("hashtags must be a list (may be empty).")
        return None
    out = []
    for i, h in enumerate(raw):
        n = normalizeHashtag(h)
        if n is None:
            errors.append(f"hashtags[{i}] is not a valid hashtag (letters, digits, '_'; max {MAX_HASHTAG_LEN}): {str(h)[:40]!r}.")
        elif n not in out:
            out.append(n)
    if len(out) > MAX_HASHTAGS:
        errors.append(f"hashtags: Instagram allows at most {MAX_HASHTAGS} (got {len(out)} after removing duplicates).")
        return None
    return out


def captionWithHashtags(caption, hashtags):
    """The text actually posted: caption, a blank line, then the hashtags."""
    if not hashtags:
        return caption
    tags = " ".join(hashtags)
    return f"{caption}\n\n{tags}" if caption else tags


def validateScriptPack(raw):
    """Normalised copy of a script pack, or ValidationError listing every
    problem. `raw` is the parsed JSON body."""
    if not isinstance(raw, dict):
        raise ValidationError(["script pack must be a JSON object."])
    try:
        size = len(json.dumps(raw, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        raise ValidationError(["script pack must be plain JSON."])
    if size > MAX_PACK_BYTES:
        raise ValidationError([f"script pack is {size} bytes; the limit is {MAX_PACK_BYTES}."])

    errors = []
    _unknown(raw, TOP_KEYS, "scriptPack", errors)
    out = {}

    angle = _text(raw, "angle", "scriptPack", MAX_ANGLE, errors)
    if angle is not None:
        out["angle"] = angle

    if not any(raw.get(k) is not None for k in FORMAT_KEYS):
        errors.append("scriptPack needs at least one of: reel, carousel, image, story.")

    if raw.get("reel") is not None:
        reel = _validateReel(raw["reel"], errors)
        if reel:
            out["reel"] = reel
    if raw.get("carousel") is not None:
        carousel = _validateCarousel(raw["carousel"], errors)
        if carousel:
            out["carousel"] = carousel
    if raw.get("image") is not None:
        image = _validateCard(raw["image"], "image", errors)
        if image:
            out["image"] = image
    if raw.get("story") is not None:
        story = _validateStory(raw["story"], errors)
        if story:
            out["story"] = story

    caption = raw.get("caption")
    if not isinstance(caption, str):
        errors.append("caption is required (text).")
        caption = None
    else:
        caption = caption.strip()
        if len(caption) > IG_CAPTION_MAX:
            errors.append(f"caption must be at most {IG_CAPTION_MAX} characters (got {len(caption)}).")
            caption = None

    hashtags = _validateHashtags(raw.get("hashtags"), errors) if "hashtags" in raw else None
    if "hashtags" not in raw:
        errors.append("hashtags is required (use [] for none).")

    if caption is not None and hashtags is not None:
        full = captionWithHashtags(caption, hashtags)
        if len(full) > IG_CAPTION_MAX:
            errors.append(
                f"caption plus hashtags is {len(full)} characters; Instagram's limit is {IG_CAPTION_MAX}."
            )
        else:
            out["caption"] = caption
            out["hashtags"] = hashtags

    prompts = raw.get("imagePrompts")
    if prompts is not None:
        if not isinstance(prompts, list) or len(prompts) > MAX_IMAGE_PROMPTS:
            errors.append(f"imagePrompts must be a list of at most {MAX_IMAGE_PROMPTS} strings.")
        else:
            cleaned = []
            for i, p in enumerate(prompts):
                if not isinstance(p, str) or not p.strip() or len(p.strip()) > MAX_IMAGE_PROMPT:
                    errors.append(f"imagePrompts[{i}] must be non-empty text of at most {MAX_IMAGE_PROMPT} characters.")
                else:
                    cleaned.append(p.strip())
            out["imagePrompts"] = cleaned
    else:
        out["imagePrompts"] = []

    sonovid = _text(raw, "sonovidPrompt", "scriptPack", MAX_SONOVID_PROMPT, errors, required=False)
    if sonovid:
        out["sonovidPrompt"] = sonovid

    if errors:
        raise ValidationError(errors)
    return out


def referencedMediaIds(pack):
    """Every mediaId a pack points at (for checking they belong to the idea)."""
    ids = []
    for shot in (pack.get("reel") or {}).get("shots", []):
        if shot.get("mediaId"):
            ids.append(shot["mediaId"])
    for slide in (pack.get("carousel") or {}).get("slides", []):
        if slide.get("mediaId"):
            ids.append(slide["mediaId"])
    for k in ("image", "story"):
        if (pack.get(k) or {}).get("mediaId"):
            ids.append(pack[k]["mediaId"])
    return ids


def wantsSonovid(pack):
    return bool((pack or {}).get("sonovidPrompt"))
