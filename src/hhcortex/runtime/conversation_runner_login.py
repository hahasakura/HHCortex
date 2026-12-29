"""Stage the runner's native CLI login for isolated conversation homes."""

from __future__ import annotations

import os
import stat
import tempfile
from dataclasses import dataclass
from typing import Any

from .agent_cli import (
    AGENT_CLI_HOST_ENV,
    AgentCLIHome,
    is_agent_cli,
    open_agent_cli_home,
    workspace_agent_cli_home,
)
from .core import BIND_AGENT_CLI, BIND_CLAUDE_CODE, BIND_CODEX

ANTIGRAVITY_TOKEN_FILE = "antigravity-oauth-token"


@dataclass
class ConversationLoginSpec:
    label: str
    dir: str
    file: str
    config_env: str
    binding: str


def runner_login_spec(provider: str) -> ConversationLoginSpec | None:
    if provider == "codex":
        return ConversationLoginSpec("Codex", ".codex", "auth.json", "CODEX_HOME", BIND_CODEX)
    if provider == "claude-code":
        return ConversationLoginSpec("Claude Code", ".claude", ".credentials.json", "CLAUDE_CONFIG_DIR", BIND_CLAUDE_CODE)
    if provider == "agy":
        return ConversationLoginSpec(
            "Antigravity", ".gemini/antigravity-cli", ANTIGRAVITY_TOKEN_FILE, "", BIND_AGENT_CLI
        )
    return None


def _remove_login_file(root: Any, rel: str) -> None:
    path = os.path.join(root.path, rel.replace("/", os.sep))
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        # Removing a planted symlink unlinks the link without following it.
        os.unlink(path)
        return
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"not a regular file: {rel}")
    os.unlink(path)


def _read_root_login_file(root: Any, rel: str) -> bytes:
    path = os.path.join(root.path, rel.replace("/", os.sep))
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > (1 << 20):
        raise ValueError("invalid login file")
    with open(path, "rb") as handle:
        data = handle.read((1 << 20) + 1)
    if len(data) > (1 << 20):
        raise ValueError("invalid login file")
    import json

    try:
        json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise ValueError("invalid login file") from exc
    return data


def read_runner_login_file(directory: str, name: str) -> bytes:
    if directory == "":
        raise FileNotFoundError(directory)
    path = os.path.join(directory, name)
    info = os.stat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_size > (1 << 20):
        raise ValueError("invalid login file")
    with open(path, "rb") as handle:
        data = handle.read((1 << 20) + 1)
    if len(data) > (1 << 20):
        raise ValueError("invalid login file")
    import json

    try:
        json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise ValueError("invalid login file") from exc
    return data


def _parse_antigravity_login(data: bytes) -> dict[str, Any]:
    import json

    if len(data) > (1 << 20):
        raise ValueError("invalid Antigravity login")
    try:
        parsed = json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise ValueError("invalid Antigravity login") from exc
    if not isinstance(parsed, dict):
        raise ValueError("invalid Antigravity login")
    token = parsed.get("token")
    if not isinstance(token, dict) or not isinstance(token.get("refresh_token"), str) or token["refresh_token"] == "":
        raise ValueError("invalid Antigravity login")
    return parsed


def _antigravity_uses_file_storage() -> bool:
    for key in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "WSL_DISTRO_NAME", "WSL_INTEROP"):
        if os.environ.get(key, "") != "":
            return True
    if os.name == "posix" and os.uname().sysname == "Linux" if hasattr(os, "uname") else False:
        if os.environ.get("DBUS_SESSION_BUS_ADDRESS", "") == "":
            return True
        for path in ("/.dockerenv", "/run/.containerenv"):
            if os.path.exists(path):
                return True
    return False


def _read_antigravity_runner_login() -> tuple[bytes, Any]:
    if not _antigravity_uses_file_storage():
        raise OSError("cannot read Antigravity system credentials")
    base = os.path.expanduser("~")
    directory = os.path.join(base, ".gemini", "antigravity-cli")
    original = read_runner_login_file(directory, ANTIGRAVITY_TOKEN_FILE)
    parsed = _parse_antigravity_login(original)
    original_refresh = parsed["token"]["refresh_token"]

    def keep(refreshed: bytes) -> None:
        if refreshed == original:
            return
        try:
            updated = _parse_antigravity_login(refreshed)
        except ValueError as exc:
            raise ValueError("refreshed Antigravity login belongs to a different account") from exc
        if updated.get("auth_method") != parsed.get("auth_method") or updated["token"]["refresh_token"] != original_refresh:
            raise ValueError("refreshed Antigravity login belongs to a different account")
        try:
            current = read_runner_login_file(directory, ANTIGRAVITY_TOKEN_FILE)
        except Exception:
            return
        if current != original:
            return
        _replace_runner_login_file(directory, ANTIGRAVITY_TOKEN_FILE, original, refreshed)

    return original, keep


