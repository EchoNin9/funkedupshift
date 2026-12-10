"""Local job ledger (JSON in the state dir), keyed by ideaId.

    submitted -> rendered -> downloaded -> uploaded -> attached

Credits are spent exactly once per submission, so the rules are strict:

- "submitted" is saved immediately BEFORE Generate is clicked, so a crash
  after the click resumes by looking for the existing render.
- "failed" means ONLY that sonovid.ai itself reported OUR render failed. It
  is the only state that allows a new submission (while attempts remain).
- Every problem after a paid render (API rejected the clip, bad download,
  render stuck or not found) keeps the job at its current step: either it
  retries that step next run, or it is flagged `needsAttention` and skipped
  until the owner acts. It is never submitted again.
"""
import json
from datetime import datetime, timezone
from pathlib import Path

from .state import LEDGER_FILE, ensure_dir, write_private

SUBMITTED, RENDERED, DOWNLOADED, UPLOADED, ATTACHED, FAILED = (
    "submitted", "rendered", "downloaded", "uploaded", "attached", "failed")

# next_action() results
SUBMIT, AWAIT_RENDER, DOWNLOAD, UPLOAD, CONFIRM = "submit", "await_render", "download", "upload", "confirm"
SKIP_DONE, SKIP_EXHAUSTED, SKIP_ATTENTION = "skip_done", "skip_exhausted", "skip_attention"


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
        job = self.jobs.setdefault(idea_id, {"ideaId": idea_id, "attempts": 0, "createdAt": _now()})
        if status:
            job["status"] = status
        if "needsAttention" in fields and "flag" not in fields:
            fields["flag"] = None  # a flag describes ITS needsAttention: never let it outlive it
        job.update(fields)
        job["updatedAt"] = _now()
        self.save()
        return job

    def snapshot(self, idea_id):
        job = self.jobs.get(idea_id)
        return json.loads(json.dumps(job)) if job else None

    def restore(self, idea_id, snapshot):
        """Undo a "submitted" that never spent credits (e.g. "Insufficient credits" after the click)."""
        if snapshot is None:
            self.jobs.pop(idea_id, None)
        else:
            self.jobs[idea_id] = snapshot
        self.save()

    def mark_submitted(self, idea_id, prompt, exclude_refs=()):
        job = self.jobs.get(idea_id) or {}
        # Creations that already matched this prompt (incl. our earlier failed renders) are never "ours".
        exclude = set(exclude_refs) | set(job.get("excludeRefs") or [])
        if job.get("renderRef"):
            exclude.add(job["renderRef"])
        return self.update(idea_id, SUBMITTED, attempts=int(job.get("attempts", 0)) + 1, prompt=prompt,
                           excludeRefs=sorted(r for r in exclude if r),
                           renderRef=None, renderWaits=0, renderMisses=0, downloadAttempts=0, file=None,
                           mediaId=None, lastError=None, needsAttention=None, submittedAt=_now())

    def next_action(self, idea_id):
        job = self.jobs.get(idea_id)
        if not job:
            return SUBMIT
        if job.get("needsAttention"):
            return SKIP_ATTENTION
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
            if job.get("mediaId"):
                return CONFIRM  # the worker re-uploads from the file if S3 never got it
            return UPLOAD if job.get("file") and Path(job["file"]).exists() else DOWNLOAD
        # FAILED (sonovid reported our render failed), or no status yet
        if int(job.get("attempts", 0)) >= self.max_attempts:
            return SKIP_EXHAUSTED
        return SUBMIT
