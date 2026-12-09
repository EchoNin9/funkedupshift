"""Configuration from env vars (+ CLI overrides). Secret values never appear in errors."""
import json
import logging
import math
import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from .errors import ConfigError

log = logging.getLogger("sonovid_worker")

DEFAULT_STATE_DIR = Path.home() / ".config" / "funkedupshift" / "sonovid"
MAX_JOBS_CAP = 3  # human pacing: never more than this many renders per run

# Keep this share of the plan's credit allowance unspent (owner decision, 2026-12-07).
DEFAULT_CREDIT_RESERVE_PCT = 20
SOURCE_FLOOR, SOURCE_UI, SOURCE_ENV, SOURCE_DEFAULT = "floor", "ui", "env", "default"
# Plus plan: "7,500 credits per month", read from the PUBLIC page https://sonovid.ai/pricing
# (one unauthenticated load, 2026-12-07; Plus $37.5/month billed yearly, Pro 18,000, Enterprise 40,000).
# Monthly allowance. The same page says annual subscribers get the whole year's credits in one
# allocation: on a yearly plan set SONOVID_CREDIT_ALLOWANCE (e.g. 90000) instead.
PLUS_PLAN_CREDIT_ALLOWANCE = 7500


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


def _num(env, name, default, cast=float, minimum=None, maximum=None):
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = cast(str(raw).strip())
    except (TypeError, ValueError):
        kind = "a whole number" if cast is int else "a number"
        raise ConfigError(f"{name} must be {kind}, got {raw!r}") from None
    if val != val:  # NaN
        raise ConfigError(f"{name} must be a number, got {raw!r}")
    if minimum is not None and val < minimum:
        raise ConfigError(f"{name} must be >= {minimum}")
    if maximum is not None and val > maximum:
        raise ConfigError(f"{name} must be <= {maximum}")
    return val


@dataclass(frozen=True)
class CreditFloor:
    """The resolved minimum balance a submission must leave behind."""
    floor: int
    allowance: int = None   # None when SONOVID_CREDIT_FLOOR set the floor directly
    pct: float = None
    source: str = ""
    kind: str = SOURCE_FLOOR  # SOURCE_* : where the floor / allowance came from

    def describe(self):
        if self.allowance is None:
            return f"floor {self.floor} = {self.source}"
        return f"floor {self.floor} = {_pct(self.pct)}% of {self.allowance}, allowance from {self.source}"


def _pct(pct):
    return str(int(pct)) if float(pct).is_integer() else str(pct)


def resolve_credit_floor(cfg, ui_allowance=None, balance=None):
    """Floor = ceil(allowance x reserve% / 100); an explicit SONOVID_CREDIT_FLOOR wins.

    Allowance source, first that is set: the sonovid.ai UI ("N / M credits"),
    SONOVID_CREDIT_ALLOWANCE, the public Plus-plan default. None of them -> exit 2.
    With a known `balance`, also sanity-checks it against the allowance (see check_balance_vs_allowance).
    """
    if cfg.credit_floor is not None:
        return CreditFloor(cfg.credit_floor, source="SONOVID_CREDIT_FLOOR", kind=SOURCE_FLOOR)
    if ui_allowance:
        allowance, source, kind = int(ui_allowance), "the sonovid.ai balance", SOURCE_UI
    elif cfg.credit_allowance:
        allowance, source, kind = cfg.credit_allowance, "SONOVID_CREDIT_ALLOWANCE", SOURCE_ENV
    elif PLUS_PLAN_CREDIT_ALLOWANCE:
        allowance, kind = PLUS_PLAN_CREDIT_ALLOWANCE, SOURCE_DEFAULT
        source = "the Plus-plan default (sonovid.ai/pricing)"
    else:
        raise ConfigError("credit allowance unknown: set SONOVID_CREDIT_ALLOWANCE to the plan's credits per period "
                          "(or SONOVID_CREDIT_FLOOR to an absolute floor); nothing submitted")
    # Decimal(str()) so e.g. 7500 x 20% is exactly 1500, never 1500.0000001 -> 1501
    floor = math.ceil(Decimal(allowance) * Decimal(str(cfg.credit_reserve_pct)) / 100)
    resolved = CreditFloor(int(floor), allowance, cfg.credit_reserve_pct, source, kind)
    if balance is not None:
        check_balance_vs_allowance(resolved, balance)
    return resolved


def check_balance_vs_allowance(floor, balance):
    """A balance above the allowance means the allowance (and so the reserve) is too small.

    Plus-plan default -> exit 2 (likely a yearly plan or top-ups: the floor would be a fraction of the
    real 20%). Allowance from the UI or SONOVID_CREDIT_ALLOWANCE -> one WARNING, continue.
    An absolute SONOVID_CREDIT_FLOOR -> no check.
    """
    if floor.allowance is None or balance is None or balance <= floor.allowance:
        return
    if floor.kind == SOURCE_DEFAULT:
        raise ConfigError(f"credit balance {balance} exceeds the default Plus allowance {floor.allowance}, so the "
                          "plan is probably yearly or has top-ups: set SONOVID_CREDIT_ALLOWANCE to the plan's "
                          "per-period total (e.g. 90000 for yearly Plus) or SONOVID_CREDIT_FLOOR; nothing submitted")
    log.warning("credit balance %d exceeds the allowance %d from %s; the reserve floor %d may be too low. "
                "Check SONOVID_CREDIT_ALLOWANCE (the plan's per-period total).",
                balance, floor.allowance, floor.source, floor.floor)


@dataclass
class Config:
    api_base: str = ""
    api_token: str = field(default="", repr=False)
    login: tuple = field(default=None, repr=False)   # (email, password) or None
    state_dir: Path = DEFAULT_STATE_DIR
    state_key: str = field(default="", repr=False)
    account_id: str = ""
    credit_floor: int = None          # absolute override; None = reserve % of the allowance
    credit_reserve_pct: float = DEFAULT_CREDIT_RESERVE_PCT
    credit_allowance: int = None      # plan credits per period (SONOVID_CREDIT_ALLOWANCE)
    credits_per_render: int = None    # optional: one render's cost, so the floor holds AFTER the render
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
        credit_floor=_num(env, "SONOVID_CREDIT_FLOOR", None, int, 0),
        credit_reserve_pct=_num(env, "SONOVID_CREDIT_RESERVE_PCT", DEFAULT_CREDIT_RESERVE_PCT, float, 0, 100),
        credit_allowance=_num(env, "SONOVID_CREDIT_ALLOWANCE", None, int, 1),
        credits_per_render=_num(env, "SONOVID_CREDITS_PER_RENDER", None, int, 1),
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
