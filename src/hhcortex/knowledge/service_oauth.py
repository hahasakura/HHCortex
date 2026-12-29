"""OAuth lifecycle methods for the knowledge connector Service."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import inspect
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode

from hhcortex import apperr
from hhcortex.domain import models as domain_models
from hhcortex.domain.constants import ConnectorAuthOAuth, ConnectorTypeMCP

from .connector import (
    ERR_CONNECTOR_NOT_FOUND,
    ConnectorError,
    clean_list,
    first_non_empty,
    truncate_runes,
)
from .connector_common import go_json_marshal
from .crypto import SecretError, open_secret, seal_secret
from .oauth import (
    OAUTH_PENDING_MAX,
    OAUTH_REFRESH_SKEW,
    OAUTH_STATE_TTL,
    OAuthAuthMethodBasic,
    OAuthAuthMethodNone,
    OAuthAuthMethodPost,
    OAuthModeAuto,
    OAuthModeNone,
    OAuthStatePayload,
    TokenRequest,
    TokenResponse,
    builtin_oauth_presets,
    cimd_client_id,
    env_oauth_app,
    exchange_token,
    new_pkce,
    oauth_state_secret,
    parse_secret_expiry,
    refresh_token,
    resolve_oauth_preset,
    sign_state,
    token_expiry,
    validate_auth_url,
    verify_state_at,
)
from .oauth_discovery import (
    discover_auth_server,
    discover_protected_resource,
    probe_www_authenticate,
    register_client,
)

OAUTH_DISCOVERY_TTL = 600

OAuthCallbackCodeFailed = "oauth_failed"
OAuthCallbackCodeConnectorChanged = "connector_changed"
OAuthCallbackCodeStateInvalid = "state_invalid"


@dataclass
class PendingOAuth:
    uid: int = 0
    connector_id: str = ""
    redirect_uri: str = ""
    code_verifier: str = ""
    client_id: str = ""
    client_secret: str = ""
    token_url: str = ""
    auth_method: str = ""
    resource: str = ""
    scope: str = ""
    expires_at: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.UTC))
    connector_type: str = ""
    endpoint_digest: str = ""
    config_digest: str = ""


@dataclass
class DiscoveredOAuth:
    authorization_url: str = ""
    token_url: str = ""
    registration_url: str = ""
    resource: str = ""
    resource_indicators: bool = False
    client_id_metadata: bool = False
    scopes: list[str] = field(default_factory=list)
    token_auth_methods: list[str] = field(default_factory=list)
    expires_at: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.UTC))


@dataclass
class OAuthPresetInfo:
    key: str = ""
    name: str = ""
    configured: bool = False
    redirect_uri: str = ""
    scopes: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "key": self.key,
            "name": self.name,
            "configured": self.configured,
            "redirectUri": self.redirect_uri,
        }
        if self.scopes:
            out["scopes"] = list(self.scopes)
        return out


class OAuthCallbackError(Exception):
    def __init__(self, code: str, err: BaseException) -> None:
        super().__init__(str(err))
        self.code = code
        self.err = err

    def __str__(self) -> str:
        return str(self.err)


def oauth_callback_error(code: str, err: BaseException | None) -> OAuthCallbackError | None:
    if err is None:
        return None
    return OAuthCallbackError(code, err)


def redact_oauth_sensitive(text: str, *values: str) -> str:
    for value in values:
        value = (value or "").strip()
        if not value:
            continue
        variants = [
            value,
            quote(value, safe=""),
            quote(value, safe="/:@!$&'()*+,;=-._~"),
            quote(quote(value, safe=""), safe=""),
        ]
        for variant in variants:
            if variant:
                text = text.replace(variant, "***")
    return text


def oauth_digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def oauth_connector_fingerprint(conn: domain_models.KnowledgeConnector) -> tuple[str, str]:
    from .oauth_discovery import canonical_resource

    endpoint = canonical_resource(conn.endpoint)
    keys = [
        "oauthMode",
        "oauthPreset",
        "oauthClientId",
        "oauthAuthorizeUrl",
        "oauthTokenUrl",
        "oauthScopes",
        "oauthTokenHeader",
        "oauthTokenPrefix",
        "oauthResource",
    ]
    extra = conn.config.extra or {}
    pairs = [key + "=" + (extra.get(key) or "") for key in keys]
    endpoint_digest = oauth_digest(endpoint)
    config_digest = oauth_digest(conn.type + "|" + endpoint + "|" + "\x00".join(pairs))
    return endpoint_digest, config_digest


@dataclass
class OAuthIdentity:
    connector_type: str = ""
    endpoint_digest: str = ""
    config_digest: str = ""

    def matches(self, conn: domain_models.KnowledgeConnector) -> bool:
        if self.connector_type and self.connector_type.lower() != (conn.type or "").lower():
            return False
        ed, cd = oauth_connector_fingerprint(conn)
        return self.endpoint_digest == ed and self.config_digest == cd


def oauth_identity_of(conn: domain_models.KnowledgeConnector) -> OAuthIdentity:
    ed, cd = oauth_connector_fingerprint(conn)
    return OAuthIdentity(connector_type=conn.type, endpoint_digest=ed, config_digest=cd)


def oauth_fingerprint_matches(pending: PendingOAuth, conn: domain_models.KnowledgeConnector) -> bool:
    return OAuthIdentity(
        connector_type=pending.connector_type,
        endpoint_digest=pending.endpoint_digest,
        config_digest=pending.config_digest,
    ).matches(conn)


class OAuthServiceMixin:
    """Mixin implementing OAuth methods; expects Service attributes."""

    async def _lock_acquire(self, key: str) -> tuple[asyncio.Lock, dict[str, int]]:
        raise NotImplementedError

    async def _lock_release(self, key: str, lock: asyncio.Lock) -> None:
        raise NotImplementedError

    async def _store_get(self, uid: int, connector_id: str) -> domain_models.KnowledgeConnector | None:
        raise NotImplementedError

    async def _store_put(self, conn: domain_models.KnowledgeConnector) -> None:
        raise NotImplementedError

    def _evict_instance(self, uid: int, connector_id: str) -> None:
        raise NotImplementedError

    @contextlib.asynccontextmanager
    async def _connector_lock(self, key: str) -> AsyncIterator[None]:
        lock, _ = await self._lock_acquire(key)
        try:
            yield
        finally:
            await self._lock_release(key, lock)

    async def _cas_connector_secret(
        self, ctx: Any, uid: int, connector_id: str, expected: str, sealed: str
    ) -> tuple[bool, Exception | None]:
        store = self.store
        if hasattr(store, "update_knowledge_connector_secret"):
            try:
                updated = store.update_knowledge_connector_secret(uid, connector_id, expected, sealed)
                if inspect.isawaitable(updated):
                    updated = await updated
                return bool(updated), None
            except Exception as exc:
                return False, exc
        latest = await self._store_get(uid, connector_id)
        if latest is None:
            return False, ConnectorError(ERR_CONNECTOR_NOT_FOUND)
        if (latest.secret_enc or "") != (expected or ""):
            return False, None
        latest.secret_enc = sealed
        latest.secret_configured = sealed != ""
        try:
            await self._store_put(latest)
        except Exception as exc:
            return False, exc
        return True, None

    async def _cas_connector_config(
        self, ctx: Any, uid: int, connector_id: str, expected: str, current: str
    ) -> tuple[bool, Exception | None]:
        store = self.store
        if hasattr(store, "update_knowledge_connector_config"):
            try:
                updated = store.update_knowledge_connector_config(uid, connector_id, expected, current)
                if inspect.isawaitable(updated):
                    updated = await updated
                return bool(updated), None
            except Exception as exc:
                return False, exc
        latest = await self._store_get(uid, connector_id)
        if latest is None:
            return False, ConnectorError(ERR_CONNECTOR_NOT_FOUND)
        expected_json = go_json_marshal(latest.config.to_wire(), sort_keys=False)
        if expected_json != expected:
            return False, None
        try:
            parsed = json.loads(current)
            latest.config = domain_models.KnowledgeConnectorConfig.from_wire(parsed)
        except Exception as exc:
            return False, exc
        try:
            await self._store_put(latest)
        except Exception as exc:
            return False, exc
        return True, None

    def _clear_oauth_state(self, uid: int, connector_id: str) -> None:
        key = self.instance_key(uid, connector_id)
        for nonce in list(self.oauth_pending.keys()):
            pending = self.oauth_pending[nonce]
            if pending.uid == uid and pending.connector_id == connector_id:
                del self.oauth_pending[nonce]
        for cache_key in list(self.oauth_cache.keys()):
            if cache_key.startswith(key + "|"):
                del self.oauth_cache[cache_key]

    def _put_pending(self, nonce: str, pending: PendingOAuth) -> None:
        now = self.now()
        for key in list(self.oauth_pending.keys()):
            if now > self.oauth_pending[key].expires_at:
                del self.oauth_pending[key]
        if len(self.oauth_pending) >= OAUTH_PENDING_MAX:
            oldest_key = ""
            oldest: dt.datetime | None = None
            for key, entry in self.oauth_pending.items():
                if oldest is None or entry.expires_at < oldest:
                    oldest_key, oldest = key, entry.expires_at
            if oldest_key:
                del self.oauth_pending[oldest_key]
        self.oauth_pending[nonce] = pending

    def _take_pending(self, nonce: str) -> tuple[PendingOAuth | None, bool]:
        pending = self.oauth_pending.get(nonce)
        if pending is None:
            return None, False
        del self.oauth_pending[nonce]
        if self.now() > pending.expires_at:
            return None, False
        return pending, True

    def _cached_discovery(self, key: str) -> tuple[DiscoveredOAuth | None, bool]:
        entry = self.oauth_cache.get(key)
        if entry is None:
            return None, False
        if self.now() > entry.expires_at:
            del self.oauth_cache[key]
            return None, False
        return entry, True

    def _cache_discovery(self, key: str, entry: DiscoveredOAuth) -> None:
        now = self.now()
        for cached_key in list(self.oauth_cache.keys()):
            if now > self.oauth_cache[cached_key].expires_at:
                del self.oauth_cache[cached_key]
        if len(self.oauth_cache) >= 256:
            self.oauth_cache = {}
        entry.expires_at = now + dt.timedelta(seconds=OAUTH_DISCOVERY_TTL)
        self.oauth_cache[key] = entry

    def _clear_oauth_discovery(self, uid: int, connector_id: str) -> None:
        prefix = self.instance_key(uid, connector_id) + "|"
        for key in list(self.oauth_cache.keys()):
            if key.startswith(prefix):
                del self.oauth_cache[key]

    async def _discover_oauth(self, ctx: Any, saved: domain_models.KnowledgeConnector) -> DiscoveredOAuth:
        ed, cd = oauth_connector_fingerprint(saved)
        key = self.instance_key(saved.owner_user_id, saved.id) + "|" + ed + "|" + cd
        entry, ok = self._cached_discovery(key)
        if ok and entry is not None:
            return entry
        www_auth = await probe_www_authenticate(saved.endpoint)
        res_meta = await discover_protected_resource(saved.endpoint, www_auth)
        if not res_meta.authorization_servers:
            raise apperr.new(apperr.Kind.UPSTREAM, "MCP 服务未声明 OAuth 授权服务器")
        auth_server = await discover_auth_server(res_meta.authorization_servers[0])
        scopes = auth_server.scopes_supported or res_meta.scopes_supported
        from .oauth_discovery import canonical_resource

        entry = DiscoveredOAuth(
            authorization_url=auth_server.authorization_endpoint,
            token_url=auth_server.token_endpoint,
            registration_url=auth_server.registration_endpoint,
            resource=first_non_empty(res_meta.resource, canonical_resource(saved.endpoint)),
            resource_indicators=auth_server.resource_indicators_supported,
            client_id_metadata=auth_server.client_id_metadata_document_supported,
            scopes=list(scopes),
            token_auth_methods=list(auth_server.token_endpoint_auth_methods_supported),
        )
        self._cache_discovery(key, entry)
        return entry

    async def start_oauth(
        self, ctx: Any, uid: int, connector_id: str, public_url: str
    ) -> tuple[str, str]:
        saved = await self._store_get(uid, (connector_id or "").strip())
        if saved is None:
            raise apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND)
        mode = self._oauth_mode(saved.config)
        if mode == OAuthModeNone:
            raise apperr.new(apperr.Kind.INVALID, "该连接器未开启 OAuth 授权")
        identity = oauth_identity_of(saved)
        try:
            current = open_secret(uid, saved.id, saved.secret_enc)
        except Exception as exc:
            raise apperr.new(apperr.Kind.UNAVAILABLE, "读取连接器凭据失败") from exc
        preset = resolve_oauth_preset(saved.config)
        env_app = env_oauth_app(preset.key)
        base = first_non_empty(public_url, self.public_base_url).rstrip("/")
        if not base:
            raise apperr.new(apperr.Kind.INVALID, "无法确定平台公开访问地址")
        redirect_uri = base + "/api/knowledge/oauth/" + quote(saved.type, safe="") + "/callback"
        extra = saved.config.extra or {}
        client_id = first_non_empty(current.oauth_client_id, extra.get("oauthClientId", ""), env_app.client_id)
        client_secret = first_non_empty(current.oauth_client_secret, env_app.client_secret)
        auth_method = first_non_empty(current.oauth_token_auth_method, preset.auth_method)
        authorize_endpoint = first_non_empty(extra.get("oauthAuthorizeUrl", ""), preset.authorize_url)
        token_endpoint = first_non_empty(
            current.oauth_token_url, extra.get("oauthTokenUrl", ""), preset.token_url
        )
        resource = first_non_empty(current.oauth_resource, extra.get("oauthResource", ""))
        scopes = list(env_app.scopes)
        scopes.extend(preset.scopes)
        from .oauth import split_oauth_scopes

        scopes.extend(split_oauth_scopes(extra.get("oauthScopes", "")))
        registered_client = False
        if mode == OAuthModeAuto:
            try:
                discovered = await self._discover_oauth(ctx, saved)
            except Exception as exc:
                raise apperr.new(
                    apperr.Kind.UPSTREAM, "OAuth 自动发现失败：" + truncate_runes(str(exc), 200)
                ) from exc
            authorize_endpoint = discovered.authorization_url
            token_endpoint = discovered.token_url
            if not scopes:
                scopes = discovered.scopes
            if not resource and discovered.resource_indicators:
                resource = discovered.resource
            if not client_id:
                cimd = cimd_client_id(base) if discovered.client_id_metadata else ""
                if cimd:
                    client_id = cimd
                    auth_method = OAuthAuthMethodNone
                elif discovered.registration_url:
                    try:
                        reg = await register_client(
                            discovered.registration_url, redirect_uri, "HHCortex Knowledge"
                        )
                    except Exception as exc:
                        raise apperr.new(apperr.Kind.UPSTREAM, truncate_runes(str(exc), 200)) from exc
                    client_id = reg.client_id
                    client_secret = reg.client_secret
                    auth_method = first_non_empty(reg.token_endpoint_auth_method, OAuthAuthMethodBasic)
                    registered_client = True
                else:
                    raise apperr.new(
                        apperr.Kind.INVALID, "OAuth 服务未提供客户端注册方式，请在连接器配置中填写 Client ID"
                    )
            if not (auth_method or "").strip():
                auth_method = self._pick_token_auth_method(discovered.token_auth_methods)
        elif not (auth_method or "").strip():
            auth_method = OAuthAuthMethodPost
        authorize_endpoint = (authorize_endpoint or "").strip()
        token_endpoint = (token_endpoint or "").strip()
        if not authorize_endpoint or not token_endpoint:
            raise apperr.new(apperr.Kind.INVALID, "缺少 OAuth 授权地址或 Token 地址")
        try:
            validate_auth_url(authorize_endpoint)
        except ValueError as exc:
            raise apperr.new(apperr.Kind.INVALID, str(exc)) from exc
        try:
            validate_auth_url(token_endpoint)
        except ValueError as exc:
            raise apperr.new(apperr.Kind.INVALID, str(exc)) from exc
        client_id = (client_id or "").strip()
        if not client_id:
            raise apperr.new(apperr.Kind.INVALID, "缺少 OAuth Client ID，请先配置平台 OAuth 应用")
        scope = " ".join(clean_list(scopes))
        lock_key = self.instance_key(uid, saved.id)
        async with self._connector_lock(lock_key):
            latest = await self._store_get(uid, saved.id)
            if latest is None:
                raise apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND)
            if not identity.matches(latest):
                raise apperr.new(apperr.Kind.INVALID, "oauth connector changed during authorization")
            if registered_client:
                await self._persist_oauth_registration(
                    ctx, uid, latest.id, client_id, client_secret, auth_method, token_endpoint
                )
            saved = await self._persist_oauth_config(
                ctx, latest, mode, authorize_endpoint, token_endpoint, client_id, scope, preset
            )
            endpoint_digest, config_digest = oauth_connector_fingerprint(saved)
            try:
                verifier, challenge = new_pkce()
            except Exception as exc:
                raise apperr.new(apperr.Kind.UNAVAILABLE, "安全随机数不可用，无法开始授权") from exc
            try:
                nonce = self._random_hex(16)
            except Exception as exc:
                raise apperr.new(apperr.Kind.UNAVAILABLE, "安全随机数不可用，无法开始授权") from exc
            expires_at = self.now() + dt.timedelta(seconds=OAUTH_STATE_TTL)
            try:
                signing_key = oauth_state_secret()
            except Exception as exc:
                raise apperr.new(apperr.Kind.UNAVAILABLE, "OAuth 签名密钥未配置") from exc
            state = sign_state(signing_key, OAuthStatePayload(nonce=nonce, exp=int(expires_at.timestamp())))
            self._put_pending(
                nonce,
                PendingOAuth(
                    uid=uid,
                    connector_id=saved.id,
                    redirect_uri=redirect_uri,
                    code_verifier=verifier,
                    client_id=client_id,
                    client_secret=client_secret,
                    token_url=token_endpoint,
                    auth_method=auth_method,
                    resource=resource,
                    scope=scope,
                    expires_at=expires_at,
                    connector_type=saved.type,
                    endpoint_digest=endpoint_digest,
                    config_digest=config_digest,
                ),
            )
            params: list[tuple[str, str]] = [
                ("response_type", "code"),
                ("client_id", client_id),
                ("redirect_uri", redirect_uri),
            ]
            if scope:
                params.append(("scope", scope))
            params.extend(
                [
                    ("state", state),
                    ("code_challenge", challenge),
                    ("code_challenge_method", "S256"),
                ]
            )
            if resource:
                params.append(("resource", resource))
            separator = "&" if "?" in authorize_endpoint else "?"
            authorize_url = authorize_endpoint + separator + urlencode(params)
            try:
                validate_auth_url(authorize_url)
            except ValueError as exc:
                raise apperr.new(apperr.Kind.INVALID, str(exc)) from exc
            return authorize_url, redirect_uri

    def _pick_token_auth_method(self, supported: list[str]) -> str:
        if not supported:
            return OAuthAuthMethodPost
        lowered = [(s or "").strip().lower() for s in supported]

        def has(want: str) -> bool:
            return want.lower() in lowered

        if has(OAuthAuthMethodBasic):
            return OAuthAuthMethodBasic
        if has(OAuthAuthMethodPost):
            return OAuthAuthMethodPost
        if has(OAuthAuthMethodNone):
            return OAuthAuthMethodNone
        raise apperr.new(apperr.Kind.INVALID, "OAuth 授权服务器不支持可用的客户端认证方式")

    async def _persist_oauth_registration(
        self,
        ctx: Any,
        uid: int,
        connector_id: str,
        client_id: str,
        client_secret: str,
        auth_method: str,
        token_url: str,
    ) -> None:
        for _attempt in range(2):
            latest = await self._store_get(uid, connector_id)
            if latest is None:
                raise apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND)
            try:
                secret = open_secret(uid, latest.id, latest.secret_enc)
            except Exception as exc:
                raise apperr.new(apperr.Kind.UNAVAILABLE, "读取连接器凭据失败") from exc
            secret.auth_type = ConnectorAuthOAuth
            secret.oauth_client_id = client_id
            secret.oauth_client_secret = client_secret
            secret.oauth_token_url = token_url
            secret.oauth_token_auth_method = auth_method
            try:
                sealed = seal_secret(uid, latest.id, secret)
            except Exception as exc:
                raise apperr.new(apperr.Kind.UNAVAILABLE, "加密 OAuth 客户端凭据失败") from exc
            updated, err = await self._cas_connector_secret(ctx, uid, latest.id, latest.secret_enc, sealed)
            if err is not None:
                raise apperr.new(apperr.Kind.UNAVAILABLE, "保存 OAuth 客户端凭据失败") from err
            if updated:
                self._evict_instance(uid, latest.id)
                return
        raise apperr.new(apperr.Kind.CONFLICT, "OAuth 客户端注册结果保存冲突，请重试")

    async def _persist_oauth_config(
        self,
        ctx: Any,
        saved: domain_models.KnowledgeConnector,
        mode: str,
        authorize_endpoint: str,
        token_endpoint: str,
        client_id: str,
        scope: str,
        preset: Any,
    ) -> domain_models.KnowledgeConnector:
        for _attempt in range(2):
            latest = await self._store_get(saved.owner_user_id, saved.id)
            if latest is None:
                raise apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND)
            extra = dict(latest.config.extra or {})
            changed = False

            def set_val(key: str, value: str, bucket: dict[str, str] = extra) -> None:
                nonlocal changed
                if value and bucket.get(key) != value:
                    bucket[key] = value
                    changed = True

            set_val("oauthMode", mode)
            set_val("oauthAuthorizeUrl", authorize_endpoint)
            set_val("oauthTokenUrl", token_endpoint)
            set_val("oauthClientId", client_id)
            set_val("oauthScopes", scope)
            if preset.key:
                header = first_non_empty(preset.token_header, "Authorization")
                if extra.get("oauthTokenHeader") != header:
                    extra["oauthTokenHeader"] = header
                    changed = True
                if extra.get("oauthTokenPrefix") != preset.token_prefix:
                    extra["oauthTokenPrefix"] = preset.token_prefix
                    changed = True
            if not changed:
                return latest
            cfg = domain_models.KnowledgeConnectorConfig(
                timeout_sec=latest.config.timeout_sec,
                headers=dict(latest.config.headers or {}),
                default_sources=list(latest.config.default_sources or []),
                allowed_tools=list(latest.config.allowed_tools or []),
                extra=extra,
            )
            expected_json = go_json_marshal(latest.config.to_wire(), sort_keys=False)
            config_json = go_json_marshal(cfg.to_wire(), sort_keys=False)
            updated, err = await self._cas_connector_config(
                ctx, saved.owner_user_id, saved.id, expected_json, config_json
            )
            if err is not None:
                raise apperr.new(apperr.Kind.UNAVAILABLE, "保存 OAuth 配置失败") from err
            if updated:
                latest.config = cfg
                self._evict_instance(saved.owner_user_id, saved.id)
                return latest
        raise apperr.new(apperr.Kind.CONFLICT, "OAuth 配置并发更新冲突，请重试")

    async def complete_oauth_callback(
        self, ctx: Any, connector_type: str, state: str, code: str, err_param: str
    ) -> str:
        try:
            signing_key = oauth_state_secret()
        except Exception as exc:
            raise oauth_callback_error(
                OAuthCallbackCodeFailed, apperr.new(apperr.Kind.UNAVAILABLE, "OAuth 签名密钥未配置")
            ) from exc
        try:
            payload = verify_state_at(signing_key, state, self.now())
        except Exception as exc:
            raise oauth_callback_error(
                OAuthCallbackCodeStateInvalid,
                apperr.new(apperr.Kind.INVALID, "OAuth 授权状态无效或已过期"),
            ) from exc
        pending, ok = self._take_pending(payload.nonce)
        if not ok or pending is None:
            raise oauth_callback_error(
                OAuthCallbackCodeStateInvalid,
                apperr.new(apperr.Kind.INVALID, "OAuth 授权请求不存在或已过期"),
            )
        connector_id = pending.connector_id
        changed_err = apperr.new(apperr.Kind.INVALID, "oauth connector changed during authorization")
        saved = await self._store_get(pending.uid, connector_id)
        if saved is None:
            raise oauth_callback_error(
                OAuthCallbackCodeFailed, apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND)
            )
        if connector_type and (connector_type or "").strip().lower() != pending.connector_type.lower():
            raise oauth_callback_error(OAuthCallbackCodeConnectorChanged, changed_err)
        if not oauth_fingerprint_matches(pending, saved):
            raise oauth_callback_error(OAuthCallbackCodeConnectorChanged, changed_err)
        if (err_param or "").strip():
            raise oauth_callback_error(
                OAuthCallbackCodeFailed, apperr.new(apperr.Kind.INVALID, "授权被拒绝")
            )
        code = (code or "").strip()
        if not code:
            raise oauth_callback_error(
                OAuthCallbackCodeFailed, apperr.new(apperr.Kind.INVALID, "授权回调缺少 code")
            )
        try:
            current = open_secret(pending.uid, saved.id, saved.secret_enc)
        except Exception as exc:
            raise oauth_callback_error(
                OAuthCallbackCodeFailed, apperr.new(apperr.Kind.UNAVAILABLE, "读取连接器凭据失败")
            ) from exc
        try:
            token = await exchange_token(
                TokenRequest(
                    token_url=pending.token_url,
                    grant_type="authorization_code",
                    code=code,
                    redirect_uri=pending.redirect_uri,
                    code_verifier=pending.code_verifier,
                    client_id=pending.client_id,
                    client_secret=pending.client_secret,
                    auth_method=pending.auth_method,
                    resource=pending.resource,
                    scope=pending.scope,
                )
            )
        except Exception as exc:
            from .oauth import oauth_upstream_error

            mapped = oauth_upstream_error(exc, current, pending.client_secret, code, pending.code_verifier)
            raise oauth_callback_error(OAuthCallbackCodeFailed, mapped or exc) from exc
        lock_key = self.instance_key(pending.uid, connector_id)
        async with self._connector_lock(lock_key):
            latest = await self._store_get(pending.uid, connector_id)
            if latest is None:
                raise oauth_callback_error(
                    OAuthCallbackCodeFailed, apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND)
                )
            if not oauth_fingerprint_matches(pending, latest):
                raise oauth_callback_error(OAuthCallbackCodeConnectorChanged, changed_err)
            try:
                latest_secret = open_secret(pending.uid, latest.id, latest.secret_enc)
            except Exception as exc:
                raise oauth_callback_error(
                    OAuthCallbackCodeFailed, apperr.new(apperr.Kind.UNAVAILABLE, "读取连接器凭据失败")
                ) from exc
            latest_secret.auth_type = ConnectorAuthOAuth
            latest_secret.token = token.access_token
            if token.refresh_token:
                latest_secret.refresh_token = token.refresh_token
            expiry = token_expiry(token, self.now())
            latest_secret.expires_at = expiry.strftime("%Y-%m-%dT%H:%M:%SZ") if expiry else ""
            latest_secret.oauth_client_id = pending.client_id
            latest_secret.oauth_client_secret = pending.client_secret
            latest_secret.oauth_token_url = pending.token_url
            latest_secret.oauth_token_auth_method = pending.auth_method
            latest_secret.oauth_resource = pending.resource
            try:
                sealed = seal_secret(pending.uid, latest.id, latest_secret)
            except Exception as exc:
                raise oauth_callback_error(
                    OAuthCallbackCodeFailed, apperr.new(apperr.Kind.UNAVAILABLE, "加密 OAuth 凭据失败")
                ) from exc
            updated, err = await self._cas_connector_secret(
                ctx, pending.uid, latest.id, latest.secret_enc, sealed
            )
            if err is not None:
                raise oauth_callback_error(
                    OAuthCallbackCodeFailed, apperr.new(apperr.Kind.UNAVAILABLE, "保存 OAuth 授权失败")
                ) from err
            if not updated:
                raise oauth_callback_error(
                    OAuthCallbackCodeConnectorChanged,
                    apperr.new(apperr.Kind.CONFLICT, "oauth connector changed during authorization"),
                )
            self._evict_instance(pending.uid, latest.id)
        return connector_id

    async def ensure_valid_secret(
        self, ctx: Any, uid: int, connector_id: str, force_refresh: bool, failed_token: str = ""
    ) -> domain_models.KnowledgeConnectorSecret:
        saved = await self._store_get(uid, (connector_id or "").strip())
        if saved is None:
            raise apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND)
        if self._oauth_mode(saved.config) == OAuthModeNone:
            try:
                return open_secret(uid, saved.id, saved.secret_enc)
            except SecretError as exc:
                raise apperr.new(apperr.Kind.UNAVAILABLE, str(exc)) from exc
        try:
            current = open_secret(uid, saved.id, saved.secret_enc)
        except Exception as exc:
            raise apperr.new(apperr.Kind.UNAVAILABLE, "读取连接器凭据失败") from exc
        if not force_refresh and not self._oauth_token_expired(current):
            return current
        lock_key = self.instance_key(uid, saved.id)
        async with self._connector_lock(lock_key):
            latest = await self._store_get(uid, saved.id)
            if latest is None:
                raise apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND)
            try:
                refreshed = open_secret(uid, latest.id, latest.secret_enc)
            except Exception as exc:
                raise apperr.new(apperr.Kind.UNAVAILABLE, "读取连接器凭据失败") from exc
            if (
                force_refresh
                and failed_token
                and refreshed.token
                and refreshed.token != failed_token
                and not self._oauth_token_expired(refreshed)
            ):
                return refreshed
            if (
                refreshed.token
                and refreshed.token != current.token
                and not self._oauth_token_expired(refreshed)
            ):
                return refreshed
            if not force_refresh and not self._oauth_token_expired(refreshed):
                return refreshed
            if not (refreshed.refresh_token or "").strip():
                raise apperr.new(apperr.Kind.FORBIDDEN, "OAuth 授权已失效，请重新授权")
            preset = resolve_oauth_preset(latest.config)
            extra = latest.config.extra or {}
            token_url = first_non_empty(refreshed.oauth_token_url, extra.get("oauthTokenUrl", ""), preset.token_url)
            auth_method = first_non_empty(
                refreshed.oauth_token_auth_method, preset.auth_method, OAuthAuthMethodPost
            )
            client_id = first_non_empty(
                refreshed.oauth_client_id, extra.get("oauthClientId", ""), env_oauth_app(preset.key).client_id
            )
            client_secret = first_non_empty(
                refreshed.oauth_client_secret, env_oauth_app(preset.key).client_secret
            )
            if not token_url or not client_id:
                raise apperr.new(apperr.Kind.INVALID, "OAuth 配置不完整，请重新授权")
            try:
                token = await refresh_token(
                    TokenRequest(
                        token_url=token_url,
                        client_id=client_id,
                        client_secret=client_secret,
                        auth_method=auth_method,
                        refresh_token=refreshed.refresh_token,
                        resource=refreshed.oauth_resource,
                    )
                )
            except Exception as exc:
                from .oauth import oauth_upstream_error

                mapped = oauth_upstream_error(exc, refreshed)
                raise mapped or exc
            if not (token.access_token or "").strip():
                raise apperr.new(apperr.Kind.UPSTREAM, "OAuth 刷新未返回访问令牌")
            return await self._commit_refreshed_secret(
                ctx, uid, latest.id, token, token_url, auth_method, client_id, client_secret, refreshed
            )

    def _apply_refreshed_token(
        self,
        base: domain_models.KnowledgeConnectorSecret,
        token: TokenResponse,
        token_url: str,
        auth_method: str,
        client_id: str,
        client_secret: str,
    ) -> domain_models.KnowledgeConnectorSecret:
        from dataclasses import replace

        out = replace(base)
        out.auth_type = ConnectorAuthOAuth
        out.token = token.access_token
        if token.refresh_token:
            out.refresh_token = token.refresh_token
        if token.expires_in > 0:
            expiry = self.now().astimezone(dt.UTC) + dt.timedelta(seconds=token.expires_in)
            out.expires_at = expiry.strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            out.expires_at = ""
        out.oauth_token_url = token_url
        out.oauth_token_auth_method = auth_method
        out.oauth_client_id = client_id
        if not out.oauth_client_secret:
            out.oauth_client_secret = client_secret
        return out

    async def _commit_refreshed_secret(
        self,
        ctx: Any,
        uid: int,
        connector_id: str,
        token: TokenResponse,
        token_url: str,
        auth_method: str,
        client_id: str,
        client_secret: str,
        fallback: domain_models.KnowledgeConnectorSecret,
    ) -> domain_models.KnowledgeConnectorSecret:
        for attempt in range(2):
            latest = await self._store_get(uid, connector_id)
            if latest is None:
                raise apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND)
            try:
                current = open_secret(uid, latest.id, latest.secret_enc)
            except Exception as exc:
                raise apperr.new(apperr.Kind.UNAVAILABLE, "读取连接器凭据失败") from exc
            if (
                attempt > 0
                and (current.token or "").strip()
                and current.token != token.access_token
                and not self._oauth_token_expired(current)
            ):
                return current
            merged = self._apply_refreshed_token(
                current, token, token_url, auth_method, client_id, client_secret
            )
            try:
                sealed = seal_secret(uid, latest.id, merged)
            except Exception as exc:
                raise apperr.new(apperr.Kind.UNAVAILABLE, "加密 OAuth 凭据失败") from exc
            updated, err = await self._cas_connector_secret(ctx, uid, latest.id, latest.secret_enc, sealed)
            if err is not None:
                raise apperr.new(apperr.Kind.UNAVAILABLE, "保存 OAuth 凭据失败") from err
            if updated:
                self._evict_instance(uid, latest.id)
                return merged
        raise apperr.new(apperr.Kind.CONFLICT, "OAuth 凭证并发更新冲突，请重试")

    def _oauth_token_expired(self, secret: domain_models.KnowledgeConnectorSecret) -> bool:
        if not (secret.token or "").strip():
            return True
        expiry = parse_secret_expiry(secret.expires_at)
        if expiry is None:
            return False
        return not (self.now() + dt.timedelta(seconds=OAUTH_REFRESH_SKEW) < expiry)

    def oauth_presets(self) -> list[OAuthPresetInfo]:
        base = (self.public_base_url or "").rstrip("/")
        redirect = base + "/api/knowledge/oauth/" + ConnectorTypeMCP + "/callback"
        out: list[OAuthPresetInfo] = []
        for preset in builtin_oauth_presets():
            app = env_oauth_app(preset.key)
            scopes = list(preset.scopes) + list(app.scopes)
            out.append(
                OAuthPresetInfo(
                    key=preset.key,
                    name=preset.name,
                    configured=app.client_id != "",
                    redirect_uri=redirect,
                    scopes=clean_list(scopes),
                )
            )
        return out

    def _decorate_oauth(
        self, conn: domain_models.KnowledgeConnector
    ) -> domain_models.KnowledgeConnector:
        mode = self._oauth_mode(conn.config)
        if mode == OAuthModeNone:
            conn.oauth_mode = ""
            return conn
        conn.oauth_mode = mode
        try:
            secret = open_secret(conn.owner_user_id, conn.id, conn.secret_enc)
        except Exception:
            conn.oauth_status = "unauthorized"
            return conn
        conn.oauth_client_secret_configured = bool((secret.oauth_client_secret or "").strip())
        expiry = parse_secret_expiry(secret.expires_at)
        if expiry is not None:
            conn.oauth_expires_at = expiry
        if not (secret.token or "").strip():
            conn.oauth_status = "unauthorized"
        elif self._oauth_token_expired(secret):
            conn.oauth_status = "expired"
        else:
            conn.oauth_status = "authorized"
        return conn

    @staticmethod
    def _oauth_mode(cfg: domain_models.KnowledgeConnectorConfig) -> str:
        from .oauth import oauth_mode

        return oauth_mode(cfg)

    @staticmethod
    def _random_hex(n: int) -> str:
        from .oauth import _read_full

        return _read_full(n).hex()


__all__ = [
    "OAUTH_DISCOVERY_TTL",
    "DiscoveredOAuth",
    "OAuthCallbackCodeConnectorChanged",
    "OAuthCallbackCodeFailed",
    "OAuthCallbackCodeStateInvalid",
    "OAuthCallbackError",
    "OAuthIdentity",
    "OAuthPresetInfo",
    "OAuthServiceMixin",
    "PendingOAuth",
    "oauth_callback_error",
    "oauth_connector_fingerprint",
    "oauth_digest",
    "oauth_fingerprint_matches",
    "oauth_identity_of",
    "redact_oauth_sensitive",
]