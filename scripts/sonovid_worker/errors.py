"""Exit codes and the exceptions that map onto them.

A supervising cron / systemd / Paperclip run turns a non-zero exit into an
owner notification; the table is documented in README.md.
"""

EXIT_OK = 0            # done, or nothing to do
EXIT_UNEXPECTED = 1    # unexpected crash (bug); see the log
EXIT_CONFIG = 2        # missing/invalid env or flags, undecryptable state
EXIT_AUTH = 3          # sonovid.ai login failed or session expired
EXIT_CHALLENGE = 4     # CAPTCHA / bot check / 403 / 429 seen: stopped
EXIT_LOW_CREDITS = 5   # credit balance below the floor: nothing submitted
EXIT_UI_CHANGED = 6    # a selector did not match (UI changed, or credits unreadable)
EXIT_API = 7           # Content machine API / S3 upload error
EXIT_JOB_FAILED = 8    # a job failed or needs manual action; other jobs in the run may have succeeded

EXIT_NAMES = {
    EXIT_OK: "ok",
    EXIT_UNEXPECTED: "unexpected",
    EXIT_CONFIG: "config",
    EXIT_AUTH: "auth",
    EXIT_CHALLENGE: "challenge",
    EXIT_LOW_CREDITS: "low-credits",
    EXIT_UI_CHANGED: "ui-changed",
    EXIT_API: "api",
    EXIT_JOB_FAILED: "job-failed",
}


class WorkerError(Exception):
    exit_code = EXIT_UNEXPECTED


class ConfigError(WorkerError):
    exit_code = EXIT_CONFIG


class StateDecryptError(ConfigError):
    """The encrypted session state can't be read with the configured key."""


class AuthError(WorkerError):
    exit_code = EXIT_AUTH


class ChallengeError(WorkerError):
    exit_code = EXIT_CHALLENGE

    def __init__(self, message, screenshot=None):
        super().__init__(message + (f" (screenshot: {screenshot})" if screenshot else ""))
        self.screenshot = screenshot


class LowCreditsError(WorkerError):
    exit_code = EXIT_LOW_CREDITS


class SelectorError(WorkerError):
    exit_code = EXIT_UI_CHANGED


class ApiError(WorkerError):
    exit_code = EXIT_API

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class JobError(WorkerError):
    """One job failed or needs manual action; the run carries on with the next job."""
    exit_code = EXIT_JOB_FAILED


class RenderFailed(JobError):
    """sonovid.ai itself reported that OUR render failed: the only case that allows a new submission."""


class PromptNotTyped(JobError):
    """The prompt box didn't hold exactly our prompt after typing: Generate was NOT clicked, nothing spent."""
