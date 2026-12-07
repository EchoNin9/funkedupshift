"""Configuration from env vars (+ CLI overrides). Secret values never appear in errors."""
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ConfigError

DEFAULT_STATE_DIR = Path.home() / ".config" / "funkedupshift" / "sonovid"
MAX_JOBS_CAP = 3  # human pacing: never more than this many renders per run


def parse_login(raw):
    """SONOVID_LOGIN JSON {"email", "password"} -> (email, password)."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise ConfigError('SONOVID_LOGIN must be JSON {"email": "...", "password": "..."} (value not shown)') from None
    if not isinstance(data, dict):
        raise ConfigError("SONOVID_LOGIN must be a JSON object (value not shown)")
    email, password = data.get("email"), data.get("password")
    if not isinstance(email, str) or "@" not in email or not isinstance(password, str) or not password:
        raise ConfigError("SONOVID_LOGIN needs a non-empty \"email\" and \"password\" (value not shown)")
    return email.strip(), password


def _num(env, name, default, cast=float, minimum=None):
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = cast(raw)
    except (TypeError, ValueError):
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if minimum is not None and val < minimum:
        raise ConfigError(f"{name} must be >= {minimum}")
    return val


@dataclass
class Config:
    api_base: str = ""
    api_token: str = field(default="", repr=False)
    login: tuple = field(default=None, repr=False)   # (email, password) or None
    state_dir: Path = DEFAULT_STATE_DIR
    state_key: str = field(default="", repr=False)
    account_id: str = ""
    credit_floor: int = 100
    render_timeout: float = 900.0
    poll_interval: float = 20.0
    max_jobs: int = 2
    max_attempts: int = 2
    max_render_waits: int = 3
    action_delay: tuple = (2.0, 7.0)
    job_delay: tuple = (60.0, 180.0)
    headed: bool = False

    def secrets(self):
        """(value, min_len) pairs for the log redactor; a password of any length is masked."""
        out = [(self.api_token, 4), (self.state_key, 4)]
        if self.login:
            out.append((self.login[1], 1))
        return [(v, n) for v, n in out if v]

    def require_api(self):
        if not self.api_base:
            raise ConfigError("CONTENT_API_BASE is not set (the API invoke URL, see README)")
        if not self.api_base.startswith("https://"):
            raise ConfigError("CONTENT_API_BASE must be an https:// URL")
        if not self.api_token:
            raise ConfigError("CONTENT_API_TOKEN is not set (a fus_ct_ token with ideas:read + media:write)")


def load(env=None, **overrides):
    env = os.environ if env is None else env
    raw_login = env.get("SONOVID_LOGIN")
    login = parse_login(raw_login) if raw_login and raw_login.strip() else None
    cfg = Config(
        api_base=(env.get("CONTENT_API_BASE") or "").strip().rstrip("/"),
        api_token=(env.get("CONTENT_API_TOKEN") or "").strip(),
        login=login,
        state_dir=Path(env.get("SONOVID_STATE_DIR") or DEFAULT_STATE_DIR).expanduser(),
        state_key=(env.get("SONOVID_STATE_KEY") or "").strip(),
        account_id=(env.get("SONOVID_ACCOUNT_ID") or "").strip(),
        credit_floor=_num(env, "SONOVID_CREDIT_FLOOR", 100, int, 0),
        render_timeout=_num(env, "SONOVID_RENDER_TIMEOUT", 900.0, float, 60),
        poll_interval=_num(env, "SONOVID_POLL_INTERVAL", 20.0, float, 5),
        max_jobs=_num(env, "SONOVID_MAX_JOBS", 2, int, 1),
        max_attempts=_num(env, "SONOVID_MAX_ATTEMPTS", 2, int, 1),
        max_render_waits=_num(env, "SONOVID_MAX_RENDER_WAITS", 3, int, 1),
    )
    for key, val in overrides.items():
        if val is not None:
            setattr(cfg, key, Path(val).expanduser() if key == "state_dir" else val)
    if cfg.max_jobs > MAX_JOBS_CAP:
        raise ConfigError(f"max jobs per run is capped at {MAX_JOBS_CAP} (human pacing)")
    if cfg.max_jobs < 1:
        raise ConfigError("max jobs must be >= 1")
    return cfg
