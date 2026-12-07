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
from .errors import AuthError, ChallengeError, ConfigError, JobError, LowCreditsError, SelectorError
from .state import ensure_dir

log = logging.getLogger("sonovid_worker")

RELOAD_EVERY = 120.0  # seconds between page reloads while waiting for a render


def parse_credits(text):
    """'1,250 credits' -> 1250; None when no number is found."""
    m = re.search(S.CREDIT_BALANCE_REGEX, text or "", re.I)
    if not m:
        m = re.search(r"([0-9][0-9,]*)", text or "")
    return int(m.group(1).replace(",", "")) if m else None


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
            if self._logged_in and not isinstance(exc, ChallengeError):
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
            if "sonovid.ai" not in response.url:
                return
            if response.status == 429 or (response.status == 403 and response.request.resource_type == "document"):
                self._blocked = challenge.detect_status(response.status)
        except Exception:  # noqa: BLE001 - never let a listener crash the page
            pass

    def pause(self, lo=None, hi=None):
        a, b = self.cfg.action_delay
        self.sleep(self.rng.uniform(lo if lo is not None else a, hi if hi is not None else b))

    def _visible(self, selector):
        try:
            return self.page.locator(selector).first.is_visible()
        except self._PWError:
            return False

    def _wait_visible(self, selector, timeout_ms=10_000):
        try:
            self.page.locator(selector).first.wait_for(state="visible", timeout=timeout_ms)
            return True
        except self._PWError:
            return False

    def _require(self, name, timeout_ms=15_000):
        selector = getattr(S, name)
        if not self._wait_visible(selector, timeout_ms):
            self.check_challenge()
            raise SelectorError(f"selectors.{name} not found on {self.page.url} - sonovid.ai UI changed? "
                                "Fix it in scripts/sonovid_worker/selectors.py")
        return self.page.locator(selector).first

    def goto(self, url):
        resp = self.page.goto(url, wait_until="domcontentloaded")
        if resp is not None:
            reason = challenge.detect_status(resp.status)
            if reason:
                self._blocked = reason
        try:
            self.page.wait_for_load_state("networkidle", timeout=15_000)
        except self._PWError:
            pass
        self.check_challenge()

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

    # --- session -------------------------------------------------------------
    def is_logged_in(self, timeout_ms=10_000):
        return self._wait_visible(S.LOGGED_IN_MARKER, timeout_ms)

    def ensure_session(self, allow_login=True):
        self.goto(S.GENERATE_URL)
        if self.is_logged_in():
            self._logged_in = True
            return
        if not allow_login:
            raise AuthError("sonovid.ai session missing or expired. Run `login` (or `login --interactive`).")
        if not self.cfg.login:
            raise AuthError("sonovid.ai session missing or expired and SONOVID_LOGIN is not set. "
                            "Run `login --interactive` or set SONOVID_LOGIN.")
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
        email_box.press_sequentially(email, delay=self.rng.uniform(50, 120))
        pw_box = self._require("LOGIN_PASSWORD_INPUT")
        self.pause()
        pw_box.fill(password)
        self.pause()
        if self._wait_visible(S.LOGIN_SUBMIT, 3_000):
            self.page.locator(S.LOGIN_SUBMIT).first.click()
        else:
            pw_box.press("Enter")
        try:
            self.page.wait_for_load_state("networkidle", timeout=20_000)
        except self._PWError:
            pass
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
            self.check_challenge()
            raise SelectorError("credit balance unreadable: selectors.CREDIT_BALANCE not found")
        value = parse_credits(self.page.locator(S.CREDIT_BALANCE).first.inner_text())
        if value is None:
            raise SelectorError("credit balance unreadable: no number in selectors.CREDIT_BALANCE text")
        return value

    def missing_selectors(self):
        return [name for name, sel in S.HEALTHCHECK_SELECTORS.items() if not self._wait_visible(sel, 10_000)]

    # --- jobs ----------------------------------------------------------------
    def submit(self, prompt, before_click=None):
        """Type the prompt and click Generate. Returns a render reference (URL) when the UI exposes one.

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
        box.press_sequentially(prompt, delay=self.rng.uniform(25, 70))
        self.pause()
        button = self._require("GENERATE_BUTTON")
        if not button.is_enabled():
            raise SelectorError("selectors.GENERATE_BUTTON is disabled after typing the prompt")
        if before_click:
            before_click()
        button.click()
        self.pause(3, 6)
        self.check_challenge()
        if self._visible(S.INSUFFICIENT_CREDITS):
            raise LowCreditsError("sonovid.ai says: Insufficient credits")
        return self.page.url if "/creations/" in self.page.url else None

    def _open_render(self, prompt, render_ref):
        """Navigate to our creation (by saved URL, else by prompt text in the creations list)."""
        if render_ref and render_ref.startswith(S.BASE_URL):
            self.goto(render_ref)
            return True
        self.goto(S.CREATIONS_URL)
        snippet = " ".join(prompt.split())[:S.PROMPT_MATCH_CHARS].lower()
        items = self.page.locator(S.CREATION_ITEM)
        for i in range(min(items.count(), 20)):
            item = items.nth(i)
            try:
                text = " ".join(item.inner_text().split()).lower()
            except self._PWError:
                continue
            if snippet and snippet in text:
                self.pause()
                item.click()
                try:
                    self.page.wait_for_load_state("networkidle", timeout=15_000)
                except self._PWError:
                    pass
                self.check_challenge()
                return True
        return False

    def wait_for_render(self, prompt, render_ref, timeout):
        """Returns once a download is available for OUR creation; JobError on failure / timeout."""
        deadline = self.clock() + timeout
        located, last_nav = False, None
        while True:
            now = self.clock()
            if not located or now - last_nav >= RELOAD_EVERY:
                located = self._open_render(prompt, render_ref)
                last_nav = now
            self.check_challenge()
            if located and self._visible(S.RENDER_FAILED):
                raise JobError("sonovid.ai reported the render failed")
            if located and self._visible(S.DOWNLOAD_BUTTON):
                return
            if now >= deadline:
                what = "still rendering" if located else "creation not found in the creations list"
                raise JobError(f"render not ready after {int(timeout)} s ({what}); will look again next run",
                               keep_waiting=True)
            poll = self.cfg.poll_interval
            self.sleep(poll + self.rng.uniform(0, poll / 2))

    def download(self, dest):
        dest = Path(dest)
        ensure_dir(dest.parent)
        tmp = dest.with_name(dest.name + ".part")
        button = self._require("DOWNLOAD_BUTTON")
        href = button.get_attribute("href")
        self.pause()
        try:
            with self.page.expect_download(timeout=120_000) as info:
                button.click()
            info.value.save_as(str(tmp))
        except self._PWError:
            if not href:
                raise SelectorError("clicking selectors.DOWNLOAD_BUTTON started no download")
            url = href if href.startswith("http") else S.BASE_URL + href
            resp = self.context.request.get(url, timeout=300_000)
            if challenge.detect_status(resp.status):
                self._blocked = challenge.detect_status(resp.status)
                self.check_challenge()
            if not resp.ok:
                raise JobError(f"video download answered HTTP {resp.status}")
            tmp.write_bytes(resp.body())
        tmp.chmod(0o600)
        tmp.replace(dest)
        return dest
