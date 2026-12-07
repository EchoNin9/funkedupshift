"""Job loop: one sonovid request at a time, resumable via the ledger.

    list requests -> (per idea) credits check -> submit -> wait for render
    -> download -> validate mp4 -> upload-url -> S3 POST -> confirm

`site` is a SonovidSite (browser.py) or a test fake with the same methods.
"""
import logging
import random
import time
from pathlib import Path

from . import ledger as L
from . import selectors as S
from .errors import EXIT_JOB_FAILED, EXIT_OK, ApiError, JobError, LowCreditsError, SelectorError
from .video import validate_mp4

log = logging.getLogger("sonovid_worker")

MAX_DESCRIPTION = 300  # content/media.py MAX_DESCRIPTION


def describe(req):
    title = (req.get("title") or "").strip()
    text = f"sonovid.ai clip for \"{title}\": {req['sonovidPrompt']}" if title else f"sonovid.ai clip: {req['sonovidPrompt']}"
    text = " ".join(text.split())
    return text if len(text) <= MAX_DESCRIPTION else text[:MAX_DESCRIPTION - 1] + "…"


def check_credit_floor(credits, floor):
    if credits is None:
        raise SelectorError("credit balance unreadable; nothing submitted")
    if credits < floor:
        raise LowCreditsError(f"credit balance {credits} is below the floor {floor}; nothing submitted. "
                              "Top up sonovid.ai or lower SONOVID_CREDIT_FLOOR.")


