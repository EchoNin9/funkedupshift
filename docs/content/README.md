# Content Studio (foundation)

> **Operating Content Studio?** Start with the [runbook](runbook.md): access,
> adding accounts and ideas, approvals, auto-publish, the posting schedule,
> monthly cost and troubleshooting. This README is the engineering reference.

Multi-user Instagram content module: each user manages their own Instagram
accounts, the way Vehicles Expenses lets each user manage their own vehicles.
Task 1 (JIN-11) built the foundation; JIN-13 adds the approval queue and
scheduled Instagram publishing (see [Approval & publishing](#approval--publishing-jin-13)).
Generation (JIN-12) and analytics come separately.

- Backend: `src/lambda/content/` (`routes.py` entrypoint, `access.py`,
  `storage.py`, `secrets.py`, `models.py`; JIN-13: `publishing.py`,
  `slots.py`, `social_bridge.py`, `media.py`)
- Infra: `infra/content.tf` (own Lambda `fus-content-api`, IAM role, table
  `fus-content`, bucket `fus-content-media-{account}`, routes on the shared
  HTTP API)
- SPA: `src/web/spa/src/features/content/` with the Accounts page at
  `/content/accounts` and the Approval queue at `/content/approvals`

## Access: the `Content` group

A caller may use Content Studio if **either**

- their JWT `cognito:groups` contains `admin`, **or**
- an admin or manager has added them to the custom group **`Content`**
  (main-table item `PK=USER#{sub}`, `SK=MEMBERSHIP#Content`).

**`Content` can't be self-joined.** Unlike other custom groups (e.g.
`Expenses`), `Content` is in `ADMIN_MANAGED_GROUPS` in `api/handler.py`:

- `POST /me/groups` returns **403** for it (case-insensitive), and
- `GET /groups` (Profile → Groups) doesn't list it, so there is no Join button.

Membership is granted only through **Admin → Membership**
(`POST /admin/users/{username}/groups`), which records the acting
admin's/manager's sub as `addedBy`. As defence in depth, `content/access.py`
only counts a membership row whose `addedBy` is present **and differs from
the member's own sub**, so a self-added row (written before this rule existed,
or by any other path) never grants access. That also means a manager who adds
*themselves* to `Content` is not let in; another admin/manager must add them.

**One-time setup (data, not Terraform):** an admin opens **Admin → Membership**,
creates a custom group named exactly `Content`, and adds users to it.
Until that group exists, only admins can use the module.

The check is a single `GetItem` on the main table. The content Lambda's role
may only `GetItem` there, and only for `USER#*` partition keys. Any error
counts as "not a member" (fails closed, 403).

`GET /content/me` is the only route that answers non-members. It returns
`{canAccess:false, isAdmin:false}` rather than 403, because it reports only
the caller's own access. Every other route returns 403 to non-members.

## Data model (`fus-content`)

| Item      | PK              | SK                     | Notes                     |
|-----------|-----------------|------------------------|---------------------------|
| IGAccount | `OWNER#{sub}`   | `ACCOUNT#{accountId}`  |                           |
| Idea      | `OWNER#{sub}`   | `IDEA#{ideaId}`        | has `accountId`           |
| Draft     | `OWNER#{sub}`   | `DRAFT#{draftId}`      | has `accountId`, `ideaId` |
| SlotClaim | `OWNER#{sub}`   | `SLOT#{accountId}#{lane}#{utcIso}` | one per occupied posting slot (JIN-13); no `entityType` |

Every item carries `entityType` (`ACCOUNT`/`IDEA`/`DRAFT`), `ownerSub`,
`createdAt`. GSIs:

- `byEntity` (`entityType`, `createdAt`): admin `?all=true` lists, no Scan.
- `byId` (`SK`): admin lookup of any single item by id without knowing the owner.

The owner always comes from the JWT `sub`; any `ownerSub` in a request body
is ignored. Ids are server-generated uuid4.

### Idea / Draft status

`idea → generating → pending_approval → approved | rejected`,
`approved → scheduled → published | failed`. `rejected`/`failed` may go back to
`idea`, and `generating` may go to `failed`. JIN-13 adds
`approved → pending_approval` (the hand-off to the social publisher failed, so
nothing is scheduled and the draft returns to the queue) and
`scheduled → rejected` (reject after scheduling; the social post and its
EventBridge schedule are cancelled first). JIN-30 adds `approved → rejected`
(a draft left in `approved` by a hand-off whose outcome is unknown; its post
is cancelled by `socialPostId` first), `approved → published | failed` (the
publish result of such a draft) and `failed → published` (an admin retried
the post in the social UI). The transition table and
`canTransition(from, to)` live in `content/models.py`.

### Draft fields publishing relies on

