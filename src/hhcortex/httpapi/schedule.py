"""Schedule job endpoints."""

from __future__ import annotations

import copy
import datetime as dt
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import feature_model as fm
from . import gin_helpers as gh
from . import language as lang_module
from . import project_access as pa
from .schedule_executions import ScheduleExecutionsMixin
from .shared_schedules import SharedSchedulesMixin, _attr, _repo_call, _store_of, _with_next_run

BASELINE_ALIGN_WORKFLOW_VERSION = 8
BASELINE_ALIGN_VERIFY_SCRIPT = r'''set -e
if git diff --name-only --diff-filter=U | grep -q .; then echo "仍有未解决冲突（git status 显示 unmerged）"; exit 1; fi
p=$(git log -1 --format=%P 2>/dev/null || true)
case "$p" in *\ *) ;; *) echo "HEAD 不是合并提交：尚未实际执行 git merge，只输出了计划"; exit 1;; esac
check=$(git diff --check HEAD^ HEAD || true)
markers=$(printf '%s\n' "$check" | grep 'leftover conflict marker' || true)
if [ -n "$markers" ]; then
  echo "提交中残留冲突标记，请逐块解决后再提交"
  printf '%s\n' "$check"
  exit 1
fi
if [ -n "$check" ]; then
  echo "提示：合并提交含空白类 diff --check 告警，不阻断基线合入"
  printf '%s\n' "$check"
fi
echo "校验通过：HEAD 为合并提交，无未解决冲突与残留标记"'''

_SCHEDULE_JOB_CHANGED_MESSAGE = "定时任务已被其他成员修改或移动，请刷新后重试"
_PENDING_TRIGGER_CONFIG_MESSAGE = "当前项目已有触发配置，请刷新后编辑已有配置"
_MISSING_CODEBUDDY_KEY = (
    "你还没有配置 CodeBuddy API Key，平台也没有配置共享 Key，定时任务无法执行："
    "请先在个人配置中填写自己的 Key，或联系平台管理员配置共享 Key"
)


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _is_zero_time(value: dt.datetime | None) -> bool:
    return value is None or value.year <= 1


def _go_utc_stamp() -> str:
    now = _now_utc()
    return now.strftime("%Y%m%d%H%M%S") + f".{now.microsecond:06d}000"


def _lang_text(lang: str, zh: str, en: str) -> str:
    try:
        from hhcortex import locale

        return locale.text(lang, zh, en)
    except Exception:
        return zh if lang != "en" else en


def _text(request: Request, zh: str, en: str) -> str:
    return _lang_text(lang_module.request_language(request), zh, en)


def _clone_references(refs: list[Any] | None) -> list[Any]:
    values = list(refs or [])
    try:
        from hhcortex.assistant import clone_assistant_references

        cloned = clone_assistant_references(values)
        return list(cloned or [])
    except Exception:
        return copy.deepcopy(values)


def assistant_scheduled_model(model_id: str, catalog: Any) -> str:
    engine, model = fm.assistant_model_engine(model_id)
    if fm.assistant_valid_engine_model(model):
        if engine != fm.ASSISTANT_ENGINE_CODEBUDDY or (
            model == fm.ASSISTANT_DEFAULT_MODEL and fm.assistant_model_has_engine_prefix(model_id)
        ):
            return engine + ":" + model
        return model
    try:
        from .assistant_models import assistant_allowed_model

        return assistant_allowed_model(model_id, catalog or {})
    except Exception:
        return model


def schedule_shared_requested_model(model: str) -> str:
    engine, ident = fm.assistant_model_engine(model)
    if engine == fm.ASSISTANT_ENGINE_CODEBUDDY:
        if fm.code_buddy_is_default_model(ident):
            return ""
        return ident
    return (model or "").strip()


def schedule_user_name(user: Any) -> str:
    login = str(getattr(user, "login_name", "") or "").strip()
    chinese = str(getattr(user, "chinese_name", "") or "").strip()
    if login != "":
        return login
    if chinese != "":
        return chinese
    return f"用户 {int(getattr(user, 'id', 0) or 0)}"


def schedule_run_config_unchanged(prior: Any, job: Any) -> bool:
    prior_id = str(getattr(prior, "id", "") or "")
    job_id = str(getattr(job, "id", "") or "")
    if prior_id == "" or prior_id != job_id:
        return False
    if not bool(getattr(prior, "skip_dispatch", False)) or not bool(
        getattr(job, "skip_dispatch", False)
    ):
        return False
    fields = ("project_id", "assistant_prompt", "assistant_model", "shared_task_id", "shared_task_version")
    for field in fields:
        if getattr(prior, field, None) != getattr(job, field, None):
            return False
    prior_params = getattr(prior, "parameter_values", None) or {}
    job_params = getattr(job, "parameter_values", None) or {}
    return dict(prior_params) == dict(job_params)


def schedule_stop_allowed(prior: Any, request_job: Any, current: Any) -> bool:
    return str(getattr(current, "project_id", "") or "") == str(
        getattr(prior, "project_id", "") or ""
    ) and schedule_run_config_unchanged(current, request_job)


def schedule_missing_key_error(engine: str) -> str:
    try:
        from hhcortex.domain.constants import RunnerVersionCLISettings
        from hhcortex.domain.runner import supports_runner_login
    except Exception:
        supports_runner_login = lambda value: (value or "").lower() in (
            "codex",
            "claude-code",
            "agy",
        )
        RunnerVersionCLISettings = "0.10.2"
    if supports_runner_login(engine):
        return (
            f"你还没有可用的 {fm.assistant_engine_label(engine)} 凭据，请将默认执行机器共享给该项目并启用账号登录"
            f"（Runner {RunnerVersionCLISettings} 及以上），或在个人配置填写 API Key"
        )
    if engine != fm.ASSISTANT_ENGINE_CODEBUDDY:
        return fm.assistant_engine_missing_key(engine)
    return _MISSING_CODEBUDDY_KEY


