"""
B-roll for Reels from the Pexels API (free; attribution required).

Key: SSM SecureString /funkedupshift/content/pexels/api-key (owner-created).
While it's missing, loadProvider() returns (None, warning) and the pipeline
skips b-roll with a "pexels not configured" warning on the Draft -- it never
fails the render.

Every clip used is recorded on the Draft (brollAttribution) with the
videographer's name / profile URL and the Pexels page URL, per Pexels'
attribution guidelines.
"""
import json
import logging
import urllib.parse
import urllib.request
from urllib.parse import urlsplit

from content import integrations

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

PEXELS_SEARCH_URL = "https://api.pexels.com/videos/search"
USER_AGENT = "content-studio/1.0"
MAX_DOWNLOAD_BYTES = 150 * 1024 * 1024
# Pexels serves video files from its own CDN (older clips via Vimeo). Never
# fetch a URL from an API response that points anywhere else.
_ALLOWED_DOWNLOAD_HOSTS = ("pexels.com", "vimeo.com")

WARNING_NOT_CONFIGURED = "pexels not configured: b-roll skipped (create SSM /funkedupshift/content/pexels/api-key)"


class BrollProvider:
    name = "base"

    def search(self, query):
        """Best clip for `query` -> {"url", "width", "height", "attribution"}
        or None when nothing suitable was found."""
        raise NotImplementedError

    def download(self, url, path):
        raise NotImplementedError


def _hostAllowed(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(host == h or host.endswith("." + h) for h in _ALLOWED_DOWNLOAD_HOSTS)


def pickFile(videoFiles):
    """Choose the rendition to download: mp4 only; portrait first; the
    smallest that is at least 1080 wide (we scale to 1080x1920), else the
    largest available."""
    mp4 = [f for f in videoFiles or [] if f.get("file_type") == "video/mp4" and f.get("link")
           and isinstance(f.get("width"), int) and isinstance(f.get("height"), int)]
    if not mp4:
        return None
    portrait = [f for f in mp4 if f["height"] >= f["width"]] or mp4
    bigEnough = sorted((f for f in portrait if f["width"] >= 1080), key=lambda f: f["width"])
    return bigEnough[0] if bigEnough else max(portrait, key=lambda f: f["width"])


def attributionFor(video, query):
    user = video.get("user") or {}
    return {
        "provider": "pexels",
        "videoId": video.get("id"),
        "sourceUrl": video.get("url") or "",
        "photographer": user.get("name") or "",
        "photographerUrl": user.get("url") or "",
        "query": query,
    }


class PexelsBroll(BrollProvider):
    name = "pexels"

    def __init__(self, apiKey, opener=None):
        self._key = apiKey
        self._open = opener or urllib.request.urlopen

    def search(self, query):
        qs = urllib.parse.urlencode({"query": query, "orientation": "portrait", "size": "medium", "per_page": 10})
        req = urllib.request.Request(f"{PEXELS_SEARCH_URL}?{qs}", headers={
            "Authorization": self._key, "User-Agent": USER_AGENT, "Accept": "application/json",
        })
        with self._open(req, timeout=20) as resp:
            data = json.loads(resp.read(5 * 1024 * 1024).decode("utf-8"))
        for video in data.get("videos") or []:
            f = pickFile(video.get("video_files"))
            if f and _hostAllowed(f["link"]):
                return {"url": f["link"], "width": f["width"], "height": f["height"],
                        "attribution": attributionFor(video, query)}
        return None

    def download(self, url, path):
        if not _hostAllowed(url):
            raise ValueError("refusing to download b-roll from an unexpected host")
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        total = 0
        with self._open(req, timeout=60) as resp, open(path, "wb") as out:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise ValueError("b-roll clip is too large")
                out.write(chunk)
        return path


def loadProvider():
    """(provider, None) or (None, warning). A missing key is a warning,
    never an error."""
    try:
        key = integrations.getSecret(integrations.PEXELS_API_KEY_PARAM)
    except Exception as e:  # SSM trouble: degrade the same way, but say so
        logger.warning("pexels key read failed: %s", type(e).__name__)
        return None, "pexels key could not be read: b-roll skipped"
    if not key:
        return None, WARNING_NOT_CONFIGURED
    return PexelsBroll(key), None
