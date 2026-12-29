"""Git HTTP credential context helpers."""

from __future__ import annotations

from hhcortex.domain.models import RunnerInvocation


def invocation_git_credentials(inv: RunnerInvocation | None):
    """Return runtime credentials derived only from invocation host credentials."""
    from hhcortex.runtime.core import RunCredentials

    if inv is None:
        return RunCredentials()
    return RunCredentials(
        git_http_credentials=dict(inv.git_http_credentials or {}),
        git_user_name=inv.git_user_name,
        git_user_email=inv.git_user_email,
    )


def invocation_git_http_context(ctx, inv: RunnerInvocation | None):
    if inv is None:
        return ctx
    from hhcortex.gitwork.http_credentials import HTTPCredential, with_http_credentials

    hosts: dict[str, HTTPCredential] = {}
    for host, credential in (inv.git_http_credentials or {}).items():
        username = ""
        method = getattr(credential, "git_username", None)
        if callable(method):
            username = method()
        elif hasattr(credential, "GitUsername"):
            username = credential.GitUsername()
        else:
            username = getattr(credential, "username", "") or ""
        hosts[host] = HTTPCredential(username=username, token=getattr(credential, "token", ""))
    return with_http_credentials(ctx, hosts)


__all__ = ["invocation_git_credentials", "invocation_git_http_context"]