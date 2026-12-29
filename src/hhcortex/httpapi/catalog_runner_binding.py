"""Runner binding validation for catalog assets."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh


def _trim(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


async def _store_of(handler: Any) -> Any:
    store = getattr(handler, "store", None)
    if store is not None:
        return store
    server = getattr(handler, "server", None)
    if server is not None:
        return getattr(server, "store", None)
    return None


def _server_of(handler: Any) -> Any:
    return getattr(handler, "server", handler)


def unshared_runner_name(
    runner: Any, found: bool, user: Any, signed_in: bool
) -> str:
    if not found or not signed_in or user is None:
        return ""
    owner_id = int(getattr(runner, "owner_user_id", 0) or 0)
    user_id = int(getattr(user, "id", 0) or 0)
    if owner_id != user_id:
        return ""
    name = _trim(getattr(runner, "name", "")) or str(getattr(runner, "id", "") or "")
    return "。「" + name + "」还没有共享给这个项目"


async def require_runner_binding(
    request: Request,
    handler: Any,
    project_id: str,
    runner_id: str,
    stored: str,
) -> Response | None:
    runner_id = _trim(runner_id)
    if runner_id == "" or runner_id == _trim(stored):
        return None
    if project_id == "":
        return gh.json_response({"error": "请在项目内绑定执行机器"}, 400)
    server = _server_of(handler)
    user = await ac.request_user(request, True, server)
    signed_in = user is not None
    store = await _store_of(handler)
    runners = getattr(store, "runners", None) if store is not None else None
    runner = None
    found = False
    if runners is not None:
        lookup = getattr(runners, "runner", None)
        if callable(lookup):
            runner = await gh.await_maybe(lookup(runner_id))
            found = runner is not None
    allowed = False
    if signed_in and found and runners is not None:
        can_use = getattr(runners, "can_use_runner", None)
        if callable(can_use):
            user_id = int(getattr(user, "id", 0) or 0)
            allowed = bool(await gh.await_maybe(can_use(runner, project_id, user_id)))
    if not signed_in or not found or not allowed:
        return gh.json_response(
            {
                "error": "只能绑定已共享给当前项目的执行机器"
                + unshared_runner_name(runner, found, user, signed_in)
            },
            403,
        )
    return None


async def validate_workflow_runner_bindings(
    request: Request,
    handler: Any,
    wf: Any,
) -> Response | None:
    store = await _store_of(handler)
    catalog = getattr(store, "catalog", None) if store is not None else None
    if catalog is not None:
        lookup_generic = getattr(catalog, "generic_template_by_workflow", None)
        if callable(lookup_generic):
            generic = await gh.await_maybe(lookup_generic(wf.id))
            if generic is not None:
                wf.generic = True
    previous = None
    if catalog is not None:
        lookup = getattr(catalog, "workflow", None)
        if callable(lookup):
            previous = await gh.await_maybe(lookup(wf.id))
    found = previous is not None
    if _trim(getattr(wf, "project_id", "")) == "":
        wf.project_id = str(getattr(previous, "project_id", "") or "") if found else ""

    from hhcortex.domain import workflow as workflow_domain

    try:
        workflow_domain.validate_workflow_runner_bindings(wf)
    except Exception as err:
        return gh.json_response({"error": str(err)}, 400)

    stored: dict[str, str] = {}
    if found and getattr(previous, "project_id", "") == wf.project_id:
        for node in getattr(previous, "nodes", None) or []:
            stored[str(getattr(node, "id", "") or "")] = str(
                getattr(node, "execution_runner_id", "") or ""
            )
    for node in getattr(wf, "nodes", None) or []:
        node_id = str(getattr(node, "id", "") or "")
        denied = await require_runner_binding(
            request,
            handler,
            wf.project_id,
            str(getattr(node, "execution_runner_id", "") or ""),
            stored.get(node_id, ""),
        )
        if denied is not None:
            return denied
    engine = getattr(handler, "engine", None)
    if (
        engine is not None
        and not bool(getattr(wf, "generic", False))
        and str(getattr(wf, "status", "") or "") != "archived"
        and ((not found) or workflow_runner_requirement_changed(previous, wf))
    ):
        validator = getattr(engine, "validate_workflow_runner_binding", None)
        if callable(validator):
            try:
                await gh.await_maybe(validator(wf))
            except Exception as err:
                return gh.json_response({"error": str(err)}, 400)
    return None


def workflow_runner_requirement_changed(previous: Any, wf: Any) -> bool:
    if (
        str(getattr(previous, "project_id", "") or "")
        != str(getattr(wf, "project_id", "") or "")
        or str(getattr(previous, "status", "") or "") == "archived"
        or list(getattr(previous, "tags", None) or [])
        != list(getattr(wf, "tags", None) or [])
        or getattr(previous, "preview", None) != getattr(wf, "preview", None)
        or len(getattr(previous, "nodes", None) or [])
        != len(getattr(wf, "nodes", None) or [])
    ):
        return True
    previous_nodes = getattr(previous, "nodes", None) or []
    for index, node in enumerate(getattr(wf, "nodes", None) or []):
        old = previous_nodes[index]
        if (
            getattr(old, "id", "") != getattr(node, "id", "")
            or getattr(old, "type", "") != getattr(node, "type", "")
            or getattr(old, "agent_id", "") != getattr(node, "agent_id", "")
            or getattr(old, "executor_id", "") != getattr(node, "executor_id", "")
            or getattr(old, "sop_workflow_id", "") != getattr(node, "sop_workflow_id", "")
            or _trim(getattr(old, "execution_runner_id", ""))
            != _trim(getattr(node, "execution_runner_id", ""))
        ):
            return True
    return False


def role_runner_requirement_changed(previous: Any, role: Any) -> bool:
    return (
        str(getattr(previous, "project_id", "") or "")
        != str(getattr(role, "project_id", "") or "")
        or _trim(getattr(previous, "execution_runner_id", ""))
        != _trim(getattr(role, "execution_runner_id", ""))
        or getattr(previous, "executor_id", "") != getattr(role, "executor_id", "")
        or _trim(getattr(previous, "model", "")) != _trim(getattr(role, "model", ""))
        or _trim(getattr(previous, "effort", "")) != _trim(getattr(role, "effort", ""))
    )


async def validate_role_runner_binding(
    request: Request,
    handler: Any,
    role: Any,
) -> Response | None:
    store = await _store_of(handler)
    catalog = getattr(store, "catalog", None) if store is not None else None
    previous = None
    if catalog is not None:
        lookup = getattr(catalog, "agent", None)
        if callable(lookup):
            previous = await gh.await_maybe(lookup(role.id))
    found = previous is not None
    stored = ""
    if found and str(getattr(previous, "project_id", "") or "") == str(
        getattr(role, "project_id", "") or ""
    ):
        stored = str(getattr(previous, "execution_runner_id", "") or "")
    denied = await require_runner_binding(
        request,
        handler,
        str(getattr(role, "project_id", "") or ""),
        str(getattr(role, "execution_runner_id", "") or ""),
        stored,
    )
    if denied is not None:
        return denied
    engine = getattr(handler, "engine", None)
    if engine is None or (found and not role_runner_requirement_changed(previous, role)):
        return None
    validator = getattr(engine, "validate_role_runner_binding", None)
    if callable(validator):
        try:
            await gh.await_maybe(validator(role))
        except Exception as err:
            return gh.json_response({"error": str(err)}, 400)
    return None


__all__ = [
    "require_runner_binding",
    "role_runner_requirement_changed",
    "unshared_runner_name",
    "validate_role_runner_binding",
    "validate_workflow_runner_bindings",
    "workflow_runner_requirement_changed",
]