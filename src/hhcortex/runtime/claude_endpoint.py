"""Anthropic endpoint and credential binding for Claude Code."""

from __future__ import annotations

from urllib.parse import urlparse

from hhcortex.domain import user as domain_user


def bind_claude_code_credential(env: dict[str, str], credential: str, base_url: str) -> bool:
    secret, mode = domain_user.split_claude_code_credential(credential or "")
    if secret == "":
        return False
    env["ANTHROPIC_API_KEY"] = ""
    env["ANTHROPIC_AUTH_TOKEN"] = ""
    env["CLAUDE_CODE_OAUTH_TOKEN"] = ""
    if mode == "bearer":
        env["ANTHROPIC_AUTH_TOKEN"] = secret
    else:
        env["ANTHROPIC_API_KEY"] = secret
    bind_claude_code_endpoint(env, base_url)
    return True


BindClaudeCodeCredential = bind_claude_code_credential


def bind_claude_code_endpoint(env: dict[str, str], base_url: str) -> None:
    base_url = (base_url or "").strip()
    if base_url == "":
        base_url = "https://api.anthropic.com"
    env["ANTHROPIC_BASE_URL"] = base_url
    try:
        hostname = urlparse(base_url).hostname or ""
    except ValueError:
        hostname = ""
    if hostname.casefold() == "api.deepseek.com":
        env["ENABLE_TOOL_SEARCH"] = "false"
        env["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"] = "1"


BindClaudeCodeEndpoint = bind_claude_code_endpoint

__all__ = [
    "bind_claude_code_credential",
    "bind_claude_code_endpoint",
]