async def schedule_login_runner(store: Any, user_id: int, project_id: str, engine: str) -> Any:
    try:
        from hhcortex.domain import runner as runner_domain
    except Exception:
        return None
    if store is None or user_id <= 0 or not runner_domain.supports_runner_login(engine):
        return None
    runners = _attr(store, "runners", default=None)
    if runners is None:
        return None
    runner_id = await gh.await_maybe(runners.default_runner(user_id))
    if runner_id == "":
        return None
    machine = await gh.await_maybe(runners.runner(runner_id))
    if machine is None:
        return None
    if int(getattr(machine, "owner_user_id", 0) or 0) != user_id:
        return None
    if not runner_domain.runner_supports_cli_settings(machine):
        return None
    if not runner_domain.runner_supports_provider(machine, engine):
        return None
    if not runner_domain.supports_runner_login(engine):
        return None
    if runner_domain.runner_runtime_auth_mode(machine, engine) != runner_domain.RuntimeAuthLocal:
        return None
    can_use = await gh.await_maybe(runners.can_use_runner(machine, project_id, user_id))
    if not can_use:
        return None
    return machine


async def schedule_has_personal_credential(store: Any, user: Any, project_id: str, engine: str) -> bool:
    key, _base = fm.assistant_engine_credential(user, engine)
    if key != "":
        return True
    machine = await schedule_login_runner(store, int(getattr(user, "id", 0) or 0), project_id, engine)
    return machine is not None


async def scheduled_assistant_default(store: Any, user: Any, project_id: str, model: str) -> str:
    model = (model or "").strip()
    if not fm.assistant_model_unspecified(model):
        return model
    preferred = fm.personal_default_model(user)
    if preferred != "":
        return preferred
    for option in fm.assistant_engine_options(user, False):
        option_id = str(option.get("id", "") or "")
        if not await schedule_has_personal_credential(store, user, project_id, option_id):
            continue
        if option_id == fm.ASSISTANT_ENGINE_CODEBUDDY:
            return model
        return fm.feature_default_model(user, option_id)
    return model


async def schedule_credential_user(
    store: Any, user: Any, project_id: str, engine: str
) -> tuple[Any, list[str] | None, bool]:
    if await schedule_has_personal_credential(store, user, project_id, engine):
        return user, None, True
    if engine != fm.ASSISTANT_ENGINE_CODEBUDDY or store is None:
        return user, None, False
    users_repo = _attr(store, "users", default=None)
    if users_repo is None:
        return user, None, False
    try:
        key, found = await gh.await_maybe(users_repo.shared_code_buddy_key())
    except Exception:
        return user, None, False
    if not found or key is None:
        return user, None, False
    api_key = str(getattr(key, "api_key", "") or "").strip()
    models = list(getattr(key, "models", None) or [])
    sponsor_id = int(getattr(key, "sponsor_id", 0) or 0)
    if api_key == "" or not models or (sponsor_id != 0 and sponsor_id == int(getattr(user, "id", 0) or 0)):
        return user, None, False
    return user, models, True


def align_workflow_uses_platform_agent(workflow: Any) -> bool:
    try:
        from hhcortex.domain.constants import BaselineAlignAgentID
    except Exception:
        BaselineAlignAgentID = "baseline-align-resolver"
    for node in list(getattr(workflow, "nodes", None) or []):
        if (
            getattr(node, "id", "") == "resolve"
            and getattr(node, "type", "") == "agent"
            and getattr(node, "agent_id", "") == BaselineAlignAgentID
        ):
            return True
    return False


def scheduled_repository_context(repo: Any) -> Any:
    from hhcortex.domain.models import RepositoryContext
    from hhcortex.domain.workflow import normalize_integrate_branch

    integrate = normalize_integrate_branch(str(getattr(repo, "integrate_branch", "") or ""))
    base = integrate
    if base == "":
        base = str(getattr(repo, "default_branch", "") or "").strip()
    return RepositoryContext(
        repository_id=str(getattr(repo, "id", "") or ""),
        provider=str(getattr(repo, "provider", "") or ""),
        name=str(getattr(repo, "name", "") or ""),
        gongfeng_project_id=str(getattr(repo, "gongfeng_project_id", "") or ""),
        web_url=str(getattr(repo, "web_url", "") or ""),
        clone_url=str(getattr(repo, "clone_url", "") or ""),
        local_path=str(getattr(repo, "local_path", "") or ""),
        base_branch=base,
        integrate_branch=integrate,
        default_branch=str(getattr(repo, "default_branch", "") or ""),
    )


def _is_schedule_job_changed(err: BaseException) -> bool:
    try:
        from hhcortex.repo.schedule_jobs import ERR_SCHEDULE_JOB_CHANGED

        if str(err) == ERR_SCHEDULE_JOB_CHANGED:
            return True
    except Exception:
        return str(err) == _SCHEDULE_JOB_CHANGED_MESSAGE
    return False


def _is_trigger_exists(err: BaseException) -> bool:
    try:
        from hhcortex.repo.schedule_trigger_config import ProjectTriggerConfigExistsError

        if isinstance(err, ProjectTriggerConfigExistsError):
            return True
    except Exception:
        return str(err) == _PENDING_TRIGGER_CONFIG_MESSAGE
    return type(err).__name__ == "ProjectTriggerConfigExistsError" or str(err) == _PENDING_TRIGGER_CONFIG_MESSAGE


