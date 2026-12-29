"""Managed CLI manifest tests."""

from __future__ import annotations

import asyncio
import os
import tempfile
from datetime import datetime

import pytest
from test_managedcli_helpers import symlink_or_skip, write_test_file

from hhcortex.managedcli import (
    BEIJING,
    Inventory,
    ManagedJSONError,
    NewManager,
    PinInventory,
    ReadInventory,
    ReadState,
    atomic_json,
    prepare_directory,
    validate_inventory,
)
from hhcortex.managedcli.models import Installation


async def test_concurrent_pins_and_corruption() -> None:
    root = tempfile.mkdtemp(prefix="managedcli-pins-")

    async def pin_once() -> None:
        inventory = await PinInventory(root, "same/run")
        assert len(inventory) == 0

    await asyncio.gather(*(pin_once() for _ in range(20)))
    pins_dir = os.path.join(root, "pins")
    files = os.listdir(pins_dir)
    assert len(files) == 1, files
    pin_path = os.path.join(pins_dir, files[0])
    for data in ("broken", "null"):
        write_test_file(pin_path, data)
        with pytest.raises(ValueError):
            await PinInventory(root, "same/run")

    manager = NewManager(root)
    manager.Now = lambda: datetime(2026, 1, 1, 8, 0, tzinfo=BEIJING)
    for data in ("null", '{"lastCheck":"bad"}', "{} {}"):
        write_test_file(os.path.join(root, "state.json"), data)
        with pytest.raises(ValueError):
            await manager.Check()


def test_reject_unsafe_roots_and_manifest_paths() -> None:
    for root in ("", "/", "relative", "/tmp/../tmp/cli"):
        with pytest.raises(ValueError):
            ReadInventory(root)
    root = tempfile.mkdtemp(prefix="managedcli-manifest-")
    outside = os.path.join(tempfile.mkdtemp(prefix="managedcli-outside-"), "codex")
    write_test_file(outside, "#!/bin/sh")
    prepare_directory(root, os.path.join("providers", "codex", "1.0.0"))
    binary = os.path.join(root, "providers", "codex", "1.0.0", "codex")
    with pytest.raises(ValueError):
        validate_inventory(root, Inventory({"codex": Installation(version="1.0.0", binary=outside)}))
    with pytest.raises(OSError):
        validate_inventory(root, Inventory({"codex": Installation(version="1.0.0", binary=binary)}))


def test_reject_symlink_roots_state_and_directories() -> None:
    link_dir = tempfile.mkdtemp(prefix="managedcli-link-")
    link = os.path.join(link_dir, "root-link")
    symlink_or_skip(tempfile.mkdtemp(prefix="managedcli-root-"), link, target_is_directory=True)
    with pytest.raises(ValueError):
        ReadInventory(link)

    root = tempfile.mkdtemp(prefix="managedcli-symlink-")
    outside = os.path.join(tempfile.mkdtemp(prefix="managedcli-outside-"), "codex")
    write_test_file(outside, "#!/bin/sh")
    prepare_directory(root, os.path.join("providers", "codex", "1.0.0"))
    binary = os.path.join(root, "providers", "codex", "1.0.0", "codex")
    symlink_or_skip(outside, binary)
    for path in (outside, binary):
        with pytest.raises(ValueError):
            validate_inventory(root, Inventory({"codex": Installation(version="1.0.0", binary=path)}))

    state_path = os.path.join(root, "state.json")
    symlink_or_skip(outside, state_path)
    with pytest.raises((ManagedJSONError, ValueError)):
        ReadState(root)
    with pytest.raises(ManagedJSONError):
        atomic_json(state_path, {})

    for rel in (
        "updater-home",
        "tmp",
        "npm-cache",
        "providers",
        os.path.join("providers", "codex"),
        "pins",
    ):
        managed_root = tempfile.mkdtemp(prefix="managedcli-dir-")
        external = tempfile.mkdtemp(prefix="managedcli-external-")
        path = os.path.join(managed_root, rel)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        symlink_or_skip(external, path, target_is_directory=True)
        with pytest.raises(ValueError):
            prepare_directory(managed_root, rel)
        entries = os.listdir(external)
        assert len(entries) == 0