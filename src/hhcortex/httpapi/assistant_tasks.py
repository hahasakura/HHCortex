"""Assistant scheduled tasks endpoints."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

from . import gin_helpers as gh
from .assistant_cron import next_assistant_cron, parse_assistant_cron
from .language import request_language

LOGGER = logging.getLogger(__name__)

ASSISTANT_TASK_TICK_INTERVAL_SECONDS = 30.0
ASSISTANT_TASK_RUN_STALE_SECONDS = 240.0
ASSISTANT_TASK_MIN_INTERVAL = 60
ASSISTANT_TASK_MAX_INTERVAL = 7 * 24 * 3600
ASSISTANT_TASK_BUSY = "assistant busy"

_NOTIFICATION_BLOCK = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)


@dataclass
class AssistantDueTask:
    user_id: int = 0
    task: Any = None


_inflight_tasks_lock = threading.Lock()
_inflight_tasks = 0


class _InflightTasks:
    def add(self) -> Any:
        global _inflight_tasks
        with _inflight_tasks_lock:
            _inflight_tasks += 1

        def done() -> None:
            global _inflight_tasks
            with _inflight_tasks_lock:
                _inflight_tasks = max(0, _inflight_tasks - 1)

        return done


inflight_tasks = _InflightTasks()


def first_non_empty(*values: str) -> str:
    for value in values:
        if (value or "").strip() != "":
            return value
    return ""


def truncate_runes(text: str, maximum: int) -> str:
    return limit_runes((text or "").strip(), maximum)


def limit_runes(text: str, maximum: int) -> str:
    maximum = max(maximum, 0)
    if len(text) <= maximum:
        return text
    return text[:maximum] + "…"


def assistant_task_active_key(task_id: str, user_id: int) -> str:
    value = (task_id or "").strip()
    if value:
        return "task/" + value
    return "task-user/" + str(int(user_id or 0))


def _base36(value: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if value == 0:
        return "0"
    out: list[str] = []
    while value > 0:
        value, rem = divmod(value, 36)
        out.append(digits[rem])
    return "".join(reversed(out))


def new_assistant_task_id() -> str:
    return "at" + _base36(time.time_ns())


def assistant_task_id(task_id: str) -> str:
    try:
        from hhcortex.repo import assistant_record_id

        return assistant_record_id(task_id or "")
    except Exception:
        import os as os_mod

        value = os_mod.path.basename((task_id or "").strip())
        if value in ("", ".", ".."):
            return ""
        return value


def _wire_time(value: dt.datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    value = value.astimezone(dt.UTC)
    text = value.isoformat(timespec="microseconds").replace("+00:00", "Z")
    return text.replace(".000000Z", "Z")


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _trim(value: Any) -> str:
    return str(value or "").strip()


def _parse_time(value: Any) -> dt.datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=dt.UTC)
        return value.astimezone(dt.UTC)
    text = str(value).strip()
    if text == "":
        return None
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _dict_get(data: Any, *keys: str, default: Any = None) -> Any:
    if isinstance(data, dict):
        for key in keys:
            if key in data:
                return data[key]
        return default
    for key in keys:
        if hasattr(data, key):
            return getattr(data, key)
    return default


def _assistant_task_from_dict(data: Any) -> Any:
    from hhcortex.domain import models as domain_models

    if not isinstance(data, dict):
        return domain_models.AssistantTask()
    if hasattr(domain_models.AssistantTask, "from_wire"):
        try:
            return domain_models.AssistantTask.from_wire(data)
        except Exception:
            pass
    task = domain_models.AssistantTask()
    task.language = _trim(data.get("language"))
    task.notifications = list(data.get("notifications") or [])
    task.notification_snapshot = list(data.get("notificationSnapshot") or [])
    task.notification_result = _trim(data.get("notificationResult"))
    task.id = _trim(data.get("id"))
    task.user_id = int(data.get("userId") or 0)
    task.name = _trim(data.get("name"))
    task.prompt = _trim(data.get("prompt"))
    task.references = list(data.get("references") or [])
    task.model = _trim(data.get("model"))
    task.project_id = _trim(data.get("projectId"))
    task.session_id = _trim(data.get("sessionId"))
    task.cron = _trim(data.get("cron"))
    task.interval_sec = int(data.get("intervalSec") or 0)
    task.enabled = bool(data.get("enabled"))
    task.last_status = _trim(data.get("lastStatus"))
    task.last_error = _trim(data.get("lastError"))
    task.last_message = _trim(data.get("lastMessage"))
    task.last_run_at = _parse_time(data.get("lastRunAt"))
    task.created_at = _parse_time(data.get("createdAt"))
    task.updated_at = _parse_time(data.get("updatedAt"))
    return task


def _notification_bindings(items: Any) -> list[Any]:
    if not items:
        return []
    out: list[Any] = []
    for item in items:
        if isinstance(item, dict):
            out.append(item)
        else:
            out.append(item)
    return out


def _binding_field(binding: Any, *names: str, default: Any = None) -> Any:
    if isinstance(binding, dict):
        for name in names:
            if name in binding:
                return binding[name]
        return default
    for name in names:
        if hasattr(binding, name):
            return getattr(binding, name)
    return default


def notification_uses_ai(binding: Any) -> bool:
    kind = _trim(_binding_field(binding, "bot_id", "botId", "bot"))
    if kind == "":
        return False
    mode = _trim(_binding_field(binding, "content_mode", "contentMode"))
    return mode in ("ai", "ai_report", "ai_summary", "report", "")


def notification_ai_instructions(bindings: Any, lang: str = "zh") -> str:
    lines: list[str] = []
    seen: set[str] = set()
    default = (
        "Summarize the completed work, observed verification results, and follow-up needs."
        if lang == "en"
        else "总结实际完成的工作、观察到的验证结果和后续需要关注的事项。"
    )
    for binding in _notification_bindings(bindings):
        if not notification_uses_ai(binding):
            continue
        instruction = _trim(_binding_field(binding, "ai_instruction", "aiInstruction"))
        if instruction == "":
            instruction = default
        if instruction not in seen:
            lines.append(instruction)
            seen.add(instruction)
    if not lines:
        return ""
    joins = "\n".join(lines)
    if lang == "en":
        return (
            "\n\nWhen finished, include a notification block for the bot. Follow these instructions: "
            + joins
        )
    return "\n\n全部完成后，在回复末尾附上供通知机器人使用的通知块。请遵循以下要求：" + joins


def parse_notification_result(result: str) -> tuple[Any, str, bool]:
    try:
        from hhcortex.domain.models import AINotificationContent

        content = AINotificationContent()
    except Exception:
        content = None
    raw = result or ""
    match = _NOTIFICATION_BLOCK.search(raw)
    if match is not None:
        try:
            payload = json.loads(match.group(1))
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            summary = _trim(payload.get("summary"))
            body = _trim(payload.get("body"))
            if summary != "" or body != "":
                cleaned = raw[: match.start()] + raw[match.end() :]
                return payload, cleaned.strip(), True
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        notification = parsed.get("notification")
        if isinstance(notification, dict):
            summary = _trim(notification.get("summary"))
            body = _trim(notification.get("body"))
            if summary != "" or body != "":
                return notification, raw, True
    return content, raw, False


def notification_text(value: str, limit: int) -> str:
    text = (value or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def normalize_assistant_task(in_task: Any, existing: Any) -> tuple[Any, Exception | None]:
    task = in_task
    task.id = assistant_task_id(getattr(task, "id", "") or "")
    task.name = _trim(getattr(task, "name", ""))
    task.prompt = _trim(getattr(task, "prompt", ""))
    task.model = _trim(getattr(task, "model", ""))
    task.project_id = _trim(getattr(task, "project_id", ""))
    task.cron = _trim(getattr(task, "cron", ""))
    if task.name == "" or task.prompt == "":
        return task, ValueError("请填写任务名称和指令")
    if task.project_id == "":
        return task, ValueError("请先在顶栏选择项目后再保存定时任务")
    if len(task.name) > 80:
        return task, ValueError("任务名称过长")
    if task.cron != "":
        try:
            parse_assistant_cron(task.cron)
        except Exception:
            return task, ValueError(
                "Cron 表达式无效，需为 5 段（分 时 日 月 周，东八区），例如 0 * * * *"
            )
        task.interval_sec = 0
    else:
        if int(getattr(task, "interval_sec", 0) or 0) < ASSISTANT_TASK_MIN_INTERVAL:
            return task, ValueError("间隔至少 60 秒，或改用 Cron 表达式")
        if int(getattr(task, "interval_sec", 0) or 0) > ASSISTANT_TASK_MAX_INTERVAL:
            return task, ValueError("间隔过长")
    now = _utc_now()
    existing_id = _trim(getattr(existing, "id", ""))
    if existing_id == "":
        if task.id == "":
            task.id = new_assistant_task_id()
        task.created_at = now
        task.last_run_at = now
        task.last_status = "idle"
    else:
        if task.id == "":
            task.id = existing_id
        task.created_at = getattr(existing, "created_at", None)
        task.session_id = first_non_empty(getattr(task, "session_id", ""), getattr(existing, "session_id", ""))
        if getattr(task, "last_run_at", None) is None:
            task.last_run_at = getattr(existing, "last_run_at", None)
        if not getattr(task, "last_status", ""):
            task.last_status = getattr(existing, "last_status", "")
        if not getattr(task, "last_message", ""):
            task.last_message = getattr(existing, "last_message", "")
        if not getattr(task, "last_error", "") and getattr(task, "last_status", "") != "ok":
            task.last_error = getattr(existing, "last_error", "")
    task.updated_at = now
    return task, None


def assistant_task_due(task: Any, now: dt.datetime) -> bool:
    if not getattr(task, "enabled", False):
        return False
    cron = _trim(getattr(task, "cron", ""))
    interval_sec = int(getattr(task, "interval_sec", 0) or 0)
    if cron == "" and interval_sec < ASSISTANT_TASK_MIN_INTERVAL:
        return False
    last_run_at = _parse_time(getattr(task, "last_run_at", None))
    last_status = getattr(task, "last_status", "")
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.UTC)
    if (
        last_status == "running"
        and last_run_at is not None
        and (now - last_run_at).total_seconds() < ASSISTANT_TASK_RUN_STALE_SECONDS
    ):
        return False
    if last_run_at is None:
        return True
    if cron != "":
        try:
            nxt = next_assistant_cron(cron, last_run_at)
        except Exception:
            return False
        if nxt.tzinfo is None:
            nxt = nxt.replace(tzinfo=dt.UTC)
        return nxt <= now.astimezone(dt.UTC)
    return (now - last_run_at).total_seconds() >= interval_sec


def scheduled_assistant_prompt(task: Any, mode: Any, lang: str = "zh") -> str:
    if lang == "en":
        name = getattr(task, "name", "")
        project_id = getattr(task, "project_id", "")
        prefix = (
            "Run the unattended scheduled task "
            + name
            + " in project "
            + project_id
            + ". Use installed MCP tools and agentflow__* platform tools. Put requirement ids in body.id when "
            "calling issues_save. Nobody is available to answer questions or approve an operation. Make the "
            "smallest reasonable assumption, report it, and skip blocked items while continuing the rest. "
            "Change project configuration only if explicitly requested. For GitHub work, open the workspace "
            "and use gh with the per-host credential. Never print credentials. Report the actual results in "
            "English. "
        )
        if getattr(mode, "defer_sop", False) or getattr(mode, "DeferSOP", False):
            prefix += (
                "Do not call issues_dispatch, runs_start, schedule_jobs_run, or schedule_jobs_save. Use a "
                "separate trigger schedule when the task needs a LOOP."
            )
        else:
            prefix += (
                "Use the same authorized tools as full-access chat. When starting, dispatching, or retrying a "
                "LOOP, keep its run id. To wait, call agentflow__runs_wait with path.id. Wait again only for "
                "timedOut=true; report a terminal, waiting, or paused state accurately and use runs_get when "
                "needed."
            )
        return (
            prefix
            + "\nTask instructions:\n"
            + getattr(task, "prompt", "")
            + notification_ai_instructions(getattr(task, "notifications", None), "en")
        )
    prefix = (
        "这是当前项目「"
        + getattr(task, "project_id", "")
        + "」下的无人值守定时任务「"
        + getattr(task, "name", "")
        + "」。直接调用当前项目和个人已安装的 MCP，以及 agentflow__* 平台工具，读写立即生效。"
        "issues_save 把需求 id 放在 body.id（也可同时放 path.id）。"
        "运行期间没有人回答问题或确认操作：不要向用户提问或等待确认，有歧义时按最合理、影响最小的理解执行并在汇报里写明假设；"
        "某项条件不满足时跳过该项并说明原因，继续处理其余项。"
        "除非提示词明确要求，不要为完成任务新建或修改沙箱、角色、LOOP、项目等平台配置。"
        "要查看、审查、合并 GitHub 的 PR 或关闭 Issue 时，先调用 workbench_workspace_open 进入工作区，"
        "直接用 gh（平台按主机提供令牌），其他 API 用 git credential fill 按主机取令牌；不要在输出里打印令牌。"
        "全部完成后用自然语言汇报结果。"
    )
    if getattr(mode, "defer_sop", False) or getattr(mode, "DeferSOP", False):
        prefix += " 不要调用 issues_dispatch、runs_start、schedule_jobs_run、schedule_jobs_save；需要派发 LOOP 时请单独创建触发任务。"
    else:
        prefix += " 与主页 AI 对话的完全权限模式使用相同的工具和执行权限；按提示词调用 LOOP、平台工具、工作区及浏览器工具完成任务。"
        prefix += (
            " 启动、派发或重试 LOOP 时直接调用平台工具并保留返回的运行 ID。需要等待 LOOP 结果时，"
            "用 agentflow__runs_wait，path.id 填派发结果的 runId（runs_start 返回 id）。"
            "只有 timedOut=true 才继续等待同一运行。收到终态（succeeded、failed、cancelled）或 waiting、"
            "paused 后结束等待并如实汇报，必要时用 runs_get 查看原因。"
        )
    return (
        prefix
        + " 按下面的提示词原文执行。\n"
        + getattr(task, "prompt", "")
        + notification_ai_instructions(getattr(task, "notifications", None), "zh")
    )


async def _repo_call(handler: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    from .assistant_preferences import repo_call

    return await repo_call(handler, names, *args, default=default)


async def _repo_of(handler: Any) -> Any:
    return getattr(handler, "repo", None) or getattr(handler, "store", None)


async def save_assistant_task(handler: Any, user_id: int, task: Any) -> None:
    repo = await _repo_of(handler)
    if repo is None:
        raise OSError("invalid store")
    if not getattr(task, "id", ""):
        task.id = new_assistant_task_id()
    if getattr(task, "updated_at", None) is None:
        task.updated_at = _utc_now()
    await _repo_call(handler, ("put_assistant_task", "PutAssistantTask"), user_id, task)


async def load_assistant_task(handler: Any, user_id: int, task_id: str) -> Any:
    repo = await _repo_of(handler)
    if repo is None:
        raise FileNotFoundError("not exist")
    task = await _repo_call(handler, ("assistant_task", "AssistantTask"), user_id, task_id, default=None)
    if task is None:
        raise FileNotFoundError("not exist")
    return task


async def list_assistant_tasks(handler: Any, user_id: int) -> list[Any]:
    repo = await _repo_of(handler)
    if repo is None:
        raise OSError("invalid store")
    items = await _repo_call(handler, ("list_assistant_tasks", "ListAssistantTasks"), user_id, default=[])
    return list(items or [])


async def delete_assistant_task(handler: Any, user_id: int, task_id: str) -> None:
    repo = await _repo_of(handler)
    if repo is None:
        raise FileNotFoundError("not exist")
    try:
        await _repo_call(handler, ("delete_assistant_task", "DeleteAssistantTask"), user_id, task_id)
    except Exception as exc:
        raise FileNotFoundError("not exist") from exc


async def list_due_assistant_tasks(handler: Any, now: dt.datetime) -> list[AssistantDueTask]:
    repo = await _repo_of(handler)
    if repo is None:
        return []
    items = await _repo_call(handler, ("enabled_assistant_tasks", "EnabledAssistantTasks"), default=[])
    due: list[AssistantDueTask] = []
    for task in items or []:
        if not assistant_task_due(task, now):
            continue
        due.append(AssistantDueTask(user_id=int(getattr(task, "user_id", 0) or 0), task=task))
    return due


async def schedule_login_runner(handler: Any, user_id: int, project_id: str, engine: str) -> Any:
    repo = await _repo_of(handler)
    if repo is None or user_id <= 0:
        return None
    try:
        from .assistant_engines import assistant_supports_runner_login

        if not assistant_supports_runner_login(engine):
            return None
    except Exception:
            pass
    default_id = await _repo_call(handler, ("default_runner", "DefaultRunner"), user_id, default="")
    if not default_id:
        return None
    machine = await _repo_call(handler, ("runner", "Runner"), default_id, default=None)
    if machine is None or int(getattr(machine, "owner_user_id", 0) or 0) != user_id:
        return None
    supports_cli = getattr(machine, "supports_cli_settings", None)
    if callable(supports_cli) and not supports_cli():
        return None
    supports_provider = getattr(machine, "supports_provider", None)
    if callable(supports_provider) and not supports_provider(engine):
        return None
    from .assistant_engines import runner_uses_local_login

    if not runner_uses_local_login(machine, engine):
        return None
    allowed = await _repo_call(
        handler, ("can_use_runner", "CanUseRunner"), machine, project_id, user_id, default=False
    )
    if not allowed:
        return None
    return machine


async def schedule_has_personal_credential(handler: Any, user: Any, project_id: str, engine: str) -> bool:
    from . import feature_model as fm

    key, _base = fm.assistant_engine_credential(user, engine)
    if key != "":
        return True
    machine = await schedule_login_runner(handler, int(getattr(user, "id", 0) or 0), project_id, engine)
    return bool(getattr(machine, "id", "")) if machine is not None else False


async def scheduled_assistant_default(handler: Any, user: Any, project_id: str, model: str) -> str:
    from . import feature_model as fm

    value = _trim(model)
    if not fm.assistant_model_unspecified(value):
        return value
    preferred = fm.personal_default_model(user)
    if preferred != "":
        return preferred
    for option in fm.assistant_engine_options(user, False):
        option_id = option.get("id", "") if isinstance(option, dict) else getattr(option, "id", "")
        if not await schedule_has_personal_credential(handler, user, project_id, option_id):
            continue
        if option_id == fm.ASSISTANT_ENGINE_CODEBUDDY:
            return value
        return fm.feature_default_model(user, option_id)
    return value


async def scheduled_run_model(ctx: Any, requested: str, user: Any) -> str:
    from . import assistant_models as models_mod
    from . import feature_model as fm

    requested = _trim(requested)
    engine, ident = fm.assistant_model_engine(requested)
    if engine == fm.ASSISTANT_ENGINE_CODEBUDDY:
        env = getattr(user, "code_buddy_internet_environment", "") or ""
        key = getattr(user, "code_buddy_api_key", "") or ""
        catalog = await models_mod.with_code_buddy_personal_models(
            ctx, models_mod.load_assistant_models(env, key), user
        )
        if ident == "" or fm.code_buddy_is_default_model(ident):
            return catalog.default
        model = models_mod.assistant_allowed_model(ident, catalog)
        if model == ident:
            return model
        await models_mod.refresh_official_code_buddy_models(ctx, user)
        model = models_mod.assistant_allowed_model(ident, models_mod.load_assistant_models(env, key))
        if model == ident:
            return model
    else:
        from .assistant_models import AssistantModelCatalog

        model = assistant_allowed_user_model(requested, AssistantModelCatalog(), user)
        if model == requested:
            return model
    raise ValueError(
        f"定时任务指定的模型 {requested} 在负责人的账号下不可用，本次没有运行；请在定时任务里改选可用的模型"
    )


def assistant_allowed_user_model(model_id: str, catalog: Any, user: Any) -> str:
    try:
        from .assistant_models import assistant_allowed_model

        return assistant_allowed_model(model_id, catalog)
    except Exception:
        return ""


async def _normalize_references(handler: Any, project_id: str, refs: list[Any]) -> list[Any]:
    fn = getattr(handler, "normalize_scheduled_references", None)
    if callable(fn):
        result = fn(project_id, refs)
        result = await gh.await_maybe(result)
        return list(result or [])
    fn = getattr(handler, "normalizeScheduledReferences", None)
    if callable(fn):
        result = fn(project_id, refs)
        result = await gh.await_maybe(result)
        return list(result or [])
    return list(refs or [])


async def _message_references(handler: Any, project_id: str, refs: list[Any]) -> list[Any]:
    fn = getattr(handler, "scheduled_message_references", None) or getattr(
        handler, "scheduledMessageReferences", None
    )
    if callable(fn):
        result = await gh.await_maybe(fn(project_id, refs))
        return list(result or [])
    return list(refs or [])


async def _delete_conversation(handler: Any, user_id: int, session_id: str) -> None:
    fn = getattr(handler, "delete_conversation", None) or getattr(handler, "deleteConversation", None)
    if callable(fn):
        try:
            await gh.await_maybe(fn(user_id, session_id))
        except Exception:
            pass
        return
    try:
        await _repo_call(handler, ("delete_assistant_session", "DeleteAssistantSession"), user_id, session_id)
    except Exception:
        pass


async def _delete_scheduled_sessions(handler: Any, task_id: str, keep_id: str) -> None:
    task_id = _trim(task_id)
    if task_id == "":
        return
    items = await _repo_call(
        handler,
        ("list_assistant_sessions_by_task", "ListAssistantSessionsByTask"),
        "scheduled",
        task_id,
        default=[],
    )
    for item in items or []:
        if getattr(item, "id", "") == keep_id:
            continue
        await _delete_conversation(handler, int(getattr(item, "user_id", 0) or 0), getattr(item, "id", ""))


class AssistantTasksMixin:
    """Scheduled task endpoints attached to AssistantHandlers."""

    def _active_set(self) -> Any:
        active = getattr(self, "active", None)
        if active is None:
            active = set()
            try:
                self.active = active
            except Exception:
                pass
        return active

    async def list_tasks(self, request: Any) -> Any:
        from .assistant_preferences import current_user

        current = await current_user(self, request)
        user_id = int(getattr(current, "id", 0) or 0) if current is not None else 0
        if current is None or user_id <= 0:
            return gh.json_response({"error": "请先登录后使用 AI 助手"}, 401)
        try:
            items = await list_assistant_tasks(self, user_id)
        except Exception:
            return gh.json_response({"error": "读取定时任务失败"}, 500)
        project_id = _trim(gh.query(request, "projectId"))
        if project_id != "":
            items = [item for item in items if getattr(item, "project_id", "") == project_id]
        return gh.json_response(items, 200)

    async def put_task(self, request: Any) -> Any:
        from .assistant_preferences import current_user

        current = await current_user(self, request)
        user_id = int(getattr(current, "id", 0) or 0) if current is not None else 0
        if current is None or user_id <= 0:
            return gh.json_response({"error": "请先登录后使用 AI 助手"}, 401)
        try:
            body = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        in_task = _assistant_task_from_dict(body)
        existing = None
        try:
            existing = await load_assistant_task(self, user_id, in_task.id)
        except Exception:
            existing = _assistant_task_from_dict({"id": ""})
        task, err = normalize_assistant_task(in_task, existing)
        if err is not None:
            return gh.json_response({"error": str(err)}, 400)
        if task.project_id == "":
            return gh.json_response({"error": "请先在顶栏选择项目后再保存定时任务"}, 400)
        project = await _repo_call(self, ("project", "Project"), task.project_id, default=None)
        if project is None or getattr(project, "id", "") != task.project_id:
            return gh.json_response({"error": "项目不存在"}, 404)
        from .assistant_preferences import _project_allowed

        if not await _project_allowed(self, request, task.project_id, user_id):
            return gh.json_response({"error": "无权访问项目"}, 403)
        if len(task.references or []) > 0:
            try:
                task.references = await _normalize_references(self, task.project_id, task.references)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
        notifications = getattr(self, "notifications", None)
        if len(task.notifications or []) > 0 or len(getattr(existing, "notifications", None) or []) > 0:
            if notifications is None:
                return gh.empty_response(403)
            access = getattr(notifications, "access", None)
            if callable(access):
                result = await gh.await_maybe(access(request, task.project_id, True))
                if not result:
                    return result if hasattr(result, "status_code") else gh.empty_response(403)
                if (
                    getattr(existing, "id", "") != ""
                    and getattr(existing, "project_id", "") != task.project_id
                ):
                    result = await gh.await_maybe(access(request, existing.project_id, True))
                    if not result:
                        return result if hasattr(result, "status_code") else gh.empty_response(403)
            else:
                return gh.empty_response(403)
        task.language = request_language(request)
        task.notification_snapshot = getattr(existing, "notification_snapshot", None) or []
        task.notification_result = getattr(existing, "notification_result", "")
        if getattr(existing, "id", "") != "":
            task.last_status = getattr(existing, "last_status", "")
            task.last_run_at = getattr(existing, "last_run_at", None)
            task.last_message = getattr(existing, "last_message", "")
            task.last_error = getattr(existing, "last_error", "")
            task.session_id = getattr(existing, "session_id", "")
        try:
            await save_assistant_task(self, user_id, task)
        except Exception:
            return gh.json_response({"error": "保存定时任务失败"}, 500)
        return gh.json_response(task, 200)

    async def delete_task(self, request: Any) -> Any:
        from .assistant_preferences import current_user

        current = await current_user(self, request)
        user_id = int(getattr(current, "id", 0) or 0) if current is not None else 0
        if current is None or user_id <= 0:
            return gh.json_response({"error": "请先登录后使用 AI 助手"}, 401)
        task_id = str((request.path_params or {}).get("id") or "")
        task = await _repo_call(self, ("assistant_task", "AssistantTask"), user_id, task_id, default=None)
        if task is None:
            return gh.json_response({"error": "定时任务不存在"}, 404)
        try:
            await delete_assistant_task(self, user_id, task_id)
        except Exception:
            return gh.json_response({"error": "定时任务不存在"}, 404)
        if task is not None and _trim(getattr(task, "session_id", "")) != "":
            await _delete_conversation(self, user_id, getattr(task, "session_id", ""))
        await _delete_scheduled_sessions(self, task_id, "")
        return gh.json_response({"ok": True}, 200)

    async def run_task_now(self, request: Any) -> Any:
        from . import feature_model as fm
        from .assistant_preferences import current_user

        current = await current_user(self, request)
        user_id = int(getattr(current, "id", 0) or 0) if current is not None else 0
        if current is None or user_id <= 0:
            return gh.json_response({"error": "请先登录后使用 AI 助手"}, 401)
        stored = await _repo_call(self, ("user", "User"), user_id, default=None)
        if isinstance(stored, tuple):
            stored = stored[0] if stored else None
        user_ok = stored is not None
        task_id = str((request.path_params or {}).get("id") or "")
        task: Any = None
        task_error: Exception | None = None
        try:
            task = await load_assistant_task(self, user_id, task_id)
        except Exception as exc:
            task_error = exc
            from hhcortex.domain.models import AssistantTask

            task = AssistantTask()
        project_id = getattr(task, "project_id", "")
        user_for_cred = stored if stored is not None else current
        model = await scheduled_assistant_default(self, user_for_cred, project_id, getattr(task, "model", ""))
        engine, _ident = fm.assistant_model_engine(model)
        if not user_ok or not await schedule_has_personal_credential(self, user_for_cred, project_id, engine):
            msg = fm.assistant_engine_missing_key(engine)
            if fm.assistant_model_unspecified(model):
                msg = fm.FEATURE_CREDENTIALS_ERROR
            return gh.json_response({"error": msg}, 400)
        if task_error is not None:
            return gh.json_response({"error": "定时任务不存在"}, 404)
        key = assistant_task_active_key(getattr(task, "id", ""), user_id)
        active = self._active_set()
        if key in active:
            return gh.json_response({"error": "该定时任务正在运行，请稍后重试"}, 429)
        loop = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            task_future = loop.create_task(self.run_stored_assistant_task(stored, task))
            task_future.add_done_callback(lambda _f: None)
        return gh.json_response(task, 202)

    listTasks = list_tasks
    putTask = put_task
    deleteTask = delete_task
    runTaskNow = run_task_now

    async def tick_assistant_tasks(self) -> None:
        if self is None:
            return
        for item in await list_due_assistant_tasks(self, _utc_now()):
            user = await _repo_call(self, ("user", "User"), item.user_id, default=None)
            if isinstance(user, tuple):
                user = user[0] if user else None
            if user is None:
                continue
            await self.run_stored_assistant_task(user, item.task)

    async def run_stored_assistant_task(self, user: Any, task: Any) -> None:
        done = inflight_tasks.add()
        try:
            try:
                await self.execute_assistant_task(user, task)
            except Exception as exc:
                if str(exc) != ASSISTANT_TASK_BUSY:
                    LOGGER.warning("assistant task %s user=%s failed", getattr(task, "id", ""), getattr(user, "id", 0))
            try:
                await _repo_call(
                    self,
                    ("save_assistant_task_result", "SaveAssistantTaskResult"),
                    int(getattr(user, "id", 0) or 0),
                    task,
                )
            except Exception:
                pass
        finally:
            done()

    async def execute_assistant_task(self, user: Any, task: Any) -> None:
        task_id = _trim(getattr(task, "id", ""))
        active_key = assistant_task_active_key(task_id, int(getattr(user, "id", 0) or 0))
        active = self._active_set()
        if active_key in active:
            raise RuntimeError(ASSISTANT_TASK_BUSY)
        active.add(active_key)
        try:
            await self._execute_assistant_task_inner(user, task)
        finally:
            active.discard(active_key)

    async def _execute_assistant_task_inner(self, user: Any, task: Any) -> None:
        try:
            task.references = await _normalize_references(self, getattr(task, "project_id", ""), task.references or [])
        except Exception as exc:
            task.last_status, task.last_error = "error", str(exc)
            raise
        try:
            message_refs = await _message_references(
                self, getattr(task, "project_id", ""), getattr(task, "references", None) or []
            )
        except Exception as exc:
            task.last_status, task.last_error = "error", str(exc)
            raise
        task.notification_result = ""
        task.last_status = "running"
        task.last_error = ""
        task.last_run_at = _utc_now()
        if _trim(getattr(task, "id", "")) != "":
            try:
                await save_assistant_task(self, int(getattr(user, "id", 0) or 0), task)
            except Exception:
                pass
        model = await scheduled_assistant_default(self, user, getattr(task, "project_id", ""), getattr(task, "model", ""))
        from . import feature_model as fm

        engine, _ident = fm.assistant_model_engine(model)
        machine = await schedule_login_runner(self, int(getattr(user, "id", 0) or 0), getattr(task, "project_id", ""), engine)
        machine_offline = bool(getattr(machine, "id", "")) and getattr(machine, "status", "") != "online"

        def fail(message: str) -> RuntimeError:
            if machine_offline:
                name = first_non_empty(getattr(machine, "name", ""), getattr(machine, "id", ""))
                message = f"默认执行机器 {name} 已离线。{message}"
            task.last_status, task.last_error = "error", message
            return RuntimeError(message)

        if getattr(machine, "id", "") and not machine_offline:
            pass
        else:
            key, _base = fm.assistant_engine_credential(user, engine)
            if key == "":
                if machine_offline:
                    raise fail(
                        f"未配置 {fm.assistant_engine_label(engine)} API Key。请启动 Runner，或在个人配置中填写 Key 后重试"
                    )
                if fm.assistant_model_unspecified(model):
                    raise fail(fm.FEATURE_CREDENTIALS_ERROR)
                raise fail(fm.assistant_engine_missing_key(engine))
            try:
                model = await scheduled_run_model(None, model, user)
            except Exception as exc:
                raise fail(str(exc)) from exc
        lang = "en" if getattr(task, "language", "") == "en" else "zh"
        prompt_text = scheduled_assistant_prompt(task, type("Mode", (), {"defer_sop": False})(), lang)
        execute = getattr(self, "execute_generation", None) or getattr(self, "executeGeneration", None)
        if not callable(execute):
            task.last_status, task.last_error = "error", "未返回结果"
            return
        try:
            await gh.await_maybe(execute(None, {"prompt": prompt_text, "model": model, "references": message_refs}, task))
        except Exception as exc:
            task.last_status, task.last_error = "error", str(exc)
            return

    async def read_scheduled_turn(
        self, user: Any, task: Any, generation: Any, prompts: int, prev_session: str, task_id: str
    ) -> None:
        user_id = int(getattr(user, "id", 0) or 0)
        session_id = getattr(generation, "id", "") if getattr(generation, "session_id", "") == "" else getattr(
            generation, "session_id", ""
        )
        session = await _repo_call(self, ("assistant_session", "AssistantSession"), user_id, session_id, default=None)
        reply = None
        messages = getattr(session, "messages", None) or []
        if session is not None and len(messages) > prompts and getattr(messages[prompts], "role", "") == "assistant":
            reply = messages[prompts]
        if reply is None or getattr(reply, "unfinished", ""):
            msg = getattr(reply, "unfinished", "") if reply is not None else ""
            latest = await _repo_call(
                self, ("peek_assistant_generation", "PeekAssistantGeneration"), user_id, session_id, default=None
            )
            if latest is not None and getattr(latest, "id", "") == getattr(generation, "id", ""):
                msg = first_non_empty(msg, getattr(latest, "error", ""))
            task.last_status, task.last_error = "error", first_non_empty(_trim(msg), "未返回结果")
            return
        try:
            content = json.loads(getattr(reply, "content", "") or "{}")
        except ValueError:
            content = {}
        if not isinstance(content, dict):
            content = {}
        raw = _trim(content.get("message"))
        message = raw
        _notification, cleaned, has = parse_notification_result(raw)
        if has and _trim(cleaned) != "":
            message = _trim(cleaned)
        task.notification_result = notification_text(raw, 18000)
        task.last_message = truncate_runes(message, 400)
        drafts = content.get("drafts") or []
        if message == "" and len(drafts) == 0:
            task.last_status, task.last_error = "error", "未返回结果"
            return
        for draft in drafts:
            saved = getattr(draft, "saved", False) if not isinstance(draft, dict) else bool(draft.get("saved"))
            if not saved:
                task.last_status, task.last_error = "error", "部分平台写入未落库"
                return
        task.last_status, task.last_error = "ok", ""
        if prev_session and prev_session != session_id:
            await _delete_conversation(self, user_id, prev_session)
        if task_id:
            await _delete_scheduled_sessions(self, task_id, session_id)


class _RouteProxy:
    def __init__(self, server: Any, method: str) -> None:
        self.server = server
        self.method = method

    def _handler(self) -> Any:
        handler = self.server.handlers.get("assistant")
        if handler is None:
            handler = _StandaloneAssistantHandlers(self.server)
            self.server.handlers["assistant"] = handler
            self.server.assistant = handler
        return handler

    async def __call__(self, request: Any) -> Any:
        return await getattr(self._handler(), self.method)(request)


class _StandaloneAssistantHandlers(AssistantTasksMixin):
    def __init__(self, server: Any) -> None:
        self.server = server
        self.repo = getattr(server, "store", None) or getattr(server, "repo", None)
        self.store = self.repo
        self.engine = getattr(server, "engine", None)
        self.notifications = getattr(server, "notifications", None)
        self.active = set()


def register_routes(server: Any) -> None:
    server.add_route("GET", "/api/assistant/tasks", _RouteProxy(server, "list_tasks"))
    server.add_route("PUT", "/api/assistant/tasks", _RouteProxy(server, "put_task"))
    server.add_route("DELETE", "/api/assistant/tasks/:id", _RouteProxy(server, "delete_task"))
    server.add_route("POST", "/api/assistant/tasks/:id/run", _RouteProxy(server, "run_task_now"))


__all__ = [
    "ASSISTANT_TASK_BUSY",
    "ASSISTANT_TASK_MAX_INTERVAL",
    "ASSISTANT_TASK_MIN_INTERVAL",
    "ASSISTANT_TASK_RUN_STALE_SECONDS",
    "ASSISTANT_TASK_TICK_INTERVAL_SECONDS",
    "AssistantDueTask",
    "AssistantTasksMixin",
    "assistant_task_active_key",
    "assistant_task_due",
    "assistant_task_id",
    "delete_assistant_task",
    "first_non_empty",
    "inflight_tasks",
    "limit_runes",
    "list_assistant_tasks",
    "list_due_assistant_tasks",
    "load_assistant_task",
    "new_assistant_task_id",
    "normalize_assistant_task",
    "notification_ai_instructions",
    "notification_text",
    "parse_notification_result",
    "register_routes",
    "save_assistant_task",
    "schedule_has_personal_credential",
    "schedule_login_runner",
    "scheduled_assistant_default",
    "scheduled_assistant_prompt",
    "scheduled_run_model",
    "truncate_runes",
]