# Site health checker (JIN-599)

A scheduled Lambda checks every site URL in the sites catalog in small daily batches and records
an `ok` / `warn` / `offline` status per site. Superadmins see the results on an admin page and can
re-check a single site on demand. Health status is admin-only: the only public trace is
`healthCheckedAt` on site responses.

## Pieces

| Piece | Where |
|-------|-------|
| Checker core + state transition + DynamoDB helpers | `src/lambda/common/sitehealth.py` |
| Cron handler (`fus-site-health`) | `src/lambda/sitehealth/handler.py` |
| Admin routes | `src/lambda/api/site_health_admin.py`, dispatched from `api/handler.py` |
| Infra (role, Lambda, schedule, routes) | `infra/sitehealth.tf`; log group in `infra/logs.tf` |
| Local baseline / dry run | `scripts/site_health_dryrun.py urls.txt` |
| Shared URL validation | `src/lambda/common/urlcheck.py` (also used by `tools/httptrace.py`) |

## Schedule and batching

- EventBridge rule `site-health-daily`, `cron(0 7 * * ? *)` (07:00 UTC daily).
- Batch size = `min(MAX_BATCH, max(MIN_BATCH, ceil(N / TARGET_DAYS)))`, never more than N sites.
  With the defaults every site is checked roughly weekly: N=10 → 10, N=133 → 25, N=2000 → 150
  (at 2000 sites the cycle stretches to ~13 days; raise `MAX_BATCH` if that matters).
- Selection order (deterministic, ties by site PK):
  1. never checked, or the site URL changed since the last check;
  2. confirmation re-checks that are due (`nextDue <= now`), capped at ceil(20%) of the batch;
  3. everything else, oldest `checkedAt` first.
- Checks run on 10 threads, each with a 25 s wall-clock deadline. No new checks are started, and
  the run stops waiting for running ones, once less than 90 s of Lambda time remains
  (`stoppedEarly` in the run summary). See "Time bounds" below.
- EventBridge invokes asynchronously; `aws_lambda_function_event_invoke_config` sets
  `maximum_retry_attempts = 0` so a failed run is not re-run twice more. The next day's run
  simply continues the cycle.

## Time bounds (a trickling site must not hang a run)

Socket timeouts in `http.client` are per operation and reset on every byte received, so a server
that trickles a byte every few seconds could otherwise hold a check, and through it the whole
Lambda, indefinitely. Three layers prevent that:

