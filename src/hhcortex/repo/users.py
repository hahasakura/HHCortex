"""Users, credentials, local password accounts and platform admins.

Password hashes are bcrypt cost 10 and run off the event loop.

A user row joins ``user_configs`` (the credential slots and CLI catalogs) and reports whether personal Git credentials exist.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
from dataclasses import dataclass, field

import bcrypt
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex import credcrypt
from hhcortex.domain import constants, models
from hhcortex.domain import notification as notification_rules
from hhcortex.domain import user as user_rules

from ._db import as_datetime, insert_ignore, time_ptr, upsert, utc_now
from ._rows import row_int, row_str, row_time
from .bot_credentials import BotCredentialsMixin
from .git_credentials import (
    GitCredentialMixin,
    GitHTTPHostTrustRepo,
    RecordNotFoundError,
    managed_git_http_credential,
)
from .users_aux import AuthIntegrationMixin, CodeBuddySponsorMixin

MIN_PASSWORD_LENGTH = 6
MAX_PASSWORD_LENGTH = 72
PLATFORM_ROLE_ADMIN = "admin"
PLATFORM_ADMINS_ENV = "AGENTFLOW_PLATFORM_ADMINS"
LOGIN_TAKEN_MESSAGE = "login already exists"
PASSWORD_LENGTH_MESSAGE = f"password must contain {MIN_PASSWORD_LENGTH}–{MAX_PASSWORD_LENGTH} bytes"
MAX_CLI_MODELS = 100

# Default login names that always hold the platform-admin role.
BUILTIN_PLATFORM_ADMINS: list[str] = []


class LoginTakenError(Exception):
    def __init__(self, message: str = LOGIN_TAKEN_MESSAGE) -> None:
        super().__init__(message)


class PasswordLengthError(ValueError):
    def __init__(self, message: str = PASSWORD_LENGTH_MESSAGE) -> None:
        super().__init__(message)


class UserNotFoundError(Exception):
    def __init__(self, message: str = "user not found") -> None:
        super().__init__(message)


class AssistantDefaultExecutorUnavailableError(Exception):
    def __init__(self, message: str = "请选择已配置的执行器") -> None:
        super().__init__(message)


class BotBindingChallengeError(Exception):
    """Bot binding link is unusable and a new one is needed."""

    def __init__(
        self, message: str = "绑定请求已失效，请回到聊天中重新发送消息获取链接"
    ) -> None:
        super().__init__(message)


class BotBindingPendingError(Exception):
    """A valid bot binding link already exists."""

    def __init__(self, message: str = "binding_link_pending") -> None:
        super().__init__(message)


class BotBindingRateLimitedError(Exception):
    """Too many bot binding links were requested recently."""

    def __init__(self, message: str = "binding_link_rate_limited") -> None:
        super().__init__(message)


class BotBindingCodeError(Exception):
    """The bot binding confirmation code is invalid."""

    def __init__(
        self, message: str = "确认码无效、已过期或不属于当前发送者，请重新确认"
    ) -> None:
        super().__init__(message)
        # Return the binding next to the error; keep it reachable here.
        self.binding: models.BotUserBinding | None = None


@dataclass
class User(models.User):
    """User row plus small helper methods."""

    def disabled(self) -> bool:
        return user_rules.user_disabled(self)

    def is_platform_admin(self) -> bool:
        return is_domain_platform_admin(self.platform_role)


@dataclass
class AgentCLICredentialUpdate:
    api_key: str = ""
    api_key_clear: bool = False
    base_url: str | None = None
    protocol: str | None = None
    models: list[models.CLIModel] | None = None
    # DiscoveredForKey prevents a refresh for an old key from replacing the
    # new key's models.
    discovered_for_key: str = ""

    @classmethod
    def from_wire(cls, data: object) -> AgentCLICredentialUpdate:
        if not isinstance(data, dict):
            return cls()
        return cls(
            api_key=str(data.get("apiKey") or ""),
            api_key_clear=bool(data.get("apiKeyClear")),
            base_url=_opt_str(data.get("baseUrl")),
            protocol=_opt_str(data.get("protocol")),
            models=_opt_models(data.get("models")),
            discovered_for_key=str(data.get("discoveredForKey") or ""),
        )


@dataclass
class UserCredentialUpdate:
    """Credential slots edited by the settings page; absent fields keep values."""

    assistant_defaults: models.AssistantDefaults | None = None
    code_buddy_api_key: str = ""
    code_buddy_api_key_clear: bool = False
    code_buddy_base_url: str | None = None
    code_buddy_internet_environment: str | None = None
    code_buddy_models: list[models.CLIModel] | None = None
    codex_api_key: str = ""
    codex_api_key_clear: bool = False
    codex_base_url: str | None = None
    codex_models: list[models.CLIModel] | None = None
    claude_code_api_key: str = ""
    claude_code_api_key_clear: bool = False
    claude_code_auth_mode: str = ""
    claude_code_base_url: str | None = None
    claude_code_models: list[models.CLIModel] | None = None
    agent_cli_credentials: dict[str, AgentCLICredentialUpdate] = field(default_factory=dict)

    @classmethod
    def from_wire(cls, data: object) -> UserCredentialUpdate:
        if not isinstance(data, dict):
            return cls()
        raw_agent = data.get("agentCliCredentials")
        agent: dict[str, AgentCLICredentialUpdate] = {}
        if isinstance(raw_agent, dict):
            for kind, value in raw_agent.items():
                agent[str(kind)] = AgentCLICredentialUpdate.from_wire(value)
        defaults = None
        if isinstance(data.get("assistantDefaults"), dict):
            defaults = models.AssistantDefaults.from_wire(data["assistantDefaults"])
        return cls(
            assistant_defaults=defaults,
            code_buddy_api_key=str(data.get("codeBuddyApiKey") or ""),
            code_buddy_api_key_clear=bool(data.get("codeBuddyApiKeyClear")),
            code_buddy_base_url=_opt_str(data.get("codeBuddyBaseUrl")),
            code_buddy_internet_environment=_opt_str(data.get("codeBuddyInternetEnvironment")),
            code_buddy_models=_opt_models(data.get("codeBuddyModels")),
            codex_api_key=str(data.get("codexApiKey") or ""),
            codex_api_key_clear=bool(data.get("codexApiKeyClear")),
            codex_base_url=_opt_str(data.get("codexBaseUrl")),
            codex_models=_opt_models(data.get("codexModels")),
            claude_code_api_key=str(data.get("claudeCodeApiKey") or ""),
            claude_code_api_key_clear=bool(data.get("claudeCodeApiKeyClear")),
            claude_code_auth_mode=str(data.get("claudeCodeAuthMode") or ""),
            claude_code_base_url=_opt_str(data.get("claudeCodeBaseUrl")),
            claude_code_models=_opt_models(data.get("claudeCodeModels")),
            agent_cli_credentials=agent,
        )


def _opt_str(value: object) -> str | None:
    return None if value is None else str(value)


def _opt_models(value: object) -> list[models.CLIModel] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        return []
    return [models.CLIModel.from_wire(item) for item in value if isinstance(item, dict)]


@dataclass
class PlatformAdminRecord:
    """One configured platform admin for the settings page."""

    login_name: str = ""
    chinese_name: str = ""
    user_id: int = 0
    source: str = ""  # builtin, env, granted
    revocable: bool = False

    def to_wire(self) -> dict:
        out: dict = {"loginName": self.login_name}
        if self.chinese_name:
            out["chineseName"] = self.chinese_name
        if self.user_id:
            out["userId"] = self.user_id
        out["source"] = self.source
        out["revocable"] = self.revocable
        return out


def env_platform_admins() -> list[str]:
    """Extra allowlisted logins from AGENTFLOW_PLATFORM_ADMINS."""
    raw = os.environ.get(PLATFORM_ADMINS_ENV, "").strip()
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,;\s]+", raw):
        login = part.strip().lower()
        if not login or login in seen:
            continue
        seen.add(login)
        out.append(login)
    return out


def _login_in_fold(login_name: str, names: list[str]) -> bool:
    login = (login_name or "").strip().lower()
    if not login:
        return False
    return any(login == (name or "").strip().lower() for name in names)


def is_builtin_platform_admin(login_name: str) -> bool:
    return _login_in_fold(login_name, BUILTIN_PLATFORM_ADMINS)


def is_allowlisted_platform_admin(login_name: str) -> bool:
    return is_builtin_platform_admin(login_name) or _login_in_fold(
        login_name, env_platform_admins()
    )


def is_domain_platform_admin(role: str) -> bool:
    return (role or "").strip().lower() == PLATFORM_ROLE_ADMIN


def first_assistant_executor(user: models.User) -> str:
    """The first executor the user can run without extra setup."""
    for executor in ["codebuddy", "codex", "claude-code", *user_rules.AgentCLIExecutorKinds]:
        if user_rules.user_has_executor_credential(user, executor):
            return executor
    return ""


def _decode_cli_models(raw: object) -> list[models.CLIModel]:
    value = _decode_json(raw)
    if not isinstance(value, list):
        return []
    out: list[models.CLIModel] = []
    for item in value:
        if isinstance(item, dict):
            out.append(models.CLIModel.from_wire(item))
    return out


def _decode_agent_cli_credentials(raw: object) -> dict[str, models.AgentCLICredential]:
    value = _decode_json(raw)
    if not isinstance(value, dict):
        return {}
    return {
        str(kind): models.AgentCLICredential.from_wire(cred)
        for kind, cred in value.items()
        if isinstance(cred, dict)
    }


def _decode_assistant_defaults(raw: object) -> models.AssistantDefaults:
    value = _decode_json(raw)
    if isinstance(value, dict):
        return models.AssistantDefaults.from_wire(value)
    return models.AssistantDefaults()


def _decode_json(raw: object) -> object:
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    text_value = str(raw).strip()
    if not text_value:
        return None
    try:
        return json.loads(text_value)
    except ValueError:
        return None


def _encode_cli_models(items: list[models.CLIModel]) -> str | None:
    if not items:
        return None
    return json.dumps(
        [item.to_wire() for item in items], ensure_ascii=False, separators=(",", ":")
    )


def _encode_agent_cli_credentials(
    creds: dict[str, models.AgentCLICredential],
) -> str | None:
    if not creds:
        return None
    return json.dumps(
        {kind: cred.to_wire() for kind, cred in creds.items()},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def user_has_config(user: models.User) -> bool:
    return bool(
        user.git_token
        or user.gongfeng_refresh_token
        or user.code_buddy_api_key
        or user.code_buddy_base_url
        or user.code_buddy_internet_environment
        or user.code_buddy_models
        or user.codex_api_key
        or user.codex_base_url
        or user.codex_models
        or user.claude_code_api_key
        or user.claude_code_base_url
        or user.claude_code_models
        or user.agent_cli_credentials
    )


_USER_SELECT = (
    "SELECT u.id, u.staff_id, u.login_name, u.chinese_name, u.dept_id, u.dept_name, "
    "COALESCE(u.platform_role, '') AS platform_role, u.disabled_at, "
    "COALESCE(u.disabled_by, '') AS disabled_by, c.git_token, "
    "EXISTS (SELECT 1 FROM user_git_ssh_keys k WHERE k.user_id = u.id) AS git_ssh_key_configured, "
    "EXISTS (SELECT 1 FROM user_git_http_credentials h WHERE h.user_id = u.id) "
    "AS git_http_credentials_configured, "
    "EXISTS (SELECT 1 FROM user_git_http_credentials h WHERE h.user_id = u.id "
    "AND h.host = 'github.com') AS github_credential_configured, "
    "c.gongfeng_refresh_token, c.gongfeng_token_expires_at, c.codebuddy_api_key, "
    "c.codebuddy_base_url, "
    "COALESCE(c.codebuddy_internet_environment, '') AS codebuddy_internet_environment, "
    "c.codebuddy_models, c.codex_api_key, c.codex_base_url, c.codex_models, "
    "c.claude_code_api_key, c.claude_code_base_url, c.claude_code_models, "
    "c.agent_cli_credentials, c.assistant_defaults, u.created_at, u.updated_at "
    "FROM users u LEFT JOIN user_configs c ON c.user_id = u.id WHERE "
)


def _optional_text(value: object) -> str:
    return "" if value is None else str(value)


def _row_to_user(row) -> User:
    mapping = row._mapping
    user = User(
        id=int(mapping["id"]),
        staff_id=int(mapping["staff_id"] or 0),
        login_name=mapping["login_name"] or "",
        chinese_name=mapping["chinese_name"] or "",
        dept_id=int(mapping["dept_id"] or 0),
        dept_name=mapping["dept_name"] or "",
        platform_role=mapping["platform_role"] or "",
        disabled_at=as_datetime(mapping["disabled_at"]),
        disabled_by=mapping["disabled_by"] or "",
        git_token=_optional_text(mapping["git_token"]),
        git_ssh_key_configured=bool(mapping["git_ssh_key_configured"]),
        git_http_credentials_configured=bool(mapping["git_http_credentials_configured"]),
        git_hub_credential_configured=bool(mapping["github_credential_configured"]),
        gongfeng_refresh_token=_optional_text(mapping["gongfeng_refresh_token"]),
        gongfeng_token_expires_at=as_datetime(mapping["gongfeng_token_expires_at"]),
        code_buddy_api_key=_optional_text(mapping["codebuddy_api_key"]),
        code_buddy_base_url=_optional_text(mapping["codebuddy_base_url"]),
        code_buddy_internet_environment=mapping["codebuddy_internet_environment"] or "",
        code_buddy_models=_decode_cli_models(mapping["codebuddy_models"]),
        codex_api_key=_optional_text(mapping["codex_api_key"]),
        codex_base_url=_optional_text(mapping["codex_base_url"]),
        codex_models=_decode_cli_models(mapping["codex_models"]),
        claude_code_api_key=_optional_text(mapping["claude_code_api_key"]),
        claude_code_base_url=_optional_text(mapping["claude_code_base_url"]),
        claude_code_models=_decode_cli_models(mapping["claude_code_models"]),
        agent_cli_credentials=_decode_agent_cli_credentials(mapping["agent_cli_credentials"]),
        assistant_defaults=_decode_assistant_defaults(mapping["assistant_defaults"]),
        created_at=as_datetime(mapping["created_at"]),
        updated_at=as_datetime(mapping["updated_at"]),
    )
    if managed_git_http_credential(user) is not None:
        user.git_http_credentials_configured = True
    return user


def _password_length(password: str) -> int:
    return len(password.encode("utf-8"))


def _check_password_length(password: str) -> None:
    size = _password_length(password)
    if size < MIN_PASSWORD_LENGTH or size > MAX_PASSWORD_LENGTH:
        raise PasswordLengthError()


def _hash_password(password: str) -> str:
    # Bcrypt cost is 10; stored hashes carry their own cost.
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=10)).decode("ascii")


_DUMMY_HASH = _hash_password("unused-account-password")


def _apply_agent_cli_credential_updates(
    user: models.User, updates: dict[str, AgentCLICredentialUpdate]
) -> None:
    if not updates:
        return
    merged: dict[str, models.AgentCLICredential] = dict(user.agent_cli_credentials)
    for raw_kind, update in updates.items():
        kind = (raw_kind or "").strip()
        if not user_rules.is_agent_cli_kind(kind):
            raise ValueError(f"不支持的 CLI：{kind}")
        cred = copy.deepcopy(merged.get(kind) or models.AgentCLICredential())
        previous_key = cred.api_key
        if update.api_key_clear:
            cred.api_key = ""
        elif (value := (update.api_key or "").strip()):
            cred.api_key = value
        # Cursor's catalog and effort variants belong to the key's plan.
        # A replacement key starts with its own list unless the edit also
        # supplies a catalog.
        if kind == "cursor" and cred.api_key != previous_key and update.models is None:
            cred.models = []
            cred.models_customized = False
        if update.base_url is not None:
            cred.base_url = update.base_url.strip()
        if update.protocol is not None:
            protocol = update.protocol.strip()
            if protocol and user_rules.normalize_agent_cli_protocol(kind, protocol) != protocol:
                raise ValueError(f"{kind} 不支持协议 {protocol}")
            cred.protocol = protocol
        if (
            kind == "agy"
            and (update.base_url is not None or update.protocol is not None)
            and user_rules.normalize_agent_cli_protocol(kind, cred.protocol)
            == user_rules.AgentCLIProtocolGemini
        ):
            cred.base_url = user_rules.normalize_antigravity_gemini_base_url(cred.base_url)
        discovered = bool(update.discovered_for_key)
        if update.models is not None and (
            not discovered or (not cred.models_customized and cred.api_key == update.discovered_for_key)
        ):
            normalized = user_rules.normalize_cli_model_list(update.models)
            cred.models = normalized
            if kind == "cursor":
                cred.models_customized = not discovered and len(normalized) != 0
        if not cred.api_key and not cred.base_url and not cred.protocol and not cred.models:
            merged.pop(kind, None)
            continue
        merged[kind] = cred
    user.agent_cli_credentials = merged


# --- Bot user bindings ---

BOT_BINDING_GUIDE_WINDOW = dt.timedelta(minutes=10)
BOT_BINDING_GUIDE_MAX = 3
BOT_BINDING_EXPLICIT_EVERY = dt.timedelta(minutes=1)
BOT_BINDING_CHALLENGE_TTL = dt.timedelta(minutes=15)
BOT_BINDING_MAX_ATTEMPTS = 5
BOT_BINDING_CLEANUP_RETENTION = dt.timedelta(hours=24)
BOT_BINDING_CLEANUP_BATCH = 1000
BOT_BINDING_OPEN_STATUSES = ("pending", "claimed")


def hex_sha256(value: str) -> str:
    """Lowercase hex SHA-256 digest."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def bot_identity_id(scope: str, sender: str) -> str:
    """Stable binding id of one platform sender."""
    return hex_sha256(f"{scope}\x00{sender}")


