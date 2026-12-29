"""Managed CLI state, inventories and pins."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat as stat_module

from .jsonutil import (
    ManagedJSONError,
    atomic_json,
    parse_json_file,
    write_temporary_json,
)
from .models import Installation, Inventory, State
from .providers import supports, valid_provider_version

RELEASE_VERSION = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")


def _lexists(path: str) -> bool:
    return os.path.lexists(path)


def valid_root(root: str) -> None:
    if not isinstance(root, str) or root == "":
        raise ValueError("managed CLI root must be a clean absolute non-root directory")
    if not os.path.isabs(root) or os.path.normpath(root) != root:
        raise ValueError("managed CLI root must be a clean absolute non-root directory")
    root_name = os.path.normpath(root)
    if root_name == os.sep or os.path.dirname(root_name) == root_name:
        raise ValueError("managed CLI root must be a clean absolute non-root directory")
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        return
    if not stat_module.S_ISDIR(info.st_mode) or stat_module.S_ISLNK(info.st_mode):
        raise ValueError("managed CLI root must be a real directory, not a symlink")


def prepare_directory(root: str, rel: str) -> None:
    valid_root(root)
    os.makedirs(root, mode=0o700, exist_ok=True)
    if rel == "":
        return
    if os.path.isabs(rel) or os.path.normpath(rel) != rel or rel == ".." or rel.startswith(".." + os.sep):
        raise ValueError("invalid managed CLI subdirectory")
    path = root
    for part in rel.split(os.sep):
        path = os.path.join(path, part)
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(path)
        if not stat_module.S_ISDIR(info.st_mode) or stat_module.S_ISLNK(info.st_mode):
            raise ValueError(f"managed CLI directory is not a real directory: {path}")


def within(root: str, path: str) -> bool:
    if not os.path.isabs(path):
        return False
    try:
        rel = os.path.relpath(path, root)
    except ValueError:
        return False
    return rel not in (".", "..") and not rel.startswith(".." + os.sep)


def _is_executable_file(path: str) -> bool:
    try:
        info = os.stat(path)
    except OSError:
        return False
    if not stat_module.S_ISREG(info.st_mode):
        return False
    if os.name == "nt":
        return True
    return (info.st_mode & 0o111) != 0


def validate_inventory(root: str, inventory: Inventory | dict[str, Installation] | None) -> None:
    if inventory is None:
        raise ValueError("managed CLI inventory must be a JSON object")
    for provider, installed in inventory.items():
        if not supports(provider):
            raise ValueError(f'unknown managed CLI provider "{provider}"')
        if not valid_provider_version(provider, installed.version):
            raise ValueError(f"invalid release version for {provider}")
        base = os.path.join(root, "providers", provider)
        if not within(base, installed.binary):
            raise ValueError(f"{provider} executable escapes its managed installation")
        resolved_base = os.path.realpath(base, strict=True)
        resolved = os.path.realpath(installed.binary, strict=True)
        try:
            resolved_root = os.path.realpath(root, strict=True)
        except OSError:
            resolved_root = ""
        expected_base = os.path.join(resolved_root, "providers", provider)
        if not resolved_root or (not within(expected_base, resolved_base) and resolved_base != expected_base):
            raise ValueError("managed provider directory escapes root")
        if not within(resolved_base, resolved):
            raise ValueError("managed executable symlink escapes installation")
        if not _is_executable_file(resolved):
            raise ValueError(f"managed CLI {provider} is not executable")


def _read_state_object(path: str) -> State:
    obj = parse_json_file(path)
    if obj is None:
        raise ValueError("managed CLI state must be a JSON object")
    if not isinstance(obj, dict):
        raise ValueError("managed CLI state must be a JSON object")
    return State.from_dict(obj)


def read_state(root: str) -> State:
    valid_root(root)
    path = os.path.join(root, "state.json")
    try:
        state = _read_state_object(path)
    except FileNotFoundError:
        state = State()
    try:
        validate_inventory(root, state.current)
    except Exception as exc:
        raise ValueError(f"current inventory: {exc}") from exc
    return state


ReadState = read_state  # type: ignore[assignment]


def ReadInventory(root: str) -> Inventory:
    state = read_state(root)
    return state.current


def read_inventory(root: str) -> Inventory:
    return ReadInventory(root)


def _pin_inventory_sync(root: str, run_key: str) -> Inventory:
    if not run_key.strip():
        raise ValueError("managed CLI run key is required")
    prepare_directory(root, "pins")
    digest = hashlib.sha256(run_key.encode("utf-8")).hexdigest()
    path = os.path.join(root, "pins", digest + ".json")
    pinned: Inventory | None = None
    try:
        obj = parse_json_file(path)
        if obj is None:
            raise ValueError("managed CLI inventory must be a JSON object")
        pinned = Inventory.from_dict(obj)
    except FileNotFoundError:
        pinned = None
    else:
        validate_inventory(root, pinned)
        return pinned
    current = read_inventory(root)
    tmp = write_temporary_json(os.path.dirname(path), current)
    try:
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
        except OSError as exc:
            raise ValueError(f"publish run inventory: {exc}") from exc
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    obj = parse_json_file(path)
    if obj is None:
        raise ValueError("managed CLI inventory must be a JSON object")
    pinned = Inventory.from_dict(obj)
    validate_inventory(root, pinned)
    return pinned


async def PinInventory(root: str, run_key: str) -> Inventory:
    return await asyncio.to_thread(_pin_inventory_sync, root, run_key)


async def pin_inventory(root: str, run_key: str) -> Inventory:
    return await PinInventory(root, run_key)


__all__ = [
    "Installation",
    "Inventory",
    "ManagedJSONError",
    "PinInventory",
    "ReadInventory",
    "ReadState",
    "State",
    "atomic_json",
    "pin_inventory",
    "prepare_directory",
    "read_inventory",
    "read_state",
    "valid_root",
    "validate_inventory",
    "within",
    "write_temporary_json",
]