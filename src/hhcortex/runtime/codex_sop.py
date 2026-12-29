"""Codex SOP execution helpers."""

from __future__ import annotations

import copy
import json
import os
import threading
from typing import Any

from hhcortex.gofmt import go_quote

from .agent_cli_stream import _go_json_marshal, _string_value
from .codex_sop_profile import (
    CodexSOPError,
    _cmd_dir,
    _cmd_env,
    _set_cmd_dir,
    _set_cmd_env,
    codex_sop_rollout_path,
    lookup_env_slice,
    prepare_codex_sop_profile,
    valid_codex_profile_name,
)
from .codex_sop_trust import (
    codex_project_trust_target,
    codex_trust_path,
    save_codex_project_trust,
)
from .managed_files import read_workspace_file, write_managed_file

# Seatbelt already enforces the filesystem boundary. In that configuration
# codex exec's implicit "never" policy auto-approves MCP prompts. Use the
# app-server so this client can explicitly decline approvals on each turn.


class CodexSOP:
    """Noninteractive app-server turn description."""

    def __init__(
        self,
        *,
        prompt: str = "",
        resume: str = "",
        cwd: str = "",
        profile: str = "",
        thread: dict[str, Any] | None = None,
        images: list[str] | None = None,
        additional_dirs: list[str] | None = None,
        output_schema: str = "",
        output_last: str = "",
        bypass_hook_trust: bool = False,
        trust: bool = False,
    ) -> None:
        self.prompt = prompt
        self.resume = resume
        self.cwd = cwd
        self.profile = profile
        self.thread: dict[str, Any] = dict(thread) if thread is not None else {}
        self.images: list[str] = list(images) if images is not None else []
        self.additional_dirs: list[str] = (
            list(additional_dirs) if additional_dirs is not None else []
        )
        self.output_schema = output_schema
        self.output_last = output_last
        self.bypass_hook_trust = bypass_hook_trust
        self.trust = trust


def _sop_value(sop: Any, name: str, default: Any = None) -> Any:
    if isinstance(sop, dict):
        return sop.get(name, default)
    return getattr(sop, name, default)


def codex_sop_path(cwd: str, path: str) -> str:
    if os.path.isabs(path):
        return os.path.normpath(path)
    return os.path.normpath(os.path.join(cwd, path))


def prepare_codex_sop(command: Any, resume: str) -> Any:
    """Convert a Codex exec command line into an app-server command."""
    argv = list(command.argv or [])
    if len(argv) == 0:
        raise CodexSOPError("Codex command is empty")
    sop = CodexSOP(prompt=argv[-1] if len(argv) > 1 else "", resume=resume.strip())
    options = list(argv[1:-1])
    if sop.resume != "":
        options = options[: len(options) - 2]  # Prepare appended "resume", session ID.
    args = [argv[0], "app-server"]
    index = 0
    while index < len(options):
        raw = options[index]
        index += 1
        flag, sep, value = raw.partition("=")
        has_value = sep != ""
        if len(flag) > 2 and flag[:2] in ("-c", "-m", "-C", "-i", "-o", "-p"):
            flag, value, has_value = flag[:2], raw[2:], True
        if flag in ("exec", "e", "--json", "--experimental-json", "--skip-git-repo-check", "--"):
            continue
        if flag in (
            "--dangerously-bypass-approvals-and-sandbox",
            "--yolo",
            "--approve-for-me",
            "--not-so-yolo",
        ):
            continue  # All approvals for this turn are handled by the client.
        if flag == "--strict-config":
            args.append(raw)
            continue
        if flag == "--ephemeral":
            sop.thread["ephemeral"] = True
            continue
        if flag == "--dangerously-bypass-hook-trust":
            if has_value:
                raise CodexSOPError(f"Codex option {flag} does not take a value")
            sop.bypass_hook_trust = True
            continue
        if flag == "--trust":
            if has_value:
                raise CodexSOPError(f"Codex option {flag} does not take a value")
            sop.trust = True
            continue
        if flag in (
            "-c",
            "--config",
            "--enable",
            "--disable",
            "-m",
            "--model",
            "-C",
            "--cd",
            "-i",
            "--image",
            "-p",
            "--profile",
            "--add-dir",
            "--thread-source",
            "--output-schema",
            "-o",
            "--output-last-message",
            "--sandbox",
            "--color",
        ):
            if not has_value:
                if index == len(options):
                    raise CodexSOPError(f"Codex option {flag} requires a value")
                value = options[index]
                index += 1
        else:
            raise CodexSOPError(
                f"Codex option {flag} is unsupported for unattended Seatbelt execution"
            )
        if flag in ("-c", "--config", "--enable", "--disable"):
            args.extend([flag, value])
        elif flag in ("-m", "--model"):
            sop.thread["model"] = value
        elif flag in ("-C", "--cd"):
            sop.cwd = value
        elif flag in ("-p", "--profile"):
            if not valid_codex_profile_name(value):
                raise CodexSOPError(f"invalid Codex profile name {go_quote(value)}")
            sop.profile = value
        elif flag in ("-i", "--image"):
            sop.images.extend(value.split(","))
        elif flag == "--add-dir":
            sop.additional_dirs.append(value)
        elif flag == "--thread-source":
            sop.thread["threadSource"] = value
        elif flag == "--output-schema":
            sop.output_schema = value
        elif flag in ("-o", "--output-last-message"):
            sop.output_last = value
    out = copy.copy(command)
    out.argv = [*args, "--stdio"]
    out.codex_sop = sop
    out.own_process_group = True
    return out


