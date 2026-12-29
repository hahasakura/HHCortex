"""Compile and render agent hooks for provider CLIs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from dataclasses import dataclass
from typing import Any

from hhcortex.domain.constants import ExecutionScopeRepositories, ExecutionScopeRun
from hhcortex.gofmt import go_quote

from .identifier import safe_id


@dataclass
class compiled_hook:
    event: str = ""
    matcher: str = ""
    command: str = ""
    timeout_sec: int = 0


def shell_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _go_json_marshal(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def hook_execution_environment(repositories: list[Any]) -> dict[str, str]:
    targets = [
        {
            "id": getattr(r, "repository_id", ""),
            "name": getattr(r, "name", ""),
            "dir": getattr(r, "workspace_dir", getattr(r, "local_path", "")),
        }
        for r in repositories
    ]
    raw = _go_json_marshal(targets)
    return {"AGENTFLOW_REPOSITORIES_JSON": raw}


def merge_agent_hook_definitions(system_hooks: list[Any], role_hooks: list[Any]) -> list[Any]:
    merged: list[Any] = []
    seen: dict[str, str] = {}

    def append_hooks(source: str, hooks: list[Any]) -> None:
        for hook in hooks:
            hook_id = (getattr(hook, "id", "") or "").strip()
            if hook_id in seen and hook_id != "":
                raise ValueError(
                    f"hook id {go_quote(hook_id)} conflicts between {seen[hook_id]} and {source} hooks"
                )
            if hook_id != "":
                seen[hook_id] = source
            merged.append(hook)

    append_hooks("system", system_hooks)
    append_hooks("role", role_hooks)
    return merged


def normalize_hook_execution_scope(scope: str) -> str:
    if (scope or "").strip().lower() == ExecutionScopeRepositories:
        return ExecutionScopeRepositories
    return ExecutionScopeRun


def hook_wrapper_python(script_name: str, interpreter: str, provider: str, hook: Any) -> str:
    return (
        """#!/usr/bin/env python3
import json, os, shutil, subprocess, sys, tempfile, time
raw = sys.stdin.buffer.read()
try:
    payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
except Exception:
    payload = {"raw": raw[:4000].decode("utf-8", errors="replace")}
if not isinstance(payload, dict):
    payload = {"payload": payload}
payload["_agentflow_hook_id"] = """
        + go_quote(getattr(hook, "id", ""))
        + """
payload["_agentflow_hook_name"] = """
        + go_quote(getattr(hook, "name", ""))
        + """
payload["_agentflow_provider"] = """
        + go_quote(provider)
        + """
payload["_agentflow_matcher"] = """
        + go_quote(getattr(hook, "matcher", ""))
        + """
payload["_agentflow_language"] = """
        + go_quote(getattr(hook, "language", ""))
        + """
