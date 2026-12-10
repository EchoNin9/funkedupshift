"""CLI: python -m scripts.sonovid_worker {healthcheck,run,login} (run from the repo root).

Every failure ends with ONE line `ERROR sonovid-worker: <message> [exit N <name>]`
and a distinct exit code (errors.py, README.md).
"""
import argparse
import logging
import os
import time

from . import config
from .api import ContentApi
from .errors import EXIT_NAMES, EXIT_OK, EXIT_UNEXPECTED, ConfigError, WorkerError
from .ledger import Ledger
from .redact import Redactor, setup_logging
from .state import RunLock, StateStore
from .worker import Worker, healthcheck

log = logging.getLogger("sonovid_worker")


def build_parser():
    p = argparse.ArgumentParser(prog="python -m scripts.sonovid_worker",
                                description="sonovid.ai browser worker for Content Studio (JIN-16)")
    p.add_argument("--headed", action="store_true", help="show the browser window (debugging)")
    p.add_argument("--state-dir", help="override SONOVID_STATE_DIR (default ~/.config/funkedupshift/sonovid)")
    p.add_argument("--account-id", help="only handle ideas of this IG account (SONOVID_ACCOUNT_ID)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("healthcheck", help="check token, session, credits and selectors; submits/uploads nothing")
    run = sub.add_parser("run", help="process waiting sonovid requests")
    run.add_argument("--dry-run", action="store_true", help="read-only: check session and credits, log each job's next step; no submit, wait, download, upload or ledger change")
    run.add_argument("--once", action="store_true", help="process at most one job (same as --max-jobs 1)")
    run.add_argument("--max-jobs", type=int, help=f"jobs this run (default SONOVID_MAX_JOBS or 2, max {config.MAX_JOBS_CAP})")
    login = sub.add_parser("login", help="log in and save the encrypted session")
    login.add_argument("--interactive", action="store_true",
                       help="open a browser window and log in by hand (SSO / magic link / 2FA)")
    return p


def _default_api(cfg):
    return ContentApi(cfg.api_base, cfg.api_token)


def _default_site(cfg, store):
    from .browser import SonovidSite
    return SonovidSite(cfg, store)


def main(argv=None, env=None, api_factory=None, site_factory=None, sleep=time.sleep, stream=None):
    env = os.environ if env is None else env
    args = build_parser().parse_args(argv)
    redactor = Redactor([env.get("CONTENT_API_TOKEN"), env.get("SONOVID_STATE_KEY"), env.get("SONOVID_LOGIN")])
    setup_logging(args.verbose, stream=stream, redactor=redactor)
    api_factory = api_factory or _default_api
    site_factory = site_factory or _default_site
    lock = None
    try:
        max_jobs = 1 if getattr(args, "once", False) else getattr(args, "max_jobs", None)
        headed = True if getattr(args, "interactive", False) else (args.headed or None)
        cfg = config.load(env, state_dir=args.state_dir, account_id=args.account_id, headed=headed,
                          max_jobs=max_jobs)
        for value, min_len in cfg.secrets():
            redactor.add(value, min_len)
        store = StateStore(cfg.state_dir, cfg.state_key)

        def site():
            return site_factory(cfg, store)

        if args.command != "login":
            cfg.require_api()

        lock = RunLock(cfg.state_dir)
        if not lock.acquire():
            log.info("another sonovid worker run is active; exiting")
            lock = None
            return EXIT_OK

        if args.command == "healthcheck":
            return healthcheck(cfg, api_factory(cfg), site)

        if args.command == "login":
            with site() as s:
                if args.interactive:
                    s.interactive_login()
                else:
                    if not cfg.login:
                        raise ConfigError("SONOVID_LOGIN is not set (it is optional); sign in with "
                                          "`python -m scripts.sonovid_worker login --interactive` instead")
                    s.ensure_session(allow_login=True)
                    log.info("session ok")
            return EXIT_OK

        worker = Worker(cfg, api_factory(cfg), Ledger(cfg.state_dir, cfg.max_attempts), site, sleep=sleep)
        return worker.run(dry_run=args.dry_run, max_jobs=cfg.max_jobs)
    except WorkerError as e:
        code = e.exit_code
        log.error("%s [exit %d %s]", e, code, EXIT_NAMES.get(code, "?"))
        return code
    except KeyboardInterrupt:
        log.error("interrupted [exit 130]")
        return 130
    except Exception as e:  # noqa: BLE001 - last-resort: one redacted line, traceback only with -v
        log.debug("traceback", exc_info=True)
        log.error("unexpected %s: %s [exit %d %s]", type(e).__name__, e, EXIT_UNEXPECTED,
                  EXIT_NAMES[EXIT_UNEXPECTED])
        return EXIT_UNEXPECTED
    finally:
        if lock:
            lock.release()

