"""Runner task artifact transfer endpoints."""

from __future__ import annotations

import datetime as dt
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .runs_helpers import path_param, subrepo


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _lease_valid(task: Any, runner_id: str, now: dt.datetime) -> bool:
    lease_owner = str(getattr(task, "lease_owner", "") or "")
    lease_until = getattr(task, "lease_until", None)
    if lease_owner != runner_id or lease_until is None:
        return False
    if isinstance(lease_until, dt.datetime):
        if lease_until.tzinfo is None:
            lease_until = lease_until.replace(tzinfo=dt.UTC)
        return lease_until > now
    return False


def _in_workspace(path: str) -> bool:
    try:
        from hhcortex.domain.runner import safe_workspace_rel_path

        return bool(safe_workspace_rel_path(path))
    except Exception:
        return path != "" and "\\" not in path and not path.startswith("/")


def _output_blob_id(task_id: str, path: str) -> str:
    try:
        from hhcortex.domain.ids import runner_output_blob_id

        return str(runner_output_blob_id(task_id, path))
    except Exception:
        return f"runner-output:{task_id}:{path}"


def _issue_asset_prefixes() -> tuple[str, str]:
    return ("issue-attachment:", "issue-image:")


def _too_large_error_text() -> str:
    try:
        from hhcortex.domain.ids import ErrArtifactTooLarge

        return str(ErrArtifactTooLarge)
    except Exception:
        return "artifact exceeds the file size limit"


def _max_artifact_bytes() -> int:
    try:
        from hhcortex.domain import constants

        return int(constants.MaxSOPArtifactBytes)
    except Exception:
        return 20 * 1024 * 1024


class RunnerArtifactsMixin:
    async def artifact_transfer_task(self, request: Request, runner_id: str) -> tuple[Any, Any]:
        """Return ``(task, None)`` or ``(None, error_response)``."""
        task_id = path_param(request, "id")
        runners = subrepo(self, "runners")
        task = None
        if runners is not None:
            getter = getattr(runners, "runner_task", None)
            if callable(getter):
                task = await gh.await_maybe(getter(task_id))
        if task is None or not _lease_valid(task, runner_id, _utc_now()):
            return None, gh.json_response({"error": "task lease lost"}, 409)
        invocation = getattr(task, "invocation", None)
        if (
            str(getattr(task, "run_id", "") or "") == ""
            or invocation is None
            or not bool(getattr(invocation, "artifact_transfer", False))
        ):
            return None, gh.json_response({"error": "file transfer is not enabled for this task"}, 400)
        return task, None

    async def runner_task_output_file(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        task, error = await self.artifact_transfer_task(request, str(runner.id))
        if error is not None:
            return error
        invocation = task.invocation
        outputs = list(getattr(invocation, "output_files", None) or [])
        path = gh.query(request, "path")
        if not _in_workspace(path) or path not in outputs:
            return gh.json_response({"error": "file is not an output of this task"}, 400)
        limit = _max_artifact_bytes()
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > limit:
                    return gh.json_response({"error": _too_large_error_text()}, 413)
            except ValueError:
                pass
        body = await request.body()
        if len(body) > limit:
            return gh.json_response({"error": _too_large_error_text()}, 413)
        runs = subrepo(self, "runs")
        try:
            blob = await gh.await_maybe(
                runs.save_artifact_blob(task.run_id, _output_blob_id(task.id, path), body)
            )
        except Exception as exc:
            status = 413 if _is_too_large(exc) else 500
            return gh.json_response({"error": str(exc)}, status)
        return gh.json_response(blob, 200)

    async def runner_task_input_file(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        task, error = await self.artifact_transfer_task(request, str(runner.id))
        if error is not None:
            return error
        path = gh.query(request, "path")
        invocation = task.invocation
        attachment_prefix, image_prefix = _issue_asset_prefixes()
        runs = subrepo(self, "runs")
        for item in getattr(invocation, "inputs", None) or []:
            if str(getattr(item, "path", "") or "") != path:
                continue
            artifact_id = str(getattr(item, "artifact_id", "") or "")
            if artifact_id == "":
                continue
            issue_attachment = artifact_id.startswith(attachment_prefix)
            issue_image = artifact_id.startswith(image_prefix)
            if issue_attachment or issue_image:
                asset_id = (
                    artifact_id[len(image_prefix) :]
                    if issue_image
                    else artifact_id[len(attachment_prefix) :]
                )
                try:
                    asset = await gh.await_maybe(runs.run_issue_asset(task.run_id, asset_id, issue_image))
                except Exception as exc:
                    if _is_not_found(exc):
                        return gh.json_response({"error": "task issue attachment not found"}, 404)
                    return gh.json_response({"error": "read task issue attachment"}, 500)
                if asset is None:
                    return gh.json_response({"error": "task issue attachment not found"}, 404)
                return Response(
                    content=bytes(getattr(asset, "data", b"") or b""),
                    status_code=200,
                    media_type="application/octet-stream",
                )
            try:
                art, body = await gh.await_maybe(runs.open_artifact_content(task.run_id, artifact_id))
            except Exception as exc:
                return gh.json_response({"error": "read task input artifact: " + str(exc)}, 500)
            data = body if isinstance(body, (bytes, bytearray, memoryview)) else bytes(body or b"")
            headers = {"Content-Length": str(int(getattr(art, "size", len(data)) or len(data)))}
            return Response(
                content=bytes(data),
                status_code=200,
                media_type="application/octet-stream",
                headers=headers,
            )
        return gh.json_response({"error": "file is not an input of this task"}, 404)

    async def validate_runner_output_transfer(self, request: Request, runner_id: str, outputs: Any) -> Any:
        """Return ``None`` when valid, else the error response."""
        task, error = await self.artifact_transfer_task(request, runner_id)
        if error is not None:
            return error
        invocation = task.invocation
        output_files = list(getattr(invocation, "output_files", None) or [])
        for path in (getattr(outputs, "file_errors", None) or {}):
            if path not in output_files:
                return gh.json_response({"error": "invalid output file error path"}, 400)
        runs = subrepo(self, "runs")
        for path, claimed in (getattr(outputs, "file_blobs", None) or {}).items():
            blob_id = _output_blob_id(task.id, path)
            if not _in_workspace(path) or path not in output_files or str(getattr(claimed, "id", "")) != blob_id:
                return gh.json_response({"error": "invalid uploaded output file reference"}, 400)
            try:
                stored = await gh.await_maybe(runs.artifact_blob(task.run_id, blob_id))
            except Exception as exc:
                if _is_not_found(exc):
                    stored = None
                else:
                    return gh.json_response({"error": "verify uploaded output file: " + str(exc)}, 500)
            if stored is None or not _blob_equal(stored, claimed):
                return gh.json_response(
                    {"error": "uploaded output file does not match its stored reference"}, 400
                )
        return None


def _is_too_large(exc: BaseException) -> bool:
    text = str(exc)
    return "artifact exceeds the file size limit" in text or type(exc).__name__ == "DomainError" and "artifact" in text


def _is_not_found(exc: BaseException) -> bool:
    return isinstance(exc, LookupError) or "not found" in str(exc).lower()


def _blob_equal(left: Any, right: Any) -> bool:
    return (
        str(getattr(left, "id", "")) == str(getattr(right, "id", ""))
        and int(getattr(left, "size", 0) or 0) == int(getattr(right, "size", 0) or 0)
        and str(getattr(left, "sha256", "")) == str(getattr(right, "sha256", ""))
    )


__all__ = ["RunnerArtifactsMixin"]