def _replace_runner_login_file(config_dir: str, name: str, original: bytes, refreshed: bytes) -> None:
    if config_dir == "":
        return
    try:
        current = read_runner_login_file(config_dir, name)
    except Exception:
        return
    if current != original:
        return
    path = os.path.join(config_dir, name)
    fd, tmp_path = tempfile.mkstemp(prefix="." + name + ".refresh-", dir=config_dir)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(refreshed)
        try:
            current = read_runner_login_file(config_dir, name)
        except Exception:
            return
        if current != original:
            return
        os.replace(tmp_path, path)
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def _write_back_refreshed_login(root: Any, login: ConversationLoginSpec, original: bytes) -> None:
    try:
        refreshed = _read_root_login_file(root, login.file)
    except Exception:
        return
    if refreshed == original:
        return
    raise ValueError("sandbox login changes cannot replace Runner credentials")


def _try_refresh_lease(login: ConversationLoginSpec, config_dir: str, data: bytes, docker: bool) -> Any:
    try:
        from . import runner_login_lease as lease_module  # type: ignore[attr-defined]
        from . import runner_login_manager as manager_module  # type: ignore[attr-defined]
    except ImportError:
        return None
    source_fn = getattr(manager_module, "file_runner_login_source", None)
    parse_fn = getattr(manager_module, "parse_runner_oauth", None)
    lease_fn = getattr(lease_module, "new_runner_login_lease", None)
    logins = getattr(manager_module, "NATIVE_RUNNER_LOGINS", getattr(manager_module, "native_runner_logins", None))
    if source_fn is None or parse_fn is None or lease_fn is None:
        return None
    try:
        source = source_fn(login, config_dir)
        provider = getattr(source, "provider", None) or (source.get("provider") if isinstance(source, dict) else None)
        if provider is None:
            provider = manager_module.file_runner_login_source(login, config_dir)
        parse_fn(provider, data)
    except Exception:
        return "incomplete" if _looks_incomplete_oauth(data) else None
    try:
        lease = lease_fn(logins, source, docker)
    except Exception as exc:
        raise ValueError(f"执行机器上的 {login.label} 登录暂时无法续期：{exc}") from exc
    return lease


def _looks_incomplete_oauth(data: bytes) -> bool:
    import json

    try:
        parsed = json.loads(data.decode("utf-8", errors="replace"))
    except ValueError:
        return False
    if not isinstance(parsed, dict):
        return False
    tokens = parsed.get("tokens")
    claude = parsed.get("claudeAiOauth")
    codex_refresh = isinstance(tokens, dict) and bool(tokens.get("refresh_token"))
    claude_refresh = isinstance(claude, dict) and bool(claude.get("refreshToken"))
    return bool(codex_refresh or claude_refresh)


def prepare_conversation_runner_login(
    root: str, login: ConversationLoginSpec, enabled: bool, docker: bool = False
) -> tuple[Any, dict[str, str] | None]:
    return prepare_runner_login(AgentCLIHome(root, "home"), login, enabled, docker)


