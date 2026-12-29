"""Per-command HTTP credentials bound through the execution context."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..domain.https_host import GitHTTPEndpoint, parse_git_http_endpoint
from .auth import GIT_HTTP_PASS_ENV, GIT_HTTP_USER_ENV, redact, with_env_value
from .context import Context, as_context
from .ssh_remote import is_ssh_reference, parse_ssh_remote


@dataclass
class HTTPCredential:
    username: str = ""
    token: str = ""

    @property
    def Username(self) -> str:
        return self.username

    @property
    def Token(self) -> str:
        return self.token


_CREDENTIALS_KEY = "http_credentials"
_REMOTE_KEY = "http_remote"

GIT_HTTP_HOST_ENV = "AGENTFLOW_GIT_HTTP_HOST"
GIT_HTTP_URL_HOST_ENV = "AGENTFLOW_GIT_HTTP_URL_HOST"
GIT_HTTP_SCHEME_ENV = "AGENTFLOW_GIT_HTTP_SCHEME"
gitHTTPHostEnv = GIT_HTTP_HOST_ENV
gitHTTPURLHostEnv = GIT_HTTP_URL_HOST_ENV
gitHTTPSchemeEnv = GIT_HTTP_SCHEME_ENV


def with_http_credentials(ctx: Context | None, credentials: dict[str, HTTPCredential] | None) -> Context:
    return as_context(ctx).with_value(_CREDENTIALS_KEY, credentials)


WithHTTPCredentials = with_http_credentials


def with_http_remote(ctx: Context | None, remote: str) -> Context:
    return as_context(ctx).with_value(_REMOTE_KEY, remote)


WithHTTPRemote = with_http_remote


@dataclass
class ParsedRemoteURL:
    scheme: str
    netloc: str
    host: str
    path: str = ""
    username: str = ""
    password: str = ""

    def __str__(self) -> str:
        userinfo = ""
        if self.username:
            userinfo = self.username
            if self.password:
                userinfo += ":" + self.password
            userinfo += "@"
        return f"{self.scheme}://{userinfo}{self.netloc}{self.path}"


def _empty_remote(value: str) -> ParsedRemoteURL | None:
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    return ParsedRemoteURL(
        scheme=parts.scheme,
        netloc=host,
        host=host,
        path=parts.path,
        username=parts.username or "",
        password=parts.password or "",
    )


def http_credential_for_command(
    ctx: Context | None, args: list[str]
) -> tuple[HTTPCredential, GitHTTPEndpoint, ParsedRemoteURL | None]:
    ctx = as_context(ctx)
    credentials = ctx.get(_CREDENTIALS_KEY)
    if not isinstance(credentials, dict) or not credentials:
        return HTTPCredential(), GitHTTPEndpoint(), None
    remote = ctx.get(_REMOTE_KEY)
    remote = remote if isinstance(remote, str) else ""
    for arg in args:
        lower = arg.lower()
        if lower.startswith(("https://", "http://")):
            remote = arg
            break
        if "://" in arg and is_ssh_reference(arg):
            return HTTPCredential(), GitHTTPEndpoint(), None
        if "@" in arg:
            try:
                parse_ssh_remote(arg)
            except Exception:
                pass
            else:
                return HTTPCredential(), GitHTTPEndpoint(), None
    parsed = _empty_remote(remote)
    if parsed is None or parsed.scheme not in ("https", "http"):
        return HTTPCredential(), GitHTTPEndpoint(), None
    try:
        endpoint = parse_git_http_endpoint(f"{parsed.scheme}://{parsed.netloc}")
    except Exception:
        return HTTPCredential(), GitHTTPEndpoint(), None
    credential = credentials.get(endpoint.scope()) or HTTPCredential()
    if credential.username == "":
        credential = HTTPCredential(username="x-access-token", token=credential.token)
    return credential, endpoint, parsed


def scoped_credential_helper() -> str:
    return (
        "!f() {\n"
        '\t\ttest "$1" = get || exit 0\n'
        "\t\tprotocol= host=\n"
        '\t\twhile IFS= read -r line && test -n "$line"; do\n'
        '\t\t\tcase "$line" in\n'
        "\t\t\t\tprotocol=*) protocol=${line#protocol=} ;;\n"
        "\t\t\t\thost=*) host=${line#host=} ;;\n"
        "\t\t\tesac\n"
        "\t\tdone\n"
        f'\t\ttest "$protocol" = "${GIT_HTTP_SCHEME_ENV}" || exit 0\n'
        "\t\thost=$(printf '%s' \"$host\" | tr '[:upper:]' '[:lower:]')\n"
        '\t\tcase "$protocol" in\n'
        "\t\t\thttp) port=80 ;;\n"
        "\t\t\thttps) port=443 ;;\n"
        "\t\t\t*) exit 0 ;;\n"
        "\t\tesac\n"
        f"\t\turlhost=${GIT_HTTP_URL_HOST_ENV}\n"
        '\t\tcase "${host%:$port}" in\n'
        f'\t\t\t"${GIT_HTTP_HOST_ENV}"|"${{urlhost%:$port}}")\n'
        f"\t\t\t\tprintf 'username=%s\\npassword=%s\\n' \"${GIT_HTTP_USER_ENV}\" \"${GIT_HTTP_PASS_ENV}\" ;;\n"
        "\t\tesac\n"
        "\t}; f"
    )


def scoped_http_auth_args(credential: HTTPCredential) -> list[str]:
    args = ["-c", "credential.helper="]
    if credential.token != "":
        args.extend(["-c", "credential.helper=" + scoped_credential_helper()])
    return args


def private_http_home(ctx: Context | None) -> tuple[str, Any]:
    from .ssh import uses_ssh

    if uses_ssh(ctx):
        return "", None
    home = tempfile.mkdtemp(prefix="hhcortex-git-home-")

    def close() -> None:
        cleanup_home(home)

    return home, close


def redact_context_git_secrets(ctx: Context | None, text: str) -> str:
    ctx = as_context(ctx)
    credentials = ctx.get(_CREDENTIALS_KEY)
    if isinstance(credentials, dict):
        for credential in credentials.values():
            if isinstance(credential, dict):
                token = str(credential.get("token", ""))
            else:
                token = str(getattr(credential, "token", ""))
            text = redact(text, token)
    return text


def home_env(env: list[str], home: str) -> list[str]:
    if home:
        return with_env_value(env, "HOME", home)
    return env


def cleanup_home(home: str) -> None:
    if not home:
        return
    import shutil

    shutil.rmtree(home, ignore_errors=True)


def path_is_dir(value: str) -> bool:
    return Path(value).is_dir()
