"""SSH bindings, managed known-hosts trust and session setup."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import shutil
import socket
import struct
import tempfile
import threading
from dataclasses import dataclass, field
from typing import Any

from cryptography.hazmat.primitives import serialization

from ..domain.git_ssh import (
    SSH_KEY_HINT,
    SSH_KNOWN_HOSTS_ENV,
    SSHRemote,
    join_host_port,
    parse_ssh_identity,
)
from ..domain.models import GitSSHKnownHosts
from .context import Context, as_context
from .util import ErrSSHKeyRequired, GitError, go_quote

SSH_KNOWN_HOSTS_ENV = SSH_KNOWN_HOSTS_ENV  # noqa: PLW0127
SSHKnownHostsEnv = SSH_KNOWN_HOSTS_ENV
SSHKeyHint = SSH_KEY_HINT


def SSHKnownHostsLookup(ctx: Any, scopes: list[str]) -> Any:
    raise NotImplementedError

_SSH_KEYS_KEY = "ssh_keys"
_SSH_REMOTE_KEY = "ssh_remote"
_KNOWN_HOSTS_KEY = "ssh_known_hosts"
_KNOWN_HOSTS_LOOKUP_KEY = "ssh_known_hosts_lookup"
_RUNNER_WIRE_LIMIT = 1048576
_CLAIM_FIELD_PREFIX_LEN = len(',"gitSshKnownHosts":')

BUILTIN_KNOWN_HOSTS = (
    "github.com,[ssh.github.com]:443 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n"
    "github.com,[ssh.github.com]:443 ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwFB9nkt5YRrYMjNuG5N87uRgg6CLrbo5wAdT/y6v0mKV0U2w0WZ2YB/++Tpockg=\n"
    "github.com,[ssh.github.com]:443 ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6+PKCUXaDbC7qtbW8gIkhL7aGCsOr/C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXkE2YEFXV1JHnsKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMjA2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6XyvxvjJwbz0wQZ75XK5tKSb7FNyeIEs4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+EjqoTwvqNj4kqx5QUCI0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/WnwH6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk=\n"
)
builtinKnownHosts = BUILTIN_KNOWN_HOSTS


def _ssh_error(message: str) -> GitError:
    return GitError(message)


def normalize_ssh_private_key(value: str) -> str:
    raw = (value or "").strip().replace("\r\n", "\n") + "\n"
    if len(raw.encode("utf-8")) > 16 << 10:
        raise GitError("Git SSH 私钥不能超过 16 KiB")
    if (value or "").strip() == "":
        raise ErrSSHKeyRequired()
    parse_ssh_identity(raw)
    return raw


NormalizeSSHPrivateKey = normalize_ssh_private_key


@dataclass
class _LoadedIdentity:
    key: Any
    public_blob: bytes
    key_type: str
    public_line: str


def parse_ssh_identity_key(value: str) -> _LoadedIdentity:
    if (value or "").strip() == "":
        raise ErrSSHKeyRequired()
    try:
        key = serialization.load_ssh_private_key(value.encode("utf-8"), password=None)
    except Exception as exc:
        text = str(exc).lower()
        if "encrypted" in text or "password" in text or "passphrase" in text:
            raise GitError("Git SSH 密钥需要口令，无法用于无人值守；请使用单独生成的无口令部署密钥") from None
        raise GitError("Git SSH 私钥格式无效，请粘贴完整的 OpenSSH 或 PEM 私钥") from None
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    public_text = public.decode("ascii")
    key_type, blob_text = public_text.split(" ", 1)
    blob = base64.b64decode(blob_text)
    return _LoadedIdentity(key=key, public_blob=blob, key_type=key_type, public_line=public_text + "\n")


def _sha256_fingerprint(blob: bytes) -> str:
    digest = hashlib.sha256(blob).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _normalize_known_host(scope: str) -> str:
    host = scope.strip()
    port = "22"
    if host.startswith("["):
        end = host.find("]")
        if end >= 0:
            host_only = host[1:end]
            rest = host[end + 1 :]
            if rest.startswith(":"):
                port = rest[1:]
            host = host_only
    elif host.count(":") == 1:
        host, port = host.split(":", 1)
    elif host.count(":") > 1:
        host_only = host
        host = host_only
    host = host.lower()
    if port == "22":
        if ":" in host:
            return f"[{host}]"
        return host
    return f"[{host}]:{port}"


def normalize_known_host(scope: str) -> str:
    return _normalize_known_host(scope)


def _parse_known_hosts_line(line: str) -> tuple[str, list[str], str, bytes] | None:
    text = line.strip()
    if not text or text.startswith("#"):
        return None
    fields = text.split()
    marker = ""
    if fields and fields[0].startswith("@"):
        marker = fields[0][1:]
        fields = fields[1:]
    if len(fields) < 3:
        return None
    if marker not in ("", "revoked", "cert-authority"):
        return None
    hosts = fields[0].split(",")
    key_type = fields[1]
    try:
        blob = base64.b64decode(fields[2].encode("ascii"), validate=True)
    except Exception:
        return None
    if len(blob) < 4:
        return None
    length = struct.unpack(">I", blob[:4])[0]
    if length > len(blob) - 4:
        return None
    try:
        embedded = blob[4 : 4 + length].decode("ascii")
    except UnicodeDecodeError:
        return None
    if embedded != key_type:
        return None
    return marker, hosts, key_type, blob


def _authorized_line(key_type: str, blob: bytes) -> str:
    return f"{key_type} {base64.b64encode(blob).decode('ascii')}\n"


@dataclass
class _HostPins:
    keys: bytearray = field(default_factory=bytearray)
    revocations: bytearray = field(default_factory=bytearray)


def matching_ssh_known_hosts(content: bytes, endpoints: set[str]) -> dict[str, _HostPins]:
    matches: dict[str, _HostPins] = {}
    text = content.decode("utf-8", errors="replace")
    for line in text.split("\n"):
        parsed = _parse_known_hosts_line(line)
        if parsed is None:
            continue
        marker, hosts, key_type, blob = parsed
        for host in hosts:
            lowered = host.lower()
            if lowered not in endpoints:
                continue
            pins = matches.setdefault(lowered, _HostPins())
            auth = _authorized_line(key_type, blob)
            if marker == "revoked":
                pins.revocations.extend(f"@revoked {lowered} {auth}".encode())
            else:
                if marker == "cert-authority":
                    pins.keys.extend(b"@cert-authority ")
                pins.keys.extend(f"{lowered} {auth}".encode())
    return matches


def _read_configured_ssh_known_hosts(ctx: Context, scopes: list[str]) -> bytes:
    content = b""
    path = os.environ.get(SSH_KNOWN_HOSTS_ENV, "").strip()
    if path != "":
        try:
            with open(path, "rb") as handle:
                content = handle.read()
        except OSError:
            raise GitError(f"无法读取 {SSH_KNOWN_HOSTS_ENV} 指定的主机密钥文件") from None
    lookup = ctx.get(_KNOWN_HOSTS_LOOKUP_KEY)
    if lookup is not None:
        managed, error = _invoke_known_hosts_lookup(lookup, ctx, scopes)
        if error is not None:
            logging.getLogger(__name__).warning("read platform Git SSH host trust registry: %s", error)
        elif managed:
            content = content + b"\n" + managed
    return content


def _invoke_known_hosts_lookup(lookup, ctx: Context, scopes: list[str]) -> tuple[bytes, Any]:
    try:
        result = lookup(ctx, scopes)
    except Exception as exc:
        return b"", exc
    if isinstance(result, tuple) and len(result) == 2:
        data, err = result
        if err:
            return b"", err
        return (data or b""), None
    return result or b"", None


def ssh_host_keys(ctx: Context | None, remotes: list[SSHRemote]) -> bytes:
    context = as_context(ctx)
    scopes = [join_host_port(remote.host, remote.port) for remote in remotes]
    endpoints = {_normalize_known_host(scope) for scope in scopes}
    platform_entries = b""
    platform = context.get(_KNOWN_HOSTS_KEY)
    if isinstance(platform, GitSSHKnownHosts):
        if platform.read_failed:
            raise GitError(f"无法读取平台 {SSH_KNOWN_HOSTS_ENV} 指定的主机密钥文件")
        if platform.too_large:
            raise GitError(f"平台下发的 SSH 主机密钥超过大小上限，请检查平台设置和 {SSH_KNOWN_HOSTS_ENV}")
        platform_entries = platform.entries.encode("utf-8")
    local_entries = _read_configured_ssh_known_hosts(context, scopes)
    platform_matches = matching_ssh_known_hosts(platform_entries, endpoints)
    local_matches = matching_ssh_known_hosts(local_entries, endpoints)
    builtin_matches = matching_ssh_known_hosts(BUILTIN_KNOWN_HOSTS.encode("utf-8"), endpoints)
    pinned = bytearray()
    bundled = bytearray()
    for endpoint in sorted(endpoints):
        platform_pins = platform_matches.get(endpoint, _HostPins())
        local_pins = local_matches.get(endpoint, _HostPins())
        defaults = builtin_matches.get(endpoint, _HostPins())
        pinned.extend(local_pins.revocations)
        pinned.extend(platform_pins.revocations)
        keys = platform_pins.keys if platform_pins.keys else local_pins.keys
        if not keys and not defaults.keys:
            raise GitError(
                f"SSH 主机 {endpoint} 未获信任。请平台管理员在「平台管理 → Git 主机信任」核验并登记公钥，"
                f"部署也可通过 {SSH_KNOWN_HOSTS_ENV} 配置"
            )
        pinned.extend(keys)
        bundled.extend(defaults.revocations)
        bundled.extend(defaults.keys)
    return bytes(pinned + bundled)


def ssh_known_host_scopes(key_sets: list[dict[str, str]]) -> list[str]:
    scopes: set[str] = set()
    for keys in key_sets:
        for target, key in keys.items():
            if (key or "").strip() == "":
                continue
            try:
                from .ssh_remote import ssh_host_scope

                endpoint = ssh_host_scope(target)
            except Exception:
                continue
            scopes.add(endpoint)
    return sorted(scopes)


def ssh_known_hosts_for_keys(ctx: Context | None, *key_sets: dict[str, str]) -> GitSSHKnownHosts | None:
    context = as_context(ctx)
    scopes = ssh_known_host_scopes(list(key_sets))
    if not scopes:
        return None
    endpoints = {_normalize_known_host(scope) for scope in scopes}
    try:
        content = _read_configured_ssh_known_hosts(context, scopes)
    except Exception:
        return GitSSHKnownHosts(read_failed=True)
    matches = matching_ssh_known_hosts(content, endpoints)
    if not matches:
        return None
    entries = "".join(
        bytes(matches[endpoint].revocations + matches[endpoint].keys).decode("utf-8", errors="replace")
        for endpoint in sorted(matches)
    )
    pins = GitSSHKnownHosts(entries=entries)
    encoded = json.dumps({"entries": entries}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) + _CLAIM_FIELD_PREFIX_LEN > _RUNNER_WIRE_LIMIT:
        return GitSSHKnownHosts(too_large=True)
    return pins


SSHKnownHostsForKeys = ssh_known_hosts_for_keys


def with_ssh_known_hosts_lookup(ctx: Context | None, lookup) -> Context:
    base = as_context(ctx)
    if lookup is None or base.get(_KNOWN_HOSTS_LOOKUP_KEY) is not None:
        return base
    return base.with_value(_KNOWN_HOSTS_LOOKUP_KEY, lookup)


WithSSHKnownHostsLookup = with_ssh_known_hosts_lookup


def snapshot_ssh_known_hosts_lookup(ctx: Context | None, *key_sets: dict[str, str]) -> Context:
    base = as_context(ctx)
    lookup = base.get(_KNOWN_HOSTS_LOOKUP_KEY)
    scopes = ssh_known_host_scopes(list(key_sets))
    if lookup is None or not scopes:
        return base
    data, error = _invoke_known_hosts_lookup(lookup, base, scopes)

    def snapshot(_ctx: Any, _scopes: Any) -> tuple[bytes, Any]:
        return data, error

    return base.with_value(_KNOWN_HOSTS_LOOKUP_KEY, snapshot)


SnapshotSSHKnownHostsLookup = snapshot_ssh_known_hosts_lookup


def with_ssh_known_hosts(ctx: Context | None, known_hosts: GitSSHKnownHosts | None) -> Context:
    base = as_context(ctx)
    if known_hosts is None:
        return base
    return base.with_value(_KNOWN_HOSTS_KEY, known_hosts)


WithSSHKnownHosts = with_ssh_known_hosts


def with_ssh_keys(ctx: Context | None, keys: dict[str, str]) -> Context:
    return as_context(ctx).with_value(_SSH_KEYS_KEY, keys)


WithSSHKeys = with_ssh_keys


def with_ssh_remote(ctx: Context | None, remote: str) -> Context:
    return as_context(ctx).with_value(_SSH_REMOTE_KEY, remote)


WithSSHRemote = with_ssh_remote


def uses_ssh(ctx: Context | None) -> bool:
    remote = as_context(ctx).get(_SSH_REMOTE_KEY)
    return isinstance(remote, str) and remote != ""


UsesSSH = uses_ssh


def ssh_remote_context_value(ctx: Context | None) -> str:
    remote = as_context(ctx).get(_SSH_REMOTE_KEY)
    return remote if isinstance(remote, str) else ""


@dataclass
class SSH_Binding:
    remote: SSHRemote
    alias: str
    key: str
    match: str = ""

    @property
    def Remote(self) -> SSHRemote:
        return self.remote

    def match_host(self) -> str:
        return self.match or self.alias

    def matchHost(self) -> str:
        return self.match_host()


sshBinding = SSH_Binding


def bind_ssh_remotes(environment: dict[str, str], keys: dict[str, str]) -> tuple[list[SSH_Binding], list[SSHRemote]]:
    urls = sorted(keys)
    bindings: list[SSH_Binding] = []
    remotes: list[SSHRemote] = []
    try:
        config_count = int(environment.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        config_count = 0
    for raw in urls:
        try:
            from .ssh_remote import parse_ssh_remote, remote_alias_url

            remote = parse_ssh_remote(raw)
        except Exception as exc:
            raise GitError(str(exc)) from None
        destination = raw
        key = keys.get(raw, "")
        if key != "":
            digest = hashlib.sha256(remote.url.encode()).digest()[:16]
            alias = "lf-" + digest.hex()
            destination = remote_alias_url(remote, alias)
            bindings.append(SSH_Binding(remote=remote, alias=alias, key=key))
            remotes.append(remote)
        suffix = str(config_count)
        environment["GIT_CONFIG_KEY_" + suffix] = f"url.{destination}.insteadOf"
        environment["GIT_CONFIG_VALUE_" + suffix] = raw
        config_count += 1
    environment["GIT_CONFIG_COUNT"] = str(config_count)
    return bindings, remotes


BindSSHRemotes = bind_ssh_remotes
bindSSHRemotes = bind_ssh_remotes
sshHostKeys = ssh_host_keys


@dataclass
class SSHSessionOptions:
    root: str = ""
    client_root: str = ""
    agent_socket: str = ""

    @property
    def Root(self) -> str:
        return self.root

    @property
    def ClientRoot(self) -> str:
        return self.client_root

    @property
    def AgentSocket(self) -> str:
        return self.agent_socket


@dataclass
class SSHSession:
    cleanup: Any = None
    serve_relay: Any = None

    @property
    def ServeRelay(self):
        return self.serve_relay

    def close(self) -> None:
        if self.cleanup is not None:
            cleanup = self.cleanup
            self.cleanup = None
            cleanup()

    Close = close


def shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _agent_socket_stream(keyring: list[_LoadedIdentity], stream: Any):
    from .ssh_agent_relay import serve_agent_stream

    serve_agent_stream(keyring, stream)


def _start_local_agent(dir_path: str, keyring: list[_LoadedIdentity]) -> tuple[Any, Any]:
    path = os.path.join(dir_path, "agent")
    alias_dir = None
    if len(path) >= 100:
        alias_dir = tempfile.mkdtemp(prefix="lf-ssh-", dir="/tmp")
        os.symlink(dir_path, os.path.join(alias_dir, "d"))
        path = os.path.join(alias_dir, "d", "agent")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(path)
    sock.listen()
    clients: list[Any] = []
    closed = False
    lock = threading.Lock()

    def serve_loop() -> None:
        while True:
            try:
                conn, _addr = sock.accept()
            except OSError:
                return
            with lock:
                if closed:
                    conn.close()
                    return
                clients.append(conn)
            threading.Thread(target=_handle_agent_client, args=(keyring, conn, clients, lock), daemon=True).start()

    threading.Thread(target=serve_loop, daemon=True).start()

    def stop() -> None:
        nonlocal closed
        try:
            sock.close()
        except OSError:
            pass
        with lock:
            closed = True
            for conn in clients:
                try:
                    conn.close()
                except OSError:
                    pass
        if alias_dir:
            shutil.rmtree(alias_dir, ignore_errors=True)

    return stop, path


def _handle_agent_client(keyring: list[_LoadedIdentity], conn: Any, clients: list[Any], lock: threading.Lock) -> None:
    from .ssh_agent_relay import serve_agent_stream

    try:
        serve_agent_stream(keyring, conn)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass
        with lock:
            if conn in clients:
                clients.remove(conn)


def start_ssh_session(
    ctx: Context | None,
    environment: dict[str, str],
    bindings: list[SSH_Binding],
    remotes: list[SSHRemote],
    opts: SSHSessionOptions,
) -> SSHSession:
    environment["GIT_SSH_VARIANT"] = "ssh"
    if not bindings:
        environment["GIT_SSH_COMMAND"] = "sh -c 'echo \"未配置 Git SSH 密钥，请在个人配置中添加\" >&2; exit 1' --"
        return SSHSession()
    pinned = ssh_host_keys(ctx, remotes)
    keyring: list[_LoadedIdentity] = []
    public_lines: dict[str, str] = {}
    public_blobs: dict[str, bytes] = {}
    for item in bindings:
        if item.key not in public_lines:
            identity = parse_ssh_identity_key(item.key)
            keyring.append(identity)
            public_lines[item.key] = identity.public_line
            public_blobs[item.key] = identity.public_blob
    agent_socket = opts.agent_socket or "./agent"
    config_lines: list[str] = []
    for item in bindings:
        remote = item.remote
        config_lines.append(
            f"Match originalhost {item.match_host()} exec \"test %p = {remote.port}\"\n"
            f"  HostName {remote.host}\n"
            f"  HostKeyAlias {_normalize_known_host(join_host_port(remote.host, remote.port))}\n"
            f"  ProxyCommand none\n"
            f"  IdentityAgent {agent_socket}\n"
            f"  IdentityFile ./{item.alias}.pub\n"
            f"  UserKnownHostsFile ./known_hosts\n"
        )
    config_lines.append(
        "Host *\n"
        "  ProxyCommand /bin/false\n"
        "  IdentityAgent none\n"
        "  UserKnownHostsFile /dev/null\n"
        "  GlobalKnownHostsFile /dev/null\n"
        "  StrictHostKeyChecking yes\n"
        "  CheckHostIP no\n"
        "  UpdateHostKeys no\n"
        "  BatchMode yes\n"
        "  PreferredAuthentications publickey\n"
        "  IdentitiesOnly yes\n"
        "  ForwardAgent no\n"
        "  ClearAllForwardings yes\n"
        "  ControlMaster no\n"
        "  ConnectTimeout 15\n"
    )
    config = "".join(config_lines)
    root = opts.root or None
    try:
        dir_path = tempfile.mkdtemp(prefix="lf-ssh-", dir=root)
    except OSError as exc:
        raise GitError(f"create Git SSH session: {exc}") from None
    files: dict[str, bytes] = {"config": config.encode(), "known_hosts": pinned}
    for item in bindings:
        files[item.alias + ".pub"] = public_lines[item.key].encode()
    try:
        for name, content in files.items():
            path = os.path.join(dir_path, name)
            with open(path, "wb") as handle:
                handle.write(content)
            os.chmod(path, 0o600)
    except OSError as exc:
        shutil.rmtree(dir_path, ignore_errors=True)
        raise GitError(f"write Git SSH session configuration: {exc}") from None
    stop_local = None
    serve_relay = None
    if opts.agent_socket == "":
        try:
            stop_local, _ = _start_local_agent(dir_path, keyring)
        except Exception as exc:
            shutil.rmtree(dir_path, ignore_errors=True)
            raise GitError(f"start Git SSH agent: {exc}") from None
    else:
        def serve_relay(stream: Any) -> None:
            _agent_socket_stream(keyring, stream)

    client_dir = dir_path
    if opts.client_root:
        client_dir = os.path.join(opts.client_root, os.path.basename(dir_path))
    environment["GIT_SSH_COMMAND"] = f"cd {shell_quote(client_dir)} && exec ssh -F ./config"
    cleaned = False

    def cleanup() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        if stop_local is not None:
            stop_local()
        shutil.rmtree(dir_path, ignore_errors=True)

    return SSHSession(cleanup=cleanup, serve_relay=serve_relay)


def start_ssh(
    ctx: Context | None,
    environment: dict[str, str],
    keys: dict[str, str],
    opts: SSHSessionOptions | None = None,
) -> SSHSession:
    options = opts or SSHSessionOptions()
    if not keys:
        return SSHSession()
    bindings, remotes = bind_ssh_remotes(environment, keys)
    return start_ssh_session(ctx, environment, bindings, remotes, options)


StartSSH = start_ssh


def start_ssh_hosts(
    ctx: Context | None,
    environment: dict[str, str],
    keys: dict[str, str],
    opts: SSHSessionOptions | None = None,
) -> SSHSession:
    options = opts or SSHSessionOptions()
    endpoints = sorted(endpoint for endpoint, key in keys.items() if (key or "").strip() != "")
    if not endpoints:
        return SSHSession()
    bindings: list[SSH_Binding] = []
    remotes: list[SSHRemote] = []
    for endpoint in endpoints:
        host, port = _split_host_port(endpoint)
        if host is None:
            raise GitError(f"invalid Git SSH host {go_quote(endpoint)}")
        remote = SSHRemote(url="", user="", host=host.lower(), path="", port=port)
        digest = hashlib.sha256(join_host_port(remote.host, remote.port).encode()).digest()[:16]
        alias = "lf-" + digest.hex()
        bindings.append(SSH_Binding(remote=remote, alias=alias, key=keys[endpoint], match=remote.host))
        remotes.append(remote)
    return start_ssh_session(ctx, environment, bindings, remotes, options)


StartSSHHosts = start_ssh_hosts


def _split_host_port(endpoint: str) -> tuple[str | None, str]:
    if endpoint.startswith("["):
        end = endpoint.find("]")
        if end < 0 or end + 1 >= len(endpoint) or endpoint[end + 1] != ":":
            return None, ""
        host = endpoint[1:end]
        port = endpoint[end + 2 :]
    elif endpoint.count(":") == 1:
        host, port = endpoint.split(":", 1)
    else:
        return None, ""
    if host == "" or port == "":
        return None, ""
    return host, port


def ssh_command_environment(ctx: Context | None, args: list[str]) -> tuple[dict[str, str] | None, Any, Exception | None]:
    context = as_context(ctx)
    remote = ssh_remote_context_value(context)
    if remote == "":
        return None, lambda: None, None
    args = list(args)
    if len(args) >= 2 and args[0] == "-C":
        args = args[2:]
    if args and args[0] in ("clone", "fetch", "pull", "push", "ls-remote"):
        keys = context.get(_SSH_KEYS_KEY)
        keys = keys if isinstance(keys, dict) else {}
        key = keys.get(remote, "")
        if key == "":
            message = f"{remote}: {ErrSSHKeyRequired().args[0]}"
            return None, None, GitError(message)
        environment: dict[str, str] = {}
        try:
            session = start_ssh(context, environment, {remote: key}, SSHSessionOptions())
        except GitError as exc:
            return None, None, exc
        return environment, session.close, None
    return None, lambda: None, None
