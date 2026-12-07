# Content Studio (foundation)

Multi-user Instagram content module: each user manages their own Instagram
accounts, the way Vehicles Expenses lets each user manage their own vehicles.
This is task 1 of 4 (foundation). Later tasks add generation,
approval/publishing and analytics.

- Backend: `src/lambda/content/` (`routes.py` entrypoint, `access.py`,
  `storage.py`, `secrets.py`, `models.py`)
- Infra: `infra/content.tf` (own Lambda `fus-content-api`, IAM role, table
  `fus-content`, bucket `fus-content-media-{account}`, routes on the shared
  HTTP API)
- SPA: `src/web/spa/src/features/content/` with the Accounts page at `/content/accounts`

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

Every item carries `entityType` (`ACCOUNT`/`IDEA`/`DRAFT`), `ownerSub`,
`createdAt`. GSIs:

- `byEntity` (`entityType`, `createdAt`): admin `?all=true` lists, no Scan.
- `byId` (`SK`): admin lookup of any single item by id without knowing the owner.

The owner always comes from the JWT `sub`; any `ownerSub` in a request body
is ignored. Ids are server-generated uuid4.

### Idea / Draft status

`idea → generating → pending_approval → approved | rejected`,
`approved → scheduled → published | failed`. `rejected`/`failed` may go back to
`idea`, and `generating` may go to `failed`. The transition table and
`canTransition(from, to)` live in `content/models.py`.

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
| `GET /content/ideas`, `GET /content/drafts` | optional `?accountId=`; admin `?all=true` / `?ownerSub=` |
| `GET /content/ideas/{ideaId}`, `GET /content/drafts/{draftId}` | |

Non-admins who pass `all=true` or `ownerSub` get only their own data. Another
owner's item answers **404** (not 403), so ids can't be probed.

### Deleting an account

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
