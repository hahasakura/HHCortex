"""Runner login lease and refresh relay."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .agent_cli import insert_before_flag
from .provider import drop_arg_with_value

RUNNER_LOGIN_LEASE_ENV = "AGENTFLOW_RUNNER_LOGIN_TOKEN"
runnerLoginLeaseEnv = RUNNER_LOGIN_LEASE_ENV

runner_login_leases: dict[str, Any] = {}
runnerLoginLeases = runner_login_leases
_registry_mu = threading.Lock()


def _go_json_marshal(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    for char, escape in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        text = text.replace(char, escape)
    return text


def _run_coroutine_sync(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
        running = True
    except RuntimeError:
        running = False
    if not running:
        return asyncio.run(coro)
    result: dict[str, Any] = {}

    def runner() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:
            result["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")


async def _call_maybe_async(target: Any, name: str, *args: Any) -> Any:
    result = getattr(target, name)(*args)
    if inspect.isawaitable(result):
        return await result
    return result


def runner_login_nonce() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")


runnerLoginNonce = runner_login_nonce


def _join_host_port(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def value_after(argv: list[str], key: str) -> str:
    for index, arg in enumerate(argv or []):
        if arg == key and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith(key + "="):
            return arg[len(key) + 1 :]
    return ""


valueAfter = value_after


def _parse_codex_host(raw: bytes) -> dict[str, Any]:
    try:
        doc = json.loads(bytes(raw).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("invalid Codex login") from exc
    if not isinstance(doc, dict):
        raise ValueError("invalid Codex login")
    tokens = doc.get("tokens")
    if tokens is not None and not isinstance(tokens, dict):
        raise ValueError("invalid Codex login")
    return doc


def codex_lease_credential(snapshot: Any, nonce: str) -> bytes:
    doc = _parse_codex_host(snapshot.raw)
    tokens = doc.get("tokens") if isinstance(doc.get("tokens"), dict) else {}
    id_token = tokens.get("id_token", "")
    account = tokens.get("account_id", "")
    if id_token is None:
        id_token = ""
    if account is None:
        account = ""
    if not isinstance(id_token, str) or not isinstance(account, str):
        raise ValueError("invalid Codex login")
    out: dict[str, Any] = {
        "auth_mode": "chatgpt",
        "tokens": {
            "access_token": snapshot.access,
            "refresh_token": nonce,
            "id_token": id_token,
            "account_id": account,
        },
    }
    if "last_refresh" in doc and doc["last_refresh"] is not None:
        out["last_refresh"] = doc["last_refresh"]
    return _go_json_marshal(out).encode("utf-8")


codexLeaseCredential = codex_lease_credential


class runner_login_lease:
    def __init__(
        self,
        lease_id: str,
        manager: Any,
        source: Any,
        snapshot: Any,
        docker: bool = False,
        ctx: Any = None,
    ) -> None:
        self.id = lease_id
        self.manager = manager
        self.source = source
        self.snapshot = snapshot
        self.mu = threading.Lock()
        self.requests: dict[str, Any] = {lease_id: snapshot}
        self.replies: dict[str, bytes] = {}
        self.server: ThreadingHTTPServer | None = None
        self._server_thread: threading.Thread | None = None
        self.endpoint = ""
        self.closed = False
        self.protected: list[str] = []
        entry, state_path, _ = manager.entry(source)
        _ = entry
        self.protected = [source.path, os.path.dirname(state_path)]
        if source.origin != "" and source.origin != source.path:
            self.protected.append(source.origin)
        if source.provider == "codex":
            address_host = "127.0.0.1"
            host = "127.0.0.1"
            if docker:
                address_host = "0.0.0.0"
                from .conversation_network import conversation_docker_access

                access = _run_coroutine_sync(conversation_docker_access(ctx))
                if isinstance(access, tuple):
                    host = str(access[0] or "")
                    error = access[2] if len(access) > 2 else None
                    if error:
                        raise ValueError(str(error))
                else:
                    host = str(access or "")
            self._start_server(address_host, host)
        with _registry_mu:
            runner_login_leases[self.id] = self

    def _start_server(self, bind_host: str, advertised_host: str) -> None:
        lease = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                lease._serve_http(self)

            def do_GET(self) -> None:
                lease._serve_http(self)

            def do_PUT(self) -> None:
                lease._serve_http(self)

            def do_DELETE(self) -> None:
                lease._serve_http(self)

            def do_HEAD(self) -> None:
                lease._serve_http(self)

        server = ThreadingHTTPServer((bind_host, 0), Handler)
        server.daemon_threads = True
        port = int(server.server_address[1])
        self.endpoint = (
            "http://"
            + _join_host_port(advertised_host, port)
            + "/runner-login/"
            + self.id
            + "/refresh"
        )
        self.server = server
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._server_thread = thread
        thread.start()

    def _write(self, handler: BaseHTTPRequestHandler, status: int, body: bytes) -> None:
        try:
            handler.send_response(status)
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            if handler.command != "HEAD":
                handler.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _not_found(self, handler: BaseHTTPRequestHandler) -> None:
        body = b"404 page not found\n"
        try:
            handler.send_response(404)
            handler.send_header("Content-Type", "text/plain; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            if handler.command != "HEAD":
                handler.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _serve_http(self, handler: BaseHTTPRequestHandler) -> None:
        expected_path = "/runner-login/" + self.id + "/refresh"
        if handler.command != "POST" or handler.path.split("?", 1)[0] != expected_path or self.closed:
            self._not_found(handler)
            return
        try:
            length = int(handler.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length > (16 << 10):
            self._write(handler, 400, b'{"error":"invalid_request"}')
            return
        raw = handler.rfile.read(length) if length > 0 else b""
        request: dict[str, Any]
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            parsed = None
        if not isinstance(parsed, dict) or parsed.get("grant_type") != "refresh_token":
            self._write(handler, 400, b'{"error":"invalid_request"}')
            return
        request = parsed
        nonce_in = request.get("refresh_token")
        if not isinstance(nonce_in, str):
            nonce_in = ""
        with self.mu:
            if self.closed:
                self._not_found(handler)
                return
            cached = self.replies.get(nonce_in)
            if cached is not None:
                self._write(handler, 200, cached)
                return
            stale = self.requests.get(nonce_in)
            if stale is None:
                self._write(handler, 400, b'{"error":"invalid_grant"}')
                return
            try:
                updated = _run_coroutine_sync(self.manager.renew(None, self.source, stale))
            except Exception:
                self._write(handler, 503, b'{"error":"temporarily_unavailable"}')
                return
            try:
                new_nonce = runner_login_nonce()
            except Exception:
                self._write(handler, 503, b"")
                return
            id_token = ""
            try:
                updated_doc = json.loads(bytes(updated.raw).decode("utf-8"))
                if isinstance(updated_doc, dict):
                    tokens = updated_doc.get("tokens")
                    if isinstance(tokens, dict) and isinstance(tokens.get("id_token"), str):
                        id_token = tokens["id_token"]
            except Exception:
                pass
            reply = _go_json_marshal(
                {
                    "access_token": updated.access,
                    "id_token": id_token,
                    "refresh_token": new_nonce,
                }
            ).encode("utf-8")
            if len(self.requests) >= 4:
                self.requests = {}
                self.replies = {}
            self.requests[new_nonce] = updated
            self.replies[nonce_in] = reply
            self.snapshot = updated
            self._write(handler, 200, reply)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        with _registry_mu:
            runner_login_leases.pop(self.id, None)
        server = self.server
        self.server = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass

    Close = close

    def environment(self) -> dict[str, str]:
        env = {RUNNER_LOGIN_LEASE_ENV: self.id}
        if self.source.provider == "codex":
            env["CODEX_REFRESH_TOKEN_URL_OVERRIDE"] = self.endpoint
        else:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = self.snapshot.access
            env["CLAUDE_CODE_OAUTH_REFRESH_TOKEN"] = ""
            env["CLAUDE_CODE_SDK_HAS_OAUTH_REFRESH"] = "1"
            env["CLAUDE_CODE_ENTRYPOINT"] = "local-agent"
            env["CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST"] = "1"
        return env

    Environment = environment

    def credential(self) -> bytes:
        if self.source.provider == "codex":
            return codex_lease_credential(self.snapshot, self.id)
        try:
            doc = json.loads(bytes(self.snapshot.raw).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("invalid Claude login") from exc
        if not isinstance(doc, dict):
            raise ValueError("invalid Claude login")
        oauth = doc.get("claudeAiOauth")
        if not isinstance(oauth, dict):
            raise ValueError("invalid Claude OAuth login")
        oauth = dict(oauth)
        oauth.pop("refreshToken", None)
        return _go_json_marshal({"claudeAiOauth": oauth}).encode("utf-8")

    Credential = credential

    def renew_claude(self, ctx: Any = None) -> str:
        with self.mu:
            if self.closed:
                raise ValueError("Runner login lease ended")
            updated = _run_coroutine_sync(self.manager.renew(ctx, self.source, self.snapshot))
            self.snapshot = updated
            return updated.access

    renewClaude = renew_claude

    async def renew_claude_async(self, ctx: Any = None) -> str:
        with self.mu:
            if self.closed:
                raise ValueError("Runner login lease ended")
            updated = await self.manager.renew(ctx, self.source, self.snapshot)
            self.snapshot = updated
            return updated.access


runnerLoginLease = runner_login_lease


def new_runner_login_lease(*args: Any, **kwargs: Any) -> runner_login_lease:
    ctx = kwargs.get("ctx")
    docker = kwargs.get("docker", False)
    if len(args) == 4:
        # Compatibility argument order (ctx, manager, source, docker)
        ctx, manager, source, docker = args
    elif "manager" in kwargs:
        manager = kwargs["manager"]
        source = kwargs.get("source")
    elif len(args) == 3:
        manager, source, docker = args
    elif len(args) == 2:
        manager, source = args
    elif len(args) == 1:
        raise TypeError("new_runner_login_lease requires manager and source")
    else:
        raise TypeError("new_runner_login_lease requires manager and source")
    try:
        snapshot = _run_coroutine_sync(_call_maybe_async(manager, "current", ctx, source))
    except TypeError:
        snapshot = _run_coroutine_sync(_call_maybe_async(manager, "current", source))
    if source.provider == "claude-code" and snapshot.expiry is not None:
        import datetime as _dt

        now = _dt.datetime.now(_dt.UTC)
        remaining = (snapshot.expiry - now).total_seconds()
        if remaining < 120.0:
            try:
                snapshot = _run_coroutine_sync(_call_maybe_async(manager, "renew", ctx, source, snapshot))
            except TypeError:
                snapshot = _run_coroutine_sync(_call_maybe_async(manager, "renew", source, snapshot))
    lease_id = runner_login_nonce()
    return runner_login_lease(lease_id, manager, source, snapshot, bool(docker), ctx)


newRunnerLoginLease = new_runner_login_lease


def bind_runner_login_lease(command: Any) -> Any:
    environment = getattr(command, "environment", None)
    if environment is None:
        return command
    lease_id = environment.pop(RUNNER_LOGIN_LEASE_ENV, "")
    if lease_id == "":
        return command
    with _registry_mu:
        lease = runner_login_leases.get(lease_id)
    if lease is None:
        return command
    if lease.source.provider != getattr(command, "provider", "") or lease.closed:
        return command
    command.runner_login = lease
    if command.provider != "claude-code":
        return command
    argv = list(getattr(command, "argv", None) or [])
    if value_after(argv, "--input-format") == "stream-json":
        return command
    if len(argv) > 1 and not argv[-1].startswith("-"):
        command.runner_login_prompt = argv[-1]
        argv = argv[:-1]
    argv = drop_arg_with_value(argv, "--input-format")
    argv = insert_before_flag(argv, "--", "--input-format", "stream-json")
    command.argv = argv
    command.runner_login_initialize = True
    return command


bindRunnerLoginLease = bind_runner_login_lease

__all__ = [
    "RUNNER_LOGIN_LEASE_ENV",
    "bind_runner_login_lease",
    "codex_lease_credential",
    "new_runner_login_lease",
    "runner_login_lease",
    "runner_login_leases",
    "runner_login_nonce",
    "value_after",
]