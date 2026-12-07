"""
SSM Parameter Store access for Content Studio.

Per-account Instagram access tokens live ONLY in SSM, never in DynamoDB:

    /funkedupshift/content/{ownerSub}/{accountId}/access-token  (SecureString)

Rules enforced here (and asserted by tests/test_content_*.py):
  - a token value is written, never read back: there is no decrypting read
    in this module at all (and the Lambda role has an explicit kms:Decrypt
    Deny on the aws/ssm key, infra/content.tf). `hasToken` is derived from
    batched GetParameters calls with WithDecryption=False whose Values are
    discarded.
  - no token value is ever logged or returned -- only parameter NAMES appear
    in log lines.
  - the social import only reads String parameters (handle / ig-user-id)
    under /funkedupshift/social/instagram, filtered server-side with
    ParameterFilters Type=String so SecureStrings (access-token, user-token)
    are never even returned in ciphertext form.
"""
import logging

from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

CONTENT_PARAMS_PREFIX = "/funkedupshift/content"
SOCIAL_INSTAGRAM_PREFIX = "/funkedupshift/social/instagram"

_ssm = None


def _client():
    global _ssm
    if _ssm is None:
        import boto3
        _ssm = boto3.client("ssm")
    return _ssm


def tokenParamName(ownerSub, accountId):
    if not ownerSub or not accountId or "/" in ownerSub or "/" in accountId:
        raise ValueError("ownerSub and accountId are required and may not contain '/'")
    return f"{CONTENT_PARAMS_PREFIX}/{ownerSub}/{accountId}/access-token"


def putAccessToken(ownerSub, accountId, token):
    """Write (overwrite) the account's token as a SecureString encrypted with
    the account's default aws/ssm key."""
    name = tokenParamName(ownerSub, accountId)
    _client().put_parameter(
        Name=name,
        Value=token,
        Type="SecureString",
        KeyId="alias/aws/ssm",
        Overwrite=True,
        Description="Content Studio Instagram access token (write-only via API)",
    )
    logger.info("content token written: %s", name)


# SSM GetParameters accepts at most 10 names per call.
GET_PARAMETERS_BATCH = 10


def hasAccessTokens(pairs):
    """{(ownerSub, accountId): True | False | None} for each pair.

    Batched GetParameters (<= 10 names per call) with WithDecryption=False;
    the response values (ciphertext) are discarded -- only the returned
    NAMES are looked at. A name in `Parameters` -> True, a name in
    `InvalidParameters` (doesn't exist) -> False. Any error on a batch
    (throttling, AccessDenied, ...) -> None for that batch, meaning
    "unknown", so a transient failure never reads as "no token". Errors are
    logged by type / AWS error code only.
    """
    out = {}
    byName = {}
    for ownerSub, accountId in pairs:
        try:
            byName[tokenParamName(ownerSub, accountId)] = (ownerSub, accountId)
        except ValueError:
            out[(ownerSub, accountId)] = False
    names = list(byName)
    for i in range(0, len(names), GET_PARAMETERS_BATCH):
        chunk = names[i:i + GET_PARAMETERS_BATCH]
        try:
            resp = _client().get_parameters(Names=chunk, WithDecryption=False)
        except Exception as e:
            code = e.response.get("Error", {}).get("Code", "") if isinstance(e, ClientError) else ""
            logger.warning("content hasToken check failed for %d name(s): %s %s", len(chunk), type(e).__name__, code)
            for n in chunk:
                out[byName[n]] = None
            continue
        found = {p.get("Name") for p in resp.get("Parameters", [])}
        missing = set(resp.get("InvalidParameters", []))
        for n in chunk:
            out[byName[n]] = True if n in found else (False if n in missing else None)
    return out


def hasAccessToken(ownerSub, accountId):
    """True / False / None (unknown) for one account; see hasAccessTokens."""
    return hasAccessTokens([(ownerSub, accountId)]).get((ownerSub, accountId))


def deleteAccessToken(ownerSub, accountId):
    """Delete the token parameter; a missing parameter is not an error."""
    name = tokenParamName(ownerSub, accountId)
    try:
        _client().delete_parameter(Name=name)
        logger.info("content token deleted: %s", name)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code", "") != "ParameterNotFound":
            raise


def listSocialInstagramAccounts():
    """Enumerate the social module's Instagram accounts from SSM String
    parameters only. Returns [{socialAccountId, handle, igUserId}] sorted by
    socialAccountId. Shape read:

        /funkedupshift/social/instagram/{accountId}/handle      (String, optional)
        /funkedupshift/social/instagram/{accountId}/ig-user-id  (String)
    """
    byId = {}
    paginator = _client().get_paginator("get_parameters_by_path")
    pages = paginator.paginate(
        Path=SOCIAL_INSTAGRAM_PREFIX,
        Recursive=True,
        WithDecryption=False,
        ParameterFilters=[{"Key": "Type", "Option": "Equals", "Values": ["String"]}],
    )
    prefix = SOCIAL_INSTAGRAM_PREFIX + "/"
    for page in pages:
        for param in page.get("Parameters", []):
            # Defence in depth: never touch a SecureString even if the
            # server-side filter were ignored.
            if param.get("Type") != "String":
                continue
            name = param.get("Name", "")
            if not name.startswith(prefix):
                continue
            parts = [p for p in name[len(prefix):].split("/") if p]
            if len(parts) != 2 or parts[1] not in ("handle", "ig-user-id"):
                continue
            accountId, leaf = parts
            entry = byId.setdefault(accountId, {"socialAccountId": accountId, "handle": "", "igUserId": ""})
            if leaf == "handle":
                entry["handle"] = str(param.get("Value", ""))
            else:
                entry["igUserId"] = str(param.get("Value", ""))
    return [byId[k] for k in sorted(byId)]
