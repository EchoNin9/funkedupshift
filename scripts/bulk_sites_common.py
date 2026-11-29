"""Helpers shared by bulk_sites_review.py and bulk_sites_write.py."""
from urllib.parse import urlparse


def is_github(url):
    try:
        return urlparse(url).hostname in ("github.com", "www.github.com")
    except ValueError:
        return False
