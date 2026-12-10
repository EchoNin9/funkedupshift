"""
SSM Parameter Store access for social publisher credentials.

No secrets in code, no secrets in Lambda env vars — publishers pull
per-account credentials from SSM at call time. Naming convention:

    /funkedupshift/social/{platform}/{accountId}/app-password  (SecureString)
    /funkedupshift/social/{platform}/{accountId}/handle        (String)

A module-level cache avoids re-hitting SSM on every call within one warm
Lambda container (mirrors the era_client.py _cache pattern).
"""
import logging
import re

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_ssm = None
_cache: dict = {}


class SecretNotFoundError(Exception):
    """Raised when a required SSM parameter does not exist."""


def _client():
    global _ssm
    if _ssm is None:
        import boto3
        _ssm = boto3.client("ssm")
    return _ssm


def getParameter(name, decrypt=True, useCache=True):
    """Fetch an SSM parameter by name, cached for the life of the container
    (unless useCache=False).

    Raises SecretNotFoundError (not a raw botocore exception) if the
    parameter does not exist, so callers get a clear, typed error instead
    of a leaking ParameterNotFound.
    """
    cacheKey = (name, decrypt)
    if useCache and cacheKey in _cache:
        return _cache[cacheKey]

    from botocore.exceptions import ClientError

    try:
        resp = _client().get_parameter(Name=name, WithDecryption=decrypt)
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code == "ParameterNotFound":
            raise SecretNotFoundError(f"SSM parameter not found: {name}") from e
        logger.warning("SSM get_parameter %s failed: %s", name, e)
        raise

    value = resp["Parameter"]["Value"]
    if useCache:
        _cache[cacheKey] = value
    return value


def getBlueskyCredentials(accountId):
    """Return (handle, appPassword) for a Bluesky account from SSM."""
    handle = getParameter(f"/funkedupshift/social/bluesky/{accountId}/handle", decrypt=False)
    appPassword = getParameter(f"/funkedupshift/social/bluesky/{accountId}/app-password", decrypt=True)
    return handle, appPassword


# --- per-user Content Studio accounts (JIN-13) ---------------------------------
#
# A social target whose accountId is "content:{ownerSub}:{contentAccountId}"
# publishes with a Content Studio account's OWN token:
#
#     /funkedupshift/content/{ownerSub}/{contentAccountId}/access-token  (SecureString)
#
# That is the only thing Content Studio (JIN-11) stores in SSM -- the IG user
# id lives on the IGAccount item in the content table, which this module can
# not read, so the content Lambda passes it in the post's target overrides
# ("igUserId") and the publisher hands it to getInstagramCredentials.

CONTENT_ACCOUNT_PREFIX = "content:"
CONTENT_PARAMS_PREFIX = "/funkedupshift/content"
_CONTENT_PART_RE = re.compile(r"[0-9A-Za-z-]{1,64}")
_IG_USER_ID_RE = re.compile(r"\d{1,32}")


def contentAccountKey(ownerSub, contentAccountId):
    """The social-side accountId for a Content Studio account."""
    if not (_CONTENT_PART_RE.fullmatch(ownerSub or "") and _CONTENT_PART_RE.fullmatch(contentAccountId or "")):
        raise ValueError("invalid content account reference")
    return f"{CONTENT_ACCOUNT_PREFIX}{ownerSub}:{contentAccountId}"


def parseContentAccountKey(accountId):
    """(ownerSub, contentAccountId) for a content account key, else None.
    Strict: both parts must be [0-9A-Za-z-] so nothing can traverse SSM
    paths."""
    if not isinstance(accountId, str) or not accountId.startswith(CONTENT_ACCOUNT_PREFIX):
        return None
    parts = accountId[len(CONTENT_ACCOUNT_PREFIX):].split(":")
    if len(parts) != 2 or not all(_CONTENT_PART_RE.fullmatch(p) for p in parts):
        return None
    return parts[0], parts[1]


