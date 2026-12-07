"""Log redaction: the API token and the sonovid password never reach a log line.

Redaction runs on the fully formatted record (message + traceback), so an
exception whose text echoes a secret is scrubbed too.
"""
import logging
import re

MASK = "***"
_PATTERNS = [
    re.compile(r"fus_ct_[A-Za-z0-9_\-]+"),
    re.compile(r"(?i)(bearer\s+)\S+"),
    re.compile(r'(?i)("?password"?\s*[:=]\s*)("[^"]*"|\S+)'),
]


class Redactor:
    def __init__(self, secrets=()):
        self._secrets = set()
        for s in secrets:
            self.add(s)

    def add(self, secret, min_len=4):
        """Tokens/keys: min_len guards against masking ordinary words. Passwords: pass min_len=1."""
        if isinstance(secret, str) and len(secret) >= max(1, min_len):
            self._secrets.add(secret)

    def __call__(self, text):
        if not isinstance(text, str):
            text = str(text)
        for s in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(s, MASK)
        text = _PATTERNS[0].sub(MASK, text)
        text = _PATTERNS[1].sub(lambda m: m.group(1) + MASK, text)
        text = _PATTERNS[2].sub(lambda m: m.group(1) + MASK, text)
        return text


REDACTOR = Redactor()


class RedactingFormatter(logging.Formatter):
    def __init__(self, fmt=None, redactor=None):
        super().__init__(fmt or "%(asctime)s %(levelname)s sonovid-worker: %(message)s")
        self.redactor = redactor or REDACTOR

    def format(self, record):
        return self.redactor(super().format(record))


def setup_logging(verbose=False, stream=None, redactor=None):
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingFormatter(redactor=redactor))
    log = logging.getLogger("sonovid_worker")
    log.handlers[:] = [handler]
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    log.propagate = False
    return log
