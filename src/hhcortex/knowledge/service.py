"""Knowledge connector service: CRUD, validation, runtime resolution and probing."""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import os
import secrets
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from hhcortex import apperr
from hhcortex.domain import knowledge as domain_knowledge
from hhcortex.domain import models as domain_models

from .connector import (
    CALL_TIMEOUT,
    ERR_CONNECTOR_DISABLED,
    ERR_CONNECTOR_NOT_FOUND,
    CheckResult,
    Connector,
    ConnectorFactory,
    ConnectorSpec,
    Registry,
    Source,
    default_registry,
    first_non_empty,
    go_quote,
)
from .crypto import open_secret, redact_secrets, seal_secret
from .service_oauth import OAuthServiceMixin
from .usage import UsageCounter


@dataclass
class ConnectorInput:
    id: str = ""
    name: str = ""
    type: str = ""
    endpoint: str = ""
    config: domain_models.KnowledgeConnectorConfig | None = None
    secret: domain_models.KnowledgeConnectorSecret = field(
        default_factory=domain_models.KnowledgeConnectorSecret
    )
    clear_secret: bool = False
    enabled: bool | None = None

    @classmethod
    def from_wire(cls, data: Any) -> ConnectorInput:
        if data is None:
            return cls()
        if isinstance(data, ConnectorInput):
            return data
        if not isinstance(data, dict):
            return cls()
        enabled = data.get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            enabled = bool(enabled)
        cfg = data.get("config")
        secret = data.get("secret")
        return cls(
            id=data.get("id") or "",
            name=data.get("name") or "",
            type=data.get("type") or "",
            endpoint=data.get("endpoint") or "",
            config=domain_models.KnowledgeConnectorConfig.from_wire(cfg) if cfg is not None else None,
            secret=domain_models.KnowledgeConnectorSecret.from_wire(secret) if secret else domain_models.KnowledgeConnectorSecret(),
            clear_secret=bool(data.get("clearSecret", False)),
            enabled=enabled,
        )


@dataclass
class _CachedConnector:
    stamp: str
    instance: Any


