"""Project credential binding on assistant sessions."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from . import gin_helpers as gh

ASSISTANT_PROJECT_CREDENTIAL_AVAILABLE = ""
ASSISTANT_PROJECT_CREDENTIAL_UNAVAILABLE = "unavailable"
ASSISTANT_PROJECT_CREDENTIAL_ACCESS_DENIED = "access-denied"


@dataclass
class AssistantProjectCredentialNotes:
    initial: str = ""
    changes: str = ""


def session_supports_project_credentials(session: Any) -> bool:
    return (
        not bool(getattr(session, "shared", False))
        and str(getattr(session, "run_id", "") or "") == ""
        and str(getattr(session, "source", "") or "") != "sop-designer"
    )


def _sort_unique(values: list[str]) -> list[str]:
    out: list[str] = []
    for value in sorted(values):
        if not out or out[-1] != value:
            out.append(value)
    return out


def conversation_project_credential_context(
    session: Any, items: list[Any], observed_at: dt.datetime
) -> tuple[AssistantProjectCredentialNotes, dict[str, Any]]:
    from hhcortex.domain.models import AssistantProjectCredentialObservation

    previous_observations = getattr(session, "project_credential_observations", None) or {}
    credential_ids = list(getattr(session, "project_credential_ids", None) or [])
    observations: dict[str, AssistantProjectCredentialObservation] = {}
    available: list[str] = []
    updated: list[str] = []
    unavailable: list[str] = []
    changed = False
    for item in items:
        item_id = str(getattr(item, "id", "") or "")
        previous = previous_observations.get(item_id)
        if previous is None:
            previous = AssistantProjectCredentialObservation()
        variables = list(getattr(item, "variables", None) or [])
        observations[item_id] = AssistantProjectCredentialObservation(
            variables=variables,
            updated_at=getattr(item, "updated_at", None),
            observed_at=observed_at,
        )
        available.extend(variables)
        seen = item_id in previous_observations
        changed = changed or (not seen or getattr(previous, "status", "") != ASSISTANT_PROJECT_CREDENTIAL_AVAILABLE)
        prev_updated = getattr(previous, "updated_at", None)
        if prev_updated is not None and (
            prev_updated != getattr(item, "updated_at", None)
            or list(getattr(previous, "variables", None) or []) != variables
        ):
            changed = True
            updated.extend(variables)
            unavailable.extend(list(getattr(previous, "variables", None) or []))
    unknown_binding = False
    for credential_id in credential_ids:
        if credential_id in observations:
            continue
        previous = previous_observations.get(credential_id)
        if previous is None:
            previous = AssistantProjectCredentialObservation()
        if getattr(previous, "status", "") != ASSISTANT_PROJECT_CREDENTIAL_UNAVAILABLE:
            changed = True
            prev_vars = list(getattr(previous, "variables", None) or [])
            unavailable.extend(prev_vars)
            unknown_binding = unknown_binding or len(prev_vars) == 0
        previous.status = ASSISTANT_PROJECT_CREDENTIAL_UNAVAILABLE
        previous.observed_at = observed_at
        observations[credential_id] = previous
    prompts = AssistantProjectCredentialNotes()
    notes: list[str] = []
    if available:
        available = sorted(available)
        line = (
            "项目凭据的环境变量为 "
            + "、".join(available)
            + "。需要时在项目工作区通过进程环境使用，以进程实际环境为准，避免输出值。"
        )
        prompts.initial = "\n" + line + "\n"
        notes.append(line)
    if not changed:
        return prompts, observations
    unavailable = [name for name in unavailable if name not in available]
    updated = sorted(updated)
    unavailable = _sort_unique(unavailable)
    if updated:
        notes.append("项目凭据环境变量 " + "、".join(updated) + " 的配置已更新，请使用当前环境中的值。")
    if unavailable:
        notes.append("项目凭据环境变量 " + "、".join(unavailable) + " 本轮已不可用。")
    if unknown_binding:
        notes.append("有已绑定的项目凭据本轮不可用。")
    if updated or unavailable or unknown_binding:
        notes.append("继续处理用户请求，仅在任务确实需要不可用的凭据时说明。")
    prompts.changes = "\n" + "\n".join(notes) + "\n"
    return prompts, observations


async def project_credential_access(
    handler: Any, request: Any, project_id: str, user_id: int
) -> tuple[bool, bool]:
    from .assistant_preferences import repo_call

    project = await repo_call(handler, ("project", "Project"), project_id, default=None)
    if project is None or getattr(project, "id", "") != project_id:
        return False, False
    if user_id <= 0 or getattr(project, "archived_at", None) is not None:
        return False, False
    is_admin = False
    try:
        from . import auth_context as ac

        is_admin = bool(await ac.is_platform_admin(request, getattr(handler, "server", None)))
    except Exception:
        is_admin = False
    if is_admin or int(getattr(project, "owner_id", 0) or 0) == user_id:
        return True, True
    for member in getattr(project, "members", None) or []:
        if int(getattr(member, "user_id", 0) or 0) == user_id:
            role = str(getattr(member, "role", "") or "").strip().lower()
            return role in ("member", "maintainer"), role == "maintainer"
    return False, False


async def validate_session_project_credentials(
    handler: Any, request: Any, session: Any, user_id: int
) -> tuple[bool, str | None, int]:
    use, _manage = await project_credential_access(
        handler, request, str(getattr(session, "project_id", "") or ""), user_id
    )
    credential_ids = list(getattr(session, "project_credential_ids", None) or [])
    if not session_supports_project_credentials(session) or (credential_ids and not use):
        return False, "仅有权限的普通项目会话可以绑定项目凭据", 403
    from .assistant_preferences import repo_call

    try:
        await repo_call(
            handler,
            ("project_credential_variable_names", "ProjectCredentialVariableNames"),
            str(getattr(session, "project_id", "") or ""),
            credential_ids,
        )
    except Exception as exc:
        return False, str(exc), 400
    return True, None, 0


async def session_project_credential_context(
    handler: Any, request: Any, session: Any, user_id: int
) -> tuple[AssistantProjectCredentialNotes, dict[str, Any] | None, str | None, int]:
    if not session_supports_project_credentials(session):
        return AssistantProjectCredentialNotes(), None, "当前会话不能使用项目凭据", 403
    observed_at = dt.datetime.now(dt.UTC)
    project_id = str(getattr(session, "project_id", "") or "")
    use, _ = await project_credential_access(handler, request, project_id, user_id)
    if not use:
        from hhcortex.domain.models import AssistantProjectCredentialObservation

        previous_observations = getattr(session, "project_credential_observations", None) or {}
        observations: dict[str, AssistantProjectCredentialObservation] = {}
        changed = False
        for credential_id in getattr(session, "project_credential_ids", None) or []:
            previous = previous_observations.get(credential_id)
            if previous is None:
                previous = AssistantProjectCredentialObservation()
            changed = changed or getattr(previous, "status", "") != ASSISTANT_PROJECT_CREDENTIAL_ACCESS_DENIED
            previous.status = ASSISTANT_PROJECT_CREDENTIAL_ACCESS_DENIED
            previous.observed_at = observed_at
            observations[credential_id] = previous
        if not changed:
            return AssistantProjectCredentialNotes(), observations, None, 0
        return (
            AssistantProjectCredentialNotes(
                changes="\n本轮无权使用已绑定的项目凭据。继续处理用户请求，仅在任务确实需要凭据时说明。\n"
            ),
            observations,
            None,
            0,
        )
    from .assistant_preferences import repo_call

    try:
        items = await repo_call(
            handler,
            ("available_project_credential_metadata", "AvailableProjectCredentialMetadata"),
            project_id,
            list(getattr(session, "project_credential_ids", None) or []),
            default=[],
        )
    except Exception as exc:
        return AssistantProjectCredentialNotes(), None, str(exc), 400
    notes, observations = conversation_project_credential_context(session, list(items or []), observed_at)
    return notes, observations, None, 0


def mask_project_secrets(text: str, secrets: list[str]) -> str:
    out = text
    for value in secrets or []:
        if value:
            out = out.replace(value, "[redacted]")
    return out


async def _user_from(handler: Any, request: Any) -> Any:
    from .assistant_preferences import current_user

    return await current_user(handler, request)


class AssistantProjectCredentialsMixin:
    """Project credential route attached to AssistantHandlers."""

    async def session_project_credentials(self, request: Any) -> Any:
        from .assistant_preferences import repo_call

        user = await _user_from(self, request)
        user_id = int(getattr(user, "id", 0) or 0) if user is not None else 0
        if user is None or user_id <= 0:
            return gh.json_response({"error": "请先登录"}, 401)
        session_id = str((request.path_params or {}).get("id") or "")
        session = await repo_call(self, ("assistant_session", "AssistantSession"), user_id, session_id)
        if isinstance(session, tuple):
            session = session[0] if session else None
        if session is None:
            return gh.json_response({"error": "会话不存在"}, 404)
        try:
            body = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        data = body if isinstance(body, dict) else {}
        ids = data.get("projectCredentialIds")
        if ids is None:
            return gh.json_response({"error": "请提供 projectCredentialIds，空数组表示清除绑定"}, 400)
        if not isinstance(ids, list):
            return gh.json_response({"error": "invalid projectCredentialIds"}, 400)
        session.project_credential_ids = [str(item) for item in ids]
        valid, error, status = await validate_session_project_credentials(self, request, session, user_id)
        if not valid:
            return gh.json_response({"error": error or ""}, status)
        try:
            await repo_call(
                self,
                ("set_assistant_session_project_credentials", "SetAssistantSessionProjectCredentials"),
                user_id,
                getattr(session, "id", session_id),
                getattr(session, "project_id", ""),
                session.project_credential_ids,
            )
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 409)
        stored = await repo_call(self, ("assistant_session", "AssistantSession"), user_id, session_id)
        if isinstance(stored, tuple):
            stored = stored[0] if stored else None
        payload = stored.to_wire() if stored is not None and hasattr(stored, "to_wire") else (
            stored if stored is not None else session.to_wire() if hasattr(session, "to_wire") else {}
        )
        return gh.json_response(payload, 200)

    sessionProjectCredentials = session_project_credentials
    validateSessionProjectCredentials = validate_session_project_credentials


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


class _StandaloneAssistantHandlers(AssistantProjectCredentialsMixin):
    def __init__(self, server: Any) -> None:
        self.server = server
        self.repo = getattr(server, "store", None) or getattr(server, "repo", None)
        self.store = self.repo
        self.engine = getattr(server, "engine", None)
        self.notifications = getattr(server, "notifications", None)


def register_routes(server: Any) -> None:
    server.add_route(
        "PUT",
        "/api/assistant/sessions/:id/project-credentials",
        _RouteProxy(server, "session_project_credentials"),
    )


__all__ = [
    "ASSISTANT_PROJECT_CREDENTIAL_ACCESS_DENIED",
    "ASSISTANT_PROJECT_CREDENTIAL_AVAILABLE",
    "ASSISTANT_PROJECT_CREDENTIAL_UNAVAILABLE",
    "AssistantProjectCredentialNotes",
    "AssistantProjectCredentialsMixin",
    "conversation_project_credential_context",
    "mask_project_secrets",
    "project_credential_access",
    "register_routes",
    "session_project_credential_context",
    "session_supports_project_credentials",
    "validate_session_project_credentials",
]