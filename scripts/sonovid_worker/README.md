# sonovid.ai worker (JIN-16)

Turns Content Studio **sonovid requests** into attached video clips.
sonovid.ai has no public API, so this drives a real Chromium with the
owner's own login, one job at a time:

1. `GET /content/machine/sonovid-requests` (ideas whose script pack has a
   `sonovidPrompt` and no clip yet).
2. Check the sonovid.ai credit balance. Below the floor, it stops.
3. Type the prompt, click **Generate**, and wait for the render (default 15 min).
4. Download the MP4 and check it is a real video (ffprobe if installed,
   else the MP4 `ftyp` magic bytes).
5. `POST …/media/upload-url` (source `sonovid`, AI-generated), multipart
   POST to the presigned S3 URL, then `POST …/media/{mediaId}/confirm`.
   The confirm queues generation for the idea (see
   [`docs/content/README.md`](../../docs/content/README.md), "Machine API").

It runs on the owner's Linux machine (cron, systemd timer or a Paperclip
agent run), **not** in Lambda.

> **Risk.** Automating a site without an API can get the sonovid.ai account
> flagged or suspended. The owner accepted that risk. The automation is also
> fragile: any sonovid.ai UI change can break it (exit code 6). It never
> bypasses CAPTCHAs or bot checks: no stealth plugins, no fingerprint or
> user-agent changes, no solving services. It only paces itself like a
> person (random pauses, typing speed, one job at a time, at most 3 jobs per
> run). If a challenge appears, it stops.

## Install

From the repo root:

```bash
python3 -m venv ~/.venvs/sonovid
~/.venvs/sonovid/bin/pip install -r scripts/sonovid_worker/requirements.txt
~/.venvs/sonovid/bin/python -m playwright install chromium   # add --with-deps on a fresh machine
```

Always run it as a module **from the repo root**
(`python -m scripts.sonovid_worker …`). Running `browser.py` or `cli.py`
directly breaks the imports, because the package's `selectors.py` would
shadow Python's own `selectors` module.

## API token

In the app, open **Content → Settings → API tokens** and create a token
named e.g. `sonovid-worker` with scopes **`ideas:read`** and
**`media:write`** (nothing else). It is shown once (`fus_ct_…`). Store it
as a secret; never commit it.

## Environment

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `CONTENT_API_TOKEN` | yes | | the `fus_ct_…` token above |
| `CONTENT_API_BASE` | yes | | API base URL, see below |
| `SONOVID_LOGIN` | for automatic login | | JSON `{"email": "...", "password": "..."}` (Paperclip secret `SONOVID_LOGIN`) |
| `SONOVID_STATE_KEY` | no | key file | Fernet key for the saved session. If unset, `state.key` (mode 0600) is created in the state dir on first run. Generate one with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `SONOVID_STATE_DIR` | no | `~/.config/funkedupshift/sonovid` | session, ledger, downloads, screenshots, lock |
| `SONOVID_ACCOUNT_ID` | no | all | only handle ideas for this IG account id (`--account-id`) |
| `SONOVID_CREDIT_FLOOR` | no | `100` | never submit when the balance is below this. **Set it to at least one video's cost** (not known yet, check it on the dashboard) |
| `SONOVID_MAX_JOBS` | no | `2` | jobs per run, 1–3 (`--max-jobs`, `--once` = 1) |
| `SONOVID_MAX_ATTEMPTS` | no | `2` | prompt submissions per idea, ever |
| `SONOVID_RENDER_TIMEOUT` | no | `900` | seconds to wait for one render per run |
| `SONOVID_MAX_RENDER_WAITS` | no | `3` | runs that may wait on the same render before it counts as failed |
| `SONOVID_POLL_INTERVAL` | no | `20` | seconds between render checks (plus random jitter) |

**`CONTENT_API_BASE`**: staging and production are served by the same
API Gateway (one Terraform state), so there is one URL, shaped
`https://<api-id>.execute-api.<region>.amazonaws.com`. Get it with either:

```bash
terraform -chdir=infra output -raw apiInvokeUrl
curl -s https://funkedupshift.com/config.js   # window.API_BASE_URL (stage.funkedupshift.com shows the same)
```

## First login

Pick one:

```bash
# A) email + password from SONOVID_LOGIN
python -m scripts.sonovid_worker login

# B) by hand in a browser window (Google sign-in, magic link, 2FA). Needs a display.
python -m scripts.sonovid_worker login --interactive
```

Either way, the Playwright session (cookies + local storage) is saved
**encrypted** to `session.enc` in the state dir. Later runs reuse it, and
`run` logs in again from `SONOVID_LOGIN` only when the session has
expired. If you signed up with Google, use B; the worker never automates a
Google login. The password and token are never written to disk or logs (log
lines and tracebacks are redacted).

## Check, then dry-run, then run

