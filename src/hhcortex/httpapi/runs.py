"""Run domain HTTP handlers.

Shared run-domain handler instance is exposed as ``server.handlers["runs"]``
and ``server.runs``; other run modules (control, wait, eval, workspace,
preview routes) attach their routes to the same instance.
"""

from __future__ import annotations

import copy
import datetime as dt
import json as _json
import re
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from . import project_access as pa
from .run_control import RunControlMixin
from .run_eval import RunEvalMixin
from .run_wait import RunWaitMixin
from .run_workspace import RunWorkspaceMixin
from .runs_helpers import (
    engine_of,
    error_response,
    path_param,
    sorted_map,
    store_of,
    subrepo,
    wire_obj,
)
from .server import HandlerBase
from .workspace_preparation import WorkspacePreparationMixin
from .workspace_restore import WorkspaceRestoreMixin, is_workspace_in_use

RUN_SUMMARY_EVENT_LIMIT = 80
# The observability page re-requests the same analytics snapshot on tab and
# filter switches; a short TTL absorbs those repeats without serving stale
# data for long. Keyed by the fully resolved filter (including visibility).
ANALYTICS_SNAPSHOT_CACHE_TTL = 5.0
ANALYTICS_SNAPSHOT_CACHE_MAX = 32


def _analytics_cache_key(filter: Any) -> tuple[Any, ...]:
    project_ids = filter.project_ids
    return (
        filter.origin,
        filter.project_id,
        None if project_ids is None else tuple(sorted(project_ids)),
        filter.personal_owner_id,
        filter.workflow_id,
        filter.from_.isoformat() if filter.from_ is not None else "",
        filter.to.isoformat() if filter.to is not None else "",
        filter.scope,
        bool(filter.include_dashboard),
        filter.user_id,
        filter.issue_source,
        bool(filter.requirements_only),
        filter.grain,
        filter.time_zone,
        bool(filter.include_evolution_replays),
    )


def _analytics_cache_get(handler: Any, key: tuple[Any, ...]) -> Any | None:
    cache = getattr(handler, "_analytics_snapshot_cache", None)
    if not cache:
        return None
    entry = cache.get(key)
    if entry is None:
        return None
    expires_at, snapshot = entry
    if time.monotonic() >= expires_at:
        cache.pop(key, None)
        return None
    return snapshot


def _analytics_cache_put(handler: Any, key: tuple[Any, ...], snapshot: Any) -> None:
    cache = getattr(handler, "_analytics_snapshot_cache", None)
    if cache is None:
        cache = {}
        handler._analytics_snapshot_cache = cache
    if len(cache) >= ANALYTICS_SNAPSHOT_CACHE_MAX:
        now = time.monotonic()
        for stale in [k for k, v in cache.items() if v[0] <= now]:
            cache.pop(stale, None)
        if len(cache) >= ANALYTICS_SNAPSHOT_CACHE_MAX:
            cache.clear()
    cache[key] = (time.monotonic() + ANALYTICS_SNAPSHOT_CACHE_TTL, snapshot)
HOOKS_ATTRIBUTE_KEYS = (
    "hook",
    "hookId",
    "hookName",
    "tool",
    "executionPhase",
    "matcher",
    "language",
    "durationMs",
    "exitCode",
    "stdout",
    "stderr",
)
KNOWLEDGE_ATTRIBUTE_KEYS = (
    "knowledgeReadId",
    "attempt",
    "query",
    "targets",
    "hits",
    "origin",
)
ARTIFACT_ATTRIBUTE_KEYS = ("artifactId", "path", "mediaType", "size")
HTML_ARTIFACT_CSP = (
    "sandbox allow-scripts allow-forms; default-src 'none'; script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; img-src data: https:; font-src data: https:; "
    "connect-src 'none'; object-src 'none'; base-uri 'none'; frame-ancestors 'self'; "
    "form-action 'none'"
)
_MEDIA_TOKEN_RE = re.compile(r"^[A-Za-z0-9!#$&+\-.^_`|~]+$")
_INT_RE = re.compile(r"^[+-]?[0-9]+$")


# ---------------------------------------------------------------------------
# Shared helpers


def _raw_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {}


def _field(raw: Any, *names: str, default: Any = None) -> Any:
    if not isinstance(raw, dict):
        return default
    for name in names:
        if name in raw:
            return raw[name]
    lowered = {str(key).lower(): key for key in raw}
    for name in names:
        key = lowered.get(name.lower())
        if key is not None:
            return raw[key]
    return default


def _has_field(raw: Any, *names: str) -> bool:
    if not isinstance(raw, dict):
        return False
    lowered = {str(key).lower() for key in raw}
    return any(name.lower() in lowered for name in names)


