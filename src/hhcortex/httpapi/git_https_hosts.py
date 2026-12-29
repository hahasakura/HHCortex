"""Platform Git HTTPS host authorization."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .server import HandlerBase
from .ssh_host_trust import _is_duplicate_error, read_platform_git_host_revision

HTTPS_HOST_LOOKUP_TIMEOUT_SECONDS = 5.0
ADDRESSES_REQUIRED_ERROR = "请确认该 Git 主机允许连接的 IP 地址"
ADDRESS_NOT_UNICAST_ERROR = "Git HTTPS 主机授权需要可路由的单播 IP 地址"
IPV6_LITERAL_OWN_ONLY_ERROR = "IPv6 主机只能授权其自身地址"
DNS_LOOKUP_ERROR = "平台无法解析可授权的 Git 主机地址，请检查服务端 DNS"


def _authority_hostname(host: str) -> str:
    """Extract the hostname from a normalized authority."""
    value = host or ""
    if value.startswith("["):
        end = value.find("]")
        if end >= 0:
            return value[1:end]
        return value
    if value.count(":") == 1:
        return value.rsplit(":", 1)[0]
    return value


def _parse_ip(raw: object) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if not isinstance(raw, str):
        raise ValueError("invalid IP address")
    text = raw.strip()
    if "%" in text:
        # Keep the zone for the zone rejection, but parse separately.
        address_text, zone = text.rsplit("%", 1)
        if not zone or any(ch in zone for ch in " \t\r\n"):
            raise ValueError("invalid IP address")
        address = ipaddress.ip_address(address_text)
        if isinstance(address, ipaddress.IPv6Address):
            return ipaddress.IPv6Address(f"{address}%{zone}")
        raise ValueError("invalid IP address")
    return ipaddress.ip_address(text)


def _unmap(address: Any) -> Any:
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None:
            return mapped
    return address


def _is_global_unicast(address: Any) -> bool:
    if getattr(address, "scope_id", None):
        return False
    if "%" in str(address):
        return False
    if address.is_unspecified or address.is_loopback or address.is_multicast or address.is_link_local:
        return False
    return not (isinstance(address, ipaddress.IPv4Address) and str(address) == "255.255.255.255")


def _address_sort_key(address: Any) -> tuple[int, int]:
    if isinstance(address, ipaddress.IPv4Address):
        return (0, int(address))
    return (1, int(address))


def approved_git_https_addresses(host: str, addresses: list[Any] | None) -> list[str]:
    if not addresses:
        raise ValueError(ADDRESSES_REQUIRED_ERROR)
    out: list[Any] = []
    for raw in addresses:
        try:
            ip = _parse_ip(raw)
        except ValueError:
            raise ValueError(ADDRESSES_REQUIRED_ERROR) from None
        if "%" in str(ip):
            raise ValueError(ADDRESS_NOT_UNICAST_ERROR)
        ip = _unmap(ip)
        if not _is_global_unicast(ip):
            raise ValueError(ADDRESS_NOT_UNICAST_ERROR)
        out.append(ip)
    out.sort(key=_address_sort_key)
    compact: list[Any] = []
    for ip in out:
        if not compact or compact[-1] != ip:
            compact.append(ip)
    literal_text = _authority_hostname(host)
    try:
        literal = ipaddress.ip_address(literal_text)
    except ValueError:
        literal = None
    if literal is not None and (len(compact) != 1 or compact[0] != literal):
        raise ValueError(IPV6_LITERAL_OWN_ONLY_ERROR)
    return [str(ip) for ip in compact]


def _resolve_ipv4_ipv6(ctx: Any, network: str, host: str) -> list[str]:
    _ = ctx, network
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    out: list[str] = []
    for info in infos:
        sockaddr = info[4]
        address = sockaddr[0]
        if address and address not in out:
            out.append(str(address))
    return out


async def default_lookup_ip(ctx: Any, network: str, host: str) -> list[str]:
    return await asyncio.to_thread(_resolve_ipv4_ipv6, ctx, network, host)


class HttpsHostTrustHandlers(HandlerBase):
    """HTTPS host-trust handler group."""

    def __init__(self, server: Any, lookup_ip: Any = None, **dependencies: Any) -> None:
        super().__init__(server, **dependencies)
        self.lookup_ip = lookup_ip if lookup_ip is not None else default_lookup_ip

    @property
    def hosts_repo(self) -> Any:
        store = getattr(self.server, "store", None) or getattr(self.server, "repo", None)
        if store is None:
            return None
        repo = getattr(store, "https_hosts", None)
        if repo is None:
            repo = getattr(store, "git_https_hosts", None)
        return repo if repo is not None else store

    async def list(self, request: Request) -> Response:
        if not await ac.is_platform_admin(request, self.server):
            return gh.json_response(
                {"error": "只有平台管理员可以管理 Git HTTPS 主机授权"}, 403
            )
        try:
            hosts = await gh.await_maybe(self.hosts_repo.list_platform_git_https_hosts())
        except Exception as exc:
            return gh.respond(exc)
        response = gh.json_response(list(hosts or []))
        response.headers["cache-control"] = "no-store"
        return response

    async def choices(self, request: Request) -> Response:
        user = await ac.request_user(request, True, self.server)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            return gh.json_response({"error": "请先登录"}, 403)
        try:
            hosts = await gh.await_maybe(self.hosts_repo.git_https_host_choices())
        except Exception as exc:
            return gh.respond(exc)
        response = gh.json_response(list(hosts or []))
        response.headers["cache-control"] = "no-store"
        return response

    async def _read_https_host(
        self, request: Request
    ) -> tuple[dict[str, Any] | None, Response | None]:
        try:
            data = await gh.decode_limit(request, None, 16 << 10)
        except gh.HTTPError as exc:
            return None, gh.json_response({"error": exc.message}, exc.status)
        if not isinstance(data, dict):
            return None, gh.json_response({"error": "invalid request body"}, 400)
        raw_host = data.get("host", "")
        raw_platform = data.get("platform", "")
        if raw_host is None:
            raw_host = ""
        if raw_platform is None:
            raw_platform = ""
        if not isinstance(raw_host, str) or not isinstance(raw_platform, str):
            return None, gh.json_response({"error": "invalid request body"}, 400)
        path_host = str((request.path_params or {}).get("host", "") or "")
        if path_host != "":
            raw_host = path_host
        from hhcortex.gitwork.https_host import HTTPSHostScope

        try:
            host = HTTPSHostScope(raw_host)
        except Exception as exc:
            return None, gh.json_response({"error": str(exc)}, 400)
        from hhcortex.domain.user import normalize_git_platform

        platform, ok = normalize_git_platform(raw_platform)
        if not ok:
            return None, gh.json_response({"error": "请选择 Git 托管平台"}, 400)
        raw_addresses = data.get("addresses")
        addresses: list[str] | None
        if raw_addresses is None:
            addresses = None
        elif isinstance(raw_addresses, list):
            addresses = []
            for item in raw_addresses:
                try:
                    address = _parse_ip(item)
                except ValueError:
                    return None, gh.json_response(
                        {"error": "invalid IP address in addresses"}, 400
                    )
                addresses.append(str(address))
        else:
            return None, gh.json_response({"error": "invalid request body"}, 400)
        return {
            "host": host,
            "platform": platform,
            "addresses": addresses,
            "revision": "",
        }, None

    async def preview(self, request: Request) -> Response:
        failed = await ac.platform_admin_write(request, self.server)
        if failed is not None:
            return failed
        entry, error = await self._read_https_host(request)
        if error is not None:
            return error
        assert entry is not None
        status = 400
        addresses = entry["addresses"]
        error_message = ""
        if addresses is None:
            hostname = _authority_hostname(entry["host"])
            try:
                literal = ipaddress.ip_address(hostname)
            except ValueError:
                literal = None
            if literal is not None:
                addresses = [str(literal)]
            else:
                status = 502
                try:
                    addresses = await asyncio.wait_for(
                        gh.await_maybe(
                            self.lookup_ip(None, "ip", hostname)
                        ),
                        timeout=HTTPS_HOST_LOOKUP_TIMEOUT_SECONDS,
                    )
                except Exception:
                    addresses = []
                    error_message = DNS_LOOKUP_ERROR
        if error_message == "":
            try:
                entry["addresses"] = approved_git_https_addresses(
                    entry["host"], addresses
                )
            except Exception as exc:
                error_message = str(exc)
        if error_message != "":
            message = (
                DNS_LOOKUP_ERROR if status == 502 else error_message
            )
            return gh.json_response({"error": message}, status)
        response = gh.json_response(entry)
        response.headers["cache-control"] = "no-store"
        return response

    async def save(self, request: Request) -> Response:
        failed = await ac.platform_admin_write(request, self.server)
        if failed is not None:
            return failed
        entry, error = await self._read_https_host(request)
        if error is not None:
            return error
        assert entry is not None
        try:
            entry["addresses"] = approved_git_https_addresses(
                entry["host"], entry["addresses"]
            )
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        from hhcortex.repo.git_credentials import PlatformGitHTTPSHost

        record = PlatformGitHTTPSHost(
            host=entry["host"],
            platform=entry["platform"],
            addresses=list(entry["addresses"]),
            revision="",
        )
        status = 201
        if request.method.upper() == "POST":
            try:
                await gh.await_maybe(
                    self.hosts_repo.create_platform_git_https_host(record)
                )
            except Exception as exc:
                return self._write_error(exc)
        else:
            revision, revision_error = read_platform_git_host_revision(request)
            if revision_error is not None:
                return revision_error
            status = 200
            try:
                await gh.await_maybe(
                    self.hosts_repo.update_platform_git_https_host(record, revision)
                )
            except Exception as exc:
                return self._write_error(exc)
        response = gh.json_response(record, status)
        response.headers["etag"] = gh.go_quote(record.revision)
        return response

    @staticmethod
    def _write_error(exc: BaseException) -> Response:
        from hhcortex.repo.git_credentials import GitHTTPSHostChangedError

        if _is_duplicate_error(exc):
            return gh.json_response({"error": "该 HTTPS 主机已登记，请更新现有授权"}, 409)
        if isinstance(exc, GitHTTPSHostChangedError) or type(exc).__name__ in (
            "GitHTTPSHostChangedError",
            "ErrGitHTTPSHostChanged",
        ):
            return gh.json_response(
                {
                    "code": "https_host_trust_changed",
                    "error": "主机授权已变更，请刷新后重试",
                },
                412,
            )
        return gh.respond(exc)

    async def remove(self, request: Request) -> Response:
        failed = await ac.platform_admin_write(request, self.server)
        if failed is not None:
            return failed
        path_host = str((request.path_params or {}).get("host", "") or "")
        from hhcortex.gitwork.https_host import HTTPSHostScope

        try:
            host = HTTPSHostScope(path_host)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        revision, revision_error = read_platform_git_host_revision(request)
        if revision_error is not None:
            return revision_error
        try:
            await gh.await_maybe(
                self.hosts_repo.delete_platform_git_https_host(host, revision)
            )
        except Exception as exc:
            return self._write_error(exc)
        return gh.empty_response(204)


def get_https_host_trust_handlers(
    server: Any, lookup_ip: Any = None
) -> HttpsHostTrustHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("git_https_hosts")
    if existing is None:
        existing = HttpsHostTrustHandlers(server, lookup_ip=lookup_ip)
        handlers["git_https_hosts"] = existing
    elif lookup_ip is not None:
        existing.lookup_ip = lookup_ip
    return existing


def register_routes(server: Any) -> None:
    h = get_https_host_trust_handlers(server)
    server.get("/api/platform/git-https-hosts", h.list)
    server.post("/api/platform/git-https-hosts/preview", h.preview)
    server.post("/api/platform/git-https-hosts", h.save)
    server.put("/api/platform/git-https-hosts/:host", h.save)
    server.delete("/api/platform/git-https-hosts/:host", h.remove)
    server.get("/api/git-https-hosts", h.choices)


__all__ = [
    "ADDRESSES_REQUIRED_ERROR",
    "ADDRESS_NOT_UNICAST_ERROR",
    "DNS_LOOKUP_ERROR",
    "HTTPS_HOST_LOOKUP_TIMEOUT_SECONDS",
    "IPV6_LITERAL_OWN_ONLY_ERROR",
    "HttpsHostTrustHandlers",
    "approved_git_https_addresses",
    "default_lookup_ip",
    "get_https_host_trust_handlers",
    "register_routes",
]