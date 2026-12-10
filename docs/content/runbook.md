# Content Studio runbook

How to run Content Studio day to day: give people access, connect Instagram
accounts, feed in ideas, approve drafts, and what it costs. The engineering
reference (data model, API, state machine, render internals) is
[README.md](README.md). This page links to it instead of repeating it.

All AWS commands use `--profile echo9 --region us-east-1`. They are for the
owner to run. Never paste a token into a task, comment or chat, and keep any
local token file private (`chmod 600`, outside the repo).

| Page | What it is for |
|---|---|
| `/content/accounts` | add / edit Instagram accounts, tokens, schedule, auto-publish |
| `/content/ideas` | create ideas, upload media, see drafts and their warnings |
| `/content/approvals` | approval queue, scheduled and published posts |
| `/content/settings` | machine API tokens, integration status (Pexels, Drive), music beds |

## 1. Access

Admins (Cognito group `admin`) always have access. Everyone else needs the
custom group **`Content`**:

1. An admin opens **Admin → Membership**. If there is no group named exactly
   `Content` (capital C), create it. This is a one-time data step, not
   Terraform.
2. An admin or manager **other than the member** adds the user to `Content`.

Rules (from `content/access.py` and `ADMIN_MANAGED_GROUPS` in `api/handler.py`):

- `Content` can't be self-joined: it is hidden from Profile → Groups and
  `POST /me/groups` answers 403.
- A membership only counts if someone else added it (`addedBy` is set and is
  not the member). A manager who adds themselves is still locked out.
- For anyone without access, Content routes answer 403, except
  `GET /content/me`, which answers 200 with `canAccess: false`. The machine
  API (`/content/machine/*`) answers 401/403 based on its token instead.

