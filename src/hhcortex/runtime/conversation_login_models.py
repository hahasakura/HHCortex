"""Discover account models through the runner's native CLI login."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from typing import Any

from hhcortex.domain.models import CLIModel

from .agent_cli import AGENT_CLI_ANTIGRAVITY
from .conversation_runner_login import prepare_conversation_runner_login, runner_login_spec
from .core import BIND_CLAUDE_CODE, BIND_CODEX


def _go_json(value: Any) -> bytes:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    text = (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return text.encode("utf-8")


def _terminal_environment(home: str, extra: dict[str, str], login_env: dict[str, str] | None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": home,
        "TERM": "xterm-256color",
        "LANG": "C.UTF-8",
    }
    env.update(extra)
    if login_env:
        env.update(login_env)
    return env


def antigravity_login_models(output: str) -> list[CLIModel]:
    models: list[CLIModel] = []
    seen: set[str] = set()
    for line in output.split("\n"):
        trimmed = line.strip()
        if "\t" not in trimmed:
            continue
        model_id, name = trimmed.split("\t", 1)
        if model_id == "" or any(ch in model_id for ch in " \r\n") or model_id in seen:
            continue
        seen.add(model_id)
        models.append(CLIModel(id=model_id, name=name.strip()))
    return models


def _json_lines(raw: bytes) -> list[Any]:
    messages: list[Any] = []
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            messages.append(json.loads(line.decode("utf-8", errors="replace")))
        except ValueError:
            continue
    return messages


def codex_login_models_from_messages(messages: list[Any]) -> list[CLIModel] | None:
    by_id: dict[int, Any] = {}
    for message in messages:
        if isinstance(message, dict) and isinstance(message.get("id"), int):
            by_id[message["id"]] = message.get("result")
    if by_id.get(1) is None:
        return None
    account = by_id.get(2)
    if not isinstance(account, dict) or account.get("account") is None:
        return None
    result = by_id.get(3)
    if not isinstance(result, dict) or result.get("data") is None:
        return None
    if not isinstance(result.get("data"), list):
        return None
    models: list[CLIModel] = []
    for item in result["data"]:
        if not isinstance(item, dict):
            continue
        model_id = item.get("model")
        if not isinstance(model_id, str) or model_id.strip() == "":
            continue
        model = CLIModel(id=model_id.strip(), name=item.get("displayName") if isinstance(item.get("displayName"), str) else "")
        efforts = item.get("supportedReasoningEfforts")
        if efforts is not None:
            if not isinstance(efforts, list):
                continue
            levels: list[str] = []
            for level in efforts:
                if isinstance(level, dict) and isinstance(level.get("reasoningEffort"), str):
                    levels.append(level["reasoningEffort"])
            model.discovered_reasoning_efforts = levels
        models.append(model)
    return models


def claude_login_models_from_messages(messages: list[Any]) -> list[CLIModel] | None:
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("type") != "control_response":
            continue
        response = message.get("response")
        if not isinstance(response, dict) or response.get("request_id") != "hhcortex-models":
            continue
        if response.get("subtype") != "success":
            return None
        payload = response.get("response")
        if not isinstance(payload, dict) or payload.get("models") is None:
            return None
        models: list[CLIModel] = []
        raw_models = payload.get("models")
        if not isinstance(raw_models, list):
            return None
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            value = item.get("value")
            if not isinstance(value, str) or value.strip() == "":
                continue
            model = CLIModel(
                id=value.strip(),
                name=item.get("displayName") if isinstance(item.get("displayName"), str) else "",
            )
            levels = item.get("supportedEffortLevels")
            if isinstance(levels, list) and all(isinstance(x, str) for x in levels):
                model.discovered_reasoning_efforts = list(levels)
            if item.get("supportsEffort") is False:
                model.discovered_reasoning_efforts = []
            models.append(model)
        return models
    return None


async def _communicate(
    argv: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    stdin: bytes | None,
    timeout: float,
) -> tuple[int | None, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode, out or b"", err or b""


async def discover_runner_login_models(
    ctx: Any, provider: str, binary: str
) -> list[CLIModel]:
    try:
        login = runner_login_spec(provider)
    except ValueError:
        login = None
    if login is None:
        raise ValueError("该 CLI 暂不支持获取账号模型")
    try:
        root = tempfile.mkdtemp(prefix="hhcortex-login-models-")
    except OSError as exc:
        raise ValueError("无法创建模型查询目录") from exc
    cleanup = None
    try:
        cleanup, login_env = prepare_conversation_runner_login(root, login, True)
        home = os.path.join(root, "home")
        env: dict[str, str] = {"NO_COLOR": "1", "CI": "1"}
        if login.config_env != "":
            env[login.config_env] = os.path.join(home, login.dir)
        for key in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "no_proxy",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "NODE_EXTRA_CA_CERTS",
        ):
            if key in os.environ:
                env[key] = os.environ[key]
        env["PATH"] = os.path.dirname(binary) + os.pathsep + os.environ.get("PATH", "")
        environment = _terminal_environment(home, env, login_env)
        timeout = 15.0
        if provider == AGENT_CLI_ANTIGRAVITY:
            try:
                _code, output, _err = await _communicate(
                    [binary, "models"], cwd=root, env=environment, stdin=None, timeout=timeout
                )
            except (TimeoutError, OSError) as exc:
                raise ValueError("Antigravity 无法返回账号模型，请检查执行机器上的 CLI 版本和登录状态") from exc
            if _code != 0 or len(output) > 2 << 20:
                raise ValueError("Antigravity 无法返回账号模型，请检查执行机器上的 CLI 版本和登录状态")
            models = antigravity_login_models(output.decode("utf-8", errors="replace"))
            if not models:
                raise ValueError("Antigravity 未返回可用的账号模型")
            return models
        if login.binding == BIND_CLAUDE_CODE:
            try:
                status_code, status_out, _ = await _communicate(
                    [binary, "auth", "status"], cwd=root, env=environment, stdin=None, timeout=timeout
                )
            except (TimeoutError, OSError):
                status_code, status_out = 1, b""
            logged_in = False
            if status_code == 0:
                try:
                    parsed = json.loads(status_out.decode("utf-8", errors="replace"))
                    logged_in = isinstance(parsed, dict) and parsed.get("loggedIn") is True
                except ValueError:
                    logged_in = False
            if not logged_in:
                raise ValueError("执行机器上的 Claude Code 登录态不可用，请检查 CLI 版本和账号登录")
        argv = [binary, "app-server"]
        if login.binding == BIND_CLAUDE_CODE:
            argv = [
                binary,
                "-p",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--verbose",
                "--setting-sources",
                "",
            ]
        requests: list[Any]
        if login.binding == BIND_CODEX:
            requests = [
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "hhcortex", "version": "1.0.0"}},
                },
                {"method": "initialized"},
                {"id": 2, "method": "account/read", "params": {"refreshToken": False}},
                {"id": 3, "method": "model/list", "params": {"limit": 100, "includeHidden": False}},
            ]
        else:
            requests = [
                {
                    "type": "control_request",
                    "request_id": "hhcortex-models",
                    "request": {"subtype": "initialize"},
                }
            ]
        payload = b"".join(_go_json(item) + b"\n" for item in requests)
        try:
            code, output, _err = await _communicate(
                argv, cwd=root, env=environment, stdin=payload, timeout=timeout
            )
        except TimeoutError as exc:
            raise ValueError(f"查询 {login.label} 模型超时") from exc
        except OSError as exc:
            raise ValueError(f"无法启动 {login.label} 查询模型") from exc
        if code is None:
            pass
        if len(output) > 2 << 20:
            output = output[: 2 << 20]
        messages = _json_lines(output)
        models = (
            codex_login_models_from_messages(messages)
            if login.binding == BIND_CODEX
            else claude_login_models_from_messages(messages)
        )
        if models is None:
            raise ValueError(
                f"{login.label} 无法返回账号模型，请检查执行机器上的 CLI 版本和登录状态"
            )
        return models
    finally:
        if cleanup is not None:
            try:
                cleanup()
            except Exception:
                pass
        shutil.rmtree(root, ignore_errors=True)