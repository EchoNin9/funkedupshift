# WeVideo Studio + Sign in with Google (JIN-29)

Two related features:

- **A. Sign in with Google**: Google as a Cognito federated identity provider. The SPA
  sends people through the Cognito hosted UI (authorization code + PKCE) and lands them
  back on `/auth/callback`.
- **B. WeVideo Studio** (`/wevideo`): projects, a media library, MP4 rendering through
  WeVideo's Video Creation API, and the full WeVideo editor embedded through WeVideo's
  SSO login-token flow. Every WeVideo call is made server-side by an isolated Lambda.

Both ship **switched off**. A merge to `development` applies the infra (prod included,
shared state), so nothing changes until the credentials below are set.

---

## Architecture

```
Browser (SPA /wevideo)
  │  JWT (Cognito ID token)
  ▼
API Gateway (shared HTTP API, JWT authorizer)  ──►  fus-wevideo-api Lambda (src/lambda/wevideo/)
                                                    │  ├─ DynamoDB  fus-wevideo
                                                    │  ├─ S3        fus-wevideo-media-<account>
                                                    │  ├─ SSM       /funkedupshift/wevideo/*
                                                    │  └─ HTTPS ──► https://www.wevideo.com/api/5
Browser ── presigned PUT/GET ──► S3 (uploads, previews, render downloads)
Browser ── GET /api/5/login-token/login/{token} (credentials) ──► WeVideo session cookie
Browser ── <iframe src="https://www.wevideo.com/class">
```

| Piece | Where |
|---|---|
| Lambda handler + dispatch | `src/lambda/wevideo/routes.py` (`wevideo.routes.handler`) |
| WeVideo HTTP client (simple + HMAC auth, retry) | `src/lambda/wevideo/client.py` |
| Timeline XML builder / raw XML guard | `src/lambda/wevideo/timeline.py` |
| DynamoDB access | `src/lambda/wevideo/storage.py` |
| S3 helpers, render copy (streamed, SSRF-guarded) | `src/lambda/wevideo/media.py` (+ `common/netguard.safe_open`) |
| SSM credentials | `src/lambda/wevideo/secrets.py` |
| Infra | `infra/wevideo.tf` (+ outputs in `infra/outputs.tf`, log group in `infra/logs.tf`) |
| SPA | `src/web/spa/src/features/wevideo/` |
| Google SSO infra | `infra/main.tf` (`aws_cognito_identity_provider.google`, app client OAuth settings) |
| Google SSO browser code | `src/web/auth.js` (mirrored to `src/web/feed-site/public/auth.js` and `src/web/spa/public/auth.js`), `features/auth/OAuthCallbackPage.tsx` |

### Data model (`fus-wevideo`)

Everything lives in the caller's own partition, so another user's id is simply not found (404):

| PK | SK | Item |
|---|---|---|
| `USER#<sub>` | `WEVIDEO_USER` | `wevideoUserId`, `email` (conditional create; concurrent requests converge on the first one) |
| `USER#<sub>` | `PROJECT#<id>` | `title`, `clips[{mediaId, durationMs, kind}]`, `resolution`, optional `timelineXml` |
| `USER#<sub>` | `MEDIA#<id>` | `s3Key`, `filename`, `contentType`, `kind`, `size`, `status` (`pending` / `ready`) |
| `USER#<sub>` | `RENDER#<projectId>#<jobId>` | `status`, `outputKey`, `thumbnailKey`, `error`, `copyStartedAt` (copy claim) |

### API (all routes need the Cognito JWT **and** membership)

Every route except `GET /wevideo/status` needs the caller to be in at least one
of the Cognito groups `user`, `manager` or `admin` (from the JWT `cognito:groups`
claim, as a list or a string). A signed-in account with none of them (frontend
role `guest`) gets **403 `{"error":"WeVideo Studio requires a member account"}`**,
and the SPA shows an "ask an admin for access" notice. To grant access, an admin
adds the account to the `user` group (Admin → Membership).