class Worker:
    def __init__(self, cfg, api, ledger, site_factory, sleep=time.sleep, rng=None, validate=validate_mp4):
        self.cfg = cfg
        self.api = api
        self.ledger = ledger
        self.site_factory = site_factory
        self.sleep = sleep
        self.rng = rng or random.Random()
        self.validate = validate

    def _plan(self, requests, max_jobs):
        work = []
        for req in requests:
            idea = req["ideaId"]
            action = self.ledger.next_action(idea)
            if action == L.SKIP_EXHAUSTED:
                job = self.ledger.get(idea) or {}
                log.warning("idea %s: %d attempt(s) used, giving up (last error: %s). Delete its entry from "
                            "ledger.json to allow another try.", idea, job.get("attempts", 0), job.get("lastError"))
            elif action == L.SKIP_DONE:
                log.warning("idea %s: ledger says attached but the API still lists it; skipping", idea)
            else:
                work.append((req, action))
        # finish in-flight jobs (credits already spent) before starting new ones
        work.sort(key=lambda w: w[1] == L.SUBMIT)
        return work[:max_jobs]

    def run(self, dry_run=False, max_jobs=None):
        max_jobs = max_jobs or self.cfg.max_jobs
        requests = self.api.list_sonovid_requests(self.cfg.account_id or None)
        log.info("%d sonovid request(s) waiting", len(requests))
        work = self._plan(requests, max_jobs)
        if not work:
            log.info("nothing to do")
            return EXIT_OK
        failures = 0
        with self.site_factory() as site:
            site.ensure_session()
            for i, (req, _) in enumerate(work):
                if i:
                    self.sleep(self.rng.uniform(*self.cfg.job_delay))
                try:
                    self.process(site, req, dry_run)
                except JobError as e:
                    failures += 1
                    log.warning("idea %s: job failed: %s", req["ideaId"], e)
                except ApiError as e:
                    if e.status not in (400, 404, 413):
                        raise
                    failures += 1
                    self.ledger.update(req["ideaId"], L.FAILED, lastError=str(e))
                    log.warning("idea %s: API rejected the clip: %s", req["ideaId"], e)
        return EXIT_JOB_FAILED if failures else EXIT_OK

    # --- one job -----------------------------------------------------------
    def process(self, site, req, dry_run=False):
        idea, prompt = req["ideaId"], req["sonovidPrompt"]
        action = self.ledger.next_action(idea)
        credits = site.read_credits()
        log.info("idea %s: next step %s; credit balance %s", idea, action, credits)

        if action == L.SUBMIT:
            check_credit_floor(credits, self.cfg.credit_floor)
            if len(prompt) > S.PROMPT_MAX_CHARS:
                self.ledger.update(idea, L.FAILED, attempts=self.cfg.max_attempts,
                                   lastError=f"prompt longer than {S.PROMPT_MAX_CHARS} chars")
                raise JobError(f"sonovidPrompt is {len(prompt)} chars; sonovid.ai accepts at most {S.PROMPT_MAX_CHARS}")
            attempt = int((self.ledger.get(idea) or {}).get("attempts", 0)) + 1
            if dry_run:
                log.info("[dry-run] idea %s: would submit a %d-char prompt (attempt %d/%d); stopping here",
                         idea, len(prompt), attempt, self.cfg.max_attempts)
                return
            log.info("idea %s: submitting prompt (attempt %d/%d)", idea, attempt, self.cfg.max_attempts)
            ref = site.submit(prompt, before_click=lambda: self.ledger.mark_submitted(idea, prompt))
            if ref:
                self.ledger.update(idea, renderRef=ref)
            action = L.AWAIT_RENDER

        if action in (L.AWAIT_RENDER, L.DOWNLOAD):
            self._await_render(site, idea, prompt)
            if action == L.AWAIT_RENDER:
                self.ledger.update(idea, L.RENDERED)
            action = L.DOWNLOAD

        if action == L.DOWNLOAD:
            dest = Path(self.cfg.state_dir) / "downloads" / f"{idea}.mp4"
            site.download(dest)
            try:
                size = self.validate(dest)
            except JobError as e:
                dest.unlink(missing_ok=True)
                self.ledger.update(idea, L.FAILED, lastError=str(e))
                raise
            self.ledger.update(idea, L.DOWNLOADED, file=str(dest), size=size)
            log.info("idea %s: downloaded %d bytes", idea, size)
            action = L.UPLOAD

        if dry_run:
            log.info("[dry-run] idea %s: would upload and confirm %s; stopping here",
                     idea, (self.ledger.get(idea) or {}).get("file"))
            return

        if action == L.UPLOAD:
            self._upload(idea, req)
        self._confirm(idea, req)

    def _await_render(self, site, idea, prompt):
        job = self.ledger.get(idea) or {}
        try:
            site.wait_for_render(prompt, job.get("renderRef"), self.cfg.render_timeout)
        except JobError as e:
            if e.keep_waiting:
                waits = int(job.get("renderWaits", 0)) + 1
                if waits >= self.cfg.max_render_waits:
                    self.ledger.update(idea, L.FAILED, renderWaits=waits,
                                       lastError=f"gave up after {waits} waits: {e}")
                else:
                    self.ledger.update(idea, renderWaits=waits, lastError=str(e))
            else:
                self.ledger.update(idea, L.FAILED, lastError=str(e))
            raise

    def _upload(self, idea, req):
        job = self.ledger.get(idea)
        path = Path(job["file"])
        size = path.stat().st_size
        grant = self.api.upload_url(idea, size, f"sonovid-{idea[:8]}.mp4", describe(req))
        self.ledger.update(idea, L.UPLOADED, mediaId=grant["mediaId"])
        self.api.upload_file(grant, path)
        log.info("idea %s: uploaded media %s", idea, grant["mediaId"])

    def _confirm(self, idea, req):
        job = self.ledger.get(idea)
        try:
            out = self.api.confirm(idea, job["mediaId"])
        except ApiError as e:
            # e.g. a crash between upload-url and the S3 POST: "upload not found" -> upload again once
            if e.status != 400 or not job.get("file") or not Path(job["file"]).exists():
                raise
            log.warning("idea %s: confirm failed (%s); uploading again", idea, e)
            self._upload(idea, req)
            out = self.api.confirm(idea, self.ledger.get(idea)["mediaId"])
        self.ledger.update(idea, L.ATTACHED, generationQueued=bool(out.get("generationQueued")), lastError=None)
        if job.get("file"):
            Path(job["file"]).unlink(missing_ok=True)
        log.info("idea %s: clip attached (generation queued: %s)", idea, bool(out.get("generationQueued")))


def healthcheck(cfg, api, site_factory):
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
    if credits < cfg.credit_floor:
        raise LowCreditsError(f"credit balance {credits} is below the floor {cfg.credit_floor}")
    log.info("credit balance %d (floor %d)", credits, cfg.credit_floor)
    log.info("healthcheck ok; nothing was submitted or uploaded")
    return EXIT_OK
