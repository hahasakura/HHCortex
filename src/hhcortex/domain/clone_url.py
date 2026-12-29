"""URL credential stripping for repository links."""

from __future__ import annotations

from urllib.parse import urlparse, urlunparse


def strip_url_credentials(raw: str) -> str:
    s = raw.strip()
    i = s.find("://")
    if i <= 0 or "@" not in s[i + 3 :]:
        return s
    try:
        u = urlparse(s)
    except ValueError:
        return s
    if "@" not in u.netloc:
        return s
    if u.username is None and u.password is None:
        return s
    if u.scheme.lower() in ("ssh", "git+ssh", "ssh+git"):
        if u.password is None:
            return s
        host = u.hostname or ""
        if ":" in host:
            host = "[" + host + "]"
        if u.port is not None:
            host = f"{host}:{u.port}"
        netloc = f"{u.username}@{host}" if u.username is not None else host
    else:
        netloc = u.netloc.rsplit("@", 1)[1]
    return urlunparse((u.scheme, netloc, u.path, u.params, u.query, u.fragment))


def url_has_credentials(raw: str) -> bool:
    return strip_url_credentials(raw) != raw.strip()