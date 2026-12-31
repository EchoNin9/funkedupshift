"""JIN-16 sonovid worker: browser.SonovidSite against a FAKE page (no Playwright, no browser, no network).

The fake implements only the slice of Playwright's sync API the driver uses.
Pages are keyed by URL; each has HTML (for challenge detection) and a DOM map
{(scope_selector or None, selector): [FakeEl, ...]} using the exact selector
strings from selectors.py.
"""
import random
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.sonovid_worker import config  # noqa: E402
from scripts.sonovid_worker import selectors as S  # noqa: E402
from scripts.sonovid_worker.browser import (  # noqa: E402
    NOT_FOUND, READY, RENDERING, SonovidSite, preview_match, typing_timeout_ms)
from scripts.sonovid_worker.errors import (  # noqa: E402
    AuthError, ChallengeError, JobError, LowCreditsError, RenderFailed, SelectorError)

PROMPT = "A slow dolly shot through a rain-soaked neon city at night, reflections on the street, cinematic"
# creation ids as shown on the real cards ("ID: cmxgsxhd30207p201pxpwp9ia")
OLD = "cmoldoldold0001"
NEW = "cmnewnewnew0002"
OTHER = "cmotherother003"


class FakePWError(Exception):
    pass


class FakeEl:
    def __init__(self, text="", attrs=None, visible=True, enabled=True, on_click=None, children=None, value="",
                 on_key=None):
        self.text, self.attrs, self.visible, self.enabled, self.on_click = text, attrs or {}, visible, enabled, on_click
        self.value = value  # an input/textarea's current value (fill / press_sequentially / input_value)
        self.on_key = on_key  # on_key(el, ch) -> the text a typed key adds (a page that eats or rewrites keys)
        self.children = children  # {selector: [FakeEl]} for elements found INSIDE this one (a creation card)


class FakeLocator:
    """Lazy like Playwright: every use re-resolves (so nth(i) can point at another card after the grid changes)."""

    def __init__(self, page, key, els, text_filter=None):
        self.page, self.key, self._resolve, self.text_filter = page, key, els if callable(els) else (lambda: els), \
            text_filter

    @property
    def els(self):
        return list(self._resolve())

    @property
    def first(self):
        return FakeLocator(self.page, self.key, lambda: self.els[:1])

    def nth(self, i):
        return FakeLocator(self.page, self.key, lambda: self.els[i:i + 1])

    def filter(self, has=None, has_text=None):
        def text_ok(el, pattern):
            return pattern is None or (pattern.search(el.text) if hasattr(pattern, "search") else pattern in el.text)

        def keep(el):
            if not text_ok(el, has_text):
                return False
            if has is not None:
                kids = (el.children or {}).get(has.key[1], [])
                return any(text_ok(k, has.text_filter) for k in kids)
            return True
        return FakeLocator(self.page, self.key, lambda: [e for e in self.els if keep(e)], text_filter=has_text)

    def count(self):
        return len(self.els)

    def is_visible(self):
        els = self.els
        return bool(els) and els[0].visible

    def is_enabled(self):
        return self.els[0].enabled

    def wait_for(self, state="visible", timeout=None):
        ok = {"visible": self.is_visible, "attached": lambda: bool(self.els),
              "hidden": lambda: not self.is_visible()}[state]()
        if not ok:
            raise FakePWError(f"timeout waiting for {self.key} to be {state}")

    def _el(self):
        els = self.els
        if not els:
            raise FakePWError(f"no element for {self.key}")
        return els[0]

    def click(self):
        el = self._el()
        self.page.events.append(("click", self.key[1]))
        if el.on_click:
            el.on_click()

    def inner_text(self):
        return self._el().text

    def all_inner_texts(self):
        return [e.text for e in self.els]

    def get_attribute(self, name):
        return self._el().attrs.get(name)

    def press_sequentially(self, text, delay=None, timeout=None):
        self.page.typing.append({"text": text, "delay": delay, "timeout": timeout})
        self.page.events.append(("type", self.key[1], text))
        el = self._el()
        for ch in text:  # appends key by key, like real typing (no clear)
            el.value += el.on_key(el, ch) if el.on_key else ch

    def fill(self, text):
        self.page.events.append(("fill", self.key[1]))
        self._el().value = text

    def input_value(self):
        return self._el().value

    def press(self, key):
        self.page.events.append(("press", key))

    def locator(self, selector):
        def resolve():
            els = self.els
            if els and els[0].children is not None:
                return list(els[0].children.get(selector, []))
            return self.page._loc(selector, scope=self.key[1]).els
        return FakeLocator(self.page, (self.key[1], selector), resolve)


