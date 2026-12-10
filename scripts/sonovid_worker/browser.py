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
from .errors import AuthError, ChallengeError, ConfigError, JobError, LowCreditsError, RenderFailed, SelectorError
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


def _shows_usage(text):
    return re.search(S.CREDIT_USAGE_REGEX, text, re.I) is not None


def parse_credits(text):
    """'1,250 credits' -> 1250; '750 / 7,500 credits' -> 750; None unless the text has the "N credits" shape.

    None whenever the text says "used" anywhere: a usage count must never be read as the balance."""
    text = text or ""
    if _shows_usage(text):
        return None
    m = re.search(S.CREDIT_ALLOWANCE_REGEX, text, re.I)
    if m:
        return _int(m.group(1))
    m = re.search(S.CREDIT_BALANCE_REGEX, text, re.I)
    return _int(m.group(1)) if m else None


def parse_credit_allowance(text):
    """'750 / 7,500 credits' -> 7500; None when the text shows no (positive) total or says "used"."""
    text = text or ""
    if _shows_usage(text):
        return None
    m = re.search(S.CREDIT_ALLOWANCE_REGEX, text, re.I)
    total = _int(m.group(2)) if m else 0
    return total if total > 0 else None


def normalize_prompt(text):
    return " ".join((text or "").split()).lower()


def _same_url(a, b):
    def norm(u):
        return (u or "").split("#")[0].split("?")[0].rstrip("/")
    return bool(a and b) and norm(a) == norm(b)


def is_creation_url(url):
    return bool(url) and url.startswith(S.BASE_URL + S.CREATION_PATH_PREFIX)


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
    def _card_ref(self, item):
        href = item.get_attribute("href")
        if href:
            return href if href.startswith("http") else S.BASE_URL + href
        cid = item.get_attribute(S.CREATION_ID_ATTR)
        return S.BASE_URL + S.CREATION_PATH_PREFIX + cid if cid else None

    def _matching_refs(self, prompt):
        """Refs of cards on the CURRENT page whose text contains the FULL normalised prompt."""
        want = normalize_prompt(prompt)
        items = self.page.locator(S.CREATION_ITEM)
        out = []
        for i in range(min(items.count(), S.CREATIONS_SCAN_LIMIT)):
            item = items.nth(i)
            try:
                text = normalize_prompt(item.inner_text())
            except self._PWError:
                continue
            if want and want in text:
                out.append(self._card_ref(item))
        return out

    def matching_creations(self, prompt):
        """Creations that already match this prompt BEFORE we submit; they can never be ours."""
        self.goto(S.CREATIONS_URL)
        return self._matching_refs(prompt)

    def _open_render(self, prompt, render_ref, exclude_refs=()):
        """Navigate to OUR creation; returns its URL, or None if it isn't listed yet."""
        if is_creation_url(render_ref):
            self.goto(render_ref)
            return render_ref
        self.goto(S.CREATIONS_URL)
        exclude = set(exclude_refs or ())
        refs = [r for r in self._matching_refs(prompt) if r is None or r not in exclude]
        if not refs:
            return None
        if len(refs) > 1 or refs[0] is None:
            raise SelectorError(f"cannot tell which creation is ours: {len(refs)} new creation(s) on /creations "
                                "match the prompt, or a matching card has no link. Check /creations by hand; "
                                "nothing was resubmitted.")
        self.pause()
        self.goto(refs[0])
        return refs[0]

    def _creation_root(self):
        return self.page.locator(S.CREATION_DETAIL_ROOT).first

    def wait_for_render(self, prompt, render_ref, timeout, exclude_refs=()):
        """(READY | RENDERING | NOT_FOUND, our creation URL or None).

        Raises RenderFailed only when sonovid.ai shows a failure on OUR
        creation's page. Status and download checks are scoped to that page's
        CREATION_DETAIL_ROOT, never the whole site.
        """
        deadline = self.clock() + timeout
        ref, last_nav, seen = render_ref if is_creation_url(render_ref) else None, None, False
        while True:
            now = self.clock()
            if last_nav is None or now - last_nav >= RELOAD_EVERY:
                ref = self._open_render(prompt, ref, exclude_refs) or ref
                last_nav = now
            self.check_challenge()
            if ref and _same_url(self.page.url, ref):
                seen = True
                root = self._creation_root()
                if self._visible(S.RENDER_FAILED, root):
                    raise RenderFailed(f"sonovid.ai reported the render failed ({ref})")
                if self._visible(S.DOWNLOAD_BUTTON, root):
                    return READY, ref
            if now >= deadline:
                return (RENDERING if seen else NOT_FOUND), ref
            poll = self.cfg.poll_interval
            self.sleep(poll + self.rng.uniform(0, poll / 2))

    # --- jobs ----------------------------------------------------------------
    def submit(self, prompt, before_click=None):
        """Type the prompt and click Generate. Returns our creation URL when the app navigates to one.

        `before_click` runs immediately before the click (the worker records
        "submitted" there), so a crash after the click never re-submits.
        """
        self.goto(S.GENERATE_URL)
        if self._visible(S.INSUFFICIENT_CREDITS):
            raise LowCreditsError("sonovid.ai says: Insufficient credits")
        if self._wait_visible(S.VIDEO_MODE_TAB, 3_000):
            self.pause()
            self.page.locator(S.VIDEO_MODE_TAB).first.click()
        box = self._require("PROMPT_INPUT")
        self.pause()
        box.click()
        self._type(box, prompt, 25, 70)
        self.pause()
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
        return self.page.url if is_creation_url(self.page.url) else None

    def download(self, dest):
        """Download from OUR creation page (call after wait_for_render returned READY)."""
        dest = Path(dest)
        ensure_dir(dest.parent)
        tmp = dest.with_name(dest.name + ".part")
        button = self._creation_root().locator(S.DOWNLOAD_BUTTON).first
        try:
            visible = button.is_visible()
        except self._PWError:
            visible = False
        if not visible:
            raise self._ui_changed(f"selectors.DOWNLOAD_BUTTON not found on {self.page.url}")
        href = button.get_attribute("href")
        self.pause()
        try:
            with self.page.expect_download(timeout=120_000) as info:
                button.click()
            info.value.save_as(str(tmp))
        except self._PWError:
            if not href:
                raise SelectorError("clicking selectors.DOWNLOAD_BUTTON started no download") from None
            url = href if href.startswith("http") else S.BASE_URL + href
            resp = self.context.request.get(url, timeout=300_000)
            reason = challenge.detect_status(resp.status)
            if reason:
                self._blocked = reason
                self.check_challenge()
            if not resp.ok:
                raise JobError(f"video download answered HTTP {resp.status}") from None
            tmp.write_bytes(resp.body())
        tmp.chmod(0o600)
        tmp.replace(dest)
        return dest
