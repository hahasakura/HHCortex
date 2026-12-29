"""Git authentication, identity and credential context helpers."""

from __future__ import annotations

import dataclasses
import datetime as dt
import os
import re

from hhcortex.domain.constants import RepositoryProviderSSH
from hhcortex.domain.models import GitHTTPCredentialSecret
from hhcortex.domain.user import api_base, git_username

from ._common import maybe_await, repo_call, run_repositories

GIT_TOKEN_ENV = os.environ.get("AGENTFLOW_GIT_TOKEN_ENV", "AGENTFLOW_GIT_TOKEN")
gitTokenEnv = GIT_TOKEN_ENV


@dataclasses.dataclass
class GitIdentity:
    name: str = ""
    email: str = ""


gitIdentity = GitIdentity

_GIT_IDENTITY_KEY = "git_identity"


class GitAuthError(RuntimeError):
    """Error wrapper retaining the underlying git failure."""


def _gitwork():
    from hhcortex import gitwork

    return gitwork


def _with_identity(ctx, identity: GitIdentity):
    from hhcortex.gitwork.context import as_context

    return as_context(ctx).with_value(_GIT_IDENTITY_KEY, identity)


def with_git_identity(ctx, name: str, email: str):
    identity = GitIdentity((name or "").strip(), (email or "").strip())
    if identity.name == "" or identity.email == "":
        return ctx
    return _with_identity(ctx, identity)


withGitIdentity = with_git_identity


WithGitIdentity = with_git_identity


def git_identity_from(ctx) -> GitIdentity:
    if ctx is None:
        return GitIdentity()
    values = getattr(ctx, "values", None)
    if isinstance(values, dict):
        identity = values.get(_GIT_IDENTITY_KEY)
        if isinstance(identity, GitIdentity):
            return identity
    if isinstance(ctx, dict):
        identity = ctx.get(_GIT_IDENTITY_KEY)
        if isinstance(identity, GitIdentity):
            return identity
        if isinstance(identity, dict):
            return GitIdentity(identity.get("name", ""), identity.get("email", ""))
    try:
        identity = ctx.get(_GIT_IDENTITY_KEY)
    except Exception:
        identity = None
    if isinstance(identity, GitIdentity):
        return identity
    return GitIdentity()


gitIdentityFrom = git_identity_from


def resolve_git_identity(store, user_id: int) -> GitIdentity:
    if store is None or user_id <= 0:
        return GitIdentity()
    user = None
    fn = getattr(store, "user", None)
    if callable(fn):
        user = fn(user_id)
    elif getattr(getattr(store, "users", None), "user", None) is not None:
        user = store.users.user(user_id)
    if user is None or hasattr(user, "__await__"):
        return GitIdentity()
    login = (getattr(user, "login_name", "") or "").strip()
    if login == "":
        return GitIdentity()
    return GitIdentity(login, login + "@users.noreply.hhcortex.invalid")


resolveGitIdentity = resolve_git_identity


async def resolve_git_identity_async(store, user_id: int) -> GitIdentity:
    if store is None or user_id <= 0:
        return GitIdentity()
    user = await repo_call(store, "user", user_id, domain="users")
    if user is None:
        return GitIdentity()
    login = (getattr(user, "login_name", "") or "").strip()
    if login == "":
        return GitIdentity()
    return GitIdentity(login, login + "@users.noreply.hhcortex.invalid")


def with_repository_git(ctx, repository):
    from hhcortex.gitwork.http_credentials import with_http_remote
    from hhcortex.gitwork.ssh import with_ssh_remote
    from hhcortex.gitwork.ssh_remote import is_ssh_reference

    clone_url = getattr(repository, "clone_url", "") or ""
    provider = getattr(repository, "provider", "") or ""
    if provider == RepositoryProviderSSH or is_ssh_reference(clone_url):
        return with_ssh_remote(ctx, clone_url)
    return with_http_remote(ctx, clone_url)


withRepositoryGit = with_repository_git


def with_run_git_credentials(ctx, credentials):
    try:
        from hhcortex.gitwork.http_credentials import HTTPCredential, with_http_credentials
    except Exception:
        return ctx
    hosts = {}
    source = getattr(credentials, "git_http_credentials", None) or {}
    for host, credential in source.items():
        hosts[host] = HTTPCredential(
            username=git_username(credential),
            token=getattr(credential, "token", "") or "",
        )
    return with_http_credentials(ctx, hosts)


withRunGitCredentials = with_run_git_credentials


def ssh_repository_urls(repositories) -> list[str]:
    try:
        from hhcortex.gitwork.ssh_remote import is_ssh_reference
    except Exception:
        return []

    urls = []
    for repository in repositories or []:
        profile = getattr(repository, "provider", "")
        clone_url = getattr(repository, "clone_url", "")
        if profile == RepositoryProviderSSH or is_ssh_reference(clone_url):
            urls.append(clone_url)
    return urls