def _rfc3339_utc(value: dt.datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    value = value.astimezone(dt.UTC)
    if value.microsecond:
        text = value.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip("0").rstrip(".")
        return text + "Z"
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


class ScheduleHandlers(SharedSchedulesMixin, ScheduleExecutionsMixin):
    """Handler group for schedule jobs, shared schedules and execution history."""

    def __init__(
        self,
        server: Any,
        *,
        notifications: Any = None,
        assistant: Any = None,
        schedule: Any = None,
        store: Any = None,
    ) -> None:
        self.server = server
        self.store = store if store is not None else _store_of(self, server)
        self.notifications = notifications
        self.assistant = assistant
        if schedule is not None:
            self.schedule = schedule
        else:
            self.schedule = getattr(server, "schedule", None)

    def _catalog(self, server: Any) -> Any:
        store = _store_of(self, server)
        return _attr(store, "catalog", default=None)

    def _assistant_handler(self, server: Any) -> Any:
        if self.assistant is not None:
            return self.assistant
        handlers = getattr(server, "handlers", None)
        if isinstance(handlers, dict):
            candidate = handlers.get("assistant")
            if candidate is not None:
                return candidate
        return None

    async def _notifications_handler(self, server: Any) -> Any:
        if self.notifications is not None:
            return self.notifications
        handlers = getattr(server, "handlers", None)
        if isinstance(handlers, dict):
            candidate = handlers.get("notifications")
            if candidate is not None:
                self.notifications = candidate
                return candidate
        try:
            from .notifications import NotificationHandlers

            self.notifications = NotificationHandlers(server)
        except Exception:
            return None
        return self.notifications

    async def preview_schedule_cron(self, request: Request, server: Any) -> Response:
        expression = gh.query(request, "cron").strip()
        try:
            from hhcortex import cronexpr

            pattern = cronexpr.parse(expression)
            location = getattr(cronexpr, "LOCATION", None)
            zone_name = getattr(location, "key", None) or str(location or "Asia/Shanghai")
            out: list[str] = []
            anchor = _now_utc()
            for _ in range(3):
                try:
                    at = pattern.next(anchor)
                except Exception:
                    break
                out.append(_rfc3339_utc(at))
                anchor = at
        except Exception as err:
            return gh.json_response({"error": str(err)}, 400)
        return gh.json_response({"next": out, "timezone": zone_name})

    async def schedule_jobs(self, request: Request, server: Any) -> Response:
        from hhcortex.domain.models import ScheduleJob

        method = request.method.upper()
        catalog = self._catalog(server)
        if method == "GET":
            jobs = await _repo_call(catalog, ("schedule_jobs",), default=[])
            return gh.json_response(
                await self.visible_schedule_jobs(request, server, list(jobs or []))
            )
        if method not in ("PUT", "POST"):
            return gh.json_response({"error": "method not allowed"}, 405)
        try:
            job = await gh.decode(request, ScheduleJob)
        except gh.HTTPError as err:
            return gh.respond(err)
        if not isinstance(job, ScheduleJob):
            return gh.json_response({"error": "invalid request body"}, 400)
        existing_job = await _repo_call(catalog, ("schedule_job",), job.id, default=None) if job.id else None
        existing_job = existing_job if existing_job is not None else ScheduleJob()
        job.language = lang_module.request_language(request)
        if job.project_id == "":
            job.project_id = "platform"
        if existing_job.id != "":
            denied = await self.require_schedule_job(request, server, existing_job, True)
            if denied is not None:
                return denied
            if existing_job.project_id != job.project_id:
                denied = await self.require_schedule_project(request, server, job.project_id, True)
                if denied is not None:
                    return denied
        else:
            denied = await self.require_schedule_project(request, server, job.project_id, True)
            if denied is not None:
                return denied
        denied = await self.bind_shared_schedule(request, server, job, existing_job)
        if denied is not None:
            return denied
        if not job.skip_dispatch and (job.name or "").strip() == "":
            job.name = _text(request, "触发配置", "LOOP trigger")
        if (job.name or "").strip() == "":
            return gh.json_response({"error": "name is required"}, 400)
        job.cron = (job.cron or "").strip()
        job.assistant_prompt = (job.assistant_prompt or "").strip()
        job.assistant_model = (job.assistant_model or "").strip()
        job.references = _clone_references(job.references)
        job.workflow_id = (job.workflow_id or "").strip()
        try:
            from hhcortex.domain.workflow import (
                DefaultScheduleIssueStatuses,
                MaxScheduleDispatch,
                normalize_schedule_issue_statuses,
                normalize_schedule_source,
            )

            source = normalize_schedule_source(job.source)
        except Exception as err:
            return gh.json_response({"error": str(err)}, 400)
        job.source = source
        if job.skip_dispatch:
            if job.assistant_prompt == "" and job.shared_task_id == "":
                return gh.json_response({"error": "AI 定时任务必须填写提示词"}, 400)
            try:
                from hhcortex.domain.schedule_execution import (
                    ScheduleSessionFixed,
                    normalize_schedule_session_keep,
                    normalize_schedule_timeout_minutes,
                    schedule_job_uses_fixed_session,
                )

                job.timeout_minutes = normalize_schedule_timeout_minutes(job.timeout_minutes)
            except Exception as err:
                return gh.json_response({"error": str(err)}, 400)
            job.workflow_id = ""
            job.use_issue_workflow = False
            job.issue_statuses = []
            job.max_dispatch = 0
            job.source = ""
            if job.references and job.shared_task_id == "":
                assistant = self._assistant_handler(server)
                normalize = getattr(assistant, "normalize_scheduled_references", None) if assistant is not None else None
                if not callable(normalize):
                    return gh.json_response({"error": "AI 定时任务引用功能未就绪"}, 503)
                try:
                    refs = await gh.await_maybe(normalize(job.project_id, job.references))
                except Exception as err:
                    return gh.json_response({"error": str(err)}, 400)
                job.references = list(refs or [])
        else:
            job.references = []
            if job.max_dispatch < 0 or job.max_dispatch > MaxScheduleDispatch:
                return gh.json_response(
                    {"error": "单次最多触发需求数必须为 1–10，不配置时默认为 10"}, 400
                )
            if job.workflow_id == "":
                return gh.json_response({"error": "触发任务必须选择默认 LOOP"}, 400)
            job.assistant_prompt = ""
            job.assistant_model = ""
            job.timeout_minutes = 0
            job.issue_statuses = normalize_schedule_issue_statuses(job.issue_statuses)
            if not job.issue_statuses:
                job.issue_statuses = list(DefaultScheduleIssueStatuses)
        if job.workflow_id != "":
            workflow = await _repo_call(catalog, ("workflow",), job.workflow_id, default=None)
            if workflow is None:
                return gh.json_response({"error": "workflow not found"}, 400)
        if job.cron != "":
            try:
                from hhcortex import cronexpr

                cronexpr.parse(job.cron)
            except Exception:
                return gh.json_response(
                    {"error": "Cron 表达式无效，需为 5 段（分 时 日 月 周，东八区），例如 0 * * * *"}, 400
                )
            job.interval_sec = 0
        elif job.interval_sec < 30:
            job.interval_sec = 300
        requested_model = job.assistant_model
        if job.skip_dispatch:
            try:
                from .assistant_models import assistant_fixed_catalog

                catalog_value = assistant_fixed_catalog()
            except Exception:
                catalog_value = {}
            job.assistant_model = assistant_scheduled_model(job.assistant_model, catalog_value)
        if job.project_id == "":
            job.project_id = "platform"
        project = await pa._project(_store_of(self, server), job.project_id)
        if project is not None and int(getattr(project, "owner_id", 0) or 0) > 0:
            job.owner_user_id = int(getattr(project, "owner_id", 0) or 0)
        elif job.shared_task_id == "":
            job.owner_user_id = existing_job.owner_user_id
        denied = await self.bind_schedule_run_as(request, server, job, existing_job, requested_model)
        if denied is not None:
            return denied
        if job.id == "":
            job.id = "job-" + _go_utc_stamp()
        else:
            existing = await _repo_call(catalog, ("schedule_job",), job.id, default=None)
            if existing is not None:
                if _is_zero_time(job.last_run_at):
                    job.last_run_at = existing.last_run_at
                    job.last_status = existing.last_status
                    job.last_error = existing.last_error
                    job.last_pulled = existing.last_pulled
                    job.last_dispatched = existing.last_dispatched
                    job.last_assistant_message = existing.last_assistant_message
                if _is_zero_time(job.created_at):
                    job.created_at = existing.created_at
                if job.owner_user_id == 0 and job.shared_task_id == "":
                    job.owner_user_id = existing.owner_user_id
                if not job.blockers:
                    job.blockers = existing.blockers
        if job.cron == "" and job.interval_sec < 30:
            job.interval_sec = 300
        prior = await _repo_call(catalog, ("schedule_job",), job.id, default=None)
        if prior is None:
            prior = ScheduleJob()
        if job.notifications or prior.notifications:
            notifications = await self._notifications_handler(server)
            if notifications is None:
                return Response(status_code=200)
            denied = await notifications.access(request, server, job.project_id, True)
            if denied is not None:
                return denied
            if prior.id != "" and prior.project_id != job.project_id:
                denied = await notifications.access(request, server, prior.project_id, True)
                if denied is not None:
                    return denied
        job.last_run_at = prior.last_run_at
        job.last_status = prior.last_status
        job.last_error = prior.last_error
        job.last_pulled = prior.last_pulled
        job.last_dispatched = prior.last_dispatched
        job.last_assistant_message = prior.last_assistant_message
        job.last_trace_id = prior.last_trace_id
        job.last_session_id = prior.last_session_id
        job.last_session_gone = False
        job.fixed_session_id = ""
        if job.skip_dispatch and (job.session_mode or "").strip() == ScheduleSessionFixed:
            job.session_mode = ScheduleSessionFixed
            if schedule_job_uses_fixed_session(prior) and prior.project_id == job.project_id:
                job.fixed_session_id = prior.fixed_session_id
        else:
            job.session_mode = ""
        if job.skip_dispatch:
            try:
                job.session_keep = normalize_schedule_session_keep(job.session_keep)
            except Exception as err:
                return gh.json_response({"error": str(err)}, 400)
        else:
            job.session_keep = 0
        job.notification_snapshot = copy.deepcopy(prior.notification_snapshot)
        job.notification_result = prior.notification_result
        try:
            if job.skip_dispatch:
                await gh.await_maybe(catalog.put_schedule_job(job))
            else:
                await gh.await_maybe(catalog.put_project_trigger_config(job))
        except Exception as err:
            if _is_trigger_exists(err):
                return gh.json_response({"error": str(err)}, 409)
            return gh.respond(err)
        stored = await _repo_call(catalog, ("schedule_job",), job.id, default=None)
        if stored is None:
            stored = ScheduleJob()
        visible = await self.visible_schedule_jobs(request, server, [stored])
        if len(visible) == 1:
            return gh.json_response(visible[0])
        return gh.json_response(stored)

    async def bind_schedule_run_as(
        self,
        request: Request,
        server: Any,
        job: Any,
        prior: Any,
        requested_model: str,
    ) -> Response | None:
        job.run_as_user_id = 0
        job.run_as_name = ""
        if not job.skip_dispatch:
            return None
        current = await ac.request_user(request, True, server)
        current_id = int(getattr(current, "id", 0) or 0) if current is not None else 0
        if current is None or current_id <= 0:
            return None
        store = _store_of(self, server)
        users = _attr(store, "users", default=None)
        if users is None:
            return None
        self_user = await gh.await_maybe(users.user(current_id))
        if self_user is None:
            return None
        model = await scheduled_assistant_default(store, self_user, job.project_id, requested_model)
        if model != requested_model and not schedule_run_config_unchanged(prior, job):
            job.assistant_model = model
        engine, _ident = fm.assistant_model_engine(job.assistant_model)
        catalog = self._catalog(server)

        async def stop_only() -> Response | None:
            if job.enabled or not schedule_run_config_unchanged(prior, job):
                return None
            try:
                stored = await gh.await_maybe(
                    catalog.disable_schedule_job(
                        prior.id,
                        lambda current_job: schedule_stop_allowed(prior, job, current_job),
                    )
                )
            except Exception as err:
                if _is_schedule_job_changed(err):
                    return gh.json_response({"error": str(err)}, 409)
                return gh.respond(err)
            return gh.json_response(_with_next_run(stored))

        _user, shared, ok = await schedule_credential_user(store, self_user, job.project_id, engine)
        if not ok:
            stopped = await stop_only()
            if stopped is not None:
                return stopped
            if fm.assistant_model_unspecified(model):
                return gh.json_response({"error": fm.FEATURE_CREDENTIALS_ERROR}, 400)
            return gh.json_response({"error": schedule_missing_key_error(engine)}, 400)
        if shared is not None:
            from .assistant_sponsor import assistant_sponsored_model_for

            model, allowed = assistant_sponsored_model_for(
                shared, schedule_shared_requested_model(requested_model)
            )
            if not allowed:
                stopped = await stop_only()
                if stopped is not None:
                    return stopped
                return gh.json_response(
                    {
                        "error": "你还没有配置个人 CodeBuddy API Key，定时任务会使用平台共享 Key，"
                        "只能选平台管理员允许的模型（"
                        + "、".join(shared)
                        + "）；要用其他模型，请先在个人配置中填写自己的 Key"
                    },
                    400,
                )
            job.assistant_model = model
        job.run_as_user_id = int(getattr(self_user, "id", 0) or 0)
        job.run_as_name = schedule_user_name(self_user)
        return None

    async def schedule_job(self, request: Request, server: Any) -> Response:
        if request.method.upper() != "DELETE":
            return gh.not_found_text()
        job_id = str((request.path_params or {}).get("id") or "")
        catalog = self._catalog(server)
        job = await _repo_call(catalog, ("schedule_job",), job_id, default=None)
        if job is not None:
            denied = await self.require_schedule_job(request, server, job, True)
            if denied is not None:
                return denied
        try:
            await gh.await_maybe(catalog.delete_schedule_job(job_id))
        except Exception as err:
            return gh.respond(err)
        assistant = self._assistant_handler(server)
        if assistant is not None:
            cleanup = getattr(assistant, "delete_scheduled_sessions_for_task", None)
            if callable(cleanup):
                try:
                    await gh.await_maybe(cleanup(job_id))
                except Exception:
                    pass
        return gh.json_response({"ok": True})

    async def schedule_job_enabled(self, request: Request, server: Any) -> Response:
        try:
            raw = await gh.decode(request)
        except gh.HTTPError as err:
            return gh.respond(err)
        except Exception as err:
            return gh.respond(err)
        if not isinstance(raw, dict):
            return gh.json_response({"error": "invalid request body"}, 400)
        enabled = raw.get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            return gh.json_response({"error": "invalid enabled value"}, 400)
        if enabled is None:
            return gh.json_response({"error": "enabled is required"}, 400)
        job_id = str((request.path_params or {}).get("id") or "")
        catalog = self._catalog(server)
        job = await _repo_call(catalog, ("schedule_job",), job_id, default=None)
        if job is None:
            return gh.json_response({"error": "schedule job not found"}, 404)
        denied = await self.require_schedule_job(request, server, job, True)
        if denied is not None:
            return denied
        try:
            saved = await gh.await_maybe(catalog.set_schedule_job_enabled(job.id, enabled))
        except Exception as err:
            return gh.respond(err)
        return gh.json_response(_with_next_run(saved))

    async def schedule_job_run(self, request: Request, server: Any) -> Response:
        if not ac.scheduler_enabled():
            return gh.json_response({"error": "scheduler is disabled on this instance"}, 409)
        scheduler = self.schedule
        if scheduler is None:
            return gh.respond(RuntimeError("scheduler is unavailable"))
        job_id = str((request.path_params or {}).get("id") or "")
        catalog = self._catalog(server)
        job = await _repo_call(catalog, ("schedule_job",), job_id, default=None)
        if job is not None:
            denied = await self.require_schedule_job(request, server, job, True)
            if denied is not None:
                return denied
        try:
            started = await gh.await_maybe(scheduler.start_now(job_id))
        except Exception as err:
            if type(err).__name__ == "ScheduleAlreadyRunningError":
                return gh.json_response({"error": str(err)}, 409)
            return gh.respond(err)
        return gh.json_response(started, 202)

    async def dispatch_scheduled(self, job: Any, issue: Any, trigger_origin: str) -> None:
        await self.dispatch_scheduled_run(job, issue, trigger_origin)

    async def dispatch_scheduled_run(self, job: Any, issue: Any, trigger_origin: str) -> str:
        server = getattr(self, "server", None)
        fn = getattr(self, "dispatch_issue", None) or getattr(server, "dispatch_issue", None)
        if not callable(fn):
            try:
                from . import dispatch as dispatch_module

                fn = getattr(dispatch_module, "dispatch_issue", None)
            except Exception:
                fn = None
        if not callable(fn):
            raise TypeError("dispatch is unavailable")
        try:
            from hhcortex.domain.workflow import schedule_job_resolve_workflow

            workflow_id = schedule_job_resolve_workflow(job, issue)
        except Exception:
            workflow_id = str(getattr(job, "workflow_id", "") or "")
        task = await gh.await_maybe(
            fn(
                getattr(issue, "id", ""),
                workflow_id=workflow_id,
                schedule_job_id=getattr(job, "id", ""),
                trigger_origin=trigger_origin,
                language=getattr(job, "language", ""),
            )
        )
        if isinstance(task, dict):
            return str(task.get("runId", "") or task.get("run_id", "") or "")
        return str(getattr(task, "run_id", "") or "")

    async def issue_repository(self, issue: Any) -> Any:
        store = self.store
        catalog = _attr(store, "catalog", default=None)
        repo_id = str(getattr(issue, "repository_id", "") or "").strip()
        if repo_id == "":
            project = await pa._project(store, str(getattr(issue, "project_id", "") or ""))
            if project is not None:
                repo_id = str(getattr(project, "default_repository_id", "") or "").strip()
        if repo_id == "":
            return None
        repository = await _repo_call(catalog, ("repository",), repo_id, default=None)
        if repository is None or str(getattr(repository, "project_id", "") or "") != str(
            getattr(issue, "project_id", "") or ""
        ):
            return None
        return repository

    async def guard_scheduled_baseline(self, job: Any, issues: list[Any]) -> dict[str, Any]:
        from hhcortex.domain.models import ScheduleJobBlocker

        blocked: dict[str, Any] = {}
        seen: set[str] = set()
        store = self.store
        issues_repo = _attr(store, "issues", default=None)
        for issue in list(issues or []):
            repository = await self.issue_repository(issue)
            if repository is None:
                continue
            repo_id = str(getattr(repository, "id", "") or "")
            if repo_id in seen:
                continue
            seen.add(repo_id)
            ctx = scheduled_repository_context(repository)
            try:
                responsible = await gh.await_maybe(issues_repo.responsible_user(issue))
            except Exception as err:
                responsible = None
                responsible_error: BaseException | None = err
            else:
                responsible_error = None
            if responsible_error is not None or responsible is None:
                reason = str(responsible_error) if responsible_error is not None else "responsible user not found"
                blocked[repo_id] = ScheduleJobBlocker(
                    repository_id=repo_id,
                    repository_name=str(getattr(repository, "name", "") or ""),
                    reason=reason,
                )
                continue
            responsible_id = int(getattr(responsible, "id", 0) or 0)
            try:
                align = getattr(self.engine, "align_baseline_for_user", None)
                if not callable(align):
                    raise TypeError("alignment is unavailable")
                await gh.await_maybe(align(ctx, responsible_id))
            except Exception as err:
                conflict_cls = None
                try:
                    from hhcortex.engine.align import AlignConflictError

                    conflict_cls = AlignConflictError
                except Exception:
                    conflict_cls = None
                if conflict_cls is not None and isinstance(err, conflict_cls):
                    blocked[repo_id] = await self.blocker_from_conflict(job, repository, err, responsible_id)
                else:
                    blocked[repo_id] = ScheduleJobBlocker(
                        repository_id=repo_id,
                        repository_name=str(getattr(repository, "name", "") or ""),
                        reason=str(err),
                    )
            else:
                await self.cancel_stale_align_runs(repo_id)
        return blocked

    async def blocker_from_conflict(
        self, job: Any, repository: Any, conflict: Any, responsible_user_id: int
    ) -> Any:
        from hhcortex.domain.models import ScheduleJobBlocker
        from hhcortex.domain.workflow import normalize_integrate_branch

        blocker = ScheduleJobBlocker(
            repository_id=str(getattr(repository, "id", "") or ""),
            repository_name=str(getattr(repository, "name", "") or ""),
            integrate_branch=normalize_integrate_branch(
                str(getattr(repository, "integrate_branch", "") or "")
            ),
            default_branch=str(getattr(repository, "default_branch", "") or "").strip(),
            conflict_files=list(getattr(conflict, "files", None) or []),
            conflict_blocks=list(getattr(conflict, "blocks", None) or []),
            reason=str(conflict),
            responsible_user_id=responsible_user_id,
        )
        try:
            run_id = await self.start_baseline_align_run(job, repository, conflict, responsible_user_id)
        except Exception as err:
            blocker.reason = blocker.reason + "；对齐 Run 启动失败：" + str(err)
        else:
            if run_id != "":
                blocker.align_run_id = run_id
            else:
                found, active_id = await self.active_align_run_id(
                    str(getattr(repository, "id", "") or "")
                )
                if found:
                    blocker.align_run_id = active_id
        return blocker

    async def start_baseline_align_run(
        self, job: Any, repository: Any, conflict: Any, responsible_user_id: int
    ) -> str:
        from hhcortex.domain.constants import BaselineAlignWorkflowID
        from hhcortex.domain.models import TelemetryContext

        lang = str(getattr(job, "language", "") or "") or "zh"
        if self.engine is None:
            raise RuntimeError("engine is not configured")
        active, active_id = await self.active_align_run_id(str(getattr(repository, "id", "") or ""))
        if active:
            if active_id:
                return active_id
            raise RuntimeError("align run already active")
        if not await self.ensure_baseline_align_workflow(job):
            raise RuntimeError("ensure align workflow failed")
        files = "unknown"
        conflict_files = list(getattr(conflict, "files", None) or [])
        if conflict is not None and conflict_files:
            files = ", ".join(conflict_files)
        from hhcortex.domain.workflow import normalize_integrate_branch

        integrate = normalize_integrate_branch(str(getattr(repository, "integrate_branch", "") or ""))
        default_branch = str(getattr(repository, "default_branch", "") or "").strip()
        blocks_md = ""
        render_blocks = getattr(conflict, "render_blocks", None)
        if callable(render_blocks):
            blocks_md = render_blocks(lang)
        if blocks_md == "":
            blocks_md = _lang_text(
                lang,
                "（冲突块内容未能提取，请以 git merge 实际输出为准）",
                "Conflict hunks could not be extracted. Use the actual git merge output.",
            )
        zh_template = (
            "对齐仓库 %s 的集成分支 %s 与默认分支 %s。冲突文件：%s。\n\n"
            "## 执行要求（严格，禁止只输出计划）\n"
            "1. 进入本次对齐仓库的检出目录，在当前工作分支执行 git fetch origin %s && git merge origin/%s\n"
            "2. 逐个解决下方列出的冲突块：原则是保留双方有效实现；不确定取舍时选择对业务影响最小的方案并在提交说明里标注\n"
            "3. 全部解决后 git add 并 git commit，提交说明必须列出冲突文件与每个文件的取舍\n"
            "4. 不要 push（平台在校验通过后自动推送并创建基线 MR）；不要改动默认分支 %s\n"
            "5. 后续 verify 节点会校验 HEAD 必须是合并提交、无未解决冲突和残留标记，未实际执行会被打回\n\n"
            "## 冲突内容（ours=集成分支，theirs=默认分支）\n"
            "%s"
        )
        en_template = (
            "Align repository %s by merging integration branch %s with default branch %s. Conflicting files: %s.\n\n"
            "## Execution\n"
            "1. In the repository checkout on the current work branch, run git fetch origin %s && git merge origin/%s.\n"
            "2. Resolve each conflict, preserving working behavior from both sides. When uncertain, choose the option "
            "with less impact and explain the choice in the commit message.\n"
            "3. Stage the resolved files and create the merge commit. Name the conflicting files and explain how you "
            "resolved each.\n"
            "4. Leave pushing and creating the baseline merge request to the platform after verification. Leave the "
            "default branch %s intact.\n"
            "5. The verification node requires a real merge commit with no unresolved conflicts or conflict markers.\n\n"
            "## Conflict hunks (ours is the integration branch, theirs is the default branch)\n"
            "%s"
        )
        template = en_template if lang == "en" else zh_template
        input_text = template % (
            str(getattr(repository, "name", "") or ""),
            integrate,
            default_branch,
            files,
            default_branch,
            default_branch,
            default_branch,
            blocks_md,
        )
        ctx = scheduled_repository_context(repository)
        ctx.align_only = True
        ctx.work_branch = "agentflow/align-default"
        telemetry = TelemetryContext(
            project_id=str(getattr(repository, "project_id", "") or ""),
            responsible_user_id=responsible_user_id,
            schedule_job_id=str(getattr(job, "id", "") or ""),
            language=lang,
        )
        start = (
            getattr(self.engine, "start_with_execution_context", None)
            or getattr(self.engine, "StartWithExecutionContext", None)
        )
        if not callable(start):
            raise TypeError("engine does not support baseline align runs")
        run = await gh.await_maybe(
            start(BaselineAlignWorkflowID, input_text, ctx, telemetry)
        )
        return str(getattr(run, "id", "") or "")

    async def ensure_baseline_align_agent(self) -> bool:
        store = self.store
        catalog = _attr(store, "catalog", default=None)
        if catalog is None:
            return False
        try:
            from hhcortex.repo.catalog import baseline_align_resolver_agent

            agent = baseline_align_resolver_agent()
            await gh.await_maybe(catalog.put_agent(agent))
        except Exception:
            return False
        return True

    async def ensure_baseline_align_workflow(self, job: Any) -> bool:
        from hhcortex.domain.constants import (
            BaselineAlignAgentID,
            BaselineAlignWorkflowID,
            ExecutionScopeRepositories,
        )
        from hhcortex.domain.models import Position, WorkflowDefinition, WorkflowEdge, WorkflowNode
        from hhcortex.repo.catalog import DEFAULT_SANDBOX_PROFILE_ID

        if not await self.ensure_baseline_align_agent():
            return False
        store = self.store
        catalog = _attr(store, "catalog", default=None)
        if catalog is None:
            return False
        existing = await _repo_call(catalog, ("workflow",), BaselineAlignWorkflowID, default=None)
        if (
            existing is not None
            and int(getattr(existing, "version", 0) or 0) >= BASELINE_ALIGN_WORKFLOW_VERSION
            and align_workflow_uses_platform_agent(existing)
        ):
            return True
        sandbox = await _repo_call(catalog, ("sandbox",), DEFAULT_SANDBOX_PROFILE_ID, default=None)
        if sandbox is None:
            return False
        now = _now_utc()
        workflow = WorkflowDefinition(
            id=BaselineAlignWorkflowID,
            name="对齐默认分支到基线",
            project_id="platform",
            version=BASELINE_ALIGN_WORKFLOW_VERSION,
            status="published",
            description=(
                "定时任务开工前把默认分支合入集成分支。全平台共用对齐角色实际执行 merge，"
                "平台校验后自动合入基线，无需人工确认。"
            ),
            sandbox_profile_id=DEFAULT_SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="resolve",
                    name="解决冲突",
                    type="agent",
                    agent_id=BaselineAlignAgentID,
                    max_attempts=2,
                    max_reworks=2,
                    reject_to="resolve",
                    position=Position(x=80, y=80),
                ),
                WorkflowNode(
                    id="verify",
                    name="校验真实合并",
                    type="script",
                    script_language="shell",
                    script=BASELINE_ALIGN_VERIFY_SCRIPT,
                    execution_scope=ExecutionScopeRepositories,
                    max_attempts=1,
                    max_reworks=2,
                    on_failure="reject",
                    reject_to="resolve",
                    position=Position(x=360, y=80),
                ),
            ],
            edges=[WorkflowEdge(id="e-align-1", source="resolve", target="verify")],
            created_at=now,
            updated_at=now,
        )
        if existing is not None:
            workflow.created_at = existing.created_at
            workflow.revision = existing.revision
        try:
            await gh.await_maybe(catalog.put_workflow(workflow))
        except Exception:
            return False
        _ = job
        return True

    async def active_align_run_id(self, repo_id: str) -> tuple[bool, str]:
        from hhcortex.domain.constants import BaselineAlignWorkflowID

        repo_id = (repo_id or "").strip()
        if repo_id == "":
            return False, ""
        store = self.store
        runs_repo = _attr(store, "runs", default=None)
        try:
            runs = await _repo_call(runs_repo, ("runs",), default=[]) or []
        except Exception:
            return False, ""
        for run in runs:
            if str(getattr(run, "workflow_id", "") or "") != BaselineAlignWorkflowID:
                continue
            repository = getattr(run, "repository", None)
            if str(getattr(repository, "repository_id", "") or "") != repo_id:
                continue
            if str(getattr(run, "status", "") or "") in ("running", "waiting"):
                return True, str(getattr(run, "id", "") or "")
        return False, ""

    async def align_run_active(self, repo_id: str) -> bool:
        active, _run_id = await self.active_align_run_id(repo_id)
        return active

    async def cancel_stale_align_runs(self, repo_id: str) -> None:
        from hhcortex.domain.constants import BaselineAlignWorkflowID

        repo_id = (repo_id or "").strip()
        if repo_id == "" or self.engine is None:
            return
        store = self.store
        runs_repo = _attr(store, "runs", default=None)
        try:
            runs = await _repo_call(runs_repo, ("runs",), default=[]) or []
        except Exception:
            return
        cancel = getattr(self.engine, "cancel", None) or getattr(self.engine, "Cancel", None)
        if not callable(cancel):
            return
        for run in runs:
            if str(getattr(run, "workflow_id", "") or "") != BaselineAlignWorkflowID:
                continue
            repository = getattr(run, "repository", None)
            if str(getattr(repository, "repository_id", "") or "") != repo_id:
                continue
            if str(getattr(run, "status", "") or "") in ("running", "waiting"):
                try:
                    await gh.await_maybe(cancel(str(getattr(run, "id", "") or "")))
                except Exception:
                    pass


