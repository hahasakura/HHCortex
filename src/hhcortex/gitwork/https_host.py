"""HTTPS/HTTP host scopes and credential helper helpers."""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

from ..domain.https_host import GitHTTPEndpoint, parse_git_http_endpoint
from ..domain.https_host import https_host_scope as _domain_https_host_scope
from .auth import with_env_value


def https_host_scope(raw: str) -> str:
    return _domain_https_host_scope(raw)


HTTPSHostScope = https_host_scope


def git_http_remote_endpoint(remote: str) -> tuple[GitHTTPEndpoint, bool]:
    try:
        parts = urlsplit((remote or "").strip())
        if parts.scheme not in ("https", "http") or not parts.netloc:
            return GitHTTPEndpoint(), False
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return GitHTTPEndpoint(), False
    if not host:
        return GitHTTPEndpoint(), False
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority = f"{authority}:{port}"
    try:
        endpoint = parse_git_http_endpoint(f"{parts.scheme}://{authority}")
    except Exception:
        return GitHTTPEndpoint(), False
    return endpoint, True


GitHTTPRemoteEndpoint = git_http_remote_endpoint


def https_remote_host(remote: str) -> tuple[str, bool]:
    endpoint, ok = git_http_remote_endpoint(remote)
    if not ok or endpoint.scheme != "https":
        return "", False
    return endpoint.authority, True


HTTPSRemoteHost = https_remote_host


def git_credential_scope(protocol: str, host: str) -> tuple[str, bool]:
    proto = (protocol or "").strip().lower()
    if proto == "https":
        try:
            return https_host_scope(host), True
        except Exception:
            return "", False
    if proto == "http":
        try:
            endpoint = parse_git_http_endpoint("http://" + host)
        except Exception:
            return "", False
        if endpoint.scheme == "http":
            return endpoint.scope(), True
    return "", False


GitCredentialScope = git_credential_scope


def _go_url_string(parts) -> str:
    scheme, netloc, path, query, fragment = parts
    return urlunsplit((scheme, netloc, path, query, fragment))


def plain_http_redirect_disabled_url(remote_url: str) -> str:
    """Return the URL without password userinfo (username preserved)."""
    parts = urlsplit(remote_url)
    if parts.username is not None:
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if parts.port is not None:
            host = f"{host}:{parts.port}"
        netloc = f"{parts.username}@{host}"
        return _go_url_string((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    return remote_url


def with_plain_http_redirects_disabled(env: list[str], remote) -> list[str]:
    """Disable redirects for a plain-HTTP credential endpoint."""
    if remote is None:
        url_match = ""
    elif isinstance(remote, str):
        url_match = plain_http_redirect_disabled_url(remote)
    else:
        url_match = plain_http_redirect_disabled_url(str(remote))
    count = 0
    for entry in env:
        if entry.startswith("GIT_CONFIG_COUNT="):
            try:
                count = int(entry.split("=", 1)[1])
            except ValueError:
                count = 0
    index = str(count)
    env = with_env_value(env, "GIT_CONFIG_COUNT", str(count + 1))
    env = with_env_value(env, f"GIT_CONFIG_KEY_{index}", f"http.{url_match}.followRedirects")
    return with_env_value(env, f"GIT_CONFIG_VALUE_{index}", "false")


WithPlainHTTPRedirectsDisabled = with_plain_http_redirects_disabled