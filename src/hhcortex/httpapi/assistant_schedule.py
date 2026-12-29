"""Scheduled assistant run helpers."""

from __future__ import annotations

import contextvars
import copy
import datetime as dt
from dataclasses import dataclass
from typing import Any

from . import feature_model as fm
from . import gin_helpers as gh
from .assistant_preferences import handler_repo
from .assistant_schedule_assets import ScheduledAssets, with_scheduled_assets
from .assistant_session_origin import assistant_session_origin_from, with_assistant_session_origin


@dataclass
class ScheduledUsageReport:
    generation_id: str = ""
    report: Any = None


@dataclass
class ScheduledSessionPolicy:
    continue_session: str = ""
    keep_history: bool = False
    timeout: Any = None
    opened: Any = None
    report_usage: Any = None

    @property
    def Continue(self) -> str:
        return self.continue_session

    @property
    def KeepHistory(self) -> bool:
        return self.keep_history

    @property
    def Timeout(self) -> Any:
        return self.timeout

    @property
    def Opened(self) -> Any:
        return self.opened

    @property
    def ReportUsage(self) -> Any:
        return self.report_usage


@dataclass
class ScheduledAssistantRunResult:
    message: str = ""
    session_id: str = ""
    model: str = ""
    usage: Any = None


_USAGE_REPORT: contextvars.ContextVar[ScheduledUsageReport | None] = contextvars.ContextVar(
    "hhcortex_scheduled_usage_report", default=None
)
_SESSION_POLICY: contextvars.ContextVar[ScheduledSessionPolicy | None] = contextvars.ContextVar(
    "hhcortex_scheduled_session_policy", default=None
)


