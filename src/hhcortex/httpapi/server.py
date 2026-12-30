"""FastAPI server assembly and service-level endpoints.

The module deliberately only imports the Python standard library, Starlette /
FastAPI and sibling ``hhcortex.httpapi`` modules at import time. Other
HHCortex packages are imported lazily inside functions so a partially
migrated repository can still import this package.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import gzip
import inspect
import io
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route, WebSocketRoute

from . import auth_context as ac
from . import gin_helpers as gh
from . import platform_public_url as ppu
from . import project_access as pa
from . import studio
from . import trailing_slash_compat as tsc

REPO_ROOT = Path(__file__).resolve().parents[3]

_STANDARD_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")
_ANY_METHOD = "*"


# ---------------------------------------------------------------------------
# Route registry


@dataclasses.dataclass
class _Route:
    methods: frozenset[str]
    template: str
    regex: re.Pattern[str]
    handler: Any
    name: str
    order: int
    wildcard: bool
    static_segments: int
    param_count: int

    def matches_method(self, method: str) -> bool:
        return _ANY_METHOD in self.methods or method in self.methods

    def match_params(self, path: str) -> dict[str, str] | None:
        matched = self.regex.match(path)
        if matched is None:
            return None
        return {key: value for key, value in matched.groupdict().items()}


def _normalize_methods(method: Any) -> frozenset[str]:
    if method is None:
        return frozenset({_ANY_METHOD})
    if isinstance(method, str):
        raw_items = [method]
    elif isinstance(method, Iterable):
        raw_items = [str(item) for item in method]
    else:
        raw_items = [str(method)]
    methods: set[str] = set()
    for item in raw_items:
        for part in str(item).split(","):
            value = part.strip().upper()
            if not value:
                continue
            if value in ("ANY", "*"):
                return frozenset({_ANY_METHOD})
            methods.add(value)
    if not methods:
        return frozenset({_ANY_METHOD})
    return frozenset(methods)


def _compile_pattern(pattern: str) -> tuple[re.Pattern[str], bool, int, int]:
    if not pattern:
        pattern = "/"
    if not pattern.startswith("/"):
        pattern = "/" + pattern
    if pattern == "/":
        return re.compile(r"^/$"), False, 0, 0
    rest = pattern[1:]
    parts = ["^"]
    wildcard = False
    static_segments = 0
    param_count = 0
    segments = rest.split("/")
    for index, segment in enumerate(segments):
        if segment.startswith("*") and len(segment) > 1:
            name = segment[1:]
            if not name.isidentifier():
                name = f"param{index}"
            parts.append(f"(?P<{name}>/.*)")
            wildcard = True
            param_count += 1
            # Gin's catch-all parameter is always the final path segment.
            continue
        if segment.startswith(":") and len(segment) > 1:
            name = segment[1:]
            if not name.isidentifier():
                name = f"param{index}"
            parts.append(f"/(?P<{name}>[^/]+)")
            param_count += 1
            continue
        if segment == "":
            parts.append("/")
            continue
        parts.append("/" + re.escape(segment))
        static_segments += 1
    parts.append("$")
    return re.compile("".join(parts)), wildcard, static_segments, param_count


def _invoke_accepts_server(handler: Any) -> tuple[int, bool]:
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):
        return 2, False
    positional = [
        param
        for param in signature.parameters.values()
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(param.kind == inspect.Parameter.VAR_POSITIONAL for param in signature.parameters.values())
    return len(positional), has_varargs


async def _invoke_handler(handler: Any, request: Request, server: Server) -> Any:
    count, has_varargs = _invoke_accepts_server(handler)
    if has_varargs or count >= 2:
        result = handler(request, server)
    elif count == 1:
        result = handler(request)
    else:
        result = handler()
    return await gh.await_maybe(result)


def _coerce_handler_result(result: Any) -> Response:
    if result is None:
        return gh.respond(None)
    if isinstance(result, Response):
        return result
    if isinstance(result, (bytes, bytearray)):
        return Response(content=bytes(result), status_code=200)
    return gh.json_response(result)


# ---------------------------------------------------------------------------
# Lazy collaborator helpers


async def _call_maybe(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        method = getattr(obj, name, None)
        if callable(method):
            return await gh.await_maybe(method(*args))
    return default


def _attr(value: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if hasattr(value, name):
            return getattr(value, name)
    return default


def _to_wire_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        result = to_wire()
        if isinstance(result, dict):
            return result
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
    if isinstance(value, dict):
        return dict(value)
    return {}


def _public_projects(items: list[Any]) -> list[Any]:
    try:
        from hhcortex.domain.project import public_projects

        return list(public_projects(list(items)))
    except Exception:
        return list(items)


def _public_repositories(items: list[Any]) -> list[Any]:
    try:
        from hhcortex.domain.project import public_repositories

        return list(public_repositories(list(items)))
    except Exception:
        return list(items)


def _public_users(items: list[Any]) -> list[Any]:
    try:
        from hhcortex.domain.user import public_users

        return list(public_users(list(items)))
    except Exception:
        return list(items)


def _public_mcp_servers(items: list[Any]) -> list[Any]:
    try:
        from hhcortex.domain.mcp_masking import public_mcp_servers

        return list(public_mcp_servers(list(items)))
    except Exception:
        return list(items)


def _built_in_executors() -> list[Any]:
    try:
        from hhcortex.repo import built_in_executors

        return list(built_in_executors())
    except Exception:
        return []


def _storage_info(store: Any) -> Any:
    dialect = ""
    dialect_fn = getattr(store, "dialect", None) if store is not None else None
    if callable(dialect_fn):
        try:
            dialect = str(dialect_fn() or "")
        except Exception:
            dialect = ""
    if dialect == "" and store is not None:
        is_mysql = getattr(store, "is_mysql", None)
        if callable(is_mysql):
            try:
                dialect = "mysql" if is_mysql() else "sqlite"
            except Exception:
                dialect = ""
    if dialect == "":
        dialect = "mysql"
    try:
        from hhcortex.repo import storage_info

        return storage_info(dialect)
    except Exception:
        return {"driver": dialect, "database": True, "note": ""}


def _default_sync_config() -> Any:
    try:
        from hhcortex.domain.models import SyncConfig

        return SyncConfig()
    except Exception:
        return {}


def _default_assistant_defaults() -> Any:
    try:
        from hhcortex.domain.models import AssistantDefaults

        return AssistantDefaults()
    except Exception:
        return {}


def _gongfeng_host() -> str:
    try:
        from hhcortex.config import gongfeng_host

        return str(gongfeng_host() or "")
    except Exception:
        return ""


def _market_icons() -> dict[str, str]:
    path = REPO_ROOT / "internal" / "httpapi" / "mcp_market_catalog.json"
    global _MARKET_ICON_CACHE
    if _MARKET_ICON_CACHE is not None:
        return _MARKET_ICON_CACHE
    icons: dict[str, str] = {}
    try:
        import json

        payload = json.loads(path.read_text(encoding="utf-8"))
        for item in payload.get("items", []) if isinstance(payload, dict) else []:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "").strip()
            icon = str(item.get("iconUrl") or "").strip()
            if item_id and icon:
                icons[item_id] = icon
    except Exception:
        icons = {}
    _MARKET_ICON_CACHE = icons
    return icons


_MARKET_ICON_CACHE: dict[str, str] | None = None


def _with_market_icons(items: list[Any]) -> list[Any]:
    icons = _market_icons()
    if not icons:
        return list(items)
    out: list[Any] = []
    for item in items:
        market_id = str(getattr(item, "market_id", "") or "")
        icon = icons.get(market_id, "")
        if icon:
            if dataclasses.is_dataclass(item) and not isinstance(item, type):
                item = dataclasses.replace(item, icon_url=icon)
            else:
                item = copy.copy(item)
                item.icon_url = icon
        out.append(item)
    return out


def _visible_mcp_servers(
    items: list[Any], user_id: int, allowed_projects: set[str] | None
) -> list[Any]:
    out: list[Any] = []
    for item in items:
        scope = str(getattr(item, "scope", "") or "")
        if scope == "personal":
            owner = int(getattr(item, "owner_user_id", 0) or 0)
            if user_id <= 0 or owner != user_id:
                continue
        else:
            project = str(getattr(item, "project_id", "") or "").strip()
            if project != "" and allowed_projects is not None and project not in allowed_projects:
                continue
        out.append(item)
    return out


def _default_loop_wire(agent: Any) -> dict[str, Any]:
    loop = getattr(agent, "loop", None)
    return {
        "enabled": bool(getattr(loop, "enabled", False)),
        "maxIterations": int(getattr(loop, "max_iterations", 0) or 0),
        "exitCondition": "",
        "onExhausted": str(getattr(loop, "on_exhausted", "") or ""),
    }


def _is_built_in_template_agent(agent: Any) -> bool:
    try:
        from hhcortex.domain.constants import BaselineAlignAgentID

        baseline = BaselineAlignAgentID
    except Exception:
        baseline = "baseline-align-resolver"
    project_id = str(getattr(agent, "project_id", "") or "").strip()
    return str(getattr(agent, "id", "") or "") == baseline and project_id in ("", "platform")


def _catalog_agents(agents: list[Any], lang: str = "") -> list[dict[str, Any]]:
    localized_template_role: Any = None
    if lang == "en":
        try:
            from hhcortex.domain.workflow import localized_template_role as _localized_template_role

            localized_template_role = _localized_template_role
        except Exception:
            localized_template_role = None
    out: list[dict[str, Any]] = []
    for original in agents:
        agent = original
        if lang == "en" and localized_template_role is not None and _is_built_in_template_agent(agent):
            agent = localized_template_role(agent, lang)
        source = _to_wire_dict(agent)
        entry: dict[str, Any] = {
            "id": getattr(agent, "id", ""),
            "name": getattr(agent, "name", ""),
            "version": int(getattr(agent, "version", 0) or 0),
        }
        project_id = getattr(agent, "project_id", "")
        if project_id:
            entry["projectId"] = project_id
        if getattr(agent, "shared", False):
            entry["shared"] = True
        entry["description"] = gh.clip_run_text(str(getattr(agent, "description", "") or ""), 160)
        entry["rules"] = list(getattr(agent, "rules", None) or [])
        entry["skills"] = list(getattr(agent, "skills", None) or [])
        entry["mcpServers"] = list(getattr(agent, "mcp_servers", None) or [])
        if getattr(agent, "platform_mcp", False):
            entry["platformMcp"] = True
        if getattr(agent, "knowledge_base", False):
            entry["knowledgeBase"] = True
        executor_id = getattr(agent, "executor_id", "")
        if executor_id:
            entry["executorId"] = executor_id
        model = getattr(agent, "model", "")
        if model:
            entry["model"] = model
        effort = getattr(agent, "effort", "")
        if effort:
            entry["effort"] = effort
        entry["loop"] = _default_loop_wire(agent)
        artifact_outputs = source.get("artifactOutputs")
        if artifact_outputs:
            entry["artifactOutputs"] = artifact_outputs
        entry["verification"] = source.get("verification", [])
        entry["updatedAt"] = source.get("updatedAt", "0001-01-01T00:00:00Z")
        out.append(entry)
    return out


def _workflow_catalog_entries(
    workflows: list[Any], projects: list[Any], lang: str = ""
) -> list[dict[str, Any]]:
    project_names: dict[str, str] = {}
    for project in projects:
        project_id = str(getattr(project, "id", "") or "")
        project_names[project_id] = str(getattr(project, "name", "") or "")
    localized_template: Any = None
    try:
        from hhcortex.domain.workflow import localized_template as _localized_template

        localized_template = _localized_template
    except Exception:
        localized_template = None
    entries: list[dict[str, Any]] = []
    for workflow in workflows:
        localized = workflow
        if localized_template is not None:
            localized = localized_template(workflow, lang)
        entry = _to_wire_dict(localized)
        shared = bool(getattr(workflow, "shared", False))
        generic = bool(getattr(workflow, "generic", False))
        if shared and not generic:
            source_name = project_names.get(str(getattr(workflow, "project_id", "") or ""), "")
            if source_name:
                entry["sourceProjectName"] = source_name
        entries.append(entry)
    return entries


# ---------------------------------------------------------------------------
# Docker readiness


_DOCKER_CACHE: dict[str, Any] = {"ready": False, "until": 0.0}
_DOCKER_LOCK = threading.Lock()


def _require_container_sandbox() -> bool:
    try:
        from hhcortex.runtime import container_command

        return bool(container_command.require_container_sandbox())
    except Exception:
        return False


def _docker_ready_cached() -> bool:
    try:
        from hhcortex.runtime import container_command

        return bool(container_command.container_ready(6.0))
    except Exception:
        return False


class HandlerBase:
    """Optional base class for per-domain handler groups.

    Domain handlers remain plain classes and are not required to inherit from
    it. Explicit cross-domain collaborators are stored as attributes so tests
    can construct them directly, while the service-level :class:`Server` only
    owns entry-point assembly and service routes.
    """

    def __init__(self, server: Server, /, **dependencies: Any) -> None:
        self.server = server
        self.store = getattr(server, "store", None)
        self.engine = getattr(server, "engine", None)
        for name, value in dependencies.items():
            setattr(self, name, value)


class Server:
    """Service-level server and domain route registry.

    Domain lanes attach their handler instances as attributes (or inside
    ``server.handlers``) and register routes through :meth:`add_route` or the
    ``get``/``post``/``put``/``delete``/``patch``/``any`` helpers.
    """

    def __init__(
        self,
        store: Any = None,
        engine: Any = None,
        sync: Any = None,
        basic_user: str = "",
        basic_pass: str = "",
        *,
        schedule: Any = None,
        auth_client: Any = None,
        notifications: Any = None,
        static_root: Path | str | None = None,
        env_public_url: str | Callable[[], str] | None = None,
        docker_ready: Any = None,
        bind_script_path: Path | str | None = None,
        openapi_path: Path | str | None = None,
        release_version: str | None = None,
        register_service_routes: bool = True,
        **extra: Any,
    ) -> None:
        self.store = store
        self.engine = engine
        self.sync = sync
        self.schedule = schedule
        self.auth_client = auth_client
        self.notifications = notifications
        self.basic_user = str(basic_user or "")
        self.basic_pass = str(basic_pass or "")
        self.static_root = static_root
        self.env_public_url = env_public_url
        self.docker_ready = docker_ready
        self.bind_script_path = bind_script_path
        self.openapi_path = openapi_path
        self.release_version = release_version
        self.handlers: dict[str, Any] = {}
        self._routes: list[_Route] = []
        self._route_order = 0
        self._apps: list[FastAPI] = []
        self._extras: dict[str, Any] = {}
        for key, value in extra.items():
            setattr(self, key, value)
        if register_service_routes:
            self._register_service_routes()

    @property
    def repo(self) -> Any:
        return self.store

    @repo.setter
    def repo(self, value: Any) -> None:
        self.store = value

    # -- route registration -------------------------------------------------

    def add_route(
        self,
        method: Any,
        path: str,
        handler: Any,
        *,
        name: str | None = None,
    ) -> Any:
        methods = _normalize_methods(method)
        regex, wildcard, static_segments, param_count = _compile_pattern(path)
        template = path if path.startswith("/") else "/" + path
        self._route_order += 1
        route_name = name or f"{'-'.join(sorted(methods))}:{template}"
        route = _Route(
            methods=methods,
            template=template,
            regex=regex,
            handler=handler,
            name=route_name,
            order=self._route_order,
            wildcard=wildcard,
            static_segments=static_segments,
            param_count=param_count,
        )
        self._routes.append(route)
        return handler

    def _method_decorator(self, method: str, path: str, handler: Any = None, *, name: str | None = None) -> Any:
        if handler is not None:
            return self.add_route(method, path, handler, name=name)

        def _decorator(func: Any) -> Any:
            self.add_route(method, path, func, name=name)
            return func

        return _decorator

    def get(self, path: str, handler: Any = None, *, name: str | None = None) -> Any:
        return self._method_decorator("GET", path, handler, name=name)

    def post(self, path: str, handler: Any = None, *, name: str | None = None) -> Any:
        return self._method_decorator("POST", path, handler, name=name)

    def put(self, path: str, handler: Any = None, *, name: str | None = None) -> Any:
        return self._method_decorator("PUT", path, handler, name=name)

    def delete(self, path: str, handler: Any = None, *, name: str | None = None) -> Any:
        return self._method_decorator("DELETE", path, handler, name=name)

    def patch(self, path: str, handler: Any = None, *, name: str | None = None) -> Any:
        return self._method_decorator("PATCH", path, handler, name=name)

    def any(self, path: str, handler: Any = None, *, name: str | None = None) -> Any:
        return self._method_decorator("ANY", path, handler, name=name)

    def _match_route(self, method: str, path: str) -> _Route | None:
        upper = str(method or "").upper()
        candidates: list[tuple[tuple[int, int, int, int, int, int], _Route]] = []
        for route in self._routes:
            if not route.matches_method(upper):
                continue
            if route.regex.match(path) is None:
                continue
            exact_method = 1 if upper in route.methods else 0
            key = (
                exact_method,
                0 if route.wildcard else 1,
                route.static_segments,
                -route.param_count,
                -len(route.template),
                route.order,
            )
            candidates.append((key, route))
        if not candidates:
            return None
        return max(candidates, key=lambda item: item[0])[1]

    def match_route_path(self, method: str, path: str) -> tuple[str, dict[str, str]] | None:
        route = self._match_route(method, path)
        if route is None:
            return None
        params = route.match_params(path) or {}
        return route.template, params

    def _path_matches_any_method(self, path: str) -> bool:
        return any(route.regex.match(path) is not None for route in self._routes)

    def _register_service_routes(self) -> None:
        self.get("/api/health", self.health, name="health_get")
        self.get("/runners/health", self.health, name="runner_health_get")
        self.get("/api/capabilities", self.capabilities, name="capabilities_get")
        self.get("/api/openapi.yaml", self.openapi, name="openapi_get")
        self.get("/api/bootstrap", self.bootstrap, name="bootstrap_get")
        self.get("/api/observability/spec", self.observability_spec, name="observability_spec_get")
        self.post("/api/otel/*path", self.otel, name="otel_post")
        self.get("/api/platform/public-url", self.public_url, name="public_url_get")
        self.put("/api/platform/public-url", self.public_url, name="public_url_put")
        self.delete("/api/platform/public-url", self.public_url, name="public_url_delete")
        self.get("/api/platform/release", self.platform_release, name="platform_release_get")
        self.get("/runners/install.sh", self.bind_cli_script, name="runner_install_script")
        self.get("/deploy/bind-cli.sh", self.bind_cli_script, name="deploy_bind_cli_script")
        self.post("/internal/workspace-checkpoint", self.workspace_checkpoint, name="workspace_checkpoint_post")

    # -- service endpoints --------------------------------------------------

    async def health(self, request: Request) -> Response:
        if gh.query(request, "ready") == "1":
            return await self.ready(request)
        return gh.json_response({"pid": os.getpid(), "role": "api", "status": "ok"})

    async def ready(self, request: Request) -> Response:
        cache_headers = {"cache-control": "no-store"}
        engine = self.engine
        if engine is not None and bool(getattr(engine, "draining", False)):
            return gh.json_response({"status": "draining"}, 503, cache_headers)
        ready = False
        store = self.store
        if store is not None:
            ping = getattr(store, "ping", None)
            if callable(ping):
                try:
                    await asyncio.wait_for(gh.await_maybe(ping()), timeout=2.0)
                    ready = True
                except Exception:
                    ready = False
        if not ready:
            return gh.json_response({"status": "unavailable"}, 503, cache_headers)
        if _require_container_sandbox():
            backend_ready = False
            try:
                backend_ready = bool(await asyncio.wait_for(
                    gh.await_maybe(_docker_ready_cached()), timeout=8.0
                ))
            except Exception:
                backend_ready = False
            if not backend_ready:
                return gh.json_response(
                    {"status": "unavailable", "reason": "container"}, 503, cache_headers
                )
        return gh.json_response({"status": "ready"}, 200, cache_headers)

    async def capabilities(self, request: Request) -> Response:
        operations: list[Any] = []
        try:
            from hhcortex.application import public_operations

            for op in public_operations():
                wire = getattr(op, "to_wire", None)
                operations.append(wire() if callable(wire) else op)
        except Exception:
            operations = []
        return gh.json_response(
            {
                "mcp": {
                    "stdioCommand": "agentflow-mcp",
                    "streamableHttp": "/mcp",
                },
                "operations": operations,
            }
        )

    def _openapi_candidate(self) -> Path:
        if self.openapi_path is not None:
            return Path(self.openapi_path)
        configured = os.environ.get("HHCORTEX_OPENAPI_PATH", "").strip()
        if configured:
            return Path(configured)
        return REPO_ROOT / "docs" / "api" / "openapi.yaml"

    async def openapi(self, request: Request) -> Response:
        try:
            body = self._openapi_candidate().read_bytes()
        except OSError:
            body = b""
        return Response(
            content=body,
            status_code=200,
            headers={
                "content-type": "application/yaml; charset=utf-8",
                "cache-control": "public, max-age=300",
            },
        )

    async def observability_spec(self, request: Request) -> Response:
        try:
            from hhcortex.runtime.protocol import observability_spec

            spec = observability_spec()
            wire = getattr(spec, "to_wire", None)
            return gh.json_response(wire() if callable(wire) else spec)
        except Exception as exc:
            return gh.respond(exc)

    async def otel(self, request: Request) -> Response:
        path = str((request.path_params or {}).get("path") or "")
        if not path.rstrip("/").endswith("/v1/traces"):
            return gh.not_found_text()
        if not gh.is_loopback_addr(gh.scope_client_addr(request.scope)):
            return gh.json_response({"error": "otel collector is loopback-only"}, 403)

        try:
            raw_body = await request.body()
        except Exception:
            return gh.json_response({"error": "read otlp body"}, 400)

        encoding = (request.headers.get("content-encoding", "") or "").strip().lower()
        if encoding == "gzip":
            stream = gzip.GzipFile(fileobj=io.BytesIO(raw_body))
            try:
                first = stream.read(1)
            except Exception:
                return gh.json_response({"error": "invalid gzip body"}, 400)
            chunks: list[bytes] = [first] if first else []
            remaining = (16 << 20) - len(first)
            try:
                while remaining > 0:
                    chunk = stream.read(min(65536, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
            except Exception:
                return gh.json_response({"error": "read otlp body"}, 400)
            raw = b"".join(chunks)
        else:
            raw = raw_body[: 16 << 20]

        events: list[Any] = []
        try:
            from hhcortex.observability import parse_otlp_traces

            events = parse_otlp_traces(raw)
        except Exception:
            events = []

        engine = self.engine
        if engine is not None:
            ingest = getattr(engine, "ingest_otlp_traces", None) or getattr(engine, "IngestOTLPTraces", None)
            if callable(ingest):
                try:
                    await gh.await_maybe(ingest(events))
                except Exception as exc:
                    return gh.respond(exc)
        return gh.json_response({})

    async def workspace_checkpoint(self, request: Request) -> Response:
        """Workspace checkpoint registration endpoint."""
        token = request.headers.get("X-Agentflow-Control-Token", "")
        engine = self.engine
        method = None
        if engine is not None:
            for name in ("handle_workspace_checkpoint", "HandleWorkspaceCheckpoint"):
                candidate = getattr(engine, name, None)
                if callable(candidate):
                    method = candidate
                    break
        if method is None:
            return Response(content=b"engine does not support workspace checkpoints\n", status_code=500, headers={"content-type": "text/plain; charset=utf-8"})
        raw = await request.body()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return Response(content=b"invalid request\n", status_code=400, headers={"content-type": "text/plain; charset=utf-8"})
        try:
            from hhcortex.domain import models

            ws_request = models.RunnerWorkspaceRequest.from_wire(payload)
        except Exception:
            ws_request = payload
        try:
            result = await gh.await_maybe(method(ws_request, token))
        except Exception as exc:
            return gh.respond(exc)
        status = 200
        body: Any = result
        if isinstance(result, tuple) and len(result) == 2:
            status, body = int(result[0]), result[1]
        if status == 200:
            if hasattr(body, "to_wire"):
                body = body.to_wire()
            elif hasattr(body, "to_dict"):
                body = body.to_dict()
            if isinstance(body, (dict, list)):
                return Response(content=(json.dumps(body, separators=(",", ":")) + "\n").encode("utf-8"), status_code=200, headers={"content-type": "application/json"})
            if isinstance(body, str):
                return Response(content=body.encode("utf-8"), status_code=200, headers={"content-type": "application/json"})
            return Response(content=b"", status_code=200)
        message = body if isinstance(body, str) else str(body or "")
        if message:
            return Response(content=(message if message.endswith("\n") else message + "\n").encode("utf-8"), status_code=status, headers={"content-type": "text/plain; charset=utf-8"})
        return Response(content=b"", status_code=status)

    async def public_url(self, request: Request) -> Response:
        return await ppu.public_url(request, self, self.store)

    def _release_current_version(self) -> str:
        if self.release_version is not None:
            return str(self.release_version)
        return studio.studio_release_version()

    async def platform_release(self, request: Request) -> Response:
        headers = {"cache-control": "no-store"}
        current = self._release_current_version()
        if (
            current == ""
            or os.environ.get("HHCORTEX_RELEASE_CHECK") == "0"
            or os.environ.get("HHCORTEX_OFFLINE") == "1"
            or not await ac.is_platform_admin(request, self)
        ):
            return gh.json_response({}, 200, headers)
        checker = getattr(self, "release_checker", None)
        if callable(checker):
            try:
                payload = await gh.await_maybe(checker(current))
            except Exception:
                payload = {}
            return gh.json_response(payload if isinstance(payload, dict) else {}, 200, headers)
        from . import platform_release as platform_release_module

        latest, checking = await platform_release_module.platformReleases.latest()
        if platform_release_module.platform_release_is_newer(current, latest.version):
            return gh.json_response(latest.to_wire(), 200, headers)
        if checking:
            return gh.json_response({"checking": True}, 200, headers)
        return gh.json_response({}, 200, headers)

    def _bind_script_candidate(self) -> Path:
        if self.bind_script_path is not None:
            return Path(self.bind_script_path)
        configured = os.environ.get("HHCORTEX_BIND_CLI_SCRIPT_PATH", "").strip()
        if configured:
            return Path(configured)
        return REPO_ROOT / "deploy" / "bind-cli.sh"

    async def bind_cli_script(self, request: Request) -> Response:
        try:
            body = self._bind_script_candidate().read_bytes()
        except OSError:
            body = b""
        if not body:
            return gh.empty_response(404)
        return Response(
            content=body,
            status_code=200,
            headers={
                "content-type": "text/x-shellscript; charset=utf-8",
                "cache-control": "no-store",
            },
        )

    async def _visible_schedule_jobs(self, request: Request, jobs: list[Any]) -> list[Any]:
        if not jobs:
            return []
        schedule = getattr(self, "schedule", None)
        for method_name in ("visible_schedule_jobs", "visibleScheduleJobs"):
            method = getattr(schedule, method_name, None)
            if callable(method):
                count, has_varargs = _invoke_accepts_server(method)
                if has_varargs or count >= 3:
                    result = await gh.await_maybe(method(request, self, list(jobs)))
                elif count == 2:
                    result = await gh.await_maybe(method(request, list(jobs)))
                else:
                    result = await gh.await_maybe(method())
                if result is not None:
                    return list(result)
                break
        hook = getattr(self, "schedule_jobs_visibility", None)
        if callable(hook):
            result = await gh.await_maybe(hook(request, self, list(jobs)))
            if result is not None:
                return list(result)
        store = self.store
        auth_needed = ac.auth_required()
        user = await ac.request_user(request, True, self)
        user_id = int(getattr(user, "id", 0) or 0) if user is not None else 0
        is_admin = False
        if user is not None:
            is_admin = await ac.is_platform_admin(request, self)

        async def project_allowed(project_id: str) -> bool:
            if user is None:
                return not auth_needed
            project = await _call_maybe(
                getattr(store, "projects", None) if store is not None else None,
                ("project", "Project"),
                project_id,
                default=None,
            )
            if project is None:
                return is_admin
            if is_admin:
                return True
            owner_id = int(getattr(project, "owner_id", 0) or 0)
            if owner_id == user_id:
                return True
            for member in getattr(project, "members", None) or []:
                if int(getattr(member, "user_id", 0) or 0) == user_id:
                    return True
            return False

        out: list[Any] = []
        for job in jobs:
            project_id = str(getattr(job, "project_id", "") or "")
            allowed = await project_allowed(project_id)
            if not allowed and user is not None and not is_admin:
                store_project = await _call_maybe(
                    getattr(store, "projects", None) if store is not None else None,
                    ("project", "Project"),
                    project_id,
                    default=None,
                )
                if store_project is None:
                    owner_user_id = int(getattr(job, "owner_user_id", 0) or 0)
                    allowed = owner_user_id != 0 and owner_user_id == user_id
            if allowed:
                out.append(job)
        return out

    async def bootstrap(self, request: Request) -> Response:
        store = self.store
        catalog = getattr(store, "catalog", None) if store is not None else None
        projects_repo = getattr(store, "projects", None) if store is not None else None
        users_repo = getattr(store, "users", None) if store is not None else None
        domains_repo = getattr(store, "business_domains", None) if store is not None else None

        async def _load_default(obj: Any, names: tuple[str, ...], default: Any) -> Any:
            result = await _call_maybe(obj, names, default=None)
            return default if result is None else result

        (
            projects,
            repositories,
            agents,
            rules,
            skills,
            mcp_servers,
            sandboxes,
            workflows,
            sync_config,
            schedule_jobs,
            users,
        ) = await asyncio.gather(
            _load_default(projects_repo, ("projects", "Projects"), []),
            _load_default(catalog, ("repositories", "Repositories"), []),
            _load_default(catalog, ("agents", "Agents"), []),
            _load_default(catalog, ("rules", "Rules"), []),
            _load_default(catalog, ("skills", "Skills"), []),
            _load_default(catalog, ("mcp_servers", "MCPServers"), []),
            _load_default(catalog, ("sandboxes", "Sandboxes"), []),
            _load_default(catalog, ("workflows", "Workflows"), []),
            _call_maybe(catalog, ("sync_config", "SyncConfig"), default=_default_sync_config()),
            _load_default(catalog, ("schedule_jobs", "ScheduleJobs"), []),
            _load_default(users_repo, ("users", "Users"), []),
        )
        business_domains = await _call_maybe(
            domains_repo, ("business_domains", "BusinessDomains"), default=[]
        )
        if business_domains is None:
            business_domains = []
        executors = _built_in_executors()

        current_user_id = 0
        current = await ac.request_user(request, True, self)
        if current is not None:
            current_user_id = int(getattr(current, "id", 0) or 0)

        assistant_defaults: Any = _default_assistant_defaults()
        for user in users:
            if int(getattr(user, "id", 0) or 0) == current_user_id:
                defaults = getattr(user, "assistant_defaults", None)
                if defaults is not None:
                    assistant_defaults = defaults
                break

        catalog_projects = list(projects)
        visible_projects = await pa.filter_visible_projects(request, self, list(projects))
        allowed_projects, restricted = await pa.visible_project_id_set(request, self)
        visible_repositories = list(repositories)
        visible_workflows = list(workflows)
        if restricted:
            allowed = set(allowed_projects or set())
            visible_repositories = [
                repository
                for repository in repositories
                if str(getattr(repository, "project_id", "") or "") == ""
                or str(getattr(repository, "project_id", "") or "") in allowed
            ]
            allowed_map = {project_id: True for project_id in allowed}
            visible_workflows = [
                workflow
                for workflow in workflows
                if pa.workflow_visible(workflow, allowed_map, True)
            ]

        mcp_servers = _public_mcp_servers(
            _with_market_icons(_visible_mcp_servers(list(mcp_servers), current_user_id, allowed_projects))
        )
        visible_schedule_jobs = await self._visible_schedule_jobs(request, list(schedule_jobs))

        shared_models = await _call_maybe(
            users_repo, ("shared_code_buddy_models", "SharedCodeBuddyModels"), default=None
        )
        if shared_models is not None:
            shared_models = list(shared_models)
        sponsored_model = ""
        if shared_models:
            sponsored_model = str(shared_models[0])

        lang = ""
        try:
            from hhcortex.httpapi.language import request_language

            lang = request_language(request)
        except Exception:
            lang = ""

        backend_ready = False
        ready_override = self.docker_ready
        if ready_override is not None:
            value = ready_override() if callable(ready_override) else ready_override
            backend_ready = bool(await gh.await_maybe(value))
        else:
            backend_ready = _docker_ready_cached()
        backend = "docker"
        try:
            from hhcortex.runtime import container_command

            backend = container_command.container_backend()
        except Exception:
            backend = "unknown"
        docker = bool(backend_ready and backend == "docker")
        kubernetes = bool(backend_ready and backend == "kubernetes")

        defaults_wire = _to_wire_dict(assistant_defaults)
        payload = {
            "agents": _catalog_agents(list(agents), lang),
            "assistantDefaults": defaults_wire,
            "businessDomains": business_domains,
            "capabilities": {"docker": docker, "kubernetes": kubernetes},
            "executors": executors,
            "gongfengHost": _gongfeng_host(),
            "mcpServers": mcp_servers,
            "projects": _public_projects(visible_projects),
            "repositories": _public_repositories(visible_repositories),
            "rules": rules,
            "sandboxes": sandboxes,
            "scheduleJobs": visible_schedule_jobs,
            "schedulerEnabled": ac.scheduler_enabled(),
            "skills": skills,
            "sponsoredModel": sponsored_model,
            "sponsoredModels": shared_models,
            "storage": _storage_info(store),
            "syncConfig": sync_config,
            "users": _public_users(list(users)),
            "workflows": _workflow_catalog_entries(visible_workflows, catalog_projects, lang),
        }
        return gh.json_response(payload)


def new_server(
    store: Any = None,
    engine: Any = None,
    sync: Any = None,
    basic_user: str = "",
    basic_pass: str = "",
    *,
    schedule: Any = None,
    auth_client: Any = None,
    notifications: Any = None,
    static_root: Path | str | None = None,
    env_public_url: str | Callable[[], str] | None = None,
    docker_ready: Any = None,
    bind_script_path: Path | str | None = None,
    openapi_path: Path | str | None = None,
    release_version: str | None = None,
    **extra: Any,
) -> Server:
    """Build a Server with the service-level routes already registered."""
    server = Server(
        store,
        engine,
        sync,
        basic_user,
        basic_pass,
        schedule=schedule,
        auth_client=auth_client,
        notifications=notifications,
        static_root=static_root,
        env_public_url=env_public_url,
        docker_ready=docker_ready,
        bind_script_path=bind_script_path,
        openapi_path=openapi_path,
        release_version=release_version,
        register_service_routes=False,
        **extra,
    )
    server._register_service_routes()
    return server


# ---------------------------------------------------------------------------
# ASGI dispatch and app factory


async def _http_exception_response(request: Request, server: Server, exc: StarletteHTTPException) -> Response:
    compat = await tsc.master_trailing_slash_compat(request, server)
    if compat is not None:
        return compat
    if exc.status_code == 405:
        # Gin's NoMethod handler writes only the JSON body; no Allow header.
        return gh.json_response({"error": "method not allowed"}, 405)
    if exc.status_code == 404:
        try:
            return await gh.await_maybe(studio.serve_studio_file(request, getattr(server, "static_root", None)))
        except Exception:
            return gh.not_found_text()
    detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    return gh.json_response({"error": detail}, exc.status_code)


async def _dispatch(request: Request, server: Server) -> Response:
    method = request.method.upper()
    path = request.url.path
    route = server._match_route(method, path)
    if route is not None:
        params = route.match_params(path) or {}
        request.scope["path_params"] = params
        try:
            request.state.path_params = params
        except Exception:
            pass
        try:
            result = await _invoke_handler(route.handler, request, server)
        except StarletteHTTPException as exc:
            return await _http_exception_response(request, server, exc)
        except Exception as exc:
            # gh.respond turns unexpected exceptions into a JSON body without
            # logging them; emit the traceback so operators can see the cause in
            # the platform container log.
            logging.getLogger("hhcortex.httpapi").exception(
                "unhandled error on %s %s", request.method, request.url.path
            )
            return gh.respond(exc)
        return _coerce_handler_result(result)

    if server._path_matches_any_method(path):
        compat = await tsc.master_trailing_slash_compat(request, server)
        if compat is not None:
            return compat
        return gh.json_response({"error": "method not allowed"}, 405)

    compat = await tsc.master_trailing_slash_compat(request, server)
    if compat is not None:
        return compat
    try:
        return await gh.await_maybe(studio.serve_studio_file(request, getattr(server, "static_root", None)))
    except Exception:
        return gh.not_found_text()


def create_app(server: Server | None = None) -> FastAPI:
    """Create a FastAPI application wired to ``server``.

    Routes are dispatched through the server's live registry, so handlers can
    be added after the app has been created.
    """
    if server is None:
        server = new_server()

    app = FastAPI(
        title="HHCortex API",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.state.server = server

    async def _dispatch_endpoint(request: Request) -> Response:
        return await _dispatch(request, server)

    from .runner_ws import runner_control_websocket_endpoint

    app.router.routes.append(
        WebSocketRoute(
            "/runners/connect",
            endpoint=runner_control_websocket_endpoint(server),
            name="runner_control_connect_ws",
        )
    )
    app.router.routes.append(
        Route(
            "/{path:path}",
            endpoint=_dispatch_endpoint,
            methods=list(_STANDARD_METHODS),
            include_in_schema=False,
        )
    )

    # Starlette's add_middleware inserts at index 0, so register in reverse of
    # the desired outer-to-inner middleware order.
    app.add_middleware(pa.AssetWriteGuardMiddleware, server=server)
    app.add_middleware(pa.RunWriteGuardMiddleware, server=server)
    if server.basic_user and server.basic_pass:
        app.add_middleware(
            ac.BasicAuthMiddleware,
            server=server,
            user=server.basic_user,
            password=server.basic_pass,
        )
    app.add_middleware(ac.UserAccessAuthMiddleware, server=server)
    from .language import RequestLanguageMiddleware

    app.add_middleware(RequestLanguageMiddleware, server=server)
    app.add_middleware(gh.GzipMiddleware, server=server)
    app.add_middleware(gh.CorsMiddleware, server=server)
    app.add_middleware(gh.SecurityHeadersMiddleware, server=server)
    app.add_middleware(gh.LoggingMiddleware, server=server)

    async def _on_http_error(request: Request, exc: gh.HTTPError) -> Response:
        return gh.respond(exc)

    async def _on_starlette_http(request: Request, exc: StarletteHTTPException) -> Response:
        return await _http_exception_response(request, server, exc)

    async def _on_any_error(request: Request, exc: Exception) -> Response:
        return gh.respond(exc)

    app.add_exception_handler(StarletteHTTPException, _on_starlette_http)
    app.add_exception_handler(gh.HTTPError, _on_http_error)
    app.add_exception_handler(Exception, _on_any_error)
    try:
        from hhcortex.apperr import AppError as _AppError

        async def _on_app_error(request: Request, exc: Exception) -> Response:
            return gh.respond(exc)

        app.add_exception_handler(_AppError, _on_app_error)
    except Exception:
        pass

    server._apps.append(app)
    return app


__all__ = ["HandlerBase", "Server", "create_app", "new_server"]
