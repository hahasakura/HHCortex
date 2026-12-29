"""Platform Git SSH host trust endpoints."""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass, field
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .server import HandlerBase

PLATFORM_SSH_HOST_REVISION_MAX_CHARS = 64
PLATFORM_SSH_HOST_LEGACY_REVISION_PREFIX = "~"
MAX_SSH_HOST_PUBLIC_KEY_BYTES = 16 << 10
SSH_HOST_PROBE_TIMEOUT_SECONDS = 12.0
SSH_HOST_ERROR = "请输入 SSH 主机名，可附带端口"


def _to_bytes(value: str) -> bytes:
    return (value or "").encode("utf-8", errors="surrogateescape")


def _from_bytes(raw: bytes) -> str:
    return raw.decode("utf-8", errors="surrogateescape")


def platform_ssh_host_revision_token(revision: str) -> str:
    """Encode legacy revisions that browsers cannot send in If-Match."""
    value = revision or ""
    unsafe = value.startswith(PLATFORM_SSH_HOST_LEGACY_REVISION_PREFIX) or any(
        ord(ch) <= 0x20 or ord(ch) > 0x7E or ch in ('"', "\\") for ch in value
    )
    if not unsafe:
        return value
    encoded = base64.urlsafe_b64encode(_to_bytes(value)).decode("ascii").rstrip("=")
    return PLATFORM_SSH_HOST_LEGACY_REVISION_PREFIX + encoded


def _decode_raw_url_strict(encoded: str) -> bytes:
    if encoded == "":
        return b""
    if "=" in encoded or any(
        not (ch.isalnum() or ch in "_-") for ch in encoded
    ):
        raise ValueError("illegal base64 data")
    if len(encoded) % 4 == 1:
        raise ValueError("illegal base64 data")
    padded = encoded + "=" * (-len(encoded) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    canonical = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    if canonical != encoded:
        raise ValueError("non-canonical base64")
    return raw


def _go_unquote(value: str) -> str | None:
    if len(value) < 2 or value[0] != '"' or value[-1] != '"':
        return None
    inner = value[1:-1]
    for ch in inner:
        code = ord(ch)
        if ch in ('"', "\\") or code < 0x20 or code == 0x7F:
            return None
    return inner


def read_platform_git_host_revision(request: Request) -> tuple[str, Response | None]:
    """Parse If-Match; returns (revision, error_response)."""
    value = (request.headers.get("if-match", "") or "").strip()
    if value == "":
        return "", gh.json_response(
            {"error": "请重新打开主机信任记录后再操作"}, 412
        )
    token = _go_unquote(value)
    unquote_err = token is None
    if token is None:
        token = ""
    revision = token
    decode_err = False
    if token.startswith(PLATFORM_SSH_HOST_LEGACY_REVISION_PREFIX):
        encoded = token[len(PLATFORM_SSH_HOST_LEGACY_REVISION_PREFIX) :]
        try:
            revision = _from_bytes(_decode_raw_url_strict(encoded))
        except Exception:
            decode_err = True
            revision = ""
    if (
        unquote_err
        or decode_err
        or len(revision) > PLATFORM_SSH_HOST_REVISION_MAX_CHARS
        or value != gh.go_quote(token)
        or token != platform_ssh_host_revision_token(revision)
    ):
        return "", gh.json_response(
            {"error": "无效的主机信任记录版本"}, 400
        )
    return revision, None


@dataclass
class PlatformSSHHostView:
    host: str = ""
    public_keys: str = ""
    revision: str = ""
    fingerprints: list[str] = field(default_factory=list)
    invalid: bool = False
    invalid_host: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "host": self.host,
            "publicKeys": self.public_keys,
            "revision": self.revision,
            "fingerprints": list(self.fingerprints),
        }
        if self.invalid:
            out["invalid"] = True
        if self.invalid_host:
            out["invalidHost"] = True
        return out


def _ssh_host_scope(raw: str) -> str:
    from hhcortex.gitwork import ssh_remote

    return ssh_remote.ssh_host_scope(raw)


def _normalize_public_keys(raw: str) -> tuple[str, list[str]]:
    from hhcortex.gitwork.ssh_host_public_keys import normalize_ssh_host_public_keys

    return normalize_ssh_host_public_keys(raw)


async def probe_ssh_host_public_key(ctx: Any, address: str, dial: Any = None) -> str:
    from hhcortex.gitwork.ssh_host_probe import probe_ssh_host_public_key as impl

    return await impl(ctx, address, dial)


def _dial_with_egress(ctx: Any, network: str, address: str) -> Any:
    from hhcortex import gitegress

    _ = ctx
    return gitegress.dial_context(network, address)


@dataclass
class _SSHInput:
    host: str = ""
    public_keys: str = ""
    probe_runner_id: str | None = None


