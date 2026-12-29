"""Git authentication, environment isolation and output redaction."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from ..config import gongfeng_host
from ..domain.https_host import split_token as _split_token
from .context import Context, as_context

TOKEN_ENV = "AGENTFLOW_GIT_TOKEN"
HTTP_USER = "private"
OAUTH_HTTP_USER = "oauth2"

TokenEnv = TOKEN_ENV
HTTPUser = HTTP_USER
OAuthHTTPUser = OAUTH_HTTP_USER

GIT_HTTP_USER_ENV = "AGENTFLOW_GIT_HTTP_USER"
GIT_HTTP_PASS_ENV = "AGENTFLOW_GIT_HTTP_PASSWORD"
gitHTTPUserEnv = GIT_HTTP_USER_ENV
gitHTTPPassEnv = GIT_HTTP_PASS_ENV

_TOKEN_KEY = "token"


def split_token(raw: str) -> tuple[str, str]:
    """Extract the HTTP Basic username ("private" or "oauth2") and raw token."""
    return _split_token(raw)


SplitToken = split_token


def env_token() -> str:
    return os.environ.get(TOKEN_ENV, "").strip()


EnvToken = env_token


def with_token(ctx: Context | None, token: str) -> Context:
    token = (token or "").strip()
    base = as_context(ctx)
    if token == "":
        return base
    return base.with_value(_TOKEN_KEY, token)


WithToken = with_token


def token_from(ctx: Context | None) -> str:
    value = as_context(ctx).get(_TOKEN_KEY)
    if isinstance(value, str):
        value = value.strip()
        if value:
            return value
    return ""


TokenFrom = token_from


def gongfeng_instead_of_prefixes(host: str) -> list[str]:
    return [
        f"git@{host}:",
        f"ssh://git@{host}/",
        f"https://{host}/",
        f"http://{host}/",
    ]


def _encode_userinfo(value: str) -> str:
    return quote(value, safe="-._~!$&'()*+,;=")


def authed_base(token: str, host: str) -> str:
    user, secret = split_token(token)
    return f"https://{_encode_userinfo(user)}:{_encode_userinfo(secret)}@{host}/"


def sandbox_env(token: str) -> dict[str, str]:
    extra: dict[str, str] = {"GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https:http:ssh:git:file"}
    user, secret = split_token(token)
    host = gongfeng_host()
    if secret == "" or host == "":
        return extra
    extra[GIT_HTTP_USER_ENV] = user
    extra[GIT_HTTP_PASS_ENV] = secret
    authed = authed_base(token, host)
    prefixes = gongfeng_instead_of_prefixes(host)
    extra["GIT_CONFIG_COUNT"] = str(len(prefixes))
    for index, prefix in enumerate(prefixes):
        extra[f"GIT_CONFIG_KEY_{index}"] = f"url.{authed}.insteadof"
        extra[f"GIT_CONFIG_VALUE_{index}"] = prefix
    return extra


SandboxEnv = sandbox_env


def _should_strip(entry: str) -> bool:
    prefixes = (
        "GIT_CONFIG_COUNT=",
        "GIT_CONFIG_KEY_",
        "GIT_CONFIG_VALUE_",
        "GIT_ASKPASS=",
        "SSH_ASKPASS=",
        "GIT_ALLOW_PROTOCOL=",
        "GIT_PROTOCOL_FROM_USER=",
        f"{GIT_HTTP_USER_ENV}=",
        f"{GIT_HTTP_PASS_ENV}=",
        "GIT_AUTHOR_NAME=",
        "GIT_AUTHOR_EMAIL=",
        "GIT_COMMITTER_NAME=",
        "GIT_COMMITTER_EMAIL=",
    )
    return entry.startswith(prefixes)


def env(token: str) -> list[str]:
    out = [entry for entry in os.environ.items() if not _should_strip(entry[0] + "=" + entry[1])]
    result = [f"{key}={value}" for key, value in out]
    for key, value in sandbox_env(token).items():
        result.append(f"{key}={value}")
    return result


Env = env


def command_dir(workspace: str) -> str:
    workspace = (workspace or "").strip()
    if workspace:
        path = Path(workspace)
        if path.is_dir():
            return workspace
        parent = path.parent
        if str(parent) == "":
            parent = Path(".")
        if parent.is_dir():
            return str(parent)
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = ""
    if cwd:
        return cwd
    return tempfile.gettempdir()


CommandDir = command_dir


def with_env_value(env_list: list[str], key: str, value: str) -> list[str]:
    prefix = key + "="
    out: list[str] = []
    found = False
    for entry in env_list:
        if entry.startswith(prefix):
            if not found:
                out.append(prefix + value)
                found = True
            continue
        out.append(entry)
    if not found:
        out.append(prefix + value)
    return out


WithEnvValue = with_env_value


def credential_helper() -> str:
    return (
        '!f() { test "$1" = get || exit 0; printf \'username=%s\\npassword=%s\\n\' '
        f'"${GIT_HTTP_USER_ENV}" "${GIT_HTTP_PASS_ENV}"; }}; f'
    )


def auth_config_args(token: str) -> list[str]:
    _user, secret = split_token(token)
    host = gongfeng_host()
    if secret == "" or host == "":
        return []
    helper_key = f"credential.https://{host}.helper="
    args = ["-c", helper_key, "-c", helper_key + credential_helper()]
    authed = authed_base(token, host)
    for prefix in gongfeng_instead_of_prefixes(host):
        args.extend(["-c", f"url.{authed}.insteadof={prefix}"])
    return args


AuthConfigArgs = auth_config_args


def rewrite_remote_for_token(remote: str, token: str) -> str:
    remote = (remote or "").strip()
    user, secret = split_token(token)
    if remote == "" or secret == "":
        return remote
    if remote.startswith("git@"):
        host_path = remote.removeprefix("git@")
        if ":" not in host_path:
            return remote
        host, path = host_path.split(":", 1)
        if host == "" or path == "":
            return remote
        return f"https://{user}:{secret}@{host}/{path.lstrip('/')}"
    try:
        parts = urlsplit(remote)
    except ValueError:
        return remote
    if parts.scheme not in ("https", "http"):
        return remote
    if parts.username and parts.username.casefold() != "oauth2":
        return remote
    hostname = parts.hostname or ""
    host = f"[{hostname}]" if ":" in hostname else hostname
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    netloc = f"{_encode_userinfo(user)}:{_encode_userinfo(secret)}@{host}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


RewriteRemoteForToken = rewrite_remote_for_token

_URL_USERINFO = re.compile(r"(?i)\b(https?|git|ssh|git\+ssh|ssh\+git)://([^\s/@]+)@", re.ASCII)


def _mask_url(match: re.Match[str]) -> str:
    scheme, info = match.group(1), match.group(2)
    lower = scheme.lower()
    if lower.startswith("ssh") or lower.endswith("+ssh"):
        if ":" in info:
            user = info.split(":", 1)[0]
            return f"{scheme}://{user}:***@"
        return match.group(0)
    return f"{scheme}://***@"


def redact_url_userinfo(text: str) -> str:
    return _URL_USERINFO.sub(_mask_url, text)


def redact(text: str, *tokens: str) -> str:
    text = redact_url_userinfo(text)
    seen: set[str] = set()
    raw_tokens = (*tokens, env_token())
    for raw in raw_tokens:
        trimmed = raw.strip()
        _user, secret = split_token(raw)
        for candidate in (trimmed, secret):
            if candidate == "" or candidate in seen:
                continue
            seen.add(candidate)
            text = text.replace(candidate, "***")
    return text


Redact = redact


def encode_url(value: str) -> str:
    """Decode helper for URL userinfo escaping."""
    return unquote(value)