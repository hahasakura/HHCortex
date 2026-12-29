"""Legacy platform-wide knowledge settings and review queue service.

The legacy service is kept only for backward compatibility with the old
``/api/knowledge/{settings,check,sources,search,document,candidates,submissions}``
routes. New features use the connector ``Service`` instead.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import posixpath
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from hhcortex import apperr
from hhcortex.domain import models as domain_models
from hhcortex.domain.constants import (
    KnowledgeSubmissionPending,
    KnowledgeSubmissionPublished,
    KnowledgeSubmissionRejected,
)
from hhcortex.domain.knowledge_legacy import (
    knowledge_settings_ready,
    knowledge_sources_for_project,
)
from hhcortex.domain.run import run_is_personal_workspace
from hhcortex.mcpclient import new_client

from .connector import (
    CALL_TIMEOUT,
    clean_list,
    clip_text,
    first_non_empty,
    go_quote,
)
from .connector_common import validate_connector_endpoint_ip

LEGACY_TOOL_WRITE = "kb_write_document"
legacy_tool_write = LEGACY_TOOL_WRITE

ERR_LEGACY_NOT_CONFIGURED = (
    "知识库未接入：请在「知识库 → 接入配置」填写地址和 Token 并启用"
)
ErrLegacyNotConfigured = ERR_LEGACY_NOT_CONFIGURED

TOOL_SEARCH = "kb_search"
TOOL_FETCH = "kb_fetch"
TOOL_LIST_SOURCES = "kb_list_sources"
TOOL_GET_SOURCE = "kb_get_source"


class LegacyNotConfiguredError(Exception):
    """Raised when the legacy platform-wide KB is not enabled or configured."""

    def __init__(self, message: str = ERR_LEGACY_NOT_CONFIGURED) -> None:
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


def _get(obj: Any, key: str, default: Any = "") -> Any:
    if isinstance(obj, dict):
        value = obj.get(key, default)
    else:
        value = getattr(obj, key, default)
    return default if value is None else value


def _get_str(obj: Any, key: str, default: str = "") -> str:
    value = _get(obj, key, default)
    return "" if value is None else str(value)


def _get_bool(obj: Any, key: str, default: bool = False) -> bool:
    value = _get(obj, key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _get_int(obj: Any, key: str, default: int = 0) -> int:
    value = _get(obj, key, default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _get_float(obj: Any, key: str, default: float = 0.0) -> float:
    value = _get(obj, key, default)
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _get_str_list(obj: Any, key: str) -> list[str]:
    value = _get(obj, key, None)
    if not isinstance(value, (list, tuple)):
        return []
    return ["" if item is None else str(item) for item in value]


def _get_str_list_map(obj: Any, key: str) -> dict[str, list[str]] | None:
    value = _get(obj, key, None)
    if value is None:
        return None
    if not isinstance(value, dict):
        return None
    out: dict[str, list[str]] = {}
    for k, v in value.items():
        items: list[str] = []
        if isinstance(v, (list, tuple)):
            items = ["" if item is None else str(item) for item in v]
        out[str(k)] = items
    return out


@dataclass
class LegacySource:
    id: str = ""
    name: str = ""
    status: str = ""
    index_status: str = ""
    doc_count: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "status": self.status,
        }
        if self.index_status != "":
            out["index_status"] = self.index_status
        out["doc_count"] = self.doc_count
        return out

    @classmethod
    def from_wire(cls, data: Any) -> LegacySource:
        if not isinstance(data, dict):
            return cls()
        return cls(
            id=_get_str(data, "id"),
            name=_get_str(data, "name"),
            status=_get_str(data, "status"),
            index_status=_get_str(data, "index_status"),
            doc_count=_get_int(data, "doc_count"),
        )


@dataclass
class LegacySourceView:
    id: str = ""
    name: str = ""
    status: str = ""
    index_status: str = ""
    doc_count: int = 0
    allowed: bool = False

    @classmethod
    def from_source(cls, src: LegacySource, allowed: bool) -> LegacySourceView:
        return cls(
            id=src.id,
            name=src.name,
            status=src.status,
            index_status=src.index_status,
            doc_count=src.doc_count,
            allowed=allowed,
        )

    def to_wire(self) -> dict[str, Any]:
        out = LegacySource(
            id=self.id,
            name=self.name,
            status=self.status,
            index_status=self.index_status,
            doc_count=self.doc_count,
        ).to_wire()
        out["allowed"] = self.allowed
        return out


@dataclass
class LegacySearchHit:
    source: str = ""
    commit: str = ""
    path: str = ""
    title: str = ""
    heading: str = ""
    start_line: int = 0
    end_line: int = 0
    snippet: str = ""
    score: float = 0.0
    citation: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source": self.source,
            "commit": self.commit,
            "path": self.path,
        }
        if self.title != "":
            out["title"] = self.title
        if self.heading != "":
            out["heading"] = self.heading
        out["start_line"] = self.start_line
        out["end_line"] = self.end_line
        out["snippet"] = self.snippet
        out["score"] = self.score
        out["citation"] = self.citation
        return out

    @classmethod
    def from_wire(cls, data: Any) -> LegacySearchHit:
        if not isinstance(data, dict):
            return cls()
        return cls(
            source=_get_str(data, "source"),
            commit=_get_str(data, "commit"),
            path=_get_str(data, "path"),
            title=_get_str(data, "title"),
            heading=_get_str(data, "heading"),
            start_line=_get_int(data, "start_line"),
            end_line=_get_int(data, "end_line"),
            snippet=_get_str(data, "snippet"),
            score=_get_float(data, "score"),
            citation=_get_str(data, "citation"),
        )


@dataclass
class LegacySearchResult:
    query: str = ""
    mode: str = ""
    degraded: bool = False
    degrade_reason: str = ""
    results: list[LegacySearchHit] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "query": self.query,
            "mode": self.mode,
            "degraded": self.degraded,
        }
        if self.degrade_reason != "":
            out["degrade_reason"] = self.degrade_reason
        out["results"] = [item.to_wire() for item in (self.results or [])]
        return out

    @classmethod
    def from_wire(cls, data: Any) -> LegacySearchResult:
        if not isinstance(data, dict):
            return cls()
        raw_results = data.get("results")
        results: list[LegacySearchHit] = []
        if isinstance(raw_results, list):
            results = [LegacySearchHit.from_wire(item) for item in raw_results]
        return cls(
            query=_get_str(data, "query"),
            mode=_get_str(data, "mode"),
            degraded=_get_bool(data, "degraded"),
            degrade_reason=_get_str(data, "degrade_reason"),
            results=results,
        )


@dataclass
class LegacySearchOutput:
    result: LegacySearchResult = field(default_factory=LegacySearchResult)
    sources: list[str] = field(default_factory=list)
    latency_ms: int = 0

    def to_wire(self) -> dict[str, Any]:
        return {
            "result": self.result.to_wire(),
            "sources": list(self.sources or []),
            "latencyMs": self.latency_ms,
        }


@dataclass
class LegacyLine:
    number: int = 0
    text: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {"number": self.number, "text": self.text}

    @classmethod
    def from_wire(cls, data: Any) -> LegacyLine:
        if not isinstance(data, dict):
            return cls()
        return cls(number=_get_int(data, "number"), text=_get_str(data, "text"))


@dataclass
class LegacyDocument:
    source: str = ""
    commit: str = ""
    path: str = ""
    start_line: int = 0
    end_line: int = 0
    line_count: int = 0
    lines: list[LegacyLine] = field(default_factory=list)
    citation: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "commit": self.commit,
            "path": self.path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "line_count": self.line_count,
            "lines": [item.to_wire() for item in (self.lines or [])],
            "citation": self.citation,
        }

    @classmethod
    def from_wire(cls, data: Any) -> LegacyDocument:
        if not isinstance(data, dict):
            return cls()
        raw_lines = data.get("lines")
        lines: list[LegacyLine] = []
        if isinstance(raw_lines, list):
            lines = [LegacyLine.from_wire(item) for item in raw_lines]
        return cls(
            source=_get_str(data, "source"),
            commit=_get_str(data, "commit"),
            path=_get_str(data, "path"),
            start_line=_get_int(data, "start_line"),
            end_line=_get_int(data, "end_line"),
            line_count=_get_int(data, "line_count"),
            lines=lines,
            citation=_get_str(data, "citation"),
        )


@dataclass
class LegacyWriteResult:
    source: str = ""
    path: str = ""
    commit: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {"source": self.source, "path": self.path, "commit": self.commit}

    @classmethod
    def from_wire(cls, data: Any) -> LegacyWriteResult:
        if not isinstance(data, dict):
            return cls()
        return cls(
            source=_get_str(data, "source"),
            path=_get_str(data, "path"),
            commit=_get_str(data, "commit"),
        )


@dataclass
class LegacyCheckResult:
    ok: bool = False
    error: str = ""
    latency_ms: int = 0
    sources: list[LegacySource] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": self.ok}
        if self.error != "":
            out["error"] = self.error
        out["latencyMs"] = self.latency_ms
        out["sources"] = [item.to_wire() for item in (self.sources or [])]
        if self.tools:
            out["tools"] = list(self.tools)
        return out


@dataclass
class LegacySettingsInput:
    enabled: bool = False
    url: str = ""
    token: str = ""
    clear_token: bool = False
    write_enabled: bool = False
    default_sources: list[str] = field(default_factory=list)
    project_sources: dict[str, list[str]] = field(default_factory=dict)

    @classmethod
    def from_wire(cls, data: Any) -> LegacySettingsInput:
        if not isinstance(data, dict):
            return cls()
        return cls(
            enabled=_get_bool(data, "enabled"),
            url=_get_str(data, "url"),
            token=_get_str(data, "token"),
            clear_token=_get_bool(data, "clearToken"),
            write_enabled=_get_bool(data, "writeEnabled"),
            default_sources=_get_str_list(data, "defaultSources"),
            project_sources=_get_str_list_map(data, "projectSources") or {},
        )


@dataclass
class LegacySubmissionInput:
    run_id: str = ""
    artifact_id: str = ""
    project_id: str = ""
    title: str = ""
    source: str = ""
    path: str = ""
    content: str = ""

    @classmethod
    def from_wire(cls, data: Any) -> LegacySubmissionInput:
        if not isinstance(data, dict):
            return cls()
        return cls(
            run_id=_get_str(data, "runId"),
            artifact_id=_get_str(data, "artifactId"),
            project_id=_get_str(data, "projectId"),
            title=_get_str(data, "title"),
            source=_get_str(data, "source"),
            path=_get_str(data, "path"),
            content=_get_str(data, "content"),
        )


@dataclass
class LegacySubmissionEdit:
    title: str = ""
    source: str = ""
    path: str = ""
    content: str = ""
    review_note: str = ""

    @classmethod
    def from_wire(cls, data: Any) -> LegacySubmissionEdit:
        if not isinstance(data, dict):
            return cls()
        return cls(
            title=_get_str(data, "title"),
            source=_get_str(data, "source"),
            path=_get_str(data, "path"),
            content=_get_str(data, "content"),
            review_note=_get_str(data, "reviewNote"),
        )


class LegacyService:
    """Backward-compatible platform KB settings, retrieval and review queue.

    All store/network methods are asynchronous because the Python repository
    layer is asynchronous; pure path/front-matter helpers remain synchronous.
    """

    def __init__(self, store: Any, new_id: Any = None) -> None:
        self.store = store
        self.dial = new_legacy_client
        self.now = lambda: dt.datetime.now(dt.UTC)
        self.new_id = new_id or _default_new_id

    async def settings(self) -> domain_models.KnowledgeSettings:
        return await _maybe_await(self.store.knowledge_settings())

    async def update_settings(
        self, input: Any, actor: str
    ) -> domain_models.KnowledgeSettings:
        current = await _maybe_await(self.store.knowledge_settings())
        raw_url = _get_str(input, "url").strip()
        if raw_url != "":
            try:
                u = urlsplit(raw_url)
            except ValueError as exc:
                raise apperr.new(
                    apperr.Kind.INVALID,
                    "知识库地址必须是 http(s)://host/mcp 形式",
                ) from exc
            if (
                (u.scheme or "") not in ("http", "https")
                or (u.hostname or "") == ""
            ):
                raise apperr.new(
                    apperr.Kind.INVALID,
                    "知识库地址必须是 http(s)://host/mcp 形式",
                )
            validate_connector_endpoint_ip(raw_url, True, "知识库")
        clear_token = _get_bool(input, "clear_token", False)
        if "clear_token" not in _field_names(input):
            clear_token = _get_bool(input, "clearToken", False)
        next_settings = domain_models.KnowledgeSettings(
            enabled=_get_bool(input, "enabled"),
            url=raw_url,
            write_enabled=_get_bool(input, "write_enabled", False)
            or _get_bool(input, "writeEnabled", False),
            token=_resolve_token_values(
                _get_str(input, "token"), clear_token, current.token
            ),
            default_sources=clean_legacy_sources(
                _get_str_list(input, "default_sources")
                if "default_sources" in _field_names(input)
                else _get_str_list(input, "defaultSources")
            ),
            project_sources=clean_legacy_project_sources(
                _get_str_list_map(input, "project_sources")
                if "project_sources" in _field_names(input)
                else _get_str_list_map(input, "projectSources")
            ),
            updated_by=actor,
        )
        if next_settings.enabled and (
            next_settings.url == "" or next_settings.token == ""
        ):
            raise apperr.new(
                apperr.Kind.INVALID, "启用前需要填写知识库地址和 Token"
            )
        await _maybe_await(self.store.put_knowledge_settings(next_settings))
        return await _maybe_await(self.store.knowledge_settings())

    async def check(
        self, ctx: Any = None, override_url: str = "", override_token: str = ""
    ) -> LegacyCheckResult:
        settings = await _maybe_await(self.store.knowledge_settings())
        settings = _copy_settings(settings)
        if (override_url or "").strip() != "":
            settings.url = override_url.strip()
        tok = (override_token or "").strip()
        if tok != "":
            tok = tok.removeprefix("Bearer ")
            settings.token = tok
        try:
            client = self.dial(settings)
            client = await _maybe_await(client)
        except Exception as exc:
            return LegacyCheckResult(error=str(exc))
        started = self.now()
        try:
            sources = await asyncio.wait_for(
                _maybe_await(client.list_sources(ctx)), CALL_TIMEOUT
            )
        except Exception as exc:
            latency = _elapsed_ms(started, self.now())
            return LegacyCheckResult(error=str(exc), latency_ms=latency)
        latency = _elapsed_ms(started, self.now())
        if sources is None:
            sources = []
        tools: list[str] = []
        try:
            listed = await asyncio.wait_for(
                _maybe_await(client.tools(ctx)), CALL_TIMEOUT
            )
        except Exception:
            listed = []
        for tool in listed or []:
            name = tool.name if hasattr(tool, "name") else _get_str(tool, "name")
            tools.append(name)
        return LegacyCheckResult(
            ok=True,
            latency_ms=latency,
            sources=list(sources),
            tools=tools,
        )

    async def sources(
        self, ctx: Any, project_id: str
    ) -> list[LegacySourceView]:
        settings = await _maybe_await(self.store.knowledge_settings())
        client = await self._connect(settings)
        try:
            listed = await asyncio.wait_for(
                _maybe_await(client.list_sources(ctx)), CALL_TIMEOUT
            )
        except Exception as exc:
            raise apperr.new(
                apperr.Kind.UPSTREAM, "知识库不可达：" + str(exc)
            ) from exc
        allowed = knowledge_sources_for_project(settings, project_id)
        out: list[LegacySourceView] = []
        for src in listed or []:
            out.append(
                LegacySourceView.from_source(
                    src, legacy_source_allowed(allowed, src.id)
                )
            )
        return out

    async def search(
        self,
        ctx: Any,
        project_id: str,
        query: str,
        sources: list[str] | None = None,
    ) -> LegacySearchOutput:
        query = (query or "").strip()
        if query == "":
            raise apperr.new(
                apperr.Kind.INVALID, "请输入要检索的问题或关键词"
            )
        settings = await _maybe_await(self.store.knowledge_settings())
        try:
            scoped, _scope_err = legacy_scope_sources(
                knowledge_sources_for_project(settings, project_id), sources
            )
        except Exception as exc:
            raise apperr.new(apperr.Kind.INVALID, str(exc)) from exc
        client = await self._connect(settings)
        started = self.now()
        try:
            result = await asyncio.wait_for(
                _maybe_await(client.search(ctx, query, scoped)), CALL_TIMEOUT
            )
        except Exception as exc:
            raise apperr.new(
                apperr.Kind.UPSTREAM, "检索失败：" + str(exc)
            ) from exc
        return LegacySearchOutput(
            result=result,
            sources=scoped,
            latency_ms=_elapsed_ms(started, self.now()),
        )

    async def document(
        self,
        ctx: Any,
        project_id: str,
        source: str,
        doc_path: str,
        start: int,
        end: int,
    ) -> LegacyDocument:
        source, doc_path = (source or "").strip(), (doc_path or "").strip()
        if source == "" or doc_path == "":
            raise apperr.new(apperr.Kind.INVALID, "source 和 path 必填")
        settings = await _maybe_await(self.store.knowledge_settings())
        if not legacy_source_allowed(
            knowledge_sources_for_project(settings, project_id), source
        ):
            raise apperr.new(
                apperr.Kind.FORBIDDEN, "该知识库来源不在当前项目的授权范围"
            )
        client = await self._connect(settings)
        try:
            doc = await asyncio.wait_for(
                _maybe_await(client.fetch(ctx, source, doc_path, start, end)),
                CALL_TIMEOUT,
            )
        except Exception as exc:
            raise apperr.new(
                apperr.Kind.UPSTREAM, "读取原文失败：" + str(exc)
            ) from exc
        return doc

    async def candidates(self, project_id: str) -> list[Any]:
        listed = await _maybe_await(
            self.store.knowledge_artifacts((project_id or "").strip(), 100)
        )
        listed = list(listed or [])
        ids = [item.artifact.id for item in listed]
        queued = await _maybe_await(
            self.store.knowledge_submission_ids_by_artifact(ids)
        )
        for item in listed:
            item.submission_id = (queued or {}).get(item.artifact.id, "")
        return listed

    async def submissions(self, project_id: str, status: str) -> list[Any]:
        return await _maybe_await(
            self.store.knowledge_submissions(project_id, status, 200)
        )

    async def submission(self, submission_id: str) -> Any:
        item, ok = await _maybe_await(
            self.store.knowledge_submission(submission_id)
        )
        if not ok:
            raise apperr.new(apperr.Kind.NOT_FOUND, "沉淀条目不存在")
        return item

    async def submit(self, input: Any, actor: str) -> Any:
        item = domain_models.KnowledgeSubmission(
            id="kbs-" + str(self.new_id()),
            project_id=_get_str(input, "project_id", _get_str(input, "projectId")).strip(),
            status=KnowledgeSubmissionPending,
            created_by=actor,
        )
        content = _get_str(input, "content")
        artifact_id = _get_str(input, "artifact_id", _get_str(input, "artifactId"))
        run_id = _get_str(input, "run_id", _get_str(input, "runId"))
        if artifact_id != "":
            run = await _maybe_await(self.store.run_header(run_id))
            if run is not None and run_is_personal_workspace(run):
                raise apperr.new(
                    apperr.Kind.FORBIDDEN,
                    "个人工作区产物不能提交到共享知识库",
                )
            if run is None or run.id == "":
                raise apperr.new(apperr.Kind.NOT_FOUND, "运行产物不存在")
            existing_map = await _maybe_await(
                self.store.knowledge_submission_ids_by_artifact([artifact_id])
            )
            existing = (existing_map or {}).get(artifact_id, "")
            if existing != "":
                raise apperr.new(
                    apperr.Kind.CONFLICT, "该产物已加入沉淀队列"
                ).with_field("id", existing)
            art = await _maybe_await(self.store.artifact(run_id, artifact_id))
            if art is None:
                raise apperr.new(apperr.Kind.NOT_FOUND, "运行产物不存在")
            item.run_id = art.run_id
            item.node_id = art.node_id
            item.artifact_id = art.id
            content = art.content
            item.project_id = run.execution_context.project_id
            item.issue_id = run.execution_context.issue_id
            item.workflow_id = run.workflow_id
        parsed = parse_distilled(content)
        item.content = parsed.body
        item.title = first_non_empty(
            _get_str(input, "title"), parsed.title, "未命名知识"
        )
        item.source = first_non_empty(
            _get_str(input, "source"), parsed.source
        )
        item.path = first_non_empty(_get_str(input, "path"), parsed.path)
        if item.content.strip() == "":
            raise apperr.new(apperr.Kind.INVALID, "沉淀内容不能为空")
        return await self._save(item)

    async def edit(self, submission_id: str, input: Any) -> Any:
        item = await self._mutable(
            submission_id, "已写回知识库的条目不能再编辑"
        )
        item.title = first_non_empty(_get_str(input, "title"), item.title)
        item.source = _get_str(input, "source").strip()
        item.path = _get_str(input, "path").strip()
        if _get_str(input, "content").strip() != "":
            item.content = _get_str(input, "content")
        item.review_note = _get_str(
            input, "review_note", _get_str(input, "reviewNote")
        )
        item.status = KnowledgeSubmissionPending
        item.error = ""
        return await self._save(item)

    async def delete(self, submission_id: str) -> None:
        item = await self._mutable(
            submission_id, "已写回知识库的条目不能删除"
        )
        await _maybe_await(self.store.delete_knowledge_submission(item.id))

    async def reject(
        self, submission_id: str, note: str, actor: str
    ) -> Any:
        item = await self._mutable(
            submission_id, "已写回知识库的条目不能驳回"
        )
        item.status = KnowledgeSubmissionRejected
        item.review_note = (note or "").strip()
        item.reviewed_by = actor
        return await self._save(item)

    async def publish(
        self, ctx: Any, submission_id: str, actor: str
    ) -> Any:
        item = await self._mutable(submission_id, "该条目已写回知识库")
        settings = await _maybe_await(self.store.knowledge_settings())
        if not knowledge_settings_ready(settings):
            raise apperr.new(
                apperr.Kind.UNAVAILABLE, ERR_LEGACY_NOT_CONFIGURED
            )
        if not settings.write_enabled:
            raise apperr.new(
                apperr.Kind.FORBIDDEN,
                "平台未开启知识写回：请管理员在「接入配置」中打开「允许审核后写回」",
            )
        source = (item.source or "").strip()
        if source == "":
            raise apperr.new(apperr.Kind.INVALID, "请先选择写入的知识库来源")
        if not legacy_source_allowed(
            knowledge_sources_for_project(settings, item.project_id), source
        ):
            raise apperr.new(
                apperr.Kind.FORBIDDEN, "该知识库来源不在项目授权范围内"
            )
        doc_path, ok = normalize_doc_path(item.path)
        if not ok:
            raise apperr.new(
                apperr.Kind.INVALID,
                "写入路径必须是仓库内的 .md 相对路径，例如 guides/xxx.md",
            )
        content = item.content
        title = (item.title or "").strip()
        if title != "" and not content.strip().startswith("#"):
            content = "# " + title + "\n\n" + content
        client = self.dial(settings)
        client = await _maybe_await(client)
        try:
            result = await asyncio.wait_for(
                _maybe_await(client.write_document(ctx, source, doc_path, content)),
                2 * CALL_TIMEOUT,
            )
        except Exception as exc:
            item.path = doc_path
            item.reviewed_by = actor
            item.error = str(exc)
            try:
                await _maybe_await(self.store.put_knowledge_submission(item))
            except Exception:
                pass
            raise apperr.new(
                apperr.Kind.UPSTREAM, "写回知识库失败：" + str(exc)
            ) from exc
        item.path = doc_path
        item.reviewed_by = actor
        item.status = KnowledgeSubmissionPublished
        item.commit = result.commit
        item.error = ""
        item.published_at = self.now().astimezone(dt.UTC)
        return await self._save(item)

    async def _mutable(self, submission_id: str, published_message: str) -> Any:
        item = await self.submission(submission_id)
        if item.status == KnowledgeSubmissionPublished:
            raise apperr.new(apperr.Kind.CONFLICT, published_message)
        return item

    async def _save(self, item: Any) -> Any:
        await _maybe_await(self.store.put_knowledge_submission(item))
        try:
            saved, ok = await _maybe_await(
                self.store.knowledge_submission(item.id)
            )
        except Exception:
            return item
        if not ok:
            return domain_models.KnowledgeSubmission()
        return saved

    async def _connect(self, settings: Any) -> Any:
        if not knowledge_settings_ready(settings):
            raise apperr.new(
                apperr.Kind.UNAVAILABLE, ERR_LEGACY_NOT_CONFIGURED
            )
        try:
            client = self.dial(settings)
            client = await _maybe_await(client)
        except Exception as exc:
            raise apperr.new(apperr.Kind.UNAVAILABLE, str(exc)) from exc
        return client


def _field_names(obj: Any) -> set[str]:
    if isinstance(obj, dict):
        return set(obj.keys())
    if hasattr(obj, "__dataclass_fields__"):
        return set(obj.__dataclass_fields__.keys())
    return set(getattr(obj, "__dict__", {}).keys())


def _copy_settings(settings: Any) -> Any:
    return domain_models.KnowledgeSettings(
        enabled=settings.enabled,
        url=settings.url,
        token=settings.token,
        token_configured=settings.token_configured,
        write_enabled=settings.write_enabled,
        default_sources=list(settings.default_sources or []),
        project_sources={
            k: list(v or []) for k, v in (settings.project_sources or {}).items()
        },
        updated_by=settings.updated_by,
        updated_at=settings.updated_at,
    )


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _elapsed_ms(started: dt.datetime, finished: dt.datetime) -> int:
    return int((finished - started).total_seconds() * 1000)


def _default_new_id() -> str:
    import uuid

    return uuid.uuid4().hex


def _resolve_token_values(token_raw: str, clear_token: bool, current: str) -> str:
    token = (token_raw or "").strip()
    if token != "":
        if token.startswith("Bearer "):
            return token[len("Bearer ") :]
        return token
    if not clear_token:
        return current
    return ""


def resolve_legacy_settings_token(input: Any, current: str) -> str:
    token = _get_str(input, "token")
    clear_token = _get_bool(input, "clear_token", False)
    if "clear_token" not in _field_names(input):
        clear_token = _get_bool(input, "clearToken", False)
    return _resolve_token_values(token, clear_token, current)


def clean_legacy_sources(inp: list[str] | None) -> list[str]:
    out, _ = legacy_scope_sources(None, inp)
    return out or []


def clean_legacy_project_sources(
    inp: dict[str, list[str]] | None,
) -> dict[str, list[str]] | None:
    if inp is None:
        return None
    out: dict[str, list[str]] = {}
    for project, items in inp.items():
        key = (project or "").strip()
        if key != "":
            out[key] = clean_legacy_sources(items)
    return out


def legacy_scope_sources(
    allowed: list[str] | None, requested: list[str] | None
) -> tuple[list[str], None]:
    req = clean_list(requested)
    allow = clean_list(allowed)
    if not allow:
        return req, None
    if not req:
        return allow, None
    for source in req:
        if not legacy_source_allowed(allow, source):
            raise ValueError(
                f"知识库来源 {go_quote(source)} 不在当前项目的授权范围"
            )
    return req, None


LegacyScopeSources = legacy_scope_sources


def legacy_source_allowed(allowed: list[str] | None, source: str) -> bool:
    allow = clean_list(allowed)
    if not allow:
        return True
    return (source or "").strip() in allow


LegacySourceAllowed = legacy_source_allowed


def clip_legacy(s: str, n: int) -> str:
    return clip_text(s, n) if n > 0 else (s or "").strip()


@dataclass
class Distilled:
    title: str = ""
    source: str = ""
    path: str = ""
    body: str = ""


_LEGACY_FRONT_MATTER_LINE = re.compile(r"^([A-Za-z_]+)\s*:\s*(.*)$")


def parse_distilled(content: str) -> Distilled:
    text = (content or "").replace("\r\n", "\n")
    out = Distilled(body=text)
    header, body, ok = _split_distilled_front_matter(text)
    if ok:
        out.body = body
        for line in header.split("\n"):
            m = _LEGACY_FRONT_MATTER_LINE.match(line.strip())
            if m is None:
                continue
            value = m.group(2).strip().strip("\"'")
            key = m.group(1).lower()
            if key == "title":
                out.title = value
            elif key == "source":
                out.source = value
            elif key == "path":
                out.path = value
    if out.title == "":
        for line in out.body.split("\n"):
            stripped = line.strip()
            if stripped.startswith("#"):
                out.title = stripped.lstrip("#").strip()
                break
    return out


ParseDistilled = parse_distilled


def _split_distilled_front_matter(text: str) -> tuple[str, str, bool]:
    if not text.startswith("---\n"):
        return "", text, False
    end = text[4:].find("\n---")
    if end < 0:
        return "", text, False
    rest = text[4 + end + 4 :]
    body = rest.removeprefix("\n")
    body = body.lstrip("\n")
    return text[4 : 4 + end], body, True


_LEGACY_UNSAFE_PATH_CHARS = re.compile(r"[^\w._/-]+", re.UNICODE)


def normalize_doc_path(p: str) -> tuple[str, bool]:
    p = (p or "").replace("\\", "/").strip()
    p = _LEGACY_UNSAFE_PATH_CHARS.sub("-", p)
    p = posixpath.normpath("/" + p)
    p = p.lstrip("/")
    if (
        p == ""
        or p == "."
        or p.startswith("../")
        or not p.lower().endswith(".md")
    ):
        return "", False
    return p, True


NormalizeDocPath = normalize_doc_path


# ---------------------------------------------------------------------------
# Legacy MCP client
# ---------------------------------------------------------------------------

_legacy_clients: dict[str, Any] = {}


def reset_legacy_clients_for_test() -> None:
    _legacy_clients.clear()


class LegacyClient:
    """Calls the legacy lightcloud kb MCP using the platform token."""

    def __init__(self, mcp: Any) -> None:
        self.mcp = mcp

    async def tools(self, ctx: Any = None) -> list[Any]:
        return await self.mcp.list_tools_context(CALL_TIMEOUT)

    async def list_sources(self, ctx: Any = None) -> list[LegacySource]:
        data = await self._call_json(TOOL_LIST_SOURCES, None)
        raw_sources = data.get("sources")
        if not isinstance(raw_sources, list):
            return []
        return [LegacySource.from_wire(item) for item in raw_sources]

    async def search(
        self, ctx: Any, query: str, sources: list[str]
    ) -> LegacySearchResult:
        args: dict[str, Any] = {"query": query}
        if sources:
            args["sources"] = list(sources)
        data = await self._call_json(TOOL_SEARCH, args)
        parsed = LegacySearchResult.from_wire(data)
        if parsed.results is None:
            parsed.results = []
        return parsed

    async def fetch(
        self, ctx: Any, source: str, doc_path: str, start: int, end: int
    ) -> LegacyDocument:
        args: dict[str, Any] = {"source": source, "path": doc_path}
        if start > 0:
            args["start_line"] = start
        if end > 0:
            args["end_line"] = end
        data = await self._call_json(TOOL_FETCH, args)
        return LegacyDocument.from_wire(data)

    async def write_document(
        self, ctx: Any, source: str, doc_path: str, content: str
    ) -> LegacyWriteResult:
        data = await self._call_json(
            LEGACY_TOOL_WRITE,
            {"source": source, "path": doc_path, "content": content},
        )
        return LegacyWriteResult.from_wire(data)

    async def _call_json(
        self, tool: str, args: dict[str, Any] | None
    ) -> dict[str, Any]:
        text = await self.mcp.call_tool_context(tool, args or {}, CALL_TIMEOUT)
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError, UnicodeDecodeError) as exc:
            raise ValueError(
                f"知识库 {tool} 返回无法解析：{clip_legacy(text or '', 200)}"
            ) from exc
        if not isinstance(parsed, dict):
            raise ValueError(
                f"知识库 {tool} 返回无法解析：{clip_legacy(text or '', 200)}"
            )
        return parsed


def new_legacy_client(settings: Any) -> LegacyClient:
    raw_url = (settings.url or "").strip()
    token = (settings.token or "").strip()
    if raw_url == "" or token == "":
        raise LegacyNotConfiguredError(ERR_LEGACY_NOT_CONFIGURED)
    validate_connector_endpoint_ip(raw_url, True, "知识库")
    key = raw_url + "\x00" + token
    client = _legacy_clients.get(key)
    if client is None:
        client = new_client(
            raw_url, {"Authorization": "Bearer " + token}
        ).with_timeout(CALL_TIMEOUT)
        _legacy_clients[key] = client
    return LegacyClient(client)


NewLegacyService = LegacyService


__all__ = [
    "ERR_LEGACY_NOT_CONFIGURED",
    "LEGACY_TOOL_WRITE",
    "Distilled",
    "ErrLegacyNotConfigured",
    "LegacyCheckResult",
    "LegacyClient",
    "LegacyDocument",
    "LegacyLine",
    "LegacyNotConfiguredError",
    "LegacyScopeSources",
    "LegacySearchHit",
    "LegacySearchOutput",
    "LegacySearchResult",
    "LegacyService",
    "LegacySettingsInput",
    "LegacySource",
    "LegacySourceAllowed",
    "LegacySourceView",
    "LegacySubmissionEdit",
    "LegacySubmissionInput",
    "LegacyWriteResult",
    "NewLegacyService",
    "NormalizeDocPath",
    "ParseDistilled",
    "clean_legacy_project_sources",
    "clean_legacy_sources",
    "clip_legacy",
    "legacy_scope_sources",
    "legacy_source_allowed",
    "legacy_tool_write",
    "new_legacy_client",
    "normalize_doc_path",
    "parse_distilled",
    "reset_legacy_clients_for_test",
    "resolve_legacy_settings_token",
]