class FakeResponse:
    def __init__(self, status):
        self.status = status


class FakeAPIResponse:
    def __init__(self, status, body=b""):
        self.status, self._body = status, body

    @property
    def ok(self):
        return 200 <= self.status < 300

    def body(self):
        return self._body


class FakeRequest:
    """site.context.request: {url: FakeAPIResponse}; anything else answers 404."""

    def __init__(self, responses=None):
        self.responses, self.gets = responses or {}, []

    def get(self, url, timeout=None):
        self.gets.append(url)
        return self.responses.get(url, FakeAPIResponse(404))


class FakeContext:
    def __init__(self, responses=None):
        self.request = FakeRequest(responses)


class FakeDownload:
    def __init__(self, data):
        self.data = data

    def save_as(self, path):
        Path(path).write_bytes(self.data)


class FakeExpectDownload:
    def __init__(self, page):
        self.page, self.value = page, None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *rest):
        if exc_type:
            return False
        if self.page.download_bytes is None:
            raise FakePWError("no download started")
        self.value = FakeDownload(self.page.download_bytes)
        return False


class FakePage:
    def __init__(self, routes):
        self.routes = routes
        self.url = "about:blank"
        self.events = []
        self.typing = []
        self.download_bytes = None  # what a Download-button click saves; None = no download starts

    def expect_download(self, timeout=None):
        return FakeExpectDownload(self)

    def _route(self):
        return self.routes.get(self.url, {})

    def _loc(self, selector, scope=None):
        return FakeLocator(self, (scope, selector), lambda: list(self._route().get("dom", {}).get((scope, selector), [])))

    def locator(self, selector):
        return self._loc(selector)

    def goto(self, url, wait_until=None):
        self.url = url
        self.events.append(("goto", url))
        return FakeResponse(self.routes.get(url, {}).get("status", 200))

    def content(self):
        return self._route().get("html", "<html><body></body></html>")

    def wait_for_load_state(self, *a, **kw):
        pass

    def evaluate(self, js):
        self.events.append(("evaluate",))

    def screenshot(self, path, full_page=False):
        Path(path).write_bytes(b"\x89PNG fake")
        self.events.append(("screenshot", path))


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _site(tmp_path, routes, logged_in=True):
    clock = Clock()
    cfg = config.Config(state_dir=tmp_path, action_delay=(0, 0), poll_interval=30)
    site = SonovidSite(cfg, store=None, sleep=clock.sleep, rng=random.Random(0), clock=clock)
    site.page = FakePage(routes)
    site._PWError = FakePWError
    site._logged_in = logged_in
    site.context = FakeContext()
    return site


def _logged_in_dom(more=None):
    dom = {(None, S.LOGGED_IN_MARKER): [FakeEl("1,500 credits")]}
    dom.update(more or {})
    return dom


PREVIEW_CHARS = 60  # the real cards cut the prompt to ~60 chars + "..."


def video_url(cid):
    return f"https://mstream.app/seedance-{cid}.mp4"


def _card_el(cid, full, opts, opener):
    preview = full if len(full) <= PREVIEW_CHARS else full[:PREVIEW_CHARS] + "..."
    children = {
        S.CREATION_CARD_ID: [FakeEl(cid)] if cid else [],
        S.CREATION_CARD_PROMPT: [FakeEl(preview)],
        S.FULL_PROMPT_BUTTON: [FakeEl("View full prompt", on_click=opener(full))],
        S.CREATION_CARD_DOWNLOAD: [FakeEl()],
    }
    if opts.get("video", True):
        children[S.CREATION_CARD_VIDEO] = [FakeEl(attrs={"src": video_url(cid)})]
    status = " Generation failed" if opts.get("failed") else ""
    return FakeEl(f"{preview} View full prompt Dec 10, 2026{status} ID: {cid or ''}", children=children)


