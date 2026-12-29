"""Task input/download and output upload transfers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from hhcortex.domain.models import ArtifactBlob

from .client import (
    RunnerHTTPError,
    TaskLeaseLost,
    Unauthorized,
    ctx_cancelled,
    runner_response_error,
    sleep_ctx,
)


async def task_artifact_request(
    client,
    ctx: Any,
    method: str,
    task_id: str,
    action: str,
    path: str,
    body: Any = None,
    size: int = 0,
):
    return await client.task_artifact_request(ctx, method, task_id, action, path, body, size)


async def upload_task_output(
    client,
    ctx: Any,
    task_id: str,
    path: str,
    body: Any,
    size: int,
) -> ArtifactBlob:
    return await client.upload_task_output(ctx, task_id, path, body, size)


async def open_task_input(client, ctx: Any, task_id: str, path: str) -> bytes:
    return await client.open_task_input(ctx, task_id, path)


async def retry_task_transfer(ctx: Any, transfer: Callable[[], Any]) -> None:
    for attempt in range(3):
        try:
            result = transfer()
            if hasattr(result, "__await__"):
                await result
            return
        except asyncio.CancelledError:
            raise
        except Exception as err:
            if (
                attempt == 2
                or ctx_cancelled(ctx)
                or isinstance(err, (Unauthorized, TaskLeaseLost))
            ):
                raise
            if isinstance(err, RunnerHTTPError) and err.status < 500 and err.status not in (408, 429):
                raise
            try:
                await sleep_ctx(ctx, (attempt + 1) * 0.2)
            except Exception:
                raise RuntimeError("context canceled") from None


taskArtifactRequest = task_artifact_request
uploadTaskOutput = upload_task_output
openTaskInput = open_task_input
retryTaskTransfer = retry_task_transfer

__all__ = [
    "openTaskInput",
    "open_task_input",
    "retryTaskTransfer",
    "retry_task_transfer",
    "runner_response_error",
    "taskArtifactRequest",
    "task_artifact_request",
    "uploadTaskOutput",
    "upload_task_output",
]