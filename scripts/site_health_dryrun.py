#!/usr/bin/env python3
"""Run the site health checker (src/lambda/common/sitehealth.py) over a list of URLs and print a
table. Read-only: no AWS calls, nothing is written. Used for a live baseline before enabling the cron.

  python3 scripts/site_health_dryrun.py urls.txt [--concurrency 10] [--deadline 25] [--no-retry] [--json]

urls.txt: one URL per line; blank lines and lines starting with # are skipped. Use "-" for stdin.
"""
import argparse
import json
import os
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "lambda"))

from common.sitehealth import check_url  # noqa: E402


def read_urls(path):
    fh = sys.stdin if path == "-" else open(path, encoding="utf-8")
    with fh:
        return [ln.strip() for ln in fh if ln.strip() and not ln.strip().startswith("#")]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file")
    ap.add_argument("--concurrency", type=int, default=10)
    ap.add_argument("--deadline", type=float, default=25)
    ap.add_argument("--no-retry", action="store_true")
    ap.add_argument("--json", action="store_true", help="print one JSON object per URL instead of a table")
    args = ap.parse_args(argv)

    urls = read_urls(args.file)
    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        results = list(pool.map(lambda u: check_url(u, args.deadline, allow_retry=not args.no_retry), urls))

    if args.json:
        for u, r in zip(urls, results):
            print(json.dumps({"url": u, **r}))
    else:
        print(f"{'STATUS':6} {'HTTP':4} {'MS':>6} {'TRY':3} {'URL':50} REASON / FINAL URL")
        for u, r in sorted(zip(urls, results), key=lambda x: ({"fail": 0, "warn": 1, "ok": 2}[x[1]["status"]], x[0])):
            final = r["finalUrl"] if r["finalUrl"] and r["finalUrl"].rstrip("/") != u.rstrip("/") else ""
            detail = "; ".join(x for x in (r["reason"], f"-> {final}" if final else "") if x)
            print(f"{r['status']:6} {r['httpStatus'] or '-':>4} {r['latencyMs']:>6} {r['attempts']:>3} {u[:50]:50} {detail}")
    counts = Counter(r["status"] for r in results)
    net = sum(1 for r in results if r["networkFailure"])
    print(f"\n{len(results)} checked: ok={counts['ok']} warn={counts['warn']} fail={counts['fail']} "
          f"(network failures {net})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
