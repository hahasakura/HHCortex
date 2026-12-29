"""Workspace Git shims that scope plain-HTTP credentials to one origin."""

from __future__ import annotations

import os
import sys
from urllib.parse import urlsplit

from .command_binding import GIT_HOSTS_ENV

WORKSPACE_GIT_HTTP_BIN = "http-bin"
WORKSPACE_GIT_HTTP_ORIGIN_ENV = "AGENTFLOW_GIT_HTTP_ORIGIN"
WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV = "AGENTFLOW_GIT_HTTP_SYSTEM_GIT"

workspaceGitHTTPBin = WORKSPACE_GIT_HTTP_BIN
workspaceGitHTTPOriginEnv = WORKSPACE_GIT_HTTP_ORIGIN_ENV
workspaceGitHTTPSystemGitEnv = WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV


def workspace_git_distribution_path() -> str:
    """Return the runner distribution directory beside the executable."""
    self_path = sys.executable or sys.argv[0]
    if not self_path:
        raise RuntimeError("executable path unavailable")
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(self_path))), "distribution")


def workspace_plain_http_host(authority: str) -> str:
    """Host whose plain-HTTP credentials are scoped for this turn."""
    try:
        from hhcortex.gitwork.https_host import git_credential_scope
    except ImportError:
        return ""
    scope, ok = git_credential_scope("http", authority)
    if not ok:
        return ""
    hosts = "," + os.environ.get(GIT_HOSTS_ENV, "") + ","
    if "," + scope + "=other," in hosts:
        return scope
    return ""


def _host_with_port(remote: str) -> tuple[str, bool]:
    try:
        parts = urlsplit(remote)
    except ValueError:
        return "", False
    if parts.scheme != "http":
        return "", False
    host = parts.hostname or ""
    if not host:
        return "", False
    if ":" in host:
        host = "[" + host + "]"
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    return host, True


def workspace_git_main(args: list[str]) -> int:
    """Run installed Git with the managed exec path (``git-workspace``)."""
    try:
        installed = workspace_git_distribution_path()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 126
    try:
        from hhcortex.gitwork import with_env_value
    except ImportError:
        with_env_value = None
    env = [f"{k}={v}" for k, v in os.environ.items()]
    if with_env_value is not None:
        env = with_env_value(env, "GIT_EXEC_PATH", os.path.join(installed, "exec"))
    else:
        env = _set_env(env, "GIT_EXEC_PATH", os.path.join(installed, "exec"))
    return exec_workspace_git(os.path.join(installed, "git"), args, env)


def workspace_git_http_main(args: list[str]) -> int:
    """Run installed ``git-remote-http`` with origin-bound plain HTTP."""
    try:
        installed = workspace_git_distribution_path()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 126
    env = [f"{k}={v}" for k, v in os.environ.items()]
    env = _set_env(env, WORKSPACE_GIT_HTTP_ORIGIN_ENV, "")
    if args:
        remote = args[-1]
        authority, ok = _host_with_port(remote)
        if ok:
            scope = workspace_plain_http_host(authority)
            if scope != "":
                try:
                    from hhcortex.gitwork import with_plain_http_redirects_disabled
                except ImportError:
                    with_plain_http_redirects_disabled = None
                if with_plain_http_redirects_disabled is not None:
                    env = with_plain_http_redirects_disabled(env, remote)
                env = _set_env(env, WORKSPACE_GIT_HTTP_ORIGIN_ENV, scope)
    return exec_workspace_git(os.path.join(installed, "git-remote-http"), args, env)


def _set_env(env: list[str], key: str, value: str) -> list[str]:
    prefix = key + "="
    out: list[str] = []
    found = False
    for item in env:
        if item.startswith(prefix):
            if not found:
                out.append(prefix + value)
                found = True
            continue
        out.append(item)
    if not found:
        out.append(prefix + value)
    return out


def exec_workspace_git(path: str, args: list[str], env: list[str]) -> int:
    """Replace the current process with git, or report a launch failure."""
    if not os.path.exists(path):
        print(f"git: executable not found: {path}", file=sys.stderr)
        return 127
    if os.name == "posix":
        values: dict[str, str] = {}
        for item in env:
            key, sep, value = item.partition("=")
            if sep and key:
                values[key] = value
        try:
            os.execve(path, [path, *args], values)
        except FileNotFoundError:
            print(f"git: executable not found: {path}", file=sys.stderr)
            return 127
        except OSError as exc:
            print(f"git: execute {path}: {exc}", file=sys.stderr)
            return 126
        return 0
    import subprocess

    values = {}
    for item in env:
        key, sep, value = item.partition("=")
        if sep and key:
            values[key] = value
    try:
        completed = subprocess.run([path, *args], env=values, check=False)
    except FileNotFoundError:
        print(f"git: executable not found: {path}", file=sys.stderr)
        return 127
    except OSError as exc:
        print(f"git: execute {path}: {exc}", file=sys.stderr)
        return 126
    return completed.returncode


__all__ = [
    "WORKSPACE_GIT_HTTP_BIN",
    "WORKSPACE_GIT_HTTP_ORIGIN_ENV",
    "WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV",
    "exec_workspace_git",
    "workspace_git_distribution_path",
    "workspace_git_http_main",
    "workspace_git_main",
    "workspace_plain_http_host",
]