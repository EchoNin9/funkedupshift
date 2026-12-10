"""
Optional third-party integrations for Content Studio generation (JIN-12) and
their SSM SecureString credentials. NONE of these parameters is created by
Terraform; the owner creates them by hand (docs/content/README.md). While a
parameter is missing the feature reports "not configured" and the pipeline
carries on without it -- nothing crashes.

    /funkedupshift/content/pexels/api-key                     Pexels b-roll
    /funkedupshift/content/google-drive/service-account-json  Drive poller

Two kinds of access:
  - configuredStatus(): existence check with WithDecryption=False (the API
    Lambda, whose role has an explicit kms:Decrypt Deny, uses this to show
    "not configured" in the SPA). Values are discarded.
  - getSecret(): decrypting read. Only the generate / drive-poller roles can
    do this, and only for their one parameter each. Never logged.
"""
import logging
import os

from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

PEXELS_API_KEY_PARAM = "/funkedupshift/content/pexels/api-key"
DRIVE_SERVICE_ACCOUNT_PARAM = "/funkedupshift/content/google-drive/service-account-json"

_ssm = None


def _client():
    global _ssm
    if _ssm is None:
        import boto3
        _ssm = boto3.client("ssm")
    return _ssm


def lipsyncEnabled():
    """fal lip-sync is OFF unless CONTENT_LIPSYNC_ENABLED=true. This PR never
    sets it (infra/content_generate.tf pins it to "false")."""
    return os.environ.get("CONTENT_LIPSYNC_ENABLED", "false").strip().lower() == "true"


def configuredStatus():
    """{"pexels": True|False|None, "drive": True|False|None, "lipsync": bool}.
    None = couldn't tell (SSM error); never a false "not configured"."""
    names = {"pexels": PEXELS_API_KEY_PARAM, "drive": DRIVE_SERVICE_ACCOUNT_PARAM}
    out = {k: None for k in names}
    try:
        resp = _client().get_parameters(Names=list(names.values()), WithDecryption=False)
        found = {p.get("Name") for p in resp.get("Parameters", [])}
        missing = set(resp.get("InvalidParameters", []))
        for k, n in names.items():
            out[k] = True if n in found else (False if n in missing else None)
    except Exception as e:
        code = e.response.get("Error", {}).get("Code", "") if isinstance(e, ClientError) else ""
        logger.warning("content integrations check failed: %s %s", type(e).__name__, code)
    out["lipsync"] = lipsyncEnabled()
    return out


def getSecret(name):
    """Decrypted value, or None when the parameter doesn't exist or is blank
    ("not configured"). Other errors propagate (logged by type only)."""
    try:
        resp = _client().get_parameter(Name=name, WithDecryption=True)
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code == "ParameterNotFound":
            return None
        logger.warning("content secret read failed for %s: %s", name, code)
        raise
    value = (resp.get("Parameter") or {}).get("Value") or ""
    return value.strip() or None
