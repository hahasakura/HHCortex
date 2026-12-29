"""SSH remote parsing and host scope validation.

Reuses the domain SSH helpers and exposes compatibility method aliases.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from ..domain import git_ssh

_SSH_SCP = re.compile(r"^([^@]+)@(\[[^\]]+\]|[^:/]+):(.+)$")


@dataclass
class SSHRemote:
    url: str = ""
    user: str = ""
    host: str = ""
    path: str = ""
    port: str = "22"

    @property
    def URL(self) -> str:
        return self.url

    @property
    def User(self) -> str:
        return self.user

    @property
    def Host(self) -> str:
        return self.host

    @property
    def Path(self) -> str:
        return self.path

    @property
    def Port(self) -> str:
        return self.port

    def endpoint(self) -> str:
        return git_ssh.join_host_port(self.host, self.port)

    def Endpoint(self) -> str:
        return self.endpoint()

    def alias_url(self, alias: str) -> str:
        if self.url.startswith("ssh://"):
            return "ssh://" + self.user + "@" + git_ssh.join_host_port(alias, self.port) + self.path
        return self.user + "@" + alias + ":" + self.path

    def aliasURL(self, alias: str) -> str:
        return self.alias_url(alias)


def parse_ssh_remote(raw: str) -> SSHRemote:
    remote = git_ssh.parse_ssh_remote(raw)
    return SSHRemote(
        url=remote.url,
        user=remote.user,
        host=remote.host,
        path=remote.path,
        port=remote.port,
    )


ParseSSHRemote = parse_ssh_remote


def ssh_host_scope(raw: str) -> str:
    return git_ssh.ssh_host_scope(raw)


SSHHostScope = ssh_host_scope


def is_ssh_reference(raw: str) -> bool:
    value = trim_clone_reference(raw)
    lowered = value.lower()
    if "://" in lowered:
        scheme = lowered.split("://", 1)[0]
        return scheme in ("ssh", "git+ssh", "ssh+git")
    if "::" in value:
        from .remote import _is_transport_name

        index = value.find("::")
        if _is_transport_name(value[:index]):
            return False
    from .remote import _scp_host

    _host, ok = _scp_host(value)
    return ok


IsSSHReference = is_ssh_reference


def trim_clone_reference(raw: str) -> str:
    return git_ssh.trim_clone_reference(raw)


TrimCloneReference = trim_clone_reference


def split_ssh_remote(raw: str) -> tuple[str, str, str, str, bool]:
    value = trim_clone_reference(raw)
    if len(value) > 2048 or any(ch in value for ch in " \t\r\n%?#\\"):
        return "", "", "", "", False
    port = "22"
    if value.startswith("ssh://"):
        try:
            parts = urlsplit(value)
        except ValueError:
            return "", "", "", "", False
        if parts.password is not None or not parts.username or parts.hostname is None:
            return "", "", "", "", False
        if parts.netloc.endswith(":"):
            return "", "", "", "", False
        try:
            explicit = parts.port
        except ValueError:
            return "", "", "", "", False
        if explicit is not None:
            if explicit < 1 or explicit > 65535:
                return "", "", "", "", False
            port = str(explicit)
        hostport = parts.netloc.rsplit("@", 1)[-1]
        if hostport.startswith("["):
            end = hostport.find("]")
            if end < 0:
                return "", "", "", "", False
            host = hostport[1:end]
        else:
            host = hostport.rsplit(":", 1)[0] if ":" in hostport else hostport
        return parts.username, host, parts.path, port, True
    match = _SSH_SCP.match(value)
    if match is None:
        return "", "", "", "", False
    return match.group(1), match.group(2).strip("[]"), match.group(3), port, True


SplitSSHRemote = split_ssh_remote


def valid_ssh_repo_path(path: str) -> bool:
    import re

    if not re.fullmatch(r"[A-Za-z0-9_.~/-]+", path or ""):
        return False
    for part in (path or "").lstrip("/").split("/"):
        if part in ("", ".", ".."):
            return False
    last = (path or "")[(path or "").rfind("/") + 1 :]
    return last.removesuffix(".git") != ""


ValidSSHRepoPath = valid_ssh_repo_path


def remote_endpoint(remote: SSHRemote) -> str:
    return git_ssh.join_host_port(remote.host, remote.port)


def remote_alias_url(remote: SSHRemote, alias: str) -> str:
    return remote.alias_url(alias)