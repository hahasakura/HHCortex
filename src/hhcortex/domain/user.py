"""User credential helpers and executor models."""

from __future__ import annotations

import copy
import re
from dataclasses import replace
from urllib.parse import unquote, urlparse

from hhcortex.gofmt import go_quote

from .constants import (
    ClaudeCodeAuthAPIKey,
    ClaudeCodeAuthBearer,
    CodeBuddyCloudHosted,
    CodeBuddySelfHosted,
    GeminiAPIBaseURL,
    GitPlatformGitHub,
    GitPlatformGitLab,
    GitPlatformOther,
    GitTokenHTTPUser,
    MaxConfiguredContextWindow,
    PlatformRoleAdmin,
)
from .models import AgentCLICredential, CLIModel, User

_BEARER_FORBIDDEN = re.compile(r"[ \t\r\n\x00]")
_MODEL_ID_FORBIDDEN = re.compile(r'[\x00-\x20\x7f"\'`\\]')
_GEMINI_API_HOST = "generativelanguage.googleapis.com"


class DomainError(Exception):
    """Domain rule violation with a user-facing message."""


class ErrInvalidClaudeCodeAuthMode(DomainError):
    pass


class ErrInvalidClaudeCodeBearerCredential(DomainError):
    pass


class ErrClaudeCodeCredentialRequired(DomainError):
    pass


class ErrCodeBuddyEnterpriseEndpointRequired(DomainError):
    pass


class ErrInvalidAntigravityGeminiBaseURL(DomainError):
    pass


# Message-compatible instances used by callers that pass domain errors around.
err_invalid_claude_code_auth_mode = ErrInvalidClaudeCodeAuthMode("请选择有效的 Claude Code 认证方式")
err_invalid_claude_code_bearer_credential = ErrInvalidClaudeCodeBearerCredential("请填写有效的 Claude Code Bearer Token")
err_claude_code_credential_required = ErrClaudeCodeCredentialRequired("请先填写 Claude Code API Key 或 Bearer Token")
err_code_buddy_enterprise_endpoint_required = ErrCodeBuddyEnterpriseEndpointRequired("请填写 CodeBuddy 企业服务地址")
err_invalid_antigravity_gemini_base_url = ErrInvalidAntigravityGeminiBaseURL(
    "请在个人配置中为 Antigravity 填写 Gemini 服务的 Base URL，去掉 /v1beta/interactions 等接口路径。直连官方服务可留空"
)

# ExecutorEffortLevels lists the reasoning-effort values each built-in CLI can apply.
ExecutorEffortLevels: dict[str, list[str]] = {
    "claude-code": ["low", "medium", "high", "xhigh", "max", "ultracode"],
    "codebuddy": ["low", "medium", "high", "xhigh", "max", "ultracode"],
    "codex": ["low", "medium", "high", "xhigh", "max", "ultra"],
    "opencode": ["low", "medium", "high"],
    "cursor": ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"],
    "agy": ["low", "medium", "high", "xhigh", "max"],
    "kimi": ["none", "thinking", "low", "high", "max"],
    "pi": ["minimal", "low", "medium", "high", "xhigh", "max"],
    "dsh": ["none", "low", "high", "max"],
    "zcode": ["low", "high", "max"],
}

# AgentCLIExecutorKinds are the agent CLIs beyond CodeBuddy / Codex / Claude Code.
AgentCLIExecutorKinds: list[str] = ["opencode", "cursor", "agy", "kimi", "pi", "dsh", "zcode"]

# Wire protocols an agent CLI can speak to a user Base URL.
AgentCLIProtocolChat = "chat"
AgentCLIProtocolResponses = "responses"
AgentCLIProtocolMessages = "messages"
AgentCLIProtocolGemini = "gemini"

AgentCLIProtocolOptions: dict[str, list[str]] = {
    "opencode": [AgentCLIProtocolChat, AgentCLIProtocolResponses, AgentCLIProtocolMessages],
    "kimi": [AgentCLIProtocolChat, AgentCLIProtocolResponses, AgentCLIProtocolMessages],
    "pi": [AgentCLIProtocolChat, AgentCLIProtocolResponses, AgentCLIProtocolMessages],
    "dsh": [AgentCLIProtocolChat, AgentCLIProtocolResponses, AgentCLIProtocolMessages],
    "zcode": [AgentCLIProtocolMessages, AgentCLIProtocolChat, AgentCLIProtocolResponses],
    "agy": [AgentCLIProtocolGemini, AgentCLIProtocolChat],
}


def is_agent_cli_kind(kind: str) -> bool:
    kind = kind.strip()
    return any(k.casefold() == kind.casefold() for k in AgentCLIExecutorKinds)


