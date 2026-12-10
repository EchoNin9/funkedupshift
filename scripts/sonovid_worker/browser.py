"""sonovid.ai driven through a real Chromium (Playwright sync API).

Rules this module follows on purpose:
- No stealth plugins, no fingerprint / user-agent changes, no CAPTCHA
  solving. If a challenge, 403 or 429 shows up we screenshot and STOP.
- Human pacing: random pauses between actions, prompts typed at typing
  speed, one job at a time (the worker loop never runs jobs in parallel).
- Playwright is imported lazily so tests/CI never need it.
- Selectors come only from selectors.py.
"""
import logging
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from . import challenge
from . import selectors as S
from .errors import (AuthError, ChallengeError, ConfigError, JobError, LowCreditsError, PromptNotTyped, RenderFailed,
                     SelectorError)
from .state import ensure_dir

log = logging.getLogger("sonovid_worker")

RELOAD_EVERY = 120.0  # seconds between page reloads while waiting for a render

# wait_for_render() outcomes
READY, RENDERING, NOT_FOUND = "ready", "rendering", "not_found"


LOGIN_COMMAND = "python -m scripts.sonovid_worker login --interactive"

TYPING_TIMEOUT_MARGIN_MS = 30_000
TYPING_OVERHEAD_PER_KEY_MS = 50  # Playwright key round-trips + page re-render; does not shrink with the delay


def typing_timeout_ms(text, delay_ms):
    """Timeout for typing `text` at `delay_ms` per key: (delay + overhead) per key, + 50%, + 30 s."""
    return int(len(text) * (delay_ms + TYPING_OVERHEAD_PER_KEY_MS) * 1.5) + TYPING_TIMEOUT_MARGIN_MS


def session_expired_message(state_dir):
    """Exit-3 text when there is no usable session (login is SSO: only the owner can renew it)."""
    return (f"sonovid.ai session missing or expired (state dir {state_dir}). Run `{LOGIN_COMMAND}` and sign in "
            "by hand; if this run uses another user or $HOME, set SONOVID_STATE_DIR to the directory used for login.")


def _int(s):
    return int(s.replace(",", ""))


def _read_credits(text):
    """(balance, total or None) when the text is exactly one plain balance, else None (fail closed).

    Unreadable: usage wording, plan / period wording, a minus sign before a number, any number
    besides the balance (and the total in "N / M credits"), or a balance above its total. A usage
    count, a plan allowance, a debt or a second figure must never be read as the balance."""
    text = text or ""
    for rx in (S.CREDIT_USAGE_REGEX, S.CREDIT_PLAN_REGEX, S.CREDIT_NEGATIVE_REGEX):
        if re.search(rx, text, re.I):
            return None
    numbers = len(re.findall(S.CREDIT_NUMBER_REGEX, text))
    m = re.search(S.CREDIT_ALLOWANCE_REGEX, text, re.I)
    if m:
        balance, total = _int(m.group(1)), _int(m.group(2))
        # "7,500 / 750 credits" (total first?) would read a balance 10x too high
        return (balance, total) if numbers == 2 and balance <= total else None
    m = re.search(S.CREDIT_BALANCE_REGEX, text, re.I)
    return (_int(m.group(1)), None) if m and numbers == 1 else None


def parse_credits(text):
    """'1,250 credits' -> 1250; '750 / 7,500 credits' -> 750; None (unreadable: the worker stops, nothing
    is submitted) unless the text is exactly one plain balance (see _read_credits)."""
    read = _read_credits(text)
    return read[0] if read else None


def parse_credit_allowance(text):
    """'750 / 7,500 credits' -> 7500; None when the text shows no (positive) total, or parse_credits() would
    call it unreadable."""
    read = _read_credits(text)
    return read[1] if read and read[1] else None


def normalize_prompt(text):
    return " ".join((text or "").split()).lower()


_ELLIPSIS = ("...", "…")
_CREATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


def is_creation_id(ref):
    """A sonovid.ai creation id as shown on its card ("ID: cmx…"). Older ledgers may hold URLs: not ids."""
    return bool(ref) and bool(_CREATION_ID_RE.match(ref))


def to_creation_id(ref):
    """The creation id in `ref`: an id as-is, or the last path segment of an older ledger's
    ".../creations/<id>" URL. None when there is none."""
    if is_creation_id(ref):
        return ref
    if ref and "/" in ref:
        tail = ref.split("#")[0].split("?")[0].rstrip("/").rsplit("/", 1)[-1]
        if tail != "creations" and is_creation_id(tail):
            return tail
    return None


