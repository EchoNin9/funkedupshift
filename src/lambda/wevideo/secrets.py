"""
SSM Parameter Store access for the WeVideo partner API credentials.

    /funkedupshift/wevideo/api-secret   (SecureString, required)
    /funkedupshift/wevideo/api-key      (SecureString, optional)

Set manually by the repo owner -- NOT committed, NOT created by Terraform
(infra/wevideo.tf only grants read on /funkedupshift/wevideo/*). See
docs/wevideo-integration.md.

Auth mode is derived from what's present:
  * secret + key  -> "hmac"   (Authorization: WEV <key>:<signature>)
  * secret only   -> "simple" (Authorization: WEVSIMPLE <secret>)
  * no secret     -> not configured (routes that call WeVideo return 503)

Values are cached per warm container. Mirrors lipsync/secrets.py; copied
rather than imported because this Lambda's zip excludes lipsync/.
"""
import logging

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

API_SECRET_PARAM = "/funkedupshift/wevideo/api-secret"
API_KEY_PARAM = "/funkedupshift/wevideo/api-key"

AUTH_SIMPLE = "simple"
AUTH_HMAC = "hmac"

_ssm = None
_cache: dict = {}


class SecretNotFoundError(Exception):
    """A required SSM parameter is missing or blank. Never carries the value."""


def _client():
    global _ssm
    if _ssm is None:
        import boto3
        _ssm = boto3.client("ssm")
    return _ssm


def getParameter(name, decrypt=True):
    """Fetch an SSM parameter (cached). Raises SecretNotFoundError if it
    doesn't exist or is blank; other AWS errors propagate."""
    cacheKey = (name, decrypt)
    if cacheKey in _cache:
        return _cache[cacheKey]

    from botocore.exceptions import ClientError

    try:
        resp = _client().get_parameter(Name=name, WithDecryption=decrypt)
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code == "ParameterNotFound":
            raise SecretNotFoundError(f"SSM parameter not found: {name}") from e
        # Log the error code only -- never the parameter value.
        logger.warning("SSM get_parameter %s failed: %s", name, code or type(e).__name__)
        raise

    value = (resp.get("Parameter") or {}).get("Value") or ""
    if not value.strip():
        raise SecretNotFoundError(f"SSM parameter is empty: {name}")
    _cache[cacheKey] = value.strip()
    return _cache[cacheKey]


def getCredentials():
    """Return (apiSecret, apiKeyOrNone). Raises SecretNotFoundError when the
    secret is not configured. A missing api-key just means simple auth."""
    secret = getParameter(API_SECRET_PARAM)
    try:
        apiKey = getParameter(API_KEY_PARAM)
    except SecretNotFoundError:
        apiKey = None
    return secret, apiKey


def authModeFor(apiKey):
    return AUTH_HMAC if apiKey else AUTH_SIMPLE


def clearCache():
    """Test helper / rotation helper."""
    _cache.clear()
