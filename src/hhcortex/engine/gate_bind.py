"""Verification command binding helpers."""

from __future__ import annotations

import os

from hhcortex.gitwork.exclude import PatchExcludeBasenames


def bind_verification_command(cmd: str, artifacts) -> str:
    return bind_git_diff_quiet_excludes(bind_grep_to_artifacts(anchor_verdict_grep(cmd), artifacts), artifacts)


def anchor_verdict_grep(cmd: str) -> str:
    replacements = (
        (
            "ALL_GREEN[[:space:]]*=[[:space:]]*true",
            "^[[:space:]]*ALL_GREEN[[:space:]]*=[[:space:]]*true[[:space:]]*$",
        ),
        (
            "NEED_HUMAN[[:space:]]*=[[:space:]]*true",
            "^[[:space:]]*NEED_HUMAN[[:space:]]*=[[:space:]]*true[[:space:]]*$",
        ),
    )
    out = cmd or ""
    for src, dst in replacements:
        if dst in out:
            continue
        out = out.replace(src, dst)
    return out


def bind_git_diff_quiet_excludes(cmd: str, artifacts) -> str:
    fields = (cmd or "").strip().split()
    if len(fields) < 3 or fields[0] != "git" or fields[1] != "diff":
        return cmd
    quiet = any(f in ("--quiet", "-q") for f in fields[2:])
    if not quiet or ":(exclude)" in cmd or ":!" in cmd:
        return cmd
    excludes: dict[str, bool] = {}
    for artifact in artifacts:
        p = (getattr(artifact, "path", "") or "").strip().replace("\\", "/")
        if p != "" and p != "." and not os.path.isabs(p) and not p.startswith(".."):
            excludes[p] = True
    for name in PatchExcludeBasenames:
        excludes[name] = True
    if not excludes:
        return cmd
    paths = sorted(excludes)
    out = (cmd or "").strip()
    if " -- " not in out:
        out += " -- ."
    for p in paths:
        out += " ':(exclude)" + p + "'"
    return out


def bind_grep_to_artifacts(cmd: str, artifacts) -> str:
    fields = (cmd or "").strip().split()
    if not fields:
        return cmd
    if fields[0] not in ("grep", "egrep", "fgrep", "rg"):
        return cmd
    for artifact in artifacts:
        p = (getattr(artifact, "path", "") or "").strip()
        if p != "" and p in cmd:
            return cmd
    for f in fields[1:]:
        if f.startswith("-"):
            continue
        if "/" in f or f.endswith((".md", ".txt", ".json")):
            return cmd
    files: list[str] = []
    seen: set[str] = set()
    for artifact in artifacts:
        p = (getattr(artifact, "path", "") or "").strip()
        if p == "" or p in seen:
            continue
        seen.add(p)
        files.append(p)
    if not files:
        return cmd
    return (cmd or "").strip() + " " + " ".join(files)


class GateBindMixin:
    """Verification command binding helpers."""


__all__ = [
    "GateBindMixin",
    "anchor_verdict_grep",
    "bind_git_diff_quiet_excludes",
    "bind_grep_to_artifacts",
    "bind_verification_command",
]