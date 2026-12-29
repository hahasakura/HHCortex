"""Git credentials for users, plus the platform host-trust registries.

The credential editors hang off :class:`UsersRepo` through :class:`GitCredentialMixin`; the host-trust registries are standalone repos exposed on the store.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import json
import logging
import secrets
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex import config, gongfeng
from hhcortex.domain import constants, models
from hhcortex.domain.git_ssh import (
    parse_ssh_remote,
    ssh_host_scope,
)
from hhcortex.domain.https_host import (
    HTTP_USER,
    OAUTH_HTTP_USER,
    https_host_scope,
    parse_git_http_endpoint,
    split_token,
)

from ._db import time_ptr, utc_now

log = logging.getLogger(__name__)

GONGFENG_REFRESH_LEAD_SECONDS = 10 * 60
# A variable so tests can shorten the refresh budget.
GONGFENG_REFRESH_TIMEOUT_SECONDS = 20.0
GONGFENG_REFRESH_FAILURE_SECONDS = 60

PLATFORM_GIT_HOST_REVISION_WHERE = (
    "host = :host AND HEX(host) = HEX(:host) AND HEX(revision) = HEX(:revision)"
)


class GitHTTPCredentialExistsError(Exception):
    def __init__(self, message: str = "该主机已有访问令牌，请编辑现有凭据") -> None:
        super().__init__(message)


class GitHTTPTokenRequiredError(Exception):
    def __init__(self, message: str = "添加凭据时请填写访问令牌") -> None:
        super().__init__(message)


class GitHTTPCredentialManagedError(Exception):
    def __init__(self, message: str = "内部托管凭据由平台维护，不能在这里修改或删除") -> None:
        super().__init__(message)


class GitHTTPHostUnauthorizedError(Exception):
    def __init__(self, message: str = "请联系平台管理员先授权该 HTTP Git 主机") -> None:
        super().__init__(message)


class GitSSHKeyExistsError(Exception):
    def __init__(self, message: str = "该 SSH 主机已有密钥，请编辑现有密钥") -> None:
        super().__init__(message)


class RecordNotFoundError(Exception):
    def __init__(self, message: str = "record not found") -> None:
        super().__init__(message)


class GitHTTPHostChangedError(Exception):
    def __init__(self, message: str = "platform Git HTTP host authorization changed") -> None:
        super().__init__(message)


class GitHTTPSHostChangedError(Exception):
    def __init__(self, message: str = "platform Git HTTPS host authorization changed") -> None:
        super().__init__(message)


class PlatformGitSSHHostChangedError(Exception):
    def __init__(self, message: str = "platform Git SSH host trust changed") -> None:
        super().__init__(message)


@dataclass
class PlatformGitHTTPHost:
    host: str = ""
    revision: str = ""

    def to_wire(self) -> dict:
        return {"host": self.host, "revision": self.revision}


@dataclass
class PlatformGitHTTPSHost:
    host: str = ""
    platform: str = ""
    addresses: list[str] = field(default_factory=list)
    revision: str = ""

    def to_wire(self) -> dict:
        return {
            "host": self.host,
            "platform": self.platform,
            "addresses": list(self.addresses),
            "revision": self.revision,
        }


@dataclass
class GitHTTPSHostChoice:
    host: str = ""
    platform: str = ""

    def to_wire(self) -> dict:
        return {"host": self.host, "platform": self.platform}


@dataclass
class PlatformGitSSHHost:
    host: str = ""
    public_keys: str = ""
    revision: str = ""

    def to_wire(self) -> dict:
        return {
            "host": self.host,
            "publicKeys": self.public_keys,
            "revision": self.revision,
        }


def rand_text() -> str:
    """Generate a 128-bit revision token."""
    return base64.b32encode(secrets.token_bytes(16)).decode("ascii").lower().rstrip("=")


def git_http_credential_id(host: str) -> str:
    return hashlib.sha256((host or "").encode("utf-8")).hexdigest()


def git_ssh_key_id(host: str) -> str:
    return hashlib.sha256((host or "").encode("utf-8")).hexdigest()


def https_remote_host(remote: str) -> str:
    """The credential host scope of an https:// remote URL, or ""."""
    try:
        parts = urlsplit((remote or "").strip())
    except ValueError:
        return ""
    if parts.scheme != "https" or not parts.hostname:
        return ""
    authority = parts.netloc.rpartition("@")[2]
    try:
        return parse_git_http_endpoint("https://" + authority).authority
    except Exception:
        return ""