```bash
python -m scripts.sonovid_worker healthcheck      # token + list, session, credits, selectors; changes nothing
python -m scripts.sonovid_worker run --dry-run    # everything except submitting prompts and uploading
python -m scripts.sonovid_worker run --once       # one real job
python -m scripts.sonovid_worker run              # up to SONOVID_MAX_JOBS jobs
```

Add `--headed` to watch the browser and `-v` for debug logs.

## Schedule (every 30 min, never overlapping)

cron (`crontab -e`). `flock -n` skips a run while the previous one is
still going; the worker also holds its own lock in the state dir.

```cron
*/30 * * * * cd /path/to/funkedupshift && . $HOME/.config/funkedupshift/sonovid.env && flock -n /tmp/sonovid-worker.lock $HOME/.venvs/sonovid/bin/python -m scripts.sonovid_worker run >> $HOME/.config/funkedupshift/sonovid/worker.log 2>&1 || /path/to/notify-owner "sonovid worker exit $?"
```

`sonovid.env` (mode 0600) exports the variables above. Or use a systemd
user timer:

```ini
# ~/.config/systemd/user/sonovid-worker.service
[Service]
Type=oneshot
WorkingDirectory=/path/to/funkedupshift
EnvironmentFile=%h/.config/funkedupshift/sonovid.env
ExecStart=/usr/bin/flock -n /tmp/sonovid-worker.lock %h/.venvs/sonovid/bin/python -m scripts.sonovid_worker run

# ~/.config/systemd/user/sonovid-worker.timer
[Timer]
OnCalendar=*:0/30
RandomizedDelaySec=300
Persistent=true
[Install]
WantedBy=timers.target
```

`systemctl --user enable --now sonovid-worker.timer`. For alerts, add
`OnFailure=` to a notify unit. In `EnvironmentFile`, write
`SONOVID_LOGIN` without surrounding quotes.

## Exit codes

Every failure also logs exactly one `ERROR sonovid-worker: … [exit N name]` line.

| Code | Name | Meaning | What to do |
|---|---|---|---|
| 0 | ok | done, nothing to do, or another run is active | nothing |
| 1 | unexpected | bug / crash | rerun with `-v`, report the log |
| 2 | config | missing or bad env/flags, Playwright not installed, session file can't be decrypted | fix the env; for a decrypt error delete `session.enc` and `login` again |
| 3 | auth | sonovid.ai login failed or the session expired (no `SONOVID_LOGIN`) | `login --interactive` |
| 4 | challenge | CAPTCHA / "verify you are human" / Cloudflare check / HTTP 403 or 429 | see below |
| 5 | low-credits | balance below `SONOVID_CREDIT_FLOOR` (or "Insufficient credits"); nothing submitted | top up sonovid.ai |
| 6 | ui-changed | a selector didn't match, or the credit balance is unreadable | see below |
| 7 | api | Content API / S3 error (401 bad or revoked token, 403 missing scope or owner lost Content access, 5xx, network) | fix the token / scopes; retry later |
| 8 | job-failed | a render failed or timed out, or the download wasn't a valid MP4; other jobs in the run may have succeeded | check `ledger.json` (`lastError`) |

### On a challenge (exit 4)

The worker took a screenshot (`screenshots/challenge-*.png` in the state
dir, password fields cleared) and stopped without touching the challenge.
**Do not** add CAPTCHA solvers or stealth tooling. Pause the schedule, open
sonovid.ai in a normal browser (or `--headed`), and check the account. If
the site keeps challenging, run less often (fewer jobs, longer interval) or
stop automating.

### On low credits (exit 5)

Nothing was submitted. Top up, or lower `SONOVID_CREDIT_FLOOR` if it is
higher than one video's cost. Renders already in flight still finish and
attach.

### On a selector change (exit 6)

Every sonovid.ai URL and selector lives in **`selectors.py`**. Edit only
that file. Run with `--headed` (and `healthcheck`) to see what changed. The
error names the constant that failed. Selectors marked `# UNVERIFIED` were
drafted from public pages and must be checked with the real login before
the first unattended run.

## Idempotency (no double spending)

`ledger.json` in the state dir tracks each idea:
`submitted → rendered → downloaded → uploaded → attached` (or `failed`).
"submitted" is written **immediately before** Generate is clicked, so after
a crash the next run looks for the existing render (by its URL, else by
prompt text on `/creations`) instead of submitting again. A downloaded file
is reused, and a confirm that says "upload not found" re-uploads once.
`SONOVID_MAX_ATTEMPTS` caps submissions per idea. To force a retry of an
idea, delete its entry from `ledger.json`.

## Files in the state dir

`session.enc` (encrypted session), `state.key` (if no env key),
`ledger.json`, `downloads/` (deleted after attach), `screenshots/`,
`worker.lock`. All are 0600 in a 0700 dir. Nothing is written inside the
repo. If you point `SONOVID_STATE_DIR` into the checkout, use
`.sonovid-state/` (git-ignored).

## Tests

`src/lambda/tests/test_sonovid_worker.py` (run by PR Check). No network,
browser or Playwright needed.
