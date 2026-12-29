"""Remote URL validation shared by clones and checkouts."""

from __future__ import annotations

from urllib.parse import urlsplit

ALLOWED_PROTOCOLS = "https:http:ssh:git:file"
AllowedProtocols = ALLOWED_PROTOCOLS

_NETWORK_SCHEMES = {"https", "http", "ssh", "git", "git+ssh", "ssh+git"}
_UNRESERVED = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~+")


class RemoteURLError(ValueError):
    """Invalid repository remote URL."""


def _is_transport_name(value: str) -> bool:
    return value != "" and all(ch in _UNRESERVED for ch in value)


def _scp_host(value: str) -> tuple[str, bool]:
    colon = value.find(":")
    if colon < 0:
        return "", False
    if (
        colon == 1
        and value[0].isalpha()
        and len(value) > 2
        and value[2] in ("\\", "/")
    ):
        return "", False
    slash = value.find("/")
    if slash >= 0 and slash < colon:
        return "", False
    host_part = value[:colon]
    if host_part.startswith("["):
        end = value.find("]:")
        if end < 0:
            return "", False
        host_part = value[1:end]
    at = host_part.rfind("@")
    if at >= 0:
        host_part = host_part[at + 1 :]
    return host_part, True


def scp_host(value: str) -> tuple[str, bool]:
    return _scp_host(value)


def validate_remote_url(raw: str, allow_local: bool = False) -> None:
    value = (raw or "").strip()
    if value == "":
        raise RemoteURLError("仓库地址为空")
    if value.startswith("-"):
        raise RemoteURLError("仓库地址不能以 - 开头")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise RemoteURLError("仓库地址包含控制字符")
    double = value.find("::")
    if double >= 0 and _is_transport_name(value[:double]):
        raise RemoteURLError(f'不支持的仓库地址协议 "{value[:double]}"')
    triple = value.find("://")
    if triple >= 0:
        scheme = value[:triple].lower()
        if scheme == "file":
            if not allow_local:
                raise RemoteURLError("仅平台管理员可以使用本地仓库路径")
            return
        if scheme not in _NETWORK_SCHEMES:
            raise RemoteURLError(f'不支持的仓库地址协议 "{scheme}"，请使用 https 或 ssh')
        try:
            parts = urlsplit(value)
            hostname = parts.hostname or ""
        except ValueError:
            raise RemoteURLError("仓库地址无法解析") from None
        if hostname == "":
            raise RemoteURLError("仓库地址无法解析")
        if hostname.startswith("-"):
            raise RemoteURLError("仓库地址主机名不能以 - 开头")
        return
    host, ok = _scp_host(value)
    if ok:
        if host == "" or host.startswith("-"):
            raise RemoteURLError("仓库地址主机名无效")
        return
    if not allow_local:
        raise RemoteURLError("仅平台管理员可以使用本地仓库路径")


ValidateRemoteURL = validate_remote_url