def getInstagramCredentials(accountId, igUserId=None):
    """Return (igUserId, accessToken) for an Instagram account from SSM.

    accessToken is the Page access token used for publishing (see
    docs/social/instagram-api-notes.md §9) -- in the Facebook Login model
    this project uses, that token is effectively non-expiring, unlike the
    optional shared long-lived user token (see getInstagramUserToken).

    Content Studio accounts ("content:{ownerSub}:{accountId}", see above)
    read the token from /funkedupshift/content/... and take `igUserId` from
    the caller. Their token is NOT cached: an owner who replaces an expired
    token must not be stuck behind a warm container's stale copy.
    """
    if isinstance(accountId, str) and accountId.startswith(CONTENT_ACCOUNT_PREFIX):
        parsed = parseContentAccountKey(accountId)
        if parsed is None:
            raise SecretNotFoundError("invalid Content Studio account reference")
        if not _IG_USER_ID_RE.fullmatch(str(igUserId or "")):
            raise SecretNotFoundError(
                "Content Studio account has no Instagram user id (igUserId) -- set it on the account"
            )
        ownerSub, contentAccountId = parsed
        accessToken = getParameter(
            f"{CONTENT_PARAMS_PREFIX}/{ownerSub}/{contentAccountId}/access-token", decrypt=True, useCache=False
        )
        return str(igUserId), accessToken

    igUserId = getParameter(f"/funkedupshift/social/instagram/{accountId}/ig-user-id", decrypt=False)
    accessToken = getParameter(f"/funkedupshift/social/instagram/{accountId}/access-token", decrypt=True)
    return igUserId, accessToken


def getInstagramAppCredentials():
    """Return (appId, appSecret) shared across all configured Instagram
    accounts -- used for the debug_token validation call and the
    long-lived user-token exchange (see social/token_refresh.py)."""
    appId = getParameter("/funkedupshift/social/instagram/app-id", decrypt=False)
    appSecret = getParameter("/funkedupshift/social/instagram/app-secret", decrypt=True)
    return appId, appSecret


INSTAGRAM_USER_TOKEN_PARAM = "/funkedupshift/social/instagram/user-token"


def getInstagramUserToken():
    """Return the shared long-lived Instagram user token, or None if it
    isn't configured.

    This parameter is OPTIONAL: it only exists for accounts where a real
    60-day refresh cycle is wired up (see docs/social/instagram-api-notes.md
    §9). Its absence is not an error -- token_refresh.py's monthly job is
    still a valid validator/heartbeat run without it.
    """
    try:
        return getParameter(INSTAGRAM_USER_TOKEN_PARAM, decrypt=True)
    except SecretNotFoundError:
        return None


def putInstagramUserToken(newToken):
    """Write the refreshed shared Instagram user token back to SSM as a
    SecureString (see social/token_refresh.py, step 3 of the monthly job).

    Invalidates this parameter's cache entry so a subsequent read within
    the same warm container doesn't return the stale pre-refresh value.
    Never logs `newToken` -- only the parameter NAME, per this module's
    no-secrets-in-logs rule.
    """
    _client().put_parameter(
        Name=INSTAGRAM_USER_TOKEN_PARAM,
        Value=newToken,
        Type="SecureString",
        Overwrite=True,
    )
    _cache.pop((INSTAGRAM_USER_TOKEN_PARAM, True), None)


SOCIAL_PARAMS_PREFIX = "/funkedupshift/social/"


def listAccounts():
    """Enumerate configured social accounts from SSM (phase 4, GET /social/accounts).

    Derives platform + accountId from each parameter's path
    (/funkedupshift/social/{platform}/{accountId}/{leaf}) and only ever reads
    the VALUE of the "handle" leaf -- the "app-password" leaf's Value is
    never read here, so there is no code path in this function that could
    leak (or log) a credential even by accident.

    Requires ssm:GetParametersByPath (see infra/social.tf lambdaSocial policy).
    """
    accountsByKey = {}
    paginator = _client().get_paginator("get_parameters_by_path")
    for page in paginator.paginate(Path=SOCIAL_PARAMS_PREFIX, Recursive=True, WithDecryption=False):
        for param in page.get("Parameters", []):
            name = param.get("Name", "")
            relative = name[len(SOCIAL_PARAMS_PREFIX):] if name.startswith(SOCIAL_PARAMS_PREFIX) else name
            parts = [p for p in relative.split("/") if p]
            if len(parts) != 3:
                continue
            platform, accountId, leaf = parts
            key = (platform, accountId)
            entry = accountsByKey.setdefault(key, {"platform": platform, "accountId": accountId, "handle": ""})
            if leaf == "handle":
                entry["handle"] = param.get("Value", "")

    # Bluesky stores a "handle" leaf; Instagram does not (its identity leaf is
    # ig-user-id, a number that means nothing to a human). Without a fallback
    # the composer renders every Instagram account as "instagram · @", which is
    # indistinguishable in the account picker. Fall back to the slug, which is
    # already the human-chosen name. Writing an optional "handle" leaf for an
    # Instagram account still overrides this.
    for entry in accountsByKey.values():
        if not entry["handle"]:
            entry["handle"] = entry["accountId"]

    return sorted(accountsByKey.values(), key=lambda a: (a["platform"], a["accountId"]))