def _creations_list(*cards, close_works=True):
    """/creations with one card per (creation id or None, full prompt[, {"video": bool, "failed": bool}]).

    Like the real page: the card shows the prompt cut to PREVIEW_CHARS + "...";
    its "View full prompt" button opens a page-level dialog with the whole
    prompt (one <p> per paragraph), which the dialog's Close button removes.
    The card list is mutable: tests insert cards to shift the grid.
    """
    dom = _logged_in_dom()

    def close():
        if close_works:
            dom.pop((None, S.FULL_PROMPT_TEXT), None)
            dom.pop((None, S.FULL_PROMPT_CLOSE), None)

    def opener(full):
        def open_():
            dom[(None, S.FULL_PROMPT_TEXT)] = [FakeEl(par) for par in full.split("\n\n")]
            dom[(None, S.FULL_PROMPT_CLOSE)] = [FakeEl("Close", on_click=close)]
        return open_

    dom[(None, S.CREATION_CARD)] = [_card_el(c[0], c[1], c[2] if len(c) > 2 else {}, opener) for c in cards]
    dom["opener"] = opener
    return {"dom": dom}


def _insert_card(route, i, cid, full, **opts):
    dom = route["dom"]
    dom[(None, S.CREATION_CARD)].insert(i, _card_el(cid, full, opts, dom["opener"]))


def _dialog_opens(site):
    return sum(1 for e in site.page.events if e == ("click", S.FULL_PROMPT_BUTTON))


# --- submit ----------------------------------------------------------------------------
def _generator(on_click=None, after_click_dom=None):
    routes = {S.GENERATE_URL: {"dom": _logged_in_dom({
        (None, S.PROMPT_INPUT): [FakeEl()],
        (None, S.GENERATE_BUTTON): [FakeEl("Generate", on_click=on_click)],
    })}}
    return routes


def test_before_click_runs_before_generate_click_and_no_ref_is_returned(tmp_path):
    # sonovid.ai shows no page per creation (verified): submit returns None and
    # wait_for_render finds our card on /creations.
    site = _site(tmp_path, _generator())
    ref = site.submit(PROMPT, before_click=lambda: site.page.events.append(("before_click",)))
    events = [e for e in site.page.events if e[0] in ("before_click", "type") or e == ("click", S.GENERATE_BUTTON)]
    assert events == [("type", S.PROMPT_INPUT, PROMPT), ("before_click",), ("click", S.GENERATE_BUTTON)]
    assert ref is None


def test_long_prompt_typing_timeout_covers_the_typing_time(tmp_path):
    # JIN-16: a real 406-char prompt timed out at Playwright's default 30 s.
    # Budget at least 50 ms/key of Playwright overhead on top of the delay,
    # even at the lowest delay and the 2000-char prompt cap.
    long_prompt = ("x" * 99 + " ") * 20  # 2000 chars
    site = _site(tmp_path, _generator())
    site.submit(long_prompt, before_click=lambda: None)
    (typed,) = site.page.typing
    assert typed["text"] == long_prompt.strip()  # whitespace normalised: the trailing space is dropped
    assert 25 <= typed["delay"] <= 70
    assert typed["timeout"] >= len(long_prompt) * (typed["delay"] + 50) + 30_000
    assert typing_timeout_ms("x" * 2000, 25) >= 2000 * (25 + 50) + 30_000
    assert typing_timeout_ms("x" * 406, 70) >= 406 * (70 + 50) + 30_000


def test_submit_without_creation_url_returns_none(tmp_path):
    site = _site(tmp_path, _generator())
    assert site.submit(PROMPT, before_click=lambda: None) is None


def test_insufficient_credits_after_click_raises_after_before_click(tmp_path):
    routes = _generator()
    site = _site(tmp_path, routes)
    routes[S.GENERATE_URL]["dom"][(None, S.GENERATE_BUTTON)][0].on_click = (
        lambda: routes[S.GENERATE_URL]["dom"].__setitem__((None, S.INSUFFICIENT_CREDITS), [FakeEl()]))
    ran = []
    with pytest.raises(LowCreditsError):
        site.submit(PROMPT, before_click=lambda: ran.append(1))
    assert ran == [1]


def test_missing_generate_button_is_ui_changed_and_before_click_never_runs(tmp_path):
    routes = _generator()
    del routes[S.GENERATE_URL]["dom"][(None, S.GENERATE_BUTTON)]
    ran = []
    with pytest.raises(SelectorError):
        _site(tmp_path, routes).submit(PROMPT, before_click=lambda: ran.append(1))
    assert ran == []


def _prompt_box(routes):
    return routes[S.GENERATE_URL]["dom"][(None, S.PROMPT_INPUT)][0]


