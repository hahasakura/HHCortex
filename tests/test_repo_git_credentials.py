"""Git credential, SSH key and platform host-trust repository tests."""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Self

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from hhcortex import repo
from hhcortex.domain import git_ssh, models
from hhcortex.domain import user as user_rules
from hhcortex.repo import git_credentials
from hhcortex.repo import users as users_mod


class TokenServer:
    def __init__(self) -> None:
        self.calls = 0
        self.forms: list[bytes] = []
        self.release = asyncio.Event()
        self.hang = False
        self._server: asyncio.AbstractServer | None = None
        self.url = ""

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        assert self._server.sockets
        port = self._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.release.set()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in header.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1].strip() or 0)
            body = await reader.readexactly(length) if length else b""
            self.calls += 1
            self.forms.append(body)
            if self.hang:
                await self.release.wait()
                return
            payload = b'{"access_token":"access-new","refresh_token":"refresh-new","expires_in":7200}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(payload)).encode()
                + b"\r\nConnection: close\r\n\r\n"
                + payload
            )
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


def _configure_token_env(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("AGENTFLOW_GONGFENG_OAUTH_CLIENT_ID", "app")
    monkeypatch.setenv("AGENTFLOW_GONGFENG_OAUTH_CLIENT_SECRET", "sec")
    monkeypatch.setenv("AGENTFLOW_GONGFENG_OAUTH_REDIRECT_URI", "http://127.0.0.1/cb")
    monkeypatch.setenv("AGENTFLOW_GONGFENG_OAUTH_TOKEN_URL", url)


async def test_gongfeng_oauth_survives_login_and_refreshes(monkeypatch):
    git_credentials._gongfeng_gates.clear()
    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "git.review.test")
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(users_mod.User(login_name="example-owner"))
        user = await users.user_by_login_name("example-owner")
        assert user is not None
        expires = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1)
        await users.save_gongfeng_oauth(user.id, "access-old", "refresh-old", expires)
        await users.put_user(
            users_mod.User(id=user.id, login_name="example-owner", chinese_name="刷新")
        )
        stored = await users.user(user.id)
        assert stored is not None
        assert stored.git_token == "access-old"
        assert stored.gongfeng_refresh_token == "refresh-old"

        public = user_rules.public_user(stored)
        assert public.git_token_oauth is True
        assert public.git_hub_credential_configured is False
        assert public.git_token == ""
        assert public.gongfeng_refresh_token == ""

        async with TokenServer() as server:
            _configure_token_env(monkeypatch, server.url)
            assert await users.managed_git_credential(user.id) == "oauth2:access-new"
            assert server.calls == 1
            form = server.forms[0].decode()
            assert "grant_type=refresh_token" in form
            assert "refresh_token=refresh-old" in form
            assert "client_secret=sec" in form

        stored = await users.user(user.id)
        assert stored is not None
        assert stored.git_token == "access-new"
        assert stored.gongfeng_refresh_token == "refresh-new"

        managed_host = git_credentials.managed_git_host()
        await users.save_git_http_credential(
            user.id,
            "",
            models.GitHTTPCredentialSecret(
                host=managed_host, name="Personal", platform="gitlab", token="pasted-pat"
            ),
        )
        credential = await users.git_http_credential_for_host(user.id, managed_host)
        assert credential is not None
        assert credential.token == "pasted-pat"

        stored = await users.user(user.id)
        assert stored is not None
        assert stored.git_token == "access-new"
        assert stored.gongfeng_refresh_token == "refresh-new"
    finally:
        git_credentials._gongfeng_gates.clear()
        await st.close()


async def test_gongfeng_refresh_gives_up_on_hanging_endpoint(monkeypatch):
    git_credentials._gongfeng_gates.clear()
    st = await repo.open_test()
    monkeypatch.setattr(git_credentials, "GONGFENG_REFRESH_TIMEOUT_SECONDS", 1.0)
    try:
        users = st.users
        await users.put_user(users_mod.User(login_name="slow-oauth"))
        user = await users.user_by_login_name("slow-oauth")
        assert user is not None
        await users.save_gongfeng_oauth(
            user.id,
            "access-old",
            "refresh-old",
            dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1),
        )
        async with TokenServer() as server:
            server.hang = True
            _configure_token_env(monkeypatch, server.url)
            results = await asyncio.gather(
                *(users.managed_git_credential(user.id) for _ in range(3))
            )
            assert results == ["oauth2:access-old"] * 3
            # One attempt, then the failure gate backs off the queued callers.
            assert server.calls == 1
    finally:
        git_credentials._gongfeng_gates.clear()
        await st.close()


