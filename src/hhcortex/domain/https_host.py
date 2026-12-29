"""Git host/endpoint parsing helpers."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass

from .user import DomainError

_HTTPS_HOST_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
_ALL_DIGITS = re.compile(r"^[0-9]+$")
_HEX_NUMBER = re.compile(r"^0x[0-9a-f]+$")

# HTTP basic-auth users of the private-adapter and OAuth Git tokens.
HTTP_USER = "private"
OAUTH_HTTP_USER = "oauth2"

err_https_host = DomainError("请输入 HTTPS Git 主机名或 IPv6 地址。IPv6 带端口时请用 [fd00::2]:8443")
err_http_host = DomainError("请输入有效的 HTTP Git 主机或 IP 地址。IPv6 请用方括号")


@dataclass
class GitHTTPEndpoint:
    scheme: str = ""
    authority: str = ""

    def scope(self) -> str:
        if self.scheme == "http":
            return self.url()
        return self.authority

    def url(self) -> str:
        return self.scheme + "://" + self.authority

    def hostname(self) -> str:
        return _split_authority(self.authority)[0]

    def port(self) -> str:
        if port := _split_authority(self.authority)[1]:
            return port
        return git_http_default_port(self.scheme)


def git_http_default_port(scheme: str) -> str:
    if scheme == "http":
        return "80"
    return "443"


def hostname(endpoint: GitHTTPEndpoint) -> str:
    """Compatibility alias for ``GitHTTPEndpoint.Hostname``."""
    return endpoint.hostname()


def _split_authority(authority: str) -> tuple[str, str]:
    """Split a normalized authority into (hostname, port)."""
    if authority.startswith("["):
        end = authority.find("]")
        if end < 0:
            return authority, ""
        host = authority[1:end]
        rest = authority[end + 1 :]
        if rest.startswith(":"):
            return host, rest[1:]
        return host, ""
    if ":" in authority:
        host, port = authority.rsplit(":", 1)
        return host, port
    return authority, ""


def https_host_scope(raw: str) -> str:
    """Canonical HTTPS authority for Git credentials and delivery links."""
    try:
        endpoint = parse_git_http_endpoint(raw)
    except DomainError:
        raise err_https_host from None
    if endpoint.scheme != "https":
        raise err_https_host
    return endpoint.authority


def valid_https_host_name(host: str) -> bool:
    if host == "" or len(host) > 253:
        return False
    labels = host.split(".")
    for label in labels:
        if len(label) > 63 or not _HTTPS_HOST_LABEL.match(label):
            return False
    return not _ALL_DIGITS.match(labels[-1])


def parse_git_http_endpoint(raw: str) -> GitHTTPEndpoint:
    """Parse an explicit HTTP(S) endpoint or a legacy HTTPS authority."""
    s = raw.strip().lower()
    scheme, sep, rest = s.partition("://")
    has_scheme = sep != ""
    invalid = err_https_host
    if has_scheme:
        if scheme == "http":
            invalid = err_http_host
        elif scheme == "https":
            pass
        else:
            raise invalid
        s = rest
    else:
        scheme = "https"
    s = s.removesuffix("/")
    if s == "" or any(ch in s for ch in "/@?#*% \t\r\n"):
        raise invalid
    if not has_scheme and s.count(":") > 1 and not s.startswith("["):
        s = "[" + s + "]"
    host = s
    port = ""
    bracketed = s.startswith("[")
    if bracketed and s.endswith("]"):
        host = s[1:-1]
    elif ":" in s:
        if s.startswith("["):
            end = s.find("]")
            if end < 0 or end + 1 >= len(s) or s[end + 1] != ":":
                raise invalid
            host = s[1:end]
            port = s[end + 2 :]
        else:
            if s.count(":") != 1:
                raise invalid
            host, port = s.split(":", 1)
        try:
            n = int(port)
        except ValueError:
            raise invalid from None
        if str(n) != port or n < 1 or n > 65535:
            raise invalid
    if bracketed:
        try:
            ip = ipaddress.IPv6Address(host)
        except ValueError:
            raise invalid from None
        if ip.ipv4_mapped is not None or "%" in host:
            raise invalid
        host = "[" + str(ip) + "]"
    else:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None:
            if scheme != "http" or not isinstance(ip, ipaddress.IPv4Address):
                raise invalid
        elif not valid_https_host_name(host) or (
            scheme == "http" and _HEX_NUMBER.match(host[host.rfind(".") + 1 :])
        ):
            raise invalid
    if port != "" and port != git_http_default_port(scheme):
        host += ":" + port
    return GitHTTPEndpoint(scheme=scheme, authority=host)


def split_token(raw: str) -> tuple[str, str]:
    """Extract the HTTP Basic user and raw token (Gitwork's SplitToken)."""
    raw = (raw or "").strip()
    if raw == "":
        return HTTP_USER, ""
    lower = raw.lower()
    if lower.startswith(OAUTH_HTTP_USER + ":"):
        token = raw[len(OAUTH_HTTP_USER) + 1 :].strip()
        if token:
            return OAUTH_HTTP_USER, token
    if lower.startswith(HTTP_USER + ":"):
        token = raw[len(HTTP_USER) + 1 :].strip()
        if token:
            return HTTP_USER, token
    return HTTP_USER, raw