def test_prompt_box_is_cleared_first_and_leftover_text_is_not_kept(tmp_path):
    routes = _generator()
    _prompt_box(routes).value = "a half-typed draft from an earlier run "
    site = _site(tmp_path, routes)
    clicked = []
    site.submit(PROMPT, before_click=lambda: clicked.append(1))
    assert _prompt_box(routes).value == PROMPT and clicked == [1]
    kinds = [e[0] for e in site.page.events if e[1:2] == (S.PROMPT_INPUT,)]
    assert kinds == ["click", "fill", "type"]  # focused, cleared, then typed


@pytest.mark.parametrize("raw", [PROMPT.replace(", ", ",\n"), PROMPT.replace(" ", "\t"),
                                 "  " + PROMPT.replace(" ", "  \n ") + "\n", PROMPT + "\r\n"])
def test_newlines_and_tabs_are_never_typed(tmp_path, raw):
    # a typed "\n" is Enter (may submit a partial prompt before the ledger records it), "\t" is Tab
    routes = _generator()
    site = _site(tmp_path, routes)
    site.submit(raw, before_click=lambda: None)
    (typed,) = site.page.typing
    assert typed["text"] == " ".join(raw.split()) == PROMPT
    assert not any(c in typed["text"] for c in "\n\r\t")
    assert _prompt_box(routes).value == PROMPT


@pytest.mark.parametrize("on_key", [
    lambda el, ch: "" if ch == "q" else ch,               # the page dropped keys
    lambda el, ch: ch.upper() if ch == "a" else ch,       # ... or rewrote them
    lambda el, ch: ch if len(el.value) < 50 else "",      # ... or cut the prompt (a maxlength)
])
def test_prompt_box_not_holding_the_exact_prompt_never_clicks_generate(tmp_path, on_key):
    routes = _generator()
    _prompt_box(routes).on_key = on_key
    site = _site(tmp_path, routes)
    ran = []
    with pytest.raises(JobError, match="Generate not clicked"):
        site.submit(PROMPT + " quiet", before_click=lambda: ran.append(1))
    assert ran == [] and ("click", S.GENERATE_BUTTON) not in site.page.events


def test_unreadable_prompt_box_never_clicks_generate(tmp_path):
    routes = _generator()
    site = _site(tmp_path, routes)

    def broken(self):
        raise FakePWError("detached")
    ran = []
    original = FakeLocator.input_value
    FakeLocator.input_value = broken
    try:
        with pytest.raises(JobError, match="unreadable"):
            site.submit(PROMPT, before_click=lambda: ran.append(1))
    finally:
        FakeLocator.input_value = original
    assert ran == [] and ("click", S.GENERATE_BUTTON) not in site.page.events


# --- credit balance element --------------------------------------------------------------
def test_read_credits_ignores_a_header_plan_label(tmp_path):
    # only LOGGED_IN_MARKER's header fallback matches (a plan label): logged in, but the balance is unreadable
    routes = {S.GENERATE_URL: {"dom": {(None, S.LOGGED_IN_MARKER): [FakeEl("Plus 7,500 credits per month")]}}}
    site = _site(tmp_path, routes)
    site.page.url = S.GENERATE_URL
    assert site.is_logged_in()
    with pytest.raises(SelectorError, match="CREDIT_BALANCE"):
        site.read_credits()
    assert site.read_credit_allowance() is None


@pytest.mark.parametrize("text,value", [("1,250 credits", 1250), ("750 / 7,500 credits", 750),
                                        ("7,500 credits per month", None), ("-50 credits", None),
                                        ("Plus 7,500 credits monthly \u00b7 300 credits", None),
                                        ("1,250 left of 7,500 credits", None), ("7,500 / 750 credits", None)])
def test_read_credits_from_the_balance_element(tmp_path, text, value):
    routes = {S.GENERATE_URL: {"dom": {(None, S.CREDIT_BALANCE): [FakeEl(text)]}}}
    site = _site(tmp_path, routes)
    site.page.url = S.GENERATE_URL
    if value is None:
        with pytest.raises(SelectorError, match="unreadable"):
            site.read_credits()
    else:
        assert site.read_credits() == value


