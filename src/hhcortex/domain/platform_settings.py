"""Platform settings public URL validation."""

from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

from .user import DomainError

PublicURLMaxLen = 512

err_public_url_loopback = DomainError("回环地址只有本机能打开，发到 IM 里点不开，仅适合本机联调")

ErrPublicURLLoopback = err_public_url_loopback


def _split_host_port(host: str) -> tuple[str, str, bool] | None:
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return None
        remainder = host[end + 1 :]
        if remainder == "":
            return host[1:end], "", False
        if not remainder.startswith(":"):
            return None
        return host[1:end], remainder[1:], True
    if ":" in host:
        name, port = host.rsplit(":", 1)
        if ":" in name:
            return None
        return name, port, True
    return host, "", False


def normalize_public_url(raw: str) -> tuple[str, DomainError | None]:
    value = (raw or "").strip()
    if value == "":
        return "", None
    if len(value.encode("utf-8")) > PublicURLMaxLen:
        raise DomainError("地址过长")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise DomainError("地址格式无法识别，请填写 http(s)://主机 形式")
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https"):
        raise DomainError("地址必须以 http:// 或 https:// 开头")
    netloc = parsed.netloc
    _userinfo, sep, hostport = netloc.rpartition("@")
    if not sep:
        hostport = netloc
    has_port = False
    port = ""
    host_raw = hostport
    if hostport != "":
        split = _split_host_port(hostport)
        if split is None:
            raise DomainError("地址格式无法识别，请填写 http(s)://主机 形式")
        host_raw, port, has_port = split
    if host_raw == "":
        raise DomainError("地址缺少主机名")
    if sep or parsed.username is not None or parsed.password is not None:
        raise DomainError("地址不能包含用户名或密码")
    if parsed.query != "" or parsed.fragment != "":
        raise DomainError("地址不能包含查询参数或锚点")
    path = parsed.path.removesuffix("/")
    if path != "":
        raise DomainError("地址不能包含路径，只填到主机和端口")
    if port != "" and not (port.isascii() and port.isdigit()):
        raise DomainError("地址格式无法识别，请填写 http(s)://主机 形式")
    if has_port:
        if port == "":
            raise DomainError("端口必须为 1 到 65535")
        number = int(port, 10)
        if number == 0 or number > 65535:
            raise DomainError("端口必须为 1 到 65535")
    host = host_raw
    normalized = parsed.scheme + "://" + netloc.lower()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.is_unspecified:
            raise DomainError("这是监听地址，不是访问地址，请填服务器的 IP 或域名")
        if ip.is_link_local:
            raise DomainError("链路本地地址无法作为访问地址")
        if ip.is_loopback:
            return normalized, err_public_url_loopback
    if host.lower() == "localhost":
        return normalized, err_public_url_loopback
    return normalized, None


def usable_public_url(raw: str) -> bool:
    value = (raw or "").strip()
    if value == "":
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return False
    parsed = urlparse(value)
    return parsed.scheme in ("http", "https") and parsed.netloc != ""