def ensure_handler(server: Any) -> ScheduleHandlers:
    handlers = getattr(server, "handlers", None)
    if not isinstance(handlers, dict):
        handlers = {}
        try:
            server.handlers = handlers
        except Exception:
            pass
    existing = handlers.get("schedule")
    if isinstance(existing, ScheduleHandlers):
        return existing
    attr = getattr(server, "schedule_handlers", None)
    if isinstance(attr, ScheduleHandlers):
        handlers["schedule"] = attr
        return attr
    handler = ScheduleHandlers(server)
    handlers["schedule"] = handler
    try:
        server.schedule_handlers = handler
    except Exception:
        pass
    return handler


def register_routes(server: Any) -> ScheduleHandlers:
    handler = ensure_handler(server)
    server.get("/api/shared-schedule-tasks", handler.shared_schedule_tasks)
    server.get("/api/shared-schedule-tasks/:id/versions", handler.shared_schedule_versions)
    server.get("/api/schedule-jobs/:id/publish-preview", handler.preview_publish_shared_schedule)
    server.post("/api/schedule-jobs/:id/publish", handler.publish_shared_schedule)
    server.get("/api/schedule-jobs", handler.schedule_jobs)
    server.get("/api/schedule-jobs/cron-preview", handler.preview_schedule_cron)
    server.put("/api/schedule-jobs", handler.schedule_jobs)
    server.post("/api/schedule-jobs", handler.schedule_jobs)
    server.any("/api/schedule-jobs/:id", handler.schedule_job)
    server.delete("/api/schedule-jobs/:id", handler.schedule_job)
    server.post("/api/schedule-jobs/:id/run", handler.schedule_job_run)
    server.post("/api/schedule-jobs/:id/enabled", handler.schedule_job_enabled)
    server.get("/api/schedule-job-executions", handler.schedule_job_executions)
    server.get("/api/schedule-job-executions/dashboard", handler.schedule_job_execution_dashboard)
    return handler


__all__ = [
    "BASELINE_ALIGN_VERIFY_SCRIPT",
    "BASELINE_ALIGN_WORKFLOW_VERSION",
    "ScheduleHandlers",
    "align_workflow_uses_platform_agent",
    "assistant_scheduled_model",
    "ensure_handler",
    "register_routes",
    "schedule_credential_user",
    "schedule_login_runner",
    "schedule_missing_key_error",
    "schedule_run_config_unchanged",
    "schedule_shared_requested_model",
    "schedule_stop_allowed",
    "schedule_user_name",
    "scheduled_assistant_default",
    "scheduled_repository_context",
]