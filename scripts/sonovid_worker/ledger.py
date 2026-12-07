"""Local job ledger (JSON in the state dir), keyed by ideaId.

    submitted -> rendered -> downloaded -> uploaded -> attached
                      (any) -> failed

Status is written BEFORE the side effect it describes where a crash would
otherwise spend credits twice: "submitted" is saved before Generate is
clicked, so a crash right after the click resumes by looking for the existing
render, never by submitting again. `attempts` counts submissions and is capped.
"""
import json
from datetime import datetime, timezone
from pathlib import Path

from .state import LEDGER_FILE, ensure_dir, write_private

SUBMITTED, RENDERED, DOWNLOADED, UPLOADED, ATTACHED, FAILED = (
    "submitted", "rendered", "downloaded", "uploaded", "attached", "failed")

# next_action() results
SUBMIT, AWAIT_RENDER, DOWNLOAD, UPLOAD, CONFIRM, SKIP_DONE, SKIP_EXHAUSTED = (
    "submit", "await_render", "download", "upload", "confirm", "skip_done", "skip_exhausted")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Ledger:
    def __init__(self, state_dir, max_attempts=2):
        self.path = Path(state_dir) / LEDGER_FILE
        self.max_attempts = max_attempts
        self.jobs = {}
        if self.path.exists():
            data = json.loads(self.path.read_text() or "{}")
            self.jobs = data.get("jobs", {}) if isinstance(data, dict) else {}

    def save(self):
        ensure_dir(self.path.parent)
        write_private(self.path, json.dumps({"version": 1, "jobs": self.jobs}, indent=2, sort_keys=True).encode())

    def get(self, idea_id):
        return self.jobs.get(idea_id)

    def update(self, idea_id, status=None, **fields):
        job = self.jobs.setdefault(idea_id, {"ideaId": idea_id, "attempts": 0, "renderWaits": 0,
                                             "createdAt": _now()})
        if status:
            job["status"] = status
        job.update(fields)
        job["updatedAt"] = _now()
        self.save()
        return job

    def mark_submitted(self, idea_id, prompt):
        job = self.jobs.get(idea_id) or {}
        return self.update(idea_id, SUBMITTED, attempts=int(job.get("attempts", 0)) + 1, renderWaits=0,
                           prompt=prompt, renderRef=None, file=None, mediaId=None, lastError=None,
                           submittedAt=_now())

    def next_action(self, idea_id):
        job = self.jobs.get(idea_id)
        if not job:
            return SUBMIT
        status = job.get("status")
        if status == ATTACHED:
            return SKIP_DONE
        if status == SUBMITTED:
            return AWAIT_RENDER
        if status == RENDERED:
            return DOWNLOAD
        if status == DOWNLOADED:
            return UPLOAD if job.get("file") and Path(job["file"]).exists() else DOWNLOAD
        if status == UPLOADED:
            # confirm the existing upload; worker re-uploads from the file if S3 never got it
            if job.get("mediaId"):
                return CONFIRM
            return UPLOAD if job.get("file") and Path(job["file"]).exists() else DOWNLOAD
        # failed (or unknown): a fresh submission only while attempts remain
        if int(job.get("attempts", 0)) >= self.max_attempts:
            return SKIP_EXHAUSTED
        return SUBMIT
