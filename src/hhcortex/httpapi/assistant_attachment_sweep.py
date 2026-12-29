"""Background attachment garbage collection queue."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ATTACHMENT_SWEEP_BATCH = 512
ATTACHMENT_SWEEP_DEBOUNCE_SECONDS = 10.0
ATTACHMENT_SWEEP_EVERY_SECONDS = 30 * 60.0

_LOGGER = logging.getLogger("hhcortex.httpapi")


def assistant_session_base() -> str:
    override = os.environ.get("AGENTFLOW_ASSISTANT_SESSION_DIR", "").strip()
    if override:
        return override
    home = ""
    try:
        home = str(Path.home())
    except Exception:
        home = ""
    if not home.strip():
        import tempfile

        home = tempfile.gettempdir()
    return os.path.join(home, ".agentflow", "assistant")


def assistant_session_root(user_id: int) -> str:
    return os.path.join(assistant_session_base(), str(int(user_id)))


def valid_workbench_attachment_id(ident: str) -> bool:
    if not isinstance(ident, str) or len(ident) != 32:
        return False
    try:
        bytes.fromhex(ident)
    except ValueError:
        return False
    return True


def attachment_sweep_queue_dir() -> str:
    return os.path.join(assistant_session_base(), "attachment-gc")


@dataclass
class QueuedAttachment:
    marker: str = ""
    owner: int = 0
    id: str = ""


def parse_queued_attachment(name: str) -> tuple[QueuedAttachment, bool]:
    owner_text, sep, ident = (name or "").partition("-")
    if not sep:
        return QueuedAttachment(), False
    try:
        owner = int(owner_text)
    except ValueError:
        return QueuedAttachment(), False
    if owner <= 0 or not valid_workbench_attachment_id(ident):
        return QueuedAttachment(), False
    return QueuedAttachment(marker=name, owner=owner, id=ident), True


def _wake(handlers: Any) -> None:
    wake = getattr(handlers, "attachment_sweep_wake", None)
    if wake is None:
        return
    try:
        if hasattr(wake, "put_nowait"):
            wake.put_nowait(None)
        elif hasattr(wake, "set"):
            wake.set()
        elif callable(wake):
            wake()
    except Exception:
        pass


def queue_conversation_attachments(conv: Any) -> int:
    queued = 0
    base_dir = attachment_sweep_queue_dir()
    conv_id = getattr(conv, "id", "")
    user_id = int(getattr(conv, "user_id", 0) or 0)
    for message in getattr(conv, "messages", None) or []:
        owner = int(getattr(message, "author_id", 0) or 0)
        if owner == 0:
            owner = user_id
        for attachment in getattr(message, "attachments", None) or []:
            ident = str(getattr(attachment, "id", "") or "")
            if owner <= 0 or not valid_workbench_attachment_id(ident):
                continue
            if queued == 0:
                try:
                    os.makedirs(base_dir, mode=0o700, exist_ok=True)
                except OSError as err:
                    _LOGGER.warning("queue attachments of conversation %s: %s", conv_id, err)
                    return queued
            name = os.path.join(base_dir, f"{owner}-{ident}")
            try:
                with open(name, "wb"):
                    pass
                try:
                    os.chmod(name, 0o600)
                except OSError:
                    pass
            except OSError as err:
                _LOGGER.warning("queue attachment %s of conversation %s: %s", ident, conv_id, err)
                continue
            queued += 1
    return queued


async def _maybe_call(fn: Any, *args: Any) -> Any:
    result = fn(*args)
    if inspect.isawaitable(result):
        return await result
    return result


async def _sub_call(store: Any, sub: str, names: tuple[str, ...], *args: Any) -> Any:
    obj = getattr(store, sub, None) if store is not None else None
    if obj is None:
        return None
    for name in names:
        fn = getattr(obj, name, None)
        if callable(fn):
            return await _maybe_call(fn, *args)
    return None


def remove_workbench_attachment_local(user_id: int, ident: str) -> bool:
    if user_id <= 0 or not valid_workbench_attachment_id(ident):
        return False
    base = os.path.join(assistant_session_root(user_id), "attachments")
    if not os.path.isdir(base):
        return False
    root = os.path.abspath(base)
    removed = False
    for suffix in (".bin", ".json"):
        path = os.path.join(root, ident + suffix)
        try:
            real = os.path.abspath(path)
            if os.path.dirname(real) != root:
                continue
            os.remove(real)
            removed = True
        except FileNotFoundError:
            continue
        except OSError as err:
            _LOGGER.warning("remove attachment %s of user %d: %s", ident + suffix, user_id, err)
    return removed


async def sweep_queued_attachments(handlers: Any) -> int:
    queue_dir = attachment_sweep_queue_dir()
    if not os.path.isdir(queue_dir):
        return 0
    try:
        entries = list(os.scandir(queue_dir))
    except OSError as err:
        _LOGGER.warning("attachment sweep: %s", err)
        return 0
    queue: list[QueuedAttachment] = []
    for entry in entries:
        if entry.is_file(follow_symlinks=False) and stat.S_ISREG(entry.stat(follow_symlinks=False).st_mode):
            parsed, ok = parse_queued_attachment(entry.name)
            if ok:
                queue.append(parsed)
                continue
        try:
            if entry.is_dir(follow_symlinks=False):
                import shutil

                shutil.rmtree(entry.path)
            else:
                os.remove(entry.path)
        except OSError:
            pass
    repo = getattr(handlers, "repo", None) or getattr(handlers, "store", None)
    removed = 0
    for start in range(0, len(queue), ATTACHMENT_SWEEP_BATCH):
        batch = queue[start : start + ATTACHMENT_SWEEP_BATCH]
        ids = [item.id for item in batch]
        in_use: dict[str, bool] = {}
        failed = False
        try:
            result = await _sub_call(
                repo, "assistant", ("assistant_attachments_in_use", "AssistantAttachmentsInUse"), ids
            )
            if isinstance(result, dict):
                in_use.update(result)
            rooms = await _sub_call(repo, "rooms", ("room_attachments_in_use", "RoomAttachmentsInUse"), ids)
            if isinstance(rooms, dict):
                for ident, used in rooms.items():
                    if used:
                        in_use[ident] = True
        except Exception as err:
            _LOGGER.warning("attachment sweep: %s; %d files stay queued", err, len(queue) - start)
            failed = True
        if failed:
            return removed
        for item in batch:
            if not in_use.get(item.id):
                remover = getattr(handlers, "remove_workbench_attachment", None)
                did_remove = False
                if callable(remover):
                    try:
                        did_remove = bool(await _maybe_call(remover, item.owner, item.id))
                    except Exception:
                        did_remove = False
                if not did_remove:
                    did_remove = remove_workbench_attachment_local(item.owner, item.id)
                if did_remove:
                    removed += 1
            try:
                os.remove(os.path.join(queue_dir, item.marker))
            except OSError:
                pass
    return removed


async def start_attachment_sweeper(handlers: Any, ctx: Any = None) -> asyncio.Task[None] | None:
    if handlers is None or getattr(handlers, "repo", None) is None:
        return None
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None

    async def _loop() -> None:
        wait = getattr(handlers, "attachment_sweep_wake", None)
        while True:
            if ctx is not None and getattr(ctx, "is_set", lambda: False)():
                return
            count = await sweep_queued_attachments(handlers)
            if count > 0:
                _LOGGER.info("attachment sweep: removed %d files of deleted conversations", count)
            if wait is not None and hasattr(wait, "get"):
                try:
                    await asyncio.wait_for(asyncio.shield(wait.get()), timeout=ATTACHMENT_SWEEP_EVERY_SECONDS)
                    await asyncio.sleep(ATTACHMENT_SWEEP_DEBOUNCE_SECONDS)
                except TimeoutError:
                    continue
            else:
                await asyncio.sleep(ATTACHMENT_SWEEP_EVERY_SECONDS)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    return loop.create_task(_loop())


class AssistantAttachmentSweepMixin:
    """Attachment sweep helpers attached to AssistantHandlers."""

    def queue_conversation_attachments(self, conv: Any) -> int:
        queued = queue_conversation_attachments(conv)
        if queued > 0:
            _wake(self)
        return queued

    async def sweep_queued_attachments(self) -> int:
        return await sweep_queued_attachments(self)

    async def start_attachment_sweeper(self, ctx: Any = None) -> asyncio.Task[None] | None:
        return await start_attachment_sweeper(self, ctx)


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "ATTACHMENT_SWEEP_BATCH",
    "ATTACHMENT_SWEEP_DEBOUNCE_SECONDS",
    "ATTACHMENT_SWEEP_EVERY_SECONDS",
    "AssistantAttachmentSweepMixin",
    "QueuedAttachment",
    "assistant_session_base",
    "assistant_session_root",
    "attachment_sweep_queue_dir",
    "parse_queued_attachment",
    "queue_conversation_attachments",
    "register_routes",
    "remove_workbench_attachment_local",
    "start_attachment_sweeper",
    "sweep_queued_attachments",
    "valid_workbench_attachment_id",
]