def managed_git_host() -> str:
    """The HTTPS host of the internal adapter's Git server."""
    host = config.gongfeng_host()
    if host:
        return https_host_scope(host)
    return https_remote_host(gongfeng.config_from_env().api_base)


def format_managed_git_credential(user: models.User) -> str:
    token = (user.git_token or "").strip()
    if not token:
        return ""
    lower = token.lower()
    if (user.gongfeng_refresh_token or "").strip() and not lower.startswith("oauth2:"):
        return "oauth2:" + token
    if lower.startswith(("oauth2:", "private:")):
        return token
    return ""


def managed_git_http_credential(
    user: models.User,
) -> models.GitHTTPCredentialSecret | None:
    """Present the adapter's OAuth or private token as a managed credential."""
    raw = format_managed_git_credential(user)
    lower = raw.lower()
    if not lower.startswith((OAUTH_HTTP_USER + ":", HTTP_USER + ":")):
        return None
    host = managed_git_host()
    username, token = split_token(raw)
    if not host or not token:
        return None
    secret = models.GitHTTPCredentialSecret(
        id=constants.ManagedGitHTTPCredentialID,
        name="内部托管凭据",
        platform=constants.GitPlatformGitLab,
        host=host,
        username=username,
        managed=True,
        token=token,
    )
    if (user.gongfeng_refresh_token or "").strip():
        secret.expires_at = user.gongfeng_token_expires_at
    return secret


def gongfeng_token_due(user: models.User, now: dt.datetime) -> bool:
    if not (user.gongfeng_refresh_token or "").strip():
        return False
    expires = user.gongfeng_token_expires_at
    if expires is None:
        return True
    return not expires > now + dt.timedelta(seconds=GONGFENG_REFRESH_LEAD_SECONDS)


@dataclass
class _RefreshGate:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    fail_until: dt.datetime | None = None


_gongfeng_gates: dict[int, _RefreshGate] = {}


def _refresh_gate(user_id: int) -> _RefreshGate:
    gate = _gongfeng_gates.get(user_id)
    if gate is None:
        gate = _RefreshGate()
        _gongfeng_gates[user_id] = gate
    return gate


def _naive_utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(dt.UTC).replace(tzinfo=None)