async def _read_ssh_host_input(request: Request) -> tuple[_SSHInput | None, Response | None]:
    try:
        data = await gh.decode_limit(request, None, 2 * MAX_SSH_HOST_PUBLIC_KEY_BYTES)
    except gh.HTTPError:
        return None, gh.json_response({"error": "无效的 Git SSH 主机信任配置"}, 400)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return None, gh.json_response({"error": "无效的 Git SSH 主机信任配置"}, 400)
    raw_host = data.get("host", "")
    raw_public_keys = data.get("publicKeys", "")
    if raw_host is None:
        raw_host = ""
    if raw_public_keys is None:
        raw_public_keys = ""
    if not isinstance(raw_host, str) or not isinstance(raw_public_keys, str):
        return None, gh.json_response({"error": "无效的 Git SSH 主机信任配置"}, 400)
    probe_runner_id: str | None = None
    probe_value = data.get("probe")
    if probe_value is not None:
        if not isinstance(probe_value, dict):
            return None, gh.json_response({"error": "无效的 Git SSH 主机信任配置"}, 400)
        raw_runner_id = probe_value.get("runnerId", "")
        if raw_runner_id is None:
            raw_runner_id = ""
        if not isinstance(raw_runner_id, str):
            return None, gh.json_response({"error": "无效的 Git SSH 主机信任配置"}, 400)
        probe_runner_id = raw_runner_id
    path_host = str((request.path_params or {}).get("host", "") or "")
    if path_host != "":
        raw_host = path_host
    try:
        host = _ssh_host_scope(raw_host)
    except Exception:
        return None, gh.json_response({"error": SSH_HOST_ERROR}, 400)
    if len(host.encode("utf-8")) > 260:
        return None, gh.json_response({"error": SSH_HOST_ERROR}, 400)
    return _SSHInput(host=host, public_keys=raw_public_keys, probe_runner_id=probe_runner_id), None


def _view_with_fingerprints(host: str, public_keys: str, revision: str) -> PlatformSSHHostView:
    keys, fingerprints = _normalize_public_keys(public_keys)
    return PlatformSSHHostView(
        host=host,
        public_keys=keys,
        revision=revision,
        fingerprints=fingerprints,
    )


def _is_duplicate_error(exc: BaseException) -> bool:
    name = type(exc).__name__
    if name in ("IntegrityError", "DuplicatedKeyError", "ErrDuplicatedKey"):
        return True
    text = str(exc).lower()
    return "unique constraint" in text or "duplicate" in text or "duplicated" in text


