# Content Studio (foundation)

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
EventBridge schedule are cancelled first). The transition table and
`canTransition(from, to)` live in `content/models.py`.

### Draft content shape (JIN-12 generation must produce this)

| Field | Type | Notes |
|---|---|---|
| `format` | `REELS` \| `CAROUSEL` \| `IMAGE` \| `STORIES` | |
| `mediaKeys` | `string[]` | keys in the content media bucket, **all under `content/{ownerSub}/`**. Images must be JPEG (`.jpg`/`.jpeg`), video MP4. REELS: 1 video; IMAGE: 1 image; CAROUSEL: 2-10 items; STORIES: 1 image or video |
| `caption` | `string` | without the hashtags |
| `hashtags` | `string[]` | without the leading `#` |
| `isAiGenerated` | `bool` | sent to Instagram as `is_ai_generated` |
| `storyText` | `string?` | preview only; the Graph API has no Story caption, so it is not sent |

What gets posted is `caption`, a blank line, then `#tag #tag ...`. That
composed text must be ≤ **2200** characters with ≤ **30** hashtags in total
(inline `#tags` in the caption count too). `PATCH` validates the same rule.

Approval/publishing adds `scheduledAt` (UTC, `...Z`), `scheduledAtLocal` (ISO
with the account timezone's offset), `scheduleTimezone`, `slotLane`,
`socialPostId`, `scheduleName`, `publishTarget` (`content`/`social`),
`approvedAt`, `approvedBy` (`user`/`auto`), `rejectedAt`, `rejectNote`,
`publishedAt`, `permalink`, `igMediaId`, `error`, `failedAt`.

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
| `POST /content/drafts/{draftId}/approve` | schedule the next free slot and hand off to social; 409 (status / no token / no slot), 502 (hand-off failed: draft back in the queue with `error`) |
| `POST /content/drafts/{draftId}/reject` | `{note?}` (≤ 1000 chars) from `pending_approval` or `scheduled` (cancels first; 409 if already publishing/published) |
| `POST /content/drafts/{draftId}/regenerate` | reject (if pending) and re-queue the draft's Idea to `idea`; 409 if scheduled (reject first), no idea, or idea `generating` |

Non-admins who pass `all=true` or `ownerSub` get only their own data. Another
owner's item answers **404** (not 403), so ids can't be probed.

**Draft mutations are owner-only.** `PATCH`/approve/reject/regenerate look the
draft up in the caller's OWN partition only, so another user's draft is 404
for everyone, admins included. Admins can still view any draft with `GET`.

**`autoPublish` is owner-only.** `PUT /content/accounts/{id}` returns **403**
when a non-owner (an admin editing someone else's account) tries to change
`autoPublish`. Re-sending the unchanged value is allowed.

### Deleting an account

- `?force=true` first cancels every `scheduled` draft's social post and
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
                                  \--hand-off failed--> pending_approval (error set)
pending_approval | scheduled --reject--> rejected      (scheduled: social post cancelled first)
```

Every status change is an optimistic-locked write (`status` must still be the
expected value), so two concurrent approve/reject calls can't both win.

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
(single, Story or carousel parent, not on carousel children) when
`isAiGenerated` is true.

### Results back to content

Social can't touch the content table, so on a terminal outcome the publisher
**directly invokes the content Lambda** (async) with
`{"source":"fus-social","action":"contentPublishResult", postId, contentRef, status,
permalink, igMediaId, publishedAt, error}`. `content/routes.py` handles that
event **only when it has no `requestContext`** (API Gateway always sets one,
so only an IAM principal allowed to invoke the function, the social role,
can deliver it). It applies only to a `scheduled` draft whose `socialPostId`
matches, and is idempotent. Failures (expired/invalid token, the 24 h
publishing quota, container errors) go through social's normal retry ladder
(3 attempts, 5 min apart). The final failure alerts via SNS (`social/alerts.py`)
exactly like other social failures, and the draft becomes `failed` with the
error. A callback that can't be delivered also alerts.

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
  loser moves to the next one). Rejecting a scheduled draft or a failed
  hand-off releases the claim.

**tzdata note:** offsets come from the runtime's IANA tzdata. **tzdata 2026f
moves `America/Vancouver` to permanent UTC-7 from 2026-11-01**, so with current
data Vancouver has no DST transitions after that date; older tzdata (and the
Lambda runtime, until AWS updates it) still applies PST/PDT. The code is the
same either way. The tests pin the gap/overlap behaviour on
`America/Los_Angeles` and accept either Vancouver variant.

### Auto-publish and the generation hook

`publishing.onDraftReady(draft)` is the hook for generation (JIN-12): call it
after a draft enters `pending_approval`. If the account's `autoPublish` is
exactly `true` it runs the same approve path (slot + hand-off, `approvedBy:
"auto"`). If that fails the draft stays in the queue. With `autoPublish` false
it does nothing: **nothing publishes without an explicit approve.** It never
raises; it returns `{autoApproved, draft?, error?}`.
