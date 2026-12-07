"""
SSM Parameter Store access for Content Studio.

Per-account Instagram access tokens live ONLY in SSM, never in DynamoDB:

    /funkedupshift/content/{ownerSub}/{accountId}/access-token  (SecureString)

Rules enforced here (and asserted by tests/test_content_*.py):
  - a token value is written, never read back: there is no decrypting read
    in this module at all. `hasToken` is derived from a GetParameter with
    WithDecryption=False whose Value is discarded.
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


def hasAccessToken(ownerSub, accountId):
    """True when the token parameter exists. Uses WithDecryption=False and
    discards the response entirely -- the (encrypted) value never leaves
    this function. Any non-NotFound error -> False (logged by name only)."""
    name = tokenParamName(ownerSub, accountId)
    try:
        _client().get_parameter(Name=name, WithDecryption=False)
        return True
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code != "ParameterNotFound":
            logger.warning("content hasToken check for %s failed: %s", name, code)
        return False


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
