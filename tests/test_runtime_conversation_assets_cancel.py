"""Conversation asset boundary and start/stop cancellation tests.

Overlaps kept alongside existing tests:

- ``test_runtime_conversation_boundaries.py`` covers asset directory/file predicates; this file keeps the full symlink-validation matrix and skill-link removal scenarios.
- ``test_runtime_conversation_process_cases.py`` covers process lifecycle and asset sync; this file adds the start/stop fence, tombstone expiry, preparation cancellation and assets-lock wait cancellation cases.

Implementation adaptations:

- The protected-path test asserts the same relative path and ``不支持符号链接`` message without leaking the host root.
- Cancellation is represented by ``asyncio.CancelledError``.
- The queued-start case inspects the ``p.entries`` dict with the same wait-until-registered loop.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from hhcortex.runtime import conversation_assets as ca
from hhcortex.runtime.conversation_assets import (
    ConversationStateError,
    remove_conversation_skill_links,
    validate_conversation_root,
)
from hhcortex.runtime.conversation_process import (
    ConversationCommand,
    ConversationProcessPool,
    ConversationProcessRequest,
    new_conversation_process_id,
)


def _symlink(target: str, link: str, *, dir: bool = True) -> None:
    os.symlink(target, link, target_is_directory=dir)


def _workspace(tmp_path: Path, name: str = "root") -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    return root


async def _poll_until_done(pool: ConversationProcessPool, root: Path, process_id: str) -> str:
    deadline = time.time() + 3.0
    output: list[str] = []
    while time.time() < deadline:
        result = await pool.handle(
            None,
            str(root),
            req=ConversationProcessRequest(operation="poll", id=process_id),
        )
        for event in result.events:
            message = getattr(event, "message", "")
            if message:
                output.append(message)
        if result.done:
            return "".join(output)
        await asyncio.sleep(0.02)
    return "".join(output)


async def test_conversation_native_cache_links_do_not_block_next_turn(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path)
    for provider in (".codebuddy", ".claude"):
        directory = root / "home" / provider / "debug"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "turn.log").write_text("native journal", encoding="utf-8")
        _symlink("turn.log", str(directory / "latest"), dir=False)
    # Native caches may link to an installer outside HOME. Platform asset
    # validation must not visit these paths, even if the link is dangling.
    _symlink("/unavailable/native/cache", str(root / "home" / "cache"), dir=False)

    pool = ConversationProcessPool()
    result = await pool.handle(
        None,
        str(root),
        "",
        None,
        ConversationProcessRequest(operation="prepare"),
        None,
    )
    assert result.prompt_input_files is True
    assert (root / "home" / ".claude" / "debug" / "latest").read_text(
        encoding="utf-8"
    ) == "native journal"


async def test_conversation_platform_paths_reject_links(tmp_path: Path) -> None:
    paths = [
        "home",
        "ws",
        "attachments",
        "session.json",
        "session.lock",
        "codex-threads.json",
        "agent-cli-sessions.json",
        "native-approval.py",
        "current-settings.json",
        "home/tmp",
        "home/.codebuddy",
        "home/.config",
        "home/.config/opencode/plugins",
        "home/.agents/skills/x/run.sh",
    ]
    paths += list(ca.CONVERSATION_ASSET_TREES)
    paths += list(ca.CONVERSATION_GUARD_FILES)
    paths += list(ca.CONVERSATION_MANAGED_FILES)
    for index, rel in enumerate(paths):
        root = _workspace(tmp_path, f"platform-{index}")
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        _symlink(str(tmp_path / "otherwise-outside"), str(target))
        with pytest.raises(ConversationStateError):
            validate_conversation_root(str(root))


async def test_conversation_prepare_removes_skill_links_without_reading_targets(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path, "root")
    outside = _workspace(tmp_path, "outside")
    skill = "home/.agents/skills/@publisher/design/SKILL.md"
    (root / skill).parent.mkdir(parents=True, exist_ok=True)
    (root / skill).write_text("installed skill", encoding="utf-8")
    (outside / "content").write_text("outside data", encoding="utf-8")
    links = {
        "home/.agents/skills/design": "@publisher/design",
        "home/.agents/skills/dangling": "missing-skill",
        "home/.agents/skills/external": str(outside),
        "home/.claude/skills": str(outside),
    }
    want = sorted(links)
    for link, target in links.items():
        path = root / link
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or path.exists():
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        _symlink(target, str(path))

    pool = ConversationProcessPool()
    prepare = ConversationProcessRequest(operation="prepare")
    result = await pool.handle(None, str(root), "", None, prepare, None)
    assert sorted(result.removed_skill_links) == want
    validate_conversation_root(str(root))
    assert (root / skill).read_text(encoding="utf-8") == "installed skill"
    assert (outside / "content").read_text(encoding="utf-8") == "outside data"
    result = await pool.handle(None, str(root), "", None, prepare, None)
    assert result.removed_skill_links == []


async def test_conversation_skill_preparation_keeps_protected_path_checks(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path, "root")
    target = _workspace(tmp_path, "target")
    skill_link = "home/.agents/skills/alias"
    guard_link = "home/.codex/auth.json"
    for rel in (skill_link, guard_link):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        _symlink(str(target), str(path))
    removed: list[str] = []
    with pytest.raises(ConversationStateError) as exc_info:
        removed = remove_conversation_skill_links(str(root))
    err = exc_info.value
    assert removed == []
    assert guard_link in str(err)
    assert "不支持符号链接" in str(err)
    assert str(root) not in str(err)
    for rel in (skill_link, guard_link):
        actual = os.readlink(root / rel)
        actual = actual.removeprefix("\\\\?\\")
        assert actual == str(target)


async def test_conversation_stop_fences_queued_start_and_repeated_ids(
    tmp_path: Path,
) -> None:
    pool = ConversationProcessPool()
    root = _workspace(tmp_path)
    process_id = new_conversation_process_id()
    stop = ConversationProcessRequest(operation="stop", id=process_id)
    for _ in range(2):
        result = await asyncio.wait_for(
            pool.handle(None, str(root), "", None, stop, None), 3.0
        )
        assert result.done is True

    start = ConversationProcessRequest(
        operation="start",
        id=process_id,
        command=ConversationCommand(
            argv=[
                sys.executable,
                "-c",
                'from pathlib import Path; Path("ws").mkdir(exist_ok=True); '
                '(Path("ws") / "leaked").write_text("x")',
            ]
        ),
    )
    with pytest.raises((ValueError, asyncio.CancelledError)):
        await asyncio.wait_for(
            pool.handle(None, str(root), "", None, start, None), 3.0
        )
    other = _workspace(tmp_path, "other-root")
    with pytest.raises(ValueError):
        await asyncio.wait_for(
            pool.handle(None, str(other), "", None, stop, None), 3.0
        )

    next_run = await asyncio.wait_for(
        pool.handle(
            None,
            str(root),
            "",
            None,
            ConversationProcessRequest(
                operation="start",
                command=ConversationCommand(
                    argv=[sys.executable, "-c", 'print("next")']
                ),
            ),
            None,
        ),
        3.0,
    )
    output = await _poll_until_done(pool, root, next_run.id)
    assert "next" in output
    with pytest.raises(ValueError):
        await asyncio.wait_for(
            pool.handle(
                None,
                str(root),
                "",
                None,
                ConversationProcessRequest(
                    operation="start", id=next_run.id, command=start.command
                ),
                None,
            ),
            3.0,
        )
    assert not (root / "ws" / "leaked").exists()


async def test_conversation_stop_cancels_preparation_and_releases_resources(
    tmp_path: Path,
) -> None:
    pool = ConversationProcessPool()
    root = _workspace(tmp_path)
    process_id = new_conversation_process_id()
    entered = asyncio.Event()
    released: list[int] = []

    async def factory(ctx: Any, _root: str) -> Any:
        entered.set()
        while not getattr(ctx, "cancelled", lambda: False)():
            await asyncio.sleep(0.01)
        released.append(1)
        return None, lambda: released.append(1), RuntimeError("context canceled")

    start_task = asyncio.create_task(
        pool.handle(
            None,
            str(root),
            "",
            None,
            ConversationProcessRequest(
                operation="start",
                id=process_id,
                command=ConversationCommand(
                    argv=[
                        sys.executable,
                        "-c",
                        'from pathlib import Path; Path("ws").mkdir(exist_ok=True); '
                        '(Path("ws") / "leaked").write_text("x")',
                    ],
                    interactive=True,
                ),
            ),
            None,
            [factory],
        )
    )
    await asyncio.wait_for(entered.wait(), 3.0)
    before = time.time()
    stop_result = await asyncio.wait_for(
        pool.handle(
            None, str(root), "", None,
            ConversationProcessRequest(operation="stop", id=process_id), None,
        ),
        3.0,
    )
    assert stop_result.done is True
    assert time.time() - before <= 1.0
    assert len(released) >= 1
    with pytest.raises((asyncio.CancelledError, Exception)):
        await asyncio.wait_for(start_task, 3.0)
    await pool.handle(
        None, str(root), "", None,
        ConversationProcessRequest(operation="prepare"), None,
    )
    assert not (root / "ws" / "leaked").exists()


async def test_conversation_stop_cancels_start_waiting_for_assets(
    tmp_path: Path,
) -> None:
    pool = ConversationProcessPool()
    root = _workspace(tmp_path)
    unlock = await pool._lock_assets(None, str(root))
    process_id = new_conversation_process_id()
    start_task = asyncio.create_task(
        pool.handle(
            None,
            str(root),
            "",
            None,
            ConversationProcessRequest(
                operation="start",
                id=process_id,
                command=ConversationCommand(
                    argv=[
                        sys.executable,
                        "-c",
                        'from pathlib import Path; Path("ws").mkdir(exist_ok=True); '
                        '(Path("ws") / "leaked").write_text("x")',
                    ]
                ),
            ),
            None,
        )
    )
    try:
        # Wait until the startup reservation is addressable while the asset
        # lock is held.
        deadline = time.time() + 3.0
        while pool.entries.get(process_id) is None:
            if time.time() > deadline:
                pytest.fail("startup reservation not registered")
            await asyncio.sleep(0.01)
        stopped = await asyncio.wait_for(
            pool.handle(
                None, str(root), "", None,
                ConversationProcessRequest(operation="stop", id=process_id), None,
            ),
            3.0,
        )
        assert stopped.done is True
        with pytest.raises((asyncio.CancelledError, Exception)):
            await asyncio.wait_for(start_task, 3.0)
    finally:
        unlock()


async def test_conversation_start_rejects_expired_ids_after_tombstone_expiry(
    tmp_path: Path,
) -> None:
    pool = ConversationProcessPool()
    expired = f"{int((time.time() - 100000) * 1000):016x}" + "a" * 32
    with pytest.raises(ValueError):
        await asyncio.wait_for(
            pool.handle(
                None,
                str(_workspace(tmp_path, "known")),
                "",
                None,
                ConversationProcessRequest(
                    operation="start",
                    id=expired,
                    command=ConversationCommand(argv=["true"]),
                ),
                None,
            ),
            3.0,
        )
    stopped = await asyncio.wait_for(
        pool.handle(
            None,
            str(_workspace(tmp_path, "known")),
            "",
            None,
            ConversationProcessRequest(operation="stop", id=expired),
            None,
        ),
        3.0,
    )
    assert stopped.done is True