output = os.environ.get("AGENTFLOW_HOOK_OUTPUT", "")
def emit(phase, duration_ms=None, exit_code=None, stdout="", stderr="", target=None):
    if not output:
        return
    record = dict(payload)
    record["_agentflow_execution_phase"] = phase
    record["_ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if duration_ms is not None:
        record["_agentflow_duration_ms"] = duration_ms
    if exit_code is not None:
        record["_agentflow_exit_code"] = exit_code
    if stdout:
        record["_agentflow_stdout"] = stdout
    if stderr:
        record["_agentflow_stderr"] = stderr
    if target:
        record["_agentflow_repository_id"] = str(target.get("id", ""))
        record["_agentflow_repository_name"] = str(target.get("name", ""))
        record["_agentflow_repository_dir"] = str(target.get("dir", ""))
    parent = os.path.dirname(output)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(output, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\\n")
def preview(stream, limit=2000):
    stream.flush()
    stream.seek(0)
    return stream.read(limit).decode("utf-8", errors="replace").strip()
script = os.path.join(os.path.dirname(os.path.abspath(__file__)), """
        + go_quote(script_name)
        + """)
scope = """
        + go_quote(normalize_hook_execution_scope(getattr(hook, "execution_scope", "")))
        + """
workspace = os.getcwd()
targets = [{}]
if scope == "repositories":
    try:
        targets = json.loads(os.environ.get("AGENTFLOW_REPOSITORIES_JSON", "[]"))
    except Exception:
        targets = []
    if not targets:
        message = "repository-scoped hook requires at least one bound repository"
        emit("finish", 0, 2, "", message)
        print(message, file=sys.stderr)
        raise SystemExit(2)
result = None
for target in targets:
    emit("start", target=target)
    started = time.monotonic()
    with tempfile.TemporaryFile() as stdout_buffer, tempfile.TemporaryFile() as stderr_buffer:
        env = os.environ.copy()
        env["AGENTFLOW_WORKSPACE"] = workspace
        env["AGENTFLOW_EXECUTION_SCOPE"] = scope
        af_bin = env.get("AGENTFLOW_BIN") or ""
        if af_bin and os.path.isfile(af_bin) and os.access(af_bin, os.X_OK):
            env["PATH"] = os.path.dirname(os.path.abspath(af_bin)) + os.pathsep + env.get("PATH", "")
        cwd = workspace
        if scope == "repositories":
            directory = str(target.get("dir", ""))
            env["AGENTFLOW_REPOSITORY_ID"] = str(target.get("id", ""))
            env["AGENTFLOW_REPOSITORY_NAME"] = str(target.get("name", ""))
            env["AGENTFLOW_REPOSITORY_DIR"] = directory
            if directory:
                cwd = os.path.join(workspace, directory)
        try:
            result = subprocess.run(["""
        + go_quote(interpreter)
        + """, script], input=raw, stdout=stdout_buffer, stderr=stderr_buffer, cwd=cwd, env=env)
        except Exception as error:
            duration_ms = int((time.monotonic() - started) * 1000)
            emit("finish", duration_ms, 127, "", str(error), target)
            print(str(error), file=sys.stderr)
            raise
        duration_ms = int((time.monotonic() - started) * 1000)
        stdout_preview = preview(stdout_buffer)
        stderr_preview = preview(stderr_buffer)
        emit("finish", duration_ms, result.returncode, stdout_preview, stderr_preview, target)
        if scope == "run":
            stdout_buffer.seek(0)
            stderr_buffer.seek(0)
            shutil.copyfileobj(stdout_buffer, sys.stdout.buffer)
            shutil.copyfileobj(stderr_buffer, sys.stderr.buffer)
        elif result.returncode != 0:
            stderr_buffer.seek(0)
            shutil.copyfileobj(stderr_buffer, sys.stderr.buffer)
    if result.returncode != 0:
        break
raise SystemExit(result.returncode)
"""
    )


def materialize_agent_hooks(
    workspace: str,
    config_root: str,
    agent_rel: str,
    provider: str,
    hooks: list[Any],
) -> list[compiled_hook]:
    from .managed_files import write_managed_file

    if not hooks:
        return []
    root = os.path.join(config_root, "hooks")
    os.makedirs(root, mode=0o700, exist_ok=True)
    compiled: list[compiled_hook] = []
    for hook in hooks:
        ext = ".sh"
        interpreter = "sh"
        if getattr(hook, "language", "") == "python":
            ext = ".py"
            interpreter = "python3"
        name = safe_id(getattr(hook, "id", ""))
        if name == "":
            raise ValueError(f"invalid hook id {go_quote(getattr(hook, 'id', ''))}")
        file_path = os.path.join(root, name + ext)
        body = getattr(hook, "script", "") or ""
        if not body.endswith("\n"):
            body += "\n"
        write_managed_file(workspace, file_path, body.encode("utf-8"), 0o700)
        wrapper_name = name + "-agentflow.py"
        wrapper = hook_wrapper_python(name + ext, interpreter, provider, hook)
        write_managed_file(workspace, os.path.join(root, wrapper_name), wrapper.encode("utf-8"), 0o700)
        base_config = os.path.basename(config_root)
        rel_path = "/".join(
            part
            for part in (agent_rel.replace("\\", "/"), "..", "config", base_config, "hooks", wrapper_name)
            if part != ""
        )
        # Match filepath.Join cleaning of ".."
        rel_clean = os.path.normpath(rel_path.replace("/", os.sep)).replace("\\", "/")
        compiled.append(
            compiled_hook(
                event=getattr(hook, "event", ""),
                matcher=getattr(hook, "matcher", ""),
                command="python3 " + shell_single_quote(rel_clean),
                timeout_sec=int(getattr(hook, "timeout_sec", 0) or 0),
            )
        )
    return compiled


def hook_settings(hooks: list[compiled_hook]) -> dict[str, Any]:
    events: dict[str, list[Any]] = {}
    for hook in hooks:
        group: dict[str, Any] = {
            "hooks": [{"type": "command", "command": hook.command, "timeout": hook.timeout_sec}]
        }
        if hook.matcher != "":
            group["matcher"] = hook.matcher
        events.setdefault(hook.event, []).append(group)
    return {"hooks": events}


def _marshal_indent(value: Any) -> bytes:
    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    text = (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return text.encode("utf-8")


def write_hook_settings(workspace: str, path: str, hooks: list[compiled_hook]) -> None:
    from .managed_files import write_managed_file

    raw = _marshal_indent(hook_settings(hooks))
    write_managed_file(workspace, path, raw, 0o600)


def merge_hook_settings(workspace: str, path: str, hooks: list[compiled_hook]) -> None:
    from .managed_files import read_workspace_file, write_managed_file

    if not hooks:
        return
    raw = read_workspace_file(workspace, path)
    try:
        settings = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(settings, dict):
        raise ValueError("cannot unmarshal into map[string]interface {}")
    events = settings.get("hooks")
    if not isinstance(events, dict):
        events = {}
        settings["hooks"] = events
    user_events = hook_settings(hooks)["hooks"]
    for event, groups in user_events.items():
        existing = events.get(event)
        if not isinstance(existing, list):
            existing = []
        events[event] = [*existing, *groups]
    merged = _marshal_indent(settings)
    write_managed_file(workspace, path, merged, 0o600)


def codex_hook_config_args(hooks: list[compiled_hook]) -> list[str]:
    if not hooks:
        return []
    grouped: dict[str, list[compiled_hook]] = {}
    order: list[str] = []
    for hook in hooks:
        if hook.event not in grouped:
            order.append(hook.event)
            grouped[hook.event] = []
        grouped[hook.event].append(hook)
    args: list[str] = []
    for event in order:
        groups: list[str] = []
        for hook in grouped[event]:
            group = (
                '{hooks=[{type="command",command='
                + go_quote(hook.command)
                + ",timeout="
                + str(hook.timeout_sec)
                + "}]"
            )
            if hook.matcher != "":
                group += ",matcher=" + go_quote(hook.matcher)
            groups.append(group + "}")
        args.extend(["-c", "hooks." + event + "=[" + ",".join(groups) + "]"])
    return args


async def start_hook_observation(ctx: Any, compiled: Any, sink: Any) -> Any:
    from hhcortex.observability import watch_hook_file

    hook_file = getattr(compiled, "hook_file", "")
    if hook_file == "" or sink is None:
        return lambda: None
    stop = asyncio.Event()

    async def runner() -> None:
        with contextlib.suppress(asyncio.CancelledError):
            result = watch_hook_file(hook_file, sink, stop=stop)
            if hasattr(result, "__await__"):
                await result

    task = asyncio.create_task(runner())

    def cancel() -> None:
        stop.set()
        if not task.done():
            task.cancel()

    return cancel