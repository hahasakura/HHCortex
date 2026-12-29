"""MCP server connection probe endpoint."""

from __future__ import annotations

import json
import ssl
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from . import mcp

MCP_PROBE_TIMEOUT = 8.0


def _walk_chain(err: BaseException) -> list[BaseException]:
    seen: set[int] = set()
    out: list[BaseException] = []
    queue: list[BaseException] = [err]
    while queue:
        current = queue.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        out.append(current)
        cause = getattr(current, "__cause__", None)
        context = getattr(current, "__context__", None)
        if cause is not None:
            queue.append(cause)
        if context is not None:
            queue.append(context)
    return out


def _parse_url(raw: str) -> Any:
    try:
        return urlsplit(raw.strip())
    except ValueError:
        return None


def _url_valid(raw: str) -> bool:
    parsed = _parse_url(raw)
    if parsed is None:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    try:
        hostname = parsed.hostname
    except ValueError:
        return False
    if not hostname:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    try:
        _ = parsed.port
    except ValueError:
        return False
    return True


def mcp_probe_endpoint(raw: str) -> str:
    parsed = _parse_url(raw or "")
    if parsed is None or not parsed.netloc:
        return ""
    host = parsed.netloc.rsplit("@", 1)[-1]
    if host == "":
        return ""
    path = (parsed.path or "").rstrip("/")
    scheme = parsed.scheme or ""
    if scheme != "":
        return f"{scheme}://{host}{path}"
    return f"//{host}{path}"


def _is_timeout(err: BaseException, chain: list[BaseException]) -> bool:
    for item in chain:
        if isinstance(item, (TimeoutError,)):
            return True
        name = type(item).__name__
        if "Timeout" in name:
            return True
        if getattr(item, "timeout", False) is True:
            return True
    return False


def mcp_probe_bad_response(err: BaseException, chain: list[BaseException]) -> bool:
    for item in chain:
        name = type(item).__name__
        if name in ("NotToolListError", "DecodeError", "JSONDecodeError", "_JSONShapeError", "ValueError"):
            if name == "ValueError" and not isinstance(item, json.JSONDecodeError):
                continue
            return True
        if name == "NotToolListError":
            return True
    try:
        from hhcortex.mcpclient import errors as mc_errors

        for item in chain:
            if isinstance(item, (mc_errors.NotToolListError, mc_errors.DecodeError)):
                return True
    except Exception:
        pass
    return "no data in SSE stream" in str(err)


def mcp_probe_connection_reason(err: BaseException, chain: list[BaseException]) -> str:
    try:
        from hhcortex.mcpclient import errors as mc_errors
    except Exception:
        mc_errors = None  # type: ignore[assignment]
    for item in chain:
        if mc_errors is not None and isinstance(item, (mc_errors.CrossOriginRedirectError,)):
            return "redirect"
        if type(item).__name__ == "CrossOriginRedirectError":
            return "redirect"
        if type(item).__name__ in ("AddressResolveError", "gaierror", "socket.gaierror"):
            return "dns"
        if isinstance(item, ConnectionRefusedError):
            return "refused"
        if type(item).__name__ == "ConnectionRefusedError":
            return "refused"
        if isinstance(item, (ssl.SSLError, ssl.CertificateError)):
            return "tls"
        if type(item).__name__ in (
            "CertificateVerificationError",
            "RecordHeaderError",
            "UnknownAuthorityError",
            "HostnameError",
            "CertificateInvalidError",
            "SSLCertVerificationError",
        ):
            return "tls"
        if isinstance(item, ConnectionResetError):
            return "reset"
        if type(item).__name__ == "ConnectionResetError":
            return "reset"
    return ""


