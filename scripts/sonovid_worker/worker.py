"""Job loop: one sonovid request at a time, resumable via the ledger.

    list requests -> (per idea) credits check -> submit -> wait for render
    -> download -> validate mp4 -> upload-url -> S3 POST -> confirm

Credits are only ever spent by `submit`, and a job is only submitted when
the ledger says SUBMIT (new idea, or sonovid.ai reported OUR render failed).
Anything that goes wrong after a paid render keeps the job at its step or
flags it `needsAttention`; see ledger.py.

`site` is a SonovidSite (browser.py) or a test fake with the same methods.
"""
import logging
import random
import re
import time
from pathlib import Path
from urllib.parse import quote

from . import ledger as L
from . import selectors as S
from .browser import READY, RENDERING
from .config import resolve_credit_floor
from .errors import EXIT_OK, ApiError, JobError, LowCreditsError, PromptNotTyped, RenderFailed, SelectorError
from .video import validate_mp4

log = logging.getLogger("sonovid_worker")

# Mirrors src/lambda/content/media.py (MAX_DESCRIPTION / MAX_DESCRIPTION_ENCODED);
# test_sonovid_worker.py checks describe() against media.validateUploadRequest itself.
MAX_DESCRIPTION = 300
MAX_DESCRIPTION_ENCODED = 1200
MAX_DOWNLOAD_ATTEMPTS = 3
# API answers that concern one job only (the run carries on with the next job)
JOB_LEVEL_API = (400, 404, 409, 413)
# ... of which these will not fix themselves: flag the job for the owner
NEEDS_ATTENTION_API = (400, 404, 413)
# Flags (ledger "flag") for failures that may hit every job, not just one. One such idea is
# flagged and the queue moves on; with PAUSE_AFTER_FLAGS of them unresolved, no NEW idea is
# submitted (credits) until the owner looks. In-flight jobs keep running.
FLAG_NOT_FOUND, FLAG_PROMPT_NOT_TYPED = "not_found", "prompt_not_typed"
PAUSING_FLAGS = (FLAG_NOT_FOUND, FLAG_PROMPT_NOT_TYPED)
PAUSE_AFTER_FLAGS = 2


_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def is_uuid(value):
    """True for a canonical 8-4-4-4-12 hex UUID string (the Content API's ideaId)."""
    return isinstance(value, str) and _UUID_RE.fullmatch(value) is not None


def _fits(text):
    return len(text) <= MAX_DESCRIPTION and len(quote(text, safe="")) <= MAX_DESCRIPTION_ENCODED


def describe(req, prompt=None):
    """Media description within the server's 300-char AND 1,200-byte-encoded limits."""
    prompt = prompt or req["sonovidPrompt"]
    title = (req.get("title") or "").strip()
    text = f"sonovid.ai clip for \"{title}\": {prompt}" if title else f"sonovid.ai clip: {prompt}"
    text = " ".join(text.split())
    if _fits(text):
        return text
    cut = text[:MAX_DESCRIPTION - 1]
    while cut and not _fits(cut.rstrip() + "…"):
        cut = cut[:-1]
    return cut.rstrip() + "…"


def check_credit_floor(credits, floor, cost=None, label=None):
    """Raise unless a submission keeps the balance at or above `floor`.

    With a known per-render `cost`, the balance AFTER the render must stay >= floor;
    otherwise the balance itself must be >= floor. `label` describes the floor in the message.
    """
    if credits is None:
        raise SelectorError("credit balance unreadable; nothing submitted")
    label = label or f"floor {floor}"
    hint = ("Top up sonovid.ai, or change SONOVID_CREDIT_RESERVE_PCT / SONOVID_CREDIT_ALLOWANCE "
            "(or SONOVID_CREDIT_FLOOR).")
    if cost:
        if credits - cost < floor:
            raise LowCreditsError(f"credit balance {credits} minus one render ({cost}) would go below the reserve "
                                  f"({label}); nothing submitted. {hint}")
    elif credits < floor:
        raise LowCreditsError(f"credit balance {credits} is below the reserve ({label}); nothing submitted. {hint}")