class SshHostTrustHandlers(HandlerBase):
    """SSH host-trust handler group."""

    def __init__(self, server: Any, runner_controls: Any = None) -> None:
        super().__init__(server)
        self.runner_controls = runner_controls if runner_controls is not None else getattr(
            server, "runner_controls", None
        )

    @property
    def store_repo(self) -> Any:
        return getattr(self.server, "store", None) or getattr(self.server, "repo", None)

    async def _hosts_repo(self) -> Any:
        store = self.store_repo
        return getattr(store, "ssh_hosts", None) if store is not None else None

    async def _probe(self, request: Request, host: str, runner_id: str) -> str:
        if runner_id == "":
            try:
                return await probe_ssh_host_public_key(None, host, _dial_with_egress)
            except Exception as exc:
                raise gh.HTTPError(502, str(exc)) from None
        user = await ac.request_user(request, True, self.server)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            raise gh.HTTPError(403, "请选择自己绑定的执行机器")
        store = self.store_repo
        runners = getattr(store, "runners", None) if store is not None else None
        lookup = getattr(runners, "runner", None) if runners is not None else None
        runner = await gh.await_maybe(lookup(runner_id)) if callable(lookup) else None
        if runner is None:
            raise gh.HTTPError(404, "执行机器不存在")
        if int(getattr(runner, "owner_user_id", 0) or 0) != int(user.id):
            raise gh.HTTPError(403, "请选择自己绑定的执行机器")
        from hhcortex.domain import constants

        if (
            getattr(runner, "status", "") != constants.RunnerStatusOnline
            or self.runner_controls is None
        ):
            raise gh.HTTPError(503, "执行机器暂未连接，请稍后重试")
        from hhcortex.domain.models import RunnerWorkspaceRequest

        req_obj = RunnerWorkspaceRequest(
            operation=constants.RunnerWorkspaceOperationSSHHostKeyProbe,
            ssh_host_key_address=host,
            ssh_host_key_owner_id=int(user.id),
        )
        controls = self.runner_controls
        try:
            response = await asyncio.wait_for(
                gh.await_maybe(controls.request_workspace(runner.id, req_obj)),
                timeout=SSH_HOST_PROBE_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            raise gh.HTTPError(504, "执行机器读取 SSH 主机公钥超时") from None
        except Exception:
            raise gh.HTTPError(503, "暂时无法连接执行机器，请稍后重试") from None
        status = int(getattr(response, "status", 0) or 0)
        error = str(getattr(response, "error", "") or "")
        if error != "" and 400 <= status < 600:
            raise gh.HTTPError(status, error)
        payload = getattr(response, "payload", None)
        if status != 200 or payload is None:
            raise gh.HTTPError(502, "执行机器返回了无效的 SSH 主机公钥")
        try:
            if isinstance(payload, (bytes, bytearray)):
                raw = bytes(payload)
                if len(raw) > 2 * MAX_SSH_HOST_PUBLIC_KEY_BYTES:
                    raise ValueError("payload too large")
                key = json.loads(raw.decode("utf-8"))
            elif isinstance(payload, str):
                if len(payload.encode("utf-8")) > 2 * MAX_SSH_HOST_PUBLIC_KEY_BYTES:
                    raise ValueError("payload too large")
                if payload.startswith('"'):
                    key = json.loads(payload)
                else:
                    key = payload
            else:
                raise ValueError("invalid payload")
        except Exception:
            raise gh.HTTPError(502, "执行机器返回了无效的 SSH 主机公钥") from None
        if not isinstance(key, str):
            raise gh.HTTPError(502, "执行机器返回了无效的 SSH 主机公钥")
        return key

    async def list(self, request: Request) -> Response:
        if not await ac.is_platform_admin(request, self.server):
            return gh.json_response(
                {"error": "只有平台管理员可以管理 Git SSH 主机信任"}, 403
            )
        hosts_repo = await self._hosts_repo()
        try:
            list_hosts = (
                getattr(hosts_repo, "list_platform_git_ssh_hosts", None)
                if hosts_repo is not None
                else None
            )
            if not callable(list_hosts):
                raise RuntimeError("SSH host store is unavailable")
            hosts = await gh.await_maybe(list_hosts()) or []
        except Exception as exc:
            return gh.respond(exc)
        views: list[dict[str, Any]] = []
        for host in hosts:
            revision = platform_ssh_host_revision_token(
                str(getattr(host, "revision", "") or "")
            )
            raw_host = str(getattr(host, "host", "") or "")
            keys = str(getattr(host, "public_keys", "") or "")
            try:
                scope = _ssh_host_scope(raw_host)
                invalid_host = scope != raw_host
            except Exception:
                invalid_host = True
            try:
                view = _view_with_fingerprints(raw_host, keys, revision)
                if invalid_host:
                    view.public_keys = ""
                    view = PlatformSSHHostView(
                        host=raw_host,
                        public_keys="",
                        revision=revision,
                        fingerprints=[],
                        invalid=True,
                        invalid_host=True,
                    )
            except Exception:
                view = PlatformSSHHostView(
                    host=raw_host,
                    public_keys="",
                    revision=revision,
                    fingerprints=[],
                    invalid=True,
                    invalid_host=invalid_host,
                )
            views.append(view.to_wire())
        response = gh.json_response(views)
        response.headers["cache-control"] = "no-store"
        return response

    async def preview(self, request: Request) -> Response:
        failed = await ac.platform_admin_write(request, self.server)
        if failed is not None:
            return failed
        parsed, error = await _read_ssh_host_input(request)
        if error is not None:
            return error
        assert parsed is not None
        if parsed.probe_runner_id is not None:
            if parsed.public_keys.strip() != "":
                return gh.json_response(
                    {"error": "请选择读取主机公钥或核对手动录入的公钥"}, 400
                )
            try:
                key = await self._probe(
                    request, parsed.host, parsed.probe_runner_id.strip()
                )
            except Exception as exc:
                return gh.respond(exc)
            parsed.public_keys = key
        try:
            view = _view_with_fingerprints(parsed.host, parsed.public_keys, "")
        except Exception as exc:
            status = 502 if parsed.probe_runner_id is not None else 400
            return gh.json_response({"error": str(exc)}, status)
        response = gh.json_response(view)
        response.headers["cache-control"] = "no-store"
        return response

    async def save(self, request: Request) -> Response:
        failed = await ac.platform_admin_write(request, self.server)
        if failed is not None:
            return failed
        parsed, error = await _read_ssh_host_input(request)
        if error is not None:
            return error
        assert parsed is not None
        if parsed.probe_runner_id is not None:
            return gh.json_response({"error": "请先核对指纹，再提交公钥"}, 400)
        try:
            view = _view_with_fingerprints(parsed.host, parsed.public_keys, "")
        except Exception as exc:
            return gh.respond(exc)
        hosts_repo = await self._hosts_repo()
        from hhcortex.repo.git_credentials import PlatformGitSSHHost

        entry = PlatformGitSSHHost(
            host=view.host,
            public_keys=view.public_keys,
            revision="",
        )
        if request.method.upper() == "POST":
            create = (
                getattr(hosts_repo, "create_platform_git_ssh_host", None)
                if hosts_repo is not None
                else None
            )
            try:
                if not callable(create):
                    raise RuntimeError("SSH host store is unavailable")
                await gh.await_maybe(create(entry))
            except Exception as exc:
                if _is_duplicate_error(exc):
                    return gh.json_response(
                        {"error": "该主机已登记，请更新现有记录"}, 409
                    )
                return gh.respond(exc)
            updated = _view_with_fingerprints(
                entry.host, entry.public_keys, entry.revision
            )
            response = gh.json_response(updated, 201)
            response.headers["etag"] = gh.go_quote(entry.revision)
            return response
        revision, revision_error = read_platform_git_host_revision(request)
        if revision_error is not None:
            return revision_error
        update = (
            getattr(hosts_repo, "update_platform_git_ssh_host", None)
            if hosts_repo is not None
            else None
        )
        try:
            if not callable(update):
                raise RuntimeError("SSH host store is unavailable")
            await gh.await_maybe(update(entry, revision))
        except Exception as exc:
            if type(exc).__name__ in (
                "PlatformGitSSHHostChangedError",
                "ErrPlatformGitSSHHostChanged",
            ):
                return gh.json_response(
                    {
                        "code": "ssh_host_trust_changed",
                        "error": "主机信任记录已变更，请重新打开记录并核对公钥",
                    },
                    412,
                )
            return gh.respond(exc)
        updated = _view_with_fingerprints(entry.host, entry.public_keys, entry.revision)
        response = gh.json_response(updated)
        response.headers["etag"] = gh.go_quote(entry.revision)
        return response

    async def remove(self, request: Request) -> Response:
        failed = await ac.platform_admin_write(request, self.server)
        if failed is not None:
            return failed
        path_host = str((request.path_params or {}).get("host", "") or "")
        if path_host != "":
            try:
                host = _ssh_host_scope(path_host)
            except Exception:
                return gh.json_response({"error": SSH_HOST_ERROR}, 400)
            if len(host.encode("utf-8")) > 260:
                return gh.json_response({"error": SSH_HOST_ERROR}, 400)
        else:
            hosts = request.query_params.getlist("host")
            if len(hosts) != 1 or len(hosts[0]) > 260:
                return gh.json_response(
                    {"error": "请提供一条主机信任记录的主机名"}, 400
                )
            host = hosts[0]
        revision, revision_error = read_platform_git_host_revision(request)
        if revision_error is not None:
            return revision_error
        hosts_repo = await self._hosts_repo()
        delete = (
            getattr(hosts_repo, "delete_platform_git_ssh_host", None)
            if hosts_repo is not None
            else None
        )
        try:
            if not callable(delete):
                raise RuntimeError("SSH host store is unavailable")
            await gh.await_maybe(delete(host, revision))
        except Exception as exc:
            if type(exc).__name__ in (
                "PlatformGitSSHHostChangedError",
                "ErrPlatformGitSSHHostChanged",
            ):
                return gh.json_response(
                    {
                        "code": "ssh_host_trust_changed",
                        "error": "主机信任记录已变更，请重新打开记录并核对公钥",
                    },
                    412,
                )
            return gh.respond(exc)
        return gh.empty_response(204)


def get_ssh_host_trust_handlers(
    server: Any, runner_controls: Any = None
) -> SshHostTrustHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("ssh_host_trust")
    if existing is None:
        existing = SshHostTrustHandlers(server, runner_controls=runner_controls)
        handlers["ssh_host_trust"] = existing
    elif runner_controls is not None:
        existing.runner_controls = runner_controls
    return existing


def register_routes(server: Any) -> None:
    h = get_ssh_host_trust_handlers(server)
    server.get("/api/platform/git-ssh-hosts", h.list)
    server.post("/api/platform/git-ssh-hosts", h.save)
    server.delete("/api/platform/git-ssh-hosts", h.remove)
    server.post("/api/platform/git-ssh-hosts/preview", h.preview)
    server.put("/api/platform/git-ssh-hosts/:host", h.save)
    server.delete("/api/platform/git-ssh-hosts/:host", h.remove)


__all__ = [
    "MAX_SSH_HOST_PUBLIC_KEY_BYTES",
    "PLATFORM_SSH_HOST_LEGACY_REVISION_PREFIX",
    "PLATFORM_SSH_HOST_REVISION_MAX_CHARS",
    "PlatformSSHHostView",
    "SshHostTrustHandlers",
    "get_ssh_host_trust_handlers",
    "platform_ssh_host_revision_token",
    "probe_ssh_host_public_key",
    "read_platform_git_host_revision",
    "register_routes",
]