# --- finding OUR render (cards on /creations) --------------------------------------------
@pytest.mark.parametrize("preview, want, expected", [
    ("a short prompt", "a short prompt", (True, False)),          # not cut: must be equal
    ("a short prompt", "a short prompt, longer", (False, False)),
    ("vertical 9:16, a dark room lit only...", "vertical 9:16, a dark room lit only by a monitor", (True, True)),
    ("vertical 9:16, a dark room lit only\u2026", "vertical 9:16, a dark room lit only by a monitor", (True, True)),
    ("vertical 9:16, a bright room...", "vertical 9:16, a dark room lit only by a monitor", (False, True)),
    ("...", "anything", (False, True)),
])
def test_preview_match(preview, want, expected):
    assert preview_match(preview, want) == expected


def test_find_card_skips_preexisting_and_prefix_only_matches(tmp_path):
    prefix_only = PROMPT[:70] + " but a totally different ending"
    routes = {S.CREATIONS_URL: _creations_list((OTHER, prefix_only), (NEW, "  " + PROMPT.upper()), (OLD, PROMPT))}
    site = _site(tmp_path, routes)
    cid, card = site._find_card(PROMPT, None, exclude_refs=[OLD])
    assert cid == NEW
    # same 60-char preview: the full prompt is read from the dialog (closed again);
    # the excluded OLD card is skipped without opening its dialog
    assert _dialog_opens(site) == 2
    assert (None, S.FULL_PROMPT_TEXT) not in routes[S.CREATIONS_URL]["dom"]


def test_short_prompt_matches_on_the_preview_without_opening_the_dialog(tmp_path):
    short = "neon cat, 5 s"
    site = _site(tmp_path, {S.CREATIONS_URL: _creations_list((NEW, short), (OTHER, "something else"))})
    assert site._find_card(short, None)[0] == NEW
    assert _dialog_opens(site) == 0


def test_find_card_ambiguous_is_ui_changed(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((NEW, PROMPT), (OTHER, PROMPT))}
    with pytest.raises(SelectorError) as e:
        _site(tmp_path, routes)._find_card(PROMPT, None, exclude_refs=[])
    assert "cannot tell which creation is ours" in str(e.value)


def test_find_card_without_id_is_ambiguous(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((None, PROMPT))}
    with pytest.raises(SelectorError):
        _site(tmp_path, routes)._find_card(PROMPT, None)


def test_matching_creations_lists_existing_ids(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((OLD, PROMPT), (OTHER, "something else"))}
    assert _site(tmp_path, routes).matching_creations(PROMPT) == [OLD]


def test_wait_for_render_ready_via_saved_id_without_reading_prompts(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((OTHER, PROMPT), (NEW, "whatever the card says"))}
    site = _site(tmp_path, routes)
    assert site.wait_for_render(PROMPT, NEW, timeout=900) == (READY, NEW)
    assert _dialog_opens(site) == 0


def test_wait_for_render_found_by_prompt(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((NEW, PROMPT), (OLD, PROMPT))}
    assert _site(tmp_path, routes).wait_for_render(PROMPT, None, 900, exclude_refs=[OLD]) == (READY, NEW)


def test_legacy_url_ref_falls_back_to_the_prompt(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((NEW, PROMPT))}
    site = _site(tmp_path, routes)
    assert site.wait_for_render(PROMPT, S.BASE_URL + "/creations/x", 900) == (READY, NEW)


def test_wait_for_render_failed_on_our_card(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((NEW, PROMPT, {"video": False, "failed": True}))}
    with pytest.raises(RenderFailed):
        _site(tmp_path, routes).wait_for_render(PROMPT, NEW, timeout=900)


def test_status_checks_are_scoped_to_our_card(tmp_path):
    # another card failed / has a video: neither is ours
    routes = {S.CREATIONS_URL: _creations_list(
        (OTHER, "another prompt", {"failed": True}), (OLD, "an old one"), (NEW, PROMPT, {"video": False}))}
    assert _site(tmp_path, routes).wait_for_render(PROMPT, NEW, timeout=300) == (RENDERING, NEW)


def test_failure_words_in_the_prompt_are_not_a_failed_render(tmp_path):
    prompt = "An AI whose generation failed spectacularly, glitch art, 5 s"
    routes = {S.CREATIONS_URL: _creations_list((NEW, prompt, {"video": False}))}
    assert _site(tmp_path, routes).wait_for_render(prompt, NEW, timeout=60) == (RENDERING, NEW)