def preview_match(preview, want):
    """(may_match, cut) for a card's prompt preview against the full prompt `want` (both normalised).

    The card shows the prompt cut to ~60 chars plus "..."; a cut preview can
    only rule a card out, never in (the full prompt is checked in the dialog).
    """
    cut = preview.endswith(_ELLIPSIS)
    if not cut:
        return preview == want, False
    head = preview[:-3] if preview.endswith("...") else preview[:-1]
    head = head.rstrip()
    return bool(head) and want.startswith(head), True


class SonovidSite:
    def __init__(self, cfg, store, sleep=time.sleep, rng=None, clock=time.monotonic):
        self.cfg = cfg
        self.store = store
        self.sleep = sleep
        self.rng = rng or random.Random()
        self.clock = clock
        self.page = None
        self._blocked = None
        self._logged_in = False
        self._ready = None  # (creation id, card locator) after wait_for_render() -> READY

    # --- lifecycle -----------------------------------------------------------
    def __enter__(self):
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            raise ConfigError("playwright is not installed: pip install -r scripts/sonovid_worker/requirements.txt "
                              "&& playwright install chromium") from None
        self._PWError = Error
        state = self.store.load()  # decrypt before launching, so a bad key fails fast
        self._pw = sync_playwright().start()
        try:
            self.browser = self._pw.chromium.launch(headless=not self.cfg.headed)
            self.context = self.browser.new_context(storage_state=state, accept_downloads=True)
            self.context.set_default_timeout(30_000)
            self.page = self.context.new_page()
            self.page.on("response", self._on_response)
        except Exception:
            self._pw.stop()
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if self._logged_in and not isinstance(exc, (ChallengeError, AuthError)):
                self.save_session()
        finally:
            for closer in (getattr(self, "context", None), getattr(self, "browser", None)):
                try:
                    closer and closer.close()
                except Exception:  # noqa: BLE001 - best-effort teardown
                    pass
            self._pw.stop()
        return False

    def save_session(self):
        self.store.save(self.context.storage_state())

    # --- helpers -------------------------------------------------------------
    def _on_response(self, response):
        try:
            if S.HOST not in response.url:
                return
            if response.status == 429 or (response.status == 403 and response.request.resource_type == "document"):
                self._blocked = challenge.detect_status(response.status)
        except Exception:  # noqa: BLE001 - never let a listener crash the page
            pass

    def pause(self, lo=None, hi=None):
        a, b = self.cfg.action_delay
        self.sleep(self.rng.uniform(lo if lo is not None else a, hi if hi is not None else b))

    def _type(self, box, text, lo_ms, hi_ms):
        """Type `text` key by key at a random human-like per-key delay.

        Playwright's default action timeout (30 s) covers the whole call, so a
        long prompt typed at ~70 ms/key would time out half-way. Budget the
        delay plus a fixed per-key overhead, +50%, +30 s (typing_timeout_ms).
        """
        delay = self.rng.uniform(lo_ms, hi_ms)
        box.press_sequentially(text, delay=delay, timeout=typing_timeout_ms(text, delay))

    def _visible(self, selector, root=None):
        try:
            return (root or self.page).locator(selector).first.is_visible()
        except self._PWError:
            return False

    def _wait_visible(self, selector, timeout_ms=10_000):
        try:
            self.page.locator(selector).first.wait_for(state="visible", timeout=timeout_ms)
            return True
        except self._PWError:
            return False

    def _settle(self, timeout_ms=15_000):
        try:
            self.page.wait_for_load_state("networkidle", timeout=timeout_ms)
        except self._PWError:
            pass

    def _ui_changed(self, message):
        """Before blaming the UI: a challenge or a login wall explains a missing element better."""
        self.check_challenge()
        self.check_login_wall()
        return SelectorError(message + " - sonovid.ai UI changed? Fix it in scripts/sonovid_worker/selectors.py")

    def _require(self, name, timeout_ms=15_000):
        selector = getattr(S, name)
        if not self._wait_visible(selector, timeout_ms):
            raise self._ui_changed(f"selectors.{name} not found on {self.page.url}")
        return self.page.locator(selector).first

    def goto(self, url):
        resp = self.page.goto(url, wait_until="domcontentloaded")
        if resp is not None:
            reason = challenge.detect_status(resp.status)
            if reason:
                self._blocked = reason
        self._settle()
        self.check_challenge()
        self.check_login_wall()

    def screenshot(self, label):
        shots = ensure_dir(Path(self.cfg.state_dir) / "screenshots")
        path = shots / f"{label}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.png"
        try:
            # keep secrets off the screenshot
            self.page.evaluate("() => document.querySelectorAll('input[type=password]').forEach(e => e.value = '')")
            self.page.screenshot(path=str(path), full_page=False)
            path.chmod(0o600)
            return path
        except Exception:  # noqa: BLE001
            return None

    def check_challenge(self):
        reason = self._blocked
        if not reason:
            try:
                reason = challenge.detect_html(self.page.content())
            except self._PWError:
                reason = None
        if not reason:
            for sel in S.CHALLENGE_SELECTORS:
                if self._visible(sel):
                    reason = f"challenge element {sel}"
                    break
        if reason:
            shot = self.screenshot("challenge")
            raise ChallengeError(f"bot check / challenge on sonovid.ai: {reason}. Stopped; nothing was "
                                 "bypassed. Open it with --headed or a normal browser and check the account.",
                                 screenshot=shot)

    def login_wall_visible(self):
        if self._visible(S.LOGGED_IN_MARKER):
            return False
        return self._visible(S.LOGIN_EMAIL_INPUT) or self._visible(S.LOGIN_OPEN_BUTTON)

    def check_login_wall(self):
        """Mid-run (after a successful login), a sign-in form means the session died: exit 3, not 6."""
        if self._logged_in and self.login_wall_visible():
            shot = self.screenshot("login-wall")
            raise AuthError("sonovid.ai showed a login wall mid-run (session expired or logged out). "
                            f"Run `{LOGIN_COMMAND}`." + (f" (screenshot: {shot})" if shot else ""))

    # --- session -------------------------------------------------------------
    def is_logged_in(self, timeout_ms=10_000):
        return self._wait_visible(S.LOGGED_IN_MARKER, timeout_ms)

    def ensure_session(self, allow_login=True):
        self.goto(S.GENERATE_URL)
        if self.is_logged_in():
            self._logged_in = True
            return
        if not allow_login or not self.cfg.login:
            raise AuthError(session_expired_message(self.cfg.state_dir))
        log.info("session expired or missing; logging in")
        self._login(*self.cfg.login)
        if not self.is_logged_in(20_000):
            self.check_challenge()
            shot = self.screenshot("login-failed")
            raise AuthError("sonovid.ai login failed: still logged out after submitting the form (wrong password, "
                            "2FA or magic link? use `login --interactive`)" + (f" (screenshot: {shot})" if shot else ""))
        self._logged_in = True
        self.save_session()
        log.info("logged in; session saved (encrypted)")

    def _login(self, email, password):
        self.goto(S.LOGIN_URL)
        if not self._wait_visible(S.LOGIN_EMAIL_INPUT, 3_000) and self._wait_visible(S.LOGIN_OPEN_BUTTON, 5_000):
            self.pause()
            self.page.locator(S.LOGIN_OPEN_BUTTON).first.click()
        email_box = self._require("LOGIN_EMAIL_INPUT")
        self.pause()
        email_box.click()
        self._type(email_box, email, 50, 120)
        pw_box = self._require("LOGIN_PASSWORD_INPUT")
        self.pause()
        pw_box.fill(password)
        self.pause()
        if self._wait_visible(S.LOGIN_SUBMIT, 3_000):
            self.page.locator(S.LOGIN_SUBMIT).first.click()
        else:
            pw_box.press("Enter")
        self._settle(20_000)
        self.check_challenge()

    def interactive_login(self, timeout=600):
        """Headed: the owner logs in by hand (SSO / magic link / 2FA); we only wait and save."""
        self.page.goto(S.LOGIN_URL, wait_until="domcontentloaded")
        log.info("log in to sonovid.ai in the opened browser window (waiting up to %d s)", timeout)
        deadline = self.clock() + timeout
        while self.clock() < deadline:
            if self.is_logged_in(3_000):
                self._logged_in = True
                self.save_session()
                log.info("logged in; session saved (encrypted)")
                return
            self.sleep(2)
        raise AuthError("interactive login timed out; nothing saved")

    # --- credits / health -----------------------------------------------------
    def read_credits(self):
        if not self._wait_visible(S.CREDIT_BALANCE, 10_000):
            raise self._ui_changed("credit balance unreadable: selectors.CREDIT_BALANCE not found")
        value = parse_credits(self.page.locator(S.CREDIT_BALANCE).first.inner_text())
        if value is None:
            raise SelectorError("credit balance unreadable: no 'N credits' text in selectors.CREDIT_BALANCE")
        return value

    def read_credit_allowance(self):
        """The plan's credit total if the balance element shows one ("N / M credits"), else None. Never raises."""
        if not self._visible(S.CREDIT_BALANCE):
            return None
        try:
            return parse_credit_allowance(self.page.locator(S.CREDIT_BALANCE).first.inner_text())
        except self._PWError:
            return None

    def missing_selectors(self):
        return [name for name, sel in S.HEALTHCHECK_SELECTORS.items() if not self._wait_visible(sel, 10_000)]

    # --- creations ------------------------------------------------------------
    def _cards(self):
        """The newest creation cards on the CURRENT page (call after goto(CREATIONS_URL)).

        Positional (nth) locators: use them only to READ ids / prompts once.
        Anything acted on later goes through _card_locator(id).
        """
        self._wait_visible(S.CREATION_CARD, 15_000)
        items = self.page.locator(S.CREATION_CARD)
        return [items.nth(i) for i in range(min(items.count(), S.CREATIONS_SCAN_LIMIT))]

    def _card_id(self, card):
        try:
            if not card.locator(S.CREATION_CARD_ID).count():
                return None
            cid = (card.locator(S.CREATION_CARD_ID).first.inner_text() or "").strip()
        except self._PWError:
            return None
        return cid if is_creation_id(cid) else None

    def _card_locator(self, cid):
        """Card(s) anchored to creation id `cid`, so a new card at the top of the grid can't shift it.

        No .first: use _single() before acting, so two matches (a wrapper
        element, a wrong id span) stop the job instead of picking one.
        """
        exact = re.compile(r"^\s*" + re.escape(cid) + r"\s*$")
        id_span = self.page.locator(S.CREATION_CARD_ID).filter(has_text=exact)
        return self.page.locator(S.CREATION_CARD).filter(has=id_span)

    def _single(self, card, cid):
        """`card` narrowed to its one element; None if it isn't on the page; exit 6 if several match."""
        n = card.count()
        if n > 1:
            raise SelectorError(f"{n} elements on /creations match creation {cid} (selectors.CREATION_CARD / "
                                "CREATION_CARD_ID). Check the page by hand; nothing was resubmitted.")
        return card.first if n == 1 else None

    def _full_prompt(self, card):
        """Open the card's "View full prompt" dialog, read the whole prompt, close it and wait until it's gone."""
        try:
            self.pause(0.5, 1.5)
            card.locator(S.FULL_PROMPT_BUTTON).first.click()
            text_loc = self.page.locator(S.FULL_PROMPT_TEXT)
            text_loc.first.wait_for(state="visible", timeout=10_000)
            text = " ".join(text_loc.all_inner_texts())
            self.pause(0.3, 1.0)
            self.page.locator(S.FULL_PROMPT_CLOSE).first.click()
            text_loc.first.wait_for(state="hidden", timeout=10_000)
        except self._PWError as e:
            raise self._ui_changed(f"the 'View full prompt' dialog didn't open, read or close as expected "
                                   f"(selectors.FULL_PROMPT_BUTTON / FULL_PROMPT_TEXT / FULL_PROMPT_CLOSE): "
                                   f"{type(e).__name__}") from None
        return text

    def _matching_cards(self, prompt, skip_ids=()):
        """[creation id or None] of cards on the CURRENT page whose FULL prompt equals `prompt` (normalised).

        Cards whose id is in `skip_ids` are skipped without opening their dialog.
        """
        want = normalize_prompt(prompt)
        out = []
        if not want:
            return out
        for card in self._cards():
            try:
                if not card.locator(S.CREATION_CARD_PROMPT).count():
                    continue
                preview = normalize_prompt(card.locator(S.CREATION_CARD_PROMPT).first.inner_text())
            except self._PWError:
                continue
            may_match, cut = preview_match(preview, want)
            if not may_match:
                continue
            cid = self._card_id(card)
            if cid and cid in skip_ids:
                continue
            if cut:
                # open the dialog on the card with THIS id, not on a grid position that may have moved
                target = self._single(self._card_locator(cid), cid) if cid else card
                if target is None or normalize_prompt(self._full_prompt(target)) != want:
                    continue
            out.append(cid)
        return out

    def matching_creations(self, prompt):
        """Ids of creations that already match this prompt BEFORE we submit; they can never be ours."""
        self.goto(S.CREATIONS_URL)
        return [cid for cid in self._matching_cards(prompt) if cid]

    def _find_card(self, prompt, render_ref, exclude_refs=()):
        """(creation id, id-anchored card locator) for OUR creation on /creations, or None if not listed yet."""
        self.goto(S.CREATIONS_URL)
        ref = to_creation_id(render_ref)
        if ref:
            self._wait_visible(S.CREATION_CARD, 15_000)
            card = self._card_locator(ref)
            return (ref, card) if self._single(card, ref) is not None else None
        exclude = {to_creation_id(r) for r in exclude_refs or ()} - {None}
        unknown = [r for r in exclude_refs or () if r and not to_creation_id(r)]
        found = self._matching_cards(prompt, skip_ids=exclude)
        if not found:
            return None
        if len(found) > 1 or found[0] is None or unknown:
            raise SelectorError(f"cannot tell which creation is ours: {len(found)} new creation(s) on /creations "
                                "match the prompt, a matching card shows no ID (selectors.CREATION_CARD_ID), or "
                                "the ledger excludes creations it can't name. Check /creations by hand; "
                                "nothing was resubmitted.")
        card = self._card_locator(found[0])
        if self._single(card, found[0]) is None:
            return None
        return found[0], card

    def _card_video_src(self, card, wait_ms=0):
        video = card.locator(S.CREATION_CARD_VIDEO).first
        try:
            if wait_ms:
                video.wait_for(state="attached", timeout=wait_ms)
            elif not card.locator(S.CREATION_CARD_VIDEO).count():
                return None
            src = video.get_attribute("src")
        except self._PWError:
            return None
        return src or None

    def _card_status_text(self, card):
        """OUR card's text without the prompt preview (a prompt may contain status words)."""
        try:
            text = card.inner_text() or ""
            preview_loc = card.locator(S.CREATION_CARD_PROMPT)
            if preview_loc.count():
                text = text.replace(preview_loc.first.inner_text() or "", " ", 1)
        except self._PWError:
            return ""
        return text

    def _card_failed(self, card):
        return bool(re.search(S.RENDER_FAILED_TEXT, self._card_status_text(card), re.IGNORECASE))

    def _card_in_progress(self, card):
        return bool(re.search(S.RENDER_IN_PROGRESS_TEXT, self._card_status_text(card), re.IGNORECASE))

    def _require_readable_cards(self):
        """Before NOT_FOUND: /creations must show at least one card with an ID and a prompt preview.

        We submitted a creation, so the page can't be empty. With no readable card a
        selector broke: every render would look "not listed yet" while new ideas kept
        being submitted (and paid for). Exit 6 instead, which stops the run.
        Reads the CURRENT page: wait_for_render() is on /creations.
        """
        for card in self._cards():
            try:
                if self._card_id(card) and card.locator(S.CREATION_CARD_PROMPT).count():
                    return
            except self._PWError:
                continue
        raise self._ui_changed("our creation is not on /creations and no card there shows an ID and a prompt "
                               "(selectors.CREATION_CARD / CREATION_CARD_ID / CREATION_CARD_PROMPT); "
                               "nothing was resubmitted")

    def wait_for_render(self, prompt, render_ref, timeout, exclude_refs=()):
        """(READY | RENDERING | NOT_FOUND, our creation id or None).

        Raises RenderFailed only when sonovid.ai shows a failure on OUR card.
        Status and video checks use the card located by our creation id, never
        a grid position or the whole page. On READY, download() reuses it.
        """
        deadline = self.clock() + timeout
        ref, card, last_nav, seen = to_creation_id(render_ref), None, None, False
        self._ready = None
        while True:
            now = self.clock()
            if last_nav is None or now - last_nav >= RELOAD_EVERY:
                found = self._find_card(prompt, ref, exclude_refs)
                card = found[1] if found else None
                if found:
                    ref = found[0]
                last_nav = now
                wait_ms = 5_000
            else:
                wait_ms = 0
            self.check_challenge()
            one = self._single(card, ref) if card is not None else None
            if one is not None:
                seen = True
                if self._card_failed(one):
                    raise RenderFailed(f"sonovid.ai reported the render failed (creation {ref})")
                # a card still saying "Generating" is never ready, even if it shows a preview video
                if not self._card_in_progress(one) and self._card_video_src(one, wait_ms):
                    self._ready = (ref, card)
                    return READY, ref
            if now >= deadline:
                if not seen:
                    self._require_readable_cards()
                return (RENDERING if seen else NOT_FOUND), ref
            poll = self.cfg.poll_interval
            self.sleep(poll + self.rng.uniform(0, poll / 2))

    # --- jobs ----------------------------------------------------------------
    def submit(self, prompt, before_click=None):
        """Type the prompt and click Generate. Returns None: sonovid.ai shows no per-creation page,
        so wait_for_render() finds our card on /creations by the full prompt.

        `before_click` runs immediately before the click (the worker records
        "submitted" there), so a crash after the click never re-submits.
        """
        self.goto(S.GENERATE_URL)
        if self._visible(S.INSUFFICIENT_CREDITS):
            raise LowCreditsError("sonovid.ai says: Insufficient credits")
        if self._wait_visible(S.VIDEO_MODE_TAB, 3_000):
            self.pause()
            self.page.locator(S.VIDEO_MODE_TAB).first.click()
        # One line, single spaces (the form _matching_cards compares): a typed "\n" is Enter, which may
        # submit a partial prompt before the ledger records it, and a "\t" is Tab (focus moves away).
        text = " ".join((prompt or "").split())
        box = self._require("PROMPT_INPUT")
        self.pause()
        box.click()
        box.fill("")  # leftover text (a draft, an earlier failed run) would be prepended to ours
        self._type(box, text, 25, 70)
        self.pause()
        try:
            typed = box.input_value()
        except self._PWError:
            typed = None
        if typed != text:
            got = "is unreadable" if typed is None else f"holds {len(typed)} chars"
            raise PromptNotTyped(f"the prompt box {got} after typing, not exactly the {len(text)}-char prompt "
                           "(selectors.PROMPT_INPUT?); Generate not clicked, nothing submitted")
        button = self._require("GENERATE_BUTTON")
        if not button.is_enabled():
            raise SelectorError("selectors.GENERATE_BUTTON is disabled after typing the prompt")
        if before_click:
            before_click()
        button.click()
        self.pause(3, 6)
        self._settle()
        self.check_challenge()
        if self._visible(S.INSUFFICIENT_CREDITS):
            raise LowCreditsError("sonovid.ai says: Insufficient credits (after Generate; nothing was rendered)")
        return None

    def download(self, dest):
        """Download OUR card's video (call right after wait_for_render returned READY).

        First the card's <video src> (a plain MP4 URL on sonovid.ai's video
        host); if that fails, the card's Download button. A refused video-host
        request is not treated as a sonovid.ai bot check: the page itself is
        still checked for challenges as usual.
        """
        if not getattr(self, "_ready", None):
            raise SelectorError("download() needs our card: call wait_for_render() first and get READY")
        ref, card = self._ready
        card = self._single(card, ref)
        if card is None:
            raise SelectorError(f"our creation {ref} is no longer on /creations; download again next run")
        dest = Path(dest)
        ensure_dir(dest.parent)
        tmp = dest.with_name(dest.name + ".part")
        src = self._card_video_src(card)
        problem = None
        if src and src.startswith("blob:"):
            src = None  # an in-page stream, not fetchable: use the Download button
        if src:
            url = src if src.startswith("http") else ("https:" + src if src.startswith("//") else S.BASE_URL + src)
            self.pause()
            try:
                resp = self.context.request.get(url, timeout=300_000)
                if resp.ok:
                    tmp.write_bytes(resp.body())
                else:
                    problem = f"video URL answered HTTP {resp.status}"
            except self._PWError as e:
                problem = f"video request failed: {type(e).__name__}"
        else:
            problem = "our card has no video src"
        if problem:
            log.warning("creation %s: %s; trying the card's Download button", ref, problem)
            button = card.locator(S.CREATION_CARD_DOWNLOAD).first
            try:
                visible = button.is_visible()
            except self._PWError:
                visible = False
            if not visible:
                raise self._ui_changed(f"{problem}, and selectors.CREATION_CARD_DOWNLOAD is not on our card")
            self.pause()
            try:
                with self.page.expect_download(timeout=120_000) as info:
                    button.click()
                info.value.save_as(str(tmp))
            except self._PWError:
                self.check_challenge()
                raise JobError(f"{problem}, and the Download button started no download") from None
        tmp.chmod(0o600)
        tmp.replace(dest)
        return dest