| Route | Notes |
|---|---|
| `GET /wevideo/status` | `{configured, authMode}`. Never returns credential values. |
| `GET/POST /wevideo/projects`, `GET/PUT/DELETE /wevideo/projects/{id}` | Clips must reference the caller's own media. |
| `POST /wevideo/projects/{id}/render` | `{resolution?, fps?}` builds the timeline, then `POST /public/videos`, then stores the job. |
| `GET /wevideo/projects/{id}/renders/{jobId}` | Polls WeVideo. On `COMPLETED` it streams the MP4 and thumbnail into our bucket once (a conditional "copy claim" stops a second poll from copying again) and returns a presigned download URL. `FAILED`/`NOT_FOUND` are stored. Once a render is terminal, WeVideo is not called again. |
| `GET /wevideo/media`, `POST /wevideo/media/upload-url`, `POST /wevideo/media/{id}/complete`, `DELETE /wevideo/media/{id}` | Presigned PUT (video/\*, image/\*, audio/\*, but not SVG; 2 GiB per file). Per-user caps (`MAX_MEDIA_ITEMS_PER_USER` = 200 items, `MAX_MEDIA_BYTES_PER_USER` = 20 GiB, with pending uploads counted at their declared size) are checked when the URL is issued and return 409. `Content-Type` and `x-amz-tagging: wevideo-state=pending` are signed into the URL, along with `If-None-Match: *` (S3 conditional write), so the browser must send all three and the URL is create-only: it can't be reused after `complete` to swap in a larger file. `complete` checks that the object exists, that its type matches, and that its size is no more than the declared size and 2 GiB (otherwise it deletes the object and the record and returns 400), then re-tags the object `wevideo-state=complete`. A bucket lifecycle rule expires objects still tagged `pending` after 2 days. |
| `POST /wevideo/embed/session` | Finds or creates the caller's WeVideo user from the JWT email, then mints a login token. Returns `{loginUrl, editorUrl}`. If WeVideo already has a user with that email, it is adopted **only** for a native Cognito user whose `email_verified` claim is true. Federated (Google) callers, and native callers without a verified email, get **409 `{"error":"A WeVideo account with this email already exists; contact an admin"}`**. |

Routes that need WeVideo return **503 `{"error":"WeVideo is not configured"}`** while the
secret is missing. Project and media CRUD work without it. WeVideo failures map to
**502** with a safe message (credentials are never logged or echoed).

Render sources are presigned S3 GET URLs that stay valid for 24h, because WeVideo
downloads `src` URLs asynchronously. A raw `timelineXml` can reference library items as
`media://<mediaId>`. Those are replaced with presigned URLs at render time.

---

## Setup

### 1. WeVideo partner credentials

