"""Git SSH binding and agent relay tests."""

from __future__ import annotations

import base64
import hashlib
import pathlib
import shutil
import socket
import struct
import sys
import threading
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

import hhcortex.gitwork as gw
from hhcortex.domain.constants import RunnerSSHKnownHostsWireLimit
from hhcortex.domain.models import GitSSHKnownHosts
from hhcortex.gitwork import ssh_agent_relay

_BUILTIN_LINES = gw.BUILTIN_KNOWN_HOSTS.splitlines()


def _builtin_public_key(index: int = 0) -> str:
    _hosts, rest = _BUILTIN_LINES[index].split(" ", 1)
    return rest + "\n"


def _ed25519_pem() -> tuple[str, str]:
    private = ed25519.Ed25519PrivateKey.generate()
    pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public = private.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    ).decode()
    return pem, public


def _public_blob(public_text: str) -> bytes:
    return base64.b64decode(public_text.split(" ", 1)[1])


def _ssh_string(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


def _read_frame(stream: socket.socket) -> bytes:
    header = b""
    while len(header) < 4:
        chunk = stream.recv(4 - len(header))
        if not chunk:
            raise EOFError
        header += chunk
    length = struct.unpack(">I", header)[0]
    body = b""
    while len(body) < length:
        chunk = stream.recv(length - len(body))
        if not chunk:
            raise EOFError
        body += chunk
    return body


def _agent_round_trip(stream: socket.socket, payload: bytes) -> bytes:
    stream.sendall(struct.pack(">I", len(payload)) + payload)
    return _read_frame(stream)


def _agent_identities(stream: socket.socket) -> list[tuple[bytes, str]]:
    response = _agent_round_trip(stream, bytes([ssh_agent_relay.SSH_AGENT_REQUEST_IDENTITIES]))
    assert response[0] == ssh_agent_relay.SSH_AGENT_IDENTITIES_ANSWER
    count = struct.unpack(">I", response[1:5])[0]
    offset = 5
    keys: list[tuple[bytes, str]] = []
    for _ in range(count):
        length = struct.unpack(">I", response[offset : offset + 4])[0]
        offset += 4
        blob = response[offset : offset + length]
        offset += length
        comment_len = struct.unpack(">I", response[offset : offset + 4])[0]
        offset += 4
        comment = response[offset : offset + comment_len]
        offset += comment_len
        keys.append((blob, comment.decode()))
    return keys


def _agent_sign(stream: socket.socket, blob: bytes, message: bytes) -> bytes:
    payload = (
        bytes([ssh_agent_relay.SSH_AGENT_SIGN_REQUEST])
        + _ssh_string(blob)
        + _ssh_string(message)
        + struct.pack(">I", 0)
    )
    response = _agent_round_trip(stream, payload)
    assert response[0] == ssh_agent_relay.SSH_AGENT_SIGN_RESPONSE
    length = struct.unpack(">I", response[1:5])[0]
    signature_blob = response[5 : 5 + length]
    sig_len = struct.unpack(">I", signature_blob[0:4])[0]
    sig_offset = 4
    sig_type = signature_blob[sig_offset : sig_offset + sig_len]
    sig_offset += sig_len
    value_len = struct.unpack(">I", signature_blob[sig_offset : sig_offset + 4])[0]
    sig_offset += 4
    value = signature_blob[sig_offset : sig_offset + value_len]
    assert sig_type == b"ssh-ed25519"
    return value


def test_bind_ssh_remotes_rewrites_sorted_urls_after_existing_config() -> None:
    keyed = "ssh://git@git.example.org:2222/group/b.git"
    plain = "git@gitlab.com:group/a.git"
    env = {"GIT_CONFIG_COUNT": "1"}
    bindings, remotes = gw.bind_ssh_remotes(env, {keyed: "KEY", plain: ""})
    assert len(bindings) == 1
    assert len(remotes) == 1
    remote = gw.ParseSSHRemote(keyed)
    digest = hashlib.sha256(remote.url.encode()).digest()
    alias = "lf-" + digest[:16].hex()
    got = bindings[0]
    assert got.alias == alias
    assert got.key == "KEY"
    assert got.remote == remote
    assert remotes[0] == remote
    want = {
        "GIT_CONFIG_COUNT": "3",
        "GIT_CONFIG_KEY_1": "url." + plain + ".insteadOf",
        "GIT_CONFIG_VALUE_1": plain,
        "GIT_CONFIG_KEY_2": "url." + remote.alias_url(alias) + ".insteadOf",
        "GIT_CONFIG_VALUE_2": keyed,
    }
    assert env == want


def test_bind_ssh_remotes_rejects_invalid_remote() -> None:
    env: dict[str, str] = {}
    with pytest.raises(gw.GitError):
        gw.bind_ssh_remotes(env, {"https://example.com/a.git": "KEY"})


def test_start_ssh_without_assigned_key_only_rewrites_urls(tmp_path: pathlib.Path) -> None:
    raw = "git@gitlab.com:group/a.git"
    env: dict[str, str] = {}
    session = gw.StartSSH(None, env, {raw: ""}, gw.SSHSessionOptions(root=str(tmp_path)))
    session.close()
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_VALUE_0"] == raw
    assert env["GIT_SSH_VARIANT"] == "ssh"
    assert env["GIT_SSH_COMMAND"] != ""


def test_start_ssh_hosts_binds_by_endpoint(tmp_path: pathlib.Path) -> None:
    env: dict[str, str] = {}
    session = gw.StartSSHHosts(
        None,
        env,
        {"git.example.org:22": "", "other.example.org:2222": " "},
        gw.SSHSessionOptions(root=str(tmp_path)),
    )
    assert len(env) == 0
    session.close()
    with pytest.raises(gw.GitError):
        gw.StartSSHHosts(
            None,
            {},
            {"git.example.org": "KEY"},
            gw.SSHSessionOptions(root=str(tmp_path)),
        )
    remote = gw.SSHRemote(host="git.example.org", port="22")
    assert gw.SSH_Binding(remote=remote, alias="lf-x", key="", match="git.example.org").matchHost() == "git.example.org"
    assert gw.SSH_Binding(remote=remote, alias="lf-x", key="").matchHost() == "lf-x"


def test_builtin_known_hosts_trust_github_only(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, "")
    pinned = gw.sshHostKeys(
        None,
        [
            gw.SSHRemote(host="github.com", port="22"),
            gw.SSHRemote(host="ssh.github.com", port="443"),
        ],
    )
    text = pinned.decode()
    assert "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl" in text
    assert "[ssh.github.com]:443 ssh-rsa" in text
    with pytest.raises(gw.GitError) as excinfo:
        gw.sshHostKeys(None, [gw.SSHRemote(host="git.example.org", port="22")])
    assert gw.SSH_KNOWN_HOSTS_ENV in str(excinfo.value)
    path = tmp_path / "known_hosts"
    path.write_text(
        "git.example.org ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, str(path))
    gw.sshHostKeys(
        None,
        [
            gw.SSHRemote(host="git.example.org", port="22"),
            gw.SSHRemote(host="github.com", port="22"),
        ],
    )


def test_platform_ssh_known_hosts_are_scoped_and_take_precedence(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _builtin_public_key(0)
    host = "[gitlab.example.org]:2222"
    remote = "ssh://git@gitlab.example.org:2222/team/app.git"
    legacy_host = "legacy.example.org"
    platform_file = tmp_path / "platform_known_hosts"
    content = (
        host
        + ",gitlab.example.org,unrelated.example.org "
        + key
        + "*.example.org "
        + key
        + "unassigned.example.org "
        + key
    )
    platform_file.write_text(content, encoding="utf-8")
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, str(platform_file))
    platform = gw.SSHKnownHostsForKeys(
        None, {remote: "identity", "git@unassigned.example.org:group/repo": ""}
    )
    assert platform is not None
    assert platform.entries == host + " " + key
    assert platform.read_failed is False

    local_file = tmp_path / "runner_known_hosts"
    local_file.write_text("@cert-authority " + host + " " + key + legacy_host + " " + key, encoding="utf-8")
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, str(local_file))
    ctx = gw.WithSSHKnownHosts(None, platform)
    pinned = gw.sshHostKeys(
        ctx,
        [
            gw.SSHRemote(host="gitlab.example.org", port="2222"),
            gw.SSHRemote(host=legacy_host, port="22"),
        ],
    )
    assert pinned.decode() == platform.entries + legacy_host + " " + key
    with pytest.raises(gw.GitError):
        gw.sshHostKeys(ctx, [gw.SSHRemote(host="gitlab.example.org", port="22")])

    repo = gw.ParseSSHRemote(remote)
    platform_file.write_text("@revoked " + platform.entries, encoding="utf-8")
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, str(platform_file))
    revoked = gw.SSHKnownHostsForKeys(None, {repo.endpoint(): "identity"})
    assert revoked is not None
    assert revoked.entries == "@revoked " + platform.entries
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, "")
    with pytest.raises(gw.GitError) as excinfo:
        gw.sshHostKeys(gw.WithSSHKnownHosts(None, revoked), [repo])
    assert "未获信任" in str(excinfo.value)