def _get(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    return getattr(obj, name, default)


def _trim(value: Any) -> str:
    return str(value or "").strip()


def with_scheduled_usage_report(ctx: Any, report: ScheduledUsageReport) -> Any:
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["scheduled_usage_report"] = report
        return out
    _USAGE_REPORT.set(report)
    return ctx


def scheduled_usage_report_from(ctx: Any = None) -> ScheduledUsageReport | None:
    if isinstance(ctx, dict):
        value = ctx.get("scheduled_usage_report")
        return value if isinstance(value, ScheduledUsageReport) else None
    return _USAGE_REPORT.get()


def with_scheduled_session_policy(ctx: Any, policy: ScheduledSessionPolicy | None = None) -> Any:
    value = policy if isinstance(policy, ScheduledSessionPolicy) else ScheduledSessionPolicy()
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["scheduled_session_policy"] = value
        return out
    _SESSION_POLICY.set(value)
    return ctx


withScheduledSessionPolicy = with_scheduled_session_policy


def scheduled_session_policy_from(ctx: Any = None) -> ScheduledSessionPolicy:
    if isinstance(ctx, dict):
        value = ctx.get("scheduled_session_policy")
        if isinstance(value, ScheduledSessionPolicy):
            return value
        if isinstance(value, dict):
            return ScheduledSessionPolicy(
                continue_session=_trim(value.get("continue", value.get("Continue", ""))),
                keep_history=bool(value.get("keep_history", value.get("KeepHistory", False))),
                timeout=value.get("timeout", value.get("Timeout")),
                opened=value.get("opened", value.get("Opened")),
                report_usage=value.get("report_usage", value.get("ReportUsage")),
            )
        return ScheduledSessionPolicy()
    current = _SESSION_POLICY.get()
    return current if isinstance(current, ScheduledSessionPolicy) else ScheduledSessionPolicy()


def validate_scheduled_run_drafts(ctx: Any, drafts: list[Any] | None) -> None:
    origin = assistant_session_origin_from(ctx)
    if _get(origin, "source", default="") != "scheduled":
        return
    for draft in drafts or []:
        tool = _trim(_get(draft, "tool", default=""))
        if tool in ("issues_dispatch", "runs_start", "runs_retry"):
            raise ValueError(
                "本次草稿未执行。请直接调用 agentflow__%s 获取运行 ID；按任务要求等待结果时，"
                "继续用 agentflow__runs_wait 查询同一 ID" % tool
            )


def _assistant_supports_runner_login(engine: str) -> bool:
    try:
        from hhcortex.domain.runner import supports_runner_login

        return bool(supports_runner_login(engine))
    except Exception:
        return (engine or "").lower() in ("codex", "claude-code", "agy")


def _uses_fixed_session(job: Any) -> bool:
    fn = getattr(job, "uses_fixed_session", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            pass
    try:
        from hhcortex.domain.schedule_execution import schedule_job_uses_fixed_session

        return bool(schedule_job_uses_fixed_session(job))
    except Exception:
        mode = _trim(_get(job, "session_mode", "sessionMode", ""))
        return bool(_get(job, "skip_dispatch", "skipDispatch", False)) and mode == "fixed"


def _execution_timeout(job: Any) -> Any:
    fn = getattr(job, "execution_timeout", None)
    if callable(fn):
        try:
            return fn()
        except Exception:
            pass
    try:
        from hhcortex.domain.schedule_execution import schedule_job_execution_timeout

        return schedule_job_execution_timeout(job)
    except Exception:
        return dt.timedelta(minutes=30)


def _language_ctx(lang: str) -> dict[str, Any]:
    return {"language": "en" if lang == "en" else "zh"}


async def _call_repo_obj(repo: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if repo is None:
        return default
    targets = [repo, getattr(repo, "assistant", None), getattr(repo, "catalog", None)]
    for target in targets:
        if target is None:
            continue
        for name in names:
            fn = getattr(target, name, None)
            if callable(fn):
                try:
                    return await gh.await_maybe(fn(*args))
                except Exception:
                    continue
    return default


async def _render_shared_version(version: Any, values: dict[str, str] | None) -> tuple[str, Exception | None]:
    fn = getattr(version, "render", None)
    if callable(fn):
        try:
            rendered = await gh.await_maybe(fn(values or {}))
            if isinstance(rendered, tuple):
                return str(rendered[0] or ""), None
            return str(rendered or ""), None
        except Exception as exc:
            return "", ValueError(str(exc))
    try:
        from hhcortex.domain.shared_schedule import render_shared_schedule_version

        return render_shared_schedule_version(version, values or {})
    except Exception as exc:
        return "", ValueError(str(exc))


def _option_id(option: Any) -> str:
    if isinstance(option, dict):
        return _trim(option.get("id", ""))
    return _trim(getattr(option, "id", ""))


def _copy_user_with_shared_key(user: Any, key: Any) -> Any:
    api_key = _trim(_get(key, "api_key", "apiKey", ""))
    environment = _get(key, "internet_environment", "internetEnvironment", "")
    try:
        clone = copy.copy(user)
    except Exception:
        clone = user
    for name in ("code_buddy_api_key", "CodeBuddyAPIKey"):
        try:
            setattr(clone, name, api_key)
        except Exception:
            pass
    for name in ("code_buddy_base_url", "CodeBuddyBaseURL"):
        try:
            setattr(clone, name, "")
        except Exception:
            pass
    for name in ("code_buddy_internet_environment", "CodeBuddyInternetEnvironment"):
        try:
            setattr(clone, name, environment)
        except Exception:
            pass
    return clone


async def _shared_code_buddy_key(repo: Any) -> tuple[Any, bool]:
    if repo is None:
        return None, False
    users = getattr(repo, "users", None)
    for target in (users, repo):
        if target is None:
            continue
        fn = getattr(target, "shared_code_buddy_key", None) or getattr(target, "SharedCodeBuddyKey", None)
        if callable(fn):
            try:
                result = await gh.await_maybe(fn())
            except Exception:
                return None, False
            if isinstance(result, tuple):
                return (result[0], bool(result[1])) if len(result) > 1 else (result[0] if result else None, bool(result[0]) if result else False)
            return (result, result is not None) if result is not None else (None, False)
    return None, False


async def _default_runner(repo: Any, user_id: int) -> str:
    if repo is None or user_id <= 0:
        return ""
    runners = getattr(repo, "runners", None)
    for target in (runners, repo):
        if target is None:
            continue
        fn = getattr(target, "default_runner", None) or getattr(target, "DefaultRunner", None)
        if callable(fn):
            try:
                return _trim(await gh.await_maybe(fn(user_id)))
            except Exception:
                return ""
    return ""


async def _runner(repo: Any, runner_id: str) -> Any:
    if repo is None or not runner_id:
        return None
    runners = getattr(repo, "runners", None)
    for target in (runners, repo):
        if target is None:
            continue
        fn = getattr(target, "runner", None) or getattr(target, "Runner", None)
        if callable(fn):
            try:
                return await gh.await_maybe(fn(runner_id))
            except Exception:
                return None
    return None


async def _can_use_runner(repo: Any, runner: Any, project_id: str, user_id: int) -> bool:
    if repo is None or runner is None:
        return False
    runners = getattr(repo, "runners", None)
    for target in (runners, repo):
        if target is None:
            continue
        fn = getattr(target, "can_use_runner", None) or getattr(target, "CanUseRunner", None)
        if callable(fn):
            try:
                return bool(await gh.await_maybe(fn(runner, project_id, user_id)))
            except Exception:
                return False
    return False


async def schedule_login_runner(handler_or_repo: Any, user_id: int, project_id: str, engine: str) -> Any:
    if isinstance(handler_or_repo, int):  # pragma: no cover - argument order guard
        return None
    repo = handler_or_repo
    if repo is not None and not hasattr(repo, "runners"):
        repo = handler_repo(repo) or repo
    if repo is None or user_id <= 0 or not _assistant_supports_runner_login(engine):
        return None
    runner_id = await _default_runner(repo, user_id)
    if runner_id == "":
        return None
    machine = await _runner(repo, runner_id)
    if machine is None:
        return None
    if int(_get(machine, "owner_user_id", "ownerUserID", 0) or 0) != user_id:
        return None
    try:
        from hhcortex.domain.runner import (
            RuntimeAuthLocal,
            runner_runtime_auth_mode,
            runner_supports_cli_settings,
            runner_supports_provider,
            supports_runner_login,
        )

        if not supports_runner_login(engine):
            return None
        if not runner_supports_cli_settings(machine):
            return None
        if not runner_supports_provider(machine, engine):
            return None
        if runner_runtime_auth_mode(machine, engine) != RuntimeAuthLocal:
            return None
    except Exception:
        from .assistant_execution import _runner_supports_conversation_cli, runner_uses_local_login

        if not _runner_supports_conversation_cli(machine) or not runner_uses_local_login(machine, engine):
            return None
    if not await _can_use_runner(repo, machine, project_id, user_id):
        return None
    return machine


async def schedule_has_personal_credential(handler: Any, user: Any, project_id: str, engine: str) -> bool:
    key, _base = fm.assistant_engine_credential(user, engine)
    if key != "":
        return True
    machine = await schedule_login_runner(handler, int(getattr(user, "id", 0) or 0), project_id, engine)
    return machine is not None and _trim(_get(machine, "id", default="")) != ""


async def scheduled_assistant_default(handler: Any, user: Any, project_id: str, model: str) -> str:
    model = _trim(model)
    if not fm.assistant_model_unspecified(model):
        return model
    preferred = fm.personal_default_model(user)
    if preferred != "":
        return preferred
    for option in fm.assistant_engine_options(user, False):
        option_id = _option_id(option)
        if not await schedule_has_personal_credential(handler, user, project_id, option_id):
            continue
        if option_id == fm.ASSISTANT_ENGINE_CODEBUDDY:
            return model
        return fm.feature_default_model(user, option_id)
    return model


async def schedule_credential_user(handler: Any, user: Any, project_id: str, engine: str) -> tuple[Any, list[str] | None, bool]:
    if await schedule_has_personal_credential(handler, user, project_id, engine):
        return user, None, True
    repo = handler_repo(handler) or handler
    if engine != fm.ASSISTANT_ENGINE_CODEBUDDY or repo is None:
        return user, None, False
    key, found = await _shared_code_buddy_key(repo)
    if not found or key is None:
        return user, None, False
    api_key = _trim(_get(key, "api_key", "apiKey", ""))
    models = list(_get(key, "models", default=None) or [])
    sponsor_id = int(_get(key, "sponsor_id", "sponsorID", 0) or 0)
    if api_key == "" or not models or (sponsor_id != 0 and sponsor_id == int(getattr(user, "id", 0) or 0)):
        return user, None, False
    return _copy_user_with_shared_key(user, key), [str(m) for m in models], True


async def schedule_project_writer(handler: Any, project_id: str, user: Any) -> bool:
    repo = handler_repo(handler) or handler
    if repo is None:
        return False
    login = _trim(getattr(user, "login_name", ""))
    for target in (repo, getattr(repo, "users", None)):
        if target is None:
            continue
        fn = getattr(target, "is_platform_admin", None) or getattr(target, "IsPlatformAdmin", None)
        if callable(fn):
            try:
                if login and bool(await gh.await_maybe(fn(login))):
                    return True
            except Exception:
                pass
            break
    project = await _call_repo_obj(repo, ("project", "Project"), project_id, default=None)
    if project is None:
        return False
    check = getattr(project, "has_writable_member", None)
    if callable(check):
        return bool(check(int(getattr(user, "id", 0) or 0)))
    owner = int(_get(project, "owner_id", "ownerID", 0) or 0)
    if owner == int(getattr(user, "id", 0) or 0):
        return True
    for member in _get(project, "members", default=[]) or []:
        uid = int(_get(member, "user_id", "userID", 0) or 0)
        if uid == int(getattr(user, "id", 0) or 0):
            return _get(member, "role", default="") in ("owner", "admin", "editor", "member", "write", "maintainer")
    return False


class AssistantScheduleMixin:
    async def validate_scheduled_assets(self, ctx: Any, project_id: str) -> None:
        try:
            from .assistant_schedule_assets import AssistantScheduleAssetsMixin

            await AssistantScheduleAssetsMixin.validate_scheduled_assets(self, ctx, project_id)
        except ImportError:  # pragma: no cover - module always exists in tree
            return

    async def prepare_schedule_job(self, job: Any) -> tuple[str, Exception | None]:
        message, _session_id, err = await self.run_schedule_job_prompt(job)
        return message, err

    async def run_schedule_job_prompt(self, job: Any) -> tuple[str, str, Exception | None]:
        return await self.run_schedule_job_prompt_reporting(job, None)

    async def run_schedule_job_prompt_reporting(self, job: Any, opened: Any) -> tuple[str, str, Exception | None]:
        result, err = await self.run_schedule_job_prompt_result(job, opened)
        return result.message, result.session_id, err

    async def run_schedule_job_prompt_result(self, job: Any, opened: Any = None) -> tuple[ScheduledAssistantRunResult, Exception | None]:
        result = ScheduledAssistantRunResult()
        repo = handler_repo(self)
        if self is None or repo is None:
            return result, ValueError("未连接数据源")
        from .assistant_write import ASSISTANT_APPROVAL_AUTO, assistant_exec_mode_for_approval, with_assistant_exec_mode

        ctx: dict[str, Any] = _language_ctx(_trim(_get(job, "language", default="")) or "zh")
        ctx = with_assistant_exec_mode(ctx, assistant_exec_mode_for_approval(ASSISTANT_APPROVAL_AUTO))
        prompt = _trim(_get(job, "assistant_prompt", "assistantPrompt", ""))
        shared_id = _trim(_get(job, "shared_task_id", "sharedTaskID", ""))
        if shared_id != "":
            version = await _call_repo_obj(
                repo,
                ("shared_schedule_version", "SharedScheduleVersion"),
                shared_id,
                int(_get(job, "shared_task_version", "sharedTaskVersion", 0) or 0),
                default=None,
            )
            if version is None:
                try:
                    await _call_repo_obj(
                        repo,
                        ("shared_schedule_version", "SharedScheduleVersion"),
                        shared_id,
                        int(_get(job, "shared_task_version", "sharedTaskVersion", 0) or 0),
                        default=None,
                    )
                except Exception as exc:
                    return result, ValueError(f"读取订阅版本失败：{exc}")
                return result, ValueError("读取订阅版本失败：记录不存在")
            values = _get(job, "parameter_values", "parameterValues", {}) or {}
            prompt, render_err = await _render_shared_version(version, dict(values))
            if render_err is not None:
                return result, render_err
            try:
                validate = await _call_repo_obj(
                    repo, ("validate_shared_schedule_assets", "ValidateSharedScheduleAssets"), version, default=None
                )
            except Exception as exc:
                return result, ValueError(str(exc))
            if isinstance(validate, Exception):
                return result, validate
            if isinstance(validate, str) and validate:
                return result, ValueError(validate)
            refs = list(_get(version, "references", default=[]) or [])
            try:
                job.references = copy.deepcopy(refs)
            except Exception:
                pass
            ctx = with_scheduled_assets(
                ctx,
                ScheduledAssets(project_id=_trim(_get(job, "project_id", "projectID", "")), version=version),
            )
        if prompt == "":
            return result, None
        model_requested = _trim(_get(job, "assistant_model", "assistantModel", ""))
        user, shared, user_err = await self.schedule_job_assistant_user(job, model_requested)
        if user_err is not None:
            return result, user_err
        model = await scheduled_assistant_default(self, user, _trim(_get(job, "project_id", "projectID", "")), model_requested)
        if shared:
            from .assistant_sponsor import assistant_sponsored_model_for
            from .schedule import schedule_shared_requested_model

            allowed, ok = assistant_sponsored_model_for(shared, schedule_shared_requested_model(model))
            if not ok:
                return result, ValueError(
                    "定时任务使用平台共享 Key 执行，只能用平台管理员允许的模型（%s），任务指定的 %s 不在其中，"
                    "本次没有运行；请在定时任务里改选允许的模型，或在个人配置中填写自己的 Key"
                    % ("、".join(shared), model)
                )
            model = allowed
        try:
            refs = await self.normalize_scheduled_references_in(
                ctx, _trim(_get(job, "project_id", "projectID", "")), list(_get(job, "references", default=[]) or [])
            )
        except Exception as exc:
            return result, ValueError(str(exc)) if not isinstance(exc, ValueError) else exc
        from hhcortex.domain.models import AssistantTask

        task = AssistantTask(
            name=_trim(_get(job, "name", default="")),
            prompt=prompt,
            references=list(refs or []),
            model=model,
            project_id=_trim(_get(job, "project_id", "projectID", "")),
            notifications=copy.deepcopy(list(_get(job, "notifications", default=[]) or [])),
        )
        try:
            from hhcortex.assistant import clone_notification_bindings

            task.notifications = clone_notification_bindings(task.notifications)
        except Exception:
            pass
        ctx = with_assistant_session_origin(ctx, "scheduled", _trim(_get(job, "id", default="")))

        def on_usage(used_model: str, usage: Any) -> None:
            result.model, result.usage = used_model, usage

        policy = ScheduledSessionPolicy(
            keep_history=True,
            timeout=_execution_timeout(job),
            opened=opened,
            report_usage=on_usage,
        )
        if _uses_fixed_session(job):
            policy.continue_session = _trim(_get(job, "fixed_session_id", "fixedSessionID", ""))
        ctx = with_scheduled_session_policy(ctx, policy)
        try:
            ctx_obj = _CtxAdapter(ctx)
            if getattr(self, "execute_assistant_task", None) is not None:
                await gh.await_maybe(self.execute_assistant_task(ctx_obj, user, task))
            else:
                from .assistant_tasks import AssistantTasksMixin

                await gh.await_maybe(AssistantTasksMixin.execute_assistant_task(self, user, task))
        except Exception as exc:
            if str(exc) == "assistant busy":
                return result, exc
            if not _trim(getattr(task, "last_error", "")):
                task.last_status, task.last_error = "error", str(exc)
        try:
            prune = getattr(self, "prune_scheduled_task_sessions", None)
            if prune is not None:
                await gh.await_maybe(prune(job))
        except Exception:
            pass
        result.message = getattr(task, "last_message", "")
        result.session_id = getattr(task, "session_id", "")
        err_msg = _trim(getattr(task, "last_error", ""))
        if err_msg != "" and getattr(task, "last_status", "") == "error":
            return result, ValueError(err_msg)
        if getattr(task, "last_status", "") == "error":
            return result, ValueError(err_msg or "生成已停止")
        notification_result = getattr(task, "notification_result", "")
        result.message = notification_result if notification_result else result.message
        return result, None

    async def normalize_scheduled_references(self, project_id: str, refs: list[Any] | None) -> list[Any]:
        return await self.normalize_scheduled_references_in({}, project_id, refs)

    async def normalize_scheduled_references_in(self, ctx: Any, project_id: str, refs: list[Any] | None) -> list[Any]:
        try:
            await self.validate_scheduled_assets(ctx, project_id)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        values = list(refs or [])
        if not values:
            return []
        if len(values) > 12:
            raise ValueError("AI 定时任务最多引用 12 个项目资产")
        allowed = {"agent", "skill", "sop", "issue", "run", "repository"}
        seen: set[str] = set()
        out: list[Any] = []
        from hhcortex.domain.models import AssistantReference

        for raw in values:
            typ = _trim(_get(raw, "type", default=""))
            asset_id = _trim(_get(raw, "id", default=""))
            if typ not in allowed:
                raise ValueError("定时任务引用的项目资产类型无效")
            if asset_id == "":
                raise ValueError("定时任务引用的项目资产无效")
            key = typ + "\0" + asset_id
            if key in seen:
                continue
            seen.add(key)
            try:
                canonical, _missing = await self.workbench_reference(
                    AssistantReference(type=typ, id=asset_id), project_id
                )
            except Exception as exc:
                raise ValueError(f"定时任务引用资产 {typ}/{asset_id} 不可用：{exc}") from exc
            out.append(AssistantReference(type=_trim(_get(canonical, "type", default="")), id=_trim(_get(canonical, "id", default=""))))
        return out

    async def workbench_reference(self, ref: Any, project_id: str) -> tuple[Any, bool]:
        fn = getattr(self, "workbenchReference", None)
        if callable(fn):
            return await gh.await_maybe(fn(ref, project_id))
        repo = handler_repo(self)
        typ = _trim(_get(ref, "type", default=""))
        asset_id = _trim(_get(ref, "id", default=""))
        if repo is None:
            raise ValueError("未连接数据源")
        from hhcortex.domain.models import AssistantReference
        lookup = {
            "agent": ("agent", "Agent"),
            "skill": ("skill", "Skill"),
            "sop": ("workflow", "Workflow"),
            "issue": ("issue", "Issue"),
            "run": ("run_state", "RunState"),
            "repository": ("repository", "Repository"),
        }
        names = lookup.get(typ)
        if names is None:
            raise ValueError("无效的项目资产类型")
        value = await _call_repo_obj(repo, names, asset_id, default=None)
        if value is None:
            raise ValueError("资产不存在")
        item_project = _trim(_get(value, "project_id", "projectID", ""))
        shared = bool(_get(value, "shared", default=False))
        generic = bool(_get(value, "generic", default=False))
        if typ == "run":
            execution = _get(value, "execution_context", "executionContext", None)
            item_project = _trim(_get(execution, "project_id", "projectID", "")) if execution is not None else ""
        if item_project != "" and item_project != project_id and not shared and not generic:
            raise ValueError("资产不属于当前项目")
        canonical_id = _trim(_get(value, "id", default="")) or asset_id
        return AssistantReference(type=typ, id=canonical_id, name=_get(value, "name", default="") or _get(value, "title", default="")), False

    async def scheduled_message_references(self, project_id: str, refs: list[Any] | None) -> list[Any]:
        from hhcortex.domain.models import AssistantReference

        repo = handler_repo(self)
        out: list[Any] = []

        for ref in refs or []:
            canonical, _missing = await self.workbench_reference(ref, project_id)
            typ = _trim(_get(ref, "type", default=""))
            rid = _trim(_get(ref, "id", default=""))
            owner_project = project_id
            item: Any = None
            if repo is not None:
                if typ == "issue":
                    item = await _call_repo_obj(repo, ("issue", "Issue"), rid, default=None)
                    if item is not None:
                        owner_project = _trim(_get(item, "project_id", "projectID", "")) or owner_project
                elif typ == "run":
                    item = await _call_repo_obj(repo, ("run_state", "RunState"), rid, default=None)
                    if item is not None:
                        execution = _get(item, "execution_context", "executionContext", None)
                        owner_project = _trim(_get(execution, "project_id", "projectID", "")) or owner_project
                elif typ == "repository":
                    item = await _call_repo_obj(repo, ("repository", "Repository"), rid, default=None)
                    if item is not None:
                        owner_project = _trim(_get(item, "project_id", "projectID", "")) or owner_project
                elif typ == "agent":
                    item = await _call_repo_obj(repo, ("agent", "Agent"), rid, default=None)
                    if item is not None and bool(_get(item, "shared", default=False)):
                        owner_project = _trim(_get(item, "project_id", "projectID", "")) or owner_project
                elif typ == "skill":
                    item = await _call_repo_obj(repo, ("skill", "Skill"), rid, default=None)
                    if item is not None and bool(_get(item, "shared", default=False)):
                        owner_project = _trim(_get(item, "project_id", "projectID", "")) or owner_project
                elif typ == "sop":
                    item = await _call_repo_obj(repo, ("workflow", "Workflow"), rid, default=None)
                    if item is not None and (
                        bool(_get(item, "shared", default=False)) or bool(_get(item, "generic", default=False))
                    ):
                        owner_project = _trim(_get(item, "project_id", "projectID", "")) or owner_project
            try:
                canonical.project_id = owner_project
            except Exception:
                pass
            project = await _call_repo_obj(repo, ("project", "Project"), owner_project, default=None) if repo is not None else None
            if project is not None:
                try:
                    canonical.project_name = _trim(_get(project, "name", default=""))
                except Exception:
                    pass
            out.append(canonical if isinstance(canonical, AssistantReference) else AssistantReference(type=_trim(_get(canonical, "type", default="")), id=_trim(_get(canonical, "id", default=""))))
        return out

    async def schedule_job_assistant_user(self, job: Any, model: str) -> tuple[Any, list[str] | None, Exception | None]:
        run_as = int(_get(job, "run_as_user_id", "runAsUserID", 0) or 0)
        if run_as > 0:
            return await self.schedule_job_run_as_user(job, model)
        repo = handler_repo(self)
        candidates: list[Any] = []
        seen_ids: set[int] = set()

        async def add(user_id: int) -> None:
            if user_id <= 0 or repo is None or user_id in seen_ids:
                return
            seen_ids.add(user_id)
            user = await _call_repo_obj(repo, ("user", "User"), user_id, default=None)
            if isinstance(user, tuple):
                user = user[0] if user else None
            if user is not None:
                disabled = getattr(user, "disabled", None)
                is_disabled = disabled() if callable(disabled) else bool(disabled)
                if not is_disabled:
                    candidates.append(user)

        project_id = _trim(_get(job, "project_id", "projectID", ""))
        project = await _call_repo_obj(repo, ("project", "Project"), project_id, default=None) if repo is not None else None
        if project is not None:
            await add(int(_get(project, "owner_id", "ownerID", 0) or 0))
        if _trim(_get(job, "shared_task_id", "sharedTaskID", "")) == "":
            await add(int(_get(job, "owner_user_id", "ownerUserID", 0) or 0))
        for user in candidates:
            default_model = await scheduled_assistant_default(self, user, project_id, model)
            engine, _ident = fm.assistant_model_engine(default_model)
            if await schedule_has_personal_credential(self, user, project_id, engine):
                return user, None, None
        engine, _ident = fm.assistant_model_engine(model)
        for user in candidates:
            cred_user, shared, ok = await schedule_credential_user(self, user, project_id, engine)
            if ok:
                return cred_user, shared, None
        if fm.assistant_model_unspecified(model):
            return None, None, ValueError("项目 Owner 缺少可用的执行器凭据。请编辑并保存一次任务，以你的凭据执行")
        return None, None, ValueError(
            f"项目 Owner 缺少 {fm.assistant_engine_label(engine)} 凭据。请编辑并保存一次任务，以你的凭据执行"
        )

    async def schedule_job_run_as_user(self, job: Any, model: str) -> tuple[Any, list[str] | None, Exception | None]:
        repo = handler_repo(self)
        run_as = int(_get(job, "run_as_user_id", "runAsUserID", 0) or 0)
        name = _trim(_get(job, "run_as_name", "runAsName", "")) or f"用户 {run_as}"
        user = await _call_repo_obj(repo, ("user", "User"), run_as, default=None) if repo is not None else None
        if isinstance(user, tuple):
            user = user[0] if user else None
        if user is None:
            return None, None, ValueError(f"任务保存人 {name} 的账号已不存在，请编辑并保存一次任务，以你的凭据执行")
        disabled = getattr(user, "disabled", None)
        is_disabled = disabled() if callable(disabled) else bool(disabled)
        if is_disabled:
            return None, None, ValueError(f"任务保存人 {name} 的账号已停用，请编辑并保存一次任务，以你的凭据执行")
        project_id = _trim(_get(job, "project_id", "projectID", ""))
        if not await schedule_project_writer(self, project_id, user):
            return None, None, ValueError(f"{name} 已不是该项目的可写成员，请编辑并保存一次任务，以你的凭据执行")
        default_model = await scheduled_assistant_default(self, user, project_id, model)
        engine, _ident = fm.assistant_model_engine(default_model)
        run_user, shared, ok = await schedule_credential_user(self, user, project_id, engine)
        if not ok:
            if fm.assistant_model_unspecified(model):
                return None, None, ValueError(f"任务保存人 {name} 缺少可用的执行器凭据，请在个人配置中设置")
            if _assistant_supports_runner_login(engine):
                return None, None, ValueError(
                    f"任务保存人 {name} 缺少 {fm.assistant_engine_label(engine)} 凭据，"
                    "请将其默认执行机器共享给该项目并启用账号登录，或在个人配置填写 API Key"
                )
            if engine != fm.ASSISTANT_ENGINE_CODEBUDDY:
                return None, None, ValueError(
                    f"执行提示词需要 {name} 的 {fm.assistant_engine_label(engine)} API Key：请在该账号的个人配置中配置"
                )
            return None, None, ValueError(
                f"执行提示词需要 {name} 的 CodeBuddy API Key，平台也没有配置共享 Key："
                "请在该账号的个人配置中设置，或联系平台管理员配置共享 Key"
            )
        return run_user, shared, None

    prepareScheduleJob = prepare_schedule_job
    runScheduleJobPrompt = run_schedule_job_prompt
    runScheduleJobPromptReporting = run_schedule_job_prompt_reporting
    runScheduleJobPromptResult = run_schedule_job_prompt_result
    normalizeScheduledReferences = normalize_scheduled_references
    normalizeScheduledReferencesIn = normalize_scheduled_references_in
    scheduledMessageReferences = scheduled_message_references
    scheduleJobAssistantUser = schedule_job_assistant_user
    scheduleJobRunAsUser = schedule_job_run_as_user


class _CtxAdapter:
    """Pass-through context object exposing mapping keys as attributes."""

    def __init__(self, mapping: dict[str, Any]) -> None:
        self._mapping = mapping

    def __getattr__(self, name: str) -> Any:
        if name in self._mapping:
            return self._mapping[name]
        raise AttributeError(name)

    def get(self, key: str, default: Any = None) -> Any:
        return self._mapping.get(key, default)


def register_routes(server: Any) -> None:
    """No HTTP routes in this helper module."""


__all__ = [
    "AssistantScheduleMixin",
    "ScheduledAssistantRunResult",
    "ScheduledSessionPolicy",
    "ScheduledUsageReport",
    "register_routes",
    "schedule_credential_user",
    "schedule_has_personal_credential",
    "schedule_login_runner",
    "schedule_project_writer",
    "scheduled_assistant_default",
    "scheduled_session_policy_from",
    "scheduled_usage_report_from",
    "validate_scheduled_run_drafts",
    "with_scheduled_session_policy",
    "with_scheduled_usage_report",
]