async def test_git_http_credential_editor():
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(users_mod.User(login_name="credential-owner"))
        user = await users.user_by_login_name("credential-owner")
        assert user is not None

        with pytest.raises(repo.GitHTTPTokenRequiredError):
            await users.save_git_http_credential(
                user.id,
                "",
                models.GitHTTPCredentialSecret(
                    host="github.com", name="GitHub", platform="github"
                ),
            )

        await users.save_git_http_credential(
            user.id,
            "",
            models.GitHTTPCredentialSecret(
                host="GitHub.com", name="GitHub", platform="github", token="git-secret"
            ),
        )
        with pytest.raises(repo.GitHTTPCredentialExistsError):
            await users.save_git_http_credential(
                user.id,
                "",
                models.GitHTTPCredentialSecret(
                    host="github.com", name="Duplicate", platform="github", token="other"
                ),
            )

        listed = await users.git_http_credentials(user.id)
        assert [(item.host, item.name, item.platform) for item in listed] == [
            ("github.com", "GitHub", "github")
        ]
        refreshed = await users.user(user.id)
        assert refreshed is not None
        assert refreshed.git_hub_credential_configured is True
        assert refreshed.git_http_credentials_configured is True

        credential = await users.git_http_credential_for_host(user.id, "github.com")
        assert credential is not None and credential.token == "git-secret"

        # An empty token keeps the stored one; the host cannot change.
        credential_id = listed[0].id
        await users.save_git_http_credential(
            user.id,
            credential_id,
            models.GitHTTPCredentialSecret(
                host="github.com", name="Work", platform="github"
            ),
        )
        renamed = await users.git_http_credentials(user.id)
        assert renamed[0].name == "Work"
        credential = await users.git_http_credential_for_host(user.id, "github.com")
        assert credential is not None and credential.token == "git-secret"

        with pytest.raises(repo.RecordNotFoundError):
            await users.save_git_http_credential(
                user.id,
                "not-the-id",
                models.GitHTTPCredentialSecret(
                    host="github.com", name="Work", platform="github"
                ),
            )

        secrets = await users.git_http_credential_secrets(user.id)
        assert secrets["github.com"].token == "git-secret"
        by_id = await users.git_http_credential_by_id(user.id, credential_id)
        assert by_id is not None and by_id.token == "git-secret"
        assert await users.git_http_credential_by_id(user.id, "missing") is None

        with pytest.raises(repo.GitHTTPCredentialManagedError):
            await users.delete_git_http_credential(
                user.id, "managed-internal"
            )
        await users.delete_git_http_credential(user.id, credential_id)
        assert await users.git_http_credentials(user.id) == []
        refreshed = await users.user(user.id)
        assert refreshed is not None
        assert refreshed.git_http_credentials_configured is False
    finally:
        await st.close()


async def test_plaintext_http_host_requires_platform_authorization():
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(users_mod.User(login_name="http-owner"))
        user = await users.user_by_login_name("http-owner")
        assert user is not None
        entry = models.GitHTTPCredentialSecret(
            host="http://git.internal:8080", name="Internal", platform="gitlab", token="plain"
        )
        with pytest.raises(repo.GitHTTPHostUnauthorizedError):
            await users.save_git_http_credential(user.id, "", entry)

        hosts = st.git_http_hosts
        await hosts.create_platform_git_http_host(
            repo.PlatformGitHTTPHost(host="git.internal:8080")
        )
        await users.save_git_http_credential(user.id, "", entry)

        listed = await users.git_http_credentials(user.id)
        assert len(listed) == 1
        assert listed[0].host == "http://git.internal:8080"
        assert listed[0].platform == "other"
        assert await users.git_http_workspace_hosts(user.id) == {
            "http://git.internal:8080": "other"
        }

        with pytest.raises(repo.GitHTTPHostChangedError):
            await hosts.delete_platform_git_http_host("git.internal:8080", "stale")
        entries = await hosts.list_platform_git_http_hosts()
        assert len(entries) == 1 and entries[0].host == "git.internal:8080"
        await hosts.delete_platform_git_http_host(
            "git.internal:8080", entries[0].revision
        )
        assert await users.git_http_credential_for_host(
            user.id, "http://git.internal:8080"
        ) is None
        assert await users.git_http_workspace_hosts(user.id) == {}
    finally:
        await st.close()