def validate_agent_effort(effort: str, executor_kind: str) -> None:
    effort = effort.strip()
    if effort == "":
        return
    levels = ExecutorEffortLevels.get(executor_kind.strip())
    if levels is None:
        raise DomainError("当前 CLI 不支持设置思考强度")
    if effort in levels:
        return
    raise DomainError("思考强度取值不被当前 CLI 支持")


# ---------------------------------------------------------------------------
# User helpers


def split_claude_code_credential(value: str) -> tuple[str, str]:
    value = value.strip()
    scheme, _, token = value.partition(" ")
    if scheme.casefold() != "bearer":
        return value, ClaudeCodeAuthAPIKey
    token = token.strip()
    if _BEARER_FORBIDDEN.search(token):
        return "", ClaudeCodeAuthBearer
    return token, ClaudeCodeAuthBearer


def normalize_claude_code_credential(value: str, mode: str) -> str:
    secret, current_mode = split_claude_code_credential(value)
    if current_mode == ClaudeCodeAuthBearer and secret == "":
        raise err_invalid_claude_code_bearer_credential
    if mode == "":
        return value.strip()
    if mode not in (ClaudeCodeAuthAPIKey, ClaudeCodeAuthBearer):
        raise err_invalid_claude_code_auth_mode
    if secret == "":
        raise err_claude_code_credential_required
    if mode == ClaudeCodeAuthBearer:
        if _BEARER_FORBIDDEN.search(secret):
            raise err_invalid_claude_code_bearer_credential
        return "Bearer " + secret
    if secret.casefold() == "bearer":
        raise err_invalid_claude_code_bearer_credential
    return secret


def user_has_executor_credential(user: User, kind: str) -> bool:
    key = ""
    if kind == "codebuddy":
        key = user.code_buddy_api_key
    elif kind == "codex":
        key = user.codex_api_key
    elif kind == "claude-code":
        key = user.claude_code_api_key
    elif is_agent_cli_kind(kind):
        cred = user.agent_cli_credentials.get(kind)
        key = cred.api_key if cred is not None else ""
    return key.strip() != ""


def user_disabled(user: User) -> bool:
    return user.disabled_at is not None and user.disabled_at.year > 1


def normalize_git_platform(raw: str) -> tuple[str, bool]:
    p = raw.strip().lower()
    if p in (GitPlatformGitHub, GitPlatformGitLab, GitPlatformOther):
        return p, True
    return "", False


def codebuddy_uses_enterprise_endpoint(environment: str) -> bool:
    return environment.strip().lower() in (CodeBuddyCloudHosted, CodeBuddySelfHosted)


def code_buddy_uses_enterprise_endpoint(environment: str) -> bool:
    """Compatibility alias for ``CodeBuddyUsesEnterpriseEndpoint``."""
    return codebuddy_uses_enterprise_endpoint(environment)


def normalize_codebuddy_internet_environment(raw: str) -> tuple[str, bool]:
    value = raw.strip().lower()
    if value in ("", "public", "intl", "international", "国际站"):
        return "", True
    if value in ("internal", "china", "cn", "国内站"):
        return "internal", True
    if value == "ioa":
        return "ioa", True
    if value == CodeBuddyCloudHosted:
        return CodeBuddyCloudHosted, True
    if value == CodeBuddySelfHosted:
        return CodeBuddySelfHosted, True
    return "", False


def valid_cli_base_url(raw: str) -> bool:
    raw = raw.strip()
    if raw == "":
        return True
    if any(ch in raw for ch in "?#"):
        return False
    if len(raw) > 2048:
        return False
    try:
        u = urlparse(raw)
    except ValueError:
        return False
    if u.scheme not in ("https", "http"):
        return False
    if not u.hostname:
        return False
    if u.username is not None or u.password is not None:
        return False
    return u.query == "" and u.fragment == ""


def _as_go_url(raw: str):
    """Parse the plain http(s) addresses accepted by this package."""
    try:
        u = urlparse(raw)
    except ValueError:
        return None
    if u.scheme not in ("https", "http") or not u.hostname:
        return None
    if u.username is not None or u.password is not None:
        return None
    if u.query != "" or u.fragment != "":
        return None
    return u


def normalize_antigravity_gemini_base_url(raw: str) -> str:
    raw = raw.strip()
    if raw == "":
        return ""
    if any(ch in raw for ch in "?#") or len(raw) > 2048:
        raise err_invalid_antigravity_gemini_base_url
    u = _as_go_url(raw)
    if u is None:
        raise err_invalid_antigravity_gemini_base_url
    escaped_path = u.path.rstrip("/")
    escaped_path = escaped_path.removesuffix("/v1beta")
    escaped_path = escaped_path.rstrip("/")
    path = unquote(escaped_path)
    uhost = u.hostname or ""
    official = uhost.rstrip(".").casefold() == _GEMINI_API_HOST.casefold()
    if "/v1beta/" in path + "/" or (official and path != ""):
        raise err_invalid_antigravity_gemini_base_url
    host = uhost
    if ":" in host:
        host = "[" + host + "]"
    netloc = host
    if u.port is not None and not (
        (u.scheme == "https" and u.port == 443) or (u.scheme == "http" and u.port == 80)
    ):
        netloc = f"{host}:{u.port}"
    return f"{u.scheme}://{netloc}{escaped_path}"


