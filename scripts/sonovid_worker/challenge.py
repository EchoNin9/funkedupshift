"""Detect CAPTCHAs / bot checks. Detection only: the worker STOPS, it never solves or evades."""
import html as htmllib
import re

from . import selectors as S

_SCRIPT_STYLE = re.compile(r"<(script|style|noscript)\b[^>]*>.*?</\1\s*>", re.S | re.I)
_TAG = re.compile(r"<[^>]+>")
_IFRAME_SRC = re.compile(r"<iframe\b[^>]*\bsrc\s*=\s*[\"']([^\"']+)", re.I)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_MARKER_ATTR = re.compile(r"""(class|id)\s*=\s*["'][^"']*\b(cf-turnstile|g-recaptcha|h-captcha|challenge-form|cf-challenge-running)\b""", re.I)


def visible_text(page_html):
    text = _TAG.sub(" ", _SCRIPT_STYLE.sub(" ", page_html or ""))
    return re.sub(r"\s+", " ", htmllib.unescape(text)).strip().lower()


def detect_html(page_html):
    """Reason string if the HTML shows a challenge, else None."""
    page_html = page_html or ""
    for src in _IFRAME_SRC.findall(page_html):
        if any(m in src.lower() for m in S.CHALLENGE_IFRAME_SRC):
            return f"challenge iframe ({src[:80]})"
    m = _MARKER_ATTR.search(page_html)
    if m:
        return f"challenge widget ({m.group(2)})"
    t = _TITLE.search(page_html)
    if t:
        title = htmllib.unescape(t.group(1)).strip().lower()
        if any(title.startswith(x) for x in S.CHALLENGE_TITLES):
            return f"challenge page title ({title[:60]})"
    text = visible_text(page_html)
    for phrase in S.CHALLENGE_TEXT:
        if phrase in text:
            return f"challenge text ({phrase!r})"
    return None


def detect_status(status):
    if status in S.CHALLENGE_STATUS:
        return f"HTTP {status} from sonovid.ai"
    return None
