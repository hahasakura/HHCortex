"""Git conflict marker extraction from conflicted worktree files."""

from __future__ import annotations

from pathlib import Path

from .models import ConflictBlock

MaxBlocksPerFile = 4
MaxTotalBlocks = 8
MaxBlockSideRunes = 1600
_MAX_CONFLICT_LINES = 40


def extract_conflict_blocks(directory: str, files: list[str]) -> list[ConflictBlock]:
    out: list[ConflictBlock] = []
    base = Path(directory)
    for name in files:
        if len(out) >= MaxTotalBlocks:
            break
        try:
            data = (base / Path(name.replace("/", "/"))).read_bytes()
        except OSError:
            continue
        if len(data) == 0 or b"\x00" in data:
            continue
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        out.extend(parse_conflict_markers(name, data, MaxBlocksPerFile))
    return out[:MaxTotalBlocks]


def parse_conflict_markers(file: str, data: bytes, max: int) -> list[ConflictBlock]:
    lines = data.decode("utf-8", errors="replace").split("\n")
    out: list[ConflictBlock] = []
    ours: list[str] = []
    theirs: list[str] = []
    state = 0
    for ln in lines:
        if ln.startswith("<<<<<<<"):
            if state == 2:
                out.append(_new_conflict_block(file, ours, theirs))
                if len(out) >= max:
                    return out
            ours, theirs = [], []
            state = 1
        elif ln.startswith("=======") and state == 1:
            state = 2
        elif ln.startswith(">>>>>>>") and state == 2:
            out.append(_new_conflict_block(file, ours, theirs))
            ours, theirs = [], []
            state = 0
            if len(out) >= max:
                return out
        elif state == 1:
            ours.append(ln)
        elif state == 2:
            theirs.append(ln)
    return out


def _new_conflict_block(file: str, ours: list[str], theirs: list[str]) -> ConflictBlock:
    return ConflictBlock(file=file, ours=_clip_conflict_lines(ours), theirs=_clip_conflict_lines(theirs))


def _clip_conflict_lines(lines: list[str]) -> str:
    if len(lines) > _MAX_CONFLICT_LINES:
        lines = [*lines[:_MAX_CONFLICT_LINES], "…（截断）"]
    text = "\n".join(lines)
    if len(text) > MaxBlockSideRunes:
        text = text[:MaxBlockSideRunes] + "…（截断）"
    return text