def prepare_runner_login(
    home: AgentCLIHome, login: ConversationLoginSpec, enabled: bool, docker: bool = False
) -> tuple[Any, dict[str, str] | None]:
    home = AgentCLIHome(home.base, os.path.join(home.rel, login.dir))
    target = open_agent_cli_home(home)
    try:
        _remove_login_file(target, login.file)
        if not enabled:
            return None, None
        if login.binding == BIND_CLAUDE_CODE:
            oauth_token = (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
            if oauth_token != "":
                return None, {"CLAUDE_CODE_OAUTH_TOKEN": oauth_token}
        config_dir = (os.environ.get(login.config_env) or "").strip() if login.config_env else ""
        if config_dir == "":
            try:
                base = os.path.expanduser("~")
            except Exception:
                base = ""
            if base != "" and base != "~":
                config_dir = os.path.join(base, login.dir)
        keep_antigravity = None
        try:
            if login.binding == BIND_AGENT_CLI:
                data, keep_antigravity = _read_antigravity_runner_login()
            else:
                data = read_runner_login_file(config_dir, login.file)
        except Exception as exc:
            raise ValueError(
                f"执行机器上的 {login.label} 本机登录态不可用，请检查 Runner 账户的 CLI 登录"
            ) from exc
        lease = None
        if login.binding in (BIND_CODEX, BIND_CLAUDE_CODE):
            result = _try_refresh_lease(login, config_dir, data, docker)
            if result == "incomplete":
                raise ValueError(f"执行机器上的 {login.label} OAuth 凭证不完整，请重新登录 CLI")
            lease = result
            if lease is not None:
                try:
                    credential = lease.credential()
                    target.write_file(login.file, credential, 0o600)
                except Exception:
                    close = getattr(lease, "close", None)
                    if callable(close):
                        close()
                    raise

                def lease_cleanup() -> None:
                    try:
                        close = getattr(lease, "close", None)
                        if callable(close):
                            close()
                    finally:
                        reopened = open_agent_cli_home(home)
                        try:
                            _remove_login_file(reopened, login.file)
                        finally:
                            reopened.close()

                env = lease.environment()
                return lease_cleanup, env if isinstance(env, dict) else {}
            if _looks_incomplete_oauth(data):
                raise ValueError(f"执行机器上的 {login.label} OAuth 凭证不完整，请重新登录 CLI")

        def cleanup() -> None:
            reopened = open_agent_cli_home(home)
            try:
                try:
                    if keep_antigravity is not None:
                        try:
                            refreshed = _read_root_login_file(reopened, login.file)
                            keep_antigravity(refreshed)
                        except Exception:
                            pass
                    else:
                        try:
                            _write_back_refreshed_login(reopened, login, data)
                        except Exception:
                            pass
                finally:
                    try:
                        _remove_login_file(reopened, login.file)
                    except FileNotFoundError:
                        pass
            finally:
                reopened.close()

        try:
            target.write_file(login.file, data, 0o600)
        except Exception as exc:
            raise ValueError(f"无法准备 {login.label} 的本机登录态") from exc
        if login.binding == BIND_AGENT_CLI:
            env = {"SSH_CONNECTION": "127.0.0.1 0 127.0.0.1 0"}
            for key in AGENT_CLI_HOST_ENV:
                env[key] = ""
            try:
                target.write_file("settings.json", b"{}", 0o600)
            except Exception as exc:
                raise ValueError("无法准备 Antigravity 的账号登录配置") from exc
            return cleanup, env
        return cleanup, None
    finally:
        target.close()


def _sandbox_driver(sandbox: Any) -> str:
    method = getattr(sandbox, "driver", None)
    if callable(method):
        try:
            return str(method() or "")
        except Exception:
            pass
    if isinstance(method, str):
        return method
    return ""


def prepare_runner_sandbox_login(
    sandbox: Any, provider: str, run_id: str, node_id: str
) -> tuple[dict[str, str] | None, Any]:
    import hashlib

    login = runner_login_spec(provider)
    if login is None:
        return None, None
    scope = hashlib.sha256((run_id + "\x00" + node_id).encode("utf-8")).digest()
    home = workspace_agent_cli_home(
        sandbox.workspace(), f"{provider}-login-{scope[:12].hex()}"
    )
    docker = _sandbox_driver(sandbox) == "docker"
    cleanup, env = prepare_runner_login(home, login, True, docker)
    if env is None:
        env = {}
    home_path = home.path()
    if docker:
        home_path = "/workspace/" + home.rel.replace(os.sep, "/")
    env["HOME"] = home_path
    if login.config_env != "":
        env[login.config_env] = (home_path.rstrip("/") + "/" + login.dir).replace("//", "/")
    return env, cleanup


def prepare_runner_agent_cli_login(sandbox: Any, command: Any) -> tuple[dict[str, str], Any]:
    provider = getattr(command, "provider", "")
    login = runner_login_spec(provider)
    if login is None or not is_agent_cli(provider):
        raise ValueError("该 CLI 不支持使用执行机器的本机登录")
    from .command_binding import private_home_name

    name = private_home_name(command)
    workspace = sandbox.workspace()
    home = workspace_agent_cli_home(workspace, name)
    cleanup, env = prepare_runner_login(home, login, True)
    if env is None:
        env = {}
    try:
        from .command_binding import _private_home_paths

        _host_home, home_env = _private_home_paths(sandbox, workspace, command)
    except Exception:
        home_env = home.path()
    env["HOME"] = home_env
    from .materialize import ensure_control_directory

    tmp = ensure_control_directory(workspace, "tmp", name)
    env["TMPDIR"] = tmp
    if _sandbox_driver(sandbox) == "docker":
        env["TMPDIR"] = f"/workspace/.agentflow/tmp/{name}"
    return env, cleanup