def test_runner_ssh_revocation_survives_platform_known_hosts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builtin_key = _builtin_public_key(0)
    platform_key = _builtin_public_key(1)
    path = tmp_path / "known_hosts"
    path.write_text("github.com " + platform_key, encoding="utf-8")
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, str(path))
    platform = gw.SSHKnownHostsForKeys(None, {"github.com:22": "identity"})
    assert platform is not None
    revoked = "@revoked github.com " + builtin_key
    path.write_text(revoked, encoding="utf-8")
    ctx = gw.WithSSHKnownHosts(None, platform)
    pinned = gw.sshHostKeys(ctx, [gw.SSHRemote(host="github.com", port="22")])
    assert revoked in pinned.decode()


def test_unreadable_platform_ssh_known_hosts_fails_closed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, str(tmp_path / "missing"))
    platform = gw.SSHKnownHostsForKeys(None, {"github.com:22": "identity"})
    assert isinstance(platform, GitSSHKnownHosts)
    assert platform.read_failed is True
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, "")
    ctx = gw.WithSSHKnownHosts(None, platform)
    with pytest.raises(gw.GitError) as excinfo:
        gw.sshHostKeys(ctx, [gw.SSHRemote(host="github.com", port="22")])
    assert "无法读取平台" in str(excinfo.value)