Details: [README → Access](README.md#access-the-content-group).

## 2. Adding Instagram accounts

On `/content/accounts` click **Add account** and fill in the handle (required),
the **Instagram user ID** (`igUserId`, needed if the account will use its own
token), and optionally a Drive folder ID, style notes and the schedule. Each
owner can have up to 25 accounts and one account per handle.

An account can publish only once it has a token. There are three ways to give
it one:

| Way | Who | How |
|---|---|---|
| a. UI | owner (or an admin) | Accounts → **Edit** → *Set access token (write-only)* → **Save token** |
| b. CLI | owner | `put-parameter` to the content path (below) |
| c. Import | admin | **Import social accounts**: creates an account per social-module Instagram account and reuses the social module's token |

**b. CLI.** You need your Cognito `sub` (the account's `ownerSub`) and the
`accountId`. The Accounts page doesn't show either. The simplest way to get
them is the browser's DevTools → Network → the `GET /content/accounts`
response. Then:

```bash
# IG_ACCESS_TOKEN is already in your environment (read from a file, not typed on the command line)
aws ssm put-parameter --profile echo9 --region us-east-1 \
  --name "/funkedupshift/content/<ownerSub>/<accountId>/access-token" \
  --type SecureString --key-id alias/aws/ssm --overwrite \
  --value "$IG_ACCESS_TOKEN"
unset IG_ACCESS_TOKEN
```

**c. Import gotcha.** Import **skips** any social account whose handle you
already have as a manual account (it never creates two accounts for one
handle). The response lists it under `skipped`. To keep the manual account
and reuse the social module's token, copy the token yourself. Don't echo it:

```bash
IG_ACCESS_TOKEN="$(aws ssm get-parameter --profile echo9 --region us-east-1 \
  --name "/funkedupshift/social/instagram/<socialAccountId>/access-token" \
  --with-decryption --query Parameter.Value --output text)"
aws ssm put-parameter --profile echo9 --region us-east-1 \
  --name "/funkedupshift/content/<ownerSub>/<accountId>/access-token" \
  --type SecureString --key-id alias/aws/ssm --overwrite \
  --value "$IG_ACCESS_TOKEN"
unset IG_ACCESS_TOKEN
```

`<socialAccountId>` is the slug in the social module (for example
`funkedupshift`; see the table in
[instagram-setup.md](../social/instagram-setup.md)). The alternative is to
delete the manual account and run Import again, but that deletes its ideas and
drafts.

Things to know about tokens:

- **Own token needs `igUserId`.** With a content-path token, approve answers
  409 until the account's Instagram user ID is set. Use the
  `instagram_business_account.id` (starts `17841`), not the Page ID; see
  [instagram-setup.md §1](../social/instagram-setup.md#1-per-account-parameters).
- **Imported accounts** with no token of their own publish with the social
  module's token and show "Uses social module token". If you set a token on
  one, that token wins.
- **Expiry and refresh.** The publishing token is the Page access token, which
  Meta documents as non-expiring. The monthly validator
  (`fus-social-token-refresh`) checks the social-module tokens; see
  [instagram-setup.md §3–4](../social/instagram-setup.md#3-optional--long-lived-user-token).
  It does not check tokens stored under `/funkedupshift/content/...`.
- **A copied token lives in two places.** If you replace the social token,
  copy the new one to the content path too, or the content account keeps
  publishing with the old one (and fails once it is revoked).
- Tokens are write-only. The Accounts page shows only a status badge:
  *Has token*, *No token*, *Token: Unknown* (the SSM check failed), or, for an
  imported account without its own token, *Uses social module token*. Deleting the account deletes its content-path parameter.

Details: [README → Access tokens](README.md#access-tokens),
[README → Admin: import social accounts](README.md#admin-import-social-accounts).

## 3. Adding ideas

On `/content/ideas`: pick the account, give a **title** and **notes**, then
**upload the clips and photos** for the idea (Source: *My own photo/video* or
*Made in Gemini*; Gemini uploads are marked AI-generated). Images:
JPEG/PNG/WebP ≤ 25 MB. Video: MP4/MOV ≤ 300 MB. Up to 40 files per idea.
Media can be added while the idea is `idea`, `failed` or `rejected`.

**Links are reference only.** The `links` field goes to the scriptwriter as
context. Nothing is downloaded from a link and no link ends up in a Reel
(`generate.py` and `render.py` never read it). If you want a clip in the
Reel, upload it.

What a Reel is built from, per shot: the media the script names → Pexels
b-roll for the shot's query → your other uploaded media → a Pexels search on
the shot description → a plain background. Voiceover is Polly (neural voice
`Matthew` by default, Terraform variable `contentPollyVoice`) with burned-in
captions, plus a music bed if you uploaded one. **With no media, no Pexels key
and no music, a Reel is voiceover and captions over a plain background.**
Stills (carousel, image, Story) use your images as backgrounds, or a plain
colour.

Optional inputs:

| Input | Set up | While missing |
|---|---|---|
| Pexels b-roll | SSM SecureString `/funkedupshift/content/pexels/api-key` | draft warning "pexels not configured" |
| Music beds | Settings → *Music beds* (royalty-free only, up to 20; one is picked per idea) | draft warning "no music bed" |
| Google Drive folder | see below | nothing is copied |

**Google Drive (optional, per account).** Put the folder id in the account's
*Google Drive folder ID*, share the folder (Viewer) with the service account's
email, and store the service account's JSON key as SSM SecureString
`/funkedupshift/content/google-drive/service-account-json`. Every 15 minutes
`fus-content-drive-poller` copies new image/video files (up to 10 per account
per run) into the account's open Drive idea (the newest one from Drive that
has no script yet), or a new "Google Drive upload YYYY-MM-DD" idea. Start a
file name with `ai-` or `ai_`, or put `gemini` in it, to mark the file as
AI-generated. Commands for both
SSM parameters: [README → SSM parameters](README.md#ssm-parameters-the-owner-creates-none-are-created-by-terraform).
Add `--profile echo9 --region us-east-1` to those commands; the README
examples leave them out.
Settings shows whether Pexels and Drive are configured.

**From idea to draft:**

1. **Script.** The scriptwriter, a Paperclip routine on the owner's Claude
   subscription (JIN-17), picks up ideas in `idea` with no script pack (up to
   5 per run, oldest first) and submits a script pack. Until then the Ideas
   page shows "Waiting for a script pack" and *Generate now* is disabled.
   Setup: [README → Scriptwriter routine](README.md#scriptwriter-routine-jin-17).
2. **sonovid clip (optional).** If the pack asks for one, the idea waits until
   the sonovid worker (JIN-16, runs on the owner's machine) attaches the clip.
   See [scripts/sonovid_worker/README.md](../../scripts/sonovid_worker/README.md).
3. **Render.** Generation is queued automatically and renders one draft per
   format in the pack. Drafts appear in `/content/approvals`. Draft warnings
   and failure reasons are shown on the idea on `/content/ideas`.

## 4. Approve, reject, regenerate

On `/content/approvals` (only the draft's owner can act; admins can view):

| Action | What happens |
|---|---|
| Edit caption / hashtags → **Save** | allowed while `pending_approval`; ≤ 2,200 characters and ≤ 30 hashtags in total |
| **Approve** (or **Save & approve**) | takes the account's next free slot (section 6), hands the post to the social publisher, draft becomes `scheduled` |
| **Reject** (optional note, ≤ 1,000 chars) | draft becomes `rejected`; nothing is posted |
| **Cancel (reject)** on an approved/scheduled post | cancels the social post and its schedule, frees the slot, draft becomes `rejected`. 409 if it is already publishing or published |
| **Regenerate** | rejects the draft and sends the idea back to `idea` **with its script pack cleared**, so it waits for the next scriptwriter run to write a new pack, then renders again. A scheduled draft must be cancelled first. **Caution:** the new pack produces a new draft for *every* format in it, not just this one, and the idea's other drafts are not touched. Before regenerating, reject the other pending drafts you don't want duplicated and turn auto-publish off; otherwise formats that are already scheduled or published can be posted again (with auto-publish on, with no review) |

Draft statuses:

| Status | Meaning |
|---|---|
| `generating` | being rendered |
| `pending_approval` | in the queue |
| `approved` | slot taken, hand-off to social in progress (or its outcome unknown; you can still cancel it) |
| `scheduled` | social holds the post and an EventBridge schedule for the slot |
| `published` | live; *View post* links to it |
| `failed` | render failed: the reason (`failureReason`) is shown on the idea on `/content/ideas`, not on the approvals page. Publishing failed: `error` is shown under *Scheduled & published* |
| `rejected` | rejected, cancelled or regenerated |

**Publish failures.** The social publisher makes up to 3 attempts (the
first try plus 2 retries), 5 minutes apart. After the third failed attempt it sends an SNS alert (topic `fus-social-alerts`, like
any other social failure), and the draft becomes `failed` with `error` set,
shown in red under *Scheduled & published*. A failed draft frees its slot.
If an admin retries the post in the social UI and it succeeds, the draft
moves to `published`.

If approve returns 502, the hand-off failed. Either the draft is back in the
queue with `error`, or (outcome unknown) it stays `approved`: cancel it or
wait for the result. Full state machine: [README → Approval & publishing](README.md#approval--publishing-jin-13).

## 5. Auto-publish

Each account has **Auto-publish (skip the approval queue)** under Accounts →
Edit. Only the account's owner can change it (an admin editing someone else's
account gets 403). It is off on new and imported accounts.

When it is on, at the end of each generate run the worker notifies the
content API, which runs `publishing.onDraftReady` for each new
`pending_approval` draft: the same approve path as the button (next free slot,
hand-off), recorded as `approvedBy: "auto"`. **Posts go out with no human
review.** If an auto-approve fails before the hand-off (no token, no
`igUserId`, no free slot), the draft stays in the queue and the reason is only
in the `fus-content-api` logs. If the hand-off itself fails, the draft either
goes back to the queue with `error` set or, when the outcome is unknown, stays
`approved` (holding its slot) under *Scheduled & published*. That is the same
as an approve 502; see [section 4](#4-approve-reject-regenerate).

To switch it off: Accounts → Edit → untick → **Save changes**. Drafts
generated after that wait for approval. Posts that were already scheduled
stay scheduled; cancel them on `/content/approvals` if needed.

Details: [README → Auto-publish](README.md#auto-publish-and-the-generation-hook).

## 6. Posting schedule

Every account is created (or imported) with `DEFAULT_SCHEDULE` from
`content/models.py`. The live @funkedupshift account uses it unchanged:

| Format | Lane | Days | Times (America/Vancouver) | Weekly cap |
|---|---|---|---|---|
| Reel | feed | Tue, Thu, Sat, Sun | 11:00, 18:00 | slots only |
| Carousel | feed | Tue, Thu, Sat, Sun | 11:00, 18:00 | 2 per week |
| Image | feed | Tue, Thu, Sat, Sun | 11:00, 18:00 | 2 per week |
| Story | story | Tue, Thu, Sat, Sun (Stories on post days) | 11:00, 18:00 | slots only |

- **One lane for feed posts.** Reels, carousels and images share the feed
  lane: at most one feed post per slot, so 8 feed posts a week (about 34 a
  month). Stories have their own lane: a Story can go out at the same time as a
  feed post, never with another Story.
- **Next free slot.** On approve, the draft takes the earliest free slot in
  its lane that is at least 2 minutes from now. A carousel or image over its
  weekly cap (Mon–Sun, Vancouver time) goes to a later week; it doesn't fail.
  If more drafts are approved than there are slots, they queue into later
  weeks. The slot is fixed at approve time.
- **Capacity.** The default schedule posts at most ~34 feed posts a month,
  of which at most ~17 carousels + images. ~30 Reels + 30 feed stills a month
  is more than that: add days or windows, or expect a growing backlog.
- **Windows.** Only the start of each window is used (`11:00-12:00` → 11:00).
- **Time zone (tzdata).** Times are wall-clock in the account's time zone,
  computed with the runtime's IANA tzdata. tzdata 2026f moves
  `America/Vancouver` to permanent UTC-7 from 2026-11-01. A runtime with older
  tzdata still applies PST/PDT, so in winter an "11:00" slot is 11:00 PST,
  which is 12:00 on a UTC-7 clock. `scheduledAtLocal` on the draft shows the
  offset that was used. See [README → Slot assignment](README.md#slot-assignment-contentslotspy).

**Changing an account's schedule:** Accounts → **Edit** → *Schedule*:
Timezone, *Reel windows* (`HH:MM-HH:MM`, comma separated, up to 12),
*Reel days*, *Carousels per week*, *Images per week* (0–50; 0 means that format
can't be approved), *Stories on post days* (off = Stories every day). The
"Reel" days and windows apply to all feed posts. **Save changes.** It applies
to future approvals only; scheduled posts keep their slot (cancel and
re-approve to move one).

## 7. Monthly cost

Assumptions: ~30 Reels + 30 stills a month (≈ 60 generate runs), one
account, light SPA use, us-east-1 list prices at the time of writing, **free
tiers ignored** unless noted (Lambda's always-free 400k GB-s / 1M requests a
month would cover most of the Lambda lines if the rest of the account
doesn't use it up). Starts from [README → Cost](README.md#cost-estimate-30-reels--30-stills-a-month).

### AWS

| Item | Assumption | $/month |
|---|---|---|
| Render Lambda `fus-content-generate` | 3,008 MB × ~2 min × 60 runs ≈ 21k GB-s at $0.0000166667; extra `/tmp` storage < $0.01 | ~0.35 |
| Polly neural | ~900 chars per Reel × 30 = 27k chars at $16 / 1M | ~0.45 |
| Drive poller `fus-content-drive-poller` | 2,880 runs × 512 MB × ~2 s ≈ 2.9k GB-s (the schedule rule itself is free) | ~0.05 |
| Content API Lambda `fus-content-api` | 128 MB, ~10k requests × ~0.3 s | < 0.01 |
| Social publisher share (`fus-social-api`, `fus-social-publisher`) | ~70 posts, a few invocations each (Reel container re-checks), 128 MB | < 0.01 |
| EventBridge Scheduler | ~70 one-shot publish schedules + re-checks; 14M invocations/month free | 0 |
| DynamoDB `fus-content` (on-demand) | ~20k writes ($0.625/M) + ~100k reads ($0.125/M); < 1 GB storage + PITR | ~0.05 |
| SQS `fus-content-generate` | Lambda long polling ≈ 0.7M requests; first 1M/month free, then $0.40/M | 0–0.30 |
| S3 `fus-content-media-*` | ~3 GB added a month (uploads + ~30 MB per Reel) at $0.023/GB; **no expiry rule, so it grows** (~$0.07 more each month); Instagram fetches ≈ 1 GB out, inside the 100 GB/month free transfer | ~0.10, growing |
| ECR `fus-content-render` | 3 images kept × ~350 MB at $0.10/GB | ~0.10 |
| CloudWatch Logs | three log groups, < 0.1 GB ingested at $0.50/GB, 180-day retention | < 0.05 |
| SNS, SSM (standard parameters), `aws/ssm` KMS key | a few alerts and parameter reads | 0 |
| **AWS total** | | **≈ $1–1.50**, plus S3 growth |

### Everything else

| Item | Cost | Notes |
|---|---|---|
| Gemini | $0 incremental | images are made by hand on the existing Gemini Pro subscription and uploaded as *Made in Gemini*. There is no Gemini API key in the system |
| Claude scriptwriter | $0 incremental | Paperclip routine on the owner's Claude subscription; no server-side LLM (`providers/llm.py` is a null provider) |
| sonovid.ai | existing Plus subscription | 7,500 credits/month on Plus; the worker keeps a 20% reserve (see guards) |
| fal video / lip-sync | $0 (off) | see below |
| Pexels API | free | b-roll needs attribution; drafts carry `brollAttribution` |
| Google Drive API | free | read-only listing and downloads |

**fal lip-sync is off.** Infra pins `CONTENT_LIPSYNC_ENABLED=false`, no
provider is implemented (`providers/lipsync.py` returns a null provider), the
generate role can't read the fal key, and the generate worker never calls
lip-sync. Turning it on would need: a provider implementation, a call from
the generate worker that goes through `runWithBudget()`, the flag set to
`true` and read access to the fal key in `infra/content_generate.tf`, a way to
set the owner's monthly allowance (`budget.setMonthlyLimit` has no route or UI
today), and fal's per-second price from fal's pricing page. No fal price is
assumed here.

### Budget guards

| Guard | Where | Effect |
|---|---|---|
| Lip-sync monthly allowance | `content/budget.py` (`BUDGET#LIPSYNC`), `providers/lipsync.py` `runWithBudget()` | per-user, resets each UTC month, **$0 default = refused** |
| sonovid credit reserve | `scripts/sonovid_worker` (`SONOVID_CREDIT_RESERVE_PCT`, default 20) | won't submit a render that dips below 20% of the allowance (1,500 credits on Plus); exits 5. See [Credit reserve](../../scripts/sonovid_worker/README.md#credit-reserve) |
| Render concurrency | `infra/content_generate.tf`, SQS `maximum_concurrency = 2` | at most 2 renders at once |
| Reel length | `render.py` `MAX_REEL_SECONDS = 60` | Reels capped at 60 s; longer voiceover is cut, with a warning |
| Render time | 15-min Lambda timeout; DLQ after 3 receives | no runaway renders or retry storms |
| Input limits | media 40 per idea, video 300 MB, 20 music tracks, 10 Drive files per account per run | bounds storage and render work |
| AWS Budgets / CloudWatch billing alarms | `infra/` | **none**. Nothing alerts on spend; check Cost Explorer |

## 8. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Approve 409 "the account has no access token; set one on the Accounts page first" | no content-path token and not an imported account. Set one (section 2) |
| Approve 409 "set the account's Instagram user id (igUserId) before publishing" | own token but no `igUserId`. Accounts → Edit → *Instagram user ID* |
| Approve 503 "could not verify the account's access token right now" | SSM check failed (throttling). Try again |
| Approve 409 "the account schedule allows 0 carousel/image posts per week" | that cap is 0. Raise it in the schedule |
| Approve 409 "the account schedule has no posting windows / days" | empty schedule. Add windows and days |
| Approve 409 "no free … slot in the next 400 days" | backlog is full. Add days/windows or cancel posts |
| A carousel/image scheduled weeks out | not an error: the weekly cap pushed it to the next week with room |
| Draft warning "pexels not configured: b-roll skipped" | create `/funkedupshift/content/pexels/api-key`, then regenerate if you want b-roll. Regenerating renders every format in the new pack again, so first reject the drafts you don't want duplicated and turn auto-publish off (section 4) |
| Draft warning "no music bed" | upload a track under Settings → *Music beds* |
| Settings / poller "Google Drive: not configured" | `/funkedupshift/content/google-drive/service-account-json` doesn't exist. Create it, and share the folder with the service account |
| Drive files not showing up | folder not shared with the service account, wrong `driveFolderId`, or file over the size limits. Wait one 15-minute run |
| Idea stuck "Waiting for a script pack" | the scriptwriter isn't running or is failing. Check the CLI's exit code. **Exit 3 with HTTP 401**: the token is invalid or revoked; create a new one in Settings (scopes `ideas:read` + `scripts:write`) and update the routine's secret. **Exit 3 with HTTP 403**: the token lacks a scope, or the owner lost `Content` access. **Exit 2**: `FUS_CONTENT_API_TOKEN` or `FUS_CONTENT_API_BASE` is missing or malformed (nothing was sent), or a network error / HTTP 5xx; check the routine's secret and `FUS_CONTENT_API_BASE` |
| Idea "Waiting for the Sonovid clip" | the sonovid worker hasn't attached it; check its exit code ([Exit codes](../../scripts/sonovid_worker/README.md#exit-codes)) |
| Draft `failed` after publishing | see `error` on the draft and the SNS alert; an expired/revoked token or the Instagram 24 h publishing quota are the usual causes |
