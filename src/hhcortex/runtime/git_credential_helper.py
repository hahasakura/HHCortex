"""Workspace Git credential helper and CLI shims.

The helper only answers
``get`` against the turn's session gateway and never persists tokens.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from .managed_files import clean_native, to_slash

SESSION_GATEWAY_ENV = "AGENTFLOW_SESSION_GATEWAY"
GIT_HOSTS_ENV = "AGENTFLOW_GIT_HOSTS"
GIT_CREDENTIAL_METHOD = "agentflow/gitCredential"
GIT_SSH_AGENT_RELAY_COMMAND = "--git-ssh-agent-relay"

SessionGatewayEnv = SESSION_GATEWAY_ENV
GitHostsEnv = GIT_HOSTS_ENV
gitCredentialMethod = GIT_CREDENTIAL_METHOD


def run_git_helper_cli(
    args: list[str],
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
) -> int | None:
    """Dispatch hidden helper subcommands; returns None when unrecognized."""
    if not args:
        return None
    command = args[0]
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    if command == "git-credential":
        return git_credential_main(args[1:], stdin, stdout, stderr)
    if command == "cli-shim":
        return cli_shim_main(args[1:])
    if command == "git-workspace":
        from .git_workspace_http import workspace_git_main

        return workspace_git_main(args[1:])
    if command == "git-remote-http":
        from .git_workspace_http import workspace_git_http_main

        return workspace_git_http_main(args[1:])
    if command == GIT_SSH_AGENT_RELAY_COMMAND:
        if len(args) != 2:
            print("usage: agentflow --git-ssh-agent-relay <dir>", file=stderr)
            return 2
        try:
            from hhcortex import gitwork

            gitwork.run_ssh_agent_relay(args[1], stdin, stdout)
        except Exception as exc:
            print(str(exc), file=stderr)
            return 1
        return 0
    return None


def _read_text(stream: Any, limit: int = 64 << 10) -> bytes:
    if isinstance(stream, (bytes, bytearray)):
        return bytes(stream)[:limit]
    if isinstance(stream, str):
        return stream.encode("utf-8")[:limit]
    try:
        data = stream.read(limit)
    except Exception:
        return b""
    if isinstance(data, str):
        data = data.encode("utf-8")
    return bytes(data or b"")


def read_git_credential_attrs(stream: Any) -> dict[str, str]:
    attributes: dict[str, str] = {}
    raw = _read_text(stream, 64 << 10)
    text = raw.decode("utf-8", "replace")
    for line in text.splitlines():
        if line == "":
            break
        if "=" in line:
            key, value = line.split("=", 1)
            attributes[key] = value
    return attributes


def _write(stream: Any, text: str) -> None:
    try:
        stream.write(text)
    except TypeError:
        stream.write(text.encode("utf-8"))


def git_credential_main(args: list[str], stdin: Any, stdout: Any, stderr: Any) -> int:
    if len(args) != 1:
        _write(stderr, "usage: agentflow git-credential <get|store|erase>\n")
        return 2
    attrs = read_git_credential_attrs(stdin)
    protocol = attrs.get("protocol", "")
    if args[0] != "get" or attrs.get("host", "") == "" or protocol not in ("https", "http"):
        return 0
    if protocol == "http":
        from .git_workspace_http import (
            WORKSPACE_GIT_HTTP_ORIGIN_ENV,
            WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV,
            workspace_plain_http_host,
        )

        scope = workspace_plain_http_host(attrs["host"])
        if scope == "" or (
            scope != os.environ.get(WORKSPACE_GIT_HTTP_ORIGIN_ENV, "")
            and os.environ.get(WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV, "") != "1"
        ):
            return 0
    try:
        reply = request_git_credential(None, protocol, attrs["host"], "git")
    except Exception as exc:
        _write(stderr, "agentflow: " + str(exc) + "\n")
        return 0
    if reply.password == "" or any(ch in (reply.username + reply.password) for ch in "\r\n\x00"):
        return 0
    _write(stdout, f"username={reply.username}\npassword={reply.password}\n")
    if reply.password_expiry_utc > 0:
        _write(stdout, f"password_expiry_utc={reply.password_expiry_utc}\n")
    return 0


class GitCredentialReply:
    def __init__(self, username: str = "", password: str = "", password_expiry_utc: int = 0, platform: str = "") -> None:
        self.username = username
        self.password = password
        self.password_expiry_utc = password_expiry_utc
        self.platform = platform


class _NoProxyHandler(urllib.request.ProxyHandler):
    def __init__(self) -> None:
        super().__init__({})


def request_git_credential(ctx: Any, protocol: str, host: str, caller: str) -> GitCredentialReply:
    gateway = os.environ.get(SESSION_GATEWAY_ENV, "").strip()
    if gateway == "":
        raise RuntimeError("not running in a HHCortex workspace turn")
    body = json.dumps(
        {
            "id": 1,
            "jsonrpc": "2.0",
            "method": GIT_CREDENTIAL_METHOD,
            "params": {"caller": caller, "host": host, "protocol": protocol},
        },
        separators=(",", ":"),
    ).encode("utf-8")
    req = urllib.request.Request(
        gateway,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    opener = urllib.request.build_opener(_NoProxyHandler())
    try:
        with opener.open(req, timeout=30) as response:
            status = response.status
            raw = response.read((64 << 10) + 1)[: 64 << 10]
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"session gateway answered HTTP {exc.code}; the turn may have ended"
        ) from exc
    except Exception as exc:
        raise RuntimeError(f"session gateway unreachable: {exc}") from exc
    if status != 200:
        raise RuntimeError(f"session gateway answered HTTP {status}; the turn may have ended")
    try:
        envelope = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"invalid session gateway reply: {exc}") from exc
    if not isinstance(envelope, dict):
        raise RuntimeError("invalid session gateway reply: malformed envelope")
    error = envelope.get("error")
    if error is not None:
        if isinstance(error, dict):
            raise RuntimeError(str(error.get("message") or ""))
        raise RuntimeError(str(error))
    result = envelope.get("result") or {}
    if not isinstance(result, dict):
        result = {}
    return GitCredentialReply(
        username=str(result.get("username") or ""),
        password=str(result.get("password") or ""),
        password_expiry_utc=int(result.get("password_expiry_utc") or 0),
        platform=str(result.get("platform") or ""),
    )


def cli_shim_main(args: list[str]) -> int:
    if not args or args[0] not in ("gh", "glab"):
        print("usage: agentflow cli-shim <gh|glab> [args...]", file=sys.stderr)
        return 2
    name, rest = args[0], args[1:]
    self_path = sys.argv[0] if sys.argv else ""
    try:
        real = look_path_skipping(name, os.path.dirname(os.path.abspath(self_path)), os.environ.get("PATH", ""))
    except FileNotFoundError:
        print(
            f"{name}: command not found in this workspace; install it or call the platform API with a token "
            "from `git credential fill`",
            file=sys.stderr,
        )
        return 127
    env = [f"{key}={value}" for key, value in os.environ.items()]
    host = cli_shim_host(name, rest, os.environ.get, origin_remote)
    if host != "":
        try:
            reply = request_git_credential(None, "https", host, name)
        except Exception as exc:
            print(f"agentflow: no platform token for {host}: {exc}", file=sys.stderr)
        else:
            if reply.password != "":
                env = cli_shim_env(name, host, reply.password, env)
    env_dict = {}
    for item in env:
        key, value = item.split("=", 1)
        env_dict[key] = value
    try:
        os.execvpe(real, [name, *rest], env_dict)
    except OSError as exc:
        print(f"{name}: {exc}", file=sys.stderr)
        return 126
    return 0


def look_path_skipping(name: str, skip: str, path: str) -> str:
    skip_clean = clean_native(skip) if skip else "."
    for directory in (path or "").split(os.pathsep):
        clean = clean_native(directory) if directory else "."
        if directory == "" or clean == skip_clean or to_slash(clean).endswith("/.agentflow/runtime/bin"):
            continue
        candidate = os.path.join(directory, name)
        try:
            info = os.stat(candidate)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) & 0o111 != 0:
            return candidate
    raise FileNotFoundError("executable file not found in $PATH")


def cli_shim_host(
    name: str,
    args: list[str],
    getenv: Callable[[str], str],
    origin: Callable[[], str],
) -> str:
    variables: list[str] = ["GH_HOST"]
    fallback = "github.com"
    if name == "glab":
        variables = ["GITLAB_HOST", "GL_HOST"]
        fallback = "gitlab.com"
    for key in variables:
        host = cli_host_scope(getenv(key) or "")
        if host != "":
            return host
    value = cli_flag_value(args, "--hostname", "")
    if value != "":
        return cli_host_scope(value)
    repo = cli_flag_value(args, "--repo", "-R")
    if repo != "":
        host = cli_repo_host(repo)
        if host != "":
            return host
    host = remote_host(origin() or "")
    if host != "":
        return host
    return fallback


def cli_host_scope(raw: str) -> str:
    if raw is None:
        return ""
    value = str(raw).strip()
    if value == "":
        return ""
    try:
        from hhcortex.gitwork import https_host_scope

        result = https_host_scope(value)
        if isinstance(result, tuple):
            host, err = result[0], result[1] if len(result) > 1 else None
            return "" if err else str(host or "")
        return str(result or "")
    except Exception:
        pass
    if "://" in value:
        from urllib.parse import urlsplit

        try:
            parsed = urlsplit(value)
        except ValueError:
            return ""
        if not parsed.netloc:
            return ""
        return parsed.netloc.lower()
    # Bare host[:port][/path]
    host = value.split("/", 1)[0]
    if host == "" or any(ch.isspace() for ch in host) or "@" in host:
        return ""
    lower = host.lower()
    if ":" in lower and not lower.startswith("["):
        lower = lower.split(":", 1)[0]
    return lower


def cli_flag_value(args: list[str], long: str, short: str) -> str:
    for index, arg in enumerate(args):
        if arg == "--":
            break
        for flag in (long, short):
            if flag == "":
                continue
            if arg == flag and index + 1 < len(args):
                return args[index + 1]
            prefix = flag + "="
            if arg.startswith(prefix):
                return arg[len(prefix):]
    return ""


def cli_repo_host(repo: str) -> str:
    if "://" in repo:
        from urllib.parse import urlsplit

        try:
            parsed = urlsplit(repo)
        except ValueError:
            return ""
        if not parsed.hostname and not parsed.netloc:
            return ""
        return cli_host_scope("https://" + parsed.netloc)
    parts = repo.split("/")
    if len(parts) >= 3 and ("." in parts[0] or parts[0].startswith("[")):
        return cli_host_scope(parts[0])
    return ""


def remote_host(remote: str) -> str:
    if not remote:
        return ""
    try:
        from hhcortex.gitwork import https_remote_host, parse_ssh_remote
    except ImportError:
        https_remote_host = parse_ssh_remote = None
    if https_remote_host is not None:
        result = https_remote_host(remote)
        if isinstance(result, tuple):
            host, ok = (result[0], result[1]) if len(result) > 1 else (result[0], bool(result[0]))
            if ok:
                return str(host)
        elif result:
            return str(result)
    else:
        from urllib.parse import urlsplit

        if remote.startswith(("http://", "https://")):
            try:
                return cli_host_scope(urlsplit(remote).netloc)
            except ValueError:
                pass
    if parse_ssh_remote is not None:
        try:
            parsed = parse_ssh_remote(remote)
        except Exception:
            return ""
        if isinstance(parsed, tuple):
            if len(parsed) > 1 and parsed[1] is not None and not isinstance(parsed[1], str):
                return ""
            if parsed and isinstance(parsed[0], str):
                return cli_host_scope(parsed[0])
            return ""
        host = getattr(parsed, "host", "")
        return cli_host_scope(str(host or ""))
    return ""


def origin_remote() -> str:
    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or b"").decode("utf-8", "replace").strip()


def cli_shim_env(name: str, host: str, token: str, env: Any) -> Any:
    values: dict[str, str] = {}
    if name == "glab":
        values["GITLAB_TOKEN"] = token
        values["GITLAB_HOST"] = "https://" + host
    elif host == "github.com":
        values["GH_TOKEN"] = token
    else:
        values["GH_ENTERPRISE_TOKEN"] = token
        values["GH_HOST"] = host
    if isinstance(env, Mapping):
        out = {key: value for key, value in env.items() if key not in values}
        out.update(values)
        return out
    out_list: list[str] = []
    for item in env or []:
        key = item.split("=", 1)[0]
        if key not in values:
            out_list.append(item)
    for key in sorted(values):
        out_list.append(key + "=" + values[key])
    return out_list


_ = shutil

__all__ = [
    "GIT_CREDENTIAL_METHOD",
    "GIT_HOSTS_ENV",
    "GIT_SSH_AGENT_RELAY_COMMAND",
    "SESSION_GATEWAY_ENV",
    "GitCredentialReply",
    "GitHostsEnv",
    "SessionGatewayEnv",
    "cli_flag_value",
    "cli_host_scope",
    "cli_repo_host",
    "cli_shim_env",
    "cli_shim_host",
    "cli_shim_main",
    "gitCredentialMethod",
    "git_credential_main",
    "look_path_skipping",
    "origin_remote",
    "read_git_credential_attrs",
    "remote_host",
    "request_git_credential",
    "run_git_helper_cli",
]