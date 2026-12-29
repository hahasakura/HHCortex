"""Knowledge connector contracts, registry and shared helpers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from hhcortex.domain import models as domain_models

CALL_TIMEOUT = 30.0

ERR_CONNECTOR_NOT_FOUND = "知识库连接器不存在或无权访问"
ERR_CONNECTOR_DISABLED = "知识库连接器已停用"


class ConnectorError(Exception):
    """Base error for knowledge connector operations."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


class ConnectorNotFoundError(ConnectorError):
    def __init__(self, message: str = ERR_CONNECTOR_NOT_FOUND) -> None:
        super().__init__(message)


class ConnectorDisabledError(ConnectorError):
    def __init__(self, message: str = ERR_CONNECTOR_DISABLED) -> None:
        super().__init__(message)


@dataclass
class Source:
    id: str = ""
    name: str = ""
    description: str = ""
    status: str = ""
    doc_count: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "name": self.name}
        if self.description:
            out["description"] = self.description
        if self.status:
            out["status"] = self.status
        if self.doc_count:
            out["docCount"] = self.doc_count
        return out


@dataclass
class SourceScope:
    mode: str = ""
    sources: list[str] = field(default_factory=list)

    def allowlist(self) -> list[str]:
        if self.mode.strip() != "allowlist":
            return []
        return clean_list(self.sources)

    def allows(self, source_id: str) -> bool:
        allowed = self.allowlist()
        if not allowed:
            return self.mode.strip() != "allowlist"
        return source_id.strip() in allowed

    def filter_ids(self, requested: list[str]) -> list[str]:
        req = clean_list(requested)
        allowed = self.allowlist()
        if not allowed:
            if self.mode.strip() == "allowlist":
                raise ConnectorError("知识库范围为空")
            return req
        if not req:
            return allowed
        for item in req:
            if item not in allowed:
                raise ConnectorError(f"知识库来源 {go_quote(item)} 不在当前授权范围内")
        return req


@dataclass
class CheckResult:
    ok: bool = False
    error: str = ""
    latency_ms: int = 0
    sources: list[Source] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    connector_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": self.ok}
        if self.error:
            out["error"] = self.error
        out["latencyMs"] = self.latency_ms
        if self.sources:
            out["sources"] = [s.to_wire() for s in self.sources]
        if self.tools:
            out["tools"] = list(self.tools)
        if self.connector_id:
            out["connectorId"] = self.connector_id
        return out


@dataclass
class CallResult:
    status: str = ""
    text: str = ""
    hits: int = 0
    warning: str = ""
    targets: list[str] = field(default_factory=list)
    evidences: list[domain_models.KnowledgeEvidence] = field(default_factory=list)
    citeable: bool = False
    latency_ms: int = 0


@dataclass
class ConnectorSpec:
    id: str = ""
    owner_user_id: int = 0
    name: str = ""
    type: str = ""
    endpoint: str = ""
    config: domain_models.KnowledgeConnectorConfig = field(
        default_factory=domain_models.KnowledgeConnectorConfig
    )
    secret: domain_models.KnowledgeConnectorSecret = field(
        default_factory=domain_models.KnowledgeConnectorSecret
    )
    updated_at: Any = None
    resolve_secret: Callable[..., Any] | None = None


@runtime_checkable
class Connector(Protocol):
    def type(self) -> str: ...

    async def check(self, ctx: Any = None) -> CheckResult: ...

    async def list_sources(self, ctx: Any = None) -> list[Source]: ...

    async def tools(self, ctx: Any = None) -> list[Any]: ...

    async def call_tool(
        self, ctx: Any, tool: str, args: dict[str, Any], scope: SourceScope
    ) -> CallResult: ...


@runtime_checkable
class ConnectorFactory(Protocol):
    def meta(self) -> domain_models.ConnectorTypeMeta: ...

    def validate_and_normalize(
        self,
        endpoint: str,
        cfg: domain_models.KnowledgeConnectorConfig,
        secret: domain_models.KnowledgeConnectorSecret,
        has_existing_secret: bool,
    ) -> tuple[
        str,
        domain_models.KnowledgeConnectorConfig,
        domain_models.KnowledgeConnectorSecret,
    ]: ...

    def new(self, spec: ConnectorSpec) -> Connector: ...


class Registry:
    def __init__(self) -> None:
        self._order: list[str] = []
        self._factories: dict[str, ConnectorFactory] = {}

    def register(self, factory: ConnectorFactory | None) -> None:
        if factory is None:
            return
        meta = factory.meta()
        typ = (meta.type or "").strip().lower()
        if not typ:
            return
        if typ not in self._factories:
            self._order.append(typ)
        self._factories[typ] = factory

    def factory(self, typ: str) -> ConnectorFactory | None:
        key = (typ or "").strip().lower()
        return self._factories.get(key)

    def types(self) -> list[domain_models.ConnectorTypeMeta]:
        out: list[domain_models.ConnectorTypeMeta] = []
        for typ in self._order:
            factory = self._factories.get(typ)
            if factory is not None:
                out.append(factory.meta())
        return out


def default_registry() -> Registry:
    from .connector_feishu import new_feishu_factory
    from .connector_mcp import new_mcp_factory
    from .connector_notion import new_notion_factory
    from .connector_obsidian import new_obsidian_factory
    from .connector_siyuan import new_siyuan_factory
    from .connector_weknora import new_weknora_factory

    r = Registry()
    r.register(new_obsidian_factory())
    r.register(new_notion_factory())
    r.register(new_siyuan_factory())
    r.register(new_feishu_factory())
    r.register(new_weknora_factory())
    r.register(new_mcp_factory())
    return r


def go_quote(value: str) -> str:
    from hhcortex.gofmt import go_quote as _go_quote

    return _go_quote(value)


def first_non_empty(*values: str) -> str:
    for value in values:
        s = (value or "").strip()
        if s:
            return s
    return ""


def clip_text(s: str, n: int) -> str:
    r = list((s or "").strip())
    if n <= 0 or len(r) <= n:
        return "".join(r)
    return "".join(r[:n]) + "…"


def truncate_runes(s: str, max_len: int) -> str:
    r = list(s or "")
    if max_len <= 0 or len(r) <= max_len:
        return s
    return "".join(r[:max_len]) + "…"


def clean_list(inp: list[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for v in inp or []:
        v = (v or "").strip()
        if not v or v in seen:
            continue
        seen.add(v)
        out.append(v)
    return out


def strip_bearer(raw: str) -> str:
    s = (raw or "").strip()
    if len(s) >= 7 and s[:7].lower() == "bearer ":
        return s[7:].strip()
    return s


def normalize_header_map(inp: dict[str, str] | None) -> dict[str, str] | None:
    if not inp:
        return None
    out: dict[str, str] = {}
    for k, v in inp.items():
        k = (k or "").strip()
        v = (v or "").strip()
        if not k or not v:
            continue
        out[k] = v
    return out or None


__all__ = [
    "CALL_TIMEOUT",
    "ERR_CONNECTOR_DISABLED",
    "ERR_CONNECTOR_NOT_FOUND",
    "CallResult",
    "CheckResult",
    "Connector",
    "ConnectorDisabledError",
    "ConnectorError",
    "ConnectorFactory",
    "ConnectorNotFoundError",
    "ConnectorSpec",
    "Registry",
    "Source",
    "SourceScope",
    "clean_list",
    "clip_text",
    "default_registry",
    "first_non_empty",
    "normalize_header_map",
    "strip_bearer",
    "truncate_runes",
]