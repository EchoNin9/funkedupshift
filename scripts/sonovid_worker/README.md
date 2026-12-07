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
python -m scripts.sonovid_worker run --dry-run    # read-only: lists jobs, checks session + credits, logs each next step
python -m scripts.sonovid_worker run --once       # one real job
python -m scripts.sonovid_worker run              # up to SONOVID_MAX_JOBS jobs
```

Add `--headed` to watch the browser and `-v` for debug logs.

## Schedule (every 30 min, never overlapping)

cron (`crontab -e`). `flock -n -E 0` skips a run while the previous one is
still going, and exits 0 so the skip is not reported as a failure; the worker also holds its own lock in the state dir.

```cron
*/30 * * * * cd /path/to/funkedupshift && . $HOME/.config/funkedupshift/sonovid.env && flock -n -E 0 /tmp/sonovid-worker.lock $HOME/.venvs/sonovid/bin/python -m scripts.sonovid_worker run >> $HOME/.config/funkedupshift/sonovid/worker.log 2>&1 || /path/to/notify-owner "sonovid worker exit $?"
```

`sonovid.env` (mode 0600) exports the variables above. Or use a systemd
user timer:

```ini
# ~/.config/systemd/user/sonovid-worker.service
[Service]
Type=oneshot
WorkingDirectory=/path/to/funkedupshift
EnvironmentFile=%h/.config/funkedupshift/sonovid.env
ExecStart=/usr/bin/flock -n -E 0 /tmp/sonovid-worker.lock %h/.venvs/sonovid/bin/python -m scripts.sonovid_worker run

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
| 0 | ok | done, nothing to do, another run is active, or a render is still in progress (INFO line; checked again next run) | nothing |
| 1 | unexpected | bug / crash | rerun with `-v`, report the log |
| 2 | config | missing or bad env/flags, Playwright not installed, session file can't be decrypted | fix the env; for a decrypt error delete `session.enc` and `login` again |
| 3 | auth | sonovid.ai login failed, the session expired (no `SONOVID_LOGIN`), or a login wall appeared mid-run (screenshot saved) | `login --interactive` |
| 4 | challenge | CAPTCHA / "verify you are human" / Cloudflare check / HTTP 403 or 429 | see below |
| 5 | low-credits | balance below `SONOVID_CREDIT_FLOOR`, or "Insufficient credits" (before or after Generate; the job is rolled back to not-submitted) | top up sonovid.ai |
| 6 | ui-changed | a selector didn't match, the credit balance is unreadable, our creation isn't found on `/creations` after `SONOVID_MAX_RENDER_WAITS` runs, or more than one new creation matches the prompt | see below; nothing is resubmitted |
| 7 | api | Content API error (401 bad or revoked token, 403 missing scope or owner lost Content access, 5xx, network) or S3 refused the upload (403: presigned URL expired / policy mismatch) | fix the token / scopes; retry later |
| 8 | job-failed | at least one job failed or now needs manual action (sonovid.ai failed the render; bad download; API rejected the clip; render stuck). One ERROR line lists them; other jobs in the run may have succeeded | check `ledger.json` (`lastError`, `needsAttention`); see "Needs attention" |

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
`submitted → rendered → downloaded → uploaded → attached`.

- **Credits are spent only by a submission**, and an idea is submitted only
  when it is new, or when sonovid.ai itself showed **"failed" on our
  creation** (ledger status `failed`). `SONOVID_MAX_ATTEMPTS` caps
  submissions per idea.
- "submitted" is written **immediately before** Generate is clicked. After a
  crash, the next run looks for the existing render instead of submitting
  again. If sonovid.ai answers "Insufficient credits" after the click, the
  entry is rolled back (nothing was rendered).
- **Finding our render:** by the creation URL saved after Generate, else on
  `/creations` by the **full** prompt (the one saved in the ledger, ignoring
  whitespace and case). Creations that already matched before Generate was
  clicked are ignored. If more than one new creation matches, the worker
  stops with exit 6 instead of guessing.
- Everything that goes wrong **after** a paid render keeps the job at its
  step and never submits again:
  - still rendering → INFO, exit 0, checked next run; after
    `SONOVID_MAX_RENDER_WAITS` runs it is flagged *needs attention*;
  - not found on `/creations` → INFO, exit 0; after
    `SONOVID_MAX_RENDER_WAITS` runs, exit 6 every run until fixed;
  - download not a valid MP4 → back to `rendered`, downloaded again next
    run; after 3 bad downloads it is flagged *needs attention*;
  - API rejects the clip (400 / 404 / 413) → flagged *needs attention*,
    the file is kept; 409 or a network error → retried next run;
  - confirm says "upload not found" → uploaded again once.

### Needs attention

A flagged idea is skipped (with a WARNING) until you act. The run that
flagged it exits 8. Look at `needsAttention` / `lastError` in `ledger.json`:

- **Fix and retry the same step** (no new credits): fix the cause, then
  delete the `needsAttention` key from that idea's entry. The next run
  carries on from its `status`.
- **The clip is fine but the API rejected it:** upload
  `downloads/<ideaId>.mp4` by hand in the app, then delete the entry.
- **Start over with a new paid render:** delete the idea's whole entry.

## Files in the state dir

`session.enc` (encrypted session), `state.key` (if no env key),
`ledger.json`, `downloads/` (deleted after attach or when an idea runs out of attempts; kept for a rejected clip), `screenshots/`,
`worker.lock`. All are 0600 in a 0700 dir. Nothing is written inside the
repo. If you point `SONOVID_STATE_DIR` into the checkout, use
`.sonovid-state/` (git-ignored).

## Tests

`src/lambda/tests/test_sonovid_worker.py` (API client incl. contract tests
against the real `content/media.py` + `content/machine.py`, ledger, worker,
CLI) and `test_sonovid_worker_browser.py` (the browser driver against a
fake page). Both run in PR Check. No network, browser or Playwright needed.