class CodexPipeInput:
    """In-memory writer standing in for the app-server stdin pipe."""

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.closed = False
        self._lock = threading.Lock()

    def write(self, data: bytes | str) -> int:
        if isinstance(data, str):
            data = data.encode("utf-8")
        with self._lock:
            if self.closed:
                raise OSError("write on closed pipe")
            self.buffer.extend(data)
        return len(data)

    def close(self) -> None:
        with self._lock:
            self.closed = True

    def getvalue(self) -> bytes:
        with self._lock:
            return bytes(self.buffer)

    def drain(self) -> bytes:
        with self._lock:
            data = bytes(self.buffer)
            self.buffer.clear()
            return data


class _CodexMessage:
    def __init__(self) -> None:
        self.has_id = False
        self.id_raw = ""
        self.id: Any = None
        self.method = ""
        self.params: dict[str, Any] | None = None
        self.has_result = False
        self.result: Any = None
        self.error_message: str | None = None


def _parse_message(line: str) -> _CodexMessage | None:
    try:
        parsed = json.loads(line)
    except ValueError:
        return None
    if parsed is None:
        return _CodexMessage()
    if not isinstance(parsed, dict):
        return None
    message = _CodexMessage()
    if "id" in parsed:
        message.has_id = True
        message.id = parsed["id"]
        message.id_raw = _go_json_marshal(message.id)
    raw_method = parsed.get("method")
    if raw_method is not None:
        if not isinstance(raw_method, str):
            return None
        message.method = raw_method
    raw_params = parsed.get("params")
    if raw_params is not None:
        if not isinstance(raw_params, dict):
            return None
        message.params = raw_params
    if "result" in parsed:
        message.has_result = True
        message.result = parsed["result"]
    raw_error = parsed.get("error")
    if raw_error is not None:
        if not isinstance(raw_error, dict):
            return None
        raw_message = raw_error.get("message")
        if raw_message is not None and not isinstance(raw_message, str):
            return None
        message.error_message = raw_message if isinstance(raw_message, str) else ""
    return message