def mcp_probe_failure(err: BaseException) -> dict[str, Any]:
    chain = _walk_chain(err)
    stage = "tools/list"
    try:
        from hhcortex.mcpclient import errors as mc_errors

        for item in chain:
            if isinstance(item, mc_errors.InitError):
                stage = "initialize"
                break
    except Exception:
        if any(type(item).__name__ == "InitError" for item in chain):
            stage = "initialize"

    try:
        from hhcortex.mcpclient import errors as mc_errors
    except Exception:
        mc_errors = None  # type: ignore[assignment]

    for item in chain:
        if (mc_errors is not None and isinstance(item, mc_errors.AddressNotAllowedError)) or (
            type(item).__name__ == "AddressNotAllowedError"
        ):
            return {"code": "egress", "stage": stage}
    for item in chain:
        if (
            (mc_errors is not None and isinstance(item, mc_errors.HTTPError))
            or hasattr(item, "status_code")
        ) and isinstance(item, Exception) and hasattr(item, "status_code"):
            return {"code": "http", "stage": stage, "httpStatus": int(getattr(item, "status_code", 0) or 0)}
    for item in chain:
        if (mc_errors is not None and isinstance(item, mc_errors.RPCError)) or type(item).__name__ == "RPCError":
            return {"code": "protocol", "stage": stage, "rpcCode": int(getattr(item, "code", 0) or 0)}
    if _is_timeout(err, chain):
        return {"code": "timeout", "stage": stage}
    if mcp_probe_bad_response(err, chain):
        return {"code": "response", "stage": stage}
    out: dict[str, Any] = {"code": "connection", "stage": stage}
    reason = mcp_probe_connection_reason(err, chain)
    if reason:
        out["reason"] = reason
    return out


def bind_assistant_mcp(store: Any, server_def: Any, user: Any) -> Any:
    """Bind GitHub and credential headers and resolve secrets for assistant MCP."""
    from hhcortex.domain.models import AgentAssetBundle

    try:
        from hhcortex.runtime.github_mcp import bind_github_mcp_headers
        from hhcortex.runtime.materialize import resolve_mcp_headers
        from hhcortex.runtime.mcp_credentials import bind_credential_mcp_headers
        from hhcortex.runtime.run_credentials_extra import extra_run_credentials
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc

    bundle = AgentAssetBundle(mcp_servers=[server_def])
    github_token = ""
    if store is not None:
        users = getattr(store, "users", None)
        if users is not None:
            credential = None
            getter = getattr(users, "git_http_credential_for_host", None)
            if callable(getter):
                credential = getter(int(getattr(user, "id", 0) or 0), "github.com")
                if hasattr(credential, "__await__"):
                    raise RuntimeError("sync credential lookup required")
            if credential is not None:
                github_token = str(getattr(credential, "token", "") or "")
    bundle, github_err = bind_github_mcp_headers(bundle, github_token, True)
    if github_err is not None:
        raise github_err
    user_id = int(getattr(user, "id", 0) or 0)
    bundle, _dropped, cred_err = bind_credential_mcp_headers(bundle, extra_run_credentials(user_id), True)
    if cred_err is not None:
        raise cred_err
    servers = list(getattr(bundle, "mcp_servers", None) or [])
    if not servers:
        raise RuntimeError(f"MCP {getattr(server_def, 'name', '')} 未绑定任何凭证")
    bound = servers[0]
    headers = resolve_mcp_headers(bound)
    bound.headers = headers
    return bound


