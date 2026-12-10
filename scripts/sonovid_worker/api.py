"""Content Studio machine API client (stdlib only; see docs/content/README.md "Machine API").

    GET  /content/machine/sonovid-requests[?accountId=]
    POST /content/machine/ideas/{ideaId}/media/upload-url
    POST <presigned upload.url>  (multipart: every field, then the file as `file`)
    POST /content/machine/ideas/{ideaId}/media/{mediaId}/confirm

The Authorization header is never logged, NOT sent to S3, and never follows a redirect.
"""
import io
import json
import logging
import os
import re
import uuid
from pathlib import Path
from urllib import error as urlerror
from urllib import parse, request

from .errors import ApiError

log = logging.getLogger("sonovid_worker")

_HINTS = {
    400: "rejected by the API",
    401: "CONTENT_API_TOKEN missing, invalid or revoked (create a new one in Content -> Settings)",
    403: "token lacks a scope (needs ideas:read + media:write) or its owner lost Content access",
    404: "not found (the idea or media was deleted, or belongs to another owner)",
    **{c: "the API answered with a redirect, which is never followed (the token would go with it); "
          "check CONTENT_API_BASE" for c in (301, 302, 303, 307, 308)},
    409: "conflict (the idea changed state or hit a media limit)",
    413: "file too large",
    429: "rate limited by the API",
}


_S3_HINTS = {
    400: "S3 rejected the upload form (fields or file don't match the signed policy)",
    403: "S3 refused the upload (presigned URL expired, or the file doesn't match the signed policy: size/type)",
    413: "file too large for the signed policy",
}
_S3_CODE = re.compile(rb"<Code>([^<]{1,80})</Code>")


def _message(status, body, hints=None):
    hints = hints or _HINTS
    detail = ""
    try:
        data = json.loads(body or b"{}")
        if isinstance(data, dict):
            detail = data.get("error") or "; ".join(map(str, data.get("errors") or []))
    except ValueError:
        m = _S3_CODE.search(body or b"")
        detail = m.group(1).decode(errors="replace") if m else ""
    hint = hints.get(status, "server error" if status and status >= 500 else "request failed")
    return f"HTTP {status}: {hint}" + (f" ({str(detail)[:300]})" if detail else "")


class _MultipartBody(io.RawIOBase):
    """Streams fields + file without loading a 300 MB video into memory."""

    def __init__(self, fields, file_path, filename, content_type):
        self.boundary = "----fus" + uuid.uuid4().hex
        b = self.boundary.encode()
        head = io.BytesIO()
        for k, v in fields.items():
            head.write(b"--" + b + b"\r\n")
            head.write(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode())
            head.write(str(v).encode() + b"\r\n")
        head.write(b"--" + b + b"\r\n")
        head.write(f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode())
        head.write(f"Content-Type: {content_type}\r\n\r\n".encode())
        self._parts = [io.BytesIO(head.getvalue()), open(file_path, "rb"), io.BytesIO(b"\r\n--" + b + b"--\r\n")]
        self.length = len(head.getvalue()) + os.path.getsize(file_path) + len(self._parts[2].getvalue())

    def readable(self):
        return True

    def read(self, n=-1):
        out = b""
        while self._parts and (n < 0 or len(out) < n):
            chunk = self._parts[0].read(-1 if n < 0 else n - len(out))
            if not chunk:
                self._parts.pop(0).close()
                continue
            out += chunk
        return out

    def close(self):
        for p in self._parts:
            p.close()
        self._parts = []
        super().close()


class _RefuseRedirects(request.HTTPRedirectHandler):
    """urllib's default handler copies every header, Authorization included, onto the redirect target
    (any host). The machine API never redirects, so a 3xx is answered as an error and not followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError(code) for the 3xx itself


_no_redirect_urlopen = request.build_opener(_RefuseRedirects).open


class ContentApi:
    def __init__(self, base, token, timeout=30, urlopen=None):
        self.base = base.rstrip("/")
        self._token = token
        self.timeout = timeout
        # No call follows a redirect, so the Bearer token never leaves CONTENT_API_BASE. (The S3 POST
        # carries no token; S3 answers it 204 with no redirect, and urllib never follows a POST 307.)
        self._urlopen = urlopen or _no_redirect_urlopen

    def __repr__(self):
        return f"ContentApi(base={self.base!r})"

    def _call(self, req, timeout=None, hints=None):
        try:
            with self._urlopen(req, timeout=timeout or self.timeout) as resp:
                return resp.status, resp.read()
        except urlerror.HTTPError as e:
            body = e.read() if hasattr(e, "read") else b""
            raise ApiError(_message(e.code, body, hints), status=e.code) from None
        except (urlerror.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise ApiError(f"network error: {reason}") from None

    def _json(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self._token)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        _, raw = self._call(req)
        try:
            out = json.loads(raw or b"{}")
        except ValueError:
            raise ApiError(f"{method} {path}: response is not JSON") from None
        if not isinstance(out, dict):
            raise ApiError(f"{method} {path}: unexpected response shape")
        return out

    @staticmethod
    def _seg(value):
        return parse.quote(str(value), safe="")

    def list_sonovid_requests(self, account_id=None):
        path = "/content/machine/sonovid-requests"
        if account_id:
            path += "?" + parse.urlencode({"accountId": account_id})
        out = self._json("GET", path).get("requests")
        if not isinstance(out, list):
            raise ApiError("sonovid-requests: missing 'requests' list")
        return [r for r in out if isinstance(r, dict) and r.get("ideaId") and r.get("sonovidPrompt")]

    def upload_url(self, idea_id, size, filename, description):
        out = self._json("POST", f"/content/machine/ideas/{self._seg(idea_id)}/media/upload-url", {
            "contentType": "video/mp4", "size": size, "filename": filename,
            "description": description, "source": "sonovid", "isAiGenerated": True,
        })
        upload = out.get("upload") or {}
        if not out.get("mediaId") or not upload.get("url") or not isinstance(upload.get("fields"), dict):
            raise ApiError("upload-url: unexpected response shape")
        return out

    def upload_file(self, grant, file_path):
        """Multipart POST to the presigned URL (no Authorization header: S3 auths by policy)."""
        size = Path(file_path).stat().st_size
        max_bytes = grant.get("maxBytes")
        if max_bytes and size > int(max_bytes):
            raise ApiError(f"file is {size} bytes, over the {max_bytes}-byte upload limit", status=413)
        upload = grant["upload"]
        body = _MultipartBody(upload["fields"], file_path, Path(file_path).name, "video/mp4")
        try:
            req = request.Request(upload["url"], data=body, method=upload.get("method") or "POST")
            req.add_header("Content-Type", f"multipart/form-data; boundary={body.boundary}")
            req.add_header("Content-Length", str(body.length))
            status, _ = self._call(req, timeout=max(self.timeout, 600), hints=_S3_HINTS)
        finally:
            body.close()
        if status not in (200, 201, 204):
            raise ApiError(f"S3 upload answered HTTP {status}", status=status)

    def confirm(self, idea_id, media_id):
        return self._json("POST", f"/content/machine/ideas/{self._seg(idea_id)}/media/{self._seg(media_id)}/confirm")
