"""Workspace environment preparation receipts and replay.

Receipts record only rebuild
scripts that previously completed for the exact sandbox environment; they never
replay business nodes.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain.constants import ExecutionScopeRepositories, ExecutionScopeRun
from hhcortex.domain.models import RepositoryContext, RunnerSandboxSpec, TelemetryEvent, WorkflowDefinition
from hhcortex.domain.workflow import validate_workflow_preparation

from .managed_files import from_slash, maybe_await, read_workspace_file, to_slash

PREPARATION_OUTPUT_LIMIT = 32 << 10
PREPARATION_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
PREPARATION_SECRET_KEY = re.compile(r"(?i)(api[_-]?key|token|secret|password|passwd|authorization|credential)")
PREPARATION_SECRET_ASSIGNMENT = re.compile(
    r"""(?i)(\b[\w.-]*(?:api[_-]?key|token|secret|password|passwd|authorization)[\w.-]*["']?\s*[=:]\s*)"""
    r"""(?:"[^"]*"|'[^']*'|(?:Bearer\s+)?[^\s,;]+)"""
)
PREPARATION_URL_CREDENTIALS = re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@")

preparationOutputLimit = PREPARATION_OUTPUT_LIMIT


@dataclass
class WorkspacePreparationStep:
    node_id: str = ""
    name: str = ""
    status: str = ""
    error: str = ""
    output: str = ""
    finished_at: str = ""
    fingerprint: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"nodeId": self.node_id, "name": self.name, "status": self.status}
        if self.error:
            out["error"] = self.error
        if self.output:
            out["output"] = self.output
        if self.finished_at:
            out["finishedAt"] = self.finished_at
        if self.fingerprint:
            out["fingerprint"] = self.fingerprint
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkspacePreparationStep:
        if not isinstance(data, dict):
            return cls()
        return cls(
            node_id=str(data.get("nodeId") or ""),
            name=str(data.get("name") or ""),
            status=str(data.get("status") or ""),
            error=str(data.get("error") or ""),
            output=str(data.get("output") or ""),
            finished_at=str(data.get("finishedAt") or ""),
            fingerprint=str(data.get("fingerprint") or ""),
        )


@dataclass
class WorkspacePreparationStatus:
    status: str = "unprepared"
    step_name: str = ""
    error: str = ""
    steps: list[WorkspacePreparationStep] = field(default_factory=list)
    updated_at: str = ""
    environment: str = ""
    replay_blocked: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"status": self.status}
        if self.step_name:
            out["stepName"] = self.step_name
        if self.error:
            out["error"] = self.error
        out["steps"] = [step.to_wire() for step in self.steps]
        if self.updated_at:
            out["updatedAt"] = self.updated_at
        if self.environment:
            out["environment"] = self.environment
        if self.replay_blocked:
            out["replayBlocked"] = True
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkspacePreparationStatus:
        state = cls(status="unprepared", steps=[])
        if not isinstance(data, dict):
            return state
        state.status = str(data.get("status") or "")
        state.step_name = str(data.get("stepName") or "")
        state.error = str(data.get("error") or "")
        raw_steps = data.get("steps")
        if isinstance(raw_steps, list):
            state.steps = [WorkspacePreparationStep.from_wire(item) for item in raw_steps]
        elif raw_steps is None:
            state.steps = []
        state.updated_at = str(data.get("updatedAt") or "")
        state.environment = str(data.get("environment") or "")
        state.replay_blocked = bool(data.get("replayBlocked") or False)
        return state


def _now_utc() -> str:
    now = dt.datetime.now(dt.UTC)
    if now.microsecond:
        return now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def preparation_scope_elements(*scope: str) -> list[str]:
    elements = ["workspace-preparation"]
    if scope and scope[0] != "":
        digest = hashlib.sha256(scope[0].encode("utf-8")).hexdigest()
        elements.append(digest)
    return elements