def is_platform_admin_user(user: User) -> bool:
    return user.platform_role.strip().lower() == PlatformRoleAdmin


def is_platform_admin(user: User) -> bool:
    """Compatibility alias for ``IsPlatformAdmin``."""
    return is_platform_admin_user(user)


def git_username(credential) -> str:
    """Basic-auth user Git sends with the token."""
    username = (credential.username or "").strip()
    if username != "":
        return username
    return GitTokenHTTPUser


def api_base(credential) -> str:
    """REST API root for the credential's host, or '' for platforms it does not call."""
    host = credential.host or ""
    if host.startswith("http://"):
        return ""
    if credential.platform == GitPlatformGitHub:
        if host == "github.com":
            return "https://api.github.com"
        return "https://" + host + "/api/v3"
    if credential.platform == GitPlatformGitLab:
        return "https://" + host + "/api/v4"
    return ""


def api_auth_header(secret) -> tuple[str, str]:
    """Header that authenticates the token against APIBase."""
    if secret.platform == GitPlatformGitLab and secret.username != "oauth2":
        return "PRIVATE-TOKEN", secret.token
    return "Authorization", "Bearer " + secret.token


def normalize_code_buddy_internet_environment(raw: str) -> tuple[str, bool]:
    """Compatibility alias for ``NormalizeCodeBuddyInternetEnvironment``."""
    return normalize_codebuddy_internet_environment(raw)


def normalize_agent_cli_protocol(kind: str, protocol: str) -> str:
    options = AgentCLIProtocolOptions.get(kind.strip(), [])
    proto = protocol.strip()
    for option in options:
        if option == proto:
            return option
    if not options:
        return ""
    return options[0]


def public_user(user: User) -> User:
    out = copy.deepcopy(user)
    out.codex_api_key_configured = out.codex_api_key.strip() != ""
    out.codex_api_key = ""
    out.claude_code_api_key_configured = out.claude_code_api_key.strip() != ""
    out.claude_code_auth_mode = ""
    if out.claude_code_api_key_configured:
        _, out.claude_code_auth_mode = split_claude_code_credential(out.claude_code_api_key)
    out.claude_code_api_key = ""
    out.git_token_oauth = out.gongfeng_refresh_token.strip() != ""
    out.git_token = ""
    out.gongfeng_refresh_token = ""
    out.gongfeng_token_expires_at = None
    out.code_buddy_api_key_configured = out.code_buddy_api_key.strip() != ""
    out.code_buddy_api_key = ""
    if len(out.agent_cli_credentials) > 0:
        public_creds: dict[str, AgentCLICredential] = {}
        for kind, cred in out.agent_cli_credentials.items():
            copied = replace(cred)
            copied.api_key_configured = copied.api_key.strip() != ""
            copied.api_key = ""
            public_creds[kind] = copied
        out.agent_cli_credentials = public_creds
    return out


def public_users(items: list[User]) -> list[User]:
    return [public_user(u) for u in items]


# --- CLI model catalog helpers ---


def validate_cli_model_id(model_id: str) -> None:
    """ValidateCLIModelID checks the literal model identifier accepted by CLI settings."""
    if model_id == "":
        raise DomainError("模型 ID 不能为空")
    if len(model_id.encode("utf-8")) > 128:
        raise DomainError("模型 ID 长度不能超过 128 个字符")
    if _MODEL_ID_FORBIDDEN.search(model_id):
        raise DomainError(f"模型 ID {go_quote(model_id)} 不能包含空格、引号、反斜杠或控制字符")


def normalize_cli_models(models: list[CLIModel] | None) -> list[CLIModel]:
    """Normalize CLI model selections for credential updates."""
    return normalize_cli_model_list(models)


_MAX_CLI_MODELS = 100
_MAX_CLI_MODEL_NAME_RUNES = 64