def test_our_card_is_tracked_by_id_when_a_new_card_lands_on_top(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((NEW, PROMPT, {"video": False}), (OLD, "old one"))}
    site = _site(tmp_path, routes)
    cid, card = site._find_card(PROMPT, None)
    assert cid == NEW
    _insert_card(routes[S.CREATIONS_URL], 0, OTHER, "someone else's", failed=True)  # grid shifts by one
    assert site._card_id(card) == NEW
    assert not site._card_failed(card)
    assert site._card_video_src(card) is None


def test_download_after_the_grid_shifts_still_fetches_our_video(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((NEW, PROMPT), (OLD, "old one"))}
    site = _site(tmp_path, routes)
    assert site.wait_for_render(PROMPT, None, 60)[0] == READY
    _insert_card(routes[S.CREATIONS_URL], 0, OTHER, "someone else's")
    site.context.request.responses[video_url(NEW)] = FakeAPIResponse(200, b"ours")
    site.context.request.responses[video_url(OTHER)] = FakeAPIResponse(200, b"NOT ours")
    assert site.download(tmp_path / "v.mp4").read_bytes() == b"ours"


def test_legacy_url_excludes_still_exclude(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((NEW, PROMPT), (OLD, PROMPT))}
    site = _site(tmp_path, routes)
    assert site._find_card(PROMPT, None, exclude_refs=[S.BASE_URL + "/creations/" + OLD])[0] == NEW


def test_unnameable_legacy_exclude_with_a_match_is_ambiguous(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((NEW, PROMPT))}
    with pytest.raises(SelectorError):
        _site(tmp_path, routes)._find_card(PROMPT, None, exclude_refs=[S.BASE_URL + "/creations/x"])


def test_legacy_url_render_ref_resolves_to_its_id(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((OTHER, PROMPT), (NEW, "anything"))}
    site = _site(tmp_path, routes)
    assert site.wait_for_render(PROMPT, S.BASE_URL + "/creations/" + NEW + "/", 60) == (READY, NEW)
    assert _dialog_opens(site) == 0


def test_multi_paragraph_full_prompt_is_read_whole(tmp_path):
    prompt = PROMPT + "\n\nSecond paragraph: slow push-in."
    routes = {S.CREATIONS_URL: _creations_list((NEW, prompt))}
    assert _site(tmp_path, routes)._find_card(prompt, None)[0] == NEW


def test_dialog_that_does_not_close_is_ui_changed(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((NEW, PROMPT), close_works=False)}
    with pytest.raises(SelectorError) as e:
        _site(tmp_path, routes)._find_card(PROMPT, None)
    assert "View full prompt" in str(e.value)


def test_two_elements_for_our_id_stop_instead_of_picking_one(tmp_path):
    # e.g. a wrapper element that also matches CREATION_CARD: never guess
    routes = {S.CREATIONS_URL: _creations_list((NEW, PROMPT), (NEW, "a wrapper or a second card"))}
    with pytest.raises(SelectorError) as e:
        _site(tmp_path, routes).wait_for_render(PROMPT, NEW, timeout=60)
    assert "2 elements" in str(e.value)


def test_card_still_generating_with_a_preview_video_is_not_ready(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((NEW, PROMPT))}
    card = routes[S.CREATIONS_URL]["dom"][(None, S.CREATION_CARD)][0]
    card.text += " Generating..."
    assert _site(tmp_path, routes).wait_for_render(PROMPT, NEW, timeout=60) == (RENDERING, NEW)


def test_protocol_relative_video_src_is_fetched_over_https(tmp_path):
    site = _ready_site(tmp_path)
    card = site.page.routes[S.CREATIONS_URL]["dom"][(None, S.CREATION_CARD)][1]
    card.children[S.CREATION_CARD_VIDEO][0].attrs["src"] = "//mstream.app/x.mp4"
    site.context.request.responses["https://mstream.app/x.mp4"] = FakeAPIResponse(200, b"ok")
    assert site.download(tmp_path / "v.mp4").read_bytes() == b"ok"


def test_wait_for_render_times_out_rendering_and_polls_politely(tmp_path):
    site = _site(tmp_path, {S.CREATIONS_URL: _creations_list((NEW, PROMPT, {"video": False}))})
    assert site.wait_for_render(PROMPT, NEW, timeout=900) == (RENDERING, NEW)
    gotos = [e for e in site.page.events if e[0] == "goto"]
    assert 5 <= len(gotos) <= 10  # reloads about every RELOAD_EVERY s, not on every poll
    assert site.clock() >= 900