def read_workspace_preparation_status(root: str, *scope: str) -> WorkspacePreparationStatus:
    state = WorkspacePreparationStatus(status="unprepared", steps=[])
    target = os.path.join(
        root, ".agentflow", *[from_slash(part) for part in preparation_scope_elements(*scope)], "state.json"
    )
    try:
        raw = read_workspace_file(root, target)
    except (OSError, RuntimeError, ValueError):
        return state
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return state
    parsed = WorkspacePreparationStatus.from_wire(data)
    if not parsed.status:
        parsed.status = state.status
    if not isinstance(data, dict) or "steps" not in data:
        parsed.steps = []
    return parsed


async def save_workspace_preparation_status(
    root: str, state: WorkspacePreparationStatus, *scope: str
) -> None:
    from .materialize import ensure_control_directory

    directory = ensure_control_directory(root, *preparation_scope_elements(*scope))
    raw = json.dumps(state.to_wire(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    fd, temp_path = tempfile.mkstemp(prefix=".state-", dir=directory)
    try:
        os.chmod(temp_path, 0o600)
        with os.fdopen(fd, "wb", closefd=True) as handle:
            handle.write(raw)
        os.replace(temp_path, os.path.join(directory, "state.json"))
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def workspace_preparation_workflow(wf: WorkflowDefinition) -> WorkflowDefinition:
    if wf.collaboration_mode == "group" and wf.sop_checkpoint is not None:
        snapshot = copy.copy(wf.sop_checkpoint.workflow)
        if snapshot.sandbox_snapshot is None:
            snapshot.sandbox_snapshot = wf.sandbox_snapshot
        return snapshot
    return wf


def _preparation_nodes(wf: WorkflowDefinition) -> list[Any]:
    wf = workspace_preparation_workflow(wf)
    nodes: dict[str, Any] = {}
    for node in wf.nodes:
        nodes[node.id] = node
    done: dict[str, bool] = {}
    ordered: list[Any] = []
    while len(done) < len(nodes):
        progress = False
        for node in wf.nodes:
            if done.get(node.id):
                continue
            blocked = False
            for edge in wf.edges:
                if edge.target == node.id:
                    if edge.source not in nodes:
                        raise RuntimeError(f"工作区重建步骤依赖不存在的节点 {edge.source}")
                    if not done.get(edge.source):
                        blocked = True
            if blocked:
                continue
            done[node.id] = True
            progress = True
            if node.run_on_workspace_rebuild:
                ordered.append(node)
        if not progress:
            raise RuntimeError("工作区重建步骤存在循环依赖")
    return ordered


def preparation_nodes(wf: WorkflowDefinition) -> list[Any]:
    try:
        return _preparation_nodes(wf)
    except RuntimeError:
        return []


def _wire_field(value: Any) -> Any:
    if value is None:
        return None
    if hasattr(value, "to_wire"):
        return value.to_wire()
    if isinstance(value, list):
        return [_wire_field(item) for item in value]
    if isinstance(value, dict):
        return {key: _wire_field(item) for key, item in value.items()}
    return value


def preparation_fingerprint(
    node: Any,
    repositories: list[RepositoryContext],
    snapshot: RunnerSandboxSpec | None,
) -> str:
    raw = json.dumps(
        {
            "Node": _wire_field(node),
            "Repos": _wire_field(repositories),
            "Sandbox": _wire_field(snapshot),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def preparation_quote(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


def _attr(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        if hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
    return default


def _secret_strings(sb: Any) -> list[str]:
    secrets: list[str] = []
    if sb is None:
        return secrets
    credentials = _attr(sb, "credentials", "_credentials")
    if credentials is not None:
        for container in (
            _attr(credentials, "code_buddy", "codebuddy", "CodeBuddy"),
            _attr(credentials, "codex", "Codex"),
            _attr(credentials, "claude_code", "claudecode", "ClaudeCode"),
        ):
            if container is not None:
                secrets.append(str(_attr(container, "api_key", "apiKey", "APIKey", default="") or ""))
        git_creds = _attr(credentials, "git_http_credentials", "gitHTTPCredentials", default=None)
        if isinstance(git_creds, dict):
            git_creds = list(git_creds.values())
        for credential in git_creds or []:
            secrets.append(str(_attr(credential, "token", "Token", default="") or ""))
        extra = _attr(credentials, "extra", "Extra", default=None)
        if isinstance(extra, dict):
            secrets.extend(str(value or "") for value in extra.values())
        elif isinstance(extra, list):
            secrets.extend(str(value or "") for value in extra)
        servers = _attr(credentials, "mcp_servers", "mcpServers", "MCPServers", default=None)
        if isinstance(servers, dict):
            servers = list(servers.values())
        for server in servers or []:
            headers = _attr(server, "headers", "Headers", default=None) or {}
            for value in headers.values():
                value = str(value or "")
                secrets.append(value)
                if value.lower().startswith("bearer "):
                    secrets.append(value[len("bearer "):])
            environment = _attr(server, "environment", "Environment", default=None) or {}
            for key, value in environment.items():
                if PREPARATION_SECRET_KEY.search(str(key)):
                    secrets.append(str(value or ""))
    isolation: dict[str, str] = {}
    try:
        from .sandbox_manager import sandbox_isolation_env

        isolation = sandbox_isolation_env(sb) or {}
    except Exception:
        candidate = _attr(sb, "isolation_env", "isolationEnv", default=None)
        if isinstance(candidate, dict):
            isolation = candidate
    for key, value in isolation.items():
        if PREPARATION_SECRET_KEY.search(str(key)):
            secrets.append(str(value or ""))
    return secrets


def _valid_utf8(text: str) -> str:
    return re.sub(r"[\ud800-\udfff]", "\ufffd", text)


def redact_preparation_output(sb: Any, output: str) -> str:
    secrets = []
    for secret in _secret_strings(sb):
        secrets.append(secret.strip())
    secrets.sort(key=len, reverse=True)
    for secret in secrets:
        if secret != "":
            output = output.replace(secret, "[redacted]")
    output = PREPARATION_ANSI.sub("", output)
    output = PREPARATION_SECRET_ASSIGNMENT.sub(r"\1[redacted]", output)
    output = PREPARATION_URL_CREDENTIALS.sub(r"\1[redacted]@", output)
    return _valid_utf8(output)


def tail_at_rune_boundary(s: str, limit: int) -> str:
    raw = s.encode("utf-8", "surrogatepass")
    if len(raw) <= limit:
        return s
    limit = max(limit, 0)
    start = len(raw) - limit
    while start < len(raw) and (raw[start] & 0xC0) == 0x80:
        start += 1
    return raw[start:].decode("utf-8", "replace")


def preparation_failure_detail(output: str) -> str:
    output = output.strip()
    lines: list[str] = []
    for line in output.split("\n"):
        line = line.strip()
        if line == "" or line.lower().startswith("usage:") or line.count(" [--") >= 2:
            continue
        lines.append(line)
    if len(lines) > 8:
        lines = lines[-8:]
    output = "\n".join(lines)
    limit = 2 << 10
    if len(output.encode("utf-8")) > limit:
        prefix = "…\n"
        output = prefix + tail_at_rune_boundary(output, limit - len(prefix.encode("utf-8")))
    return output


def preparation_command(node: Any, repo: RepositoryContext | None) -> str:
    script = node.script
    if node.type == "command":
        script = node.command
    if node.script_language == "python" and node.type != "command":
        script = "python3 -c " + preparation_quote(script)
    scope = node.execution_scope
    if scope == "":
        scope = ExecutionScopeRun
    prefix = (
        'export AGENTFLOW_WORKSPACE="$PWD"\n'
        "export AGENTFLOW_EXECUTION_SCOPE=" + preparation_quote(scope) + "\n"
    )
    if repo is not None:
        prefix += (
            "export AGENTFLOW_REPOSITORY_ID=" + preparation_quote(repo.repository_id) + "\n"
            "export AGENTFLOW_REPOSITORY_NAME=" + preparation_quote(repo.name) + "\n"
            "export AGENTFLOW_REPOSITORY_DIR=" + preparation_quote(repo.workspace_dir) + "\n"
            "cd -- " + preparation_quote(repo.workspace_dir) + " || exit $?\n"
        )
    return prefix + script


class _FallbackCommandSpec:
    def __init__(self, **kwargs: Any) -> None:
        for key, value in kwargs.items():
            setattr(self, key, value)


def _make_command_spec(**kwargs: Any) -> Any:
    try:
        from .core import CommandSpec

        return CommandSpec(**kwargs)
    except Exception:
        return _FallbackCommandSpec(**kwargs)


def _ctx_cancelled(ctx: Any) -> BaseException | None:
    if ctx is None:
        return None
    cancelled = getattr(ctx, "cancelled", False)
    if callable(cancelled):
        if cancelled():
            return RuntimeError("context canceled")
    elif cancelled:
        return RuntimeError("context canceled")
    check = getattr(ctx, "check", None)
    if callable(check):
        err = check()
        if err is not None:
            return err if isinstance(err, BaseException) else RuntimeError(str(err))
    return None


async def _exec_sandbox(ctx: Any, sb: Any, spec: Any) -> tuple[str, BaseException | None]:
    exec_fn = getattr(sb, "exec", None)
    if exec_fn is None:
        return "", RuntimeError("sandbox does not support exec")
    try:
        result = exec_fn(ctx, spec, None)
        result = await maybe_await(result)
    except BaseException as exc:
        return "", exc
    if isinstance(result, tuple):
        raw = result[0] if len(result) > 0 else ""
        err = result[1] if len(result) > 1 else None
        if err is not None and not isinstance(err, BaseException):
            err = RuntimeError(str(err))
        return str(raw or ""), err
    if result is None:
        return "", None
    if isinstance(result, str):
        return result, None
    raw = _attr(result, "output", "stdout", default="")
    err = _attr(result, "error", "err", default=None)
    if err is not None and not isinstance(err, BaseException):
        err = RuntimeError(str(err))
    return str(raw or ""), err


async def ensure_workspace_preparation(
    ctx: Any,
    sb: Any,
    wf: WorkflowDefinition,
    repositories: list[RepositoryContext],
    sink: Callable[[TelemetryEvent], None] | None,
) -> tuple[WorkspacePreparationStatus, BaseException | None]:
    try:
        wf = workspace_preparation_workflow(wf)
        nodes = _preparation_nodes(wf)
        validate_workflow_preparation(wf)
    except BaseException as exc:
        state = WorkspacePreparationStatus(status="failed", error=str(exc), steps=[])
        return state, exc
    try:
        from .workspace_terminal_sandbox import sandbox_environment_identity

        epoch = await sandbox_environment_identity(ctx, sb)
    except BaseException as exc:
        state = WorkspacePreparationStatus(status="failed", error=str(exc), steps=[])
        return state, exc
    try:
        from .git_isolation import restore_legacy_workspace_agent_config

        await restore_legacy_workspace_agent_config(ctx, sb.workspace, repositories)
    except BaseException as exc:
        state = WorkspacePreparationStatus(status="failed", error=str(exc), steps=[])
        return state, exc
    old = read_workspace_preparation_status(sb.workspace, sb.id())
    prior: dict[str, WorkspacePreparationStep] = {}
    if old.environment == epoch:
        for step in old.steps:
            prior[step.node_id] = step
    state = WorkspacePreparationStatus(
        status="preparing", steps=[], environment=epoch, updated_at=_now_utc()
    )
    if old.environment == epoch:
        state.steps = [
            WorkspacePreparationStep(
                node_id=s.node_id,
                name=s.name,
                status=s.status,
                error=s.error,
                output=s.output,
                finished_at=s.finished_at,
                fingerprint=s.fingerprint,
            )
            for s in old.steps
        ]

    def set_step(step: WorkspacePreparationStep) -> int:
        for index, existing in enumerate(state.steps):
            if existing.node_id == step.node_id:
                state.steps[index] = step
                return index
        state.steps.append(step)
        return len(state.steps) - 1

    async def fail(err: BaseException) -> tuple[WorkspacePreparationStatus, BaseException]:
        state.status = "failed"
        state.error = str(err)
        state.updated_at = _now_utc()
        try:
            await save_workspace_preparation_status(sb.workspace, state, sb.id())
        except BaseException:
            pass
        return state, err

    def emit(node: Any, status: str, message: str) -> None:
        if sink is not None:
            sink(
                TelemetryEvent(
                    category="workspace",
                    name="workspace.preparation." + status,
                    message=message,
                    attributes={"preparationNodeId": node.id, "preparationNodeName": node.name},
                )
            )

    for node in nodes:
        ctx_err = _ctx_cancelled(ctx)
        if ctx_err is not None:
            return await fail(ctx_err)
        fingerprint = preparation_fingerprint(node, repositories, wf.sandbox_snapshot)
        cached = prior.get(node.id)
        if old.environment == epoch and (old.status == "ready" or old.replay_blocked) and (
            cached is None or cached.fingerprint == ""
        ):
            message = (
                f"当前环境缺少已完成脚本 {node.name} 的执行记录；为避免重复操作，请从该节点正常重跑，或重建工作区后再恢复"
            )
            state.replay_blocked = True
            set_step(
                WorkspacePreparationStep(
                    node_id=node.id, name=node.name, status="unprepared", error=message
                )
            )
            return await fail(RuntimeError(message))
        if cached is not None and cached.status == "ready" and cached.fingerprint == fingerprint:
            set_step(cached)
            continue
        step = WorkspacePreparationStep(
            node_id=node.id, name=node.name, status="preparing", fingerprint=fingerprint
        )
        at = set_step(step)
        state.step_name = node.name
        state.updated_at = _now_utc()
        try:
            await save_workspace_preparation_status(sb.workspace, state, sb.id())
        except BaseException as exc:
            return await fail(exc)
        emit(node, "started", "正在恢复工作区环境：" + node.name)
        output = ""

        async def execute(
            repo: RepositoryContext | None, current: Any = node
        ) -> BaseException | None:
            nonlocal output
            spec = _make_command_spec(
                argv=["sh", "-lc", preparation_command(current, repo)],
                provider="script",
                credential_bindings=["git", "mcp"],
            )
            credential_env = getattr(current, "credential_env", None) or {}
            if credential_env:
                snapshot_fn = getattr(sb, "credential_snapshot", None)
                if snapshot_fn is None:
                    snapshot_fn = getattr(sb, "CredentialSnapshot", None)
                if callable(snapshot_fn):
                    from .run_credentials_extra import command_spec_with_credential_env

                    try:
                        spec = command_spec_with_credential_env(spec, credential_env, snapshot_fn())
                    except BaseException as exc:
                        return exc
                else:
                    bindings = list(getattr(spec, "credential_bindings", None) or [])
                    bindings.append("extra")
                    spec.credential_bindings = bindings
                    spec.extra_credential_env = dict(credential_env)
            raw, exec_err = await _exec_sandbox(ctx, sb, spec)
            output = tail_at_rune_boundary(output + redact_preparation_output(sb, raw), PREPARATION_OUTPUT_LIMIT)
            return exec_err

        err: BaseException | None
        if node.execution_scope == ExecutionScopeRepositories:
            if not repositories:
                err = RuntimeError(f"重建步骤 {node.name} 需要代码仓库")
            else:
                err = None
                for repo in repositories:
                    err = await execute(repo)
                    if err is not None:
                        break
        else:
            err = await execute(None)
        state.steps[at].output = output
        state.steps[at].finished_at = _now_utc()
        if err is not None:
            state.steps[at].status = "failed"
            failure: BaseException = RuntimeError(f"恢复工作区 {node.name}：{err}")
            detail = preparation_failure_detail(output)
            if detail != "":
                failure = RuntimeError(f"{failure}\n{detail}")
            state.steps[at].error = str(failure)
            emit(node, "failed", "工作区环境恢复失败：" + node.name)
            return await fail(failure)
        state.steps[at].status = "ready"
        emit(node, "completed", "工作区环境恢复完成：" + node.name)
    state.status = "ready"
    state.step_name = ""
    state.updated_at = _now_utc()
    try:
        await save_workspace_preparation_status(sb.workspace, state, sb.id())
    except BaseException as exc:
        return await fail(exc)
    return state, None


async def record_workspace_preparation(
    ctx: Any,
    sb: Any,
    wf: WorkflowDefinition,
    repositories: list[RepositoryContext],
    node_id: str,
    output: str,
) -> tuple[WorkspacePreparationStatus, BaseException | None]:
    wf = workspace_preparation_workflow(wf)
    selected = None
    for node in wf.nodes:
        if node.id == node_id and node.run_on_workspace_rebuild:
            selected = node
            break
    if selected is None:
        err = RuntimeError(f"节点 {node_id} 未启用工作区重建执行")
        return WorkspacePreparationStatus(), err
    if selected.type not in ("script", "command"):
        err = RuntimeError("工作区重建节点必须为脚本")
        return WorkspacePreparationStatus(), err
    try:
        from .workspace_terminal_sandbox import read_sandbox_environment_identity

        epoch = await read_sandbox_environment_identity(ctx, sb)
    except BaseException as exc:
        return WorkspacePreparationStatus(), exc
    state = read_workspace_preparation_status(sb.workspace, sb.id())
    if state.environment != epoch:
        state = WorkspacePreparationStatus(steps=[], environment=epoch)
    raw = output.encode("utf-8")
    if len(raw) > PREPARATION_OUTPUT_LIMIT:
        output = raw[:PREPARATION_OUTPUT_LIMIT].decode("utf-8", "ignore")
    step = WorkspacePreparationStep(
        node_id=node_id,
        name=selected.name,
        status="ready",
        output=output,
        fingerprint=preparation_fingerprint(selected, repositories, wf.sandbox_snapshot),
        finished_at=_now_utc(),
    )
    replaced = False
    for index, existing in enumerate(state.steps):
        if existing.node_id == node_id:
            state.steps[index] = step
            replaced = True
            break
    if not replaced:
        state.steps.append(step)
    state.status = "ready"
    state.step_name = ""
    state.error = ""
    state.replay_blocked = False
    state.updated_at = _now_utc()
    try:
        await save_workspace_preparation_status(sb.workspace, state, sb.id())
    except BaseException as exc:
        return state, exc
    return state, None


def workspace_preparation_trivial(wf: WorkflowDefinition) -> bool:
    try:
        nodes = _preparation_nodes(workspace_preparation_workflow(wf))
    except RuntimeError:
        return False
    return len(nodes) == 0


def workspace_preparation_reusable(
    state: WorkspacePreparationStatus,
    wf: WorkflowDefinition,
    repositories: list[RepositoryContext],
    epoch: str,
) -> bool:
    wf = workspace_preparation_workflow(wf)
    if state.status != "ready" or state.environment != epoch:
        return False
    try:
        nodes = _preparation_nodes(wf)
    except RuntimeError:
        return False
    cached = {step.node_id: step for step in state.steps}
    for node in nodes:
        step = cached.get(node.id)
        if (
            step is None
            or step.status != "ready"
            or step.fingerprint != preparation_fingerprint(node, repositories, wf.sandbox_snapshot)
        ):
            return False
    return True


def public_workspace_preparation_status(state: WorkspacePreparationStatus) -> WorkspacePreparationStatus:
    steps = [
        WorkspacePreparationStep(
            node_id=step.node_id,
            name=step.name,
            status=step.status,
            error=step.error,
            output="",
            finished_at=step.finished_at,
            fingerprint="",
        )
        for step in state.steps
    ]
    return WorkspacePreparationStatus(
        status=state.status,
        step_name=state.step_name,
        error=state.error,
        steps=steps,
        updated_at=state.updated_at,
        environment="",
        replay_blocked=False,
    )


_ = to_slash

__all__ = [
    "PREPARATION_OUTPUT_LIMIT",
    "WorkspacePreparationStatus",
    "WorkspacePreparationStep",
    "ensure_workspace_preparation",
    "preparation_command",
    "preparation_failure_detail",
    "preparation_fingerprint",
    "preparation_nodes",
    "preparation_quote",
    "preparation_scope_elements",
    "public_workspace_preparation_status",
    "read_workspace_preparation_status",
    "record_workspace_preparation",
    "redact_preparation_output",
    "save_workspace_preparation_status",
    "tail_at_rune_boundary",
    "workspace_preparation_reusable",
    "workspace_preparation_trivial",
    "workspace_preparation_workflow",
]