def test_ssh_host_trust_registry_read_failure_uses_known_hosts_fallbacks(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    public_key = _builtin_public_key(0)
    host = "git.example.org"
    configured = "@revoked github.com " + public_key + host + " " + public_key
    path = tmp_path / "known_hosts"
    path.write_text(configured, encoding="utf-8")
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, str(path))
    keys = {"github.com:22": "identity", host + ":22": "identity"}

    def lookup(_ctx: object, _scopes: object) -> tuple[bytes, RuntimeError]:
        return ("registry.example.org " + public_key).encode(), RuntimeError("registry unavailable")

    ctx = gw.WithSSHKnownHostsLookup(None, lookup)
    platform = gw.SSHKnownHostsForKeys(ctx, keys)
    assert platform is not None
    assert platform.read_failed is False
    assert "@revoked github.com " + public_key in platform.entries
    assert host + " " + public_key in platform.entries

    remotes = [gw.SSHRemote(host="github.com", port="22"), gw.SSHRemote(host=host, port="22")]
    pins = gw.sshHostKeys(gw.SnapshotSSHKnownHostsLookup(ctx, keys), remotes).decode()
    assert "github.com ssh-rsa " in pins
    assert "@revoked github.com " + public_key in pins
    assert host + " " + public_key in pins
    with pytest.raises(gw.GitError):
        gw.sshHostKeys(ctx, [gw.SSHRemote(host="registry.example.org", port="22")])
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, "")
    runner_pins = gw.sshHostKeys(gw.WithSSHKnownHosts(None, platform), remotes).decode()
    assert runner_pins == pins
    assert gw.SSHKnownHostsForKeys(ctx, keys) is None


def test_oversized_platform_ssh_known_hosts_fails_closed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    public_key = _builtin_public_key(0)
    host = "gitlab.example.org"
    line = host + " " + public_key
    lines = RunnerSSHKnownHostsWireLimit // (len(line) + 1) + 1
    path = tmp_path / "known_hosts"
    path.write_text(line * lines, encoding="utf-8")
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, str(path))
    platform = gw.SSHKnownHostsForKeys(None, {host + ":22": "identity"})
    assert platform is not None
    assert platform.too_large is True
    assert platform.read_failed is False
    assert platform.entries == ""
    path.write_text(line, encoding="utf-8")
    ctx = gw.WithSSHKnownHosts(None, platform)
    with pytest.raises(gw.GitError) as excinfo:
        gw.sshHostKeys(ctx, [gw.SSHRemote(host=host, port="22")])
    assert "超过大小上限" in str(excinfo.value)