class Service(OAuthServiceMixin):
    def __init__(
        self,
        store: Any,
        new_id: Any = None,
        registry: Registry | None = None,
        now: Any = None,
        public_base_url: str | None = None,
    ) -> None:
        self.store = store
        self.registry = registry if registry is not None else default_registry()
        self.new_id = new_id
        self.now = now or (lambda: dt.datetime.now(dt.UTC))
        self.usage = (
            UsageCounter(store)
            if store is not None and hasattr(store, "record_knowledge_usage")
            else None
        )
        self.instances: dict[str, _CachedConnector] = {}
        self.oauth_pending: dict[str, Any] = {}
        self.oauth_cache: dict[str, Any] = {}
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}
        if public_base_url is None:
            public_base_url = os.environ.get("HHCORTEX_PUBLIC_BASE_URL", "")
        self.public_base_url = (public_base_url or "").strip().rstrip("/")

    # -- store helpers -------------------------------------------------
    @staticmethod
    async def _maybe_await(value: Any) -> Any:
        if inspect.isawaitable(value):
            return await value
        return value

    @staticmethod
    def _normalize_get(result: Any) -> domain_models.KnowledgeConnector | None:
        if result is None:
            return None
        if isinstance(result, tuple):
            if len(result) >= 2 and isinstance(result[1], bool):
                return result[0] if result[1] and result[0] is not None else None
            return result[0] if result else None
        return result

    async def _store_list(self, uid: int) -> list[domain_models.KnowledgeConnector]:
        if self.store is None or not hasattr(self.store, "list_knowledge_connectors"):
            return []
        rows = await self._maybe_await(self.store.list_knowledge_connectors(uid))
        return list(rows or [])

    async def _store_get(self, uid: int, connector_id: str) -> domain_models.KnowledgeConnector | None:
        if self.store is None:
            return None
        connector_id = (connector_id or "").strip()
        if not connector_id:
            return None
        if not hasattr(self.store, "get_knowledge_connector"):
            return None
        result = await self._maybe_await(self.store.get_knowledge_connector(uid, connector_id))
        return self._normalize_get(result)

    async def _store_put(self, conn: domain_models.KnowledgeConnector) -> None:
        if self.store is None or not hasattr(self.store, "put_knowledge_connector"):
            raise RuntimeError("store does not support put_knowledge_connector")
        await self._maybe_await(self.store.put_knowledge_connector(conn))

    async def _store_delete(self, uid: int, connector_id: str) -> bool:
        if self.store is None or not hasattr(self.store, "delete_knowledge_connector"):
            return False
        result = await self._maybe_await(self.store.delete_knowledge_connector(uid, connector_id))
        if isinstance(result, tuple):
            return bool(result[0])
        return bool(result)

    # -- lock helpers --------------------------------------------------
    async def _lock_acquire(self, key: str) -> tuple[asyncio.Lock, dict[str, int]]:
        entry = self._locks.get(key)
        if entry is None:
            entry = (asyncio.Lock(), 0)
        lock, refs = entry
        self._locks[key] = (lock, refs + 1)
        await lock.acquire()
        return lock, {"refs": refs + 1}

    async def _lock_release(self, key: str, lock: asyncio.Lock) -> None:
        entry = self._locks.get(key)
        if entry is not None and entry[0] is lock:
            lock, refs = entry
            refs -= 1
            if refs <= 0:
                self._locks.pop(key, None)
            else:
                self._locks[key] = (lock, refs)
        if lock.locked():
            lock.release()

    def _evict_instance(self, uid: int, connector_id: str) -> None:
        self.instances.pop(self.instance_key(uid, connector_id), None)

    @staticmethod
    def instance_key(uid: int, connector_id: str) -> str:
        return f"{uid}:{(connector_id or '').strip()}"

    @staticmethod
    def _now() -> dt.datetime:
        return dt.datetime.now(dt.UTC)

    def usage_counter(self) -> UsageCounter | None:
        return self.usage

    async def usage_summary(
        self, owner_user_id: int, connector_id: str, doc_limit: int
    ) -> domain_models.KnowledgeUsageSummary:
        if self.usage is None:
            return domain_models.KnowledgeUsageSummary(connectors=[], documents=[])
        connectors = await self.list_connectors(owner_user_id)
        return await self.usage.summary(connectors, owner_user_id, connector_id, doc_limit)

    async def usage_events(
        self, owner_user_id: int, filter_: domain_models.KnowledgeUsageEventFilter
    ) -> domain_models.KnowledgeUsageEventPage:
        if self.usage is None:
            return domain_models.KnowledgeUsageEventPage(items=[])
        connectors = await self.list_connectors(owner_user_id)
        return await self.usage.events(connectors, owner_user_id, filter_)

    async def mark_usage_cited(
        self, ctx: Any, owner_user_id: int, reads: list[domain_models.KnowledgeRead]
    ) -> None:
        if self.usage is None:
            return None
        return await self.usage.mark_cited(ctx, owner_user_id, reads)

    async def reset_usage(self, owner_user_id: int, connector_id: str) -> None:
        if self.usage is None:
            return None
        return await self.usage.reset(owner_user_id, connector_id)

    def connector_types(self) -> list[domain_models.ConnectorTypeMeta]:
        return self.registry.types()

    async def list_connectors(self, owner_user_id: int) -> list[domain_models.KnowledgeConnector]:
        rows = await self._store_list(owner_user_id)
        return [domain_knowledge.public_knowledge_connector(self._decorate_oauth(r)) for r in rows]

    async def get_connector(
        self, owner_user_id: int, connector_id: str
    ) -> domain_models.KnowledgeConnector | None:
        conn = await self._store_get(owner_user_id, connector_id)
        if conn is None:
            return None
        return domain_knowledge.public_knowledge_connector(self._decorate_oauth(conn))

    async def create_connector(
        self, ctx: Any, owner_user_id: int, connector_input: ConnectorInput | dict
    ) -> domain_models.KnowledgeConnector:
        input_ = ConnectorInput.from_wire(connector_input)
        typ = (input_.type or "").strip().lower()
        factory = self.registry.factory(typ)
        if factory is None:
            raise apperr.new(apperr.Kind.INVALID, f"不支持的知识库连接器类型 {go_quote(input_.type)}")
        name = (input_.name or "").strip()
        if not name:
            raise apperr.new(apperr.Kind.INVALID, "连接器名称不能为空")
        raw_cfg = input_.config or domain_models.KnowledgeConnectorConfig()
        endpoint, cfg, secret = await self._validate_and_normalize(
            factory, input_.endpoint, raw_cfg, input_.secret, False
        )
        connector_id = (input_.id or "").strip()
        if not connector_id:
            connector_id = self._generate_id(typ)
        if await self._store_get(owner_user_id, connector_id) is not None:
            raise apperr.new(apperr.Kind.INVALID, f"连接器标识 {go_quote(connector_id)} 已存在")
        try:
            sealed = seal_secret(owner_user_id, connector_id, secret)
        except Exception as exc:
            raise _as_app_error(exc) from exc
        enabled = True if input_.enabled is None else bool(input_.enabled)
        now = self._utc_now()
        conn = domain_models.KnowledgeConnector(
            id=connector_id,
            owner_user_id=owner_user_id,
            name=name,
            type=factory.meta().type,
            endpoint=endpoint,
            config=cfg,
            secret_enc=sealed,
            secret_configured=sealed != "",
            enabled=enabled,
            created_at=now,
            updated_at=now,
        )
        try:
            await self._store_put(conn)
        except Exception as exc:
            raise apperr.new(apperr.Kind.INVALID, str(exc)) from exc
        saved = await self._store_get(owner_user_id, connector_id)
        if saved is None:
            return domain_knowledge.public_knowledge_connector(conn)
        return domain_knowledge.public_knowledge_connector(saved)

    async def update_connector(
        self, ctx: Any, owner_user_id: int, connector_id: str, connector_input: ConnectorInput | dict
    ) -> domain_models.KnowledgeConnector:
        input_ = ConnectorInput.from_wire(connector_input)
        existing = await self._store_get(owner_user_id, connector_id)
        if existing is None:
            raise apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND)
        lock_key = self.instance_key(owner_user_id, existing.id)
        async with self._connector_lock(lock_key):
            latest = await self._store_get(owner_user_id, existing.id)
            if latest is None:
                raise apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND)
            existing = latest
            typ = (first_non_empty(input_.type, existing.type)).strip().lower()
            factory = self.registry.factory(typ)
            if factory is None:
                raise apperr.new(apperr.Kind.INVALID, f"不支持的知识库连接器类型 {go_quote(typ)}")
            name = (first_non_empty(input_.name, existing.name)).strip()
            if not name:
                raise apperr.new(apperr.Kind.INVALID, "连接器名称不能为空")
            endpoint_in = (input_.endpoint or "").strip() or existing.endpoint
            raw_cfg = input_.config if input_.config is not None else existing.config
            keep_existing_secret = (
                not input_.clear_secret
                and not domain_knowledge.has_credential(input_.secret)
                and (existing.secret_enc or "").strip() != ""
            )
            endpoint, cfg, secret = await self._validate_and_normalize(
                factory, endpoint_in, raw_cfg, input_.secret, keep_existing_secret
            )
            if (
                keep_existing_secret
                and (existing.endpoint or "").strip() != ""
                and not same_connector_endpoint(existing.endpoint, endpoint)
            ):
                raise apperr.new(
                    apperr.Kind.INVALID, "修改连接器地址时必须重新填写凭据或清空旧凭据"
                )
            if domain_knowledge.has_credential(input_.secret):
                try:
                    sealed = seal_secret(owner_user_id, existing.id, secret)
                except Exception as exc:
                    raise _as_app_error(exc) from exc
            elif keep_existing_secret:
                sealed = existing.secret_enc
            else:
                sealed = ""
            enabled = existing.enabled if input_.enabled is None else bool(input_.enabled)
            updated = domain_models.KnowledgeConnector(
                id=existing.id,
                owner_user_id=owner_user_id,
                name=name,
                type=factory.meta().type,
                endpoint=endpoint,
                config=cfg,
                secret_enc=sealed,
                secret_configured=sealed != "",
                enabled=enabled,
                created_at=existing.created_at,
            )
            try:
                await self._store_put(updated)
            except Exception as exc:
                raise _as_app_error(exc) from exc
            self._evict_instance(owner_user_id, existing.id)
            self._clear_oauth_discovery(owner_user_id, existing.id)
            saved = await self._store_get(owner_user_id, existing.id)
            if saved is None:
                return domain_knowledge.public_knowledge_connector(updated)
            return domain_knowledge.public_knowledge_connector(saved)

    async def delete_connector(self, owner_user_id: int, connector_id: str) -> None:
        connector_id = (connector_id or "").strip()
        lock_key = self.instance_key(owner_user_id, connector_id)
        async with self._connector_lock(lock_key):
            try:
                deleted = await self._store_delete(owner_user_id, connector_id)
            except Exception as exc:
                raise _as_app_error(exc) from exc
            if not deleted:
                raise apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND)
            self._evict_instance(owner_user_id, connector_id)
            self._clear_oauth_state(owner_user_id, connector_id)

    async def check_connector(
        self, ctx: Any, owner_user_id: int, connector_id: str, override: ConnectorInput | dict | None
    ) -> CheckResult:
        connector_id = (connector_id or "").strip()
        override_input = ConnectorInput.from_wire(override) if override is not None else None
        spec: ConnectorSpec
        factory: ConnectorFactory
        if connector_id != "":
            saved = await self._store_get(owner_user_id, connector_id)
            if saved is None:
                return CheckResult(connector_id=connector_id, ok=False, error=ERR_CONNECTOR_NOT_FOUND)
            typ = saved.type
            endpoint = saved.endpoint
            cfg = saved.config
            secret = domain_models.KnowledgeConnectorSecret()
            has_saved_secret = (saved.secret_enc or "").strip() != ""
            if has_saved_secret:
                try:
                    secret = open_secret(owner_user_id, saved.id, saved.secret_enc)
                except Exception as exc:
                    return CheckResult(connector_id=connector_id, ok=False, error=str(exc))
            use_saved_secret = has_saved_secret
            if override_input is not None:
                if (override_input.type or "").strip():
                    typ = override_input.type
                if (override_input.endpoint or "").strip():
                    endpoint = override_input.endpoint
                if override_input.config is not None:
                    cfg = override_input.config
                if override_input.clear_secret:
                    secret = domain_models.KnowledgeConnectorSecret()
                    use_saved_secret = False
                elif domain_knowledge.has_credential(override_input.secret):
                    secret = override_input.secret
                    use_saved_secret = False
            f = self.registry.factory(typ)
            if f is None:
                return CheckResult(
                    connector_id=connector_id,
                    ok=False,
                    error=f"不支持的知识库连接器类型 {go_quote(typ)}",
                )
            factory = f
            try:
                norm_endpoint, norm_cfg, norm_secret = await self._validate_and_normalize(
                    factory, endpoint, cfg, secret, has_saved_secret and use_saved_secret
                )
            except Exception as exc:
                return CheckResult(connector_id=connector_id, ok=False, error=str(exc))
            if (
                use_saved_secret
                and (saved.endpoint or "").strip() != ""
                and not same_connector_endpoint(saved.endpoint, norm_endpoint)
            ):
                return CheckResult(
                    connector_id=connector_id,
                    ok=False,
                    error="修改连接器地址进行测试时必须重新填写凭据",
                )
            if use_saved_secret:
                norm_secret = secret
            spec = ConnectorSpec(
                id=saved.id,
                owner_user_id=owner_user_id,
                name=saved.name,
                type=factory.meta().type,
                endpoint=norm_endpoint,
                config=norm_cfg,
                secret=norm_secret,
                updated_at=saved.updated_at,
            )
            if use_saved_secret:
                spec.resolve_secret = (
                    lambda c, force_refresh=False, failed_token="": self.ensure_valid_secret(
                        c, owner_user_id, saved.id, force_refresh, failed_token
                    )
                )
        else:
            if override_input is None:
                return CheckResult(ok=False, error="请提供连接器配置参数")
            f = self.registry.factory(override_input.type)
            if f is None:
                return CheckResult(
                    ok=False,
                    error=f"不支持的知识库连接器类型 {go_quote(override_input.type)}",
                )
            factory = f
            raw_cfg = override_input.config or domain_models.KnowledgeConnectorConfig()
            try:
                norm_endpoint, norm_cfg, norm_secret = await self._validate_and_normalize(
                    factory, override_input.endpoint, raw_cfg, override_input.secret, False
                )
            except Exception as exc:
                return CheckResult(ok=False, error=str(exc))
            spec = ConnectorSpec(
                id="probe",
                owner_user_id=owner_user_id,
                name=override_input.name,
                type=factory.meta().type,
                endpoint=norm_endpoint,
                config=norm_cfg,
                secret=norm_secret,
            )
        try:
            conn = await self._maybe_await(factory.new(spec))
        except Exception as exc:
            return CheckResult(
                connector_id=spec.id, ok=False, error=redact_secrets(str(exc), spec.secret)
            )
        res = await self._maybe_await(conn.check(ctx))
        res.connector_id = connector_id
        return res

    async def list_connector_sources(
        self, ctx: Any, owner_user_id: int, connector_id: str
    ) -> list[Source]:
        _saved, conn = await self._resolve_connector(owner_user_id, connector_id, False)
        try:
            if ctx is not None and hasattr(ctx, "timeout"):
                return await conn.list_sources(ctx)
            return await asyncio.wait_for(conn.list_sources(ctx), timeout=CALL_TIMEOUT)
        except TimeoutError as exc:
            raise apperr.new(apperr.Kind.UPSTREAM, "连接器请求超时") from exc

    async def resolve_enabled_connector(
        self, owner_user_id: int, connector_id: str
    ) -> tuple[domain_models.KnowledgeConnector, Connector]:
        return await self._resolve_connector(owner_user_id, connector_id, True)

    async def _resolve_connector(
        self, owner_user_id: int, connector_id: str, require_enabled: bool
    ) -> tuple[domain_models.KnowledgeConnector, Any]:
        saved = await self._store_get(owner_user_id, connector_id)
        if saved is None:
            raise apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND)
        if require_enabled and not saved.enabled:
            raise apperr.new(apperr.Kind.FORBIDDEN, ERR_CONNECTOR_DISABLED)
        cache_key = self.instance_key(owner_user_id, saved.id)
        stamp = f"{self._stamp(saved.updated_at)}|{saved.type}|{saved.endpoint}|{saved.secret_enc}"
        cached = self.instances.get(cache_key)
        if cached is not None and cached.stamp == stamp:
            return domain_knowledge.public_knowledge_connector(self._decorate_oauth(saved)), cached.instance
        factory = self.registry.factory(saved.type)
        if factory is None:
            raise apperr.new(
                apperr.Kind.UNAVAILABLE, f"不支持的知识库连接器类型 {go_quote(saved.type)}"
            )
        try:
            secret = open_secret(owner_user_id, saved.id, saved.secret_enc)
        except Exception as exc:
            raise apperr.new(apperr.Kind.UNAVAILABLE, str(exc)) from exc
        spec = ConnectorSpec(
            id=saved.id,
            owner_user_id=owner_user_id,
            name=saved.name,
            type=saved.type,
            endpoint=saved.endpoint,
            config=saved.config,
            secret=secret,
            updated_at=saved.updated_at,
        )
        spec.resolve_secret = (
            lambda c, force_refresh=False, failed_token="": self.ensure_valid_secret(
                c, owner_user_id, saved.id, force_refresh, failed_token
            )
        )
        instance = await self._maybe_await(factory.new(spec))
        if len(self.instances) >= 256:
            self.instances = {}
        self.instances[cache_key] = _CachedConnector(stamp=stamp, instance=instance)
        return domain_knowledge.public_knowledge_connector(self._decorate_oauth(saved)), instance

    async def _validate_and_normalize(
        self,
        factory: ConnectorFactory,
        endpoint: str,
        cfg: domain_models.KnowledgeConnectorConfig,
        secret: domain_models.KnowledgeConnectorSecret,
        has_existing_secret: bool,
    ) -> tuple[str, domain_models.KnowledgeConnectorConfig, domain_models.KnowledgeConnectorSecret]:
        res = factory.validate_and_normalize(endpoint, cfg, secret, has_existing_secret)
        if inspect.isawaitable(res):
            res = await res
        return res

    def _generate_id(self, typ: str) -> str:
        prefix = typ if typ else "kc"
        if self.new_id is not None:
            raw = self.new_id()
            if inspect.isawaitable(raw):
                raw = asyncio.get_event_loop().run_until_complete(raw)
            raw = (raw or "").strip()
            if raw:
                return prefix + "-" + raw
        return prefix + "-" + secrets.token_bytes(6).hex()

    def _utc_now(self) -> dt.datetime:
        now = self.now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=dt.UTC)
        return now.astimezone(dt.UTC)

    @staticmethod
    def _stamp(updated_at: Any) -> int:
        if updated_at is None:
            return 0
        if isinstance(updated_at, dt.datetime):
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=dt.UTC)
            return int(updated_at.timestamp() * 1_000_000_000)
        return int(updated_at)


def _as_app_error(exc: BaseException) -> apperr.AppError:
    if isinstance(exc, apperr.AppError):
        return exc
    return apperr.new(apperr.Kind.UNAVAILABLE, str(exc))


def same_connector_endpoint(a: str, b: str) -> bool:
    a, b = (a or "").strip(), (b or "").strip()
    if a == b:
        return True
    try:
        ua = urlsplit(a)
        ub = urlsplit(b)
    except ValueError:
        return False
    if not ua.scheme or not ub.scheme or not ua.netloc or not ub.netloc:
        return False

    def host_port(u: Any) -> str:
        return u.netloc.lower()

    return (
        ua.scheme.lower() == ub.scheme.lower()
        and host_port(ua) == host_port(ub)
        and ua.path == ub.path
        and ua.query == ub.query
        and (a.endswith("?") == b.endswith("?"))
    )


__all__ = [
    "ConnectorInput",
    "Service",
    "same_connector_endpoint",
]