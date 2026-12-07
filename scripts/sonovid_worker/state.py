"""State dir: encrypted Playwright storage_state, key file, run lock.

The session (cookies + localStorage) is only ever written encrypted with
Fernet. Key: env SONOVID_STATE_KEY, else <state_dir>/state.key created on
first use with mode 0600. Nothing here is written inside the repo.
"""
import fcntl
import json
import os
import tempfile
from pathlib import Path

from .errors import ConfigError, StateDecryptError

SESSION_FILE = "session.enc"
KEY_FILE = "state.key"
LEDGER_FILE = "ledger.json"
LOCK_FILE = "worker.lock"


def ensure_dir(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def write_private(path, data):
    """Atomic write with mode 0600 (bytes), via a unique temp file in the same dir."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class StateStore:
    def __init__(self, state_dir, key=""):
        self.dir = Path(state_dir)
        self._key = key or ""
        self._fernet = None

    @property
    def session_path(self):
        return self.dir / SESSION_FILE

    def _cipher(self):
        if self._fernet is None:
            from cryptography.fernet import Fernet
            key = self._key.encode() if self._key else self._key_from_file()
            try:
                self._fernet = Fernet(key)
            except (ValueError, TypeError):
                raise ConfigError("SONOVID_STATE_KEY / state.key is not a valid Fernet key") from None
        return self._fernet

    def _key_from_file(self):
        from cryptography.fernet import Fernet
        ensure_dir(self.dir)
        path = self.dir / KEY_FILE
        if not path.exists():
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass  # another process just created it
            else:
                with os.fdopen(fd, "wb") as f:
                    f.write(Fernet.generate_key())
        if path.stat().st_mode & 0o077:
            raise ConfigError(f"{path} must be readable by you only (chmod 600)")
        return path.read_bytes().strip()

    def has_session(self):
        return self.session_path.exists()

    def save(self, storage_state):
        ensure_dir(self.dir)
        token = self._cipher().encrypt(json.dumps(storage_state).encode())
        write_private(self.session_path, token)

    def load(self):
        """storage_state dict, or None when no session was saved yet."""
        if not self.has_session():
            return None
        from cryptography.fernet import InvalidToken
        try:
            raw = self._cipher().decrypt(self.session_path.read_bytes())
        except InvalidToken:
            raise StateDecryptError(
                f"cannot decrypt {self.session_path}: wrong SONOVID_STATE_KEY/state.key or corrupted file. "
                "Delete it and run `login` again.") from None
        return json.loads(raw)

    def clear(self):
        self.session_path.unlink(missing_ok=True)


class RunLock:
    """Non-blocking exclusive lock so two runs never overlap (in addition to flock in cron)."""

    def __init__(self, state_dir):
        self.path = Path(state_dir) / LOCK_FILE
        self._f = None

    def acquire(self):
        ensure_dir(self.path.parent)
        self._f = open(self.path, "a")
        try:
            fcntl.flock(self._f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._f.close()
            self._f = None
            return False
        return True

    def release(self):
        if self._f:
            fcntl.flock(self._f, fcntl.LOCK_UN)
            self._f.close()
            self._f = None
