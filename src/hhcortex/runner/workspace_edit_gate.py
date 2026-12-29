"""Runner-local workspace fences."""

from __future__ import annotations

import json
import os
import threading

from hhcortex.domain.constants import (
    RunnerWorkspaceLayoutShared,
    WorkspaceErrorBusy,
    WorkspaceErrorTerminalActive,
)
from hhcortex.domain.models import RunnerWorkspaceRequest, RunnerWorkspaceResponse

from .workspace_roots import relative_workspace_owner


class WorkspaceBusyError(Exception):
    pass


def new_workspace_busy_error(message: str) -> WorkspaceBusyError:
    return WorkspaceBusyError(message)


def is_workspace_busy_error(err: BaseException | None) -> bool:
    return isinstance(err, WorkspaceBusyError)


def workspace_busy_response(message: str) -> RunnerWorkspaceResponse:
    return RunnerWorkspaceResponse(status=409, code=WorkspaceErrorBusy, error=message)


def workspace_terminal_active_response(message: str) -> RunnerWorkspaceResponse:
    return RunnerWorkspaceResponse(status=409, code=WorkspaceErrorTerminalActive, error=message)


class WorkspaceGate:
    """Reentrant-like read/write gate with reader-writer semantics."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    def try_rlock(self) -> bool:
        with self._cond:
            if self._writer or self._waiting_writers:
                return False
            self._readers += 1
            return True

    def rlock(self) -> None:
        with self._cond:
            while self._writer or self._waiting_writers:
                self._cond.wait()
            self._readers += 1

    def unlock(self) -> None:
        with self._cond:
            if self._readers > 0:
                self._readers -= 1
            elif self._writer:
                self._writer = False
            else:
                raise RuntimeError("unlock of unlocked workspace gate")
            self._cond.notify_all()

    def try_lock(self) -> bool:
        with self._cond:
            if self._writer or self._readers > 0:
                return False
            self._writer = True
            return True

    def lock(self) -> None:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1

    def rlock_ctx(self) -> _GateRead:
        return _GateRead(self)


class _GateRead:
    def __init__(self, gate: WorkspaceGate) -> None:
        self.gate = gate

    def release(self) -> None:
        self.gate.unlock()


def workspace_gate(daemon, key: str) -> WorkspaceGate:
    gates = getattr(daemon, "workspace_gates", None)
    if gates is None:
        gates = {}
        daemon.workspace_gates = gates
    lock = getattr(daemon, "_workspace_gates_lock", None)
    if lock is None:
        lock = threading.Lock()
        daemon._workspace_gates_lock = lock
    with lock:
        gate = gates.get(key)
        if gate is None:
            gate = WorkspaceGate()
            gates[key] = gate
        return gate


def request_gate_key(request: RunnerWorkspaceRequest) -> str:
    if request.workspace_layout == RunnerWorkspaceLayoutShared and request.workspace_run_id:
        return request.workspace_run_id.strip()
    return (request.run_id or "").strip()


def request_gate(daemon, request: RunnerWorkspaceRequest) -> WorkspaceGate:
    return workspace_gate(daemon, request_gate_key(request))


def task_gate_key(daemon, task) -> str:
    workspace = (task.workspace or "").strip()
    if os.path.isabs(workspace):
        try:
            root = os.path.abspath(daemon.cfg.default_workspace_root)
            workspace = os.path.relpath(workspace, root)
        except (OSError, ValueError):
            pass
    owner = relative_workspace_owner(workspace)
    if owner:
        return owner
    return task.run_id


def _wire_payload(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (bytes, bytearray)):
        import base64

        return base64.b64encode(bytes(value)).decode("ascii")
    if hasattr(value, "to_wire"):
        return _wire_payload(value.to_wire())
    if isinstance(value, dict):
        return {key: _wire_payload(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_wire_payload(item) for item in value]
    if hasattr(value, "__dataclass_fields__"):
        import dataclasses

        return _wire_payload({f.name: getattr(value, f.name, None) for f in dataclasses.fields(value)})
    return value


def runner_workspace_payload(value) -> RunnerWorkspaceResponse:
    payload = _wire_payload(value)
    try:
        json.dumps(payload, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        return RunnerWorkspaceResponse(error=str(exc), status=500)
    return RunnerWorkspaceResponse(payload=payload, status=200)


def payload_bytes(response: RunnerWorkspaceResponse) -> bytes | None:
    payload = response.payload
    if payload is None:
        return None
    if isinstance(payload, bytes):
        return payload
    if hasattr(payload, "to_wire"):
        return json.dumps(payload.to_wire(), ensure_ascii=False).encode("utf-8")
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


__all__ = [
    "WorkspaceBusyError",
    "WorkspaceGate",
    "is_workspace_busy_error",
    "new_workspace_busy_error",
    "request_gate",
    "request_gate_key",
    "runner_workspace_payload",
    "task_gate_key",
    "workspace_busy_response",
    "workspace_gate",
    "workspace_terminal_active_response",
]