class GitCredentialMixin:
    """UsersRepo methods for the personal and managed Git credentials."""

    engine: AsyncEngine

    # --- HTTP(S) credentials ------------------------------------------------

    async def git_http_credentials(self, user_id: int) -> list[models.GitHTTPCredential]:
        async with self.engine.connect() as conn:  # type: ignore[attr-defined]
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, name, platform, host, http_host, username "
                        "FROM user_git_http_credentials WHERE user_id = :uid "
                        "ORDER BY name ASC, id ASC"
                    ),
                    {"uid": user_id},
                )
            ).all()
        out: list[models.GitHTTPCredential] = []
        hosts: set[str] = set()
        for row in rows:
            credential = _http_credential(row)
            out.append(credential)
            hosts.add(credential.host)
        user = await self.user(user_id)  # type: ignore[attr-defined]
        if user is not None:
            managed = managed_git_http_credential(user)
            if managed is not None and managed.host not in hosts:
                out.append(
                    models.GitHTTPCredential(
                        id=managed.id,
                        name=managed.name,
                        platform=managed.platform,
                        host=managed.host,
                        username=managed.username,
                        managed=managed.managed,
                    )
                )
        return out

    async def save_git_http_credential(
        self, user_id: int, existing_id: str, entry: models.GitHTTPCredentialSecret
    ) -> None:
        if existing_id == constants.ManagedGitHTTPCredentialID:
            raise GitHTTPCredentialManagedError()
        platform = entry.platform
        endpoint = parse_git_http_endpoint(entry.host)
        host = endpoint.scope()
        http_host = ""
        credential_id = git_http_credential_id(host)
        if endpoint.scheme == "http":
            authorized = await self.git_http_hosts.platform_git_http_host_authorized(  # type: ignore[attr-defined]
                endpoint.authority
            )
            if not authorized:
                raise GitHTTPHostUnauthorizedError()
            http_host, host = host, ""
            platform = constants.GitPlatformOther
        now = utc_now()
        if existing_id == "":
            if entry.token == "":
                raise GitHTTPTokenRequiredError()
            try:
                async with self.engine.begin() as conn:  # type: ignore[attr-defined]
                    await conn.execute(
                        text(
                            "INSERT INTO user_git_http_credentials "
                            "(user_id, id, name, platform, host, http_host, username, token, "
                            "created_at, updated_at) VALUES (:uid, :id, :name, :platform, :host, "
                            ":http_host, :username, :token, :created_at, :updated_at)"
                        ),
                        {
                            "uid": user_id,
                            "id": credential_id,
                            "name": entry.name,
                            "platform": platform,
                            "host": host,
                            "http_host": http_host,
                            "username": entry.username,
                            "token": entry.token,
                            "created_at": time_ptr(now),
                            "updated_at": time_ptr(now),
                        },
                    )
            except IntegrityError:
                raise GitHTTPCredentialExistsError() from None
            return
        if existing_id != credential_id:
            raise RecordNotFoundError()
        values: dict[str, object] = {
            "name": entry.name,
            "platform": platform,
            "username": entry.username,
            "updated_at": time_ptr(now),
        }
        if entry.token != "":
            values["token"] = entry.token
        set_clause = ", ".join(f"{name} = :{name}" for name in values)
        async with self.engine.begin() as conn:  # type: ignore[attr-defined]
            result = await conn.execute(
                text(
                    f"UPDATE user_git_http_credentials SET {set_clause} "
                    "WHERE user_id = :uid AND id = :id"
                ),
                {**values, "uid": user_id, "id": credential_id},
            )
            # MySQL reports zero affected rows for an unchanged value.
            if (result.rowcount or 0) == 0:
                count = (
                    await conn.execute(
                        text(
                            "SELECT COUNT(*) FROM user_git_http_credentials "
                            "WHERE user_id = :uid AND id = :id"
                        ),
                        {"uid": user_id, "id": credential_id},
                    )
                ).scalar()
                if not count:
                    raise RecordNotFoundError()

    async def delete_git_http_credential(self, user_id: int, credential_id: str) -> None:
        if credential_id == constants.ManagedGitHTTPCredentialID:
            raise GitHTTPCredentialManagedError()
        async with self.engine.begin() as conn:  # type: ignore[attr-defined]
            await conn.execute(
                text(
                    "DELETE FROM user_git_http_credentials WHERE user_id = :uid AND id = :id"
                ),
                {"uid": user_id, "id": credential_id},
            )

    async def git_http_credential_for_host(
        self, user_id: int, host: str
    ) -> models.GitHTTPCredentialSecret | None:
        try:
            endpoint = parse_git_http_endpoint(host)
        except Exception:
            return None
        if user_id <= 0:
            return None
        scope = endpoint.scope()
        async with self.engine.connect() as conn:  # type: ignore[attr-defined]
            row = (
                await conn.execute(
                    text(
                        "SELECT id, name, platform, host, http_host, username, token "
                        "FROM user_git_http_credentials WHERE user_id = :uid AND id = :id "
                        "LIMIT 1"
                    ),
                    {"uid": user_id, "id": git_http_credential_id(scope)},
                )
            ).first()
        if row is not None:
            credential = _http_credential(row)
            token = str(row._mapping["token"] or "")
            if credential.host == scope and token:
                if endpoint.scheme == "http":
                    authorized = await self.git_http_hosts.platform_git_http_host_authorized(  # type: ignore[attr-defined]
                        endpoint.authority
                    )
                    if not authorized:
                        return None
                return models.GitHTTPCredentialSecret(
                    id=credential.id,
                    name=credential.name,
                    platform=credential.platform,
                    host=credential.host,
                    username=credential.username,
                    managed=credential.managed,
                    token=token,
                )
        if scope != managed_git_host():
            return None
        return await self.refreshed_managed_git_http_credential(user_id)

    async def git_http_credential_secrets(
        self, user_id: int
    ) -> dict[str, models.GitHTTPExecutionCredential]:
        """Secrets for authenticated execution dispatch only."""
        out: dict[str, models.GitHTTPExecutionCredential] = {}
        for credential in await self.git_http_credentials(user_id):
            secret = await self.git_http_credential_for_host(user_id, credential.host)
            if secret is None:
                continue
            out[credential.host] = models.GitHTTPExecutionCredential(
                id=secret.id,
                name=secret.name,
                platform=secret.platform,
                host=secret.host,
                username=secret.username,
                managed=secret.managed,
                token=secret.token,
                expires_at=secret.expires_at,
            )
        return out

    async def git_http_credential_by_id(
        self, user_id: int, credential_id: str
    ) -> models.GitHTTPCredentialSecret | None:
        if credential_id == constants.ManagedGitHTTPCredentialID:
            return await self.refreshed_managed_git_http_credential(user_id)
        async with self.engine.connect() as conn:  # type: ignore[attr-defined]
            row = (
                await conn.execute(
                    text(
                        "SELECT id, name, platform, host, http_host, username, token "
                        "FROM user_git_http_credentials WHERE user_id = :uid AND id = :id "
                        "LIMIT 1"
                    ),
                    {"uid": user_id, "id": credential_id},
                )
            ).first()
        if row is None or not row._mapping["id"]:
            return None
        credential = _http_credential(row)
        return models.GitHTTPCredentialSecret(
            id=credential.id,
            name=credential.name,
            platform=credential.platform,
            host=credential.host,
            username=credential.username,
            managed=credential.managed,
            token=str(row._mapping["token"] or ""),
        )

    async def git_http_workspace_hosts(self, user_id: int) -> dict[str, str]:
        """Host → platform for the credentials a workspace turn may use."""
        if user_id <= 0:
            return {}
        hosts: dict[str, str] = {}
        for credential in await self.git_http_credentials(user_id):
            if credential.host.startswith("http://"):
                authority = credential.host[len("http://") :]
                authorized = await self.git_http_hosts.platform_git_http_host_authorized(  # type: ignore[attr-defined]
                    authority
                )
                if not authorized:
                    continue
            hosts[credential.host] = credential.platform
        return hosts

    async def refreshed_managed_git_http_credential(
        self, user_id: int
    ) -> models.GitHTTPCredentialSecret | None:
        if await self.managed_git_credential(user_id) == "":
            return None
        user = await self.user(user_id)  # type: ignore[attr-defined]
        if user is None:
            return None
        return managed_git_http_credential(user)

    async def managed_git_credential(self, user_id: int) -> str:
        """Refresh the internal adapter's OAuth grant when it is due."""
        user = await self.user(user_id)  # type: ignore[attr-defined]
        if user is None:
            return ""
        if not gongfeng_token_due(user, utc_now()):
            return format_managed_git_credential(user)
        gate = _refresh_gate(user_id)
        async with gate.lock:
            now = utc_now()
            if gate.fail_until is not None and now < gate.fail_until:
                user = await self.user(user_id)  # type: ignore[attr-defined]
                return format_managed_git_credential(user) if user is not None else ""
            user = await self.user(user_id)  # type: ignore[attr-defined]
            if user is None:
                return ""
            if not gongfeng_token_due(user, utc_now()):
                return format_managed_git_credential(user)
            cfg = gongfeng.config_from_env()
            if not cfg.refresh_enabled():
                return format_managed_git_credential(user)
            try:
                async with asyncio.timeout(GONGFENG_REFRESH_TIMEOUT_SECONDS):
                    token = await gongfeng.refresh(cfg, user.gongfeng_refresh_token)
            except (TimeoutError, gongfeng.GongfengError) as err:
                gate.fail_until = utc_now() + dt.timedelta(
                    seconds=GONGFENG_REFRESH_FAILURE_SECONDS
                )
                log.warning("gongfeng oauth refresh for user %d failed: %s", user_id, err)
                return format_managed_git_credential(user)
            try:
                updated = await self.save_gongfeng_oauth(  # type: ignore[attr-defined]
                    user_id,
                    token.access_token,
                    token.refresh_token,
                    _naive_utc(token.expiry(dt.datetime.now(dt.UTC))),
                )
            except Exception as err:
                log.warning(
                    "gongfeng oauth refresh for user %d could not be saved: %s",
                    user_id,
                    err,
                )
                return "oauth2:" + token.access_token.strip()
            return format_managed_git_credential(updated)

    # --- SSH keys -----------------------------------------------------------

    async def git_ssh_key_descriptions(self, user_id: int) -> list[models.GitSSHKey]:
        async with self.engine.connect() as conn:  # type: ignore[attr-defined]
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, name, host FROM user_git_ssh_keys "
                        "WHERE user_id = :uid ORDER BY name ASC, id ASC"
                    ),
                    {"uid": user_id},
                )
            ).all()
        return [
            models.GitSSHKey(
                id=str(row._mapping["id"]),
                name=str(row._mapping["name"] or ""),
                host=str(row._mapping["host"] or ""),
            )
            for row in rows
        ]

    async def save_git_ssh_key(
        self, user_id: int, existing_id: str, host: str, name: str, private_key: str
    ) -> None:
        scope = ssh_host_scope(host)
        key_id = git_ssh_key_id(scope)
        if existing_id == "":
            if private_key == "":
                from hhcortex.domain.git_ssh import err_ssh_key_required

                raise err_ssh_key_required
            try:
                async with self.engine.begin() as conn:  # type: ignore[attr-defined]
                    await conn.execute(
                        text(
                            "INSERT INTO user_git_ssh_keys (user_id, id, name, host, private_key) "
                            "VALUES (:uid, :id, :name, :host, :private_key)"
                        ),
                        {
                            "uid": user_id,
                            "id": key_id,
                            "name": name,
                            "host": scope,
                            "private_key": private_key,
                        },
                    )
            except IntegrityError:
                raise GitSSHKeyExistsError() from None
            return
        if existing_id != key_id:
            raise RecordNotFoundError()
        values: dict[str, object] = {"name": name}
        if private_key != "":
            values["private_key"] = private_key
        set_clause = ", ".join(f"{column} = :{column}" for column in values)
        async with self.engine.begin() as conn:  # type: ignore[attr-defined]
            result = await conn.execute(
                text(
                    f"UPDATE user_git_ssh_keys SET {set_clause} "
                    "WHERE user_id = :uid AND id = :id"
                ),
                {**values, "uid": user_id, "id": key_id},
            )
            if (result.rowcount or 0) == 0:
                count = (
                    await conn.execute(
                        text(
                            "SELECT COUNT(*) FROM user_git_ssh_keys "
                            "WHERE user_id = :uid AND id = :id"
                        ),
                        {"uid": user_id, "id": key_id},
                    )
                ).scalar()
                if not count:
                    raise RecordNotFoundError()

    async def delete_git_ssh_key(self, user_id: int, key_id: str) -> None:
        async with self.engine.begin() as conn:  # type: ignore[attr-defined]
            await conn.execute(
                text("DELETE FROM user_git_ssh_keys WHERE user_id = :uid AND id = :id"),
                {"uid": user_id, "id": key_id},
            )

    async def git_ssh_keys_for_remotes(
        self, user_id: int, urls: list[str]
    ) -> dict[str, str]:
        """Match only the user's key for each SSH host and port."""
        if not urls:
            return {}
        keys: dict[str, str] = {}
        targets: dict[str, str] = {}
        ids: list[str] = []
        for raw in urls:
            keys[raw] = ""
            try:
                remote = parse_ssh_remote(raw)
            except Exception:
                continue
            key_id = git_ssh_key_id(remote.endpoint())
            targets[raw] = key_id
            ids.append(key_id)
        if user_id <= 0 or not ids:
            return keys
        placeholders = ", ".join(f":id{n}" for n in range(len(ids)))
        params = {"uid": user_id, **{f"id{n}": value for n, value in enumerate(ids)}}
        try:
            async with self.engine.connect() as conn:  # type: ignore[attr-defined]
                rows = (
                    await conn.execute(
                        text(
                            f"SELECT id, private_key FROM user_git_ssh_keys "
                            f"WHERE user_id = :uid AND id IN ({placeholders})"
                        ),
                        params,
                    )
                ).all()
        except Exception:
            return keys
        by_id = {str(row._mapping["id"]): str(row._mapping["private_key"] or "") for row in rows}
        for remote, key_id in targets.items():
            keys[remote] = by_id.get(key_id, "")
        return keys

    async def git_ssh_keys_by_host(self, user_id: int) -> dict[str, str]:
        if user_id <= 0:
            return {}
        try:
            async with self.engine.connect() as conn:  # type: ignore[attr-defined]
                rows = (
                    await conn.execute(
                        text(
                            "SELECT host, private_key FROM user_git_ssh_keys WHERE user_id = :uid"
                        ),
                        {"uid": user_id},
                    )
                ).all()
        except Exception:
            return {}
        keys: dict[str, str] = {}
        for row in rows:
            host = str(row._mapping["host"] or "")
            private_key = str(row._mapping["private_key"] or "")
            if host and private_key:
                keys[host] = private_key
        return keys


