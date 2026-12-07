"""
Read-only Google Drive access for the Content Studio Drive poller (JIN-12).

Plain HTTPS + a service-account JWT (RS256), no google-api-python-client:
the only non-stdlib dependency is `cryptography` for RSA signing, which the
poller Lambda gets from the existing tools layer (fus-tools-crt-layer,
infra/tools.tf) and CI already installs (src/lambda/requirements-test.txt).

Credential: SSM SecureString
    /funkedupshift/content/google-drive/service-account-json
(the JSON key file of a service account; share each account's Drive folder
with the service account's email, Viewer access). Scope requested:
drive.readonly. While the parameter is missing loadClient() returns None
and the poller logs "not configured" and exits 0.

DriveClient is the interface the poller depends on; tests use a fake and
never need Google libraries or network.
"""
import base64
import json
import re
import time
import urllib.parse
import urllib.request

from content import integrations

TOKEN_URL = "https://oauth2.googleapis.com/token"
FILES_URL = "https://www.googleapis.com/drive/v3/files"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
USER_AGENT = "content-studio/1.0"
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


class DriveClient:
    def listFiles(self, folderId):
        """[{"id", "name", "mimeType", "size"}] of the folder's non-trashed files."""
        raise NotImplementedError

    def open(self, fileId):
        """A readable, closeable stream of the file's bytes."""
        raise NotImplementedError


class DriveNotConfigured(Exception):
    pass


def _b64url(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def buildAssertion(clientEmail, privateKeyPem, now=None):
    """Signed JWT for the OAuth 2.0 jwt-bearer grant."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    iat = int(now if now is not None else time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = _b64url(json.dumps({
        "iss": clientEmail, "scope": SCOPE, "aud": TOKEN_URL, "iat": iat, "exp": iat + 3600,
    }, separators=(",", ":")).encode())
    signingInput = f"{header}.{claims}".encode("ascii")
    key = serialization.load_pem_private_key(privateKeyPem.encode("utf-8"), password=None)
    sig = key.sign(signingInput, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{claims}.{_b64url(sig)}"


class HttpDriveClient(DriveClient):
    def __init__(self, serviceAccount, opener=None):
        email = serviceAccount.get("client_email")
        pem = serviceAccount.get("private_key")
        if not email or not pem:
            raise DriveNotConfigured("service account JSON lacks client_email / private_key")
        self._email = email
        self._pem = pem
        self._open = opener or urllib.request.urlopen
        self._token = None
        self._tokenExp = 0

    def _accessToken(self):
        if self._token and time.time() < self._tokenExp - 60:
            return self._token
        body = urllib.parse.urlencode({
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": buildAssertion(self._email, self._pem),
        }).encode()
        req = urllib.request.Request(TOKEN_URL, data=body, method="POST", headers={
            "Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT,
        })
        with self._open(req, timeout=20) as resp:
            data = json.loads(resp.read(1024 * 1024).decode("utf-8"))
        self._token = data["access_token"]
        self._tokenExp = time.time() + int(data.get("expires_in", 3600))
        return self._token

    def _get(self, url, timeout=30):
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self._accessToken()}", "User-Agent": USER_AGENT,
        })
        return self._open(req, timeout=timeout)

    def listFiles(self, folderId):
        if not _ID_RE.fullmatch(folderId or ""):
            raise ValueError("invalid Drive folder id")
        files, pageToken = [], None
        while True:
            params = {
                "q": f"'{folderId}' in parents and trashed = false",
                "fields": "nextPageToken,files(id,name,mimeType,size)",
                "pageSize": "100",
                "orderBy": "createdTime",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if pageToken:
                params["pageToken"] = pageToken
            with self._get(f"{FILES_URL}?{urllib.parse.urlencode(params)}") as resp:
                data = json.loads(resp.read(5 * 1024 * 1024).decode("utf-8"))
            for f in data.get("files") or []:
                try:
                    size = int(f.get("size") or 0)
                except (TypeError, ValueError):
                    size = 0
                files.append({"id": f.get("id"), "name": f.get("name") or "", "mimeType": f.get("mimeType") or "",
                              "size": size})
            pageToken = data.get("nextPageToken")
            if not pageToken or len(files) >= 1000:
                return files

    def open(self, fileId):
        if not _ID_RE.fullmatch(fileId or ""):
            raise ValueError("invalid Drive file id")
        return self._get(f"{FILES_URL}/{fileId}?alt=media&supportsAllDrives=true", timeout=120)


def loadClient():
    """HttpDriveClient, or None while the credential isn't configured."""
    raw = integrations.getSecret(integrations.DRIVE_SERVICE_ACCOUNT_PARAM)
    if not raw:
        return None
    try:
        info = json.loads(raw)
    except ValueError:
        raise DriveNotConfigured("the Drive service-account parameter is not valid JSON")
    return HttpDriveClient(info)
