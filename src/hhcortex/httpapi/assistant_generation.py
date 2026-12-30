"""Direct assistant generation HTTP endpoints.

The Python port exposes the session/message history APIs and the generation
repository primitives, but the native chat frontend talks to
``POST /api/assistant/generations`` plus the per-session generation polling
endpoints.  This module provides that minimal bridge for the platform-local
Codex CLI path used by the assistant workbench.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import os
import re
import shutil
import tempfile
import uuid
from typing import Any
from urllib.parse import quote

from . import gin_helpers as gh
from .assistant_live import write_assistant_sse

_RUNNING_TASKS: dict[tuple[int, str, str], asyncio.Task[Any]] = {}
_GENERATION_TIMEOUT_SECONDS = 600


def _wire(value: Any) -> Any:
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    return gh._wire_value(value)


def _get(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    return getattr(obj, name, default)


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _handler(server: Any) -> Any:
    handler = getattr(server, "handlers", {}).get("assistant") if isinstance(getattr(server, "handlers", None), dict) else None
    if handler is None:
        from .assistant import AssistantHandlers

        handler = AssistantHandlers(server)
        if isinstance(getattr(server, "handlers", None), dict):
            server.handlers["assistant"] = handler
        try:
            server.assistant = handler
        except Exception:
            pass
    return handler


async def _call_repo(handler: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    from .assistant_preferences import repo_call

    return await repo_call(handler, names, *args, default=default)


def _session_messages(raw_messages: Any) -> list[Any]:
    from hhcortex.domain.models import AssistantMessage

    out: list[Any] = []
    for item in raw_messages or []:
        if isinstance(item, AssistantMessage):
            out.append(item)
        elif isinstance(item, dict):
            out.append(AssistantMessage.from_wire(item))
        else:
            out.append(
                AssistantMessage(
                    role=str(_get(item, "role", default="") or ""),
                    content=str(_get(item, "content", default="") or ""),
                )
            )
    return out


def _normalize_model(executor: str, model: str) -> tuple[str, str]:
    from .assistant_fork import assistant_model_engine, assistant_request_model

    full = assistant_request_model(executor, model)
    engine, model_id = assistant_model_engine(full)
    return engine, model_id


def _build_codex_argv(binary: str, model: str, effort: str, prompt: str, base_url: str) -> list[str]:
    from hhcortex.runtime.command_binding import codex_user_provider_argv

    argv = [
        binary,
        "exec",
        "--json",
        "--ephemeral",
        "--skip-git-repo-check",
        "--ignore-rules",
        "--dangerously-bypass-approvals-and-sandbox",
        "-c",
        'approval_policy="never"',
        "-c",
        'web_search="disabled"',
    ]
    if model and model != "default":
        argv.extend(["--model", model])
    if effort:
        argv.extend(["-c", "model_reasoning_effort=" + json.dumps(effort)])
    argv.append(prompt)
    return codex_user_provider_argv(argv, base_url)


def _codex_final_text(stdout: str) -> tuple[str, str]:
    final = ""
    errors: list[str] = []
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except Exception:
            continue
        if not isinstance(event, dict):
            continue
        event_type = str(event.get("type", "") or "")
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        if event_type == "item.completed":
            item_type = str(item.get("type", "") or "")
            if item_type == "agent_message":
                text = str(item.get("text", "") or "")
                if text:
                    final = text
            elif item_type == "error":
                message = str(item.get("message", "") or "")
                if message:
                    errors.append(message)
        elif event_type == "error":
            message = str(event.get("message", "") or "")
            if message:
                errors.append(message)
    return final, "; ".join(errors)


async def _checkpoint(handler: Any, generation: Any) -> None:
    try:
        await _call_repo(
            handler,
            ("checkpoint_assistant_generation", "CheckpointAssistantGeneration"),
            generation,
        )
    except Exception:
        pass


async def _prepare_project_workspace(handler: Any, pending: Any, temp_dir: str) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": "",
        "description": "",
        "clone_url": "",
        "branch": "",
        "workspace": temp_dir,
        "cloned": False,
    }
    project_id = str(getattr(pending, "project_id", "") or "")
    if not project_id:
        return info
    try:
        project = await _call_repo(handler, ("project", "Project"), project_id, default=None)
    except Exception:
        project = None
    if project is None:
        return info
    info["name"] = str(_get(project, "name", default="") or "")
    info["description"] = str(_get(project, "description", default="") or "")
    repo_id = str(_get(project, "default_repository_id", "defaultRepositoryId", default="") or "")
    if not repo_id:
        return info
    try:
        repository = await _call_repo(handler, ("repository", "Repository"), repo_id, default=None)
    except Exception:
        repository = None
    if repository is None:
        return info
    clone_url = str(_get(repository, "clone_url", "cloneUrl", default="") or "").strip()
    branch = str(_get(repository, "default_branch", "defaultBranch", default="") or "").strip() or "main"
    info["clone_url"] = clone_url
    info["branch"] = branch
    if not clone_url:
        return info

    workspace = os.path.join(temp_dir, "workspace")
    os.makedirs(workspace, mode=0o700, exist_ok=True)
    match = re.search(r"github\.com[/:]([^/]+)/([^/#?]+?)(?:\.git)?(?:$|[/?#])", clone_url)
    if match:
        owner, repo = match.group(1), match.group(2)
        try:
            import httpx

            headers = {
                "User-Agent": "HHCortex",
                "Accept": "application/vnd.github+json",
            }
            async with httpx.AsyncClient(timeout=20.0, headers=headers, follow_redirects=True) as client:
                tree_resp = await client.get(
                    f"https://api.github.com/repos/{owner}/{repo}/git/trees/{quote(branch, safe='')}?recursive=1"
                )
                tree: list[dict[str, Any]] = []
                if tree_resp.status_code == 200:
                    tree_payload = tree_resp.json()
                    if isinstance(tree_payload, dict) and isinstance(tree_payload.get("tree"), list):
                        tree = [item for item in tree_payload["tree"] if isinstance(item, dict) and item.get("type") == "blob"]
                paths = [str(item.get("path", "") or "") for item in tree if item.get("path")]
                if paths:
                    with open(os.path.join(workspace, "FILE_TREE.txt"), "w", encoding="utf-8") as handle:
                        handle.write("\n".join(paths[:5000]) + "\n")

                wanted: list[str] = []
                docs_count = 0
                for path in paths:
                    lower = path.lower()
                    parts = lower.split("/")
                    if any(part in ("node_modules", ".git", "dist", "build", ".next", "venv", "__pycache__", "output") for part in parts):
                        continue
                    name = os.path.basename(lower)
                    if name in ("readme.md", "architecture.md", "agents.md", "package.json", "pyproject.toml", "docker-compose.yml", "docker-compose.prod.yml", "makefile", "license"):
                        wanted.append(path)
                    elif "/" not in path and lower.endswith((".md", ".toml", ".json", ".yml", ".yaml", ".txt", ".template")):
                        wanted.append(path)
                    elif lower.startswith("docs/") and lower.endswith((".md", ".mdx")) and docs_count < 40:
                        wanted.append(path)
                        docs_count += 1
                # De-duplicate and keep the fetch bounded.
                wanted = list(dict.fromkeys(wanted))[:80]
                semaphore = asyncio.Semaphore(16)

                async def fetch_one(path: str) -> bool:
                    async with semaphore:
                        url = f"https://raw.githubusercontent.com/{owner}/{repo}/{quote(branch, safe='')}/{quote(path, safe='/')}"
                        try:
                            response = await client.get(url)
                        except Exception:
                            return False
                        if response.status_code != 200:
                            return False
                        target = os.path.realpath(os.path.join(workspace, path))
                        if not target.startswith(os.path.realpath(workspace) + os.sep):
                            return False
                        try:
                            os.makedirs(os.path.dirname(target), exist_ok=True)
                            with open(target, "wb") as handle:
                                handle.write(response.content)
                            return True
                        except OSError:
                            return False

                fetched = await asyncio.gather(*(fetch_one(path) for path in wanted)) if wanted else []
                if any(fetched) or paths:
                    info["workspace"] = workspace
                    info["cloned"] = True
        except Exception:
            pass
        if info["cloned"]:
            return info

    # Fallback for non-GitHub repositories: shallow clone with a hard timeout.
    git_env = os.environ.copy()
    git_env["GIT_TERMINAL_PROMPT"] = "0"
    clone = None
    try:
        clone = await asyncio.create_subprocess_exec(
            "git",
            "clone",
            "--depth",
            "1",
            "--branch",
            branch,
            clone_url,
            workspace,
            cwd=temp_dir,
            env=git_env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(clone.communicate(), timeout=30)
        if clone.returncode == 0 and os.path.isdir(workspace):
            info["workspace"] = workspace
            info["cloned"] = True
    except Exception:
        if clone is not None:
            try:
                clone.kill()
                await clone.wait()
            except Exception:
                pass
    return info


async def _run_generation(
    handler: Any,
    user: Any,
    generation: Any,
    pending: Any,
    engine: str,
    model: str,
    effort: str,
) -> None:
    temp_dir = ""
    try:
        owner_id = int(getattr(user, "id", 0) or 0)
        if engine != "codex":
            raise RuntimeError(f"当前执行引擎 {engine or '默认'} 尚未接入 AI 工作台")
        binary = shutil.which("codex") or "/usr/local/bin/codex"
        if not os.path.exists(binary):
            raise RuntimeError("Codex 未安装在平台服务器上")
        api_key = str(_get(user, "codex_api_key", "CodexAPIKey", default="") or "").strip()
        if not api_key:
            raise RuntimeError("请先在个人设置中配置 Codex API Key")
        base_url = str(_get(user, "codex_base_url", "CodexBaseURL", default="") or "").strip()

        temp_dir = tempfile.mkdtemp(prefix="hhcortex-generation-")
        project_info = await _prepare_project_workspace(handler, pending, temp_dir)
        messages = list(getattr(pending, "messages", None) or [])
        history = messages[:-1] if messages else []
        current = messages[-1].content if messages else ""
        prompt_parts: list[str] = []
        if project_info.get("name") or project_info.get("description"):
            project_bits = [str(project_info.get("name") or "")]
            if project_info.get("description"):
                project_bits.append(str(project_info["description"]))
            prompt_parts.append("当前项目：" + " — ".join(x for x in project_bits if x))
        if project_info.get("cloned"):
            prompt_parts.append(
                "项目资料已准备在当前工作目录：FILE_TREE.txt 是仓库目录树，并已下载 README、架构文档和关键配置文件。"
                "请直接读取当前目录中的文件来回答用户问题，不要尝试克隆仓库或访问网络。"
            )
        elif project_info.get("clone_url"):
            prompt_parts.append("项目仓库：" + str(project_info["clone_url"]))
        for item in history[-20:]:
            role = str(_get(item, "role", default="") or "")
            content = str(_get(item, "content", default="") or "")
            if not content or role not in ("user", "assistant"):
                continue
            prompt_parts.append(("用户：" if role == "user" else "助手：") + content)
        prompt_parts.append(str(current or ""))
        prompt = (
            "你是 HHCortex AI 工作台中的编程助手。请用中文简洁、直接地回答用户；"
            "涉及代码或步骤时给出可执行的结论。\n\n"
            + "\n\n".join(prompt_parts)
        )

        codex_home = os.path.join(temp_dir, ".codex")
        os.makedirs(codex_home, mode=0o700, exist_ok=True)
        env = os.environ.copy()
        env["HOME"] = temp_dir
        env["CODEX_HOME"] = codex_home
        env["CODEX_API_KEY"] = api_key
        argv = _build_codex_argv(binary, model, effort, prompt, base_url)
        workspace = str(project_info.get("workspace") or temp_dir)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=workspace,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        communicate = asyncio.create_task(proc.communicate())
        loop_started = asyncio.get_running_loop().time()
        try:
            while True:
                try:
                    stdout_b, stderr_b = await asyncio.wait_for(
                        asyncio.shield(communicate), timeout=5.0
                    )
                    break
                except TimeoutError:
                    if asyncio.get_running_loop().time() - loop_started > _GENERATION_TIMEOUT_SECONDS:
                        proc.kill()
                        await proc.wait()
                        communicate.cancel()
                        raise RuntimeError("AI 回复超时，请重试")
                    generation.updated_at = _utcnow()
                    await _checkpoint(handler, generation)
        except asyncio.CancelledError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:
                pass
            generation.status = "cancelled"
            generation.updated_at = _utcnow()
            await _checkpoint(handler, generation)
            raise
        stdout = (stdout_b or b"").decode("utf-8", "replace")
        stderr = (stderr_b or b"").decode("utf-8", "replace")
        if proc.returncode != 0 and not stdout.strip():
            raise RuntimeError((stderr.strip() or f"Codex 执行失败（退出码 {proc.returncode}）")[:1000])
        final_text, parse_err = _codex_final_text(stdout)
        if not final_text.strip():
            raise RuntimeError((parse_err or stderr.strip() or "Codex 未返回有效回复")[:1000])

        from hhcortex.domain.models import AssistantMessage

        assistant_message = AssistantMessage(
            role="assistant",
            content=json.dumps({"message": final_text, "drafts": []}, ensure_ascii=False),
            generation_id=generation.id,
            created_at=_utcnow(),
            model=model,
        )
        next_session = copy.deepcopy(pending)
        next_session.messages = list(pending.messages) + [assistant_message]
        try:
            await _call_repo(
                handler,
                ("put_assistant_generation_reply", "PutAssistantGenerationReply"),
                owner_id,
                generation.id,
                next_session,
            )
        except Exception as exc:
            raise RuntimeError(f"保存回复失败：{exc}") from exc
        generation.status = "completed"
        generation.updated_at = _utcnow()
        await _call_repo(
            handler,
            ("checkpoint_assistant_generation", "CheckpointAssistantGeneration"),
            generation,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        try:
            generation.status = "failed"
            generation.error = str(exc)[:1000]
            generation.updated_at = _utcnow()
            await _checkpoint(handler, generation)
        except Exception:
            pass
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
        key = (int(getattr(user, "id", 0) or 0), generation.session_id, generation.id)
        if _RUNNING_TASKS.get(key) is asyncio.current_task():
            _RUNNING_TASKS.pop(key, None)


async def _authenticate(handler: Any, request: Any) -> Any:
    from .assistant_preferences import current_user

    user = await current_user(handler, request)
    if user is None:
        return None
    return user


def _json_error(message: str, status: int) -> Any:
    return gh.json_response({"error": message}, status)


class _GenerationRoute:
    def __init__(self, server: Any, action: str) -> None:
        self.server = server
        self.action = action

    async def __call__(self, request: Any) -> Any:
        handler = _handler(self.server)
        method = getattr(self, f"_{self.action}")
        return await method(handler, request)

    async def _create(self, handler: Any, request: Any) -> Any:
        user = await _authenticate(handler, request)
        if user is None:
            return _json_error("请先登录后使用 AI 助手", 401)
        try:
            body = await gh.decode_limit(request, dict, 4 * 1024 * 1024)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(body, dict):
            return _json_error("请求体无效", 400)
        session_id = str(body.get("sessionId") or body.get("session_id") or "").strip()
        if not session_id:
            return _json_error("缺少会话 ID", 400)
        user_id = int(_get(user, "id", default=0) or 0)
        repo = getattr(handler, "repo", None) or getattr(handler, "store", None)
        from .assistant_session import load_assistant_conversation

        try:
            existing = await load_assistant_conversation(repo, user_id, session_id)
        except Exception:
            return _json_error("对话不存在", 404)
        raw_messages = body.get("messages")
        if not isinstance(raw_messages, list) or not raw_messages:
            return _json_error("请提供对话消息", 400)
        last_raw = raw_messages[-1]
        if str(_get(last_raw, "role", default="") or "") != "user":
            return _json_error("最后一条消息必须来自用户", 400)
        if not str(_get(last_raw, "content", default="") or "").strip():
            return _json_error("消息内容不能为空", 400)
        new_message = _session_messages([last_raw])[0]
        if not getattr(new_message, "author_id", 0):
            new_message.author_id = user_id
        if not getattr(new_message, "author_name", ""):
            new_message.author_name = str(_get(user, "login_name", default="") or "")
        pending = copy.deepcopy(existing)
        pending.messages = list(getattr(existing, "messages", None) or []) + [new_message]
        executor = str(body.get("executor") or getattr(existing, "executor", "") or "").strip()
        model = str(body.get("model") or getattr(existing, "model", "") or "").strip()
        effort = str(body.get("effort") or getattr(existing, "effort", "") or "").strip()
        full_user = await _call_repo(handler, ("user", "User"), user_id, default=None) or user
        engine, model_id = _normalize_model(executor, model)
        pending.executor = executor
        pending.model = model or (engine + ":" + model_id if model_id else "")
        if effort and hasattr(pending, "effort"):
            pending.effort = effort
        if not getattr(pending, "project_id", ""):
            pending.project_id = str(body.get("projectId") or "").strip()

        from hhcortex.domain.models import AssistantGeneration

        generation = AssistantGeneration(
            id=uuid.uuid4().hex,
            client_request_id=str(body.get("clientRequestId") or ""),
            session_id=session_id,
            user_id=user_id,
            actor_id=user_id,
            actor_name=str(_get(user, "login_name", default="") or ""),
            project_id=str(getattr(pending, "project_id", "") or ""),
            status="running",
            runtime_mode="platform",
            started_at=_utcnow(),
            updated_at=_utcnow(),
            message_count=len(pending.messages),
        )
        try:
            await _call_repo(
                handler,
                ("begin_assistant_generation", "BeginAssistantGeneration"),
                generation,
                pending,
            )
        except Exception as exc:
            return _json_error(str(exc) or "无法开始生成", 409)
        task = asyncio.create_task(
            _run_generation(handler, full_user, generation, pending, engine, model_id, effort)
        )
        _RUNNING_TASKS[(user_id, session_id, generation.id)] = task
        return gh.json_response(_wire(generation), 200)

    async def _get(self, handler: Any, request: Any) -> Any:
        user = await _authenticate(handler, request)
        if user is None:
            return _json_error("请先登录后使用 AI 助手", 401)
        params = getattr(getattr(request, "state", None), "path_params", {}) or {}
        ident = str(params.get("id", "") or "").strip()
        user_id = int(_get(user, "id", default=0) or 0)
        owner_id = user_id
        try:
            scope = await handler.conversation_read_scope(request, ident, user_id)
            if isinstance(scope, tuple) and len(scope) >= 4:
                owner_id = int(scope[0] or user_id)
                if scope[3] is not None:
                    return _json_error(str(scope[3]), 403)
        except Exception:
            pass
        generation = await _call_repo(
            handler,
            ("peek_assistant_generation", "PeekAssistantGeneration"),
            owner_id,
            ident,
            default=None,
        )
        if generation is None:
            return _json_error("当前没有进行中的回复", 404)
        if str(gh.query(request, "stream") or "") == "1":
            from starlette.responses import StreamingResponse

            async def only():
                yield write_assistant_sse(generation)

            return StreamingResponse(only(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        return gh.json_response(_wire(generation), 200)

    async def _cancel(self, handler: Any, request: Any) -> Any:
        user = await _authenticate(handler, request)
        if user is None:
            return _json_error("请先登录后使用 AI 助手", 401)
        params = getattr(getattr(request, "state", None), "path_params", {}) or {}
        ident = str(params.get("id", "") or "").strip()
        user_id = int(_get(user, "id", default=0) or 0)
        generation = await _call_repo(
            handler,
            ("peek_assistant_generation", "PeekAssistantGeneration"),
            user_id,
            ident,
            default=None,
        )
        if generation is None:
            return _json_error("当前没有进行中的回复", 404)
        gid = str(getattr(generation, "id", "") or "")
        try:
            await _call_repo(
                handler,
                ("cancel_assistant_generation", "CancelAssistantGeneration"),
                user_id,
                ident,
                gid,
            )
        except Exception:
            pass
        task = _RUNNING_TASKS.pop((user_id, ident, gid), None)
        if task is not None:
            task.cancel()
        generation.cancel_requested = True
        generation.status = "cancelled"
        generation.updated_at = _utcnow()
        return gh.json_response(_wire(generation), 200)

    async def _steer(self, handler: Any, request: Any) -> Any:
        user = await _authenticate(handler, request)
        if user is None:
            return _json_error("请先登录后使用 AI 助手", 401)
        return _json_error("当前版本不支持引导正在进行的回复", 400)


def register_routes(server: Any) -> None:
    server.add_route("POST", "/api/assistant/generations", _GenerationRoute(server, "create"))
    server.add_route("GET", "/api/assistant/sessions/:id/generation", _GenerationRoute(server, "get"))
    server.add_route("POST", "/api/assistant/sessions/:id/generation/cancel", _GenerationRoute(server, "cancel"))
    server.add_route("POST", "/api/assistant/sessions/:id/generation/steer", _GenerationRoute(server, "steer"))


__all__ = ["register_routes"]