async def test_managed_credential_is_listed_and_shadowed_by_a_personal_one(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "git.review.test")
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(users_mod.User(login_name="managed-owner"))
        user = await users.user_by_login_name("managed-owner")
        assert user is not None
        await users.save_gongfeng_oauth(
            user.id,
            "access",
            "refresh",
            dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
        )
        listed = await users.git_http_credentials(user.id)
        assert [(item.host, item.managed, item.platform) for item in listed] == [
            ("git.review.test", True, "gitlab")
        ]
        refreshed = await users.user(user.id)
        assert refreshed is not None
        assert refreshed.git_http_credentials_configured is True

        await users.save_git_http_credential(
            user.id,
            "",
            models.GitHTTPCredentialSecret(
                host="git.review.test", name="Personal", platform="gitlab", token="pat"
            ),
        )
        listed = await users.git_http_credentials(user.id)
        assert [(item.host, item.managed) for item in listed] == [("git.review.test", False)]
        credential = await users.git_http_credential_for_host(
            user.id, "git.review.test"
        )
        assert credential is not None and credential.token == "pat"
    finally:
        await st.close()


async def test_git_ssh_key_editor():
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(users_mod.User(login_name="ssh-owner"))
        user = await users.user_by_login_name("ssh-owner")
        assert user is not None

        with pytest.raises(user_rules.DomainError):
            await users.save_git_ssh_key(user.id, "", "not a host!", "GitLab", "key")

        with pytest.raises(user_rules.DomainError):
            await users.save_git_ssh_key(user.id, "", "gitlab.example.org", "GitLab", "")

        await users.save_git_ssh_key(
            user.id, "", "gitlab.example.org", "GitLab", "test-only first key"
        )
        with pytest.raises(repo.GitSSHKeyExistsError):
            await users.save_git_ssh_key(
                user.id, "", "GITLAB.EXAMPLE.ORG:22", "Duplicate", "test-only duplicate"
            )
        await users.save_git_ssh_key(
            user.id, "", "git.example.org:2222", "Other host", "test-only second key"
        )

        keys = await users.git_ssh_key_descriptions(user.id)
        assert [(key.name, key.host) for key in keys] == [
            ("GitLab", "gitlab.example.org:22"),
            ("Other host", "git.example.org:2222"),
        ]
        refreshed = await users.user(user.id)
        assert refreshed is not None
        assert refreshed.git_ssh_key_configured is True

        first = "git@gitlab.example.org:group/repo.git"
        same_host = "ssh://git@gitlab.example.org:22/group/other.git"
        second = "ssh://git@git.example.org:2222/group/repo.git"
        missing = "git@github.com:org/repo.git"
        invalid = "https://gitlab.example.org/group/repo.git"
        selected = await users.git_ssh_keys_for_remotes(
            user.id, [first, same_host, second, missing, invalid]
        )
        assert selected[first] == "test-only first key"
        assert selected[same_host] == "test-only first key"
        assert selected[second] == "test-only second key"
        assert selected[missing] == ""
        assert selected[invalid] == ""

        # Keeping the key keeps its name; a new key replaces it.
        await users.save_git_ssh_key(user.id, keys[0].id, keys[0].host, "GitLab", "")
        renamed = await users.git_ssh_key_descriptions(user.id)
        assert renamed[0].name == "GitLab"
        assert (await users.git_ssh_keys_for_remotes(user.id, [first]))[first] == (
            "test-only first key"
        )

        await users.save_git_ssh_key(user.id, keys[0].id, keys[0].host, "New name", "rotated key")
        assert (await users.git_ssh_keys_for_remotes(user.id, [first]))[first] == "rotated key"
        by_host = await users.git_ssh_keys_by_host(user.id)
        assert by_host == {
            "gitlab.example.org:22": "rotated key",
            "git.example.org:2222": "test-only second key",
        }

        with pytest.raises(repo.RecordNotFoundError):
            await users.save_git_ssh_key(user.id, "wrong-id", "gitlab.example.org", "x", "y")

        await users.delete_git_ssh_key(user.id, keys[1].id)
        remaining = await users.git_ssh_key_descriptions(user.id)
        assert [key.host for key in remaining] == ["gitlab.example.org:22"]
        assert await users.git_ssh_keys_by_host(0) == {}
    finally:
        await st.close()