def mask_bot_sender(sender: str) -> str:
    """Show enough of a platform user ID to recognize it."""
    if len(sender) <= 4:
        return "***"
    return sender[:2] + "***" + sender[-2:]


BOT_USER_BINDING_COLUMNS = (
    "id, bot_id, config_id, channel, guide_window_start, guide_count, last_link_at, "
    "sender_id, sender_name, target_verified_at, user_id, created_at, updated_at"
)

BOT_BINDING_CHALLENGE_COLUMNS = (
    "id, binding_id, config_id, channel, sender_mask, user_id, code_hash, status, "
    "attempts, expires_at, created_at"
)


def bot_user_binding_from_row(row) -> models.BotUserBinding:
    return models.BotUserBinding(
        id=row_str(row, "id"),
        bot_id=row_str(row, "bot_id"),
        config_id=row_str(row, "config_id"),
        channel=row_str(row, "channel"),
        guide_window_start=row_time(row, "guide_window_start"),
        guide_count=row_int(row, "guide_count"),
        last_link_at=row_time(row, "last_link_at"),
        sender_id=row_str(row, "sender_id"),
        sender_name=row_str(row, "sender_name"),
        target_verified_at=row_time(row, "target_verified_at"),
        user_id=row_int(row, "user_id"),
        created_at=row_time(row, "created_at"),
        updated_at=row_time(row, "updated_at"),
    )


