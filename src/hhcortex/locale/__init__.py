"""Platform language negotiation and English copy lookup."""

from __future__ import annotations

import json
import re
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

ENGLISH = "en"
CHINESE = "zh"
COOKIE = "hhcortex_lang"

_language_var: ContextVar[str] = ContextVar("hhcortex_language", default=CHINESE)


def with_context(lang: str) -> None:
    """Bind the language for the current execution context."""
    _language_var.set(lang)


def language_context(lang: str):
    """Return a context manager setting the language for the current context."""
    return _language_var.set(lang)


def reset_context(token) -> None:
    _language_var.reset(token)


def from_context() -> str:
    return ENGLISH if _language_var.get() == ENGLISH else CHINESE


def text(lang: str, zh: str, en: str) -> str:
    if lang == ENGLISH:
        return en
    return zh


def _header(headers, name: str) -> str:
    if headers is None:
        return ""
    try:
        value = headers.get(name)
    except AttributeError:
        value = None
    if value is None:
        try:
            lname = name.lower()
            for key, val in headers.items():
                if str(key).lower() == lname:
                    return str(val)
        except AttributeError:
            return ""
        return "" if value is None else str(value)
    return str(value)


def _cookie(cookies, name: str) -> str:
    if cookies is None:
        return ""
    try:
        value = cookies.get(name)
    except AttributeError:
        return ""
    return "" if value is None else str(value)


_ENTRY_RE = re.compile(r"^\s*([A-Za-z0-9*_-]+)\s*(?:;\s*q\s*=\s*([0-9.]+))?\s*$")


def _parse_accept_language(header: str):
    if not header.strip():
        return None
    entries = []
    index = 0
    for part in header.split(","):
        part = part.strip()
        if not part:
            continue
        match = _ENTRY_RE.match(part)
        if not match:
            return None
        tag = match.group(1).lower()
        q = 1.0
        if match.group(2) is not None:
            try:
                q = float(match.group(2))
            except ValueError:
                return None
            if q <= 0 or q > 1:
                if q == 0:
                    continue
                return None
        entries.append((q, index, tag))
        index += 1
    entries.sort(key=lambda item: (-item[0], item[1]))
    return [tag for _, _, tag in entries]


def request_language(request) -> str:
    """Use a browser's explicit preference before its negotiated language."""
    headers = getattr(request, "headers", None)
    if headers is None and isinstance(request, dict):
        headers = request.get("headers")
        cookies = request.get("cookies")
    else:
        cookies = getattr(request, "cookies", None)
    explicit = _header(headers, "X-HHCortex-Language")
    if explicit in (ENGLISH, CHINESE):
        return explicit
    saved = _cookie(cookies, COOKIE)
    if saved in (ENGLISH, CHINESE):
        return saved
    tags = _parse_accept_language(_header(headers, "Accept-Language"))
    if tags is None:
        return from_context()
    for tag in tags:
        base = re.split(r"[-_]", tag, maxsplit=1)[0]
        if base in ("mul", "und", "*"):
            continue
        if base == "zh":
            return CHINESE
        return ENGLISH
    return from_context()


_HAN_RE = re.compile(
    "[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    "\U00020000-\U0002a6df\U0002a700-\U0002ebef\U00030000-\U000323af]"
)


def contains_han(value: str) -> bool:
    return bool(_HAN_RE.search(value))


def for_message(value: str) -> str:
    """Used for integrations such as chat bots which have no browser."""
    if not value.strip() or contains_han(value):
        return CHINESE
    return ENGLISH


@lru_cache(maxsize=1)
def _english_messages() -> dict[str, str]:
    path = Path(__file__).with_name("messages.en.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def english_message(message: str) -> tuple[str, bool]:
    """Look up a platform-authored message; returns (translated, found)."""
    translated = _english_messages().get(message)
    if translated is None:
        return "", False
    return translated, True


def translate(lang: str, message: str) -> str:
    """Translate recognized platform copy and preserve unknown text."""
    if lang == ENGLISH:
        translated, ok = english_message(message)
        if ok:
            return translated
    return message