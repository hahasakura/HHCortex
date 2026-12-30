"""Sandbox manager, managed sandbox wrapper, and shared run Git bindings."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import os
import secrets
import sys
import threading
import urllib.parse
from collections.abc import Callable
from typing import Any

from hhcortex.domain.assets import resolve_sandbox_driver, sandbox_supports_dependency_cache

from .core import (
    BIND_GIT,
    BIND_GIT_WORKSPACE,
    GIT_HOSTS_ENV,
    SESSION_GATEWAY_ENV,
    CallablePath,
    CommandSpec,
    RunCredentials,
    Sandbox,
    SandboxRequirements,
    merge_environment_maps,
    sandbox_driver,
)
from .identifier import safe_id
from .managed_files import maybe_await
from .sandbox_dependency_cache import (
    DEPENDENCY_CACHE_DIRECTORY,
    discard_run_dependency_cache,
    reclaim_dependency_caches,
    touch_dependency_cache_root,
)
from .sandbox_environment import SandboxResources, shell_single_quote
from .sandbox_image_cache import (
    DockerImageCache,
    docker_image_digest,
    new_docker_image_cache,
    try_flock_exclusive,
    unlock_file,
)
from .sandbox_process import create_bwrap, create_seatbelt
from .workspace_remove import RECLAIMED_WORKSPACE_PREFIX, reclaim_workspace_tree, remove_workspace_tree

_LOG = logging.getLogger(__name__)

SANDBOX_LOCK_DIR = ".locks"
sandboxLockDir = SANDBOX_LOCK_DIR
reclaimedWorkspacePrefix = RECLAIMED_WORKSPACE_PREFIX
reclaimWorkspacePrefix = RECLAIMED_WORKSPACE_PREFIX


def _goos() -> str:
    return "darwin" if sys.platform == "darwin" else ("windows" if os.name == "nt" else "linux")


def require_container_sandbox() -> bool:
    """Whether the deployment requires an isolated container sandbox backend.

    Explicit ``AGENTFLOW_REQUIRE_CONTAINER_SANDBOX`` wins; otherwise the
    Kubernetes runtime enables strict enforcement by default.
    """
    from .container_command import require_container_sandbox as _require

    return _require()


def kubernetes_profile_problem(profile: Any) -> str:
    """Return why ``profile`` cannot run on the Kubernetes runtime, or ``""``."""
    if bool(getattr(profile, "privileged", False)):
        return "Kubernetes 运行时不支持 privileged 沙箱"
    if (
        int(getattr(profile, "cpu_millicores", 0) or 0) != 0
        or int(getattr(profile, "memory_mib", 0) or 0) != 0
        or int(getattr(profile, "storage_mib", 0) or 0) != 0
    ):
        return (
            "Kubernetes 运行时由部署配置统一提供 CPU、内存和存储上限，"
            "不支持在沙箱配置 cpuMillicores、memoryMiB 或 storageMiB"
        )
    if bool(getattr(profile, "read_only_root_fs", False)):
        return "Kubernetes 运行时不支持 readOnlyRootFS"
    if bool(getattr(profile, "network_disabled", False)):
        return "Kubernetes 运行时不支持 networkDisabled"
    if bool(getattr(profile, "dependency_cache", False)):
        return "Kubernetes 运行时不支持依赖下载缓存（dependencyCache）"
    return ""


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            if cancelled():
                return True
        except Exception:
            return True
    elif bool(cancelled):
        return True
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            if is_set():
                return True
        except Exception:
            return True
    check = getattr(ctx, "check", None)
    if callable(check):
        try:
            return check() is not None
        except Exception:
            return True
    return False


def _ctx_reason(ctx: Any) -> BaseException:
    if ctx is not None:
        check = getattr(ctx, "check", None)
        if callable(check):
            try:
                result = check()
                if isinstance(result, BaseException):
                    return result
            except Exception:
                pass
    return RuntimeError("context canceled")


# ---------------------------------------------------------------------------
# Run Git binding bridges (other lanes may provide run_git_credentials.py).
# ---------------------------------------------------------------------------


def _credential_field(credential: Any, name: str, default: Any = "") -> Any:
    if isinstance(credential, dict):
        return credential.get(name, default)
    return getattr(credential, name, default)


def _credential_username(credential: Any) -> str:
    username = str(_credential_field(credential, "username", "") or "").strip()
    if username:
        return username
    return "x-access-token"


def run_git_hosts(credentials: Any) -> dict[str, str]:
    hosts: dict[str, str] = {}
    creds = getattr(credentials, "git_http_credentials", None) or {}
    if not isinstance(creds, dict):
        return hosts
    for host, credential in creds.items():
        token = _credential_field(credential, "token", "")
        if str(token or "") != "":
            hosts[str(host)] = str(_credential_field(credential, "platform", "") or "")
    return hosts


runGitHosts = run_git_hosts


def redact_run_git_secrets(text: str, credentials: Any) -> str:
    creds = getattr(credentials, "git_http_credentials", None) or {}
    if not isinstance(creds, dict):
        return text
    for credential in creds.values():
        token = str(_credential_field(credential, "token", "") or "")
        if token == "":
            continue
        username = _credential_username(credential)
        basic = base64.b64encode(f"{username}:{token}".encode()).decode("ascii").rstrip("=")
        candidates = [
            token,
            urllib.parse.quote(token, safe=""),
            urllib.parse.quote(token, safe="/"),
            urllib.parse.quote_plus(token),
            basic,
        ]
        for secret in candidates:
            if secret:
                text = text.replace(secret, "[redacted]")
    return text


redactRunGitSecrets = redact_run_git_secrets


def run_git_event_sink(sink: Any, credentials: Any) -> Any:
    if sink is None:
        return None

    def wrapped(event: Any) -> None:
        try:
            event.message = redact_run_git_secrets(str(getattr(event, "message", "") or ""), credentials)
        except Exception:
            pass
        sink(event)

    return wrapped


runGitEventSink = run_git_event_sink


def bind_runner_login_lease(command: CommandSpec) -> CommandSpec:
    for module_name in ("runner_login_lease", "runner_login"):
        try:
            module = __import__(f"{__package__}.{module_name}", fromlist=["bind_runner_login_lease"])
        except Exception:
            continue
        func = getattr(module, "bind_runner_login_lease", None)
        if callable(func):
            try:
                result = func(command)
                if result is not None:
                    return result
            except Exception:
                break
    updated = copy.copy(command)
    environment = dict(getattr(command, "environment", None) or {})
    lease_id = environment.pop("AGENTFLOW_RUNNER_LOGIN_TOKEN", "")
    updated.environment = environment
    if lease_id == "":
        return updated
    return updated


bindRunnerLoginLease = bind_runner_login_lease


def with_command_environment(command: CommandSpec, values: dict[str, str] | None) -> CommandSpec:
    bound = copy.copy(command)
    bound.environment = merge_environment_maps(getattr(command, "environment", None) or {}, values or {})
    return bind_runner_login_lease(bound)


WithCommandEnvironment = with_command_environment


def command_environment(command: CommandSpec) -> dict[str, str]:
    return merge_environment_maps(None, getattr(command, "environment", None) or {})


CommandEnvironment = command_environment


def _workspace_git_hosts_text(hosts: dict[str, str]) -> str:
    try:
        from .command_binding import workspace_git_hosts

        return workspace_git_hosts(hosts)
    except Exception:
        return ",".join(f"{host}={platform}" for host, platform in sorted((hosts or {}).items()))


async def _prepare_run_git_binding_fallback(
    ctx: Any,
    sandbox: Any,
    command: CommandSpec,
    credentials: Any,
) -> tuple[Any, Callable[[], None], BaseException | None]:
    noop: Callable[[], None] = lambda: None
    bindings = list(getattr(command, "credential_bindings", None) or [])
    if BIND_GIT not in bindings:
        return command, noop, None
    updated = copy.copy(command)
    env = dict(getattr(command, "environment", None) or {})
    if not getattr(command, "private_home", False) and env.get("HOME", "") == "":
        updated.private_home = True
    hosts = run_git_hosts(credentials)
    secrets_by_host: dict[str, Any] = {}
    creds = getattr(credentials, "git_http_credentials", None) or {}
    if isinstance(creds, dict):
        for host in hosts:
            if host in creds:
                secrets_by_host[host] = creds[host]
    try:
        credentials.git_http_hosts = hosts
    except Exception:
        pass
    updated = with_command_environment(updated, {GIT_HOSTS_ENV: _workspace_git_hosts_text(hosts)})
    if not secrets_by_host:
        return updated, noop, None
    token = secrets.token_hex(24)

    async def forward(
        relay_ctx: Any,
        _token: str,
        raw: bytes | str,
    ) -> bytes:
        result = {"username": "", "password": "", "password_expiry_utc": 0, "platform": ""}
        try:
            data = raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8")
            if len(data) <= 4096:
                request = json.loads(data.decode("utf-8"))
                if isinstance(request, dict) and request.get("method") == "agentflow/gitCredential":
                    params = request.get("params")
                    if isinstance(params, dict) and not _ctx_cancelled(relay_ctx):
                        from hhcortex import gitwork

                        scope, ok = gitwork.git_credential_scope(
                            str(params.get("protocol") or ""), str(params.get("host") or "")
                        )
                        if ok and scope in secrets_by_host:
                            credential = secrets_by_host[scope]
                            reply_token = str(_credential_field(credential, "token", "") or "")
                            expiry = _credential_field(credential, "expires_at", None)
                            expiry_unix = 0
                            if expiry is not None:
                                try:
                                    expiry_unix = int(expiry.timestamp())
                                except Exception:
                                    expiry_unix = 0
                            result = {
                                "username": _credential_username(credential),
                                "password": reply_token,
                                "password_expiry_utc": expiry_unix,
                                "platform": str(_credential_field(credential, "platform", "") or ""),
                            }
        except Exception:
            pass
        return json.dumps(
            {"jsonrpc": "2.0", "id": 1, "result": result}, separators=(",", ":")
        ).encode("utf-8")

    from .conversation_process import start_conversation_relay

    try:
        base, close_relay = await start_conversation_relay(
            ctx, token, forward, sandbox_driver(sandbox) == "docker"
        )
    except Exception as exc:
        return CommandSpec(), noop, exc
    updated = with_command_environment(
        updated, {SESSION_GATEWAY_ENV: base + "/internal/agent-tools/" + token + "/mcp"}
    )
    return updated, close_relay, None


async def prepare_run_git_binding(
    ctx: Any,
    sandbox: Any,
    command: CommandSpec,
    credentials: Any,
) -> tuple[Any, Callable[[], None], BaseException | None]:
    for module_name in ("run_git_credentials",):
        try:
            module = __import__(f"{__package__}.{module_name}", fromlist=["prepare_run_git_binding"])
        except Exception:
            continue
        for attr in ("prepare_run_git_binding", "prepareRunGitBinding"):
            func = getattr(module, attr, None)
            if callable(func):
                try:
                    result = func(ctx, sandbox, command, credentials)
                    result = await maybe_await(result)
                    return result
                except Exception:
                    break
    return await _prepare_run_git_binding_fallback(ctx, sandbox, command, credentials)


prepareRunGitBinding = prepare_run_git_binding


def _workspace_git_ssh_unavailable(env: dict[str, str], err: BaseException) -> None:
    text = "个人 Git SSH 密钥不可用：" + str(err) + "；可改用 HTTPS 地址（使用个人 Git Token）"
    quoted = '"' + text.replace('"', "'").replace("`", "'").replace("$", "").replace("\\", "").replace("'", "") + '"'
    env["GIT_SSH_VARIANT"] = "ssh"
    env["GIT_SSH_COMMAND"] = "sh -c 'echo " + shell_single_quote(quoted) + " >&2; exit 1' --"


def _git_bind_command_git_ssh_fallback(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    command: CommandSpec,
    credentials: Any,
    keys: dict[str, str],
    by_host: bool,
) -> tuple[Callable[[], None], BaseException | None]:
    noop: Callable[[], None] = lambda: None
    if not keys:
        return noop, None
    try:
        from . import command_binding

        root = command_binding._ensure_control_directory(workspace, "runtime")
    except Exception as exc:
        return noop, exc
    try:
        from hhcortex import gitwork
    except Exception as exc:
        return noop, exc
    env = merge_environment_maps(
        getattr(command, "environment", None) or {}, {"GIT_ALLOW_PROTOCOL": gitwork.AllowedProtocols}
    )
    options = gitwork.SSHSessionOptions(root=root)
    relay = None
    if sandbox_driver(sandbox) == "docker" and sys.platform == "darwin":
        try:
            relay_dir = "/tmp/lf-git-ssh-" + secrets.token_hex(13).upper()
        except Exception:
            relay_dir = "/tmp/lf-git-ssh-" + secrets.token_hex(13).upper()
        relay = SimpleRelay(relay_dir, by_host)
        options.agent_socket = relay_dir + "/agent"
    start = gitwork.start_ssh_hosts if by_host else gitwork.start_ssh
    try:
        session = start(ctx, env, keys, options)
    except Exception as exc:
        if not by_host:
            return noop, exc
        _workspace_git_ssh_unavailable(env, exc)
        session = None
    command.environment = env
    if session is not None and getattr(session, "ServeRelay", None) is not None and relay is not None:
        relay.serve = session.ServeRelay
        command.git_ssh_relay = relay
    if session is None:
        return noop, None
    return session.close, None


class SimpleRelay:
    def __init__(self, directory: str, optional: bool = False) -> None:
        self.dir = directory
        self.optional = optional
        self.serve: Any = None


async def bind_command_git_ssh(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    command: CommandSpec,
    credentials: Any,
) -> tuple[Callable[[], None], BaseException | None]:
    for module_name in ("git_ssh", "run_git_credentials"):
        try:
            module = __import__(f"{__package__}.{module_name}", fromlist=["bind_command_git_ssh"])
        except Exception:
            continue
        for attr in ("bind_command_git_ssh", "bindCommandGitSSH"):
            func = getattr(module, attr, None)
            if callable(func):
                try:
                    result = func(ctx, sandbox, workspace, command, credentials)
                    result = await maybe_await(result)
                    return result
                except Exception:
                    break
    bindings = list(getattr(command, "credential_bindings", None) or [])
    if BIND_GIT_WORKSPACE in bindings:
        keys = dict(getattr(credentials, "git_ssh_host_keys", None) or {})
        return _git_bind_command_git_ssh_fallback(ctx, sandbox, workspace, command, credentials, keys, True)
    if BIND_GIT in bindings:
        keys = dict(getattr(credentials, "git_ssh_keys", None) or {})
        return _git_bind_command_git_ssh_fallback(ctx, sandbox, workspace, command, credentials, keys, False)
    return (lambda: None), None


bindCommandGitSSH = bind_command_git_ssh


async def scrub_run_git_credentials(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    command: Any,
    credentials: Any,
) -> None:
    del credentials
    try:
        env = getattr(command, "environment", None) or {}
        home = str(env.get("HOME", "") or "")
        if sandbox_driver(sandbox) == "docker" and home.startswith("/workspace/"):
            rel = home[len("/workspace/") :].replace("/", os.sep)
            home = os.path.join(workspace, rel)
        homes: list[str] = []
        if home != "":
            try:
                rel_home = os.path.relpath(home, workspace)
            except ValueError:
                rel_home = ".."
            if rel_home != ".." and not rel_home.startswith(".." + os.sep):
                homes.append(home)
        from .git_workspace_scrub import scrub_workspace_git_secrets

        await scrub_workspace_git_secrets(None, homes, workspace)
    except Exception:
        pass


scrubRunGitCredentials = scrub_run_git_credentials


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


def _open_lock_handle(path: str) -> Any:
    if os.name == "nt":
        return open(path, "a+b")
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    return os.fdopen(fd, "r+b")


class Manager:
    def __init__(self, root: str = "", concurrency: int = 8) -> None:
        concurrency = max(concurrency, 1)
        self.root = root
        self.slots = asyncio.Semaphore(concurrency)
        self.image_cache: DockerImageCache = new_docker_image_cache(root, "")

    @classmethod
    def with_limit(cls, root: str, concurrency: int) -> Manager:
        return cls(root, concurrency)

    def configure_docker_image_cache(self, database: str) -> None:
        self.image_cache = new_docker_image_cache(self.root, database)

    ConfigureDockerImageCache = configure_docker_image_cache

    def get_root(self) -> str:
        if self is None:
            return ""
        return self.root

    Root = get_root

    def run_workspace(self, run_id: str) -> str:
        if self is None or (self.root or "").strip() == "":
            return ""
        return os.path.join(self.root, safe_id(run_id))

    RunWorkspace = run_workspace

    def lock_path(self, id: str) -> str:
        return os.path.join(self.root, SANDBOX_LOCK_DIR, safe_id(id) + ".lock")

    lockPath = lock_path

    def dependency_cache_root(self, workspace: str) -> str:
        return os.path.join(self.root, DEPENDENCY_CACHE_DIRECTORY, workspace)

    dependencyCacheRoot = dependency_cache_root

    async def acquire_lock(self, ctx: Any, id: str) -> tuple[Any, BaseException | None]:
        lock_dir = os.path.join(self.root, SANDBOX_LOCK_DIR)
        try:
            os.makedirs(lock_dir, mode=0o700, exist_ok=True)
        except OSError as exc:
            return None, exc
        try:
            handle = _open_lock_handle(self.lock_path(id))
        except OSError as exc:
            return None, exc
        while True:
            owned, lock_err = try_flock_exclusive(handle)
            if lock_err is not None:
                try:
                    handle.close()
                except OSError:
                    pass
                return None, lock_err
            if owned:
                return handle, None
            if _ctx_cancelled(ctx):
                try:
                    handle.close()
                except OSError:
                    pass
                return None, _ctx_reason(ctx)
            await asyncio.sleep(0.05)

    acquireLock = acquire_lock

    def workspace_in_use(self, name: str) -> bool:
        if self is None or name == "" or name == SANDBOX_LOCK_DIR:
            return False
        path = self.lock_path(name)
        try:
            handle = open(path, "r+b")
        except OSError:
            return False
        try:
            owned, lock_err = try_flock_exclusive(handle)
            if lock_err is not None:
                return True
            if not owned:
                return True
            unlock_file(handle)
            return False
        finally:
            try:
                handle.close()
            except OSError:
                pass

    workspaceInUse = workspace_in_use

    async def create(
        self, ctx: Any, run_id: str, node_id: str, profile: Any
    ) -> tuple[Sandbox | None, BaseException | None]:
        id = safe_id(run_id + "-" + node_id)
        return await self._open(
            ctx, id, id, profile, True, True, SandboxRequirements(), RunCredentials(), SandboxResources()
        )

    Create = create

    async def acquire_persistent(self, ctx: Any, persist_id: str, profile: Any) -> tuple[Sandbox | None, BaseException | None]:
        id = "persist-" + safe_id(persist_id)
        return await self._open(
            ctx, id, id, profile, False, False, SandboxRequirements(), RunCredentials(), SandboxResources()
        )

    AcquirePersistent = acquire_persistent

    async def acquire_run(
        self,
        ctx: Any,
        run_id: str,
        profile: Any,
        requirements: Any,
        credentials: Any,
        resources: Any,
    ) -> tuple[Sandbox | None, BaseException | None]:
        return await self.acquire_run_in(ctx, run_id, run_id, profile, requirements, credentials, resources)

    AcquireRun = acquire_run

    async def acquire_run_in(
        self,
        ctx: Any,
        run_id: str,
        workspace_run_id: str,
        profile: Any,
        requirements: Any,
        credentials: Any,
        resources: Any,
    ) -> tuple[Sandbox | None, BaseException | None]:
        if (workspace_run_id or "").strip() == "":
            workspace_run_id = run_id
        return await self._open(
            ctx,
            safe_id(run_id),
            safe_id(workspace_run_id),
            profile,
            False,
            False,
            requirements,
            credentials,
            resources,
        )

    AcquireRunIn = acquire_run_in

    async def _open(
        self,
        ctx: Any,
        id: str,
        dir_name: str,
        profile: Any,
        wipe: bool,
        ephemeral: bool,
        requirements: Any,
        credentials: Any,
        resources: Any,
    ) -> tuple[Any, BaseException | None]:
        lock, err = await self.acquire_lock(ctx, id)
        if err is not None:
            return None, RuntimeError(f"sandbox lock: {err}")

        def fail(exc: BaseException) -> tuple[None, BaseException]:
            _unlock_handle(lock)
            return None, exc

        try:
            resolved_driver = resolve_sandbox_driver(getattr(profile, "driver", ""), _goos())
        except Exception as exc:
            return fail(exc)
        if require_container_sandbox():
            try:
                from .container_command import container_backend

                backend = container_backend()
            except Exception as exc:
                return fail(RuntimeError(f"容器命令配置错误: {exc}"))
            if resolved_driver != "docker":
                return fail(
                    RuntimeError(
                        f"AGENTFLOW_REQUIRE_CONTAINER_SANDBOX=true 只允许 docker 驱动沙箱，当前为 {resolved_driver or '空'}"
                    )
                )
            if backend == "kubernetes":
                problem = kubernetes_profile_problem(profile)
                if problem != "":
                    return fail(RuntimeError(problem))
        try:
            profile = copy.copy(profile)
            profile.driver = resolved_driver
        except Exception:
            pass
        workspace = os.path.join(self.root, dir_name)
        if wipe:
            try:
                remove_workspace_tree(workspace)
            except Exception as exc:
                return fail(RuntimeError(f"clean sandbox workspace: {exc}"))
        try:
            os.makedirs(workspace, mode=0o700, exist_ok=True)
        except OSError as exc:
            return fail(exc)
        if (
            not ephemeral
            and bool(getattr(profile, "dependency_cache", False))
            and sandbox_supports_dependency_cache(profile)
        ):
            try:
                requirements = copy.copy(requirements)
                requirements.dependency_cache_root = self.dependency_cache_root(dir_name)
            except Exception:
                pass
        dockerfile = getattr(resources, "dockerfile", None)
        sandbox, err = await create_driver_sandbox(
            ctx, "sandbox", id, workspace, profile, requirements, dockerfile
        )
        if err is not None:
            return fail(err)
        if sandbox is not None and "dockersandbox" in type(sandbox).__name__.lower():
            try:
                sandbox.image_cache = self.image_cache
            except Exception:
                pass
        managed = ManagedSandbox(
            sandbox=sandbox,
            slots=self.slots,
            lock=lock,
            ephemeral=ephemeral,
            workspace=workspace,
            credentials=credentials,
        )
        return managed, None

    open = _open

    async def destroy_run(self, run_id: str) -> BaseException | None:
        return await self._remove_run_workspace(run_id, False)

    DestroyRun = destroy_run

    async def recycle_run(self, run_id: str) -> BaseException | None:
        return await self._remove_run_workspace(run_id, True)

    RecycleRun = recycle_run

    async def _remove_run_workspace(self, run_id: str, retain_dependency_cache_flag: bool) -> BaseException | None:
        if self is None or (self.root or "").strip() == "":
            return None
        id = safe_id(run_id)
        if id == "":
            return None
        try:
            from . import sandbox_docker

            await sandbox_docker.remove_docker_sandbox(
                None, sandbox_docker.docker_container_name(id), sandbox_docker.temp_docker_image_name(id)
            )
        except Exception:
            pass

        def match(name: str) -> bool:
            return name == id or name.startswith((id + "-", "persist-" + id, "persist-" + id + "-"))

        removed, err = await self.remove_matching(match)
        _ = removed
        if err is None:
            if retain_dependency_cache_flag:
                touch_dependency_cache_root(self.dependency_cache_root(id))
            else:
                cache_err = await self.discard_run_dependency_cache(id)
                if cache_err is not None:
                    _LOG.warning("remove dependency cache for %s: %s", id, cache_err)
        return err

    async def discard_run_container(self, ctx: Any, run_id: str) -> None:
        if self is None:
            return
        id = safe_id(run_id)
        if id == "":
            return
        try:
            from . import sandbox_docker

            await sandbox_docker.remove_docker_sandbox(
                ctx, sandbox_docker.docker_container_name(id), sandbox_docker.temp_docker_image_name(id)
            )
        except Exception:
            pass

    DiscardRunContainer = discard_run_container

    async def discard_idle_run_container(self, ctx: Any, run_id: str) -> bool:
        id = safe_id(run_id)
        if (self.get_root() or "").strip() == "" or id == "" or _ctx_cancelled(ctx):
            return False
        lock, err = await self._try_acquire_lock_once(ctx, id)
        if err is not None:
            return False
        try:
            await self.discard_run_container(ctx, run_id)
        finally:
            _unlock_handle(lock)
        return True

    DiscardIdleRunContainer = discard_idle_run_container

    async def _try_acquire_lock_once(self, ctx: Any, id: str) -> tuple[Any, BaseException | None]:
        lock_dir = os.path.join(self.root, SANDBOX_LOCK_DIR)
        try:
            os.makedirs(lock_dir, mode=0o700, exist_ok=True)
        except OSError as exc:
            return None, exc
        try:
            handle = _open_lock_handle(self.lock_path(id))
        except OSError as exc:
            return None, exc
        owned, lock_err = try_flock_exclusive(handle)
        if lock_err is not None:
            handle.close()
            return None, lock_err
        if not owned:
            handle.close()
            return None, RuntimeError("resource temporarily unavailable")
        _ = ctx
        return handle, None

    async def runs_with_idle_docker_sandbox(self, ctx: Any, run_ids: list[str]) -> tuple[list[str] | None, BaseException | None]:
        if self is None or (self.root or "").strip() == "" or not run_ids:
            return None, None
        from . import sandbox_docker

        found, err = await sandbox_docker.docker_sandboxes_under(ctx, self.root)
        if err is not None or not found:
            return None, err
        workspaces = set(found.values())
        out: list[str] = []
        for run_id in run_ids:
            id = safe_id(run_id)
            if id == "":
                continue
            if sandbox_docker.docker_container_name(id) in found:
                if not self.workspace_in_use(id):
                    out.append(run_id)
                continue
            for workspace in (id, "persist-" + id):
                if workspace in workspaces and not self.workspace_in_use(workspace):
                    out.append(run_id)
                    break
        return out, None

    RunsWithIdleDockerSandbox = runs_with_idle_docker_sandbox

    async def reclaim_docker_sandboxes(self, ctx: Any, live_run_ids: list[str]) -> tuple[int, BaseException | None]:
        if self is None or (self.root or "").strip() == "":
            return 0, None
        from . import sandbox_docker

        found, err = await sandbox_docker.docker_sandboxes_under(ctx, self.root)
        if err is not None or not found:
            return 0, err
        removed = 0
        for container, workspace in stale_sandbox_containers(found, live_run_ids).items():
            if self.workspace_in_use(workspace):
                continue
            await sandbox_docker.remove_docker_sandbox(
                ctx, container, sandbox_docker.temp_docker_image_name(workspace)
            )
            removed += 1
        return removed, None

    ReclaimDockerSandboxes = reclaim_docker_sandboxes

    async def docker_image_cached(self, ctx: Any, dockerfile: Any) -> bool:
        if self is None:
            return False
        return await self.image_cache.is_cached(ctx, dockerfile)

    DockerImageCached = docker_image_cached

    async def reclaim_cached_docker_images(
        self, ctx: Any, dockerfiles: list[Any]
    ) -> tuple[int, BaseException | None]:
        if self is None or self.image_cache.prefix == "":
            return 0, None
        from . import sandbox_docker

        if not sandbox_docker.docker_available():
            return 0, None
        keep: set[str] = set()
        for dockerfile in dockerfiles or []:
            content = ""
            if isinstance(dockerfile, dict):
                content = str(dockerfile.get("content") or dockerfile.get("Content") or "")
            else:
                content = str(getattr(dockerfile, "content", "") or "")
            if content.strip() == "":
                continue
            effective = sandbox_docker.effective_isolated_dockerfile(dockerfile)
            keep.add(self.image_cache.prefix + docker_image_digest(effective))
        return await self.image_cache.reclaim(ctx, keep)

    ReclaimCachedDockerImages = reclaim_cached_docker_images

    async def reclaim_except(self, live_run_ids: list[str]) -> tuple[int, BaseException | None]:
        if self is None or (self.root or "").strip() == "":
            return 0, None
        keep: set[str] = set()
        for run_id in live_run_ids or []:
            id = safe_id(run_id)
            if id == "":
                continue
            keep.add(id)
            keep.add("persist-" + id)

        def match(name: str) -> bool:
            for prefix in keep:
                if name == prefix or name.startswith(prefix + "-"):
                    return False
            return True

        return await self.remove_matching(match)

    ReclaimExcept = reclaim_except

    async def remove_matching(self, match: Callable[[str], bool]) -> tuple[int, BaseException | None]:
        try:
            root = os.path.abspath(self.root)
        except OSError as exc:
            return 0, exc
        try:
            entries = list(os.scandir(root))
        except FileNotFoundError:
            return 0, None
        except OSError as exc:
            return 0, exc
        first: BaseException | None = None
        removed = 0
        for entry in entries:
            name = entry.name
            detached = name.startswith(RECLAIMED_WORKSPACE_PREFIX)
            if name == SANDBOX_LOCK_DIR or (name.startswith(".") and not detached):
                continue
            if not match(name):
                continue
            dir_path = os.path.join(root, name)
            try:
                rel = os.path.relpath(dir_path, root)
            except ValueError:
                continue
            if rel == "." or rel.startswith(".."):
                continue
            if not detached and self.workspace_in_use(name):
                continue
            try:
                if detached:
                    remove_workspace_tree(dir_path)
                else:
                    reclaim_workspace_tree(dir_path)
            except Exception as exc:
                if first is None:
                    first = exc
                continue
            removed += 1
        return removed, first

    removeMatching = remove_matching

    async def discard_run_dependency_cache(self, run_id: str) -> BaseException | None:
        return await discard_run_dependency_cache(self, run_id)

    DiscardRunDependencyCache = discard_run_dependency_cache

    async def reclaim_dependency_caches(
        self, live_run_ids: list[str], now: float | None = None
    ) -> BaseException | None:
        return await reclaim_dependency_caches(self, live_run_ids, now)

    ReclaimDependencyCaches = reclaim_dependency_caches


def _unlock_handle(handle: Any) -> None:
    if handle is None:
        return
    unlock_file(handle)
    try:
        handle.close()
    except OSError:
        pass


def new_manager(root: str) -> Manager:
    return Manager(root)


def new_manager_with_limit(root: str, concurrency: int) -> Manager:
    return Manager(root, concurrency)


NewManager = new_manager
NewManagerWithLimit = new_manager_with_limit
SandboxManager = Manager


def stale_sandbox_containers(found: dict[str, str], live_run_ids: list[str]) -> dict[str, str]:
    keep: set[str] = set()
    for run_id in live_run_ids or []:
        id = safe_id(run_id)
        if id != "":
            keep.add(id)
            keep.add("persist-" + id)
    stale: dict[str, str] = {}
    for container, workspace in (found or {}).items():
        if workspace not in keep:
            stale[container] = workspace
    return stale


staleSandboxContainers = stale_sandbox_containers


# ---------------------------------------------------------------------------
# ManagedSandbox
# ---------------------------------------------------------------------------


class ManagedSandbox:
    def __init__(
        self,
        sandbox: Any = None,
        slots: Any = None,
        lock: Any = None,
        ephemeral: bool = False,
        workspace: str = "",
        credentials: Any = None,
        **kwargs: Any,
    ) -> None:
        if sandbox is None and "Sandbox" in kwargs:
            sandbox = kwargs.pop("Sandbox")
        self.sandbox = sandbox
        self.slots = slots if slots is not None else asyncio.Semaphore(1)
        self.lock = lock
        self.ephemeral = ephemeral
        self._workspace = workspace or _sandbox_workspace_value(sandbox)
        self.credentials = credentials
        self.exec_mu = threading.Lock()
        self.credentials_mu = threading.RLock()
        self._once_lock = threading.Lock()
        self._once_done = False
        self._close_lock = threading.Lock()
        self._close_err: BaseException | None = None

    @property
    def workspace(self) -> CallablePath:
        return CallablePath(self._workspace)

    workspace_path = workspace

    def unwrap(self) -> Any:
        if self is None:
            return None
        return self.sandbox

    Unwrap = unwrap

    def driver(self) -> str:
        value = getattr(self.sandbox, "driver", None)
        if callable(value):
            try:
                return str(value() or "")
            except Exception:
                return ""
        if isinstance(value, str):
            return value
        return ""

    Driver = driver

    def id(self) -> str:
        value = getattr(self.sandbox, "id", None)
        if callable(value):
            try:
                return str(value() or "")
            except Exception:
                return ""
        if isinstance(value, str):
            return value
        return str(getattr(self.sandbox, "sandbox_id", "") or "")

    def isolation_env(self) -> dict[str, str] | None:
        src = self.sandbox
        method = getattr(src, "isolation_env", None)
        if not callable(method):
            method = getattr(src, "IsolationEnv", None)
        if callable(method):
            try:
                result = method()
                return dict(result) if result else ({} if result == {} else None)
            except Exception:
                return None
        value = getattr(src, "IsolationEnv", None)
        if isinstance(value, dict):
            return value
        return None

    IsolationEnv = isolation_env

    def git_discovery_ceiling(self) -> str:
        src = self.sandbox
        method = getattr(src, "git_discovery_ceiling", None)
        if not callable(method):
            method = getattr(src, "GitDiscoveryCeiling", None)
        if callable(method):
            try:
                return str(method() or "")
            except Exception:
                return ""
        return ""

    GitDiscoveryCeiling = git_discovery_ceiling

    async def close(self, ctx: Any = None) -> BaseException | None:
        with self._once_lock:
            if self._once_done:
                return None
            self._once_done = True
        err: BaseException | None = None
        try:
            closer = getattr(self.sandbox, "close", None)
            if not callable(closer):
                closer = getattr(self.sandbox, "Close", None)
            if callable(closer):
                result = closer(ctx)
                result = await maybe_await(result)
                if isinstance(result, BaseException):
                    err = result
        except BaseException as exc:
            err = exc
        if self.ephemeral and self._workspace:
            try:
                remove_workspace_tree(self._workspace)
            except Exception:
                pass
        try:
            _unlock_handle(self.lock)
        except Exception:
            pass
        with self._close_lock:
            self._close_err = err
        return err

    Close = close

    def detach(self) -> None:
        with self._once_lock:
            if self._once_done:
                return
            self._once_done = True
        try:
            _unlock_handle(self.lock)
        except Exception:
            pass

    Detach = detach

    async def recreate(self, ctx: Any) -> BaseException | None:
        method = getattr(self.sandbox, "recreate", None)
        if not callable(method):
            method = getattr(self.sandbox, "Recreate", None)
        if callable(method):
            result = method(ctx)
            result = await maybe_await(result)
            if isinstance(result, BaseException):
                return result
        return None

    Recreate = recreate

    async def bind_workspace(self, ctx: Any) -> BaseException | None:
        method = getattr(self.sandbox, "bind_workspace", None)
        if not callable(method):
            method = getattr(self.sandbox, "BindWorkspace", None)
        if callable(method):
            result = method(ctx)
            result = await maybe_await(result)
            if isinstance(result, BaseException):
                return result
            return None
        return await self.recreate(ctx)

    BindWorkspace = bind_workspace

    def set_credentials(self, credentials: Any) -> None:
        with self.credentials_mu:
            self.credentials = credentials

    SetCredentials = set_credentials

    def credential_snapshot(self) -> Any:
        with self.credentials_mu:
            return self.credentials

    CredentialSnapshot = credential_snapshot

    async def exec(self, ctx: Any, command: CommandSpec, sink: Any = None) -> tuple[str, BaseException | None]:
        slot = self.slots
        if slot is not None:
            if ctx is not None:
                while True:
                    if _ctx_cancelled(ctx):
                        return "", _ctx_reason(ctx)
                    try:
                        await asyncio.wait_for(slot.acquire(), timeout=0.05)
                        break
                    except TimeoutError:
                        continue
            else:
                await slot.acquire()
        try:
            with self.credentials_mu:
                snapshot = self.credentials
            credentials = copy.copy(snapshot)
            command, close_git, err = await prepare_run_git_binding(ctx, self.sandbox, command, credentials)
            if err is not None:
                return "", err
            stop_ssh: Callable[[], None] = lambda: None
            try:
                if getattr(credentials, "git_http_credentials", None):
                    try:
                        credentials.git_http_hosts = run_git_hosts(credentials)
                    except Exception:
                        pass
                # Binding refreshes workspace config and prepares Runner helpers before
                # parallel branches execute their commands.
                self.exec_mu.acquire()
                try:
                    bound, bind_err = await _bind_command_checked(
                        ctx, self.sandbox, self._workspace, command, credentials
                    )
                finally:
                    self.exec_mu.release()
                if bind_err is not None:
                    return "", bind_err
                stop_ssh, ssh_err = await bind_command_git_ssh(
                    ctx, self.sandbox, self._workspace, bound, credentials
                )
                if ssh_err is not None:
                    return "", ssh_err
                out, run_err = await _exec_underlying(
                    self.sandbox, ctx, bound, run_git_event_sink(sink, credentials)
                )
                return redact_run_git_secrets(str(out or ""), credentials), run_err
            finally:
                try:
                    result = stop_ssh()
                    await maybe_await(result)
                except Exception:
                    pass
                await scrub_run_git_credentials(ctx, self.sandbox, self._workspace, command, credentials)
                try:
                    result = close_git()
                    await maybe_await(result)
                except Exception:
                    pass
        finally:
            if slot is not None:
                slot.release()

    Exec = exec

    def __getattr__(self, name: str) -> Any:
        # Transparent forwarding to the driver sandbox for driver-specific helpers.
        sandbox = self.__dict__.get("sandbox")
        if sandbox is None:
            raise AttributeError(name)
        return getattr(sandbox, name)


managedSandbox = ManagedSandbox


async def _bind_command_checked(
    ctx: Any, sandbox: Any, workspace: str, command: Any, credentials: Any
) -> tuple[Any, BaseException | None]:
    from .command_binding import bind_command

    try:
        bound = await maybe_await(bind_command(ctx, sandbox, workspace, command, credentials))
        return bound, None
    except BaseException as exc:
        return command, exc


async def _exec_underlying(sandbox: Any, ctx: Any, command: Any, sink: Any) -> tuple[str, BaseException | None]:
    method = getattr(sandbox, "exec", None)
    if not callable(method):
        method = getattr(sandbox, "Exec", None)
    try:
        result = await maybe_await(method(ctx, command, sink))
    except BaseException as exc:
        return "", exc
    if isinstance(result, tuple) and len(result) == 2:
        out, err = result
        return str(out or ""), err
    return str(result or ""), None


def _sandbox_workspace_value(sandbox: Any) -> str:
    if sandbox is None:
        return ""
    value = getattr(sandbox, "workspace", None)
    if callable(value):
        try:
            return str(value() or "")
        except Exception:
            return ""
    if isinstance(value, str):
        return value
    value = getattr(sandbox, "_workspace", "")
    return str(value or "")


def sandbox_isolation_env(sb: Any) -> dict[str, str] | None:
    if sb is None:
        return None
    method = getattr(sb, "isolation_env", None)
    if not callable(method):
        method = getattr(sb, "IsolationEnv", None)
    if callable(method):
        try:
            result = method()
            if callable(result):
                result = result()
            return result if isinstance(result, dict) else None
        except Exception:
            return None
    value = getattr(sb, "environment", None)
    if isinstance(value, dict):
        return value
    return None


sandboxIsolationEnv = sandbox_isolation_env


def sandbox_git_ceiling(sb: Any) -> str:
    if sb is None:
        return ""
    method = getattr(sb, "git_discovery_ceiling", None)
    if not callable(method):
        method = getattr(sb, "GitDiscoveryCeiling", None)
    if callable(method):
        try:
            return str(method() or "")
        except Exception:
            return ""
    return ""


sandboxGitCeiling = sandbox_git_ceiling


async def create_driver_sandbox(
    ctx: Any,
    kind: str,
    id: str,
    workspace: str,
    profile: Any,
    requirements: Any,
    dockerfile: Any,
) -> tuple[Any, BaseException | None]:
    driver = str(getattr(profile, "driver", "") or "").strip()
    if driver in ("", "local"):
        from .sandbox_local import LocalSandbox

        return (
            LocalSandbox(
                id=id,
                workspace=workspace,
                environment=dict(getattr(profile, "environment", None) or {}),
            ),
            None,
        )
    if driver == "seatbelt":
        return create_seatbelt(id, workspace, profile, requirements)
    if driver == "bwrap":
        return create_bwrap(id, workspace, profile, requirements)
    if driver == "docker":
        from .sandbox_docker import create_docker

        return await maybe_await(create_docker(ctx, id, workspace, profile, requirements, dockerfile))
    from .managed_files import go_quote

    return None, RuntimeError(f"unsupported {kind} driver {go_quote(driver)}")


createDriverSandbox = create_driver_sandbox

_ = Sandbox

__all__ = [
    "SANDBOX_LOCK_DIR",
    "CallablePath",
    "CommandEnvironment",
    "ManagedSandbox",
    "Manager",
    "NewManager",
    "NewManagerWithLimit",
    "SandboxManager",
    "WithCommandEnvironment",
    "bindCommandGitSSH",
    "bindRunnerLoginLease",
    "bind_command_git_ssh",
    "bind_runner_login_lease",
    "command_environment",
    "createDriverSandbox",
    "create_driver_sandbox",
    "managedSandbox",
    "new_manager",
    "new_manager_with_limit",
    "prepareRunGitBinding",
    "prepare_run_git_binding",
    "reclaimWorkspacePrefix",
    "redactRunGitSecrets",
    "redact_run_git_secrets",
    "runGitEventSink",
    "runGitHosts",
    "run_git_event_sink",
    "run_git_hosts",
    "sandboxGitCeiling",
    "sandboxIsolationEnv",
    "sandboxLockDir",
    "sandbox_git_ceiling",
    "sandbox_isolation_env",
    "scrubRunGitCredentials",
    "scrub_run_git_credentials",
    "staleSandboxContainers",
    "stale_sandbox_containers",
    "with_command_environment",
]