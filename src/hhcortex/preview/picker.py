"""Repository preview site-picker rewriting."""

from __future__ import annotations

import posixpath
import re
from urllib.parse import quote, urlsplit, urlunsplit

from ..domain import constants
from ..previewui import style_index
from .gateway import inject_base_tag, repository_preview_site, rewrite_root_relative_refs


def _valid_url(raw: str) -> bool:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return False
    # Reject malformed percent encodings during URL parsing.
    i = 0
    while i < len(raw):
        if raw[i] == "%":
            if i + 2 >= len(raw) or any(c not in "0123456789abcdefABCDEF" for c in raw[i + 1 : i + 3]):
                return False
            i += 3
        else:
            i += 1
    return True


def picker_site_url(href: str, prefix: str) -> str:
    raw = (href or "").strip()
    if not _valid_url(raw):
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    if parts.scheme != "" or parts.netloc != "":
        return ""
    cleaned = posixpath.normpath("/" + parts.path)
    marker = "/" + constants.RepositoryPreviewSitesDir + "/"
    index = ("/" + cleaned.lstrip("/")).find(marker)
    if index < 0:
        return ""
    tail = ("/" + cleaned.lstrip("/"))[index + len(marker) :]
    site = repository_preview_site(constants.RepositoryPreviewSitesDir + "/" + tail)
    if site == "":
        return ""
    path = prefix + "/" + site + "/"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


_ANCHOR_RE = re.compile(r"(?is)<a\b[^>]*>")
_HREF_RE = re.compile(r"""(?is)(\bhref\s*=\s*)(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")


def rewrite_picker_links(doc: str, prefix: str) -> str:
    def rewrite_tag(match: re.Match[str]) -> str:
        tag = match.group(0)
        href_match = _HREF_RE.search(tag)
        if not href_match:
            return tag
        value = next((g for g in href_match.groups()[1:] if g is not None), "")
        # Unescape basic entities for URL computation when present.
        import html as html_mod

        decoded = html_mod.unescape(value)
        new_href = picker_site_url(decoded, prefix)
        if new_href == "":
            return tag
        escaped = html_mod.escape(new_href, quote=True).replace("&#x27;", "&#39;").replace("&quot;", "&#34;")
        replacement = href_match.group(1) + '"' + escaped + '"'
        return tag[: href_match.start()] + replacement + tag[href_match.end() :]

    return _ANCHOR_RE.sub(rewrite_tag, doc)


def rewrite_repository_picker(body: bytes, prefix: str, entry: str) -> bytes:
    doc = style_index(body.decode("utf-8", errors="replace"))
    base_path = posixpath.normpath(posixpath.join(prefix, posixpath.dirname(entry) or "."))
    # path.Join cleans trailing slash and "./"
    if not base_path.startswith("/"):
        base_path = "/" + base_path
    base_escaped = quote(base_path, safe="/:@!$&'()*+,;=-._~")
    doc = inject_base_tag(rewrite_picker_links(doc, prefix), base_escaped)
    doc = rewrite_root_relative_refs(doc, prefix)
    return doc.encode("utf-8")


RewriteRepositoryPicker = rewrite_repository_picker
PickerSiteURL = picker_site_url

__all__ = [
    "PickerSiteURL",
    "RewriteRepositoryPicker",
    "picker_site_url",
    "rewrite_picker_links",
    "rewrite_repository_picker",
]