def bot_binding_challenge_from_row(row) -> models.BotBindingChallenge:
    return models.BotBindingChallenge(
        id=row_str(row, "id"),
        binding_id=row_str(row, "binding_id"),
        config_id=row_str(row, "config_id"),
        channel=row_str(row, "channel"),
        sender_mask=row_str(row, "sender_mask"),
        user_id=row_int(row, "user_id"),
        code_hash=row_str(row, "code_hash"),
        status=row_str(row, "status"),
        attempts=row_int(row, "attempts"),
        expires_at=row_time(row, "expires_at"),
        created_at=row_time(row, "created_at"),
    )


class UsersRepo(
    GitCredentialMixin,
    BotCredentialsMixin,
    AuthIntegrationMixin,
    CodeBuddySponsorMixin,
):
    """UsersRepo owns users, their credentials, local accounts and admins."""

    def __init__(
        self, engine: AsyncEngine, *, git_http_hosts=None, credential_keyring=None
    ) -> None:
        self.engine = engine
        self.git_http_hosts = git_http_hosts or GitHTTPHostTrustRepo(engine)
        self._keyring_source = credential_keyring or (lambda: None)

    def set_credential_keyring(self, keyring: credcrypt.Keyring | None) -> None:
        """Install the keyring used to seal and open Bot credentials."""
        self._keyring_source = lambda: keyring

    def _credential_keyring(self) -> credcrypt.Keyring | None:
        return self._keyring_source()

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    def _lock_clause(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    async def _query(self, conn, where: str, params: dict[str, object]) -> User | None:
        row = (await conn.execute(text(_USER_SELECT + where), params)).first()
        if row is None or not row._mapping["id"]:
            return None
        return _row_to_user(row)

    async def user(self, user_id: int) -> User | None:
        if user_id <= 0:
            return None
        async with self.engine.connect() as conn:
            return await self._query(conn, "u.id = :id", {"id": user_id})

    def _login_clause(self) -> str:
        if self._is_mysql():
            # MySQL collation is already case-insensitive and keeps index usage.
            return "u.login_name = :login"
        return "LOWER(u.login_name) = LOWER(:login)"

    async def user_by_login_name(self, login_name: str) -> User | None:
        if not login_name:
            return None
        async with self.engine.connect() as conn:
            return await self._query(conn, self._login_clause(), {"login": login_name})

    async def user_by_staff_id(self, staff_id: int) -> User | None:
        await asyncio.sleep(0)
        async with self.engine.connect() as conn:
            return await self._query(conn, "u.staff_id = :staff_id", {"staff_id": staff_id})

    async def users(self) -> list[User]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(_USER_SELECT.rstrip() + " 1 = 1 ORDER BY u.login_name ASC")
                )
            ).all()
        return sorted(
            (_row_to_user(row) for row in rows), key=lambda user: user.login_name
        )

    async def put_user(self, user: User) -> None:
        """Create or refresh a user row by ID or login name."""
        # Work on a copy of the struct; the caller's copy keeps its zero ID.
        user = copy.deepcopy(user)
        if user.login_name == "" and user.staff_id == 0 and user.id == 0:
            raise ValueError("user loginName, staffId, or ID is required")
        now = utc_now()
        old: User | None = None
        if user.id > 0:
            old = await self.user(user.id)
        elif user.login_name:
            old = await self.user_by_login_name(user.login_name)
        if old is not None:
            if user.id == 0:
                user.id = old.id
            user.created_at = old.created_at
            # Authentication refreshes identity fields only. Credentials are
            # managed through update_user_credentials and survive every login.
            user.git_token = old.git_token
            user.gongfeng_refresh_token = old.gongfeng_refresh_token
            user.gongfeng_token_expires_at = old.gongfeng_token_expires_at
            user.codex_api_key = old.codex_api_key
            user.codex_base_url = old.codex_base_url
            user.codex_models = old.codex_models
            user.claude_code_api_key = old.claude_code_api_key
            user.claude_code_base_url = old.claude_code_base_url
            user.claude_code_models = old.claude_code_models
            user.code_buddy_api_key = old.code_buddy_api_key
            user.code_buddy_base_url = old.code_buddy_base_url
            user.code_buddy_internet_environment = old.code_buddy_internet_environment
            user.code_buddy_models = old.code_buddy_models
            user.agent_cli_credentials = old.agent_cli_credentials
            user.assistant_defaults = old.assistant_defaults
            if (user.platform_role or "").strip() == "":
                user.platform_role = old.platform_role
        else:
            user.created_at = now
        if is_allowlisted_platform_admin(user.login_name):
            user.platform_role = PLATFORM_ROLE_ADMIN
        user.updated_at = now
        await self._write_user(user)
        if old is None and user_has_config(user):
            async with self.engine.begin() as conn:
                await self._write_user_config(conn, user)

    async def _write_user(self, user: User) -> None:
        values = {
            "staff_id": user.staff_id,
            "login_name": user.login_name,
            "chinese_name": user.chinese_name,
            "dept_id": user.dept_id,
            "dept_name": user.dept_name,
            "platform_role": user.platform_role,
            "created_at": time_ptr(user.created_at),
            "updated_at": time_ptr(user.updated_at),
        }
        async with self.engine.begin() as conn:
            if user.id > 0:
                # upsert by primary key: put_user may carry an explicit ID that
                # does not exist yet (mirrors writeUser's OnConflict upsert).
                columns = ["id", *values.keys()]
                placeholders = ", ".join(f":{name}" for name in columns)
                if self._is_mysql():
                    updates = ", ".join(f"{name} = VALUES({name})" for name in values)
                    sql = (
                        f"INSERT INTO users ({', '.join(columns)}) VALUES ({placeholders}) "
                        f"ON DUPLICATE KEY UPDATE {updates}"
                    )
                else:
                    updates = ", ".join(f"{name} = excluded.{name}" for name in values)
                    sql = (
                        f"INSERT INTO users ({', '.join(columns)}) VALUES ({placeholders}) "
                        f"ON CONFLICT(id) DO UPDATE SET {updates}"
                    )
                await conn.execute(text(sql), {**values, "id": user.id})
                return
            existing = (
                await conn.execute(
                    text(
                        "SELECT id FROM users WHERE login_name = :login"
                        if self._is_mysql()
                        else "SELECT id FROM users WHERE LOWER(login_name) = LOWER(:login)"
                    ),
                    {"login": user.login_name},
                )
            ).first()
            if existing is not None:
                # The unique login already exists: adopt that row and refresh it.
                update_values = {
                    key: values[key]
                    for key in (
                        "staff_id",
                        "chinese_name",
                        "dept_id",
                        "dept_name",
                        "platform_role",
                        "updated_at",
                    )
                }
                set_clause = ", ".join(f"{name} = :{name}" for name in update_values)
                await conn.execute(
                    text(f"UPDATE users SET {set_clause} WHERE id = :id"),
                    {**update_values, "id": existing._mapping["id"]},
                )
                user.id = int(existing._mapping["id"])
                return
            result = await conn.execute(
                text(
                    "INSERT INTO users (staff_id, login_name, chinese_name, dept_id, dept_name, "
                    "platform_role, created_at, updated_at) VALUES (:staff_id, :login_name, "
                    ":chinese_name, :dept_id, :dept_name, :platform_role, :created_at, :updated_at)"
                ),
                values,
            )
            user.id = int(getattr(result, "lastrowid", 0) or 0)
            if user.id == 0:
                row = (
                    await conn.execute(
                        text(
                            "SELECT id FROM users WHERE login_name = :login"
                            if self._is_mysql()
                            else "SELECT id FROM users WHERE LOWER(login_name) = LOWER(:login)"
                        ),
                        {"login": user.login_name},
                    )
                ).first()
                if row is not None:
                    user.id = int(row._mapping["id"])

    async def _write_user_config(self, conn, user: models.User) -> None:
        await upsert(
            conn,
            "user_configs",
            {
                "user_id": user.id,
                "git_token": user.git_token or None,
                "gongfeng_refresh_token": user.gongfeng_refresh_token or None,
                "gongfeng_token_expires_at": time_ptr(user.gongfeng_token_expires_at),
                "codebuddy_api_key": user.code_buddy_api_key or None,
                "codebuddy_base_url": user.code_buddy_base_url or None,
                "codebuddy_internet_environment": user.code_buddy_internet_environment,
                "codebuddy_models": _encode_cli_models(user.code_buddy_models),
                "codex_api_key": user.codex_api_key or None,
                "codex_base_url": user.codex_base_url or None,
                "codex_models": _encode_cli_models(user.codex_models),
                "claude_code_api_key": user.claude_code_api_key or None,
                "claude_code_base_url": user.claude_code_base_url or None,
                "claude_code_models": _encode_cli_models(user.claude_code_models),
                "agent_cli_credentials": _encode_agent_cli_credentials(
                    user.agent_cli_credentials
                ),
                "assistant_defaults": json.dumps(
                    user.assistant_defaults.to_wire(),
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                "created_at": time_ptr(user.created_at),
                "updated_at": time_ptr(user.updated_at),
            },
            is_mysql=self._is_mysql(),
        )

    async def update_user_credentials(
        self, user_id: int, update: UserCredentialUpdate
    ) -> User:
        """Apply a credential edit; edits serialize on the users row."""
        async with self.engine.begin() as conn:
            owner = (
                await conn.execute(
                    text(
                        f"SELECT id FROM users WHERE id = :id{self._lock_clause()}"
                    ),
                    {"id": user_id},
                )
            ).first()
            if owner is None:
                raise UserNotFoundError()
            user = await self._query(conn, "u.id = :id", {"id": user_id})
            if user is None:
                raise UserNotFoundError()
            if user.assistant_defaults.executor == "":
                user.assistant_defaults.executor = first_assistant_executor(user)

            if update.code_buddy_api_key_clear:
                user.code_buddy_api_key = ""
                user.code_buddy_base_url = ""
            elif (value := (update.code_buddy_api_key or "").strip()):
                user.code_buddy_api_key = value
            if update.code_buddy_base_url is not None and not update.code_buddy_api_key_clear:
                user.code_buddy_base_url = update.code_buddy_base_url.strip()
            if update.code_buddy_internet_environment is not None:
                environment = update.code_buddy_internet_environment.strip()
                endpoint_type_changed = user_rules.codebuddy_uses_enterprise_endpoint(
                    user.code_buddy_internet_environment
                ) != user_rules.codebuddy_uses_enterprise_endpoint(environment)
                if update.code_buddy_base_url is None and endpoint_type_changed:
                    # The stored URL belongs to its original endpoint type.
                    user.code_buddy_base_url = ""
                user.code_buddy_internet_environment = environment
            if user_rules.codebuddy_uses_enterprise_endpoint(
                user.code_buddy_internet_environment
            ):
                if update.code_buddy_api_key_clear:
                    user.code_buddy_internet_environment = ""
                elif user.code_buddy_base_url == "" and (
                    update.code_buddy_internet_environment is not None
                    or update.code_buddy_base_url is not None
                    or (update.code_buddy_api_key or "").strip() != ""
                ):
                    raise user_rules.err_code_buddy_enterprise_endpoint_required
            if update.code_buddy_models is not None:
                user.code_buddy_models = user_rules.normalize_cli_model_list(
                    update.code_buddy_models
                )

            if update.codex_api_key_clear:
                user.codex_api_key = ""
            elif (value := (update.codex_api_key or "").strip()):
                user.codex_api_key = value
            if update.claude_code_api_key_clear:
                user.claude_code_api_key = ""
            elif (update.claude_code_api_key or "").strip() or update.claude_code_auth_mode:
                value = (update.claude_code_api_key or "").strip()
                if value == "":
                    value = user.claude_code_api_key
                user.claude_code_api_key = user_rules.normalize_claude_code_credential(
                    value, update.claude_code_auth_mode
                )
            if update.codex_base_url is not None:
                user.codex_base_url = update.codex_base_url.strip()
            if update.claude_code_base_url is not None:
                user.claude_code_base_url = update.claude_code_base_url.strip()
            if update.codex_models is not None:
                user.codex_models = user_rules.normalize_cli_model_list(update.codex_models)
            if update.claude_code_models is not None:
                user.claude_code_models = user_rules.normalize_cli_model_list(
                    update.claude_code_models
                )
            _apply_agent_cli_credential_updates(user, update.agent_cli_credentials)

            if update.assistant_defaults is not None:
                if not user_rules.user_has_executor_credential(
                    user, update.assistant_defaults.executor
                ):
                    raise AssistantDefaultExecutorUnavailableError()
                user.assistant_defaults = copy.deepcopy(update.assistant_defaults)
            elif not user_rules.user_has_executor_credential(
                user, user.assistant_defaults.executor
            ):
                user.assistant_defaults.executor = first_assistant_executor(user)
                user.assistant_defaults.model = ""
                user.assistant_defaults.effort = ""
            user.updated_at = utc_now()
            await self._write_user_config(conn, user)
        return user

    async def save_gongfeng_oauth(
        self,
        user_id: int,
        access_token: str,
        refresh_token: str,
        expires_at: dt.datetime,
    ) -> User:
        """Store the OAuth access token in the git slot plus its refresh token."""
        user = await self.user(user_id)
        if user is None:
            raise UserNotFoundError()
        user.git_token = (access_token or "").strip()
        user.gongfeng_refresh_token = (refresh_token or "").strip()
        user.gongfeng_token_expires_at = (
            expires_at.astimezone(dt.UTC).replace(tzinfo=None)
            if expires_at.tzinfo is not None
            else expires_at
        )
        user.updated_at = utc_now()
        async with self.engine.begin() as conn:
            await self._write_user_config(conn, user)
        return user

    async def set_user_platform_role(self, user_id: int, role: str) -> None:
        user = await self.user(user_id)
        if user is None:
            raise UserNotFoundError()
        user.platform_role = (role or "").strip()
        user.updated_at = utc_now()
        await self._write_user(user)

    async def is_platform_admin(self, login_name: str) -> bool:
        if is_allowlisted_platform_admin(login_name):
            return True
        user = await self.user_by_login_name(login_name)
        return user is not None and user.is_platform_admin()

    # --- platform admins ----------------------------------------------------

    async def list_platform_admins(self) -> list[PlatformAdminRecord]:
        by_login: dict[str, PlatformAdminRecord] = {}

        async def add(login_name: str, source: str) -> None:
            login = (login_name or "").strip().lower()
            if not login:
                return
            rec = by_login.get(login) or PlatformAdminRecord(login_name=login)
            rec.login_name = login
            if rec.source == "" or source == "builtin" or (source == "env" and rec.source != "builtin"):
                rec.source = source
            rec.revocable = rec.source == "granted"
            user = await self.user_by_login_name(login)
            if user is not None:
                rec.user_id = user.id
                rec.chinese_name = user.chinese_name
            by_login[login] = rec

        for login in BUILTIN_PLATFORM_ADMINS:
            await add(login, "builtin")
        for login in env_platform_admins():
            await add(login, "env")
        for user in await self.users():
            if user.is_platform_admin():
                await add(user.login_name, "granted")
        return [by_login[login] for login in sorted(by_login)]

    async def _platform_admin_record(self, login_name: str) -> PlatformAdminRecord:
        for rec in await self.list_platform_admins():
            if rec.login_name.lower() == login_name.lower():
                return rec
        login = login_name.strip().lower()
        return PlatformAdminRecord(login_name=login, source="granted", revocable=True)

    async def grant_platform_admin(self, login_name: str) -> PlatformAdminRecord:
        login_name = (login_name or "").strip()
        if not login_name:
            raise ValueError("loginName is required")
        if is_allowlisted_platform_admin(login_name):
            return await self._platform_admin_record(login_name)
        user = await self.user_by_login_name(login_name)
        if user is None:
            await self.put_user(
                User(
                    login_name=login_name,
                    chinese_name=login_name,
                    platform_role=PLATFORM_ROLE_ADMIN,
                )
            )
        elif not user.is_platform_admin():
            await self.set_user_platform_role(user.id, PLATFORM_ROLE_ADMIN)
        return await self._platform_admin_record(login_name)

    async def revoke_platform_admin(self, login_name: str) -> None:
        login_name = (login_name or "").strip()
        if not login_name:
            raise ValueError("loginName is required")
        if is_allowlisted_platform_admin(login_name):
            raise ValueError(
                "内置或环境变量配置的平台管理员不能通过界面撤销，请改 AGENTFLOW_PLATFORM_ADMINS 或代码白名单"
            )
        user = await self.user_by_login_name(login_name)
        if user is None:
            raise UserNotFoundError()
        await self.set_user_platform_role(user.id, "")

    # --- local password accounts -------------------------------------------

    async def set_local_password(self, user_id: int, password: str) -> None:
        if await self.user(user_id) is None:
            raise UserNotFoundError()
        _check_password_length(password)
        hashed = await asyncio.to_thread(_hash_password, password)
        async with self.engine.begin() as conn:
            await self._upsert_local_account(conn, user_id, hashed)

    async def _upsert_local_account(self, conn, user_id: int, hashed: str) -> None:
        if self._is_mysql():
            await conn.execute(
                text(
                    "INSERT INTO local_accounts (user_id, password_hash) VALUES (:uid, :hash) "
                    "ON DUPLICATE KEY UPDATE password_hash = VALUES(password_hash)"
                ),
                {"uid": user_id, "hash": hashed},
            )
            return
        await conn.execute(
            text(
                "INSERT INTO local_accounts (user_id, password_hash) VALUES (:uid, :hash) "
                "ON CONFLICT(user_id) DO UPDATE SET password_hash = excluded.password_hash"
            ),
            {"uid": user_id, "hash": hashed},
        )

    async def local_account_count(self) -> int:
        async with self.engine.connect() as conn:
            value = (await conn.execute(text("SELECT COUNT(*) FROM local_accounts"))).scalar()
        return int(value or 0)

    async def set_user_disabled(self, user_id: int, disabled: bool, by: str) -> User:
        """停用 or 启用 an account; only the status columns change."""
        user = await self.user(user_id)
        if user is None:
            raise UserNotFoundError()
        if disabled == user.disabled():
            return user
        now = utc_now()
        async with self.engine.begin() as conn:
            if disabled:
                await conn.execute(
                    text(
                        "UPDATE users SET disabled_at = :now, disabled_by = :by, updated_at = :now "
                        "WHERE id = :id"
                    ),
                    {"now": time_ptr(now), "by": by, "id": user_id},
                )
            else:
                await conn.execute(
                    text(
                        "UPDATE users SET disabled_at = NULL, disabled_by = '', updated_at = :now "
                        "WHERE id = :id"
                    ),
                    {"now": time_ptr(now), "id": user_id},
                )
        refreshed = await self.user(user_id)
        return refreshed if refreshed is not None else user

    async def list_platform_accounts(self) -> list[dict]:
        """List every user, oldest first, as shown under 平台管理 →成员账号."""
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT u.id, u.login_name, u.chinese_name, u.platform_role, u.created_at, "
                        "u.disabled_at, COALESCE(u.disabled_by, '') AS disabled_by, "
                        "CASE WHEN l.user_id IS NOT NULL THEN 1 ELSE 0 END AS has_password, "
                        "CASE WHEN c.codebuddy_api_key IS NOT NULL AND c.codebuddy_api_key <> '' "
                        "THEN 1 ELSE 0 END AS has_key "
                        "FROM users u "
                        "LEFT JOIN local_accounts l ON l.user_id = u.id "
                        "LEFT JOIN user_configs c ON c.user_id = u.id "
                        "ORDER BY u.id ASC"
                    )
                )
            ).all()
        out: list[dict] = []
        for row in rows:
            value = row._mapping
            disabled_at = as_datetime(value["disabled_at"])
            created_at = as_datetime(value["created_at"])
            record: dict = {
                "userId": int(value["id"]),
                "loginName": value["login_name"],
            }
            if value["chinese_name"]:
                record["chineseName"] = value["chinese_name"]
            record.update(
                {
                    "admin": is_allowlisted_platform_admin(value["login_name"])
                    or is_domain_platform_admin(value["platform_role"] or ""),
                    "password": bool(value["has_password"]),
                    "codeBuddyApiKeyConfigured": bool(value["has_key"]),
                }
            )
            if created_at is not None:
                record["createdAt"] = created_at
            record["disabled"] = disabled_at is not None
            if disabled_at is not None:
                record["disabledAt"] = disabled_at
            if value["disabled_by"]:
                record["disabledBy"] = value["disabled_by"]
            out.append(record)
        return out

    async def create_local_account(self, login: str, password: str, admin: bool) -> User:
        """Register a new password account; never takes over an existing row."""
        _check_password_length(password)
        if await self.user_by_login_name(login) is not None:
            raise LoginTakenError()
        await self.put_user(User(login_name=login, chinese_name=login))
        user = await self.user_by_login_name(login)
        if user is None:
            raise UserNotFoundError("could not read account")
        await self.set_local_password(user.id, password)
        if admin:
            await self.set_user_platform_role(user.id, PLATFORM_ROLE_ADMIN)
        return user

    async def check_local_password(self, user_id: int, password: str) -> bool:
        """Verify a password; unknown users still pay bcrypt to hide timing."""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT password_hash FROM local_accounts WHERE user_id = :uid"),
                    {"uid": user_id},
                )
            ).first()
        found = row is not None
        hashed = (row._mapping["password_hash"] if found else _DUMMY_HASH) or ""
        try:
            valid = await asyncio.to_thread(
                bcrypt.checkpw, password.encode("utf-8"), hashed.encode("utf-8")
            )
        except ValueError:
            valid = False
        return found and valid

    # --- bot user bindings --------------------------------------------------

    async def _bot_user_binding(
        self, conn, binding_id: str
    ) -> models.BotUserBinding | None:
        """Read a binding row; unbound rows (user_id 0) are not found."""
        row = (
            await conn.execute(
                text(
                    f"SELECT {BOT_USER_BINDING_COLUMNS} FROM bot_user_bindings "
                    "WHERE id = :id AND user_id > 0"
                ),
                {"id": binding_id},
            )
        ).mappings().first()
        return None if row is None else bot_user_binding_from_row(row)

    async def bot_user_binding(
        self, bot: str, sender: str
    ) -> models.BotUserBinding | None:
        """The completed binding of one platform sender of ``bot`` scope."""
        async with self.engine.connect() as conn:
            return await self._bot_user_binding(conn, bot_identity_id(bot, sender))

    async def _bot_binding_row(
        self, conn, binding_id: str
    ) -> models.BotUserBinding | None:
        """Serialize challenge work on the stable binding row."""
        row = (
            await conn.execute(
                text(
                    f"SELECT {BOT_USER_BINDING_COLUMNS} FROM bot_user_bindings "
                    f"WHERE id = :id{self._lock_clause()}"
                ),
                {"id": binding_id},
            )
        ).mappings().first()
        return None if row is None else bot_user_binding_from_row(row)

    async def _bot_binding_challenge(
        self, conn, challenge_id: str, *, locked: bool = False
    ) -> models.BotBindingChallenge | None:
        sql = (
            f"SELECT {BOT_BINDING_CHALLENGE_COLUMNS} FROM bot_binding_challenges "
            "WHERE id = :id"
        )
        if locked:
            sql += self._lock_clause()
        row = (
            await conn.execute(text(sql), {"id": challenge_id})
        ).mappings().first()
        return None if row is None else bot_binding_challenge_from_row(row)

    async def note_bot_sender_name(self, bot: str, sender: str, name: str) -> None:
        """Cache the display name a channel reported for a bound sender.

        Writing only on change keeps the common turn free of an extra write; an
        empty or over-long name never clears a stored one.
        """
        name = (name or "").strip()
        if (
            bot == ""
            or sender == ""
            or name == ""
            or len(name) > constants.BotSenderNameMaxRunes
        ):
            return
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE bot_user_bindings SET sender_name = :name "
                    "WHERE id = :id AND user_id > 0 "
                    "AND (sender_name IS NULL OR sender_name <> :name)"
                ),
                {"name": name, "id": bot_identity_id(bot, sender)},
            )

    async def new_bot_binding_challenge(
        self,
        bot: models.NotificationBot,
        sender: str,
        now: dt.datetime,
        explicit: bool = False,
    ) -> str:
        """Issue a binding link for an unbound sender of ``bot``.

        While a valid link exists, implicit requests report
        :class:`BotBindingPendingError`; explicit ones replace it at most once a
        minute, and at most three links are issued per ten minutes. Counters are
        updated under the binding row lock. The plaintext token is returned; only
        its hash is stored.
        """
        scope = notification_rules.identity_scope(bot)
        if scope == "" or sender == "":
            raise BotBindingChallengeError()
        token = secrets.token_hex(32)
        binding_id = bot_identity_id(scope, sender)
        channel = notification_rules.channel_kind(bot)
        async with self.engine.begin() as conn:
            await insert_ignore(
                conn,
                "bot_user_bindings",
                {
                    "id": binding_id,
                    "bot_id": scope,
                    "config_id": bot.id,
                    "channel": channel,
                    "sender_id": sender,
                    "guide_count": 0,
                    "user_id": 0,
                    "created_at": time_ptr(now),
                    "updated_at": time_ptr(now),
                },
                is_mysql=self._is_mysql(),
            )
            existing = await self._bot_binding_row(conn, binding_id)
            if existing is None:
                raise BotBindingChallengeError()
            if existing.user_id > 0:
                raise RuntimeError("当前聊天账号已绑定，请在个人配置解除后重新绑定")
            active = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM bot_binding_challenges "
                        "WHERE binding_id = :id AND status IN :statuses "
                        "AND expires_at > :now"
                    ).bindparams(
                        bindparam("statuses", expanding=True)
                    ),
                    {
                        "id": binding_id,
                        "statuses": list(BOT_BINDING_OPEN_STATUSES),
                        "now": time_ptr(now),
                    },
                )
            ).scalar()
            if int(active or 0) > 0 and not explicit:
                raise BotBindingPendingError()
            if (
                explicit
                and existing.last_link_at is not None
                and now - existing.last_link_at < BOT_BINDING_EXPLICIT_EVERY
            ):
                raise BotBindingRateLimitedError()
            start, count = existing.guide_window_start, existing.guide_count
            if start is None or now - start >= BOT_BINDING_GUIDE_WINDOW:
                start, count = now, 0
            if count >= BOT_BINDING_GUIDE_MAX:
                raise BotBindingRateLimitedError()
            await conn.execute(
                text(
                    "UPDATE bot_user_bindings SET guide_window_start = :start, "
                    "guide_count = :count, last_link_at = :now, config_id = :config, "
                    "channel = :channel, updated_at = :now WHERE id = :id"
                ),
                {
                    "start": time_ptr(start),
                    "count": count + 1,
                    "now": time_ptr(now),
                    "config": bot.id,
                    "channel": channel,
                    "id": binding_id,
                },
            )
            await conn.execute(
                text(
                    "UPDATE bot_binding_challenges SET status = 'expired' "
                    "WHERE binding_id = :id AND status IN :statuses"
                ).bindparams(bindparam("statuses", expanding=True)),
                {"id": binding_id, "statuses": list(BOT_BINDING_OPEN_STATUSES)},
            )
            await conn.execute(
                text(
                    "INSERT INTO bot_binding_challenges (id, binding_id, config_id, "
                    "channel, sender_mask, user_id, code_hash, status, attempts, "
                    "expires_at, created_at) VALUES (:id, :binding, :config, :channel, "
                    ":mask, 0, '', 'pending', 0, :expires, :now)"
                ),
                {
                    "id": hex_sha256(token),
                    "binding": binding_id,
                    "config": bot.id,
                    "channel": channel,
                    "mask": mask_bot_sender(sender),
                    "expires": time_ptr(now + BOT_BINDING_CHALLENGE_TTL),
                    "now": time_ptr(now),
                },
            )
        return token

    async def bot_binding_challenge_info(self, token: str) -> tuple[str, str, str]:
        """Owning configuration, channel and masked sender of a link."""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT config_id, channel, sender_mask FROM "
                        "bot_binding_challenges WHERE id = :id"
                    ),
                    {"id": hex_sha256(token)},
                )
            ).mappings().first()
        if row is None:
            raise BotBindingChallengeError()
        return (
            row_str(row, "config_id"),
            row_str(row, "channel"),
            row_str(row, "sender_mask"),
        )

    async def bot_binding_challenge_status(
        self, token: str, user_id: int, now: dt.datetime
    ) -> str:
        """Status of a link, or a challenge error when it is unusable."""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT user_id, status, expires_at FROM "
                        "bot_binding_challenges WHERE id = :id"
                    ),
                    {"id": hex_sha256(token)},
                )
            ).mappings().first()
        if row is None:
            raise BotBindingChallengeError()
        expires_at = row_time(row, "expires_at")
        status = row_str(row, "status")
        if expires_at is None or expires_at <= now or status == "expired":
            raise BotBindingChallengeError()
        owner = row_int(row, "user_id")
        if owner != 0 and owner != user_id:
            raise RuntimeError("链接已由其他平台账号确认，请回企业微信重新获取绑定链接")
        return status

    async def claim_bot_binding_challenge(
        self, token: str, user_id: int, now: dt.datetime
    ) -> str:
        """Claim a link for ``user_id``; reopening keeps the same code."""
        if user_id <= 0:
            raise BotBindingChallengeError()
        # A stable 80-bit code derived from the browser-only nonce and account:
        # only its hash is stored, so reopening a request does not rotate it.
        code = hex_sha256(f"{token}\x00{user_id}")[:20]
        async with self.engine.begin() as conn:
            challenge = await self._bot_binding_challenge(conn, hex_sha256(token))
            if challenge is None:
                raise BotBindingChallengeError()
            binding = await self._bot_binding_row(conn, challenge.binding_id)
            if binding is None:
                raise RecordNotFoundError()
            challenge = await self._bot_binding_challenge(
                conn, challenge.id, locked=True
            )
            if challenge is None:
                raise BotBindingChallengeError()
            if (
                binding.user_id > 0
                or challenge.expires_at is None
                or challenge.expires_at <= now
                or challenge.status in ("expired", "confirmed")
            ):
                raise BotBindingChallengeError()
            if challenge.user_id != 0 and challenge.user_id != user_id:
                raise RuntimeError("链接已由其他平台账号确认，请回到聊天中重新获取绑定链接")
            if challenge.status != "claimed":
                await conn.execute(
                    text(
                        "UPDATE bot_binding_challenges SET user_id = :user, "
                        "code_hash = :hash, status = 'claimed', attempts = 0 "
                        "WHERE id = :id"
                    ),
                    {"user": user_id, "hash": hex_sha256(code), "id": challenge.id},
                )
        return code.upper()

    async def confirm_bot_user_binding(
        self,
        bot: models.NotificationBot,
        sender: str,
        code: str,
        now: dt.datetime,
    ) -> models.BotUserBinding:
        """Complete a binding from the trusted event of the original sender.

        The claimed challenge must belong to this configuration (legacy WeCom
        challenges without a configuration are accepted by scope). A wrong code
        records the attempt and then reports :class:`BotBindingCodeError`, so the
        counter survives the rejected transaction.
        """
        scope = notification_rules.identity_scope(bot)
        channel = notification_rules.channel_kind(bot)
        binding: models.BotUserBinding | None = None
        denied = False
        async with self.engine.begin() as conn:
            binding = await self._bot_binding_row(
                conn, bot_identity_id(scope, sender)
            )
            if binding is None:
                raise BotBindingCodeError()
            if binding.user_id > 0:
                raise RuntimeError("当前账号已经绑定，请在个人配置查看")
            row = (
                await conn.execute(
                    text(
                        f"SELECT {BOT_BINDING_CHALLENGE_COLUMNS} FROM "
                        "bot_binding_challenges WHERE binding_id = :binding "
                        "AND status = 'claimed' ORDER BY created_at DESC LIMIT 1"
                    ),
                    {"binding": binding.id},
                )
            ).mappings().first()
            if row is None:
                raise BotBindingCodeError()
            challenge = bot_binding_challenge_from_row(row)
            if (
                challenge.expires_at is None
                or challenge.expires_at <= now
                or challenge.attempts >= BOT_BINDING_MAX_ATTEMPTS
                or (challenge.config_id != "" and challenge.config_id != bot.id)
            ):
                raise BotBindingCodeError()
            if not hmac.compare_digest(
                challenge.code_hash or "", hex_sha256((code or "").strip().lower())
            ):
                attempts = challenge.attempts + 1
                if attempts >= BOT_BINDING_MAX_ATTEMPTS:
                    await conn.execute(
                        text(
                            "UPDATE bot_binding_challenges SET attempts = :attempts, "
                            "status = 'expired' WHERE id = :id"
                        ),
                        {"attempts": attempts, "id": challenge.id},
                    )
                else:
                    await conn.execute(
                        text(
                            "UPDATE bot_binding_challenges SET attempts = :attempts "
                            "WHERE id = :id"
                        ),
                        {"attempts": attempts, "id": challenge.id},
                    )
                denied = True
            else:
                await conn.execute(
                    text(
                        "UPDATE bot_user_bindings SET user_id = :user, "
                        "config_id = :config, channel = :channel, guide_count = 0, "
                        "target_verified_at = NULL, updated_at = :now WHERE id = :id"
                    ),
                    {
                        "user": challenge.user_id,
                        "config": bot.id,
                        "channel": channel,
                        "now": time_ptr(now),
                        "id": binding.id,
                    },
                )
                binding.user_id = challenge.user_id
                binding.config_id = bot.id
                binding.channel = channel
                binding.updated_at = now
                await conn.execute(
                    text(
                        "UPDATE bot_binding_challenges SET status = 'confirmed', "
                        "code_hash = '' WHERE binding_id = :binding "
                        "AND status IN :statuses"
                    ).bindparams(bindparam("statuses", expanding=True)),
                    {
                        "binding": binding.id,
                        "statuses": list(BOT_BINDING_OPEN_STATUSES),
                    },
                )
        if denied:
            err = BotBindingCodeError()
            err.binding = binding
            raise err
        if binding is None:
            raise BotBindingCodeError()
        return binding

    async def bot_user_bindings(self, user_id: int) -> list[models.BotUserBinding]:
        """Every completed binding of one platform account, newest first."""
        async with self.engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        text(
                            f"SELECT {BOT_USER_BINDING_COLUMNS} FROM "
                            "bot_user_bindings WHERE user_id = :user "
                            "ORDER BY updated_at DESC"
                        ),
                        {"user": user_id},
                    )
                )
                .mappings()
                .all()
            )
        return [bot_user_binding_from_row(row) for row in rows]

    async def revoke_bot_user_binding(
        self, binding_id: str, user_id: int, now: dt.datetime
    ) -> None:
        """Unbind one sender of one account; other accounts cannot do it."""
        async with self.engine.begin() as conn:
            row = await self._bot_binding_row(conn, binding_id)
            if row is None or user_id <= 0 or row.user_id != user_id:
                raise RecordNotFoundError()
            await conn.execute(
                text(
                    "UPDATE bot_user_bindings SET user_id = 0, "
                    "target_verified_at = NULL, sender_name = '', updated_at = :now "
                    "WHERE id = :id"
                ),
                {"now": time_ptr(now), "id": binding_id},
            )
            await self._cancel_bot_drafts_where(
                conn,
                "账号绑定已解除",
                "identity_scope = :scope AND sender_id = :sender",
                {"scope": row.bot_id, "sender": row.sender_id},
            )
            await conn.execute(
                text(
                    "UPDATE bot_binding_challenges SET status = 'expired', "
                    "code_hash = '' WHERE binding_id = :id"
                ),
                {"id": binding_id},
            )

    async def _cancel_bot_drafts_where(
        self, conn, reason: str, where: str, params: dict[str, object]
    ) -> None:
        """Invalidate pending drafts; executing drafts are left alone."""
        await conn.execute(
            text(
                "UPDATE bot_pending_drafts SET status = 'cancelled', reason = :reason, "
                f"updated_at = :now WHERE status = 'pending' AND {where}"
            ),
            {"reason": reason, "now": time_ptr(utc_now()), **params},
        )

    async def delete_expired_bot_binding_challenges(
        self, now: dt.datetime, *, cancelled: bool = False
    ) -> int:
        """Remove a bounded batch after one day of retention.

        Binding rows are permanent. Expiry is immutable, so concurrent cleanup
        instances can safely select the same ids: DELETE is idempotent and
        active requests cannot enter this batch. ``cancelled`` stands in for
        caller cancellation: a cancelled caller reports an error and deletes
        nothing.
        """
        if cancelled:
            raise RuntimeError("context canceled")
        cutoff = now - BOT_BINDING_CLEANUP_RETENTION
        async with self.engine.begin() as conn:
            ids = list(
                (
                    await conn.execute(
                        text(
                            "SELECT id FROM bot_binding_challenges "
                            "WHERE expires_at <= :cutoff ORDER BY expires_at ASC "
                            f"LIMIT {BOT_BINDING_CLEANUP_BATCH}"
                        ),
                        {"cutoff": time_ptr(cutoff)},
                    )
                ).scalars()
            )
            if not ids:
                return 0
            result = await conn.execute(
                text(
                    "DELETE FROM bot_binding_challenges WHERE id IN :ids "
                    "AND expires_at <= :cutoff"
                ).bindparams(bindparam("ids", expanding=True)),
                {"ids": ids, "cutoff": time_ptr(cutoff)},
            )
            return int(result.rowcount or 0)

    async def revoke_bot_config_identities(
        self, conn, bot: models.NotificationBot
    ) -> None:
        """Revoke the identities of a deleted configuration (runs in its tx).

        New channels scope identities by the configuration ID, so all of them
        go. A legacy WeCom scope (the external Bot ID) is revoked only when no
        other configuration keeps using it.
        """
        scope = notification_rules.identity_scope(bot)
        await self._cancel_bot_drafts_where(
            conn, "机器人已删除", "config_id = :config", {"config": bot.id}
        )
        if notification_rules.channel_kind(bot) == constants.BotChannelWeCom:
            others = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM notification_bots WHERE id <> :id "
                        "AND external_app_id = :bot AND (channel = :channel "
                        "OR channel = '')"
                    ),
                    {
                        "id": bot.id,
                        "bot": bot.bot_id,
                        "channel": constants.BotChannelWeCom,
                    },
                )
            ).scalar()
            if int(others or 0) > 0:
                await conn.execute(
                    text(
                        "UPDATE bot_binding_challenges SET status = 'expired', "
                        "code_hash = '' WHERE config_id = :config "
                        "AND status IN :statuses"
                    ).bindparams(bindparam("statuses", expanding=True)),
                    {
                        "config": bot.id,
                        "statuses": list(BOT_BINDING_OPEN_STATUSES),
                    },
                )
                return
        ids = list(
            (
                await conn.execute(
                    text("SELECT id FROM bot_user_bindings WHERE bot_id = :scope"),
                    {"scope": scope},
                )
            ).scalars()
        )
        if not ids:
            return
        await conn.execute(
            text(
                "UPDATE bot_user_bindings SET user_id = 0, "
                "target_verified_at = NULL, updated_at = :now WHERE id IN :ids"
            ).bindparams(bindparam("ids", expanding=True)),
            {"now": time_ptr(utc_now()), "ids": ids},
        )
        await conn.execute(
            text(
                "UPDATE bot_binding_challenges SET status = 'expired', "
                "code_hash = '' WHERE binding_id IN :ids"
            ).bindparams(bindparam("ids", expanding=True)),
            {"ids": ids},
        )


__all__ = [
    "BUILTIN_PLATFORM_ADMINS",
    "LOGIN_TAKEN_MESSAGE",
    "MAX_CLI_MODELS",
    "MAX_PASSWORD_LENGTH",
    "MIN_PASSWORD_LENGTH",
    "PASSWORD_LENGTH_MESSAGE",
    "PLATFORM_ADMINS_ENV",
    "PLATFORM_ROLE_ADMIN",
    "AgentCLICredentialUpdate",
    "AssistantDefaultExecutorUnavailableError",
    "BotBindingChallengeError",
    "BotBindingCodeError",
    "BotBindingPendingError",
    "BotBindingRateLimitedError",
    "LoginTakenError",
    "PasswordLengthError",
    "PlatformAdminRecord",
    "User",
    "UserCredentialUpdate",
    "UserNotFoundError",
    "UsersRepo",
    "bot_binding_challenge_from_row",
    "bot_identity_id",
    "bot_user_binding_from_row",
    "env_platform_admins",
    "first_assistant_executor",
    "hex_sha256",
    "is_allowlisted_platform_admin",
    "is_builtin_platform_admin",
    "is_domain_platform_admin",
    "managed_git_http_credential",
    "mask_bot_sender",
    "user_has_config",
]