1. **Per check** (`common/sitehealth.py`): the socket timeout is re-armed to
   `min(hop timeout 5 s, time left)` before connect, request and `getresponse()`, and a watchdog
   shuts the connection down at the deadline (this is what stops a trickle during the TLS
   handshake or the headers; it works on a private `dup()` of the socket that it closes itself
   when the request finishes). Only a deadline hit **before the response headers are complete** is
   a failure: network-level `fail`, "timed out (check deadline)". After the headers, the body is
   only read for a 503 (bot-wall markers), best effort in 4 KB `read1()` chunks, stopping at the
   deadline or after 3 s (whichever is first) with whatever arrived; for every other status the connection is closed right after
   the headers. A slow body therefore never turns a working site into a failure.
   **DNS is not hard-bounded:** no lookup (the checker's own A lookup, the AAAA and
   NXDOMAIN-confirmation lookups, or the pinned connection's repeat lookup at connect time) can be
   interrupted once started, so every deadline is approximate by up to one resolver timeout. The
   extra AAAA and confirmation lookups only start with at least 1 s of budget left; an NXDOMAIN
   that could not be confirmed is retried like a transient failure, and if it is still
   unconfirmed after that it is a `warn`, "DNS: host not found (unconfirmed)", never a `fail`.
2. **Per run** (`sitehealth/handler.py`): `run_checks` waits on futures with a timeout derived from
   the Lambda's remaining time minus the 90 s margin, never with a blocking `with ThreadPoolExecutor`.
   A check is only started if its whole deadline + 5 s still fits in that budget. If the budget
   runs out anyway, still-running checks are abandoned (`shutdown(wait=False, cancel_futures=True)`)
   and recorded as "check did not finish within the run's time budget". An abandoned check never
   counts against the site: `failCount` is unchanged and the status is kept (or `warn` if new),
   whatever the run's suspect flag, and the previous `httpStatus` / `latencyMs` / `finalUrl` are
   kept (it measured nothing). It does get a fresh `checkedAt`, so it moves off the front of
   the queue. Abandoned checks are counted in the summary's `abandoned`, not in `checked` or the
   status counts.
3. **Durability:** ok/warn results are written as soon as each check completes; a suspect run
   cannot change their outcome. **Failures are buffered and written after all checks**, once the
   run's suspect flag is known, so a broken checker never escalates a site. Because layer 2 always
   leaves the run 90 s, the buffered writes and the summary get done. DynamoDB calls are bounded
   too (botocore `connect_timeout=3`, `read_timeout=5`, `max_attempts=3`), and the buffered-write
   loop stops once less than 15 s remain (the skipped writes are counted in `errors`), so
   `write_summary` always runs. Sites whose failure was not written, or whose run died, keep
   their old `checkedAt` and come up again in the next run.

## Classification

Each check is a GET (browser-like User-Agent; body read only for a 503, capped at 64 KB) through
`common.netguard`'s pinned connections: IPv4 only, public addresses only, TLS verified against the
real hostname. Redirects are followed by hand, at most 5 hops, http/https only, ports
80/443/8080/8443 only.

| Result | Signal |
|--------|--------|
| **fail** (strong signals only) | DNS host not found, confirmed by a second lookup; TCP connection refused / reset / timeout; HTTP 404 or 410; HTTP 5xx except a bot-wall 503; check deadline exhausted before a response's headers arrived |
| **warn** | HTTP 401 / 403 / 429 / other 4xx (bot wall or auth); 503 with a Cloudflare/captcha signature (`cf-mitigated` header, or the body contains a specific marker: `captcha`, `cf-challenge`, `challenge-platform`, `cf_chl_`, `/cdn-cgi/challenge`; not `server: cloudflare` / `cf-ray`, which Cloudflare adds to every proxied response, and not the bare word "challenge"); IPv6-only host (Lambda has no IPv6 egress); DNS host not found but unconfirmed (no budget left for the confirming lookup, even after the retry); private/non-public address; TLS certificate or handshake error; final host on a different registrable domain (last two labels, `www.` ignored) → "redirects to \<host\>"; https start ending on http; total latency > 8 s ("slow"); invalid URL, disallowed scheme or port; too many redirects or a redirect loop |
| **ok** | final response 2xx (directly or via redirects) and no warn condition |

Transient failures (timeouts, connection errors, temporary or unconfirmed DNS errors, 5xx) get **one** retry after
2 s, only if the deadline still leaves room. The recheck route never retries.

## State machine

`apply_result(prev, result, site_url, now, suspect)` turns a check into the stored record:

- **fail:** `failCount += 1`. A site becomes `offline` only when `failCount >= 2` **and** the previous
  check was on a different UTC day (or it was already offline). Otherwise it is `warn` with reason
  "failing (1st time): …"; the first failure schedules a confirmation check (`nextDue` = now + 20 h,
  so it is due at the next daily run even if that run starts a few seconds earlier than today's).
  Confirmed offline sites drop `nextDue` and go back to the normal cadence.
- **ok / warn:** `failCount` resets to 0, `nextDue` is removed.
- `changedAt` moves only when the status changes. `checkedUrl` records the URL that was checked;
  if the site's URL is edited later, the admin view flags `urlChanged` and counts it as unchecked
  until the next check.
- **URL changed:** the old record's history belongs to the old URL, so the first check of the new
  URL starts fresh (`failCount` 0, no previous status; an old `offline` does not carry over). If
  that check is itself in doubt (abandoned, or a failure in a suspect run) the record keeps the
  OLD `checkedUrl`, so the site stays "URL changed" in the panel and first in line in the batch.
- **Suspect runs:** if a run has at least 8 network-level failures (DNS/TCP) and they are at least
  40% of the checks, the checker itself is assumed to be broken. Failures in that run do not
  increment `failCount`; the site keeps its previous status (or `warn` if new) with the reason
  prefixed "(checker run suspect)", and the run summary has `suspect: true`.

## Data model

See `docs/data-model.md` §2b.

- `SITE#<id> / HEALTH` (`entityType=SITEHEALTH`, `entitySk=SITE#<id>`): status, reason, httpStatus,
  finalUrl, latencyMs, checkedAt, checkedUrl, failCount, changedAt, nextDue, suspectRun.
- `SITE#<id> / METADATA`: `healthCheckedAt` is stamped with a conditional update
  (`attribute_exists(PK)`); `updatedAt` is not touched. If the site was deleted mid-run the
  condition fails and the just-written HEALTH item is deleted again.
- In a cron run, ok/warn HEALTH items are written as each check completes and failures at the end
  of the run (see "Time bounds").
- `SITEHEALTH / LASTRUN`: startedAt, finishedAt, checked, ok, warn, offline, abandoned, errors,
  batchSize, totalSites, suspect, stoppedEarly (`abandoned` is not included in `checked`). Written in a `finally`, so a crashed run still leaves a summary.
- All numbers are written as ints (the store refuses floats).

## API

Both routes require the SuperAdmin (`admin` Cognito group) and use the JWT authorizer.

`GET /admin/site-health`

```json
{"summary": {"ok": 0, "warn": 0, "offline": 0, "unchecked": 0, "total": 0},
 "lastRun": {"startedAt": "...", "finishedAt": "...", "checked": 0, "ok": 0, "warn": 0, "offline": 0,
             "errors": 0, "abandoned": 0, "batchSize": 0, "totalSites": 0, "suspect": false, "stoppedEarly": false} ,
 "sites": [{"id": "SITE#<uuid>", "title": "", "url": "", "status": "ok|warn|offline|null",
            "reason": "", "httpStatus": 200, "finalUrl": "", "latencyMs": 0, "checkedAt": "",
            "changedAt": "", "failCount": 0, "urlChanged": false}]}
```

`lastRun` is `null` before the first run. Rows are sorted offline, warn, unchecked/URL-changed, ok,
then title. `unchecked` counts sites with no record or with `urlChanged`.

`POST /admin/site-health/check` body `{"siteId": "SITE#<uuid>"}` (the bare uuid is accepted too):
400 without `siteId`, 404 for an unknown site, otherwise a single-attempt check (15 s hard deadline,
under API Gateway's 30 s limit), recorded exactly like the cron, returning `{"site": <row>}`.

Public `GET /sites`, `GET /sites?id=`, `GET /sites/latest` include `healthCheckedAt` only.

## Environment knobs (`fus-site-health`)

| Variable | Default | Meaning |
|----------|---------|---------|
| `TABLE_NAME` | (set by Terraform) | main table |
| `MAX_BATCH` | 150 | upper bound on sites per run |
| `MIN_BATCH` | 25 | lower bound on sites per run (unless fewer sites exist) |
| `TARGET_DAYS` | 7 | target cycle length used for the batch size |
| `CONCURRENCY` | 10 | parallel checks |
| `DRY_RUN` | unset | `1` = check and log results, write nothing (no HEALTH, METADATA or LASTRUN writes) |

Lambda: python3.12, 256 MB, 900 s timeout, code from the shared api zip.

## Cost

Negligible. One run is at most 150 checks on 10 threads, typically well under a minute and bounded
by the 900 s timeout: worst case 0.25 GB × 900 s ≈ 225 GB-s/day (≈ $0.11/month). DynamoDB: one
`byEntity` query over SITE items per run (the projection keeps the payload small, but read capacity
is still billed on full item size, including `scrapedContent`), one over SITEHEALTH, and three small
writes per checked site; cents per month at the current catalog size.

## Caveats

- **No staging isolation.** Staging and production share one Terraform state and one table setup
  (see CLAUDE.md), so the scheduled rule and the Lambda go live as soon as the infra is applied on a
  merge to `development`. Use `DRY_RUN=1` on the function (or the local dry-run script) for a
  baseline before trusting the statuses.
- Outbound checks come from AWS Lambda IPs; some sites bot-block datacenter ranges. Those land in
  `warn`, never `offline`.
- The registrable-domain comparison is the last two labels, so `a.co.uk` → `b.co.uk` is not flagged.
- Lambda has no IPv6 egress: IPv6-only hosts are `warn`, not checked.

## Local baseline

```
python3 scripts/site_health_dryrun.py urls.txt            # table, worst first
python3 scripts/site_health_dryrun.py urls.txt --json     # one JSON object per URL
```

Uses the same checker code; makes real network requests, no AWS calls.
