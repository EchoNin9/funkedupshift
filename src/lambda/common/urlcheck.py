"""Shared URL validation for outbound checkers (tools/httptrace, common/sitehealth).

parseUrl(raw) -> (parts, error); parts = (url_without_fragment, scheme, host, port, target).
http/https only, ports 80/443/8080/8443 only, no userinfo, IDNA host. A bare host gets https://.
"""
from urllib.parse import quote, urlsplit, urlunsplit

ALLOWED_PORTS = (80, 443, 8080, 8443)
DEFAULT_PORTS = {"http": 80, "https": 443}
MAX_URL_LEN = 2048


def parseUrl(raw):
    """Return (parts, error); parts = (url_without_fragment, scheme, host, port, target)."""
    url = (raw or "").strip()
    if not url:
        return None, "url is required"
    if len(url) > MAX_URL_LEN:
        return None, f"url must be at most {MAX_URL_LEN} characters"
    if any(ord(c) < 33 or ord(c) == 127 for c in url):
        return None, "url must not contain spaces or control characters"
    if "://" not in url:
        url = "https://" + url
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        return None, "url is not valid"
    scheme = p.scheme.lower()
    if scheme not in DEFAULT_PORTS:
        return None, "only http and https URLs are allowed"
    if not p.hostname:
        return None, "url must include a hostname"
    if "@" in p.netloc:
        return None, "url must not contain a username or password"
    port = port or DEFAULT_PORTS[scheme]
    if port not in ALLOWED_PORTS:
        return None, "port must be one of: " + ", ".join(str(x) for x in ALLOWED_PORTS)
    try:
        host = p.hostname.encode("idna").decode("ascii")
    except UnicodeError:
        return None, "hostname is not valid"
    target = quote(p.path or "/", safe="%/:=&~+!$,;'@()*[]-._") + ("?" + quote(p.query, safe="%/:=&?~+!$,;'@()*[]-._") if p.query else "")
    return (urlunsplit((scheme, p.netloc, p.path or "/", p.query, "")), scheme, host, port, target), None