class CodexSOPClient:
    """JSON-RPC client translating app-server notifications into exec events."""

    def __init__(self, **kwargs: Any) -> None:
        self.input: Any = kwargs.get("input")
        self.thread: dict[str, Any] = kwargs.get("thread", {})
        self.turn: dict[str, Any] = kwargs.get("turn", {})
        self.thread_method: str = kwargs.get("thread_method", "")
        self.thread_id: str = kwargs.get("thread_id", "")
        self.usage: dict[str, Any] | None = kwargs.get("usage")
        self.plan: dict[str, Any] | None = kwargs.get("plan")
        self.last_message: str = kwargs.get("last_message", "")
        self.output_last: str = kwargs.get("output_last", "")
        self.workspace: str = kwargs.get("workspace", "")
        self.cwd: str = kwargs.get("cwd", "")
        self.home: str = kwargs.get("home", "")
        self.config_home: str = kwargs.get("config_home", "")
        self.profile: str = kwargs.get("profile", "")
        self.trust: bool = bool(kwargs.get("trust", False))
        self.cleanup: Any = kwargs.get("cleanup")
        self.err: BaseException | None = kwargs.get("err")
        self.done: bool = bool(kwargs.get("done", False))

    def close(self) -> None:
        try:
            self.input.close()
        except Exception:
            pass
        if self.cleanup is not None:
            try:
                self.cleanup()
            except Exception:
                pass

    def send(self, message: dict[str, Any]) -> None:
        self.input.write(_go_json_marshal(message) + "\n")

    def _send_or_fail(self, message: dict[str, Any]) -> tuple[bool, str]:
        try:
            self.send(message)
        except Exception as exc:
            return False, self.fail(exc)
        return True, ""

    def translate(self, line: str) -> str:
        if self.done:
            return ""
        message = _parse_message(line)
        if message is None:
            return line
        if message.method != "" and message.has_id:
            # Decline the app-server's noninteractive requests. Returning a
            # cancellation for MCP elicitation leaves the turn running.
            if message.method == "mcpServer/elicitation/request":
                reply: dict[str, Any] = {
                    "id": message.id,
                    "result": {"action": "cancel"},
                }
            else:
                reply = {
                    "id": message.id,
                    "error": {
                        "code": -32601,
                        "message": "Approval is unavailable for unattended HHCortex nodes.",
                    },
                }
            ok, failure = self._send_or_fail(reply)
            if not ok:
                return failure
            return ""
        if message.error_message is not None:
            if (
                message.id_raw == "2"
                and self.thread_method == "thread/resume"
                and codex_missing_rollout(message.error_message)
            ):
                if self.thread.get("path") is None:
                    session = _string_value(self.thread.get("threadId"))
                    path = codex_sop_rollout_path(
                        self.workspace, self.home, session
                    )
                    if path != "":
                        self.thread["path"] = path
                        try:
                            self.open_thread()
                        except Exception as exc:
                            return self.fail(exc)
                        return ""
                return self.fail(
                    CodexSOPError(
                        f"Codex session not found: {message.error_message}"
                    )
                )
            return self.fail(
                CodexSOPError(f"Codex app-server: {message.error_message}")
            )
        params = message.params or {}
        if message.id_raw == "1":
            ok, failure = self._send_or_fail({"method": "initialized"})
            if not ok:
                return failure
            if self.trust:
                ok, failure = self._send_or_fail(
                    {
                        "id": 4,
                        "method": "config/read",
                        "params": {"cwd": self.cwd, "includeLayers": True},
                    }
                )
                if not ok:
                    return failure
            else:
                try:
                    self.open_thread()
                except Exception as exc:
                    return self.fail(exc)
        elif message.id_raw == "4":
            try:
                target = codex_project_trust_target(self.cwd, message.result)
            except CodexSOPError as exc:
                return self.fail(exc)
            if target != "":
                try:
                    save_codex_project_trust(
                        self.workspace, self.config_home, "config.toml", target
                    )
                    if self.profile != "":
                        save_codex_project_trust(
                            self.workspace,
                            self.home,
                            self.profile + ".config.toml",
                            target,
                        )
                except Exception as exc:
                    return self.fail(exc)
            try:
                self.open_thread()
            except Exception as exc:
                return self.fail(exc)
        elif message.id_raw == "2":
            if not message.has_result:
                return self.fail(
                    CodexSOPError(
                        "read Codex thread: unexpected end of JSON input"
                    )
                )
            result = message.result
            if result is None:
                result = {}
            if not isinstance(result, dict):
                return self.fail(
                    CodexSOPError(
                        "read Codex thread: json: cannot unmarshal into Go value of type struct"
                    )
                )
            thread_obj = result.get("thread")
            thread_id = ""
            if isinstance(thread_obj, dict):
                raw_id = thread_obj.get("id")
                if isinstance(raw_id, str):
                    thread_id = raw_id
                elif raw_id is not None:
                    return self.fail(
                        CodexSOPError(
                            "read Codex thread: json: cannot unmarshal into Go struct field "
                            ".thread.id of type string"
                        )
                    )
            reviewer = result.get("approvalsReviewer")
            if reviewer is not None and not isinstance(reviewer, str):
                return self.fail(
                    CodexSOPError(
                        "read Codex thread: json: cannot unmarshal into Go struct field "
                        ".approvalsReviewer of type string"
                    )
                )
            reviewer_text = reviewer if isinstance(reviewer, str) else ""
            policy = result.get("approvalPolicy")
            granular = policy.get("granular") if isinstance(policy, dict) else None
            if thread_id == "" or reviewer_text != "user" or not isinstance(granular, dict):
                return self.fail(
                    CodexSOPError(
                        "Codex app-server did not apply unattended approval settings"
                    )
                )
            self.thread_id = thread_id
            self.turn["threadId"] = self.thread_id
            ok, failure = self._send_or_fail(
                {"id": 3, "method": "turn/start", "params": self.turn}
            )
            if not ok:
                return failure
            return self.event("thread.started", None)
        thread_id_value = params.get("threadId")
        if _string_value(thread_id_value) != self.thread_id or self.thread_id == "":
            return ""
        if message.method == "turn/started":
            return self.event("turn.started", None)
        if message.method == "turn/plan/updated":
            updates = params.get("plan")
            if not isinstance(updates, list):
                updates = []
            items = []
            for update in updates:
                step = update if isinstance(update, dict) else {}
                items.append(
                    {
                        "text": step.get("step"),
                        "completed": step.get("status") == "completed",
                    }
                )
            event_kind = "item.updated"
            if self.plan is None:
                event_kind = "item.started"
                self.plan = {
                    "type": "todo_list",
                    "id": _string_value(params.get("turnId")) + "-plan",
                }
            self.plan["items"] = items
            return self.event(event_kind, {"item": self.plan})
        if message.method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage")
            if not isinstance(usage, dict):
                usage = {}
            total = usage.get("total")
            if not isinstance(total, dict):
                total = {}
            self.usage = {
                "input_tokens": total.get("inputTokens"),
                "cached_input_tokens": total.get("cachedInputTokens"),
                "output_tokens": total.get("outputTokens"),
                "reasoning_tokens": total.get("reasoningOutputTokens"),
            }
            return ""
        if message.method in ("item/started", "item/completed"):
            item = params.get("item")
            if not isinstance(item, dict):
                item = {}
            return self.item(message.method, item)
        if message.method == "turn/completed":
            turn = params.get("turn")
            if not isinstance(turn, dict):
                turn = {}
            status = turn.get("status")
            if _string_value(status) != "completed":
                failure = turn.get("error")
                if not isinstance(failure, dict):
                    failure = {}
                status_text = (
                    status
                    if isinstance(status, str)
                    else ("%!s(<nil>)" if status is None else str(status))
                )
                return self.finish_plan(
                    self.fail(
                        CodexSOPError(
                            f"Codex turn {status_text}: "
                            f"{_string_value(failure.get('message'))}"
                        )
                    )
                )
            if self.output_last != "":
                try:
                    write_managed_file(
                        self.workspace, self.output_last, self.last_message, 0o600
                    )
                except Exception as exc:
                    return self.fail(
                        CodexSOPError(f"write Codex last message: {exc}")
                    )
            self.done = True
            try:
                self.input.close()
            except Exception:
                pass
            return self.finish_plan(
                self.event("turn.completed", {"usage": self.usage})
            )
        return ""

    def finish_plan(self, turn_event: str) -> str:
        if self.plan is None:
            return turn_event
        plan_event = self.event("item.completed", {"item": self.plan})
        self.plan = None
        return plan_event + "\n" + turn_event

    def open_thread(self) -> None:
        self.send({"id": 2, "method": self.thread_method, "params": self.thread})

    def item(self, method: str, item: dict[str, Any]) -> str:
        item_type = _string_value(item.get("type"))
        if item_type == "agentMessage":
            if method != "item/completed":
                return ""
            self.last_message = _string_value(item.get("text"))
            item["type"] = "agent_message"
        elif item_type == "reasoning":
            summary = item.get("summary")
            if not isinstance(summary, list):
                summary = []
            text = [_string_value(part) for part in summary]
            item = {
                "type": "reasoning",
                "id": item.get("id"),
                "text": "\n".join(text),
            }
        elif item_type == "commandExecution":
            item["type"] = "command_execution"
            item["exit_code"] = item.get("exitCode")
            item["aggregated_output"] = item.get("aggregatedOutput")
        elif item_type == "fileChange":
            changes = item.get("changes")
            if not isinstance(changes, list):
                changes = []
            paths = []
            for entry in changes:
                change = entry if isinstance(entry, dict) else {}
                kind = change.get("kind")
                if not isinstance(kind, dict):
                    kind = {}
                paths.append({"path": change.get("path"), "kind": kind.get("type")})
            status = _string_value(item.get("status"))
            if status == "declined":
                status = "failed"
            item = {
                "type": "file_change",
                "id": item.get("id"),
                "changes": paths,
                "status": status,
            }
        elif item_type == "webSearch":
            raw_action = item.get("action")
            action = raw_action if isinstance(raw_action, dict) else None
            action_type = (
                _string_value(action.get("type")) if action is not None else ""
            )
            if action_type == "search":
                pass
            elif action_type == "openPage":
                action["type"] = "open_page"  # type: ignore[index]
            elif action_type == "findInPage":
                action["type"] = "find_in_page"  # type: ignore[index]
            else:
                action = {"type": "other"}
            item = {
                "type": "web_search",
                "id": item.get("id"),
                "query": item.get("query"),
                "action": action,
                "results": item.get("results"),
            }
        elif item_type == "mcpToolCall":
            item["type"] = "mcp_tool_call"
            failure = item.get("error")
            if isinstance(failure, dict):
                item["text"] = failure.get("message")
        else:
            return ""
        if item.get("status") == "inProgress":
            item["status"] = "in_progress"
        return self.event(
            method.replace("/", ".", 1), {"item": item}
        )

    def fail(self, err: BaseException) -> str:
        self.err = err
        self.done = True
        try:
            self.input.close()
        except Exception:
            pass
        return self.event("turn.failed", {"message": str(err)})

    def event(self, kind: str, fields: dict[str, Any] | None) -> str:
        out: dict[str, Any] = dict(fields) if fields is not None else {}
        out["type"] = kind
        out["thread_id"] = self.thread_id
        return _go_json_marshal(out)