1. Register as a WeVideo API partner (WeVideo API solutions team, see
   https://www.wevideo.com/documentation/). You get an **API secret** and, for HMAC
   signing, an **API key**. The key's user must be an **admin of the instance**:
   creating users and minting login tokens require it.
2. Store them in SSM (us-east-1; SecureString with the default `aws/ssm` key):

```bash
aws ssm put-parameter --region us-east-1 --type SecureString \
  --name /funkedupshift/wevideo/api-secret --value '<API_SECRET>'
# Optional: enables HMAC request signing instead of WEVSIMPLE
aws ssm put-parameter --region us-east-1 --type SecureString \
  --name /funkedupshift/wevideo/api-key --value '<API_KEY>'
# Rotate: add --overwrite. Warm Lambdas cache values; force a refresh with
aws lambda update-function-configuration --function-name fus-wevideo-api \
  --description "rotated $(date -u +%FT%TZ)"
```

`GET /wevideo/status` should now report `{"configured": true, "authMode": "simple"|"hmac"}`.

### 2. Google OAuth client (Sign in with Google)

1. Google Cloud Console → APIs & Services → **OAuth consent screen**: configure it
   (External, scopes `openid`, `email`, `profile`).
2. **Credentials → Create credentials → OAuth client ID → Web application**.
   - Authorized JavaScript origins: `https://fus-auth.auth.us-east-1.amazoncognito.com`
   - Authorized redirect URI:
     **`https://fus-auth.auth.us-east-1.amazoncognito.com/oauth2/idpresponse`**
     (in general `https://<cognitoDomainPrefix>.auth.<region>.amazoncognito.com/oauth2/idpresponse`;
     `terraform output cognitoHostedUiUrl` prints the origin).
3. Add GitHub Actions secrets **`GOOGLE_OAUTH_CLIENT_ID`** and
   **`GOOGLE_OAUTH_CLIENT_SECRET`** (repo → Settings → Secrets and variables → Actions).
   `dev.yml`/`main.yml` pass them as `TF_VAR_googleOauthClientId` /
   `TF_VAR_googleOauthClientSecret`.
4. Deploy. Terraform creates the `Google` identity provider and turns on the hosted-UI
   OAuth settings for the `fus-web` app client (code flow; scopes
   `openid email profile`; callback URLs `https://<each site domain>/auth/callback` plus
   `http://localhost:5173/auth/callback`). The deploy writes
   `window.COGNITO_DOMAIN` and `window.GOOGLE_SSO_ENABLED = true` into `config.js`, and
   the "Sign in with Google" button appears on `/auth`.

Override the callback list with the `oauthCallbackUrls` Terraform variable if needed.
When either secret is empty (or `cognitoDomainPrefix` is empty), the IdP isn't created
and every new app-client attribute is `null`, so the plan shows no change to the
existing client.

### New users and roles

There's no post-confirmation trigger. A brand-new password sign-up has no Cognito group
(frontend role `guest` until an admin adds them to `user`/`manager`/`admin`). A
first-time Google user is a new Cognito user in exactly the same state, so no extra
handling was added. Either way, the account can't use WeVideo Studio until an admin
adds it to the `user` group.

---

## Verified vs. assumed WeVideo API details

Checked against WeVideo's public docs on 2026-12-07, including the OpenAPI operation
specs embedded in the API-reference pages:

**Confirmed**
- Base URL `https://www.wevideo.com/api/5`. Simple auth header `Authorization: WEVSIMPLE <secret>`.
- HMAC: `VERB\nhexMD5(body)\nDate\n<FullRequestPath>`, then Base64(HMAC-SHA256), sent as `Authorization: WEV <apiKey>:<sig>`, with a `Date` header formatted like `Wed, 16 Jul 2014 16:50:40 UTC`.
- `POST /public/users` body `{email, firstName, lastName}` required, plus optional `password`, `externalUserId`, `roleLevel`. Returns 201 `{userId (int64), ...}`. Returns **400 on a duplicate email**.
- `GET /public/users?query=&page=&size=` returns `{metadata, results[{userId, email, ...}]}`.
- `POST /login-token/{userId}` (optional body `{launchPath, properties}`) returns `{token}`. The browser redeems it with `GET /api/5/login-token/login/{token}`: a 302 sets the session, a reused token gets 409. The editor iframe is `https://www.wevideo.com/class` with `allow="microphone; camera; fullscreen"`.
- `POST /public/videos` body `{version, content, resolution?, fps?, crf?, thumbnailTime?, fromMs?, toMs?, youtube?}` returns 201 `{jobId}`. The OpenAPI schema types `fps`/`crf`/`fromMs`/`toMs` as **strings**, so we send strings.
- `GET /public/videos/{jobId}` returns `{status: PROCESSING|COMPLETED|FAILED|NOT_FOUND, url, thumbnailUrl, errors, message, destinations}`.
- Timeline XML shape: `<timeline version="1"><layers><layer><video|image|audio src=".." duration="ms"/>…`. The first layer is on top, items in a layer play one after another, and every `src` must be public HTTPS.

**Assumed / unverified (check against the live service)**
- **What gets HMAC-signed.** The docs call it "FullRequestPath", but every official code sample (Java/Python/PHP/C#) signs the **full absolute URL**. We sign the exact URL we request, query string included. If WeVideo turns out to sign only the path, change `client.authHeaders` / `WeVideoClient.request`.
- **Login-token endpoint auth.** It's assumed to accept the same partner auth as `/public/*`. The path is the module constant `LOGIN_TOKEN_CREATE_PATH`, and the client also accepts `loginToken` / `data.token` in the response.
- `GET /public/users` pagination params are sent as `page`/`size` (Spring `Pageable`), and an email match is found through the free-text `query`.
- **Adopting existing WeVideo accounts.** On a 400 from user creation we search by email. A match is adopted only for native Cognito users with `email_verified = true`, and is refused with 409 otherwise (Google included). An admin can link such accounts by hand by writing the `WEVIDEO_USER` item.
- **Hosts for signed render URLs.** These are assumed to be `*.amazonaws.com`, `*.cloudfront.net` or `*.wevideo.com`. Other hosts are refused (`media.ALLOWED_RENDER_HOST_SUFFIXES`).
- `POST /public/videos` is retried once on a 5xx (but not on a timeout). If WeVideo already queued the first attempt, the render can be duplicated.

---

## Known limitations

- **No account linking.** Signing in with Google using the same email as an existing
  password account creates a **separate** Cognito user (`Google_<sub>`) with its own
  data and groups. Linking (`AdminLinkProviderForUser` in a pre-sign-up trigger) is
  deliberately out of scope. That separate Google user also can't take over a
  WeVideo account created by the password user (see the 409 rule above).
- Federated users can't change their password or use "forgot password" (Google owns
  the credential). Signing out of a federated session (ID token has `identities`)
  clears the local tokens, then redirects to
  `${COGNITO_DOMAIN}/logout?client_id=…&logout_uri=<origin>/auth` to end the
  hosted-UI session. That doesn't sign the user out of Google itself. Password
  sign-out is unchanged.
- Hosted-UI tokens don't carry the `aws.cognito.signin.user.admin` scope, so
  `GetUser` fails for Google users. `auth.getCurrentUserEmail` falls back to the ID
  token's email.
- `email_verified` isn't mapped from Google (Cognito requires mapped attributes to be
  writable by the app client, and `email_verified` can't be).
- **Embedded editor and third-party cookies.** The iframe needs WeVideo's session
  cookie in a third-party context. Safari, Firefox's strict mode and Chrome with
  third-party cookies blocked will show WeVideo's login inside the frame. The page
  always offers "Open WeVideo in new tab", which mints a fresh single-use token.
- **Render copy and redirects.** The MP4/thumbnail fetch is https-only, and the host
  allow-list applies to the first URL **and every redirect hop**
  (`netguard.safe_open(allow_url=...)`). Every hop must also resolve to a public IP.
- **Deleting a project during a render copy.** If a project is deleted while a render
  poll is still copying the MP4 into S3, the copy finishes afterwards and writes the
  render object (`renders/<sub>/<projectId>/<jobId>.mp4`) and its `RENDER#` record
  after the delete has run. Both are orphaned: unreachable from the UI and never
  cleaned up automatically. This is rare (the copy window is short) and harmless
  except for storage, but cleanup has to be manual for now.
- **Copy timing.** The render copy runs inside the status poll. API Gateway times out
  after 30s, but the Lambda (300s) finishes the copy. A large MP4 may take a poll or
  two to show as completed.
- There's no CSP / response-headers policy on the CloudFront distributions today, so
  none was changed. If one is added, it must allow
  `connect-src https://*.amazoncognito.com https://www.wevideo.com` and
  `frame-src https://www.wevideo.com`.
- Media uploads aren't content-sniffed. The declared `Content-Type` is signed into the
  presigned PUT and re-checked by `complete`, but the bytes aren't inspected. For
  uploads that are started but never completed, the S3 object expires after 2 days
  (the pending-tag lifecycle rule). The `pending` DynamoDB record is pruned the next
  time that user requests an upload URL once it is older than 2 days, so it stops
  counting against the quota.
- The Capacitor mobile build can't do the Google redirect (its origin isn't an
  allowed callback URL).
