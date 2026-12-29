"""Runner workspace request helpers."""

from __future__ import annotations

from .constants import (
    RunnerWorkspaceOperationBrowser,
    RunnerWorkspaceOperationCheckpoint,
    RunnerWorkspaceOperationCheckpointAppend,
    RunnerWorkspaceOperationCheckpointClose,
    RunnerWorkspaceOperationCheckpointCommit,
    RunnerWorkspaceOperationCheckpointExport,
    RunnerWorkspaceOperationCheckpointRead,
    RunnerWorkspaceOperationCheckpointUpload,
    RunnerWorkspaceOperationCommit,
    RunnerWorkspaceOperationDiff,
    RunnerWorkspaceOperationFile,
    RunnerWorkspaceOperationInfo,
    RunnerWorkspaceOperationLog,
    RunnerWorkspaceOperationPrepare,
    RunnerWorkspaceOperationPreviewService,
    RunnerWorkspaceOperationReviewDiff,
    RunnerWorkspaceOperationRootSettings,
    RunnerWorkspaceOperationSearch,
    RunnerWorkspaceOperationTree,
    RunnerWorkspaceOperationWrite,
)
from .models import RunnerWorkspaceRequest


def runner_workspace_request_reads_git(request: RunnerWorkspaceRequest) -> bool:
    operation = request.operation
    if operation in (
        RunnerWorkspaceOperationInfo,
        RunnerWorkspaceOperationReviewDiff,
        RunnerWorkspaceOperationDiff,
        RunnerWorkspaceOperationLog,
        RunnerWorkspaceOperationCommit,
    ):
        return True
    if operation == RunnerWorkspaceOperationFile:
        return request.ref != ""
    return False


def runner_workspace_request_is_browser_preview(request: RunnerWorkspaceRequest) -> bool:
    return (
        request.operation == RunnerWorkspaceOperationBrowser
        and request.browser is not None
        and request.browser.operation in ("http", "file")
    )


def runner_workspace_request_is_file_operation(request: RunnerWorkspaceRequest) -> bool:
    return request.operation in (
        RunnerWorkspaceOperationTree,
        RunnerWorkspaceOperationFile,
        RunnerWorkspaceOperationWrite,
        RunnerWorkspaceOperationSearch,
    )


def runner_workspace_request_cancel_with_caller(request: RunnerWorkspaceRequest) -> bool:
    return (
        runner_workspace_request_is_file_operation(request)
        or runner_workspace_request_is_browser_preview(request)
        or is_cancelable_runner_workspace_operation(request.operation)
    )


def is_cancelable_runner_workspace_operation(op: str) -> bool:
    return (
        is_workspace_checkpoint_transfer_operation(op)
        or op == RunnerWorkspaceOperationCheckpoint
        or op == RunnerWorkspaceOperationPrepare
        or op == RunnerWorkspaceOperationPreviewService
        or op == RunnerWorkspaceOperationRootSettings
    )


def is_workspace_checkpoint_transfer_operation(op: str) -> bool:
    return op in (
        RunnerWorkspaceOperationCheckpointExport,
        RunnerWorkspaceOperationCheckpointRead,
        RunnerWorkspaceOperationCheckpointClose,
        RunnerWorkspaceOperationCheckpointUpload,
        RunnerWorkspaceOperationCheckpointAppend,
        RunnerWorkspaceOperationCheckpointCommit,
    )


__all__ = [
    "is_cancelable_runner_workspace_operation",
    "is_workspace_checkpoint_transfer_operation",
    "runner_workspace_request_cancel_with_caller",
    "runner_workspace_request_is_browser_preview",
    "runner_workspace_request_is_file_operation",
    "runner_workspace_request_reads_git",
]