def test_agent_session_config_and_protocol(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, "")
    pem, public_text = _ed25519_pem()
    socket_path = "/workspace/runtime/agent"
    root = tmp_path / "root"
    root.mkdir()
    env: dict[str, str] = {}
    session = gw.StartSSH(
        None,
        env,
        {"git@github.com:team/repo.git": pem},
        gw.SSHSessionOptions(
            root=str(root), client_root="/workspace/runtime", agent_socket=socket_path
        ),
    )
    try:
        entries = list(root.iterdir())
        assert len(entries) == 1
        config = (entries[0] / "config").read_text(encoding="utf-8")
        assert "IdentityAgent " + socket_path + "\n" in config
        assert not (entries[0] / "agent").exists()
        assert session.ServeRelay is not None
        host, guest = socket.socketpair()
        thread = threading.Thread(target=session.serve_relay, args=(host,), daemon=True)
        thread.start()
        try:
            keys = _agent_identities(guest)
            blob = _public_blob(public_text)
            assert [item[0] for item in keys] == [blob]
            message = b"Git SSH test request"
            signature = _agent_sign(guest, blob, message)
            serialization.load_ssh_public_key(public_text.encode()).verify(signature, message)
        finally:
            host.close()
            guest.close()
            thread.join(timeout=2)
    finally:
        session.close()


@pytest.mark.skipif(sys.platform != "linux", reason="relay requires AF_UNIX under /tmp")
def test_ssh_agent_relay_signs_with_session_key(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(gw.SSH_KNOWN_HOSTS_ENV, "")
    pem, public_text = _ed25519_pem()
    relay_dir = "/tmp/lf-git-ssh-test-" + hashlib.sha256(pem.encode()).hexdigest()[:12]
    socket_path = relay_dir + "/agent"
    root = tmp_path / "root"
    root.mkdir()
    env: dict[str, str] = {}
    session = gw.StartSSH(
        None,
        env,
        {"git@github.com:team/repo.git": pem},
        gw.SSHSessionOptions(
            root=str(root), client_root="/workspace/runtime", agent_socket=socket_path
        ),
    )
    try:
        entries = list(root.iterdir())
        assert len(entries) == 1
        config = (entries[0] / "config").read_text(encoding="utf-8")
        assert "IdentityAgent " + socket_path + "\n" in config
        assert not (entries[0] / "agent").exists()
        assert session.ServeRelay is not None
        host, guest = socket.socketpair()
        done: list[BaseException | None] = []

        def relay() -> None:
            try:
                gw.RunSSHAgentRelay(relay_dir, guest, guest)
            except BaseException as exc:
                done.append(exc)

        relay_thread = threading.Thread(target=relay, daemon=True)
        relay_thread.start()
        try:
            ready = host.recv(1)
            assert ready == b"\n"
            serve_thread = threading.Thread(target=session.ServeRelay, args=(host,), daemon=True)
            serve_thread.start()
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            deadline = time.time() + 5
            while True:
                try:
                    client.connect(socket_path)
                    break
                except OSError:
                    if time.time() > deadline:
                        raise
                    time.sleep(0.01)
            try:
                keys = _agent_identities(client)
                blob = _public_blob(public_text)
                assert [item[0] for item in keys] == [blob]
                message = b"Git SSH test request"
                signature = _agent_sign(client, blob, message)
                serialization.load_ssh_public_key(public_text.encode()).verify(signature, message)
                host.close()
                relay_thread.join(timeout=5)
                assert not relay_thread.is_alive()
                assert done == []
                assert not pathlib.Path(relay_dir).exists()
                with pytest.raises(OSError):
                    _agent_identities(client)
            finally:
                client.close()
        finally:
            guest.close()
            if relay_thread.is_alive():
                shutil.rmtree(relay_dir, ignore_errors=True)
    finally:
        session.close()