def test_wait_for_render_not_found(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((OLD, PROMPT))}
    assert _site(tmp_path, routes).wait_for_render(PROMPT, None, 300, exclude_refs=[OLD]) == (NOT_FOUND, None)


def test_wait_for_render_not_found_by_id_with_other_readable_cards(tmp_path):
    routes = {S.CREATIONS_URL: _creations_list((OTHER, "something else"))}
    assert _site(tmp_path, routes).wait_for_render(PROMPT, NEW, 300) == (NOT_FOUND, NEW)


@pytest.mark.parametrize("break_it", [
    lambda dom: dom.__setitem__((None, S.CREATION_CARD), []),                       # CREATION_CARD matches nothing
    lambda dom: [c.children.__setitem__(S.CREATION_CARD_ID, []) for c in dom[(None, S.CREATION_CARD)]],
    lambda dom: [c.children.__setitem__(S.CREATION_CARD_PROMPT, []) for c in dom[(None, S.CREATION_CARD)]],
])
@pytest.mark.parametrize("ref", [None, NEW])
def test_no_readable_card_on_creations_is_ui_changed_not_not_found(tmp_path, break_it, ref):
    # we submitted a creation, so an empty / unreadable /creations means a selector broke: "not found"
    # would let every later idea be submitted (and paid for) with no render ever found
    routes = {S.CREATIONS_URL: _creations_list((OTHER, "something else"), (OLD, PROMPT))}
    break_it(routes[S.CREATIONS_URL]["dom"])
    with pytest.raises(SelectorError, match="no card there shows an ID and a prompt|cannot tell which creation"):
        _site(tmp_path, routes).wait_for_render(PROMPT, ref, 300)


# --- download ------------------------------------------------------------------------------
def _ready_site(tmp_path, **opts):
    site = _site(tmp_path, {S.CREATIONS_URL: _creations_list((OTHER, "other"), (NEW, PROMPT, opts))})
    assert site.wait_for_render(PROMPT, NEW, timeout=60)[0] == (READY if opts.get("video", True) else RENDERING)
    return site


def test_download_fetches_our_cards_video_src(tmp_path):
    site = _ready_site(tmp_path)
    site.context.request.responses[video_url(NEW)] = FakeAPIResponse(200, b"MP4 bytes")
    dest = site.download(tmp_path / "downloads" / "idea.mp4")
    assert dest.read_bytes() == b"MP4 bytes"
    assert oct(dest.stat().st_mode & 0o777) == "0o600"
    assert site.context.request.gets == [video_url(NEW)]  # ours, not the other card's
    assert not (tmp_path / "downloads" / "idea.mp4.part").exists()


def test_download_falls_back_to_the_download_button(tmp_path):
    site = _ready_site(tmp_path)
    site.context.request.responses[video_url(NEW)] = FakeAPIResponse(403)  # video host refused: not a challenge
    site.page.download_bytes = b"from the button"
    assert site.download(tmp_path / "v.mp4").read_bytes() == b"from the button"
    assert ("click", S.CREATION_CARD_DOWNLOAD) in site.page.events


def test_download_with_no_video_and_no_download_is_a_job_error(tmp_path):
    site = _ready_site(tmp_path)  # request answers 404, button starts no download
    with pytest.raises(JobError):
        site.download(tmp_path / "v.mp4")
    assert not (tmp_path / "v.mp4").exists()


def test_download_before_ready_is_refused(tmp_path):
    with pytest.raises(SelectorError):
        _site(tmp_path, {}).download(tmp_path / "v.mp4")


# --- challenge / login wall ----------------------------------------------------------------
def test_challenge_page_stops_with_screenshot(tmp_path):
    routes = {S.GENERATE_URL: {"html": '<html><body><div class="cf-turnstile"></div></body></html>',
                               "dom": _logged_in_dom()}}
    site = _site(tmp_path, routes)
    with pytest.raises(ChallengeError) as e:
        site.goto(S.GENERATE_URL)
    assert e.value.screenshot and Path(e.value.screenshot).exists()
    assert ("evaluate",) in site.page.events  # password fields cleared before the screenshot


@pytest.mark.parametrize("status", [403, 429])
def test_blocked_status_stops(tmp_path, status):
    site = _site(tmp_path, {S.CREATIONS_URL: {"status": status, "dom": _logged_in_dom()}})
    with pytest.raises(ChallengeError):
        site.goto(S.CREATIONS_URL)