def _http_credential(row) -> models.GitHTTPCredential:
    """The public description of one stored HTTP(S) credential row."""
    http_host = str(row._mapping["http_host"] or "")
    host = http_host or str(row._mapping["host"] or "")
    return models.GitHTTPCredential(
        id=str(row._mapping["id"]),
        name=str(row._mapping["name"] or ""),
        platform=str(row._mapping["platform"] or ""),
        host=host,
        username=str(row._mapping["username"] or ""),
    )


class GitHTTPHostTrustRepo:
    """Administrator approval for plaintext Git endpoints."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def list_platform_git_http_hosts(self) -> list[PlatformGitHTTPHost]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT host, revision FROM platform_git_http_hosts ORDER BY host")
                )
            ).all()
        return [
            PlatformGitHTTPHost(
                host=str(row._mapping["host"]), revision=str(row._mapping["revision"] or "")
            )
            for row in rows
        ]

    async def create_platform_git_http_host(self, entry: PlatformGitHTTPHost) -> None:
        entry.revision = rand_text()
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO platform_git_http_hosts (host, revision) "
                    "VALUES (:host, :revision)"
                ),
                {"host": entry.host, "revision": entry.revision},
            )

    async def delete_platform_git_http_host(self, host: str, expected: str) -> None:
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(f"DELETE FROM platform_git_http_hosts WHERE {PLATFORM_GIT_HOST_REVISION_WHERE}"),
                {"host": host, "revision": expected},
            )
            if (result.rowcount or 0) == 0:
                raise GitHTTPHostChangedError()

    async def platform_git_http_host_authorized(self, authority: str) -> bool:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT host FROM platform_git_http_hosts WHERE host = :host LIMIT 1"
                    ),
                    {"host": authority},
                )
            ).first()
        return row is not None and str(row._mapping["host"]) == authority


class HTTPSHostTrustRepo:
    """Platform authorizations for exact HTTPS endpoints."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def list_platform_git_https_hosts(self) -> list[PlatformGitHTTPSHost]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT host, platform, addresses, revision "
                        "FROM platform_git_https_hosts ORDER BY host"
                    )
                )
            ).all()
        return [_https_host(row) for row in rows]

    async def git_https_host_choices(self) -> list[GitHTTPSHostChoice]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT host, platform FROM platform_git_https_hosts ORDER BY host")
                )
            ).all()
        return [
            GitHTTPSHostChoice(
                host=str(row._mapping["host"]), platform=str(row._mapping["platform"] or "")
            )
            for row in rows
        ]

    async def create_platform_git_https_host(self, entry: PlatformGitHTTPSHost) -> None:
        entry.revision = rand_text()
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO platform_git_https_hosts (host, platform, addresses, revision) "
                    "VALUES (:host, :platform, :addresses, :revision)"
                ),
                {
                    "host": entry.host,
                    "platform": entry.platform,
                    "addresses": _encode_addresses(entry.addresses),
                    "revision": entry.revision,
                },
            )

    async def update_platform_git_https_host(
        self, entry: PlatformGitHTTPSHost, expected: str
    ) -> None:
        next_revision = rand_text()
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE platform_git_https_hosts SET platform = :platform, "
                    "addresses = :addresses, revision = :next "
                    f"WHERE {PLATFORM_GIT_HOST_REVISION_WHERE}"
                ),
                {
                    "platform": entry.platform,
                    "addresses": _encode_addresses(entry.addresses),
                    "next": next_revision,
                    "host": entry.host,
                    "revision": expected,
                },
            )
            if (result.rowcount or 0) == 0:
                raise GitHTTPSHostChangedError()
        entry.revision = next_revision

    async def delete_platform_git_https_host(self, host: str, expected: str) -> None:
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(f"DELETE FROM platform_git_https_hosts WHERE {PLATFORM_GIT_HOST_REVISION_WHERE}"),
                {"host": host, "revision": expected},
            )
            if (result.rowcount or 0) == 0:
                raise GitHTTPSHostChangedError()

    async def platform_git_https_addresses(self, target: str) -> list[str] | None:
        """Authorized addresses for a dial target; None means no record."""
        host = https_host_scope(target)
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT host, addresses FROM platform_git_https_hosts "
                        "WHERE host = :host LIMIT 1"
                    ),
                    {"host": host},
                )
            ).first()
        if row is None or str(row._mapping["host"]) != host:
            return None
        addresses = _decode_addresses(row._mapping["addresses"])
        if not addresses:
            raise ValueError("Git HTTPS host authorization has no addresses")
        return addresses