The full Draft written by generation is documented under
[Draft (read by JIN-13's approval queue)](#draft-read-by-jin-13s-approval-queue);
approve/publish uses these fields:

| Field | Type | Notes |
|---|---|---|
| `format` | `REELS` \| `CAROUSEL` \| `IMAGE` \| `STORIES` | |
| `mediaKeys` | `string[]` | keys in the content media bucket, **all under `content/{ownerSub}/`**. Images must be JPEG (`.jpg`/`.jpeg`), video MP4. REELS: 1 video; IMAGE: 1 image; CAROUSEL: **2**-10 items (Instagram's minimum; a 1-slide carousel can't be approved, 400); STORIES: 1 image or video |
| `caption` | `string` | without the hashtags |
| `hashtags` | `string[]` | `"#tag"` as generation stores them (a leading `#` is optional on input) |
| `captionFull` | `string` | caption + blank line + hashtags; refreshed by `PATCH` |
| `is_ai_generated` | `bool` | sent to Instagram as `is_ai_generated` |
| `storyText` | `string?` | preview only; the Graph API has no Story caption, so it is not sent |

What gets posted is `caption`, a blank line, then `#tag #tag ...`. That
composed text must be ≤ **2200** characters with ≤ **30** hashtags in total
(inline `#tags` in the caption count too). `PATCH` validates the same rule.

Approval/publishing adds `scheduledAt` (UTC, `...Z`), `scheduledAtLocal` (ISO
with the account timezone's offset), `scheduleTimezone`, `slotLane`,
`socialPostId`, `scheduleName`, `publishTarget` (`content`/`social`),
`approvedAt`, `approvedBy` (`user`/`auto`), `rejectedAt`, `rejectNote`,
`publishedAt`, `permalink`, `igMediaId`, `error`, `failedAt`, and `rev` (an
integer bumped by every draft write; see the optimistic lock below).

## API

All routes need a JWT plus the access gate above.

| Route | Notes |
|---|---|
| `GET /content/me` | `{canAccess, isAdmin}` |
| `GET /content/accounts` | own accounts; admin: `?all=true` or `?ownerSub=` |
| `POST /content/accounts` | create (`handle` required); max **25** accounts per owner (409 beyond that); one account per handle per owner (409) |
| `GET/PUT/DELETE /content/accounts/{accountId}` | another user's account → 404 |
| `PUT /content/accounts/{accountId}/token` | write-only, body `{accessToken}` → `{hasToken:true}` |
| `POST /content/admin/import-social` | admin only |
| `GET /content/ideas`, `GET /content/drafts` | optional `?accountId=`, `?status=a,b`; admin `?all=true` / `?ownerSub=`. Drafts include `media: [{key, url, mimeType}]` (presigned GET, 1 h) |
| `GET /content/ideas/{ideaId}`, `GET /content/drafts/{draftId}` | |
| `PATCH /content/drafts/{draftId}` | `{caption?, hashtags?}` while `pending_approval` (409 otherwise) |
| `POST /content/drafts/{draftId}/approve` | schedule the next free slot and hand off to social; 400 with `errors` (unpublishable draft, e.g. `mediaKeys` not a non-empty list of S3 keys: never handed to social), 409 (status / no token / no slot), 502 (hand-off failed: draft back in the queue with `error`) |
| `POST /content/drafts/{draftId}/reject` | `{note?}` (≤ 1000 chars) from `pending_approval`, `approved` or `scheduled` (the last two cancel the social post by `socialPostId` first; 409 if already publishing/published) |
| `POST /content/drafts/{draftId}/regenerate` | reject (if pending) and send the draft's Idea back to `idea` **awaiting a new script** (`scriptPack` cleared, kept as `previousScriptPack`), so the scriptwriter writes a fresh pack and generation re-runs; 409 if scheduled (reject first), no idea, or the idea is `generating` / changed meanwhile (the idea is re-queued first; if the draft write then fails the idea is put back). Other drafts of the same idea are left as they are |

Non-admins who pass `all=true` or `ownerSub` get only their own data. Another
owner's item answers **404** (not 403), so ids can't be probed.

**Draft mutations are owner-only.** `PATCH`/approve/reject/regenerate look the
draft up in the caller's OWN partition only, so another user's draft is 404
for everyone, admins included. Admins can still view any draft with `GET`.

**`autoPublish` is owner-only.** `PUT /content/accounts/{id}` returns **403**
when a non-owner (an admin editing someone else's account) tries to change
`autoPublish`. Re-sending the unchanged value is allowed.

### Deleting an account

- `?force=true` first cancels every `approved` or `scheduled` draft's social post (by `socialPostId`) and
  EventBridge schedule. If one can't be cancelled (already publishing, or social
  unreachable), the delete is aborted with 409/502 and nothing is removed. Slot
  claims are deleted with the account.
- If any idea/draft for the account is in a non-terminal status (`idea`,
  `generating`, `pending_approval`, `approved`, `scheduled`), the delete returns
  **409** with `pendingCount` / `pendingIdeas` / `pendingDrafts`.
- `DELETE ...?force=true` deletes the account, all of its ideas and drafts,
  and its SSM token.
- If the account has only terminal history (`published`/`rejected`/`failed`),
  it is deleted along with that history, without `force`.

## Access tokens

Tokens live only in SSM Parameter Store as SecureStrings:

```
/funkedupshift/content/{ownerSub}/{accountId}/access-token
```

They are never stored in DynamoDB and never returned by any API, not even
masked. Account reads expose only `hasToken`, which comes from batched
`GetParameters` calls (up to 10 names each) with `WithDecryption=false`
whose values are discarded: `true` if the parameter exists, `false` if SSM
reports it in `InvalidParameters`, and **`null` (shown as "Unknown")** if
the check failed (throttling etc.), so an SSM error never reads as "no
token". The Lambda role has an **explicit `kms:Decrypt` Deny** on the
`aws/ssm` key. A Deny is required: the AWS-managed key's policy lets any
principal in the account use it through SSM, so just not granting Decrypt
wouldn't stop a `WithDecryption=true` read. Deleting an account deletes its
parameter.

**Set from the UI:** Accounts page → *Set access token* (write-only field).

**Or set it yourself with the AWS CLI** (owner-run alternative). Use your
Cognito `sub` (the account's `ownerSub`) and the `accountId` from the
Accounts page:

```bash
aws ssm put-parameter \
  --name "/funkedupshift/content/<ownerSub>/<accountId>/access-token" \
  --type SecureString --key-id alias/aws/ssm --overwrite \
  --value "$IG_ACCESS_TOKEN"
```

Read the token from an env var or file so it doesn't end up in your shell
history. See `docs/social/instagram-setup.md` for how to obtain an Instagram
access token.

## Admin: import social accounts

`POST /content/admin/import-social` (*Import social accounts* button, admins
only) creates or updates one IGAccount, owned by the calling admin, for each
Instagram account that the social module has configured:

- It reads only String params under `/funkedupshift/social/instagram`
  (`{accountId}/handle`, `{accountId}/ig-user-id`), with
  `WithDecryption=false` and a `Type=String` filter. It never reads or
  copies a token.
- It is idempotent, keyed on
  `socialAccountRef = /funkedupshift/social/instagram/{accountId}`.
  Re-running refreshes `handle`/`igUserId` and never duplicates.
- It never creates a second account for a handle: if the admin already has
  an account (e.g. a manual one) with that handle, the social account is
  **skipped** and listed in the response's `skipped` with a reason. The same
  applies to the 25-accounts-per-owner cap.
- Updating an already-imported account is a conditional write
  (`attribute_exists`), so an account deleted while the import runs stays
  deleted (reported in `skipped`).
- Imported accounts have `source = "social-import"` and keep using the social
  module's token. `hasToken` reflects only a Content Studio token at the path
  above, so the UI labels imported accounts as using the social module's token.

## Approval & publishing (JIN-13)

```
pending_approval --approve--> approved --hand-off ok--> scheduled --callback--> published | failed
                                  \--hand-off failed, cancel confirmed--> pending_approval (error set)
                                  \--hand-off outcome unknown--> stays approved
pending_approval --reject--> rejected
approved | scheduled --reject--> rejected      (social post cancelled by socialPostId first)
approved --callback--> published | failed      (approve died after social stored the post)
failed --callback "published"--> published     (admin retry in the social UI)
```

- **The `approved` write already carries `socialPostId` and the slot**
  (`scheduledAt`, `slotLane`, ...), written before social is invoked. So a
  draft whose approve died mid hand-off (Lambda/API Gateway 30 s limit) can
  always be rejected (cancel by `socialPostId`) and still receives its
  publish result. The UI offers "Cancel (reject)" for `approved` drafts.
- **Invoke budget:** each content → social invoke has a 2 s connect + 8 s
  read timeout and no retries, so create + cleanup cancel (≤ 20 s) fit
  inside the 30 s limits.
- **On a failed/timed-out create** content cancels by `postId`. Only when
  social confirms it (cancelled, or "not found") does the draft go back to
  the queue and release its slot; otherwise it stays `approved` (502 says
  so).
- **No late create:** social stores the post *before* creating its schedule,
  with `attribute_not_exists`, and a cancel for a postId it doesn't have
  leaves a cancelled **tombstone** under that postId. A create still in
  flight when the cleanup cancel ran therefore fails and schedules nothing.
- **Optimistic lock:** every draft write is conditional on the `status`
  **and the `rev`** read, and the read is `ConsistentRead`. A write based on
  a stale read (e.g. "Save & approve" racing its own PATCH) gets 409 instead
  of publishing the old caption. A counter, not `updatedAt`, because
  `updatedAt` has 1-second resolution.

### Who publishes, with which token

The content Lambda never publishes. On approve it invokes the **social API
Lambda** (`fus-social-api`) with a direct-invoke action, and the existing
social publisher + EventBridge Scheduler path does the rest:

- `createContentPost`: `{postId, scheduledAt, contentRef {ownerSub, accountId, draftId},
  target, format, caption, mediaKeys, isAiGenerated}` → social writes a post
  in its own table (parent carries `contentRef` + `mediaSource: "content"`)
  and creates the one-shot schedule.
- `cancelContentPost`: `{postId, contentRef}` → deletes the schedule (an
  already-fired/missing one is fine), cancels the target (including one that
  is mid-`processing`, so its container check stops), or answers
  `{ok:false, state: published|publishing}` when it is too late.
  Cancel and publish are serialised by conditional writes on the target's
  status: the scheduled publish claims `pending → publishing` (refused if
  `cancelled`), and a container check claims `processing → publishing`
  immediately before the go-live call (carousel-parent assembly /
  `media_publish`). Whichever write lands first wins: a cancel that beats
  the claim means nothing is published; a claim that beats the cancel makes
  the cancel answer `publishing`. Later status writes from an in-flight
  check (re-mark `processing`, the retry ladder's `pending`/`failed`) never
  overwrite `cancelled`.

`target` is chosen per account:

- the account has its **own token** (`/funkedupshift/content/{ownerSub}/{accountId}/access-token`)
  → `{kind:"content", igUserId}`; social publishes as the social account
  `content:{ownerSub}:{accountId}` and reads that token (uncached) plus the
  `igUserId` passed in the target overrides. The account must have `igUserId`
  set (409 otherwise).
- no token, but the account was **admin-imported** (`source: social-import`)
  → `{kind:"social", socialAccountId}`: the social module's own token.
- otherwise approve answers 409 ("set an access token").

At publish time social presigns a GET for each media key in the content bucket
(read-only access to `content/*`) and uses the Graph API container →
status poll → `media_publish` flow (Reels, Carousel, Image, and Stories via
`media_type=STORIES`). `is_ai_generated=true` is set on the top-level container
(single, Story or carousel parent, not on carousel children) when the draft's
`is_ai_generated` is true.

### Results back to content

Social can't touch the content table, so on a terminal outcome the publisher
**directly invokes the content Lambda** (async) with
`{"source":"fus-social","action":"contentPublishResult", postId, contentRef, status,
permalink, igMediaId, publishedAt, error}`. `content/routes.py` handles that
event **only when it has no `requestContext`** (API Gateway always sets one,
so only an IAM principal allowed to invoke the function, the social role,
can deliver it). It applies only to a draft whose `socialPostId` matches and
whose status allows it (`scheduled`/`approved` → `published`/`failed`,
`failed` → `published`), and is idempotent. A `failed` draft releases its
slot claim (it no longer counts towards the weekly cap). Failures (expired/invalid token, the 24 h
publishing quota, container errors) go through social's normal retry ladder
(3 attempts, 5 min apart). The final failure alerts via SNS (`social/alerts.py`)
exactly like other social failures, and the draft becomes `failed` with the
error. A callback that can't be delivered also alerts.

**Stuck `publishing` targets (any social post, not just content):** a
publisher invocation that dies after claiming a target (`→ publishing`) used
to leave it there for good. The maintenance sweep (`social/maintenance.py`,
before the overdue-pending sweep) now finds targets in `publishing` for
> 15 min and **verifies them read-only** with the platform (Instagram:
the recorded container's `status_code`); it never publishes, so it can't
double-post. Published → marked `published` (+ permalink) and content is
notified; not published → `failed` + alert + content notified (unless the
parent is still `pending`: the overdue sweep re-attempts that first try);
can't tell → re-checked every sweep, failed + alerted after 24 h. Each
write is conditional on the target still being `publishing` with the
`updatedAt` read, so a live invocation's own result wins.

### Slot assignment (`content/slots.py`)

On approve the draft gets the account's **next free slot**:

- **Slot times** = the *start* of each `schedule.reels.windows` entry
  (`"11:00-12:00"` → 11:00), wall-clock time in `schedule.timezone`
  (default `America/Vancouver`).
- **Slot days**: REELS/CAROUSEL/IMAGE use `schedule.reels.days` (the post days).
  STORIES use the post days when `stories.onPostDays` is true, otherwise
  every day.
- **Lanes**: REELS, CAROUSEL and IMAGE share one *feed* lane (one feed post per
  slot). STORIES have their own lane, so a Story can share a time with a feed
  post but never with another Story.
- **Weekly caps**: at most `carousels.perWeek` carousels and `images.perWeek`
  images per local ISO week (Mon–Sun in the schedule timezone). `0` means that
  format can't be scheduled (409). Published posts still count for their week.
  REELS and STORIES are limited only by the slots.
- **Never in the past**: a slot must be at least **2 minutes** after now
  (EventBridge Scheduler needs ≥ 1 min). If the slot already passed, or is too
  close, the next free one is used.
- **DST**: a wall time that doesn't exist (spring-forward gap) moves *forward*
  by the gap (02:30 → 03:30 PDT). A time that occurs twice (fall-back overlap)
  uses the *first* occurrence. Slots are de-duplicated by UTC instant.
- Taken slots are the account's `SLOT#` claim items, written with
  `attribute_not_exists`, so two concurrent approvals never share a slot (the
  loser moves to the next one). Rejecting an approved/scheduled draft, a
  failed hand-off or a failed publish releases the claim (only if the draft
  still holds it). Claims older than 8 days are ignored and pruned on the
  next approve.

**tzdata note:** offsets come from the runtime's IANA tzdata. **tzdata 2026f
moves `America/Vancouver` to permanent UTC-7 from 2026-11-01**, so with current
data Vancouver has no DST transitions after that date; older tzdata (and the
Lambda runtime, until AWS updates it) still applies PST/PDT. The code is the
same either way. The tests pin the gap/overlap behaviour on
`America/Los_Angeles` and accept either Vancouver variant.

### Auto-publish and the generation hook

`publishing.onDraftReady(draft)` runs after a draft enters `pending_approval`.
If the account's `autoPublish` is exactly `true` it runs the same approve path
(slot + hand-off, `approvedBy: "auto"`). If that fails the draft stays in the
queue. With `autoPublish` false it does nothing: **nothing publishes without
an explicit approve.** It never raises; it returns `{autoApproved, draft?, error?}`.

How generation reaches it: when a generate run finishes, the worker
(`content/generate.py`) reads the idea's account and, **only if `autoPublish`
is exactly `true`**, async-invokes the content API Lambda once per draft that
is in `pending_approval` with
`{"source":"fus-content-generate","action":"draftReady", ownerSub, draftId}`.
`content/routes.py` accepts that event only without a `requestContext` (like
the social callback), re-reads the draft and account, and calls
`onDraftReady`. The approve path therefore always runs with the content API
role; the generate role only gains `lambda:InvokeFunction` on that one
function (no social, token-parameter or extra table access). A failed
notification leaves the drafts in the queue.

---

# Generate pipeline (JIN-12): ingest → script pack → Drafts

Task 2 of 4. Turns an **Idea** into **Drafts** (Reel, carousel, single
image, Story) for one IG account.

- Backend: `src/lambda/content/` — `ideas.py` (idea ops + status moves),
  `idea_routes.py` (owner routes), `machine.py` + `tokens.py` (machine API),
  `scriptpack.py` (schema), `media.py` (S3 uploads), `queue.py`,
  `generate.py` (worker), `render.py` (ffmpeg argv builders),
  `providers/` (Polly TTS, Pexels b-roll, null LLM, off-by-default
  lip-sync), `budget.py` (monthly spend guard), `drive.py` +
  `drive_poller.py` (Google Drive), `integrations.py` (optional keys).
- Infra: `infra/content_generate.tf` (+ env vars on the API Lambda in
  `content.tf`, two log groups in `logs.tf`), render image
  `infra/content-render/Dockerfile`.
- SPA: `/content/ideas` (Ideas) and `/content/settings` (API tokens,
  integrations, music).

## Flow

1. **Ingest.** The owner creates an idea (title, notes, links) for one of
   their accounts and uploads photos/clips straight to S3 (presigned POST).
   Accounts with a `driveFolderId` also get new Drive files copied in every
   15 minutes (see *Google Drive*).
2. **Script.** A Claude routine (JIN-17) lists ideas awaiting a script
   through the machine API and submits a **script pack**. If the pack has a
   `sonovidPrompt`, the idea waits (`awaitingSonovid`) until the sonovid
   worker (JIN-16) attaches a clip; otherwise generation is queued at once.
3. **Generate.** `idea → generating` (attempt += 1) and a message
   `{ownerSub, ideaId, attempt}` goes to SQS `fus-content-generate`. The
   container Lambda `fus-content-generate` renders each format in the pack
   and creates one Draft per format.
4. **Review.** Drafts land in `pending_approval` for JIN-13's approval
   queue. The idea goes `pending_approval` if at least one draft rendered,
   else `failed` with `failureReason`.

The SPA's **Generate now / Regenerate** button calls
`POST /content/ideas/{ideaId}/generate`. Every move is checked with
`models.canTransition` and written conditionally on the status read:

| From | Path into `generating` |
|---|---|
| `idea` | `idea → generating` |
| `failed`, `rejected` | `→ idea → generating` |
| `generating` older than 30 min (worker died / DLQ) | `→ failed → idea → generating` |
| anything else | 409 |

Starting a new attempt also fails any draft of an OLDER attempt still in
`generating` (`failureReason` "superseded: …"), so a worker that died
(timeout / OOM) can't leave drafts hanging forever.

Time budget: the worker reads the Lambda's remaining time; with less than
60 s left it stops starting work, every ffmpeg run is capped to end 30 s
before the deadline, and unfinished drafts are failed with "render timed
out …" while there is still time to settle the idea. Stale `/tmp/gen-*`
work dirs from a killed invocation are removed at handler start. A queue
body that isn't a JSON object is logged and dropped (not retried).

Idempotency: the worker ignores a message unless the idea is `generating`
with the same `generateAttempt`, claims the attempt with a conditional
write (stale after 16 min), and uses deterministic draft ids
(`uuid5(owner, idea, attempt, format)`), so redeliveries reuse drafts and
skip finished ones. The worker catches render errors itself (no SQS retry
storm); `maxReceiveCount` 3 → DLQ `fus-content-generate-dlq`.

## Machine API (JIN-16 / JIN-17)

**Auth choice: per-user API tokens, not Cognito client credentials.** A
client-credentials token has no user `sub`, so it can't be scoped to one
owner without an extra mapping; a per-user token *is* that mapping.

- Owners create / list / revoke tokens in **Content → Settings**
  (`GET/POST /content/tokens`, `DELETE /content/tokens/{tokenId}`, JWT).
  At most **5 active** per owner, enforced atomically: a per-owner counter
  item (`SK=APITOKENCOUNT`) is incremented, conditional on being below the
  cap, in the same DynamoDB transaction as the token writes, and
  decremented in the transaction that revokes.
- Token: `fus_ct_` + 43 url-safe base64 chars (32 random bytes), shown
  **once** at creation. Only its SHA-256 is stored, with `ownerSub`,
  `tokenId`, `name`, `scopes`, `createdAt`, `lastUsedAt`, `revoked`.
- Scopes: `ideas:read`, `scripts:write`, `media:write`.
- Gateway routes under `/content/machine/*` are **authorization NONE**; the
  Lambda authenticates every call: `Authorization: Bearer <token>` →
  SHA-256 → keyed GetItem on `APITOKENHASH#{hash}` (+ `hmac.compare_digest`)
  → owner's token record not revoked → scope → **the owner still passes the
  Content gate** (Cognito user exists, enabled, same sub, AND either the
  `Content` membership check in `access.py` or the Cognito `admin` group).
  401 = missing/bad/revoked token, 403 = wrong scope or owner lost access.
- All reads/writes are in the token owner's partition; another owner's id
  answers **404**. The token is never logged.

| Method + path | Scope | Notes |
|---|---|---|
| `GET /content/machine/ideas[?accountId=]` | `ideas:read` | ideas in status `idea` with no script pack, oldest first; each has `account {accountId, handle, displayName, styleProfile}` and `media[]` descriptions |
| `GET /content/machine/ideas/{ideaId}` | `ideas:read` | one idea (incl. `scriptPack`, `status`, `failureReason`) |
| `PUT /content/machine/ideas/{ideaId}/script-pack` | `scripts:write` | body = script pack. Only while status is `idea`. 400 `{errors:[...]}` on schema errors. Response `{ideaId, status, generationQueued, awaitingSonovid}` |
| `GET /content/machine/sonovid-requests[?accountId=]` | `ideas:read` | `{requests:[{ideaId, accountId, title, sonovidPrompt, account}]}` — packs that want a clip not attached yet |
| `POST /content/machine/ideas/{ideaId}/media/upload-url` | `media:write` | body `{contentType, size?, filename?, description?, source: owner\|gemini\|sonovid, isAiGenerated?}` → `{mediaId, upload:{url, fields, method:"POST", fileField:"file"}, maxBytes, expiresIn}` |
| `POST /content/machine/ideas/{ideaId}/media/{mediaId}/confirm` | `media:write` | after the upload; attaches it. A `sonovid` clip for an idea that is waiting on one queues generation (`generationQueued: true`) |

Upload: `POST` multipart/form-data to `upload.url` with every `fields`
entry first and the file last as `file`. The presigned policy pins the key,
`Content-Type`, size (`content-length-range`) and the `x-amz-meta-source` /
`x-amz-meta-ai` fields, so S3 itself enforces the limits; confirm HEADs the
object and re-checks (a bad object is deleted, 400; confirming before the
upload is a 400 "upload not found", whether S3 answers the HEAD with 404 or
403). `gemini` and `sonovid` media are always recorded as AI-generated. The
`description` travels URL-encoded as S3 metadata (2 KB total), so it is also
capped at 1,200 bytes once encoded (400 otherwise).

Limits: images `image/jpeg|png|webp` ≤ 25 MB; video `video/mp4|quicktime`
≤ 300 MB; music `audio/mpeg|mp4|aac|wav` ≤ 30 MB; 40 media per idea
(checked when the upload URL is issued AND atomically on confirm: a confirm
over the cap is a 400 and the object is deleted); 20 music tracks.

**sonovid worker (JIN-16):** `scripts/sonovid_worker/` drives sonovid.ai in
a real browser on the owner's machine and attaches clips through the
endpoints above (token scopes `ideas:read` + `media:write`). Setup,
schedule, exit codes and the risk note are in
[`scripts/sonovid_worker/README.md`](../../scripts/sonovid_worker/README.md).

## Script pack

Strict (unknown fields at any level → 400; every problem listed):

```json
{
  "angle": "≤300 chars, required",
  "reel": {
    "voiceover": [{"text": "≤300", "durationSec": 0.5-60}],
    "shots": [{"description": "≤500", "durationSec": 0.5-60,
               "mediaId": "<attached media id>", "brollQuery": "≤100"}]
  },
  "carousel": {"slides": [{"heading": "≤120", "body": "≤600", "mediaId": "…"}]},
  "image": {"heading": "≤120", "body": "≤600", "mediaId": "…"},
  "story": {"text": "≤250", "mediaId": "…"},
  "caption": "required (may be empty)",
  "hashtags": ["#tag", "tag"],
  "imagePrompts": ["≤1000 each, ≤10"],
  "sonovidPrompt": "≤1000, optional"
}
```

- At least one of `reel` / `carousel` / `image` / `story`; one Draft per
  format present.
- Reel: 1–20 voiceover lines and 1–30 shots, each list totalling ≤ 60 s.
- Carousel: 1–10 slides.
- Hashtags are normalised (`#`, lowercase, letters/digits/`_`), de-duped,
  max 30. `caption + "\n\n" + hashtags` must fit IG's 2,200 characters.
- Any `mediaId` must already be attached to the idea. Whole pack ≤ 64 KB.

## Scriptwriter routine (JIN-17)

Script packs are written by a Claude agent run as a recurring Paperclip
routine on the owner's Claude subscription (no server-side LLM API). Each
run lists ideas awaiting a script, writes a pack for up to 5 of them
(oldest first), validates each one and submits it.

- **Skill** (the routine's operating procedure, house rules, content types):
  `.claude/skills/content-scriptwriter/SKILL.md`.
- **Prompt template** + worked example: `docs/content/scriptwriter-prompt.md`,
  `docs/content/examples/script-pack-example.json`.
- **CLI** (stdlib only): `python3 scripts/content_scriptwriter.py
  list [--account-id X] | get IDEA_ID | validate PACK.json [--idea IDEA.json] |
  submit IDEA_ID PACK.json [--dry-run]`. `validate` runs the server schema
  (`content.scriptpack`) locally plus the house rules the server doesn't
  enforce (15–25 hashtags, caption ends with a funkedupshift.com call to
  action, AI-visuals disclosure, no engagement bait = errors; brand tag,
  aspect ratio in image prompts, voiceover/shot timing, a pack without a
  `reel` or without a feed post (`image` or `carousel`) = warnings). Every
  pack should yield a Reel plus an image or carousel feed post, for every
  content type (slop: Reel + single image + Story). `submit`
  refuses on any error and re-checks that the idea is still `idea` with no
  pack. One retry on 5xx or network errors, never on 4xx. Exit codes: 0 ok,
  1 validation / usage / HTTP 4xx, 2 config / network / redirect / HTTP 5xx,
  3 HTTP 401/403 (token revoked or under-scoped: the routine stops).
- The AI-visuals disclosure (a caption line "Visuals: AI-generated.") is required when the
  pack has `imagePrompts` or a `sonovidPrompt`, or the idea has **any**
  AI-generated image or video attached, referenced or not: the renderer
  fills slides and shots that name no `mediaId` with the idea's own images
  and videos. The idea-media part runs at `submit` (and in `validate` with
  `--idea`).
- Config is environment-only, and both are required:
  `FUS_CONTENT_API_TOKEN` (must be `fus_ct_` + 43 url-safe characters; never
  a CLI argument, never printed) and `FUS_CONTENT_API_BASE` (https; today
  `https://gd6m8kct88.execute-api.us-east-1.amazonaws.com`). There is no
  fallback (e.g. reading `config.js`), so the token only goes where the
  routine's own settings say. Requests never follow HTTP redirects, so the
  token is never re-sent to another host.

**Owner setup:** create a machine token in **Content → Settings** with scopes
`ideas:read` + `scripts:write`, and store it as the Paperclip company secret
`FUS_CONTENT_API_TOKEN` bound to the scriptwriter routine, and set
`FUS_CONTENT_API_BASE` on the routine to the API base above. Never paste it into
a task, comment, file or the repo. Revoke it in Content → Settings if it
leaks; the routine then stops with a 401 until a new one is stored.

## Draft (read by JIN-13's approval queue)

`PK=OWNER#{sub}`, `SK=DRAFT#{draftId}`, `entityType=DRAFT`:

| Field | Meaning |
|---|---|
| `draftId`, `ideaId`, `accountId`, `ownerSub`, `attempt` | ids; `draftId = uuid5(owner:idea:attempt:format)` |
| `format` | `REELS` \| `CAROUSEL` \| `IMAGE` \| `STORIES` |
| `status` | `generating` → `pending_approval`, or `failed` |
| `failureReason` | set when `failed` |
| `mediaKeys` | S3 keys in the content bucket, `content/{sub}/drafts/{draftId}/…`: `reel.mp4`; `slide-01.jpg`…; `image.jpg`; `story.jpg` |
| `mediaType`, `width`, `height`, `durationSec` | `VIDEO`/`CAROUSEL`/`IMAGE`/`STORIES`; 1080x1920 (Reel/Story) or 1080x1350; Reel length |
| `caption`, `hashtags`, `captionFull` | `captionFull` = what to post (caption + blank line + hashtags) |
| `is_ai_generated` | true if any media used in THIS draft was AI-generated (gemini / sonovid / Drive `ai-*`). Named after the Graph API field. The Polly voiceover does not set it. |
| `brollAttribution` | `[{provider:"pexels", videoId, sourceUrl, photographer, photographerUrl, query}]` — credit required by Pexels |
| `sourceMediaIds` | idea media used |
| `warnings` | non-fatal: Pexels not configured, no music bed / music bed unusable (re-rendered voice only), voiceover cut by the 60 s cap, sonovid clip missing, … |
| `voice` | `{provider:"polly", engine:"neural", voiceId}` (Reels) |
| `createdAt`, `updatedAt`, `generatedAt` | |

The idea records `draftIds` (last attempt), `warnings`, `failureReason`.
`GET /content/ideas/{ideaId}/detail` returns the idea, its account handle
and every draft with short-lived `mediaUrls`.

## Render

Container Lambda `fus-content-generate` (Python 3.13 base + static ffmpeg
7.1 + DejaVu Sans Bold), 3,008 MB, 4 GB `/tmp`, 15 min timeout, **at most 2
concurrent** (SQS event source `maximum_concurrency = 2`). All ffmpeg
commands are argv lists built by pure functions in `render.py` (tested in
`tests/test_content_render.py`, and end-to-end against real ffmpeg by
`content/render_smoke.py` in PR Check's `content-render-image` job).

- **Reel** 1080x1920 H.264/AAC, ≤ 60 s: Polly **neural** voiceover, one
  request per line (voice `contentPollyVoice`, default `Matthew`); each
  line's caption burned in while it plays; shots from the named media, else
  Pexels b-roll (`brollQuery`), else unused idea media, else a Pexels search
  on the shot description, else a plain background. Music bed: one of the
  owner's tracks under `content/{sub}/music/` (upload in Settings),
  looped at low volume under the voice. **No copyrighted audio is in the
  repo**; no track → voice only + warning; a track that fails to download
  or mix → the Reel is re-rendered voice only + warning (never a failure).
  A voiceover longer than 60 s is cut, with a warning.
- **Carousel / Image** 1080x1350 JPG, **Story** 1080x1920 JPG: background
  from the named media / idea images, heading + body over a dark band.
- **Text layout** (`render.layoutStill` / `layoutCaption`): drawtext doesn't
  wrap, so lines are wrapped to a pixel width estimated from DejaVu Sans
  Bold's real advance widths (+4%), keeping ≥ 60 px clear at each side and
  the bottom clear of Instagram's UI (250 px on 9:16, 80 px on 4:5). Fonts
  shrink step by step (heading 72, body 44, story 64, caption 62 px) and
  the band grows upwards before, as a last resort, the body is truncated
  with "…". Tests assert max-length inputs stay inside the frame.

### How the image is built and deployed

There was no container Lambda in this repo before. `null_resource.contentRenderImage`
(`infra/content_generate.tf`) runs `docker build` + `docker push` on the
deploy runner during `terraform apply`, tagged with a hash of the
Dockerfile and every `content/**/*.py` + `common/**/*.py`. A code change
→ new tag → the function's `image_uri` changes → Terraform updates the
function. ECR repo `fus-content-render` keeps the 3 newest images. The
deploy roles get an inline policy (ECR, SQS, event source mappings and their tags)
because the shared managed policy is at IAM's size limit.

## Google Drive

Optional per account: set `driveFolderId` on the account and share that
folder with the service account's email (Viewer). Every 15 minutes
`fus-content-drive-poller` lists each such folder (read-only scope, plain
HTTPS + an RS256 service-account JWT; `cryptography` from the existing
tools layer) and copies new image/video files (≤ the upload limits, max 10
per account per run) into the account's **Drive inbox idea** — the newest
`origin=drive` idea still in `idea` with no script pack, or a new one
("Google Drive upload YYYY-MM-DD"). Idempotent on the Drive file id (marker
item `DRIVEFILE#{accountId}#{fileId}`; released if a copy fails so the next
run retries; a `copying` marker older than 20 min — its run died mid-copy —
is taken over with a conditional write and the file copied again). Files named `ai-*`, `ai_*` or containing `gemini` are marked
AI-generated.

## SSM parameters the owner creates (none are created by Terraform)

| Name | Type | Used by | While missing |
|---|---|---|---|
| `/funkedupshift/content/pexels/api-key` | SecureString | generate Lambda (b-roll) | b-roll skipped; Draft warning "pexels not configured"; render still succeeds |
| `/funkedupshift/content/google-drive/service-account-json` | SecureString (the JSON key file) | Drive poller | poller logs "Google Drive: not configured" and exits 0; SPA shows "Google Drive: not configured" |

```bash
aws ssm put-parameter --type SecureString --key-id alias/aws/ssm \
  --name /funkedupshift/content/pexels/api-key --value "$PEXELS_API_KEY"
aws ssm put-parameter --type SecureString --key-id alias/aws/ssm \
  --name /funkedupshift/content/google-drive/service-account-json \
  --value "file://service-account.json"
```

Status is visible in **Content → Settings** (`GET /content/integrations`,
an existence check without decryption).

## LLM and lip-sync providers

- `providers/llm.py`: interface only; `getProvider()` returns `NullLLM`.
  Scripts come from JIN-17 via the machine API, so no LLM key or spend.
- `providers/lipsync.py`: **off** (`CONTENT_LIPSYNC_ENABLED=false`, and no
  provider implementation ships; the generate role can't read the lipsync
  fal key). Any future paid call must go through `runWithBudget()`, which
  uses `budget.py`: a **per-user monthly** allowance (`BUDGET#LIPSYNC`
  item, integer cents stored as Decimal, atomic conditional reserve, **$0
  default** = no item = refused, reset each UTC month keyed on `YYYY-MM`).

## Cost (estimate, ~30 Reels + 30 stills a month)

| Item | Estimate |
|---|---|
| Polly neural ($16 / 1M chars; ~900 chars per Reel) | ~$0.45 |
| Render Lambda (3 GB × ~2 min × 60 runs ≈ 21k GB-s) | ~$0.35 |
| Drive poller (2,880 runs × 512 MB × ~2 s) | ~$0.05 |
| ECR (3 images × ~350 MB) | ~$0.10 |
| SQS (event-source long polling, ~0.7M requests; first 1M free) | $0–0.30 |
| S3 media + drafts (few GB) | ~$0.10 |
| **Total** | **≈ $1–1.50 / month** |

Pexels and the Google Drive API are free. No LLM or fal spend (both off).
