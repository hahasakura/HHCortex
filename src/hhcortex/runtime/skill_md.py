"""Skill markdown frontmatter handling."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from hhcortex.gofmt import go_quote

_YAML_PLAIN_SCALAR = re.compile(r"^[A-Za-z0-9._/-]+$")


@dataclass
class selected_skill:
    skill: Any = None
    id: str = ""
    name: str = ""
    desc: str = ""
    root: str = ""
    path: str = ""
    body: bytes = b""


def _safe_id(v: str) -> str:
    out = "".join(ch for ch in (v or "").lower() if ("a" <= ch <= "z") or ("0" <= ch <= "9") or ch == "-")
    return out[:48]


def _to_text(data: Any) -> str:
    if isinstance(data, (bytes, bytearray)):
        return bytes(data).decode("utf-8", errors="replace")
    return str(data or "")


def _clean_join(*parts: str) -> str:
    cleaned = [p.replace("\\", "/").strip("/") for p in parts if p not in ("", ".")]
    return "/".join(cleaned)


def compile_selected_skill(agent_rel: str, skill: Any, files: dict[str, Any] | None) -> selected_skill:
    skill_id = _safe_id(getattr(skill, "id", ""))
    if skill_id == "":
        raise ValueError("skill id is required")
    raw = _to_text(getattr(skill, "content", ""))
    if files and "SKILL.md" in files:
        raw = _to_text(files["SKILL.md"])
    body = ensure_skill_frontmatter(raw, skill_id, getattr(skill, "description", ""))
    name, desc = parse_skill_frontmatter(body)
    if name != skill_id:
        name = skill_id
    if desc == "":
        desc = (getattr(skill, "description", "") or "").strip()
    root = _clean_join(agent_rel, "skills", skill_id)
    return selected_skill(
        skill=skill,
        id=skill_id,
        name=name,
        desc=desc,
        root=root,
        path=root + "/SKILL.md",
        body=body.encode("utf-8"),
    )


def _as_text(value: Any) -> str:
    return _to_text(value)


def ensure_skill_frontmatter(raw: Any, skill_id: str, description: str) -> str:
    text = _as_text(raw)
    if not has_closed_frontmatter(text):
        return prepend_skill_frontmatter(text, skill_id, description)
    body = text
    name, desc = parse_skill_frontmatter(body)
    if name != skill_id:
        body = set_frontmatter_field(body, "name", skill_id)
    if desc.strip() == "" and (description or "").strip() != "":
        body = set_frontmatter_field(body, "description", description)
    return body


def prepend_skill_frontmatter(raw: Any, skill_id: str, description: str) -> str:
    body = _as_text(raw).strip()
    out = "---\nname: "
    out += yaml_frontmatter_scalar(skill_id)
    out += "\ndescription: "
    out += yaml_frontmatter_scalar(description)
    out += "\n---\n"
    if body != "":
        out += "\n"
        out += body
        if not body.endswith("\n"):
            out += "\n"
    return out


def has_closed_frontmatter(raw: Any) -> bool:
    _, _, ok = split_frontmatter(raw)
    return ok


def set_frontmatter_field(raw: Any, key: str, value: str) -> str:
    text = _as_text(raw)
    header, closing, ok = split_frontmatter(text)
    if not ok:
        return text
    line = key + ": " + yaml_frontmatter_scalar(value)
    lines = header.split("\n")
    found = False
    for i, existing in enumerate(lines):
        k, sep, _ = existing.rstrip("\r").partition(":")
        if sep and k.strip() == key:
            lines[i] = line
            found = True
            break
    if not found:
        if header.strip() == "":
            lines = [line]
        else:
            lines = [line] + lines
    header = "\n".join(lines)
    out = "---\n"
    out += header
    if not header.endswith("\n"):
        out += "\n"
    out += closing
    if not closing.endswith("\n"):
        out += "\n"
    return out


def split_frontmatter(raw: Any) -> tuple[str, str, bool]:
    trimmed = _as_text(raw).strip()
    if not trimmed.startswith("---"):
        return "", "", False
    rest = trimmed[3:].lstrip("\r\n")
    end = rest.find("\n---")
    if end < 0:
        return "", "", False
    return rest[:end], rest[end + 1 :], True


def parse_skill_frontmatter(body: Any) -> tuple[str, str]:
    header, _, ok = split_frontmatter(body)
    if not ok:
        return "", ""
    name = ""
    description = ""
    for line in header.split("\n"):
        key, sep, val = line.rstrip("\r").partition(":")
        if not sep:
            continue
        key = key.strip()
        val = unquote_frontmatter_value(val.strip())
        if key == "name":
            name = val
        elif key == "description":
            description = val
    return name, description


def _go_unquote(value: str) -> str | None:
    if len(value) < 2 or value[0] != '"' or value[-1] != '"':
        return None
    src = value[1:-1]
    out: list[str] = []
    i = 0
    simple = {
        "a": "\a",
        "b": "\b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "v": "\v",
        "\\": "\\",
        '"': '"',
        "'": "'",
    }
    while i < len(src):
        ch = src[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= len(src):
            return None
        esc = src[i]
        i += 1
        if esc in simple:
            out.append(simple[esc])
            continue
        if esc == "x":
            if i + 2 > len(src):
                return None
            try:
                out.append(chr(int(src[i : i + 2], 16)))
            except ValueError:
                return None
            i += 2
            continue
        if esc == "u":
            if i + 4 > len(src):
                return None
            try:
                out.append(chr(int(src[i : i + 4], 16)))
            except ValueError:
                return None
            i += 4
            continue
        if esc == "U":
            if i + 8 > len(src):
                return None
            try:
                code = int(src[i : i + 8], 16)
                if code > 0x10FFFF:
                    return None
                out.append(chr(code))
            except ValueError:
                return None
            i += 8
            continue
        if "0" <= esc <= "7":
            digits = esc
            for _ in range(2):
                if i < len(src) and "0" <= src[i] <= "7":
                    digits += src[i]
                    i += 1
            try:
                out.append(chr(int(digits, 8)))
            except ValueError:
                return None
            continue
        return None
    return "".join(out)


def unquote_frontmatter_value(val: str) -> str:
    if val == "":
        return ""
    if val.startswith('"'):
        unquoted = _go_unquote(val)
        if unquoted is not None:
            return unquoted
    if len(val) >= 2 and val.startswith("'") and val.endswith("'"):
        return val[1:-1]
    return val


def yaml_frontmatter_scalar(value: str) -> str:
    normalized = " ".join((value or "").split())
    if normalized == "":
        return '""'
    if _YAML_PLAIN_SCALAR.fullmatch(normalized):
        return normalized
    return go_quote(normalized)