sshRepositoryURLs = ssh_repository_urls


def clone_remote_for_git(ctx, remote: str) -> str:
    return remote


cloneRemoteForGit = clone_remote_for_git


def run_git_credential_host_order(run, creds: dict) -> list[str]:
    try:
        from hhcortex.gitwork.https_host import git_http_remote_endpoint
        from hhcortex.gitwork.ssh_remote import parse_ssh_remote
    except Exception:
        return list(creds or {})

    out: list[str] = []
    seen: set[str] = set()

    def add(host: str) -> None:
        host = (host or "").strip()
        if host == "" or host in seen:
            return
        if creds is not None and host not in creds:
            return
        seen.add(host)
        out.append(host)

    for rc in run_repositories(run):
        clone_url = getattr(rc, "clone_url", "") or ""
        endpoint = None
        try:
            endpoint = git_http_remote_endpoint(clone_url)
        except Exception:
            endpoint = None
        if endpoint is not None:
            add(endpoint.scope() if hasattr(endpoint, "scope") else endpoint.Scope())
        else:
            try:
                ssh_ref = parse_ssh_remote(clone_url)
                add(getattr(ssh_ref, "host", "") or getattr(ssh_ref, "Host", ""))
            except Exception:
                pass
    add("github.com")
    rest = sorted(host for host in (creds or {}) if host not in seen)
    for host in rest:
        add(host)
    return out


runGitCredentialHostOrder = run_git_credential_host_order


async def apply_workspace_git_identity(ctx, workspace: str) -> None:
    identity = git_identity_from(ctx)
    if identity.name == "" or identity.email == "":
        return
    git_c = _gitwork().c
    for key, value in (("user.name", identity.name), ("user.email", identity.email)):
        try:
            await git_c(ctx, workspace, "config", "--local", key, value)
        except Exception as err:
            raise RuntimeError(f"configure git {key}: {err}") from err


applyWorkspaceGitIdentity = apply_workspace_git_identity


GIT_AUTH_INCLUDE_FILE = "agentflow.auth"
GIT_ASKPASS_FILE = "agentflow-askpass"
GIT_ASKPASS_SECRET_FILE = "agentflow-askpass-secret"
gitAuthIncludeFile = GIT_AUTH_INCLUDE_FILE
gitAskPassFile = GIT_ASKPASS_FILE
gitAskPassSecretFile = GIT_ASKPASS_SECRET_FILE

_GIT_COMMAND_FAILURE = re.compile(r"(?i)repository checkout|git (clone|fetch|pull|push|ls-remote)")
_GIT_AUTH_FAILURE = re.compile(
    r"(?i)could not read Username|Authentication failed|HTTP Basic: Access denied|"
    r"requested URL returned error: 40[13]|Invalid username or password"
)

GIT_TOKEN_FIX_HINT = (
    "请责任人到「个人配置 → Git 访问令牌」为仓库的协议、主机和端口配置令牌，"
    "并填写该平台要求的用户名、确认仓库权限，然后重试本节点"
)
gitTokenFixHint = GIT_TOKEN_FIX_HINT


def explain_git_auth_failure(err, token_configured: bool):
    if err is None:
        return None
    msg = str(err)
    if "Git Token" in msg or not _GIT_COMMAND_FAILURE.search(msg) or not _GIT_AUTH_FAILURE.search(msg):
        return err
    if not token_configured:
        return GitAuthError(f"运行责任人未配置 Git Token，无法拉取仓库。{GIT_TOKEN_FIX_HINT}。原始错误：{err}")
    return GitAuthError(
        f"运行责任人的 Git Token 无效、已过期或权限不足，无法拉取仓库。{GIT_TOKEN_FIX_HINT}；"
        f"并确认责任人对该仓库有权限。原始错误：{err}"
    )


explainGitAuthFailure = explain_git_auth_failure


async def apply_workspace_git_auth(ctx, workspace: str) -> None:
    git_dir = os.path.join(workspace, ".git")
    try:
        is_dir = os.path.isdir(git_dir)
    except OSError:
        is_dir = False
    if not is_dir:
        return
    for name in (GIT_AUTH_INCLUDE_FILE, GIT_ASKPASS_FILE, GIT_ASKPASS_SECRET_FILE):
        path = os.path.join(git_dir, name)
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as err:
            raise err
    git_c = _gitwork().c
    try:
        configured = await git_c(ctx, workspace, "config", "--local", "--get-all", "include.path")
    except Exception:
        configured = ""
    try:
        await git_c(ctx, workspace, "config", "--local", "--unset-all", "include.path")
    except Exception:
        pass
    for include in (configured or "").split("\n"):
        include = include.strip()
        if include == "" or include == GIT_AUTH_INCLUDE_FILE:
            continue
        try:
            await git_c(ctx, workspace, "config", "--local", "--add", "include.path", include)
        except Exception as err:
            raise err


