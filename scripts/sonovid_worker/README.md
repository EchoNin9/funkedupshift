# sonovid.ai worker (JIN-16)

Turns Content Studio **sonovid requests** into attached video clips.
sonovid.ai has no public API, so this drives a real Chromium with the
owner's own login, one job at a time:

1. `GET /content/machine/sonovid-requests` (ideas whose script pack has a
   `sonovidPrompt` and no clip yet).
2. Check the sonovid.ai credit balance. It keeps a **20% reserve** of the
   plan's credit allowance: if a job would dip into it, it stops (exit 5).
3. Clear the prompt box, type the prompt on one line (newlines and tabs
   become single spaces, so no key submits early), check the box holds
   exactly that, click **Generate**, find our creation's card on
   `/creations` (by the full prompt, then by its creation ID) and wait for
   the render (default 15 min).
4. Download the card's MP4 and check it is a real video (ffprobe if
   installed, else the MP4 `ftyp` magic bytes).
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
| `SONOVID_STATE_KEY` | no | key file | Fernet key for the saved session. If unset, `state.key` (mode 0600) is created in the state dir on first run. Generate one with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `SONOVID_STATE_DIR` | see below | `~/.config/funkedupshift/sonovid` | session, ledger, downloads, screenshots, lock. **Set it (absolute path) whenever the worker runs as another OS user or with another `$HOME` than the `login --interactive` did**, see [State dir](#state-dir-sonovid_state_dir) |
| `SONOVID_ACCOUNT_ID` | no | all | only handle ideas for this IG account id (`--account-id`) |
| `SONOVID_CREDIT_RESERVE_PCT` | no | `20` | share of the plan's credit allowance to keep unspent, 0–100. See [Credit reserve](#credit-reserve) |
| `SONOVID_CREDIT_ALLOWANCE` | no | `7500` (Plus, monthly) | the plan's credits per period, used when the app doesn't show a total. **Yearly plan: set it to the yearly allocation** (e.g. `90000`) |
| `SONOVID_CREDITS_PER_RENDER` | no | unknown | one render's cost. If set, a job is skipped when `balance - cost` would go below the floor; if not, when `balance` is below it |
| `SONOVID_CREDIT_FLOOR` | no | unset | absolute floor in credits; overrides the reserve % and allowance when set |
| `SONOVID_MAX_JOBS` | no | `2` | jobs per run, 1–3 (`--max-jobs`, `--once` = 1) |
| `SONOVID_MAX_ATTEMPTS` | no | `2` | prompt submissions per idea, ever |
| `SONOVID_RENDER_TIMEOUT` | no | `900` | seconds to wait for one render per run |
| `SONOVID_MAX_RENDER_WAITS` | no | `3` | runs that may wait on the same render before it counts as failed |
| `SONOVID_POLL_INTERVAL` | no | `20` | seconds between render checks (plus random jitter) |
| `SONOVID_LOGIN` | no (legacy) | | JSON `{"email": "...", "password": "..."}` for an email + password account. **Not used**: the owner signs in with SSO, see [First login](#first-login-sso) |

**`CONTENT_API_BASE`**: staging and production are served by the same
API Gateway (one Terraform state), so there is one URL, shaped
`https://<api-id>.execute-api.<region>.amazonaws.com`. Get it with either:

```bash
terraform -chdir=infra output -raw apiInvokeUrl
curl -s https://funkedupshift.com/config.js   # window.API_BASE_URL (stage.funkedupshift.com shows the same)
```

## First login (SSO)

The owner signs in to sonovid.ai with **SSO**, so the login is done by hand,
once, in a browser window the worker opens (needs a display):

```bash
python -m scripts.sonovid_worker login --interactive
```

Sign in as usual (SSO, 2FA if asked) within 10 minutes. The worker only
waits; it never types into or automates the SSO page. The Playwright
session (cookies + local storage) is then saved **encrypted** to
`session.enc` in the state dir, and every later `run` / `healthcheck`
reuses it.

When the session expires, `run` and `healthcheck` stop with exit 3 and one
line:

```
ERROR sonovid-worker: sonovid.ai session missing or expired (state dir …). Run `python -m scripts.sonovid_worker login --interactive` and sign in by hand; … [exit 3 auth]
```

Run that command again (as the same user, or with the same
`SONOVID_STATE_DIR`) and the next scheduled run carries on.

*Legacy:* for an email + password account, `SONOVID_LOGIN` plus a plain
`python -m scripts.sonovid_worker login` still works, and `run` then logs in
again by itself when the session expires. It is not needed for SSO and does
not have to be created. The password and token are never written to disk or
logs (log lines and tracebacks are redacted).

### State dir (`SONOVID_STATE_DIR`)

The saved session lives in the state dir, which defaults to
`~/.config/funkedupshift/sonovid` of **whoever runs the worker**. If the
scheduled runs use a different OS user or a different `$HOME` than your
`login --interactive` did (a Paperclip agent run, for example, has its own
`HOME`), they will not find the session and exit 3. Set the same absolute
path for both, e.g.

```bash
export SONOVID_STATE_DIR=/home/<user>/.config/funkedupshift/sonovid
```

and make sure that user can read it (the dir is 0700). If the session is
encrypted with a key file (no `SONOVID_STATE_KEY`), `state.key` sits in the
same dir, so both runs use it. `healthcheck` logs the state dir it resolved
(the path only, never the key).

## Check, then dry-run, then run

```bash
python -m scripts.sonovid_worker healthcheck      # state dir, token + list, session, selectors, credits vs reserve; changes nothing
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
`OnFailure=` to a notify unit. In `EnvironmentFile`, write values
without surrounding quotes.

## Exit codes

Every failure also logs exactly one `ERROR sonovid-worker: … [exit N name]` line.

| Code | Name | Meaning | What to do |
|---|---|---|---|
| 0 | ok | done, nothing to do, another run is active, or a render is still in progress (INFO line; checked again next run) | nothing |
| 1 | unexpected | bug / crash | rerun with `-v`, report the log |
| 2 | config | missing or bad env/flags (e.g. `SONOVID_CREDIT_RESERVE_PCT` outside 0–100), credit allowance unknown, credit balance above the 7,500 Plus default allowance with `SONOVID_CREDIT_ALLOWANCE` unset (yearly plan or top-ups), Playwright not installed, session file can't be decrypted | fix the env (yearly Plus: `SONOVID_CREDIT_ALLOWANCE=90000`, or set `SONOVID_CREDIT_FLOOR`); for a decrypt error delete `session.enc` and `login --interactive` again |
| 3 | auth | no saved session or it expired (SSO: only you can renew it), a login wall appeared mid-run (screenshot saved), or the legacy `SONOVID_LOGIN` login failed | `python -m scripts.sonovid_worker login --interactive`; check `SONOVID_STATE_DIR` if runs use another user / `$HOME` |
| 4 | challenge | CAPTCHA / "verify you are human" / Cloudflare check / HTTP 403 or 429 | see below |
| 5 | low-credits | a submission would dip into the credit reserve (balance below the floor, or below floor + `SONOVID_CREDITS_PER_RENDER` when set; floor = 20% of the allowance by default), or sonovid.ai said "Insufficient credits" (before or after Generate; the job is rolled back to not-submitted) | top up sonovid.ai, or wait for the next credit period; see below |
| 6 | ui-changed | a selector didn't match, the credit balance is unreadable, more than one new creation matches the prompt, a matching card shows no ID, our creation isn't listed and no card on `/creations` shows an ID and a prompt (a selector change, or `/creations` was emptied: then flag the job by hand), or the "View full prompt" dialog didn't open / close | see below; nothing is resubmitted |
| 7 | api | Content API error (401 bad or revoked token, 403 missing scope or owner lost Content access, 5xx, network, a 3xx redirect: never followed, so the token never leaves `CONTENT_API_BASE`) or S3 refused the upload (403: presigned URL expired / policy mismatch) | fix the token / scopes; retry later |
| 8 | job-failed | at least one job failed or now needs manual action (sonovid.ai failed the render; bad download; API rejected the clip; render stuck or not found on `/creations`; the prompt box didn't hold exactly the prompt, so Generate wasn't clicked; prompt blank, under 3 or over 2,000 chars; new submissions paused, see "Needs attention"). An `ideaId` that isn't a UUID is only a WARNING (skipped, exit 0). One ERROR line lists them; other jobs in the run may have succeeded | check `ledger.json` (`lastError`, `needsAttention`); see "Needs attention" |

### On a challenge (exit 4)

The worker took a screenshot (`screenshots/challenge-*.png` in the state
dir, password fields cleared) and stopped without touching the challenge.
**Do not** add CAPTCHA solvers or stealth tooling. Pause the schedule, open
sonovid.ai in a normal browser (or `--headed`), and check the account. If
the site keeps challenging, run less often (fewer jobs, longer interval) or
stop automating.

### On low credits (exit 5)

Nothing was submitted: the job would have used credits from the reserve.
Renders already in flight still finish and attach. The ERROR line shows the
balance and the floor (`… below the reserve (floor 1500 = 20% of 7500,
allowance from …)`). Either top up / wait for the next credit period, or,
if you mean to spend the reserve, lower `SONOVID_CREDIT_RESERVE_PCT` (or set
an absolute `SONOVID_CREDIT_FLOOR`). If the allowance in the message is
wrong for your plan, set `SONOVID_CREDIT_ALLOWANCE`.

### Credit reserve

The worker keeps `SONOVID_CREDIT_RESERVE_PCT` (default **20**) percent of
the plan's credit allowance unspent:

```
floor = ceil(allowance × reserve% / 100)        # Plus: ceil(7500 × 20 / 100) = 1500
```

Before each submission it logs `credit balance N (floor F = 20% of M,
allowance from …)` and skips the job when `balance < floor`, or, if
`SONOVID_CREDITS_PER_RENDER` is set, when `balance - cost < floor`.
`healthcheck` logs the same line and exits 5 under the same rule: when
`balance < floor`, or, with `SONOVID_CREDITS_PER_RENDER` set, when
`balance - cost < floor`.

The allowance `M` comes from the first of:

1. **the app**, if the balance element shows a total such as
   `750 / 7,500 credits` (`selectors.CREDIT_ALLOWANCE_REGEX`, unverified);
2. **`SONOVID_CREDIT_ALLOWANCE`**;
3. **7,500**, the Plus plan's "7,500 credits per month" on the public
   [pricing page](https://sonovid.ai/pricing) (read 2026-12-07). The same
   page says yearly subscribers get the whole year's credits at once: on a
   yearly plan set `SONOVID_CREDIT_ALLOWANCE` to that yearly total, or the
   floor will be far too low.

If none is available the worker exits 2 and names the variable to set. An
explicit `SONOVID_CREDIT_FLOOR` (absolute credits) overrides all of this.

**Balance above the allowance.** A balance larger than the allowance means
the allowance is too small for the plan, so the reserve would be too:

- allowance from the **7,500 Plus default** (`SONOVID_CREDIT_ALLOWANCE`
  unset, no total in the app): `run` and `healthcheck` stop with **exit 2**
  before submitting anything. The plan is probably yearly (e.g. 90,000 up
  front) or has top-ups: set `SONOVID_CREDIT_ALLOWANCE` to the plan's
  per-period total (e.g. `90000` for yearly Plus), or `SONOVID_CREDIT_FLOOR`;
- allowance from **the app or `SONOVID_CREDIT_ALLOWANCE`**: one WARNING
  naming `SONOVID_CREDIT_ALLOWANCE`, then the job continues;
- **`SONOVID_CREDIT_FLOOR`** set: no check.

The balance is unreadable (exit 6, nothing submitted) when the balance
element:

- has any **used / usage / spent / consumed** wording anywhere, e.g.
  `6,750 / 7,500 credits used`, `Used 6,750 / 7,500 credits`,
  `Usage: 6,750 / 7,500 credits` or `6,750 of 7,500 credits consumed`,
  including a usage word glued on (`1,250 creditsSpent`, `totalUsed …`,
  `1,250 CREDITSUSED`). That is usage, not a balance, so no balance or
  total is read from it (`unused`, `unspent` and `misusage` don't count);
- has **lowercase text glued straight after "credit(s)"**, e.g.
  `5,000 credited` or `1 creditor` (another word, not the credits unit).
  The exceptions are `left` and `remaining` (`1,250 creditsleft` reads
  1250). Uppercase glued text is the next UI label and still parses
  (`1,250 creditsTop up` reads 1250), unless it is a plan word below
  (`1,250 creditsPerMonth`);
- has **plan / period / quota wording**: per, month(ly), mo, pm, week(ly),
  day / daily, year(ly), yr, annual(ly), every, plan, tier, subscription,
  renews, total, included, allowance, quota, max(imum), limit, up to, or a
  plan name (plus, pro, premium, starter, basic, business, enterprise),
  or a slash before a word (`7,500 credits/mo`, `p/m`). That may be the
  plan's allowance, not the balance. This list can't be complete, so the
  next rule is the real guard;
- has **any number besides the balance** (and the total in
  `750 / 7,500 credits`), e.g. `1,250 left of 7,500 credits`,
  `Plus 7,500 credits monthly · 300 credits` or `Bonus 500 credited ·
  750 credits`: which one is the balance would be a guess;
- shows a total **smaller than the balance** (`7,500 / 750 credits`);
- has a **minus sign** (any dash) **touching a number** (`-50 credits`;
  `Balance — 1,250 credits`, with a space, is a separator and parses).

The balance is read only from `selectors.CREDIT_BALANCE` (the balance
element). It never falls back to "N credits" text anywhere in the header,
because that can be a plan label. `CREDIT_BALANCE` is still `# UNVERIFIED`:
if it doesn't match the real app, `healthcheck` and `run` exit 6 until it is
fixed in `selectors.py`.

`run` with an empty queue does not check the session, so use `healthcheck`
to catch an expired SSO session early.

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
- **Finding our render:** sonovid.ai opens no page per creation.
  `/creations` is a grid of cards, newest first (checked with the real
  login, 2026-12-10). Each card shows:
  - the prompt cut to about 60 characters plus "...";
  - a **View full prompt** button that opens a dialog with the whole prompt;
  - `ID: <creation id>`;
  - an inline video once the render is done;
  - a **Download** button.

  The worker finds our card by the **full** prompt saved in the ledger,
  ignoring whitespace and case. The preview only rules cards out; a cut
  preview is always confirmed in the dialog. Creations that already matched
  before Generate was clicked are ignored.

  The creation ID then becomes the job's `renderRef`. From then on the card
  is located by that ID, never by its place in the grid, so a new creation at
  the top can't be mistaken for ours. Older ledgers that hold
  `…/creations/<id>` URLs still work.

  The worker stops with exit 6 instead of guessing when any of these happen:
  - more than one new creation matches;
  - a matching card shows no ID;
  - the ledger excludes a creation it can't name.
- **Ready / failed** are read from our card only. Ready means it has a video.
  Failed means sonovid.ai's failure wording appears on the card, outside the
  prompt preview, so a prompt that mentions "generation failed" doesn't count.
- **Download:** the card's video URL (a plain MP4), or the card's Download
  button if that request fails.
- Everything that goes wrong **after** a paid render keeps the job at its
  step and never submits again:
  - still rendering → INFO, exit 0, checked next run; after
    `SONOVID_MAX_RENDER_WAITS` runs it is flagged *needs attention*;
  - not found on `/creations` → INFO, exit 0; after
    `SONOVID_MAX_RENDER_WAITS` runs it is flagged *needs attention*
    (exit 8 once; later runs skip it, so other ideas keep running). If no
    card on `/creations` shows an ID and a prompt, that is a selector
    change, not "not found": exit 6, and the run stops before any new
    idea is submitted;
  - download not a valid MP4 → back to `rendered`, downloaded again next
    run; after 3 bad downloads it is flagged *needs attention*;
  - API rejects the clip (400 / 404 / 413) → flagged *needs attention*,
    the file is kept; 409 or a network error → retried next run;
  - confirm says "upload not found" → uploaded again once.

### Needs attention

A flagged idea is skipped (with a WARNING) until you act. The run that
flagged it exits 8. Look at `needsAttention` / `lastError` in `ledger.json`.

**New submissions pause** when **2** ideas the API still lists are flagged
"not found on `/creations`" or "prompt box didn't hold the prompt" (ledger
`flag` `not_found` / `prompt_not_typed`). Two of those suggest the matching
or typing is broken for every job, and each new idea would be a paid render
nobody can find. In-flight jobs still finish, but no new idea is submitted.
Every such run exits 8 and names the flagged ideas (`--dry-run` logs "would
NOT submit" instead). One flag on its own does not pause the queue. Resolve
the flags as below and submissions resume.

- **Fix and retry the same step** (no new credits): fix the cause, then
  delete the `needsAttention` key from that idea's entry. The next run
  carries on from its `status`. For a render stuck or not found, also
  delete `renderWaits` / `renderMisses`, or the next miss flags it again.
- **The clip is fine but the API rejected it:** upload
  `downloads/<ideaId>.mp4` by hand in the app, then delete the entry.
- **Start over with a new paid render:** delete the idea's whole entry.
- **Resolved by hand** (e.g. you found the clip on `/creations` and attached
  it in the app): once the API no longer lists the idea, its entry no
  longer counts toward the pause; delete the entry if you like.

## Files in the state dir

`session.enc` (encrypted session), `state.key` (if no env key),
`ledger.json`, `downloads/` (deleted after attach or when an idea runs out of attempts; kept for a rejected clip), `screenshots/`,
`worker.lock`. All are 0600 in a 0700 dir. Nothing is written inside the
repo. Runs as another user / `$HOME`: see
[State dir](#state-dir-sonovid_state_dir). If you point `SONOVID_STATE_DIR` into the checkout, use
`.sonovid-state/` (git-ignored).

## Tests

`src/lambda/tests/test_sonovid_worker.py` (API client incl. contract tests
against the real `content/media.py` + `content/machine.py`, ledger, worker,
CLI) and `test_sonovid_worker_browser.py` (the browser driver against a
fake page). Both run in PR Check. No network, browser or Playwright needed.
