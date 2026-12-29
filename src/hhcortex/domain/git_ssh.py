"""Git SSH remote and private-key parsing.

Starting an SSH session for a run belongs to the run execution layer, not here.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization

from .user import DomainError

SSH_KNOWN_HOSTS_ENV = "AGENTFLOW_GIT_SSH_KNOWN_HOSTS"

SSH_KEY_HINT = "请到「个人配置 → Git SSH 密钥」为该 SSH 主机添加私钥，并在代码托管平台为对应公钥授予仓库权限"

err_ssh_key_required = DomainError("未配置 Git SSH 密钥。" + SSH_KEY_HINT)
err_ssh_host = DomainError(
    "请输入 SSH 主机名，可附带端口，例如 gitlab.com 或 git.example.org:2222"
)
err_ssh_remote = DomainError(
    "请使用 Git SSH 地址，例如 git@gitlab.com:group/repo.git 或 ssh://git@git.example.org:2222/group/repo.git"
)

_SSH_USER = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_SSH_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*$")
_SSH_PATH = re.compile(r"^[A-Za-z0-9_.~/-]+$")
_SSH_SCP = re.compile(r"^([^@]+)@(\[[^\]]+\]|[^:/]+):(.+)$")
_SSH_URL_SCHEMES = ("ssh", "git+ssh", "ssh+git")


@dataclass
class SSHRemote:
    url: str = ""
    user: str = ""
    host: str = ""
    path: str = ""
    port: str = "22"

    def endpoint(self) -> str:
        return join_host_port(self.host, self.port)

    def alias_url(self, alias: str) -> str:
        if self.url.startswith("ssh://"):
            return "ssh://" + self.user + "@" + join_host_port(alias, self.port) + self.path
        return self.user + "@" + alias + ":" + self.path


def join_host_port(host: str, port: str) -> str:
    """net.JoinHostPort: bracket an IPv6 host."""
    if ":" in host:
        return "[" + host + "]:" + port
    return host + ":" + port


def trim_clone_reference(raw: str) -> str:
    s = (raw or "").strip().strip("\"'").strip()
    s = s.removeprefix("git clone ")
    return s.strip().strip("\"'")


def is_ssh_reference(raw: str) -> bool:
    """Report whether a clone address uses SSH, including malformed ones."""
    s = trim_clone_reference(raw)
    if "://" in s:
        scheme = s.split("://", 1)[0].lower()
        return scheme in _SSH_URL_SCHEMES
    return _SSH_SCP.match(s) is not None


def parse_ssh_remote(raw: str) -> SSHRemote:
    """Parse a Git SSH URL or scp-style address without credentials."""
    s = trim_clone_reference(raw)
    if len(s) > 2048 or any(ch in s for ch in " \t\r\n%?#\\"):
        raise err_ssh_remote
    user, host, path, port = _split_ssh_remote(s)
    host = host.lower()
    try:
        host = str(ipaddress.ip_address(host))
    except ValueError:
        if not _SSH_HOST.match(host) or ".." in host:
            raise err_ssh_remote from None
    if not _SSH_USER.match(user) or not _valid_ssh_repo_path(path):
        raise err_ssh_remote
    # An absolute SSH URL and a path relative to the account's home keep
    # their distinct forms.
    if s.startswith("ssh://"):
        url = "ssh://" + user + "@" + join_host_port(host, port) + path
    else:
        host_part = "[" + host + "]" if ":" in host else host
        url = user + "@" + host_part + ":" + path
    return SSHRemote(url=url, user=user, host=host, path=path, port=port)


def _split_ssh_remote(s: str) -> tuple[str, str, str, str]:
    port = "22"
    if s.startswith("ssh://"):
        try:
            parts = urlsplit(s)
        except ValueError:
            raise err_ssh_remote from None
        if not parts.username or parts.hostname is None:
            raise err_ssh_remote
        netloc = parts.netloc
        if netloc.endswith(":"):
            raise err_ssh_remote
        if parts.password is not None:
            raise err_ssh_remote
        try:
            explicit_port = parts.port
        except ValueError:
            raise err_ssh_remote from None
        if explicit_port is not None:
            if explicit_port < 1 or explicit_port > 65535:
                raise err_ssh_remote
            port = str(explicit_port)
        return parts.username, parts.hostname, parts.path, port
    match = _SSH_SCP.match(s)
    if match is None:
        raise err_ssh_remote
    return match.group(1), match.group(2).strip("[]"), match.group(3), port


def _valid_ssh_repo_path(path: str) -> bool:
    if not _SSH_PATH.match(path):
        return False
    for part in path.lstrip("/").split("/"):
        if part in ("", ".", ".."):
            return False
    last = path[path.rfind("/") + 1 :]
    return last.removesuffix(".git") != ""


def ssh_host_scope(raw: str) -> str:
    """Normalize a hostname with an optional port, or an SSH URL."""
    try:
        return parse_ssh_remote(raw).endpoint()
    except DomainError:
        pass
    address = (raw or "").strip()
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        ip = None
    if ip is not None and getattr(ip, "scope_id", None) is None:
        return join_host_port(str(ip), "22")
    if "/" not in address and "@" not in address:
        try:
            return parse_ssh_remote("ssh://git@" + address + "/repo").endpoint()
        except DomainError:
            pass
    raise err_ssh_host


def normalize_ssh_private_key(value: str) -> str:
    """Validate a pasted private key and return its normalized text."""
    value = (value or "").strip().replace("\r\n", "\n") + "\n"
    if len(value.encode("utf-8")) > 16 << 10:
        raise DomainError("Git SSH 私钥不能超过 16 KiB")
    parse_ssh_identity(value)
    return value


def parse_ssh_identity(value: str) -> None:
    """Reject blank, passphrase-protected and malformed private keys."""
    if not (value or "").strip():
        raise err_ssh_key_required
    try:
        serialization.load_ssh_private_key(value.encode("utf-8"), password=None)
    except TypeError as err:
        if "encrypted" in str(err).lower() or "password" in str(err).lower():
            raise DomainError(
                "Git SSH 密钥需要口令，无法用于无人值守；请使用单独生成的无口令部署密钥"
            ) from None
        raise DomainError("Git SSH 私钥格式无效，请粘贴完整的 OpenSSH 或 PEM 私钥") from None
    except (ValueError, UnsupportedAlgorithm) as err:
        if "encrypted" in str(err).lower():
            raise DomainError(
                "Git SSH 密钥需要口令，无法用于无人值守；请使用单独生成的无口令部署密钥"
            ) from None
        raise DomainError("Git SSH 私钥格式无效，请粘贴完整的 OpenSSH 或 PEM 私钥") from None


__all__ = [
    "SSH_KEY_HINT",
    "SSH_KNOWN_HOSTS_ENV",
    "SSHRemote",
    "err_ssh_host",
    "err_ssh_key_required",
    "err_ssh_remote",
    "is_ssh_reference",
    "join_host_port",
    "normalize_ssh_private_key",
    "parse_ssh_identity",
    "parse_ssh_remote",
    "ssh_host_scope",
    "trim_clone_reference",
]