def _int_value(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    try:
        text = str(value).strip()
        return int(text) if _INT_RE.match(text) else default
    except (TypeError, ValueError):
        return default


def _parse_rfc3339(raw: str) -> dt.datetime | None:
    text = raw.strip()
    if text == "":
        return None
    candidate = text
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    if "T" not in candidate and "t" not in candidate:
        return None
    try:
        value = dt.datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if value.tzinfo is None:
        return None
    return value


def _parse_query_int64(request: Request, key: str) -> int:
    raw = gh.query(request, key, "")
    if not _INT_RE.match(raw):
        return 0
    try:
        return int(raw, 10)
    except ValueError:
        return 0


def _parse_page_limit(request: Request) -> int:
    raw = gh.query(request, "limit", "")
    if not _INT_RE.match(raw):
        return 0
    try:
        return int(raw, 10)
    except ValueError:
        return 0


def _request_language(request: Request) -> str:
    try:
        from hhcortex.locale import request_language

        return str(request_language(request))
    except Exception:
        return "zh"


def _redact_text(value: str) -> str:
    try:
        from hhcortex.gitwork.auth import redact

        return redact(value)
    except Exception:
        return value


def _format_media_type(value: str, params: dict[str, str]) -> str:
    parts = [value]
    for key, raw in params.items():
        if raw == "":
            continue
        if _MEDIA_TOKEN_RE.match(raw):
            parts.append(f"{key}={raw}")
        else:
            escaped = raw.replace("\\", "\\\\").replace('"', '\\"')
            parts.append(f'{key}="{escaped}"')
    return "; ".join(parts)


def _engine_invoke(handler: Any, names: tuple[str, ...], arg_candidates: tuple[tuple[Any, ...], ...]) -> Any:
    """Call the first available engine method matching one of the argument shapes."""
    engine = engine_of(handler)
    if engine is None:
        raise AttributeError("engine is not configured")
    method = None
    for name in names:
        candidate = getattr(engine, name, None)
        if callable(candidate):
            method = candidate
            break
    if method is None:
        raise AttributeError(f"engine method not found: {names[0]}")
    last_error: TypeError | None = None
    for args in arg_candidates:
        try:
            return method(*args)
        except TypeError as exc:
            message = str(exc)
            if "positional argument" in message or "required" in message or "were given" in message:
                last_error = exc
                continue
            raise
    if last_error is not None:
        raise last_error
    return None


async def _invoke_engine(handler: Any, names: tuple[str, ...], arg_candidates: tuple[tuple[Any, ...], ...]) -> Any:
    return await gh.await_maybe(_engine_invoke(handler, names, arg_candidates))


async def _engine_result(handler: Any, names: tuple[str, ...], arg_candidates: tuple[tuple[Any, ...], ...], default: Any = None) -> Any:
    engine = engine_of(handler)
    if engine is None:
        return default
    if not any(callable(getattr(engine, name, None)) for name in names):
        return default
    return await _invoke_engine(handler, names, arg_candidates)


def _repository_run_context(repo_def: Any) -> Any:
    from hhcortex.domain import models

    return models.RepositoryContext(
        repository_id=str(getattr(repo_def, "id", "") or ""),
        provider=str(getattr(repo_def, "provider", "") or ""),
        name=str(getattr(repo_def, "name", "") or ""),
        gongfeng_project_id=str(getattr(repo_def, "gongfeng_project_id", "") or ""),
        web_url=str(getattr(repo_def, "web_url", "") or ""),
        clone_url=str(getattr(repo_def, "clone_url", "") or ""),
        base_branch=str(getattr(repo_def, "default_branch", "") or ""),
        default_branch=str(getattr(repo_def, "default_branch", "") or ""),
        local_path=str(getattr(repo_def, "local_path", "") or ""),
        pipeline_project_id=_int_value(getattr(repo_def, "pipeline_project_id", 0)),
        pipeline_def_id=_int_value(getattr(repo_def, "pipeline_def_id", 0)),
        pipeline_url_pattern=str(getattr(repo_def, "pipeline_url_pattern", "") or ""),
    )


def artifact_file_name(artifact: Any) -> str:
    raw_path = str(getattr(artifact, "path", "") or "").strip()
    base = _go_path_base(raw_path)
    if _go_path_ext(base) != "" and base not in (".", "/"):
        return base
    name = str(getattr(artifact, "name", "") or "")
    return name + artifact_extension(str(getattr(artifact, "media_type", "") or ""))


def _go_path_base(path: str) -> str:
    if path == "":
        return "."
    trimmed = path.rstrip("/")
    if trimmed == "":
        return "/"
    index = trimmed.rfind("/")
    return trimmed[index + 1 :] if index >= 0 else trimmed


def _go_path_ext(path: str) -> str:
    base = _go_path_base(path)
    index = base.rfind(".")
    return base[index:] if index >= 0 else ""


def base_media_type(media_type: str) -> str:
    return (media_type or "").split(";")[0].strip().lower()


def is_html_run_artifact(artifact: Any) -> bool:
    if base_media_type(str(getattr(artifact, "media_type", "") or "")) == "text/html":
        return True
    ext = _go_path_ext(str(getattr(artifact, "path", "") or "").strip()).lower()
    if ext in (".html", ".htm"):
        return True
    name_ext = _go_path_ext(str(getattr(artifact, "name", "") or "").strip()).lower()
    return name_ext in (".html", ".htm")


def artifact_extension(media_type: str) -> str:
    base = base_media_type(media_type)
    if base == "text/markdown":
        return ".md"
    if base == "application/json":
        return ".json"
    if base == "text/html":
        return ".html"
    if base == "image/svg+xml":
        return ".svg"
    return ".txt"


def decision_expectation(node_id: str, expected: Any) -> list[Any] | None:
    if expected is None:
        return None
    try:
        from hhcortex.engine.bot_control import NodeExpectation
    except Exception:
        return [expected]
    return [
        NodeExpectation(
            node_id=node_id,
            status=str(getattr(expected, "status", "") or ""),
            attempt=_int_value(getattr(expected, "attempt", 0)),
            rework_count=_int_value(getattr(expected, "rework_count", 0)),
        )
    ]


def slim_workflow_snapshot(workflow: Any) -> Any:
    if workflow is None:
        return None
    wf = copy.deepcopy(workflow)
    nodes = []
    for node in getattr(wf, "nodes", None) or []:
        if node is None:
            nodes.append(None)
            continue
        node.script = ""
        node.command = ""
        nodes.append(node)
    wf.nodes = nodes
    checkpoint = getattr(wf, "sop_checkpoint", None)
    if checkpoint is not None:
        cp = copy.deepcopy(checkpoint)
        cp.workflow = slim_workflow_snapshot(cp.workflow)
        cp.nodes = None
        wf.sop_checkpoint = cp
    history = []
    for item in getattr(wf, "group_history", None) or []:
        entry = copy.deepcopy(item)
        if getattr(entry, "node", None) is not None:
            entry.node.script = ""
            entry.node.command = ""
        if getattr(entry, "state", None) is not None:
            entry.state.output = gh.clip_run_text(str(entry.state.output or ""), 2500)
        history.append(entry)
    wf.group_history = history
    wf.description = gh.clip_run_text(str(getattr(wf, "description", "") or ""), 200)
    return wf


def slim_telemetry_event(event: Any) -> Any:
    from hhcortex.observability.hooks import match_adapter

    safe = copy.deepcopy(event)
    safe.message = gh.clip_run_text(str(safe.message or ""), 800)
    attributes = getattr(safe, "attributes", None) or {}
    source = getattr(safe, "source", None)
    if match_adapter(safe, "hooks"):
        safe.attributes = {key: attributes[key] for key in HOOKS_ATTRIBUTE_KEYS if key in attributes}
        if source is not None:
            source.provider = ""
            source.protocol = str(getattr(source, "protocol", "") or "")
    elif getattr(safe, "name", "") == "knowledge.call":
        safe.attributes = {key: attributes[key] for key in KNOWLEDGE_ATTRIBUTE_KEYS if key in attributes}
        if source is not None:
            source.layer = ""
            source.provider = ""
    elif getattr(safe, "category", "") == "artifact" and getattr(safe, "name", "") == "artifact.published":
        safe.attributes = {key: attributes[key] for key in ARTIFACT_ATTRIBUTE_KEYS if key in attributes}
        if source is not None:
            source.layer = ""
            source.provider = ""
    else:
        safe.attributes = {}
        if source is not None:
            source.layer = ""
            source.provider = ""
    safe.metrics = []
    safe.tool = None
    safe.model_operation = None
    safe.spec_version = ""
    context = getattr(safe, "context", None)
    if context is not None:
        context.node_id = getattr(context, "node_id", "")
        context.run_id = getattr(context, "run_id", "")
        context.attempt = getattr(context, "attempt", 0)
        for field_name in (
            "language",
            "execution_pinned",
            "project_id",
            "issue_id",
            "tapdid",
            "responsible_user_id",
            "clarification_input",
            "knowledge_refs",
            "execution_mode",
            "execution_runner_id",
            "workflow_runner_pinned",
            "issue_runner_id",
            "execution_pool",
            "runner_workspace_layout",
            "issue_number",
            "task_id",
            "schedule_job_id",
            "shared_schedule_id",
            "shared_schedule_version",
            "bot_origin_id",
            "parent_run_id",
            "parent_node_id",
            "workspace_run_id",
            "workflow_id",
            "workflow_version",
            "metric_stage",
            "agent_id",
            "agent_version",
            "executor_id",
            "sandbox_id",
            "session_id",
            "trace_id",
            "span_id",
            "parent_span_id",
            "purpose",
            "evolution_replay_id",
            "evolution_canary_ids",
        ):
            if hasattr(context, field_name):
                default: Any = False if field_name == "execution_pinned" else None if field_name in ("clarification_input", "knowledge_refs") else [] if field_name == "evolution_canary_ids" else 0 if field_name in ("responsible_user_id", "issue_number", "shared_schedule_version", "workflow_version", "agent_version", "attempt") else ""
                try:
                    setattr(context, field_name, default)
                except Exception:
                    pass
    return safe


def expanded_telemetry_event(event: Any) -> Any:
    safe = slim_telemetry_event(event)
    safe.message = gh.clip_run_text(str(getattr(event, "message", "") or ""), 64 << 10)
    safe.tool = getattr(event, "tool", None)
    return safe


def slim_log_record(record: Any) -> Any:
    safe = copy.deepcopy(record)
    safe.body = gh.clip_run_text(str(getattr(safe, "body", "") or ""), 2000)
    safe.spec_version = ""
    return safe


def log_dump_node_label(node_id: str) -> str:
    return "all" if (node_id or "").strip() == "" else node_id


def _copy_run(run: Any) -> Any:
    return copy.deepcopy(run)


def public_run(run: Any, summary: bool, languages: Any = None) -> Any:
    """Sanitize a Run for API and SSE output."""
    from hhcortex.domain import project as project_domain
    from hhcortex.domain import run as run_domain
    from hhcortex.domain import run_eval as run_eval_domain
    from hhcortex.domain import run_timing as timing_domain
    from hhcortex.domain import workflow as workflow_domain

    out = _copy_run(run)
    execution_ctx = getattr(out, "execution_context", None)
    lang = str(getattr(execution_ctx, "language", "") or "") if execution_ctx is not None else ""
    if languages is not None:
        lang = str(languages)
    out.workflow_snapshot = workflow_domain.localized_template(out.workflow_snapshot, lang)
    run_domain.run_mark_stale_artifacts(out)
    if not getattr(out, "artifact_count", 0):
        out.artifact_count = len(getattr(out, "artifacts", None) or [])
    if getattr(out, "timing", None) is None:
        out.timing = timing_domain.compute_run_timing(out, getattr(out, "events", None) or [], dt.datetime.now(dt.UTC))
    if summary:
        out.artifacts = []
    artifacts = []
    for artifact in getattr(out, "artifacts", None) or []:
        item = copy.copy(artifact)
        item.content = ""
        artifacts.append(item)
    out.artifacts = artifacts
    out.repository = project_domain.public_repository_context(out.repository)
    repositories = []
    for repository in getattr(out, "repositories", None) or []:
        repositories.append(project_domain.public_repository_context(copy.copy(repository)))
    out.repositories = repositories
    out.input = _redact_text(str(getattr(out, "input", "") or ""))
    new_nodes: dict[str, Any] = {}
    for key, node in (getattr(out, "nodes", None) or {}).items():
        if node is None:
            new_nodes[key] = None
            continue
        item = copy.copy(node)
        item.failure_kind = run_eval_domain.node_run_recovery_kind(node)
        item.recovery_state = run_eval_domain.node_run_effective_recovery_state(node)
        item.error = _redact_text(str(item.error or ""))
        if summary:
            item.output = ""
            item.output_tail = ""
            item.error = gh.clip_run_text(item.error, 160)
            item.feedback = ""
            item.activity = ""
        else:
            original_output = str(item.output or "")
            item.output = gh.clip_run_text(original_output, 2500)
            if item.status != "failed":
                item.output_tail = ""
            elif not item.output_tail and item.output != original_output:
                item.output_tail = original_output[-600:]
            item.error = gh.clip_run_text(item.error, 1200)
            item.feedback = gh.clip_run_text(str(item.feedback or ""), 800)
            item.activity = gh.clip_run_text(str(item.activity or ""), 300)
        new_nodes[key] = item
    project_domain.attach_waiting_approvers(new_nodes, out.workflow_snapshot)
    out.nodes = new_nodes
    if summary:
        out.telemetry = []
        out.events = []
        out.logs = []
        from hhcortex.domain import models as domain_models

        out.workflow_snapshot = domain_models.WorkflowDefinition(
            id=out.workflow_snapshot.id,
            name=out.workflow_snapshot.name,
            collaboration_mode=out.workflow_snapshot.collaboration_mode,
        )
        out.input = gh.clip_run_text(out.input, 500)
        return out
    out.workflow_snapshot = slim_workflow_snapshot(out.workflow_snapshot)
    out.telemetry = []
    out.logs = []
    events = list(getattr(out, "events", None) or [])
    if len(events) > RUN_SUMMARY_EVENT_LIMIT:
        events = events[-RUN_SUMMARY_EVENT_LIMIT:]
    out.events = events
    return out


def public_live_run(run: Any) -> Any:
    """Serialize a live Run for SSE."""
    from hhcortex.domain import run as run_domain

    events = list(getattr(run, "events", None) or [])
    out = public_run(run, False)
    snapshot = getattr(out, "workflow_snapshot", None)
    if getattr(snapshot, "collaboration_mode", "") != "group":
        out.events = []
        for event in events:
            if getattr(event, "type", "") == "sandbox.selected":
                out.events = [event]
                break
        if run_domain.run_failed_before_auto_assignment(out):
            for event in reversed(events):
                if getattr(event, "type", "") == "run.failed":
                    out.events = list(out.events) + [event]
                    break
    out.input = gh.clip_run_text(str(getattr(out, "input", "") or ""), 500)
    return out


def run_summaries(runs: list[Any], lang: str) -> list[Any]:
    return [public_run(run, True, lang) for run in runs]


async def _async_approver_user_name(handler: Any, user_id: int) -> str:
    users = subrepo(handler, "users")
    user = await gh.await_maybe(users.user(user_id)) if users is not None else None
    if user is None:
        return f"用户 {user_id}"
    login = str(getattr(user, "login_name", "") or "")
    chinese = str(getattr(user, "chinese_name", "") or "")
    if chinese and login:
        return f"{login}({chinese})"
    if login:
        return login
    return chinese


async def approver_names(handler: Any, approvers: Any, responsible_user_id: int) -> list[str]:
    if approvers is None:
        return []
    names: list[str] = []
    from hhcortex.domain import constants as domain_constants

    labels = {
        getattr(domain_constants, "ApproverRoleOwner", "owner"): "项目 Owner",
        getattr(domain_constants, "ApproverRoleMaintainer", "maintainer"): "项目维护者",
        getattr(domain_constants, "ApproverRoleMember", "member"): "项目成员",
        getattr(domain_constants, "ApproverRoleResponsible", "responsible"): "运行负责人",
    }
    owner_role = getattr(domain_constants, "ApproverRoleResponsible", "responsible")
    for role in getattr(approvers, "roles", None) or []:
        label = labels.get(role, str(role))
        if role == owner_role and responsible_user_id > 0:
            label += "（" + await _async_approver_user_name(handler, responsible_user_id) + "）"
        names.append(label)
    for user_id in getattr(approvers, "user_ids", None) or []:
        names.append(await _async_approver_user_name(handler, _int_value(user_id)))
    return names


async def node_approver_denied(handler: Any, run: Any, node_id: str) -> str:
    name = node_id
    snapshot = getattr(run, "workflow_snapshot", None)
    for node in getattr(snapshot, "nodes", None) or []:
        if getattr(node, "id", "") == node_id:
            display = str(getattr(node, "name", "") or "")
            if display.strip() != "":
                name = display
            break
    from hhcortex.domain import project as project_domain

    approvers = project_domain.approval_node_approvers(snapshot, node_id)
    execution_ctx = getattr(run, "execution_context", None)
    responsible = _int_value(getattr(execution_ctx, "responsible_user_id", 0))
    names = await approver_names(handler, approvers, responsible)
    return "「" + name + "」只能由指定确认人处理：" + "、".join(names)


async def _run_project(handler: Any, run: Any) -> Any:
    from hhcortex.domain import project as project_domain

    execution_ctx = getattr(run, "execution_context", None)
    issue_id = str(getattr(execution_ctx, "issue_id", "") or "").strip()
    issue_project = ""
    if issue_id:
        issues = subrepo(handler, "issues")
        issue = await gh.await_maybe(issues.issue(issue_id)) if issues is not None else None
        if issue is not None:
            issue_project = str(getattr(issue, "project_id", "") or "")
    project_id = project_domain.run_project_id(run, issue_project)
    projects = subrepo(handler, "projects")
    project = await gh.await_maybe(projects.project(project_id)) if projects is not None and project_id else None
    if project is None:
        from hhcortex.domain import models as domain_models

        return domain_models.Project()
    return project


async def _node_approver_allowed(handler: Any, run: Any, node_id: str, user: Any) -> bool:
    if not ac.auth_required():
        return True
    from hhcortex.domain import project as project_domain

    approvers = project_domain.approval_node_approvers(getattr(run, "workflow_snapshot", None), node_id)
    if approvers is None:
        return True
    user_id = _int_value(getattr(user, "id", 0))
    execution_ctx = getattr(run, "execution_context", None)
    responsible = _int_value(getattr(execution_ctx, "responsible_user_id", 0))
    project = await _run_project(handler, run) if getattr(approvers, "roles", None) else None
    if project is None:
        from hhcortex.domain import models as domain_models

        project = domain_models.Project()
    if project_domain.approvers_allow(approvers, user_id, project, responsible):
        return True
    login = str(getattr(user, "login_name", "") or "").strip()
    if login:
        users = subrepo(handler, "users")
        if users is not None and await gh.await_maybe(users.is_platform_admin(login)):
            return True
    return False


def _version_attr(version: Any, name: str, default: Any = None) -> Any:
    if version is None:
        return default
    if isinstance(version, dict):
        if name in version:
            return version[name]
        snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()
        return version.get(snake, default)
    if hasattr(version, name):
        return getattr(version, name)
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()
    return getattr(version, snake, default)


def _version_id(version: Any) -> str:
    return str(_version_attr(version, "id", "") or "")


def _version_has_asset(version: Any, typ: str, asset_id: str) -> bool:
    fn = getattr(version, "has_asset", None)
    if callable(fn):
        return bool(fn(typ, asset_id))
    if isinstance(version, dict):
        for key in ("assets", "references"):
            values = version.get(key)
            if isinstance(values, dict):
                items = values.get(typ, [])
            elif isinstance(values, list):
                items = values
            else:
                continue
            for item in items:
                if isinstance(item, dict):
                    if str(item.get("type", typ)) == typ and str(item.get("id", "")) == asset_id:
                        return True
                elif getattr(item, "type", typ) == typ and str(getattr(item, "id", "")) == asset_id:
                    return True
        return False
    try:
        from hhcortex.httpapi.assistant_schedule_assets import _version_has_asset as helper

        return bool(helper(version, typ, asset_id))
    except Exception:
        return False


async def _validate_scheduled_assets(handler: Any, version: Any) -> None:
    store = store_of(handler)
    candidates: list[Any] = []
    if store is not None:
        candidates.append(store)
        for attr in ("shared_schedules", "assistant"):
            sub = getattr(store, attr, None)
            if sub is not None:
                candidates.append(sub)
    for candidate in candidates:
        fn = getattr(candidate, "validate_shared_schedule_assets", None)
        if callable(fn):
            await gh.await_maybe(fn(version))
            return


# ---------------------------------------------------------------------------
# Handler


class RunsHandlers(
    WorkspacePreparationMixin,
    WorkspaceRestoreMixin,
    RunEvalMixin,
    RunWaitMixin,
    RunControlMixin,
    RunWorkspaceMixin,
    HandlerBase,
):
    """runsHandlers: run reads, creation, preflight and lifecycle controls."""

    # -- analytics ---------------------------------------------------------

    async def analytics(self, request: Request) -> Response:
        from hhcortex.domain import models

        raw_from = gh.query(request, "from", "")
        raw_to = gh.query(request, "to", "")
        filter = models.AnalyticsFilter(
            origin=gh.query(request, "origin", ""),
            project_id=gh.query(request, "projectId", ""),
            workflow_id=gh.query(request, "workflowId", ""),
            scope=gh.query(request, "scope", "").strip(),
            include_dashboard=gh.query(request, "dashboard", "") == "1",
            user_id=gh.query(request, "userId", "").strip(),
            issue_source=gh.query(request, "issueSource", "").strip(),
            requirements_only=gh.query(request, "requirementsOnly", "") == "1",
            grain=gh.query(request, "grain", "").strip(),
            time_zone=gh.query(request, "tz", "").strip(),
        )
        if raw_from != "":
            value = _parse_rfc3339(raw_from)
            if value is None:
                return error_response("invalid from timestamp", 400)
            filter.from_ = value
        if raw_to != "":
            value = _parse_rfc3339(raw_to)
            if value is None:
                return error_response("invalid to timestamp", 400)
            filter.to = value
        if filter.origin not in ("", "all", "internal", "external"):
            return error_response("origin 必须为 all、internal 或 external", 400)
        project_id = filter.project_id.strip()
        if project_id != "":
            denied = await pa.require_project_reader(request, self.server, project_id)
            if denied is not None:
                return denied
        else:
            allowed_projects, restricted = await pa.visible_project_id_set(request, self.server)
            if restricted:
                filter.project_ids = list(allowed_projects or set())
            if filter.user_id != "":
                user = await ac.request_user(request, True, self.server)
                if user is not None and _int_value(getattr(user, "id", 0)) > 0 and filter.user_id == str(user.id):
                    filter.personal_owner_id = _int_value(user.id)
                else:
                    filter.personal_owner_id = -1
        workflow_id = filter.workflow_id.strip()
        if workflow_id != "":
            catalog = subrepo(self, "catalog")
            wf = await gh.await_maybe(catalog.workflow(workflow_id)) if catalog is not None else None
            if wf is not None and not getattr(wf, "generic", False) and not getattr(wf, "shared", False):
                denied = await pa.require_project_reader(request, self.server, str(getattr(wf, "project_id", "")))
                if denied is not None:
                    return denied
        analytics_repo = subrepo(self, "analytics")
        if analytics_repo is None:
            return error_response("analytics unavailable", 503)
        cache_key = _analytics_cache_key(filter)
        cached = _analytics_cache_get(self, cache_key)
        if cached is not None:
            return gh.json_response(cached)
        try:
            snap = await gh.await_maybe(analytics_repo.analytics(filter))
        except Exception as exc:
            return error_response(str(exc), 503)
        if snap is None:
            return error_response("analytics unavailable", 503)
        data_errors = getattr(snap, "data_errors", None) or []
        if len(data_errors) > 0:
            return gh.json_response({"error": data_errors[0]}, 503)
        _analytics_cache_put(self, cache_key, snap)
        return gh.json_response(snap)

    async def workflow_metrics(self, request: Request) -> Response:
        project_id = gh.query(request, "projectId", "").strip()
        if project_id != "":
            denied = await pa.require_project_reader(request, self.server, project_id)
            if denied is not None:
                return denied
        runs = subrepo(self, "runs")
        metrics = await gh.await_maybe(runs.workflow_metrics_for(project_id)) if runs is not None else []
        metrics = list(metrics or [])
        allowed_projects, restricted = await pa.visible_project_id_set(request, self.server)
        if restricted:
            visible_allowed = {project: True for project in (allowed_projects or set())}
            catalog = subrepo(self, "catalog")
            visible = []
            for metric in metrics:
                wf_id = str(getattr(metric, "workflow_id", "") or "")
                wf = await gh.await_maybe(catalog.workflow(wf_id)) if catalog is not None and wf_id else None
                if wf is not None and not pa.workflow_visible(wf, visible_allowed, True):
                    continue
                visible.append(metric)
            metrics = visible
        return gh.json_response(metrics)

    # -- runs collection / creation / preflight ----------------------------

    async def runs(self, request: Request) -> Response:
        method = request.method.upper()
        if method == "GET":
            return await self._runs_get(request)
        if method == "POST":
            return await self._runs_post(request)
        return error_response("method not allowed", 405)

    async def _runs_get(self, request: Request) -> Response:
        from hhcortex.domain import models

        filter = models.AnalyticsFilter(project_id=gh.query(request, "projectId", ""))
        if gh.query(request, "responsible", "") == "me":
            user = await ac.request_user(request, True, self.server)
            if user is None:
                return error_response("请先登录", 401)
            filter.user_id = str(user.id)
        runs_repo = subrepo(self, "runs")
        runs = await gh.await_maybe(runs_repo.run_summaries_for(filter, "")) if runs_repo is not None else []
        if runs is None:
            return error_response("failed to load runs", 500)
        user = await ac.request_user(request, True, self.server)
        authenticated = user is not None
        allowed_projects, restricted = await pa.visible_project_id_set(request, self.server)
        allowed_projects = allowed_projects or set()
        issue_projects: dict[str, str] = {}
        if restricted:
            issues_repo = subrepo(self, "issues")
            issues = await gh.await_maybe(issues_repo.issues()) if issues_repo is not None else []
            for issue in issues or []:
                issue_projects[str(getattr(issue, "id", "") or "")] = str(getattr(issue, "project_id", "") or "")
        user_id = _int_value(getattr(user, "id", 0)) if user is not None else 0
        visible = []
        from hhcortex.domain import project as project_domain
        from hhcortex.domain import run as run_domain

        for run in runs:
            execution_ctx = getattr(run, "execution_context", None)
            responsible = _int_value(getattr(execution_ctx, "responsible_user_id", 0))
            if run_domain.run_is_personal_workspace(run):
                if not authenticated or user_id <= 0 or user_id != responsible:
                    continue
            elif restricted:
                issue_id = str(getattr(execution_ctx, "issue_id", "") or "")
                project_id = project_domain.run_project_id(run, issue_projects.get(issue_id, ""))
                if project_id == "":
                    if not authenticated or user_id <= 0 or responsible != user_id:
                        continue
                elif project_id not in allowed_projects:
                    continue
            visible.append(run)
        lang = _request_language(request)
        return gh.json_response(run_summaries(visible, lang))

    async def _runs_post(self, request: Request) -> Response:
        from hhcortex.domain import models

        raw = await gh.decode(request)
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            return error_response("invalid request body", 400)
        workflow_id = str(_field(raw, "workflowId", default="") or "").strip()
        input_text = str(_field(raw, "input", default="") or "")
        project_id = str(_field(raw, "projectId", default="") or "").strip()
        raw_draft = _field(raw, "draft", default=None)
        draft = None
        if raw_draft is not None:
            try:
                draft = models.WorkflowDefinition.from_wire(raw_draft)
            except Exception as exc:
                return error_response(str(exc), 400)
        preflight = self._route_template(request) == "/api/runs/preflight"
        if draft is not None and not preflight:
            return error_response("请先保存草稿再发起运行", 400)
        projects_repo = subrepo(self, "projects")
        project = models.Project()
        if project_id != "":
            found = await gh.await_maybe(projects_repo.project(project_id)) if projects_repo is not None else None
            if found is None:
                return gh.respond(Exception(f"project {_json.dumps(project_id, ensure_ascii=False)} not found"))
            project = found
        catalog = subrepo(self, "catalog")
        workflow = await gh.await_maybe(catalog.workflow(workflow_id)) if catalog is not None and workflow_id != "" else None
        workflow_found = workflow is not None
        if not workflow_found:
            workflow = models.WorkflowDefinition()
        workflow_project = ""
        if workflow_found and not getattr(workflow, "shared", False) and not getattr(workflow, "generic", False):
            workflow_project = str(getattr(workflow, "project_id", "") or "")
        scope = _scheduled_assets_from(request)
        version = getattr(scope, "version", None)
        scoped_workflow = (
            _version_id(version) != ""
            and str(getattr(scope, "project_id", "") or "") == project_id
            and _version_has_asset(version, "sop", workflow_id)
        )
        if scoped_workflow:
            try:
                await _validate_scheduled_assets(self, version)
            except Exception as exc:
                return gh.respond(exc)
            workflow_project = ""
        denied = await pa.require_project_writer(request, self.server, project_id, workflow_project)
        if denied is not None:
            return denied
        execution_context = models.TelemetryContext(
            project_id=project_id,
            responsible_user_id=_int_value(getattr(project, "owner_id", 0)),
        )
        current = await ac.request_user(request, True, self.server)
        if current is not None:
            current_id = _int_value(getattr(current, "id", 0))
            execution_context.responsible_user_id = current_id
            execution_context.workspace_run_id = await _dispatch_conversation_workspace(
                self, request, current_id, project_id
            )
        if execution_context.responsible_user_id == 0:
            return error_response("手动运行需要登录用户或已配置 Owner 的项目", 409)
        run_knowledge_refs: list[Any] | None = None
        if _has_field(raw, "knowledgeRefs") and _field(raw, "knowledgeRefs", default=None) is not None:
            raw_refs = _field(raw, "knowledgeRefs", default=None) or []
            try:
                refs = [
                    item if isinstance(item, models.KnowledgeRef) else models.KnowledgeRef.from_wire(item)
                    for item in raw_refs
                ]
            except Exception as exc:
                return error_response(str(exc), 400)
            try:
                await self.validate_user_knowledge_refs(execution_context.responsible_user_id, refs)
            except Exception as exc:
                return error_response(str(exc), 400)
            run_knowledge_refs = list(refs)
        repositories: list[Any] = []
        repository_id = ""
        if _has_field(raw, "repositoryId") and _field(raw, "repositoryId", default=None) is not None:
            repository_id = str(_field(raw, "repositoryId", default="") or "").strip()
        elif getattr(workflow, "generic", False):
            repository_id = str(getattr(project, "default_repository_id", "") or "").strip()
        if repository_id != "":
            repo_def = await gh.await_maybe(catalog.repository(repository_id)) if catalog is not None else None
            if (
                repo_def is None
                or project_id == ""
                or str(getattr(repo_def, "project_id", "") or "") != project_id
            ):
                return gh.json_response(
                    {"code": "repository_required", "error": "所选代码仓库在当前项目不可用，请重新选择"},
                    409,
                )
            repositories = [_repository_run_context(repo_def)]
        execution_context.knowledge_refs = run_knowledge_refs
        if scoped_workflow:
            execution_context.shared_schedule_id = _version_id(version)
            execution_context.shared_schedule_version = _int_value(_version_attr(version, "version", 0))
        if preflight:
            check: Any = None
            error: Exception | None = None
            if draft is not None:
                denied = await self._authorize_preflight_draft(
                    request, draft, workflow_id, project_id, workflow, workflow_found
                )
                if denied is not None:
                    return denied
                try:
                    check = await _invoke_engine(
                        self,
                        ("preflight_sop_definition", "PreflightSOPDefinition"),
                        (
                            (request, draft, repositories, execution_context),
                            (draft, repositories, execution_context),
                        ),
                    )
                except Exception as exc:
                    error = exc
            else:
                try:
                    check = await _invoke_engine(
                        self,
                        ("preflight_sop_run", "PreflightSOPRun"),
                        (
                            (request, workflow_id, repositories, execution_context),
                            (workflow_id, repositories, execution_context),
                        ),
                    )
                except Exception as exc:
                    error = exc
            if error is not None:
                check = _with_blocker(check, str(error))
            payload = wire_obj(check) if check is not None else {"workflowId": "", "repositories": []}
            if isinstance(payload, dict):
                payload = sorted_map(payload)
            return gh.json_response(payload, 200, {"Cache-Control": "private, no-store"})
        try:
            value = await _invoke_engine(
                self,
                ("start_with_repositories", "StartWithRepositories"),
                (
                    (request, workflow_id, input_text, repositories, execution_context),
                    (workflow_id, input_text, repositories, execution_context),
                ),
            )
        except Exception as exc:
            if is_workspace_in_use(exc):
                return gh.json_response({"error": str(exc)}, 409)
            if hasattr(gh, "respond"):
                return gh.respond(exc)
            return error_response(str(exc), 400)
        lang = _request_language(request)
        return gh.json_response(public_run(value, False, lang), 201)

    def _route_template(self, request: Request) -> str:
        matcher = getattr(self.server, "match_route_path", None)
        if callable(matcher):
            try:
                found = matcher(request.method, request.url.path)
                if found:
                    return str(found[0])
            except Exception:
                return request.url.path
        return request.url.path

    async def validate_user_knowledge_refs(self, user_id: int, refs: list[Any]) -> None:
        if not refs:
            return
        from hhcortex.domain import knowledge_ref

        knowledge_ref.validate_knowledge_refs(refs)
        get_connector = getattr(self, "knowledge_connector", None)
        if callable(get_connector):
            for ref in refs:
                connector = await gh.await_maybe(get_connector(user_id, ref.connector_id))
                if connector is None or not getattr(connector, "enabled", False):
                    raise ValueError(
                        f"所选知识库连接器 {ref.connector_id} 不存在、已停用或不属于当前用户"
                    )

    async def _authorize_preflight_draft(
        self,
        request: Request,
        draft: Any,
        workflow_id: str,
        project_id: str,
        stored: Any,
        exists: bool,
    ) -> Response | None:
        if (
            workflow_id == ""
            or draft.id != workflow_id
            or project_id == ""
            or (
                not getattr(stored, "generic", False)
                and (
                    draft.project_id != project_id
                    or (exists and str(getattr(stored, "project_id", "") or "") != project_id)
                )
            )
        ):
            return error_response("请选择草稿所属项目后检查运行条件", 400)
        if getattr(stored, "generic", False) and not await ac.is_platform_admin(request, self.server):
            return error_response("只有平台管理员可以检查内置模板的未保存草稿", 403)
        draft.generic = bool(getattr(stored, "generic", False))
        draft.shared = bool(getattr(stored, "shared", False))
        if draft.generic:
            draft.project_id = str(getattr(stored, "project_id", "") or "")
        draft.status = str(getattr(stored, "status", "") or "") if exists else "draft"
        catalog = subrepo(self, "catalog")
        if not getattr(draft, "generic", False):
            try:
                await gh.await_maybe(catalog.validate_workflow_agent_scopes(draft))
            except Exception as exc:
                return error_response(str(exc), 400)
        if not getattr(draft, "auto_select_sandbox", False):
            profile = (
                await gh.await_maybe(catalog.sandbox(str(getattr(draft, "sandbox_profile_id", "") or "")))
                if catalog is not None
                else None
            )
            if profile is None or not project_domain_catalog_visible(
                str(getattr(profile, "project_id", "") or ""),
                bool(getattr(profile, "shared", False)),
                project_id,
            ):
                return error_response("所选运行沙箱在当前项目不可用，请重新选择", 400)
        try:
            await gh.await_maybe(catalog.validate_workflow_sharing(draft))
        except Exception as exc:
            return error_response(str(exc), 400)
        return None

    # -- single run / actions ----------------------------------------------

    async def run(self, request: Request) -> Response:
        from hhcortex.domain import models

        run_id = path_param(request, "id")
        template = self._route_template(request)
        control_templates = {
            "/api/runs/:id/approve",
            "/api/runs/:id/reject",
            "/api/runs/:id/retry",
            "/api/runs/:id/decline-retry",
            "/api/runs/:id/pause",
            "/api/runs/:id/resume",
            "/api/runs/:id/refresh-sop",
            "/api/runs/:id/pass",
        }
        if template in control_templates:
            rejected = await self.reject_non_sop_control(request, run_id)
            if rejected is not None:
                return rejected
        runs_repo = subrepo(self, "runs")
        if template == "/api/runs/:id":
            if request.method.upper() == "GET":
                value = await gh.await_maybe(runs_repo.run_view(run_id)) if runs_repo is not None else None
                if value is None:
                    return error_response("run not found", 404)
                return gh.json_response(public_run(value, False, _request_language(request)))
            try:
                await _invoke_engine(self, ("delete_run", "DeleteRun"), ((run_id,), (request, run_id)))
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response({"status": "deleted"})
        if template == "/api/runs/:id/telemetry":
            if not await self._run_exists(run_id):
                return error_response("run not found", 404)
            node_id = gh.query(request, "nodeId", "").strip()
            adapter = gh.query(request, "adapter", "").strip()
            params = request.query_params
            page = await gh.await_maybe(
                runs_repo.query_run_telemetry(
                    run_id,
                    node_id,
                    adapter,
                    _parse_query_int64(request, "after"),
                    _parse_query_int64(request, "before"),
                    after_set="after" in params,
                    before_set="before" in params,
                    limit=_parse_page_limit(request),
                )
            )
            expanded = gh.query(request, "expanded", "") == "true"
            events = []
            for event in getattr(page, "events", None) or []:
                events.append(expanded_telemetry_event(event) if expanded else slim_telemetry_event(event))
            return gh.json_response(
                sorted_map(
                    {
                        "runId": run_id,
                        "sequence": getattr(page, "sequence", 0),
                        "events": events,
                        "nextAfter": getattr(page, "next_after", 0),
                        "nextBefore": getattr(page, "next_before", 0),
                        "hasMore": bool(getattr(page, "has_more", False)),
                    }
                )
            )
        if template == "/api/runs/:id/logs":
            if not await self._run_exists(run_id):
                return error_response("run not found", 404)
            node_id = gh.query(request, "nodeId", "").strip()
            params = request.query_params
            page = await gh.await_maybe(
                runs_repo.query_run_logs(
                    run_id,
                    node_id,
                    _parse_query_int64(request, "after"),
                    _parse_query_int64(request, "before"),
                    after_set="after" in params,
                    before_set="before" in params,
                    limit=_parse_page_limit(request),
                )
            )
            logs = [slim_log_record(record) for record in (getattr(page, "logs", None) or [])]
            return gh.json_response(
                sorted_map(
                    {
                        "runId": run_id,
                        "sequence": getattr(page, "sequence", 0),
                        "logs": logs,
                        "nextAfter": getattr(page, "next_after", 0),
                        "nextBefore": getattr(page, "next_before", 0),
                        "hasMore": bool(getattr(page, "has_more", False)),
                    }
                )
            )
        if template == "/api/runs/:id/logs.txt":
            if not await self._run_exists(run_id):
                return error_response("run not found", 404)
            node_id = gh.query(request, "nodeId", "").strip()
            try:
                records = await gh.await_maybe(runs_repo.dump_run_logs(run_id, node_id))
            except Exception as exc:
                return gh.respond(exc)
            records = list(records or [])
            header = (
                "# HHCortex worker logs\n"
                f"# run={run_id}\n"
                f"# nodes={log_dump_node_label(node_id)}\n"
                f"# count={len(records)}\n\n"
            )
            chunks = [header]
            for record in records:
                stamp = _local_stamp(getattr(record, "timestamp", None))
                context = getattr(record, "context", None)
                node = str(getattr(context, "node_id", "") or "") if context is not None else ""
                if node == "":
                    node = "run"
                chunks.append(
                    f"{stamp}\t{node}\t{getattr(record, 'stream', '')}\n{getattr(record, 'body', '')}\n\n"
                )
            return Response(
                content="".join(chunks).encode("utf-8"),
                status_code=200,
                headers={
                    "content-type": "text/plain; charset=utf-8",
                    "content-disposition": f'attachment; filename="{run_id}-worker-logs.txt"',
                },
            )
        if template == "/api/runs/:id/signals":
            try:
                envelope = await gh.decode(request, models.WorkerEnvelope)
            except Exception as exc:
                return gh.respond(exc)
            try:
                await _invoke_engine(
                    self,
                    ("ingest_worker_envelope", "IngestWorkerEnvelope"),
                    ((run_id, envelope), (request, run_id, envelope)),
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response({"accepted": True}, 202)
        if template == "/api/runs/:id/artifacts/:name":
            name = path_param(request, "name")
            try:
                artifact, body = await gh.await_maybe(runs_repo.open_artifact_content(run_id, name))
            except Exception:
                return error_response("artifact not found", 404)
            return _artifact_response(artifact, body, gh.query(request, "download", "") == "1")
        if template == "/api/runs/:id/approve":
            try:
                decision = await gh.decode(request, models.HumanDecision)
            except Exception as exc:
                return gh.respond(exc)
            blocked = await self._reject_blocked_issue_run(run_id)
            if blocked is not None:
                return blocked
            denied = await self.require_run_node_approver(request, run_id, decision.node_id)
            if denied is not None:
                return denied
            try:
                await _invoke_engine(
                    self,
                    ("approve", "Approve"),
                    (
                        (run_id, decision.node_id, decision.context, *decision_expectation(decision.node_id, decision.expected)),
                        (run_id, decision.node_id, decision.context),
                    ),
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.respond(None)
        if template == "/api/runs/:id/reject":
            try:
                decision = await gh.decode(request, models.RejectRequest)
            except Exception as exc:
                return gh.respond(exc)
            blocked = await self._reject_blocked_issue_run(run_id)
            if blocked is not None:
                return blocked
            denied = await self.require_run_node_approver(request, run_id, decision.node_id)
            if denied is not None:
                return denied
            try:
                await _invoke_engine(
                    self,
                    ("reject", "Reject"),
                    (
                        (run_id, decision, *decision_expectation(decision.node_id, decision.expected)),
                        (run_id, decision),
                    ),
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.respond(None)
        if template == "/api/runs/:id/retry":
            try:
                decision = await gh.decode(request, models.HumanDecision)
            except Exception as exc:
                return gh.respond(exc)
            blocked = await self._reject_blocked_issue_run(run_id)
            if blocked is not None:
                return blocked
            denied = await self.require_run_node_approver(request, run_id, decision.node_id)
            if denied is not None:
                return denied
            prepared = await self.prepare_run_activation_workspace(request, run_id)
            if prepared is not None:
                return prepared
            try:
                await _invoke_engine(
                    self,
                    ("retry_context", "RetryContext"),
                    (
                        (
                            request,
                            run_id,
                            decision.node_id,
                            decision.reason,
                            decision.context,
                            *decision_expectation(decision.node_id, decision.expected),
                        ),
                        (
                            run_id,
                            decision.node_id,
                            decision.reason,
                            decision.context,
                            *decision_expectation(decision.node_id, decision.expected),
                        ),
                    ),
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.respond(None)
        if template == "/api/runs/:id/decline-retry":
            try:
                raw = await gh.decode(request)
            except Exception as exc:
                return gh.respond(exc)
            node_id = str(_field(raw if isinstance(raw, dict) else {}, "nodeId", default="") or "")
            denied = await self.require_run_node_approver(request, run_id, node_id)
            if denied is not None:
                return denied
            try:
                await _invoke_engine(
                    self,
                    ("decline_retry", "DeclineRetry"),
                    ((run_id, node_id),),
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.respond(None)
        if template == "/api/runs/:id/cancel":
            try:
                await _invoke_engine(self, ("cancel", "Cancel"), ((run_id,),))
            except Exception as exc:
                return gh.respond(exc)
            return gh.respond(None)
        if template == "/api/runs/:id/pause":
            try:
                await _invoke_engine(self, ("pause", "Pause"), ((run_id,),))
            except Exception as exc:
                return gh.respond(exc)
            return gh.respond(None)
        if template == "/api/runs/:id/resume":
            try:
                decision = await gh.decode(request, models.HumanDecision)
            except Exception as exc:
                return gh.respond(exc)
            blocked = await self._reject_blocked_issue_run(run_id)
            if blocked is not None:
                return blocked
            prepared = await self.prepare_run_activation_workspace(request, run_id)
            if prepared is not None:
                return prepared
            try:
                await _invoke_engine(
                    self,
                    ("resume_paused_context", "ResumePausedContext"),
                    ((request, run_id, decision.context), (run_id, decision.context)),
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.respond(None)
        if template == "/api/runs/:id/refresh-sop":
            try:
                await _invoke_engine(
                    self, ("refresh_run_sop", "RefreshRunSOP"), ((run_id,), (request, run_id))
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.respond(None)
        if template == "/api/runs/:id/pass":
            try:
                decision = await gh.decode(request, models.HumanDecision)
            except Exception as exc:
                return gh.respond(exc)
            blocked = await self._reject_blocked_issue_run(run_id)
            if blocked is not None:
                return blocked
            try:
                await _invoke_engine(
                    self,
                    ("pass_run", "pass_", "Pass"),
                    (
                        (
                            run_id,
                            decision.node_id,
                            decision.context,
                            *decision_expectation(decision.node_id, decision.expected),
                        ),
                        (run_id, decision.node_id, decision.context),
                    ),
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.respond(None)
        return Response(status_code=404)

    async def _run_exists(self, run_id: str) -> bool:
        runs_repo = subrepo(self, "runs")
        if runs_repo is None:
            return False
        fn = getattr(runs_repo, "run_exists", None)
        if callable(fn):
            return bool(await gh.await_maybe(fn(run_id)))
        run = await gh.await_maybe(runs_repo.run_header(run_id))
        return bool(run is not None and getattr(run, "id", ""))

    async def _reject_blocked_issue_run(self, run_id: str) -> Response | None:
        runs_repo = subrepo(self, "runs")
        run = await gh.await_maybe(runs_repo.run_view(run_id)) if runs_repo is not None else None
        if run is None:
            return None
        execution_ctx = getattr(run, "execution_context", None)
        issue_id = str(getattr(execution_ctx, "issue_id", "") or "").strip()
        if issue_id == "":
            return None
        issues = subrepo(self, "issues")
        issue = await gh.await_maybe(issues.issue(issue_id)) if issues is not None else None
        if issue is None:
            return None
        try:
            from hhcortex.domain.issue import issue_execution_blocked_reason

            reason = issue_execution_blocked_reason(issue)
        except Exception:
            reason = ""
        if not reason:
            return None
        return error_response(str(reason), 409)

    async def require_run_node_approver(self, request: Request, run_id: str, node_id: str) -> Response | None:
        if not ac.auth_required():
            return None
        runs_repo = subrepo(self, "runs")
        run = await gh.await_maybe(runs_repo.run_with_nodes(run_id)) if runs_repo is not None else None
        if run is None or not getattr(run, "id", ""):
            return None
        from hhcortex.domain import project as project_domain

        approvers = project_domain.approval_node_approvers(getattr(run, "workflow_snapshot", None), node_id)
        if approvers is None:
            return None
        user = await ac.request_user(request, True, self.server)
        if user is None or await _node_approver_allowed(self, run, node_id, user):
            return None
        message = await node_approver_denied(self, run, node_id)
        return error_response(message, 403)

    async def prepare_run_activation_workspace(self, request: Request, run_id: str) -> Response | None:
        runs_repo = subrepo(self, "runs")
        run = await gh.await_maybe(runs_repo.run_state(run_id)) if runs_repo is not None else None
        if run is not None:
            defer = await _engine_result(
                self,
                ("should_defer_restore_until_admitted", "ShouldDeferRestoreUntilAdmitted"),
                ((run,),),
                default=False,
            )
            if defer:
                return None
        from .workspace_restore import prepare_workspace_restore

        return await prepare_workspace_restore(self, request, run_id)


def project_domain_catalog_visible(item_project_id: str, shared: bool, current_project_id: str) -> bool:
    from hhcortex.domain.project import catalog_visible

    return catalog_visible(item_project_id, shared, current_project_id)


def _scheduled_assets_from(request: Request) -> Any:
    try:
        from .assistant_schedule_assets import scheduled_assets_from

        ctx = getattr(request, "state", None)
        scope = scheduled_assets_from(getattr(ctx, "_hhcortex_scheduled_assets", None) if ctx is not None else None)
        if _version_id(getattr(scope, "version", None)) != "":
            return scope
        attached = getattr(ctx, "scheduled_assets", None) if ctx is not None else None
        if attached is not None:
            return attached
        return scope
    except Exception:
        return type("_Scope", (), {"project_id": "", "version": None})()


async def _dispatch_conversation_workspace(handler: Any, request: Request, user_id: int, project_id: str) -> str:
    try:
        from .conversation_sop import dispatch_conversation_workspace

        return str(await gh.await_maybe(dispatch_conversation_workspace(handler, request, user_id, project_id)) or "")
    except Exception:
        return ""


def _with_blocker(check: Any, message: str) -> Any:
    if check is None:
        return {"workflowId": "", "repositories": [], "blocker": message}
    if isinstance(check, dict):
        out = dict(check)
        out["blocker"] = message
        return out
    try:
        check.blocker = message
    except Exception:
        payload = wire_obj(check)
        if isinstance(payload, dict):
            payload["blocker"] = message
            return payload
    return check


def _local_stamp(value: Any) -> str:
    if not isinstance(value, dt.datetime):
        return "00:00:00"
    if value.year <= 1:
        return "00:00:00"
    current = value
    if current.tzinfo is not None:
        current = current.astimezone()
    return current.strftime("%H:%M:%S")


def _artifact_response(artifact: Any, body: Any, download: bool) -> Response:
    data = body.encode("utf-8") if isinstance(body, str) else bytes(body or b"")
    file_name = artifact_file_name(artifact)
    media_type_raw = str(getattr(artifact, "media_type", "") or "")
    is_html = is_html_run_artifact(artifact)
    headers: dict[str, str] = {"ETag": '"' + str(getattr(artifact, "sha256", "") or "") + '"'}
    if download:
        headers["Content-Security-Policy"] = "default-src 'none'"
        disposition = _format_media_type("attachment", {"filename": file_name})
        headers["Content-Disposition"] = disposition if disposition else "attachment"
        media_type = media_type_raw
        if media_type == "" or is_html or base_media_type(media_type) == "image/svg+xml":
            media_type = "application/octet-stream"
        headers["Content-Type"] = media_type
        return Response(content=data, status_code=200, headers=headers)
    media_type = media_type_raw
    if is_html:
        headers["Content-Security-Policy"] = HTML_ARTIFACT_CSP
        headers["X-Frame-Options"] = "SAMEORIGIN"
        media_type = "text/html; charset=utf-8"
    elif media_type.startswith("text/") and ";" not in media_type:
        media_type = media_type + "; charset=utf-8"
    headers["Content-Disposition"] = f"inline; filename={gh.go_quote(file_name)}"
    if media_type != "":
        headers["Content-Type"] = media_type
    return Response(content=data, status_code=200, headers=headers)


def runs_handler(server: Any) -> RunsHandlers:
    handler = getattr(server, "handlers", {}).get("runs") if hasattr(server, "handlers") else None
    if handler is None:
        handler = getattr(server, "runs", None)
    if not isinstance(handler, RunsHandlers):
        handler = RunsHandlers(server)
    server.handlers["runs"] = handler
    server.runs = handler
    return handler


def register_routes(server: Any) -> None:
    handler = runs_handler(server)
    server.get("/api/analytics", handler.analytics)
    server.get("/api/workflow-metrics", handler.workflow_metrics)
    server.get("/api/runs", handler.runs)
    server.post("/api/runs", handler.runs)
    server.post("/api/runs/preflight", handler.runs)
    server.get("/api/runs/:id", handler.run)
    server.delete("/api/runs/:id", handler.run)
    server.get("/api/runs/:id/telemetry", handler.run)
    server.get("/api/runs/:id/logs", handler.run)
    server.get("/api/runs/:id/logs.txt", handler.run)
    server.post("/api/runs/:id/signals", handler.run)
    server.get("/api/runs/:id/artifacts/:name", handler.run)
    server.post("/api/runs/:id/approve", handler.run)
    server.post("/api/runs/:id/reject", handler.run)
    server.post("/api/runs/:id/retry", handler.run)
    server.post("/api/runs/:id/decline-retry", handler.run)
    server.post("/api/runs/:id/cancel", handler.run)
    server.post("/api/runs/:id/pause", handler.run)
    server.post("/api/runs/:id/resume", handler.run)
    server.post("/api/runs/:id/refresh-sop", handler.run)
    server.post("/api/runs/:id/pass", handler.run)


__all__ = [
    "HTML_ARTIFACT_CSP",
    "RunsHandlers",
    "artifact_extension",
    "artifact_file_name",
    "base_media_type",
    "decision_expectation",
    "expanded_telemetry_event",
    "is_html_run_artifact",
    "log_dump_node_label",
    "public_live_run",
    "public_run",
    "register_routes",
    "run_summaries",
    "runs_handler",
    "slim_log_record",
    "slim_telemetry_event",
    "slim_workflow_snapshot",
]