applyWorkspaceGitAuth = apply_workspace_git_auth


async def resolve_github_token(store, user_id: int) -> str:
    if store is None or user_id <= 0:
        return ""
    try:
        credential = await repo_call(store, "git_http_credential_for_host", user_id, "github.com", domain="users")
    except Exception:
        return ""
    if credential is None:
        return ""
    return getattr(credential, "token", "") or ""


resolveGitHubToken = resolve_github_token


class GitAuthMixin:
    async def with_ssh_known_hosts(self, ctx):
        """Attach the platform Git SSH host-trust lookup to ctx.

        The Python store is async, so the registry is snapshotted once and the
        lookup stays sync.
        """
        from hhcortex.gitwork.ssh import with_ssh_known_hosts_lookup
        from hhcortex.repo.git_credentials import (
            _known_hosts_normalize,
            normalize_ssh_host_public_keys,
        )

        entries_fn = getattr(getattr(self.repo, "ssh_hosts", None), "list_platform_git_ssh_hosts", None)
        if entries_fn is None:
            entries_fn = getattr(self.repo, "list_platform_git_ssh_hosts", None)
        if entries_fn is None:
            return ctx
        try:
            entries = await maybe_await(entries_fn())
        except Exception as exc:
            def failed_lookup(_ctx, _scopes, error=exc):
                return b"", error

            return with_ssh_known_hosts_lookup(ctx, failed_lookup)
        snapshot: dict[str, bytes] = {}
        for entry in entries or []:
            host = getattr(entry, "host", "") or ""
            if host == "":
                continue
            try:
                keys, _ = normalize_ssh_host_public_keys(getattr(entry, "public_keys", "") or "")
            except Exception:
                continue
            rendered = _known_hosts_normalize(host)
            lines = "".join(f"{rendered} {key}\n" for key in keys.split("\n") if key)
            snapshot[host] = snapshot.get(host, b"") + lines.encode("utf-8")

        def lookup(_ctx, scopes):
            wanted = set(scopes or [])
            data = b"".join(
                content for host, content in snapshot.items() if host in wanted
            )
            return data, None

        return with_ssh_known_hosts_lookup(ctx, lookup)

    async def resolve_git_identity_for_run(self, run, creds: dict):
        fallback = await resolve_git_identity_async(self.repo, run.execution_context.responsible_user_id)
        callback = getattr(self, "resolve_git_commit_identity", None)
        if callback is None:
            callback = getattr(self, "ResolveGitCommitIdentity", None)
        if fallback.name == "" or not creds or callback is None:
            return fallback
        for host in run_git_credential_host_order(run, creds):
            cred = creds.get(host)
            if cred is None or getattr(cred, "token", "") == "":
                continue
            managed = bool(getattr(cred, "managed", False))
            if api_base(cred) == "" and not managed:
                continue
            try:
                secret = GitHTTPCredentialSecret(
                    id=getattr(cred, "id", ""),
                    name=getattr(cred, "name", ""),
                    platform=getattr(cred, "platform", ""),
                    host=getattr(cred, "host", ""),
                    username=getattr(cred, "username", ""),
                    managed=managed,
                    token=getattr(cred, "token", ""),
                    expires_at=getattr(cred, "expires_at", None),
                )
            except Exception:
                secret = cred
            try:
                result = callback(
                    dt.datetime.now(dt.UTC),
                    run.execution_context.responsible_user_id,
                    secret,
                )
                result = await maybe_await(result)
            except Exception:
                continue
            if isinstance(result, tuple) and len(result) >= 2:
                name, email = result[0], result[1]
            else:
                name, email = getattr(result, "name", ""), getattr(result, "email", "")
            email = (email or "").strip()
            if email != "":
                name = (name or "").strip() or fallback.name
                return GitIdentity(name, email)
        return fallback


__all__ = [
    "GIT_AUTH_INCLUDE_FILE",
    "GIT_TOKEN_ENV",
    "GitAuthError",
    "GitAuthMixin",
    "GitIdentity",
    "applyWorkspaceGitAuth",
    "applyWorkspaceGitIdentity",
    "apply_workspace_git_auth",
    "apply_workspace_git_identity",
    "cloneRemoteForGit",
    "clone_remote_for_git",
    "explainGitAuthFailure",
    "explain_git_auth_failure",
    "gitIdentity",
    "gitIdentityFrom",
    "git_identity_from",
    "resolveGitHubToken",
    "resolveGitIdentity",
    "resolve_git_identity",
    "resolve_git_identity_async",
    "runGitCredentialHostOrder",
    "run_git_credential_host_order",
    "sshRepositoryURLs",
    "ssh_repository_urls",
    "withGitIdentity",
    "withRepositoryGit",
    "withRunGitCredentials",
    "with_git_identity",
    "with_repository_git",
    "with_run_git_credentials",
]