def codex_missing_rollout(message: str) -> bool:
    return message.startswith(("no rollout found", "thread not found")) or (
        message.startswith("failed to resolve rollout path")
        and "file does not exist" in message
    )


def new_codex_sop_client(cmd: Any, sop: Any) -> CodexSOPClient:
    """Start the app-server handshake for a prepared Codex SOP command."""
    workspace = _cmd_dir(cmd)
    sop_thread = _sop_value(sop, "thread", None)
    thread: dict[str, Any] = (
        dict(sop_thread) if isinstance(sop_thread, dict) else {}
    )
    turn: dict[str, Any] = {}
    policy: dict[str, Any] = {
        "granular": {
            "sandbox_approval": False,
            "rules": False,
            "mcp_elicitations": False,
        }
    }
    thread["sandbox"] = "danger-full-access"
    thread["approvalsReviewer"] = "user"
    thread["approvalPolicy"] = policy
    turn["approvalsReviewer"] = "user"
    turn["approvalPolicy"] = policy
    if _sop_value(sop, "bypass_hook_trust", False):
        thread["config"] = {"bypass_hook_trust": True}
    cwd = workspace
    sop_cwd = _sop_value(sop, "cwd", "") or ""
    if sop_cwd != "":
        cwd = codex_sop_path(workspace, sop_cwd)
        _set_cmd_dir(cmd, cwd)
        _set_cmd_env(cmd, "PWD", cwd)
    # An explicit cwd on thread/start can implicitly trust a project. Use
    # the process cwd and handle --trust explicitly before starting the turn.
    resume = _sop_value(sop, "resume", "") or ""
    if resume != "":
        thread["cwd"] = cwd
    additional_dirs = _sop_value(sop, "additional_dirs", None) or []
    if len(additional_dirs) != 0:
        roots = [cwd]
        for directory in additional_dirs:
            roots.append(codex_sop_path(cwd, directory))
        thread["runtimeWorkspaceRoots"] = roots
    prompt = _sop_value(sop, "prompt", "") or ""
    user_input: list[dict[str, str]] = [{"type": "text", "text": prompt}]
    images = _sop_value(sop, "images", None) or []
    for image in images:
        user_input.append(
            {"type": "localImage", "path": codex_sop_path(cwd, image)}
        )
    turn["input"] = user_input
    output_schema = _sop_value(sop, "output_schema", "") or ""
    if output_schema != "":
        try:
            raw = read_workspace_file(
                workspace, codex_sop_path(cwd, output_schema)
            )
        except Exception as exc:
            raise CodexSOPError(f"read Codex output schema: {exc}") from exc
        try:
            schema_value = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise CodexSOPError("invalid Codex output schema JSON") from exc
        turn["outputSchema"] = schema_value
    home_path = lookup_env_slice(_cmd_env(cmd), "CODEX_HOME")
    profile = _sop_value(sop, "profile", "") or ""
    trust = bool(_sop_value(sop, "trust", False))
    cleanup = prepare_codex_sop_profile(cmd, workspace, profile, trust)
    if resume == "" and lookup_env_slice(_cmd_env(cmd), "CODEX_HOME") != home_path:
        # Profile invocations use a temporary config home and a persistent
        # rollout. The paginated store requires the original home pathname.
        thread["historyMode"] = "legacy"
    client = CodexSOPClient(
        input=CodexPipeInput(),
        thread=thread,
        turn=turn,
        thread_method="thread/start",
        workspace=workspace,
        cwd=cwd,
        home=home_path,
        config_home=lookup_env_slice(_cmd_env(cmd), "CODEX_HOME"),
        profile=profile,
        trust=trust,
        cleanup=cleanup,
    )
    if isinstance(cmd, dict):
        cmd["stdin"] = client.input
    else:
        cmd.stdin = client.input
    if trust and sop_cwd == "":
        # Without --cd, Codex discovers projects from the process's physical cwd.
        client.cwd = codex_trust_path(cwd)
    output_last = _sop_value(sop, "output_last", "") or ""
    if output_last != "":
        client.output_last = codex_sop_path(cwd, output_last)
    if resume != "":
        client.thread_method = "thread/resume"
        thread["threadId"] = resume
        thread["excludeTurns"] = True
    try:
        client.send(
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "hhcortex", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                },
            }
        )
    except Exception as exc:
        client.close()
        raise CodexSOPError(str(exc)) from exc
    return client


__all__ = [
    "CodexPipeInput",
    "CodexSOP",
    "CodexSOPClient",
    "CodexSOPError",
    "codex_missing_rollout",
    "codex_sop_path",
    "new_codex_sop_client",
    "prepare_codex_sop",
]