"""Write skill directories for agent CLIs."""

from __future__ import annotations

import os
import shutil
from typing import Any

from hhcortex.domain.assets import normalize_skill_file_mode

from .inert_text import inert_cli_text
from .skill_md import compile_selected_skill


def _safe_id(v: str) -> str:
    out = "".join(ch for ch in (v or "").lower() if ("a" <= ch <= "z") or ("0" <= ch <= "9") or ch == "-")
    return out[:48]


def skill_name(skill_id: str) -> str:
    return _safe_id(skill_id)


def write_skill_tree(
    dir_path: str,
    skills: list[Any],
    binary: dict[str, dict[str, bytes]] | None = None,
) -> list[str]:
    return _write_skill_tree(dir_path, skills, binary or {}, False)


def write_inert_skill_tree(
    dir_path: str,
    skills: list[Any],
    binary: dict[str, dict[str, bytes]] | None = None,
) -> list[str]:
    return _write_skill_tree(dir_path, skills, binary or {}, True)


def _write_skill_tree(
    dir_path: str,
    skills: list[Any],
    binary: dict[str, dict[str, bytes]],
    inert: bool,
) -> list[str]:
    if os.path.lexists(dir_path):
        if os.path.isdir(dir_path) and not os.path.islink(dir_path):
            shutil.rmtree(dir_path)
        else:
            os.unlink(dir_path)
    if not skills:
        return []
    os.makedirs(dir_path, exist_ok=True)
    try:
        os.chmod(dir_path, 0o755)
    except OSError:
        pass
    names: list[str] = []
    seen: set[str] = set()
    for skill in skills:
        files = binary.get(getattr(skill, "id", "")) or {}
        item = compile_selected_skill("", skill, files)
        if item.name in seen:
            continue
        seen.add(item.name)
        if inert:
            item.body = inert_cli_text(item.body.decode("utf-8", errors="replace")).encode("utf-8")
        _write_skill_files(os.path.join(dir_path, item.name), item, files)
        names.append(item.name)
    return names


def _write_skill_files(dir_path: str, item: Any, binary: dict[str, bytes]) -> None:
    os.makedirs(dir_path, exist_ok=True)
    try:
        os.chmod(dir_path, 0o755)
    except OSError:
        pass
    skill_md = os.path.join(dir_path, "SKILL.md")
    with open(skill_md, "wb") as handle:
        handle.write(item.body)
    try:
        os.chmod(skill_md, 0o644)
    except OSError:
        pass

    def write_file(name: str, data: bytes, mode: int) -> None:
        if (name or "").replace("\\", "/") == "SKILL.md":
            return
        clean = os.path.normpath(name)
        if clean == "." or clean.startswith("..") or os.path.isabs(clean):
            raise ValueError(f'invalid skill file path "{name}"')
        target = os.path.join(dir_path, clean)
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
            try:
                os.chmod(parent, 0o755)
            except OSError:
                pass
        with open(target, "wb") as handle:
            handle.write(data)
        try:
            os.chmod(target, mode)
        except OSError:
            pass

    skill = item.skill
    for name, data in (getattr(skill, "files", None) or {}).items():
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        write_file(name, raw, 0o644)
    for ref in getattr(skill, "file_refs", None) or []:
        path = getattr(ref, "path", "")
        if path not in binary:
            continue
        mode = normalize_skill_file_mode(int(getattr(ref, "mode", 0) or 0))
        write_file(path, binary[path], mode)