def normalize_cli_model_list(models: list[CLIModel] | None) -> list[CLIModel]:
    if models is None:
        return []
    if len(models) > _MAX_CLI_MODELS:
        raise DomainError(f"模型目录最多 {_MAX_CLI_MODELS} 个")
    out: list[CLIModel] = []
    seen: set[str] = set()
    for model in models:
        model_id = (model.id or "").strip()
        name = (model.name or "").strip()
        validate_cli_model_id(model_id)
        if model_id in seen:
            raise DomainError(f"模型 ID {model_id} 重复")
        seen.add(model_id)
        if len(name) > _MAX_CLI_MODEL_NAME_RUNES:
            raise DomainError(f"显示名称长度不能超过 {_MAX_CLI_MODEL_NAME_RUNES} 个字符")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
            raise DomainError("显示名称不能包含控制字符")
        if name == model_id:
            name = ""
        if model.context_window < 0 or model.context_window > MaxConfiguredContextWindow:
            raise DomainError(
                f"模型 {model_id} 的上下文大小需在 1–{MaxConfiguredContextWindow} Token 之间，或留空使用默认值"
            )
        efforts, default_effort = normalize_cli_model_efforts(model.efforts, model.default_effort, model_id)
        reasoning_efforts = normalize_cli_reasoning_efforts(model.reasoning_efforts, model_id)
        discovered = normalize_cli_reasoning_efforts(model.discovered_reasoning_efforts, model_id)
        out.append(
            CLIModel(
                id=model_id,
                name=name,
                context_window=model.context_window,
                efforts=efforts,
                default_effort=default_effort,
                reasoning_efforts=reasoning_efforts,
                discovered_reasoning_efforts=discovered,
            )
        )
    return out


def normalize_cli_reasoning_efforts(raw: list[str] | None, model_id: str = "") -> list[str] | None:
    if raw is None:
        return None
    levels: list[str] = []
    for item in raw:
        level = item.strip()
        supported = any(level in allowed for allowed in ExecutorEffortLevels.values())
        if not supported:
            msg = f"不支持思考强度 {go_quote(level)}"
            raise DomainError(f"模型 {model_id}：{msg}" if model_id else msg)
        if level not in levels:
            levels.append(level)
    return levels


def normalize_cli_model_efforts(
    efforts: dict[str, str] | None, default_effort: str, model_id: str = ""
) -> tuple[dict[str, str] | None, str]:
    if not efforts:
        return None, ""
    levels = ExecutorEffortLevels["cursor"]
    out: dict[str, str] = {}
    for effort, raw in efforts.items():
        effort = effort.strip()
        raw = raw.strip()
        if effort not in levels:
            msg = f"不支持思考强度 {go_quote(effort)}"
            raise DomainError(f"模型 {model_id}：{msg}" if model_id else msg)
        try:
            validate_cli_model_id(raw)
        except DomainError as exc:
            raise DomainError(f"模型 {model_id}：{exc}") from exc
        out[effort] = raw
    default_effort = default_effort.strip()
    if default_effort not in out:
        default_effort = ""
    return out, default_effort


__all__ = [
    "AgentCLIExecutorKinds",
    "AgentCLIProtocolChat",
    "AgentCLIProtocolGemini",
    "AgentCLIProtocolMessages",
    "AgentCLIProtocolOptions",
    "AgentCLIProtocolResponses",
    "ClaudeCodeAuthAPIKey",
    "ClaudeCodeAuthBearer",
    "CodeBuddyCloudHosted",
    "CodeBuddySelfHosted",
    "DomainError",
    "ErrClaudeCodeCredentialRequired",
    "ErrCodeBuddyEnterpriseEndpointRequired",
    "ErrInvalidAntigravityGeminiBaseURL",
    "ErrInvalidClaudeCodeAuthMode",
    "ErrInvalidClaudeCodeBearerCredential",
    "ExecutorEffortLevels",
    "GeminiAPIBaseURL",
    "GitPlatformGitHub",
    "GitPlatformGitLab",
    "GitPlatformOther",
    "GitTokenHTTPUser",
    "MaxConfiguredContextWindow",
    "PlatformRoleAdmin",
    "api_auth_header",
    "api_base",
    "code_buddy_uses_enterprise_endpoint",
    "codebuddy_uses_enterprise_endpoint",
    "err_claude_code_credential_required",
    "err_code_buddy_enterprise_endpoint_required",
    "err_invalid_antigravity_gemini_base_url",
    "err_invalid_claude_code_auth_mode",
    "err_invalid_claude_code_bearer_credential",
    "git_username",
    "is_agent_cli_kind",
    "is_platform_admin",
    "is_platform_admin_user",
    "normalize_agent_cli_protocol",
    "normalize_antigravity_gemini_base_url",
    "normalize_claude_code_credential",
    "normalize_cli_model_efforts",
    "normalize_cli_model_list",
    "normalize_cli_models",
    "normalize_cli_reasoning_efforts",
    "normalize_code_buddy_internet_environment",
    "normalize_codebuddy_internet_environment",
    "normalize_git_platform",
    "public_user",
    "public_users",
    "split_claude_code_credential",
    "user_disabled",
    "user_has_executor_credential",
    "valid_cli_base_url",
    "validate_agent_effort",
    "validate_cli_model_id",
]