async def bind_assistant_mcp_async(store: Any, server_def: Any, user: Any) -> Any:
    from hhcortex.domain.models import AgentAssetBundle

    try:
        from hhcortex.runtime.github_mcp import bind_github_mcp_headers
        from hhcortex.runtime.materialize import resolve_mcp_headers
        from hhcortex.runtime.mcp_credentials import bind_credential_mcp_headers
        from hhcortex.runtime.run_credentials_extra import extra_run_credentials
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc

    bundle = AgentAssetBundle(mcp_servers=[server_def])
    github_token = ""
    user_id = int(getattr(user, "id", 0) or 0)
    if store is not None:
        users = getattr(store, "users", None)
        getter = getattr(users, "git_http_credential_for_host", None) if users is not None else None
        if callable(getter):
            credential = await gh.await_maybe(getter(user_id, "github.com"))
            if credential is not None:
                github_token = str(getattr(credential, "token", "") or "")
    bundle, github_err = bind_github_mcp_headers(bundle, github_token, True)
    if github_err is not None:
        raise github_err
    bundle, _dropped, cred_err = bind_credential_mcp_headers(bundle, extra_run_credentials(user_id), True)
    if cred_err is not None:
        raise cred_err
    servers = list(getattr(bundle, "mcp_servers", None) or [])
    if not servers:
        raise RuntimeError(f"MCP {getattr(server_def, 'name', '')} 未绑定任何凭证")
    bound = servers[0]
    headers = resolve_mcp_headers(bound)
    bound.headers = headers
    return bound


async def probe_mcp_server(request: Request, server: Any) -> Response:
    actor = await ac.request_user(request, True, server)
    if actor is None or int(getattr(actor, "id", 0) or 0) <= 0:
        return gh.json_response({"error": "请先登录后测试 MCP"}, 401)
    store = mcp._store_of(server)
    catalog = getattr(store, "catalog", None) if store is not None else None
    server_id = str((request.path_params or {}).get("id") or "").strip()
    server_def = await gh.await_maybe(catalog.mcp_server(server_id)) if catalog is not None else None
    if server_def is None:
        return gh.json_response({"error": "MCP 不存在"}, 404)
    handler = mcp.ensure_handler(server)
    denied = await handler.allow_mcp_server_write(request, server, server_def)
    if denied is not None:
        return denied
    if str(getattr(server_def, "transport", "") or "").strip().lower() != "http":
        return gh.json_response({"code": "transport"})
    if not _url_valid(str(getattr(server_def, "url", "") or "")):
        return gh.json_response({"code": "url"})
    users = getattr(store, "users", None) if store is not None else None
    user_obj = None
    if users is not None:
        getter = getattr(users, "user", None)
        if callable(getter):
            user_obj = await gh.await_maybe(getter(int(getattr(actor, "id", 0) or 0)))
    if user_obj is None or ac._user_disabled(user_obj):
        return gh.json_response({"error": "请先登录后测试 MCP"}, 401)
    try:
        bound = await bind_assistant_mcp_async(store, server_def, user_obj)
    except Exception:
        return gh.json_response({"code": "credential"})
    endpoint = mcp_probe_endpoint(str(getattr(bound, "url", "") or ""))
    try:
        from hhcortex.mcpclient import new_client

        client = new_client(str(getattr(bound, "url", "") or ""), getattr(bound, "headers", None) or {})
        try:
            client = client.with_timeout(MCP_PROBE_TIMEOUT)
        except Exception:
            pass
        tools = await client.verify_tools_context(MCP_PROBE_TIMEOUT)
    except Exception as exc:
        out = mcp_probe_failure(exc)
        out["endpoint"] = endpoint
        return gh.json_response({key: out[key] for key in sorted(out)})
    count = len(list(tools or []))
    ok = {"code": "ok", "toolCount": count, "endpoint": endpoint}
    return gh.json_response({key: ok[key] for key in sorted(ok)})


def register_routes(server: Any) -> mcp.MCPHandlers:
    handler = mcp.ensure_handler(server)
    if not hasattr(mcp.MCPHandlers, "probe_mcp_server"):
        async def _probe_mcp_server(self: Any, request: Request, srv: Any) -> Response:
            return await probe_mcp_server(request, srv)

        mcp.MCPHandlers.probe_mcp_server = _probe_mcp_server
    server.post("/api/mcp-servers/:id/probe", handler.probe_mcp_server)
    return handler


__all__ = [
    "bind_assistant_mcp",
    "bind_assistant_mcp_async",
    "mcp_probe_bad_response",
    "mcp_probe_connection_reason",
    "mcp_probe_endpoint",
    "mcp_probe_failure",
    "probe_mcp_server",
    "register_routes",
]