def credit_floor_for(cfg, site, balance=None):
    """Resolve the floor; reads the plan allowance from the UI only when no absolute floor is set.

    With `balance`, a balance above the allowance stops with exit 2 (Plus default) or logs a WARNING.
    """
    ui_allowance = None
    if cfg.credit_floor is None and hasattr(site, "read_credit_allowance"):
        ui_allowance = site.read_credit_allowance()
    return resolve_credit_floor(cfg, ui_allowance, balance)


class Worker:
    def __init__(self, cfg, api, ledger, site_factory, sleep=time.sleep, rng=None, validate=validate_mp4):
        self.cfg = cfg
        self.api = api
        self.ledger = ledger
        self.site_factory = site_factory
        self.sleep = sleep
        self.rng = rng or random.Random()
        self.validate = validate
        self._floor = None  # resolved once per run, on the first submission check
        self._listed = None  # idea ids the API lists this run (flags on others are resolved)

    def _check_credits(self, site, credits):
        """Before any submission: keep the reserve (exit 5) or stop on an unknown allowance (exit 2)."""
        if credits is None:
            check_credit_floor(None, 0)  # unreadable -> exit 6
        if self._floor is None:
            self._floor = credit_floor_for(self.cfg, site, credits)
        cost = self.cfg.credits_per_render
        log.info("credit balance %d (%s%s)", credits, self._floor.describe(),
                 f"; one render costs {cost}" if cost else "")
        check_credit_floor(credits, self._floor.floor, cost, self._floor.describe())

    def _plan(self, requests, max_jobs, dry_run=False):
        work = []
        for req in requests:
            idea = req["ideaId"]
            if not is_uuid(idea):  # never takes a job slot, never reaches a path or a submission
                log.warning("ideaId %r is not a UUID; skipped", str(idea)[:40])
                continue
            action = self.ledger.next_action(idea)
            job = self.ledger.get(idea) or {}
            if action == L.SKIP_EXHAUSTED:
                log.warning("idea %s: sonovid.ai failed the render %d time(s); giving up (last error: %s). Delete "
                            "its entry from ledger.json to allow another paid try.", idea, job.get("attempts", 0),
                            job.get("lastError"))
                if not dry_run:
                    self._drop_file(idea)
            elif action == L.SKIP_ATTENTION:
                log.warning("idea %s: needs manual action, skipped: %s (see README, 'Needs attention')",
                            idea, job.get("needsAttention"))
            elif action == L.SKIP_DONE:
                log.warning("idea %s: ledger says attached but the API still lists it; skipping", idea)
            else:
                work.append((req, action))
        # finish in-flight jobs (credits already spent) before starting new ones
        work.sort(key=lambda w: w[1] == L.SUBMIT)
        return work[:max_jobs]

    def run(self, dry_run=False, max_jobs=None):
        max_jobs = max_jobs or self.cfg.max_jobs
        self._floor = None
        requests = self.api.list_sonovid_requests(self.cfg.account_id or None)
        log.info("%d sonovid request(s) waiting", len(requests))
        self._listed = {r["ideaId"] for r in requests}
        work = self._plan(requests, max_jobs, dry_run)
        held = []
        if self._submissions_paused() and not dry_run:  # don't even open the browser just to hold every job
            held = [r["ideaId"] for r, action in work if action == L.SUBMIT]
            work = [w for w in work if w[1] != L.SUBMIT]
        if not work and not held:
            log.info("nothing to do")
            return EXIT_OK
        failures, attempted = [], 0
        if work:
            attempted = self._run_jobs(work, dry_run, failures, held)
        problems = []
        if failures:
            problems.append(f"{len(failures)} of {attempted} job(s) failed: " + " | ".join(failures))
        if held:
            problems.append(f"new submissions paused, {len(held)} idea(s) not submitted: " + self._pause_reason())
            log.warning("%s", problems[-1])
        if problems:
            raise JobError(" || ".join(problems))
        return EXIT_OK

    def _pausing_flags(self):
        """Listed ideas flagged for a failure that may hit EVERY job (not found / prompt not typed), unresolved.

        An idea the API no longer lists (attached by hand) no longer counts."""
        listed = getattr(self, "_listed", None)
        return sorted(idea for idea, job in self.ledger.jobs.items()
                      if job.get("needsAttention") and job.get("flag") in PAUSING_FLAGS
                      and (listed is None or idea in listed))

    def _submissions_paused(self):
        return len(self._pausing_flags()) >= PAUSE_AFTER_FLAGS

    def _pause_reason(self):
        flagged = self._pausing_flags()
        return (f"{len(flagged)} ideas are flagged as not found on /creations or prompt not typed "
                f"({', '.join(flagged)}), so the matching or typing may be broken for every job. Check "
                "/creations and selectors.py, then delete their needsAttention (and renderMisses for not "
                "found) in ledger.json (README, 'Needs attention')")

    def _run_jobs(self, work, dry_run, failures, held):
        """Process `work` in one browser session; returns how many jobs were attempted (not held)."""
        attempted = 0
        with self.site_factory() as site:
            site.ensure_session()
            for req, action in work:
                idea = req["ideaId"]
                if action == L.SUBMIT and not dry_run and self._submissions_paused():  # tipped earlier this run
                    held.append(idea)
                    continue
                if attempted:
                    self.sleep(self.rng.uniform(*self.cfg.job_delay))
                attempted += 1
                try:
                    if dry_run:
                        self.preview(site, req)
                    else:
                        self.process(site, req)
                except JobError as e:
                    failures.append(f"{idea}: {e}")
                    log.warning("idea %s: %s", idea, e)
                except ApiError as e:
                    if e.status not in JOB_LEVEL_API:
                        raise
                    failures.append(f"{idea}: {e}")
                    log.warning("idea %s: API rejected the clip: %s", idea, e)
        return attempted

    # --- dry run: read-only -----------------------------------------------------
    def preview(self, site, req):
        """Reads credits and logs the next step. No submit, no waiting, no download, no ledger write."""
        idea = req["ideaId"]
        action = self.ledger.next_action(idea)
        credits = site.read_credits()
        if action == L.SUBMIT and self._submissions_paused():
            log.warning("[dry-run] idea %s: would NOT submit: new submissions paused (%s); credits %d",
                        idea, self._pause_reason(), credits)
        elif action == L.SUBMIT:
            self._check_credits(site, credits)
            attempt = int((self.ledger.get(idea) or {}).get("attempts", 0)) + 1
            log.info("[dry-run] idea %s: would submit a %d-char prompt (attempt %d/%d); credits %d",
                     idea, len(req["sonovidPrompt"]), attempt, self.cfg.max_attempts, credits)
        else:
            log.info("[dry-run] idea %s: would resume at step %s; credits %d", idea, action, credits)

    # --- one job -----------------------------------------------------------
    def process(self, site, req):
        idea = req["ideaId"]
        if not is_uuid(idea):  # _plan skips these; it names the download file, so check again here
            raise JobError(f"ideaId {str(idea)[:40]!r} is not a UUID; skipped, nothing submitted")
        action = self.ledger.next_action(idea)
        credits = site.read_credits()
        log.info("idea %s: next step %s; credit balance %s", idea, action, credits)

        if action == L.SUBMIT:
            self._submit(site, req, credits)
            action = L.AWAIT_RENDER

        if action in (L.AWAIT_RENDER, L.DOWNLOAD):
            if not self._await_render(site, idea):
                return  # still rendering / not listed yet: look again next run
            if action == L.AWAIT_RENDER:
                self.ledger.update(idea, L.RENDERED, lastError=None)
            action = L.DOWNLOAD

        if action == L.DOWNLOAD:
            self._download(site, idea)
            action = L.UPLOAD

        if action == L.UPLOAD:
            self._upload(idea, req)
        self._confirm(idea, req)

    def _submit(self, site, req, credits):
        idea, prompt = req["ideaId"], req["sonovidPrompt"]
        self._check_credits(site, credits)
        msg, typed = None, len(" ".join(prompt.split()))  # what submit() types: whitespace collapsed
        if typed > S.PROMPT_MAX_CHARS:
            msg = f"sonovidPrompt is {typed} chars; sonovid.ai accepts at most {S.PROMPT_MAX_CHARS}"
        elif typed < S.PROMPT_MIN_CHARS:
            msg = f"sonovidPrompt is blank or under {S.PROMPT_MIN_CHARS} chars (sonovid.ai's minimum)"
        if msg:
            self.ledger.update(idea, needsAttention=msg, lastError=msg)
            raise JobError(msg + " (nothing submitted)")
        exclude = site.matching_creations(prompt)
        before = self.ledger.snapshot(idea)
        clicked = []

        def mark():
            self.ledger.mark_submitted(idea, prompt, exclude)
            clicked.append(True)

        attempt = int((before or {}).get("attempts", 0)) + 1
        log.info("idea %s: submitting prompt (attempt %d/%d)", idea, attempt, self.cfg.max_attempts)
        try:
            ref = site.submit(prompt, before_click=mark)
        except LowCreditsError:
            if clicked:  # sonovid refused after the click: no render, no credits spent
                self.ledger.restore(idea, before)
            raise
        except PromptNotTyped as e:
            # not clicked, nothing spent; the page rewrites or cuts the prompt (maxlength, auto-format?),
            # so it would fail the same way every run: flag it instead of taking a job slot forever
            self.ledger.update(idea, needsAttention=str(e), lastError=str(e), flag=FLAG_PROMPT_NOT_TYPED)
            raise
        if ref:
            self.ledger.update(idea, renderRef=ref)

    def _await_render(self, site, idea):
        """True when our render is downloadable. Never leads to a new submission except RenderFailed."""
        job = self.ledger.get(idea)
        try:
            status, ref = site.wait_for_render(job["prompt"], job.get("renderRef"), self.cfg.render_timeout,
                                               exclude_refs=job.get("excludeRefs") or [])
        except RenderFailed as e:
            self.ledger.update(idea, L.FAILED, lastError=str(e))
            left = self.cfg.max_attempts - int(job.get("attempts", 0))
            raise JobError(f"{e}; {'will submit again next run' if left > 0 else 'no attempts left'}") from None
        if ref and ref != job.get("renderRef"):
            self.ledger.update(idea, renderRef=ref)
        if status == READY:
            return True
        cap = self.cfg.max_render_waits
        if status == RENDERING:
            waits = int(job.get("renderWaits") or 0) + 1
            if waits >= cap:
                msg = f"render still not finished after {waits} runs ({ref})"
                self.ledger.update(idea, renderWaits=waits, needsAttention=msg, lastError=msg)
                raise JobError(msg + "; not resubmitting. Check it on sonovid.ai")
            self.ledger.update(idea, renderWaits=waits)
            log.info("idea %s: still rendering (%d/%d); will check again next run", idea, waits, cap)
            return False
        misses = int(job.get("renderMisses") or 0) + 1
        if misses >= cap:
            # Flag it (like a stuck render) so later runs skip it: in-flight jobs go first, so an
            # unflagged miss would hold up every other idea forever.
            msg = (f"our creation was not found on /creations after {misses} runs (selectors.CREATION_CARD / "
                   "CREATION_CARD_PROMPT / FULL_PROMPT_TEXT?)")
            self.ledger.update(idea, renderMisses=misses, needsAttention=msg, lastError=msg, flag=FLAG_NOT_FOUND)
            raise JobError(msg + "; it stays 'submitted', not resubmitting. Check /creations by hand")
        self.ledger.update(idea, renderMisses=misses, lastError="our creation is not listed on /creations yet")
        log.info("idea %s: our creation is not listed yet (%d/%d); will look again next run", idea, misses, cap)
        return False

    def _download(self, site, idea):
        job = self.ledger.get(idea)
        dest = Path(self.cfg.state_dir) / "downloads" / f"{idea}.mp4"
        site.download(dest)
        try:
            size = self.validate(dest)
        except JobError as e:
            dest.unlink(missing_ok=True)
            n = int(job.get("downloadAttempts") or 0) + 1
            if n >= MAX_DOWNLOAD_ATTEMPTS:
                msg = f"download was not a valid MP4 {n} times: {e}"
                self.ledger.update(idea, L.RENDERED, downloadAttempts=n, needsAttention=msg, lastError=msg)
                raise JobError(msg + "; not resubmitting") from None
            self.ledger.update(idea, L.RENDERED, downloadAttempts=n, lastError=str(e))
            raise JobError(f"{e}; will download again next run ({n}/{MAX_DOWNLOAD_ATTEMPTS})") from None
        self.ledger.update(idea, L.DOWNLOADED, file=str(dest), size=size, lastError=None)
        log.info("idea %s: downloaded %d bytes", idea, size)

    def _api_rejected(self, idea, e):
        """Keep the job at its step. Permanent rejections need the owner; never resubmit."""
        if e.status in NEEDS_ATTENTION_API:
            self.ledger.update(idea, needsAttention=f"API rejected the clip: {e}", lastError=str(e))
        else:
            self.ledger.update(idea, lastError=str(e))

    def _upload(self, idea, req):
        job = self.ledger.get(idea)
        path = Path(job["file"])
        try:
            grant = self.api.upload_url(idea, path.stat().st_size, f"sonovid-{idea[:8]}.mp4",
                                        describe(req, job.get("prompt")))
        except ApiError as e:
            self._api_rejected(idea, e)
            raise
        self.ledger.update(idea, L.UPLOADED, mediaId=grant["mediaId"])
        try:
            self.api.upload_file(grant, path)
        except ApiError as e:
            self._api_rejected(idea, e)
            raise
        log.info("idea %s: uploaded media %s", idea, grant["mediaId"])

    def _confirm(self, idea, req):
        job = self.ledger.get(idea)
        try:
            try:
                out = self.api.confirm(idea, job["mediaId"])
            except ApiError as e:
                # e.g. a crash between upload-url and the S3 POST: "upload not found" -> upload again once
                if e.status != 400 or not job.get("file") or not Path(job["file"]).exists():
                    raise
                log.warning("idea %s: confirm failed (%s); uploading again", idea, e)
                self._upload(idea, req)
                out = self.api.confirm(idea, self.ledger.get(idea)["mediaId"])
        except ApiError as e:
            self._api_rejected(idea, e)
            raise
        self.ledger.update(idea, L.ATTACHED, generationQueued=bool(out.get("generationQueued")), lastError=None)
        self._drop_file(idea)
        log.info("idea %s: clip attached (generation queued: %s)", idea, bool(out.get("generationQueued")))

    def _drop_file(self, idea):
        job = self.ledger.get(idea) or {}
        if job.get("file") and Path(job["file"]).exists():
            Path(job["file"]).unlink()
            self.ledger.update(idea, file=None)


def healthcheck(cfg, api, site_factory):
    # Path only (never the key): a run as another user / $HOME must point here to reuse the session.
    log.info("state dir %s", cfg.state_dir)
    requests = api.list_sonovid_requests(cfg.account_id or None)
    log.info("API ok: %d sonovid request(s) waiting", len(requests))
    with site_factory() as site:
        site.ensure_session(allow_login=False)
        log.info("sonovid.ai session ok (logged in)")
        credits = site.read_credits()
        missing = site.missing_selectors()
        if missing:
            raise SelectorError("selectors not found on the generator page: " + ", ".join(missing))
        log.info("selectors present: %s", ", ".join(S.HEALTHCHECK_SELECTORS))
        floor = credit_floor_for(cfg, site, credits)
    cost = cfg.credits_per_render
    log.info("credit balance %d (%s%s)", credits, floor.describe(), f"; one render costs {cost}" if cost else "")
    check_credit_floor(credits, floor.floor, cost, floor.describe())
    log.info("healthcheck ok; nothing was submitted or uploaded")
    return EXIT_OK