async def test_platform_https_and_ssh_host_trust_cas(monkeypatch):
    st = await repo.open_test()
    try:
        https = st.https_hosts
        entry = repo.PlatformGitHTTPSHost(
            host="git.example.org", platform="gitlab", addresses=["10.0.0.7"]
        )
        await https.create_platform_git_https_host(entry)
        listed = await https.list_platform_git_https_hosts()
        assert [(item.host, item.platform, item.addresses) for item in listed] == [
            ("git.example.org", "gitlab", ["10.0.0.7"])
        ]
        choices = await https.git_https_host_choices()
        assert [(item.host, item.platform) for item in choices] == [
            ("git.example.org", "gitlab")
        ]
        assert await https.platform_git_https_addresses("https://git.example.org/") == [
            "10.0.0.7"
        ]
        assert await https.platform_git_https_addresses("https://other.example.org") is None

        stale = listed[0].revision
        updated = repo.PlatformGitHTTPSHost(
            host="git.example.org", platform="github", addresses=["10.0.0.8"]
        )
        with pytest.raises(repo.GitHTTPSHostChangedError):
            await https.update_platform_git_https_host(updated, "stale")
        await https.update_platform_git_https_host(updated, stale)
        assert updated.revision not in ("", stale)
        assert await https.platform_git_https_addresses("git.example.org") == ["10.0.0.8"]

        with pytest.raises(repo.GitHTTPSHostChangedError):
            await https.delete_platform_git_https_host("git.example.org", stale)
        await https.delete_platform_git_https_host("git.example.org", updated.revision)
        assert await https.list_platform_git_https_hosts() == []

        ssh = st.ssh_hosts
        key = ed25519.Ed25519PrivateKey.generate()
        public_key = (
            key.public_key()
            .public_bytes(
                serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
            )
            .decode()
        )
        ssh_entry = repo.PlatformGitSSHHost(
            host="gitlab.example.org:2222", public_keys=public_key + "  comment\n"
        )
        await ssh.create_platform_git_ssh_host(ssh_entry)
        listed_ssh = await ssh.list_platform_git_ssh_hosts()
        assert [item.host for item in listed_ssh] == ["gitlab.example.org:2222"]

        known = await ssh.platform_ssh_known_hosts(["gitlab.example.org:2222", "other:22"])
        assert known.decode().strip() == "[gitlab.example.org]:2222 " + public_key

        with pytest.raises(repo.PlatformGitSSHHostChangedError):
            await ssh.update_platform_git_ssh_host(ssh_entry, "stale")
        rotated = repo.PlatformGitSSHHost(
            host="gitlab.example.org:2222", public_keys=public_key
        )
        await ssh.update_platform_git_ssh_host(rotated, ssh_entry.revision)
        with pytest.raises(repo.PlatformGitSSHHostChangedError):
            await ssh.delete_platform_git_ssh_host("gitlab.example.org:2222", "stale")
        await ssh.delete_platform_git_ssh_host("gitlab.example.org:2222", rotated.revision)
        assert await ssh.platform_ssh_known_hosts(["gitlab.example.org:2222"]) == b""
    finally:
        await st.close()


def test_ssh_host_scope_parsing():
    assert git_ssh.ssh_host_scope("gitlab.com") == "gitlab.com:22"
    assert git_ssh.ssh_host_scope("git.example.org:2222") == "git.example.org:2222"
    assert git_ssh.ssh_host_scope("GITLAB.EXAMPLE.ORG") == "gitlab.example.org:22"
    assert git_ssh.ssh_host_scope("ssh://git@git.example.org:2222/group/repo.git") == (
        "git.example.org:2222"
    )
    assert git_ssh.ssh_host_scope("git@gitlab.com:group/repo.git") == "gitlab.com:22"
    assert git_ssh.ssh_host_scope("fd00::2") == "[fd00::2]:22"

    remote = git_ssh.parse_ssh_remote("git@GitLab.com:Group/Repo.git")
    assert remote.url == "git@gitlab.com:Group/Repo.git"
    assert remote.endpoint() == "gitlab.com:22"
    assert remote.alias_url("lf-abc") == "git@lf-abc:Group/Repo.git"
    assert git_ssh.is_ssh_reference("git clone git@gitlab.com:group/repo.git")
    assert not git_ssh.is_ssh_reference("https://gitlab.com/group/repo.git")


def test_ssh_private_key_validation():
    key = ed25519.Ed25519PrivateKey.generate()
    plain = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode()
    normalized = git_ssh.normalize_ssh_private_key(plain)
    assert normalized.endswith("\n")

    with pytest.raises(user_rules.DomainError, match="无法用于无人值守"):
        git_ssh.normalize_ssh_private_key(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.OpenSSH,
                serialization.BestAvailableEncryption(b"passphrase"),
            ).decode()
        )
    with pytest.raises(user_rules.DomainError, match="格式无效"):
        git_ssh.normalize_ssh_private_key("not a key")
    with pytest.raises(user_rules.DomainError, match="未配置 Git SSH 密钥"):
        git_ssh.normalize_ssh_private_key("   ")