def test_challenge_element_stops(tmp_path):
    dom = _logged_in_dom({(None, S.CHALLENGE_SELECTORS[0]): [FakeEl()]})
    with pytest.raises(ChallengeError):
        _site(tmp_path, {S.CREATIONS_URL: {"dom": dom}}).goto(S.CREATIONS_URL)


def test_login_wall_mid_run_is_auth_with_screenshot(tmp_path):
    site = _site(tmp_path, {S.CREATIONS_URL: {"dom": {(None, S.LOGIN_EMAIL_INPUT): [FakeEl()]}}})
    with pytest.raises(AuthError) as e:
        site.goto(S.CREATIONS_URL)
    assert "login wall" in str(e.value)
    assert any(ev[0] == "screenshot" for ev in site.page.events)


def test_missing_credits_behind_login_wall_is_auth_not_ui_changed(tmp_path):
    site = _site(tmp_path, {S.GENERATE_URL: {"dom": {(None, S.LOGIN_OPEN_BUTTON): [FakeEl("Sign in")]}}})
    site.page.url = S.GENERATE_URL
    with pytest.raises(AuthError):
        site.read_credits()


def test_missing_credits_without_login_wall_is_ui_changed(tmp_path):
    site = _site(tmp_path, {S.GENERATE_URL: {"dom": {}}})
    site.page.url = S.GENERATE_URL
    with pytest.raises(SelectorError):
        site.read_credits()


def test_login_form_before_login_is_not_a_wall(tmp_path):
    site = _site(tmp_path, {S.LOGIN_URL: {"dom": {(None, S.LOGIN_EMAIL_INPUT): [FakeEl()]}}}, logged_in=False)
    site.goto(S.LOGIN_URL)  # no AuthError: we are on the way to log in


def test_read_credits(tmp_path):
    site = _site(tmp_path, {S.GENERATE_URL: {"dom": {(None, S.CREDIT_BALANCE): [FakeEl("1,250 credits")]}}})
    site.page.url = S.GENERATE_URL
    assert site.read_credits() == 1250


def test_read_credit_allowance(tmp_path):
    site = _site(tmp_path, {S.GENERATE_URL: {"dom": {(None, S.CREDIT_BALANCE): [FakeEl("750 / 7,500 credits")]}}})
    site.page.url = S.GENERATE_URL
    assert site.read_credits() == 750 and site.read_credit_allowance() == 7500


def test_read_credits_usage_text_is_unreadable(tmp_path):
    # "Used 6,750 / 7,500 credits" must never become balance 6750 / allowance 7500
    site = _site(tmp_path, {S.GENERATE_URL: {"dom": {(None, S.CREDIT_BALANCE): [FakeEl("Used 6,750 / 7,500 credits")]}}})
    site.page.url = S.GENERATE_URL
    with pytest.raises(SelectorError):
        site.read_credits()
    assert site.read_credit_allowance() is None


def test_read_credit_allowance_absent_is_none_not_an_error(tmp_path):
    site = _site(tmp_path, {S.GENERATE_URL: {"dom": {(None, S.CREDIT_BALANCE): [FakeEl("1,250 credits")]}}})
    site.page.url = S.GENERATE_URL
    assert site.read_credit_allowance() is None
    site.page.url = "about:blank"  # element gone
    assert site.read_credit_allowance() is None


@pytest.mark.parametrize("allow_login", [True, False])  # run / healthcheck
def test_expired_session_without_sonovid_login_is_auth_with_the_interactive_command(tmp_path, allow_login):
    site = _site(tmp_path, {S.GENERATE_URL: {"dom": {(None, S.LOGIN_OPEN_BUTTON): [FakeEl("Sign in")]}}},
                 logged_in=False)
    site.is_logged_in = lambda timeout_ms=0: site._visible(S.LOGGED_IN_MARKER)  # no 10 s wait on the fake
    assert site.cfg.login is None
    with pytest.raises(AuthError) as e:
        site.ensure_session(allow_login=allow_login)
    msg = str(e.value)
    assert "python -m scripts.sonovid_worker login --interactive" in msg
    assert str(tmp_path) in msg and "SONOVID_STATE_DIR" in msg and "\n" not in msg
    assert not any(ev[0] in ("type", "fill") for ev in site.page.events)  # never tried to log in