class SSHHostTrustRepo:
    """Platform-wide Git SSH host key registry."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def list_platform_git_ssh_hosts(self) -> list[PlatformGitSSHHost]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT host, public_keys, revision "
                        "FROM platform_git_ssh_hosts ORDER BY host"
                    )
                )
            ).all()
        return [
            PlatformGitSSHHost(
                host=str(row._mapping["host"]),
                public_keys=str(row._mapping["public_keys"] or ""),
                revision=str(row._mapping["revision"] or ""),
            )
            for row in rows
        ]

    async def create_platform_git_ssh_host(self, entry: PlatformGitSSHHost) -> None:
        entry.revision = rand_text()
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO platform_git_ssh_hosts (host, public_keys, revision) "
                    "VALUES (:host, :public_keys, :revision)"
                ),
                {
                    "host": entry.host,
                    "public_keys": entry.public_keys,
                    "revision": entry.revision,
                },
            )

    async def update_platform_git_ssh_host(
        self, entry: PlatformGitSSHHost, expected_revision: str
    ) -> None:
        next_revision = rand_text()
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE platform_git_ssh_hosts SET public_keys = :public_keys, "
                    "revision = :next "
                    f"WHERE {PLATFORM_GIT_HOST_REVISION_WHERE}"
                ),
                {
                    "public_keys": entry.public_keys,
                    "next": next_revision,
                    "host": entry.host,
                    "revision": expected_revision,
                },
            )
            if (result.rowcount or 0) == 0:
                raise PlatformGitSSHHostChangedError()
        entry.revision = next_revision

    async def delete_platform_git_ssh_host(self, host: str, expected_revision: str) -> None:
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(f"DELETE FROM platform_git_ssh_hosts WHERE {PLATFORM_GIT_HOST_REVISION_WHERE}"),
                {"host": host, "revision": expected_revision},
            )
            if (result.rowcount or 0) == 0:
                raise PlatformGitSSHHostChangedError()

    async def platform_ssh_known_hosts(self, scopes: list[str]) -> bytes:
        """The configured known_hosts entries for these host:port scopes."""
        if not scopes:
            return b""
        placeholders = ", ".join(f":s{n}" for n in range(len(scopes)))
        params = {f"s{n}": value for n, value in enumerate(scopes)}
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT host, public_keys FROM platform_git_ssh_hosts "
                        f"WHERE host IN ({placeholders})"
                    ),
                    params,
                )
            ).all()
        want = set(scopes)
        lines: list[str] = []
        for row in rows:
            host = str(row._mapping["host"] or "")
            if host not in want:
                continue
            try:
                public_keys, _ = normalize_ssh_host_public_keys(
                    str(row._mapping["public_keys"] or "")
                )
            except Exception:
                continue
            for public_key in public_keys.split("\n"):
                lines.append(f"{_known_hosts_normalize(host)} {public_key}\n")
        return "".join(lines).encode("utf-8")


def _encode_addresses(addresses: list[str]) -> str:
    return json.dumps(list(addresses), ensure_ascii=False, separators=(",", ":"))


def _decode_addresses(raw: object) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(item) for item in raw]
    text_value = str(raw).strip()
    if not text_value:
        return []
    try:
        value = json.loads(text_value)
    except ValueError:
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _https_host(row) -> PlatformGitHTTPSHost:
    return PlatformGitHTTPSHost(
        host=str(row._mapping["host"]),
        platform=str(row._mapping["platform"] or ""),
        addresses=_decode_addresses(row._mapping["addresses"]),
        revision=str(row._mapping["revision"] or ""),
    )


MAX_SSH_HOST_PUBLIC_KEY_BYTES = 16 << 10
MAX_SSH_HOST_PUBLIC_KEYS = 8

_SSH_HOST_KEY_TYPES = frozenset(
    {
        "ssh-rsa",
        "ssh-dss",
        "ssh-ed25519",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "sk-ssh-ed25519@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
    }
)


def normalize_ssh_host_public_keys(raw: str) -> tuple[str, list[str]]:
    """Validate OpenSSH host keys and return them plus their fingerprints.

    Mirrors Gitwork's NormalizeSSHHostPublicKeys: comments are stripped, only
    the key type and blob survive, duplicates collapse and certificates are
    refused.
    """
    from hhcortex.domain.user import DomainError

    if len((raw or "").encode("utf-8")) > MAX_SSH_HOST_PUBLIC_KEY_BYTES:
        raise DomainError("SSH 主机公钥不能超过 16 KiB")
    lines: list[str] = []
    fingerprints: list[str] = []
    seen: set[str] = set()
    for original in (raw or "").replace("\r\n", "\n").split("\n"):
        line = original.strip()
        if not line:
            continue
        fields = line.split()
        if len(fields) < 2:
            raise DomainError(
                "请输入 OpenSSH 格式的主机公钥，每行一把，例如以 ssh-ed25519 开头"
            )
        key_type, encoded = fields[0], fields[1]
        try:
            blob = base64.b64decode(encoded, validate=True)
        except Exception:
            raise DomainError(
                "请输入 OpenSSH 格式的主机公钥，每行一把，例如以 ssh-ed25519 开头"
            ) from None
        if len(blob) < 4:
            raise DomainError(
                "请输入 OpenSSH 格式的主机公钥，每行一把，例如以 ssh-ed25519 开头"
            )
        size = int.from_bytes(blob[:4], "big")
        blob_type = blob[4 : 4 + size].decode("ascii", "replace")
        if blob_type != key_type:
            raise DomainError(
                "请输入 OpenSSH 格式的主机公钥，每行一把，例如以 ssh-ed25519 开头"
            )
        if key_type.endswith("-cert-v01@openssh.com"):
            raise DomainError("请输入服务器主机公钥")
        if key_type not in _SSH_HOST_KEY_TYPES:
            raise DomainError(
                "请输入 OpenSSH 格式的主机公钥，每行一把，例如以 ssh-ed25519 开头"
            )
        fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode(
            "ascii"
        ).rstrip("=")
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        lines.append(key_type + " " + encoded)
        fingerprints.append(fingerprint)
        if len(fingerprints) > MAX_SSH_HOST_PUBLIC_KEYS:
            raise DomainError(
                f"每个 SSH 主机最多可登记 {MAX_SSH_HOST_PUBLIC_KEYS} 把公钥"
            )
    if not fingerprints:
        raise DomainError("请输入 SSH 主机公钥")
    return "\n".join(lines), fingerprints


def _known_hosts_normalize(scope: str) -> str:
    """knownhosts.Normalize: bracket a non-default port."""
    host = scope
    port = "22"
    if scope.startswith("["):
        end = scope.find("]")
        if end < 0:
            return scope
        host = scope[1:end]
        rest = scope[end + 1 :]
        if rest.startswith(":"):
            port = rest[1:]
    else:
        name, sep, value = scope.rpartition(":")
        if sep:
            host, port = name, value
    if port != "22":
        return "[" + host + "]:" + port
    return host


__all__ = [
    "GONGFENG_REFRESH_FAILURE_SECONDS",
    "GONGFENG_REFRESH_LEAD_SECONDS",
    "GONGFENG_REFRESH_TIMEOUT_SECONDS",
    "PLATFORM_GIT_HOST_REVISION_WHERE",
    "GitCredentialMixin",
    "GitHTTPCredentialExistsError",
    "GitHTTPCredentialManagedError",
    "GitHTTPHostChangedError",
    "GitHTTPHostTrustRepo",
    "GitHTTPHostUnauthorizedError",
    "GitHTTPSHostChangedError",
    "GitHTTPSHostChoice",
    "GitHTTPTokenRequiredError",
    "GitSSHKeyExistsError",
    "HTTPSHostTrustRepo",
    "PlatformGitHTTPHost",
    "PlatformGitHTTPSHost",
    "PlatformGitSSHHost",
    "PlatformGitSSHHostChangedError",
    "RecordNotFoundError",
    "SSHHostTrustRepo",
    "format_managed_git_credential",
    "git_http_credential_id",
    "git_ssh_key_id",
    "gongfeng_token_due",
    "https_remote_host",
    "managed_git_host",
    "managed_git_http_credential",
    "rand_text",
]