"""Run companion tables: artifacts, blobs, issue assets, evals, SOP detection."""

from __future__ import annotations

import datetime as dt
import hashlib
import io
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from hhcortex.domain import constants, models
from hhcortex.domain import run as run_rules
from hhcortex.domain.schedule_execution import price_schedule_execution_usage

from ._db import json_text, payload_json_text, payload_value, time_ptr, upsert, utc_now
from ._rows import row_bool, row_get, row_int, row_str, row_time
from .errors import WorkspaceInUseError
from .issues import ISSUE_ATTACHMENT_KIND_IMAGE

ARTIFACT_BLOB_CHUNK_BYTES = 4 << 20
MAX_RUN_EVALS_PER_RUN = 10
SOP_DETECTION_ID_PREFIX = "sop-check-"
WORKSPACE_EDIT_TTL = dt.timedelta(minutes=15)
SIDEBAR_RUN_INPUT_CHARS = 300
BATCH_SIZE = 500


def sop_detection_eval_id(run_id: str) -> str:
    """Build an SOP detection evaluation id from ``sop-check-`` and the run digest."""
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    return SOP_DETECTION_ID_PREFIX + digest[:32]


# ---------------------------------------------------------------------------
# Chunked artifact bodies


def _blob_from_row(row: Mapping[str, Any]) -> models.ArtifactBlob:
    return models.ArtifactBlob(
        id=row_str(row, "id"),
        size=row_int(row, "size"),
        sha256=row_str(row, "digest"),
    )


def _blob_source(data: Any) -> Any:
    """Accept bytes for convenience and any file-like object for streaming."""
    if isinstance(data, memoryview):
        return io.BytesIO(data.tobytes())
    if isinstance(data, (bytes, bytearray)):
        return io.BytesIO(bytes(data))
    return data


def _read_blob_chunk(source: Any, size: int) -> bytes:
    """Read up to ``size`` bytes, short only at end of stream.

    Mirrors io.Copy(buf, io.LimitReader(source, artifactBlobChunkBytes)): a
    reader that fails mid-upload raises here, aborting the whole transaction.
    """
    parts: list[bytes] = []
    remaining = size
    while remaining > 0:
        part = source.read(remaining)
        if not part:
            break
        parts.append(part)
        remaining -= len(part)
    return b"".join(parts)


async def save_artifact_blob(
    conn: AsyncConnection, run_id: str, blob_id: str, data: Any
) -> models.ArtifactBlob:
    """Store one immutable artifact body, chunked like ``saveArtifactBlob``."""
    existing = (
        await conn.execute(
            text(
                "SELECT id, size, digest FROM run_artifact_blobs "
                "WHERE run_id = :run AND id = :id"
            ),
            {"run": run_id, "id": blob_id},
        )
    ).mappings().first()
    if existing is not None:
        return _blob_from_row(existing)
    await conn.execute(
        text(
            "INSERT INTO run_artifact_blobs (run_id, id, size, digest) "
            "VALUES (:run, :id, 0, '')"
        ),
        {"run": run_id, "id": blob_id},
    )
    source = _blob_source(data)
    digest = hashlib.sha256()
    size = 0
    sequence = 0
    while True:
        chunk = _read_blob_chunk(source, ARTIFACT_BLOB_CHUNK_BYTES)
        size += len(chunk)
        if size > constants.MaxSOPArtifactBytes:
            raise ValueError("artifact exceeds the file size limit")
        if chunk:
            digest.update(chunk)
            await conn.execute(
                text(
                    "INSERT INTO run_artifact_blob_chunks "
                    "(run_id, blob_id, sequence, data) "
                    "VALUES (:run, :id, :seq, :data)"
                ),
                {
                    "run": run_id,
                    "id": blob_id,
                    "seq": sequence,
                    "data": chunk,
                },
            )
        sequence += 1
        if len(chunk) < ARTIFACT_BLOB_CHUNK_BYTES:
            break
    await conn.execute(
        text(
            "UPDATE run_artifact_blobs SET size = :size, digest = :digest "
            "WHERE run_id = :run AND id = :id"
        ),
        {
            "run": run_id,
            "id": blob_id,
            "size": size,
            "digest": digest.hexdigest(),
        },
    )
    return models.ArtifactBlob(id=blob_id, size=size, sha256=digest.hexdigest())


async def read_artifact_blob(
    conn: AsyncConnection, run_id: str, blob_id: str
) -> tuple[models.ArtifactBlob, bytes]:
    row = (
        await conn.execute(
            text(
                "SELECT id, size, digest FROM run_artifact_blobs "
                "WHERE run_id = :run AND id = :id"
            ),
            {"run": run_id, "id": blob_id},
        )
    ).mappings().first()
    if row is None:
        raise LookupError("artifact blob not found")
    blob = _blob_from_row(row)
    chunks = (
        await conn.execute(
            text(
                "SELECT data FROM run_artifact_blob_chunks "
                "WHERE run_id = :run AND blob_id = :id ORDER BY sequence"
            ),
            {"run": run_id, "id": blob_id},
        )
    ).all()
    body = b"".join(bytes(item[0] or b"") for item in chunks)
    if len(body) != blob.size:
        raise ValueError("invalid artifact chunk size")
    return blob, body


# ---------------------------------------------------------------------------
# Frozen issue attachments


@dataclass
class RunIssueAsset:
    id: str = ""
    legacy_image: bool = False
    name: str = ""
    kind: str = ""
    media_type: str = ""
    data: bytes = b""


# ---------------------------------------------------------------------------
# Sidebar headers


@dataclass
class SidebarRunMeta:
    status: str = ""
    workflow_id: str = ""
    kind: str = ""
    workflow_name: str = ""
    issue_id: str = ""
    issue_number: int = 0
    responsible_user_id: int = 0
    input: str = ""
    created_at: dt.datetime | None = None


@dataclass
class WorkspaceEditRequest:
    run_id: str
    user_id: int


class RunsExtrasMixin:
    """Companion reads/writes of ``RunsRepo`` (see module docstring)."""

    engine: Any

    def _is_mysql(self) -> bool:  # pragma: no cover - overridden by RunsRepo
        return self.engine.dialect.name == "mysql"

    def _lock(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    def _workspace_run_expr(self) -> str:
        from ._db import execution_context_json_text

        return execution_context_json_text(
            "workspaceRunId", is_mysql=self._is_mysql()
        )

    def _parent_run_expr(self) -> str:
        from ._db import execution_context_json_text

        return execution_context_json_text("parentRunId", is_mysql=self._is_mysql())

    # --- conversation workspace -------------------------------------------

    async def _workspace_sop_runs(
        self,
        conn: AsyncConnection,
        run_id: str,
        statuses: Sequence[str] | None,
        *,
        extra: str = "",
        params: Mapping[str, Any] | None = None,
    ) -> list[Mapping[str, Any]]:
        statement = (
            "SELECT id, status, admission_state FROM runs WHERE "
            + self._workspace_run_expr()
            + " = :run"
        )
        query_params: dict[str, Any] = {"run": run_id}
        if statuses:
            names = ", ".join(f":st{index}" for index in range(len(statuses)))
            statement += f" AND status IN ({names})"
            for index, value in enumerate(statuses):
                query_params[f"st{index}"] = value
        if extra:
            statement += " AND " + extra
            query_params.update(params or {})
        return (
            await conn.execute(text(statement), query_params)
        ).mappings().all()

    async def _workspace_sop_run_exists(
        self,
        conn: AsyncConnection,
        run_id: str,
        statuses: Sequence[str] | None = None,
        *,
        holding_checkout: bool | None = None,
        extra: str = "",
        params: Mapping[str, Any] | None = None,
    ) -> bool:
        hold = bool(statuses) if holding_checkout is None else holding_checkout
        if hold:
            parent = (
                "COALESCE(quota_parent_run_id, "
                + self._parent_run_expr()
                + ", '')"
            )
            extra = (
                (extra + " AND " if extra else "")
                + "(status <> :waiting_status OR ("
                + parent
                + " = '' AND (admission_state IS NULL OR admission_state <> :released)))"
            )
            merged = dict(params or {})
            merged["waiting_status"] = "waiting"
            merged["released"] = "released"
            params = merged
        rows = await self._workspace_sop_runs(
            conn,
            run_id,
            statuses,
            extra=("(" + extra + ")") if extra and not hold else extra,
            params=params,
        )
        return bool(rows)

    async def has_workspace_sop_runs(
        self, run_id: str, statuses: Sequence[str] = ()
    ) -> bool:
        """Whether another run relies on this workspace.

        A status-filtered check counts waiting LOOPs that still hold a top-level
        slot. An unfiltered check still protects the workspace from deletion.
        """
        async with self.engine.connect() as conn:
            return await self._workspace_sop_run_exists(
                conn, run_id, list(statuses)
            )

    async def _check_conversation_workspace_for_sop(
        self, conn: AsyncConnection, run: models.Run, new_run: bool
    ) -> None:
        """Lock the checkout owner while admitting a top-level LOOP."""
        from .runs import run_from_row

        run_id = run.execution_context.workspace_run_id
        row = (
            await conn.execute(
                text(
                    "SELECT id, kind, status, execution_context, cancel_requested "
                    f"FROM runs WHERE id = :id{self._lock()}"
                ),
                {"id": run_id},
            )
        ).mappings().first()
        if row is None:
            raise ValueError("对话工作区已删除")
        owner = run_from_row(row)
        if (
            not run_rules.run_is_workspace(owner)
            or owner.execution_context.project_id == ""
            or owner.execution_context.project_id != run.execution_context.project_id
        ):
            raise ValueError("工作区不属于当前项目的对话")
        if new_run and (
            owner.status in ("succeeded", "failed", "cancelled")
            or owner.cancel_requested
        ):
            raise ValueError("对话工作区已结束")
        busy = await self._workspace_sop_run_exists(
            conn,
            run_id,
            ["running", "queued", "waiting"],
            extra="id <> :self_id AND COALESCE(quota_parent_run_id, '') = ''",
            params={"self_id": run.id},
        )
        if busy:
            raise WorkspaceInUseError("对话工作区已有未结束的 LOOP：工作区正在使用或保存，请稍后重试")

    async def _update_conversation_workspace_run(
        self,
        run_id: str,
        mutate: Callable[[Mapping[str, Any]], tuple[dict[str, Any], bool] | None],
    ) -> bool:
        run_id = (run_id or "").strip()
        if not run_id:
            return False
        changed = False
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, kind, execution_context, usage_json FROM runs "
                        f"WHERE id = :id{self._lock()}"
                    ),
                    {"id": run_id},
                )
            ).mappings().first()
            if row is None or row_str(row, "kind") != constants.RunKindWorkspace:
                return False
            result = mutate(row)
            if result is None:
                return False
            values, ok = result
            if not ok:
                return False
            assignments = [f"{name} = :{name}" for name in values]
            assignments.append("revision = revision + 1")
            assignments.append("updated_at = :updated_at")
            changed = True
            await conn.execute(
                text("UPDATE runs SET " + ", ".join(assignments) + " WHERE id = :target_id"),
                {**values, "updated_at": time_ptr(utc_now()), "target_id": run_id},
            )
        return changed

    async def add_conversation_run_usage(
        self, run_id: str, model: str, usage: models.TokenUsage
    ) -> None:
        if _usage_is_zero(usage):
            return
        priced = price_schedule_execution_usage(model, usage)

        def mutate(row: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
            total = models.TokenUsage()
            raw = row_get(row, "usage_json")
            if raw is not None:
                try:
                    total = models.TokenUsage.from_wire(payload_value(raw))
                except (TypeError, ValueError, KeyError):
                    total = models.TokenUsage()
            first = _usage_is_zero(total)
            if first:
                total.cost_pricing_version = priced.cost_pricing_version
            elif total.cost_pricing_version != priced.cost_pricing_version:
                total.cost_pricing_version = ""
            total.input_tokens += priced.input_tokens
            total.output_tokens += priced.output_tokens
            total.cache_read_tokens += priced.cache_read_tokens
            total.cache_write_tokens += priced.cache_write_tokens
            total.reasoning_tokens += priced.reasoning_tokens
            total.total_tokens += priced.total_tokens
            total.cost_usd += priced.cost_usd
            # The total is only as known as its least known turn.
            if first or priced.cost_status == "unknown" or total.cost_status == "":
                total.cost_status = priced.cost_status
            elif priced.cost_status == "estimated" and total.cost_status == "reported":
                total.cost_status = "estimated"
            return {"usage_json": json_text(total)}, True

        await self._update_conversation_workspace_run(run_id, mutate)

    async def link_conversation_run_issue(self, run_id: str, issue_id: str) -> bool:
        issue_id = (issue_id or "").strip()
        if not issue_id:
            return False
        linked = False

        def mutate(row: Mapping[str, Any]) -> tuple[dict[str, Any], bool] | None:
            nonlocal linked
            context = models.TelemetryContext()
            raw = row_get(row, "execution_context")
            if raw is not None:
                try:
                    context = models.TelemetryContext.from_wire(payload_value(raw))
                except (TypeError, ValueError, KeyError):
                    context = models.TelemetryContext()
            current = (context.issue_id or "").strip()
            linked = current == "" or current == issue_id
            if current != "":
                return None
            context.issue_id = issue_id
            return {"execution_context": json_text(context)}, True

        await self._update_conversation_workspace_run(run_id, mutate)
        return linked

    # --- node loading ------------------------------------------------------

    async def load_run_nodes_from(
        self, conn: AsyncConnection, run: models.Run
    ) -> None:
        rows = (
            await conn.execute(
                text(
                    "SELECT node_id, payload FROM run_nodes WHERE run_id = :id"
                ),
                {"id": run.id},
            )
        ).mappings().all()
        run.nodes = {}
        for row in rows:
            try:
                node = models.NodeRun.from_wire(payload_value(row_get(row, "payload")))
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
            run.nodes[row_str(row, "node_id")] = node

    # --- artifact blobs ----------------------------------------------------

    async def save_artifact_blob(
        self, run_id: str, blob_id: str, data: Any
    ) -> models.ArtifactBlob:
        try:
            async with self.engine.begin() as conn:
                return await save_artifact_blob(conn, run_id, blob_id, data)
        except IntegrityError:
            # A retry can race the first upload; the stored file is immutable.
            return await self.artifact_blob(run_id, blob_id)

    async def artifact_blob(self, run_id: str, blob_id: str) -> models.ArtifactBlob:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, size, digest FROM run_artifact_blobs "
                        "WHERE run_id = :run AND id = :id"
                    ),
                    {"run": run_id, "id": blob_id},
                )
            ).mappings().first()
        if row is None:
            raise LookupError("artifact blob not found")
        return _blob_from_row(row)

    async def open_artifact_blob(
        self, conn: AsyncConnection, run_id: str, blob_id: str
    ) -> tuple[models.ArtifactBlob, bytes]:
        return await read_artifact_blob(conn, run_id, blob_id)

    async def open_artifact_content(
        self, run_id: str, artifact_id: str
    ) -> tuple[models.Artifact, bytes]:
        from .runs import artifact_from_row

        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT * FROM run_artifacts WHERE run_id = :run AND id = :id"
                    ),
                    {"run": run_id, "id": artifact_id},
                )
            ).mappings().first()
            if row is None:
                raise LookupError("artifact not found")
            art = artifact_from_row(row, False)
            if art.blob_id:
                blob, body = await read_artifact_blob(conn, run_id, art.blob_id)
                art.size = blob.size
                return art, body
        size = len(row_get(row, "content") or b"")
        art.size = size
        return art, _content_bytes(row_get(row, "content"))

    async def artifact(self, run_id: str, artifact_id: str) -> models.Artifact | None:
        from .runs import artifact_from_row

        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT * FROM run_artifacts WHERE run_id = :run AND id = :id"
                    ),
                    {"run": run_id, "id": artifact_id},
                )
            ).mappings().first()
            if row is None:
                return None
            art = artifact_from_row(row, True)
            if art.blob_id:
                try:
                    blob, body = await read_artifact_blob(conn, run_id, art.blob_id)
                except (LookupError, ValueError):
                    return None
                art.size = blob.size
                art.content = body.decode("utf-8", "replace")
                art.blob_id = ""
        return art

    # --- run artifacts -----------------------------------------------------

    async def _write_run_artifacts(self, conn: AsyncConnection, run: models.Run) -> None:
        from .runs import normalize_artifact_id

        if not run.artifacts:
            return
        rows = (
            await conn.execute(
                text("SELECT id FROM run_artifacts WHERE run_id = :id"),
                {"id": run.id},
            )
        ).all()
        stored = {str(row[0]) for row in rows}
        for art in run.artifacts:
            artifact_id = normalize_artifact_id(
                art.id, run.id, art.node_id, art.attempt, art.name
            )
            if artifact_id in stored:
                continue
            await self._write_run_artifact(conn, run.id, artifact_id, art)
            stored.add(artifact_id)

    async def _write_run_artifact(
        self, conn: AsyncConnection, run_id: str, artifact_id: str, art: models.Artifact
    ) -> None:
        from .runs import clip_utf8_column

        values: dict[str, Any] = {
            "id": artifact_id,
            "run_id": run_id,
            "node_id": clip_utf8_column(art.node_id, 64),
            "attempt": art.attempt,
            "name": clip_utf8_column(art.name, 128),
            "path": clip_utf8_column(art.path, 512),
            "media_type": clip_utf8_column(art.media_type, 128),
            "size_bytes": art.size,
            "sha256": clip_utf8_column(art.sha256, 64),
            "repository_dir": clip_utf8_column(art.repository_dir, 128),
            "content": "",
            "blob_id": clip_utf8_column(art.blob_id, 64),
            "created_at": time_ptr(art.created_at),
        }
        if art.blob_id:
            await upsert(conn, "run_artifacts", values, is_mysql=self._is_mysql())
            return
        body = art.content.encode("utf-8")
        if len(body) <= constants.MaxInlineRunnerArtifactBytes and _is_utf8(art.content):
            values["content"] = art.content
            try:
                await upsert(conn, "run_artifacts", values, is_mysql=self._is_mysql())
                return
            except RuntimeError as err:
                if art.content == "" or not _is_mysql_data_too_long(err, "content"):
                    raise
                # Old MySQL TEXT columns reject inline bodies over 65,535 bytes.
                values["content"] = ""
        blob = await save_artifact_blob(conn, run_id, artifact_id, body)
        values["blob_id"], values["size_bytes"], values["sha256"] = (
            blob.id,
            blob.size,
            blob.sha256,
        )
        await upsert(conn, "run_artifacts", values, is_mysql=self._is_mysql())

    # --- frozen issue attachments -----------------------------------------

    async def _freeze_run_issue_assets(self, conn: AsyncConnection, run: models.Run) -> None:
        if run_rules.run_is_workspace(run) or not run.execution_context.issue_id:
            return
        parent_id = run.execution_context.parent_run_id or ""
        if parent_id:
            await conn.execute(
                text(
                    "INSERT INTO run_issue_assets "
                    "(run_id, id, legacy_image, name, kind, media_type, data, position) "
                    "SELECT :run, id, legacy_image, name, kind, media_type, data, position "
                    "FROM run_issue_assets WHERE run_id = :parent"
                ),
                {"run": run.id, "parent": parent_id},
            )
            return
        issue_id = run.execution_context.issue_id
        if self.issues is not None:
            lock = getattr(self.issues, "lock_issue_attachment_owner", None)
            if lock is not None:
                try:
                    await lock(conn, issue_id)
                except Exception as err:
                    if type(err).__name__ == "IssueNotFoundError":
                        return
                    raise
        await conn.execute(
            text(
                "INSERT INTO run_issue_assets "
                "(run_id, id, legacy_image, name, kind, media_type, data, position) "
                "SELECT :run, id, :legacy, name, :kind, media_type, data, position "
                "FROM issue_images WHERE issue_id = :issue"
            ),
            {
                "run": run.id,
                "legacy": True,
                "kind": ISSUE_ATTACHMENT_KIND_IMAGE,
                "issue": issue_id,
            },
        )
        await conn.execute(
            text(
                "INSERT INTO run_issue_assets "
                "(run_id, id, legacy_image, name, kind, media_type, data, position) "
                "SELECT :run, id, :legacy, name, kind, media_type, data, position "
                "FROM issue_attachments WHERE issue_id = :issue"
            ),
            {"run": run.id, "legacy": False, "issue": issue_id},
        )

    async def run_issue_assets(self, run_id: str) -> list[RunIssueAsset]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, legacy_image, name, kind, media_type, data "
                        "FROM run_issue_assets WHERE run_id = :id "
                        "ORDER BY legacy_image DESC, position, id"
                    ),
                    {"id": run_id},
                )
            ).mappings().all()
        return [_issue_asset_from_row(row) for row in rows]

    async def run_issue_asset(
        self, run_id: str, asset_id: str, legacy_image: bool
    ) -> RunIssueAsset | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, legacy_image, name, kind, media_type, data "
                        "FROM run_issue_assets WHERE run_id = :run AND id = :id "
                        "AND legacy_image = :legacy"
                    ),
                    {"run": run_id, "id": asset_id, "legacy": legacy_image},
                )
            ).mappings().first()
        return None if row is None else _issue_asset_from_row(row)

    # --- run evals ---------------------------------------------------------

    async def put_run_eval(self, record: models.RunEvalRecord) -> None:
        async with self.engine.begin() as conn:
            await self._put_run_eval(conn, record)

    async def _put_run_eval(
        self, conn: AsyncConnection, record: models.RunEvalRecord
    ) -> None:
        if record.id == "" or record.run_id == "":
            raise ValueError("run eval id and runId are required")
        if record.created_at is None:
            record.created_at = utc_now()
        await upsert(
            conn,
            "run_evals",
            {
                "id": record.id,
                "run_id": record.run_id,
                "status": record.status,
                "score": record.score,
                "passed": record.passed,
                "model": record.model,
                "created_by": record.created_by,
                "payload": json_text(record),
                "created_at": time_ptr(record.created_at),
                "finished_at": time_ptr(record.finished_at),
            },
            is_mysql=self._is_mysql(),
        )
        await self._trim_run_evals(conn, record.run_id)

    async def start_run_eval(
        self,
        record: models.RunEvalRecord,
        live: Callable[[models.RunEvalRecord], bool],
        interrupted: str,
    ) -> bool:
        """Store ``record`` unless a live running evaluation already accepts it."""
        async with self.engine.begin() as conn:
            if not await self._take_run_exists(conn, record.run_id):
                raise LookupError("run not found")
            active = await self._active_run_eval(conn, record.run_id)
            if active is not None:
                if live(active):
                    return False
                active.status = constants.RunEvalFailed
                active.error = interrupted
                active.finished_at = utc_now()
                await self._put_run_eval(conn, active)
            await self._put_run_eval(conn, record)
        return True

    async def run_eval(self, eval_id: str) -> models.RunEvalRecord | None:
        async with self.engine.connect() as conn:
            row = await _eval_row(conn, "id = :id", {"id": eval_id})
        return None if row is None else _eval_from_row(row)

    async def latest_run_eval(self, run_id: str) -> models.RunEvalRecord | None:
        async with self.engine.connect() as conn:
            row = await _eval_row(
                conn,
                "run_id = :run AND id NOT LIKE :prefix ORDER BY created_at DESC, id DESC",
                {"run": run_id, "prefix": SOP_DETECTION_ID_PREFIX + "%"},
            )
        return None if row is None else _eval_from_row(row)

    async def list_run_evals(self, run_id: str) -> list[models.RunEvalRecord]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, run_id, status, score, passed, model, created_by, "
                        "payload, created_at, finished_at FROM run_evals "
                        "WHERE run_id = :run "
                        "ORDER BY created_at DESC, id DESC LIMIT :limit"
                    ),
                    {"run": run_id, "limit": MAX_RUN_EVALS_PER_RUN},
                )
            ).mappings().all()
        return [_eval_from_row(row) for row in rows]

    async def active_run_eval(self, run_id: str) -> models.RunEvalRecord | None:
        async with self.engine.connect() as conn:
            return await self._active_run_eval(conn, run_id)

    async def _active_run_eval(
        self, conn: AsyncConnection, run_id: str
    ) -> models.RunEvalRecord | None:
        row = await _eval_row(
            conn,
            "run_id = :run AND status = :status AND id NOT LIKE :prefix "
            "ORDER BY created_at DESC",
            {
                "run": run_id,
                "status": constants.RunEvalRunning,
                "prefix": SOP_DETECTION_ID_PREFIX + "%",
            },
        )
        return None if row is None else _eval_from_row(row)

    async def _trim_run_evals(self, conn: AsyncConnection, run_id: str) -> None:
        statement = (
            "SELECT id FROM run_evals WHERE run_id = :run "
            "AND id NOT LIKE :prefix ORDER BY created_at DESC, id DESC "
            f"LIMIT {18446744073709551615 if self._is_mysql() else -1} OFFSET :offset"
        )
        rows = (
            await conn.execute(
                text(statement),
                {
                    "run": run_id,
                    "prefix": SOP_DETECTION_ID_PREFIX + "%",
                    "offset": MAX_RUN_EVALS_PER_RUN,
                },
            )
        ).all()
        if not rows:
            return
        ids = [str(row[0]) for row in rows]
        statement = "DELETE FROM run_evals WHERE id IN :ids"
        await conn.execute(
            text(statement).bindparams(bindparam("ids", expanding=True)), {"ids": ids}
        )

    # --- SOP detection -----------------------------------------------------

    async def pending_sop_detections(
        self,
        project_id: str,
        since: dt.datetime,
        stale_before: dt.datetime,
        limit: int,
        *,
        include_workflow_ids: Sequence[str] | None = None,
        exclude_workflow_ids: Sequence[str] | None = None,
    ) -> list[str]:
        project = self._project_expr()
        issue = self._issue_expr()
        purpose = self._execution_context_text("purpose")
        snapshot_mode = "JSON_EXTRACT(snapshot, '$.collaborationMode')"
        if self._is_mysql():
            snapshot_mode = "JSON_UNQUOTE(" + snapshot_mode + ")"
        statement = (
            "SELECT runs.id AS id FROM runs "
            "LEFT JOIN run_evals AS checks ON checks.run_id = runs.id "
            "AND checks.id LIKE :check_prefix "
            "WHERE runs.status IN ('succeeded', 'failed') "
            "AND runs.workflow_id <> '' AND COALESCE(runs.kind, '') <> :workspace_kind "
            "AND runs.created_at >= :since "
            "AND COALESCE(" + snapshot_mode + ", '') <> 'group' "
            "AND COALESCE(" + purpose + ", '') <> :replay_purpose "
            "AND (" + project + " = :project OR (COALESCE(" + project + ", '') = '' "
            "AND EXISTS (SELECT 1 FROM issues WHERE issues.id = " + issue
            + " AND issues.project_id = :project))) "
            "AND (checks.id IS NULL OR (checks.status = :running AND "
            "checks.created_at < :stale))"
        )
        params: dict[str, Any] = {
            "check_prefix": SOP_DETECTION_ID_PREFIX + "%",
            "workspace_kind": constants.RunKindWorkspace,
            "since": time_ptr(since),
            "replay_purpose": constants.RunPurposeEvolutionReplay,
            "project": project_id,
            "running": constants.RunEvalRunning,
            "stale": time_ptr(stale_before),
            "limit": limit,
        }
        include = list(include_workflow_ids or [])
        if include:
            names = ", ".join(f":inc{index}" for index in range(len(include)))
            statement += f" AND runs.workflow_id IN ({names})"
            for index, value in enumerate(include):
                params[f"inc{index}"] = value
        exclude = list(exclude_workflow_ids or [])
        if exclude:
            names = ", ".join(f":exc{index}" for index in range(len(exclude)))
            statement += f" AND runs.workflow_id NOT IN ({names})"
            for index, value in enumerate(exclude):
                params[f"exc{index}"] = value
        statement += " ORDER BY runs.created_at, runs.id LIMIT :limit"
        async with self.engine.connect() as conn:
            rows = (await conn.execute(text(statement), params)).all()
        return [str(row[0]) for row in rows]

    async def pending_sop_detections_for_workflows(
        self,
        project_id: str,
        workflow_ids: Sequence[str],
        since: dt.datetime,
        stale_before: dt.datetime,
        limit: int,
    ) -> list[str]:
        """List pending SOP detections for workflows."""
        return await self.pending_sop_detections(
            project_id,
            since,
            stale_before,
            limit,
            include_workflow_ids=workflow_ids,
        )

    async def pending_sop_detections_excluding_workflows(
        self,
        project_id: str,
        exclude_workflow_ids: Sequence[str],
        since: dt.datetime,
        stale_before: dt.datetime,
        limit: int,
    ) -> list[str]:
        """List pending SOP detections excluding workflows."""
        return await self.pending_sop_detections(
            project_id,
            since,
            stale_before,
            limit,
            exclude_workflow_ids=exclude_workflow_ids,
        )

    async def claim_sop_detection(
        self, record: models.RunEvalRecord, stale_before: dt.datetime
    ) -> bool:
        async with self.engine.begin() as conn:
            created = time_ptr(record.created_at)
            inserted = await _insert_ignore(
                conn,
                "run_evals",
                {
                    "id": record.id,
                    "run_id": record.run_id,
                    "status": record.status,
                    "model": record.model,
                    "created_by": record.created_by,
                    "payload": json_text(record),
                    "created_at": created,
                },
                is_mysql=self._is_mysql(),
            )
            if inserted:
                return True
            result = await conn.execute(
                text(
                    "UPDATE run_evals SET model = :model, created_by = :created_by, "
                    "created_at = :created, payload = :payload "
                    "WHERE id = :id AND status = :running AND created_at < :stale"
                ),
                {
                    "id": record.id,
                    "model": record.model,
                    "created_by": record.created_by,
                    "created": created,
                    "payload": json_text(record),
                    "running": constants.RunEvalRunning,
                    "stale": time_ptr(stale_before),
                },
            )
            return (result.rowcount or 0) > 0

    async def finish_sop_detection(self, record: models.RunEvalRecord) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE run_evals SET status = :status, score = :score, "
                    "passed = :passed, payload = :payload, finished_at = :finished "
                    "WHERE id = :id AND status = :running AND created_at = :created"
                ),
                {
                    "id": record.id,
                    "status": record.status,
                    "score": record.score,
                    "passed": record.passed,
                    "payload": json_text(record),
                    "finished": time_ptr(record.finished_at),
                    "running": constants.RunEvalRunning,
                    "created": time_ptr(record.created_at),
                },
            )

    async def sop_detection_evaluations(
        self, run_ids: Sequence[str]
    ) -> dict[str, models.RunEvalRecord]:
        out: dict[str, models.RunEvalRecord] = {}
        ids = list(run_ids)
        if not ids:
            return out
        async with self.engine.connect() as conn:
            for start in range(0, len(ids), BATCH_SIZE):
                batch = ids[start : start + BATCH_SIZE]
                rows = (
                    await conn.execute(
                        text(
                            "SELECT id, run_id, status, score, passed, model, "
                            "created_by, payload, created_at, finished_at "
                            "FROM run_evals WHERE run_id IN :ids "
                            "AND id LIKE :prefix AND status = :status"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {
                            "ids": batch,
                            "prefix": SOP_DETECTION_ID_PREFIX + "%",
                            "status": constants.RunEvalSucceeded,
                        },
                    )
                ).mappings().all()
                for row in rows:
                    record = _eval_from_row(row)
                    out[record.run_id] = record
        return out

    async def sop_detection_tools(
        self, run_id: str, limit: int
    ) -> list[models.TelemetryEvent]:
        expr = payload_json_text("category", is_mysql=self._is_mysql())
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT payload FROM run_telemetry WHERE run_id = :run "
                        f"AND {expr} = :category ORDER BY seq DESC LIMIT :limit"
                    ),
                    {"run": run_id, "category": "tool", "limit": limit},
                )
            ).all()
        out: list[models.TelemetryEvent] = []
        for row in rows:
            try:
                out.append(models.TelemetryEvent.from_wire(payload_value(row[0])))
            except (TypeError, ValueError, KeyError):
                continue
        return out

    async def evolution_replay_tokens_since(
        self, project_id: str, since: dt.datetime
    ) -> int:
        project = self._project_expr()
        purpose = self._execution_context_text("purpose")
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, usage_json FROM runs WHERE created_at >= :since "
                        f"AND {purpose} = :purpose AND {project} = :project"
                    ),
                    {
                        "since": time_ptr(since),
                        "purpose": constants.RunPurposeEvolutionReplay,
                        "project": project_id,
                    },
                )
            ).mappings().all()
            total = 0
            missing: list[str] = []
            for row in rows:
                usage = models.TokenUsage()
                raw = row_get(row, "usage_json")
                if raw is not None:
                    try:
                        usage = models.TokenUsage.from_wire(payload_value(raw))
                    except (TypeError, ValueError, KeyError):
                        usage = models.TokenUsage()
                tokens = _usage_total(usage)
                if tokens > 0:
                    total += tokens
                else:
                    missing.append(row_str(row, "id"))
            if not missing:
                return total
            wanted = set(missing)
            for start in range(0, len(missing), BATCH_SIZE):
                batch = missing[start : start + BATCH_SIZE]
                node_rows = (
                    await conn.execute(
                        text(
                            "SELECT run_id, payload FROM run_nodes WHERE run_id IN :ids"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"ids": batch},
                    )
                ).mappings().all()
                for node_row in node_rows:
                    if row_str(node_row, "run_id") not in wanted:
                        continue
                    try:
                        node = models.NodeRun.from_wire(
                            payload_value(row_get(node_row, "payload"))
                        )
                    except (TypeError, ValueError, KeyError):
                        continue
                    tokens = _usage_total(node.usage)
                    if tokens > 0:
                        total += tokens
        return total

    # --- workspace editing -------------------------------------------------

    async def acquire_workspace_editor(self, run_id: str, user_id: int) -> None:
        """Compatibility marker for /workspace/takeover; grants no lease."""
        from .runs import run_from_row

        if user_id <= 0:
            raise ValueError("请先登录")
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text("SELECT * FROM runs WHERE id = :id" + self._lock()),
                    {"id": run_id},
                )
            ).mappings().first()
            if row is None:
                raise LookupError("run not found")
            if not run_rules.run_human_editable(run_from_row(row)):
                raise ValueError("工作区已清理或正在取消，无法编辑")
            await conn.execute(
                text(
                    "UPDATE runs SET workspace_editor_id = 0, "
                    "workspace_edit_until = NULL, revision = revision + 1 "
                    "WHERE id = :id"
                ),
                {"id": run_id},
            )

    async def with_workspace_editor(
        self, run_id: str, user_id: int, fn: Callable[[models.Run], Any]
    ) -> None:
        await self._with_workspace_writer(run_id, user_id, False, fn)

    async def with_main_bot_workspace(
        self, run_id: str, user_id: int, fn: Callable[[models.Run], Any]
    ) -> None:
        await self._with_workspace_writer(run_id, user_id, True, fn)

    async def _with_workspace_writer(
        self,
        run_id: str,
        user_id: int,
        main_bot: bool,
        fn: Callable[[models.Run], Any],
    ) -> None:
        from .runs import run_from_row

        if user_id <= 0:
            raise ValueError("请先登录")
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text("SELECT * FROM runs WHERE id = :id" + self._lock()),
                    {"id": run_id},
                )
            ).mappings().first()
            if row is None:
                raise LookupError("run not found")
            run = run_from_row(row)
            allowed = run_rules.run_human_editable(run)
            if main_bot:
                allowed = workspace_paused(row) or run_rules.run_live_workspace(run)
            if not allowed:
                raise ValueError("请先停止 LOOP 执行后再编辑工作区")
            result = fn(run)
            if hasattr(result, "__await__"):
                await result

    async def release_workspace_editor(
        self,
        run_id: str,
        user_id: int,
        before_release: Sequence[Callable[[models.Run], Any]] = (),
    ) -> None:
        from .runs import run_from_row

        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text("SELECT * FROM runs WHERE id = :id" + self._lock()),
                    {"id": run_id},
                )
            ).mappings().first()
            if row is None:
                raise LookupError("run not found")
            run = run_from_row(row)
            for close in before_release:
                result = close(run)
                if hasattr(result, "__await__"):
                    await result
            # Only clearing a legacy editor lease changes the persisted run.
            if row_int(row, "workspace_editor_id") == 0 and row_get(
                row, "workspace_edit_until"
            ) is None:
                return
            await conn.execute(
                text(
                    "UPDATE runs SET workspace_editor_id = 0, "
                    "workspace_edit_until = NULL, revision = revision + 1 "
                    "WHERE id = :id"
                ),
                {"id": run_id},
            )

    # --- knowledge and issue lookups --------------------------------------

    async def knowledge_artifacts(
        self, project_id: str, limit: int
    ) -> list[models.KnowledgeCandidate]:
        from .runs import artifact_from_row, run_from_row

        out: list[models.KnowledgeCandidate] = []
        if limit <= 0 or limit > 500:
            limit = 100
        base = constants.KnowledgeArtifactBasename
        fetch = limit
        if (project_id or "").strip():
            fetch = limit * 4
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, run_id, node_id, attempt, name, path, media_type, "
                        "size_bytes, sha256, repository_dir, created_at "
                        "FROM run_artifacts WHERE name = :base OR path = :base "
                        "OR path LIKE :suffix ORDER BY created_at DESC LIMIT :fetch"
                    ),
                    {"base": base, "suffix": "%/" + base, "fetch": fetch},
                )
            ).mappings().all()
            if not rows:
                return out
            run_ids: list[str] = []
            seen: set[str] = set()
            for row in rows:
                run_id = row_str(row, "run_id")
                if run_id not in seen:
                    seen.add(run_id)
                    run_ids.append(run_id)
            run_rows = (
                await conn.execute(
                    text(
                        "SELECT id, kind, workflow_id, status, execution_context "
                        "FROM runs WHERE id IN :ids"
                    ).bindparams(bindparam("ids", expanding=True)),
                    {"ids": run_ids},
                )
            ).mappings().all()
        meta: dict[str, models.Run] = {}
        for row in run_rows:
            run = run_from_row(row)
            if not run_rules.run_is_personal_workspace(run):
                meta[run.id] = run
        latest: set[str] = set()
        for row in rows:
            run = meta.get(row_str(row, "run_id"))
            if run is None:
                continue
            if project_id != "" and run.execution_context.project_id != project_id:
                continue
            key = (
                row_str(row, "run_id")
                + "\x00"
                + row_str(row, "node_id")
                + "\x00"
                + row_str(row, "path")
            )
            if key in latest:
                continue
            latest.add(key)
            out.append(
                models.KnowledgeCandidate(
                    artifact=artifact_from_row(row, False),
                    project_id=run.execution_context.project_id,
                    issue_id=run.execution_context.issue_id,
                    workflow_id=run.workflow_id,
                    run_status=run.status,
                )
            )
            if len(out) >= limit:
                break
        return out

    async def latest_issue_sop_run(self, issue_id: str) -> models.Run | None:
        expr = self._issue_expr()
        ids: list[str] = []
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT id FROM runs WHERE {expr} = :issue "
                        "AND (kind IS NULL OR kind <> :workspace_kind) "
                        "ORDER BY created_at DESC, id DESC LIMIT 20"
                    ),
                    {"issue": issue_id, "workspace_kind": constants.RunKindWorkspace},
                )
            ).all()
            ids = [str(row[0]) for row in rows]
        for run_id in ids:
            run = await self.run_state(run_id)
            if (
                run is not None
                and run.execution_context.issue_id == issue_id
                and run.execution_context.parent_run_id == ""
                and not run_rules.run_is_workspace(run)
                and not run_rules.run_historical_group(run)
            ):
                return run
        return None

    async def run_project_ids(self, ids: Sequence[str]) -> dict[str, str]:
        out: dict[str, str] = {}
        values = list(ids)
        for start in range(0, len(values), BATCH_SIZE):
            batch = values[start : start + BATCH_SIZE]
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT id, project_id FROM issues WHERE id IN :ids"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"ids": batch},
                    )
                ).all()
            for row in rows:
                out[str(row[0])] = str(row[1] or "")
        return out

    async def run_exists(self, run_id: str) -> bool:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT id FROM runs WHERE id = :id"), {"id": run_id}
                )
            ).first()
        return row is not None

    async def telemetry_event_exists(self, run_id: str, event_id: str) -> bool:
        run_id, event_id = (run_id or "").strip(), (event_id or "").strip()
        if not run_id or not event_id:
            return False
        expr = payload_json_text("id", is_mysql=self._is_mysql())
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT 1 FROM run_telemetry WHERE run_id = :run "
                        f"AND {expr} = :event LIMIT 1"
                    ),
                    {"run": run_id, "event": event_id},
                )
            ).first()
        return row is not None

    # --- sidebar -----------------------------------------------------------

    async def sidebar_run_metas(
        self, ids: Sequence[str]
    ) -> dict[str, SidebarRunMeta]:
        out: dict[str, SidebarRunMeta] = {}
        values = list(ids)
        if not values:
            return out
        name_expr = "JSON_EXTRACT(snapshot, '$.name')"
        if self._is_mysql():
            name_expr = "JSON_UNQUOTE(" + name_expr + ")"
        for start in range(0, len(values), BATCH_SIZE):
            batch = values[start : start + BATCH_SIZE]
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            f"SELECT id, status, workflow_id, kind, {name_expr} AS workflow, "
                            "execution_context AS context, "
                            f"SUBSTR(input, 1, {SIDEBAR_RUN_INPUT_CHARS}) AS input, "
                            "created_at AS created FROM runs WHERE id IN :ids"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"ids": batch},
                    )
                ).mappings().all()
            for row in rows:
                context = models.TelemetryContext()
                raw = row_get(row, "context")
                if raw is not None:
                    try:
                        context = models.TelemetryContext.from_wire(payload_value(raw))
                    except (TypeError, ValueError, KeyError):
                        context = models.TelemetryContext()
                out[row_str(row, "id")] = SidebarRunMeta(
                    status=row_str(row, "status"),
                    workflow_id=row_str(row, "workflow_id"),
                    kind=row_str(row, "kind"),
                    workflow_name=row_str(row, "workflow"),
                    issue_id=context.issue_id,
                    issue_number=context.issue_number,
                    responsible_user_id=context.responsible_user_id,
                    input=row_str(row, "input"),
                    created_at=row_time(row, "created_at"),
                )
        return out

    # --- shared helpers ----------------------------------------------------

    def _project_expr(self) -> str:
        from ._db import execution_context_json_text

        return execution_context_json_text("projectId", is_mysql=self._is_mysql())

    def _issue_expr(self) -> str:
        from ._db import execution_context_json_text

        return execution_context_json_text("issueId", is_mysql=self._is_mysql())

    def _execution_context_text(self, path: str) -> str:
        from ._db import execution_context_json_text

        return execution_context_json_text(path, is_mysql=self._is_mysql())

    async def _take_run_exists(self, conn: AsyncConnection, run_id: str) -> bool:
        row = (
            await conn.execute(
                text("SELECT id FROM runs WHERE id = :id" + self._lock()),
                {"id": run_id},
            )
        ).first()
        return row is not None


def workspace_paused(row: Mapping[str, Any]) -> bool:
    """Return whether the workspace is paused."""
    status = row_str(row, "status")
    paused = (
        (status == "waiting" and row_bool(row, "pause_requested")
         and not row_bool(row, "cancel_requested"))
        or status in ("succeeded", "failed", "cancelled")
    )
    return paused and row_get(row, "workspace_cleaned_at") is None


def _issue_asset_from_row(row: Mapping[str, Any]) -> RunIssueAsset:
    data = row_get(row, "data")
    if isinstance(data, memoryview):
        data = bytes(data)
    elif not isinstance(data, bytes):
        data = b"" if data is None else str(data).encode("utf-8")
    return RunIssueAsset(
        id=row_str(row, "id"),
        legacy_image=row_bool(row, "legacy_image"),
        name=row_str(row, "name"),
        kind=row_str(row, "kind"),
        media_type=row_str(row, "media_type"),
        data=data,
    )


def _content_bytes(raw: Any) -> bytes:
    if raw is None:
        return b""
    if isinstance(raw, memoryview):
        return bytes(raw)
    if isinstance(raw, bytes | bytearray):
        return bytes(raw)
    return str(raw).encode("utf-8")


async def _eval_row(
    conn: AsyncConnection, where: str, params: dict[str, Any]
) -> Mapping[str, Any] | None:
    return (
        await conn.execute(
            text(
                "SELECT id, run_id, status, score, passed, model, created_by, "
                "payload, created_at, finished_at FROM run_evals WHERE "
                + where
                + " LIMIT 1"
            ),
            params,
        )
    ).mappings().first()


def _eval_from_row(row: Mapping[str, Any]) -> models.RunEvalRecord:
    record = models.RunEvalRecord()
    raw = row_get(row, "payload")
    if raw is not None:
        try:
            record = models.RunEvalRecord.from_wire(payload_value(raw))
        except (TypeError, ValueError, KeyError):
            record = models.RunEvalRecord()
    record.id = row_str(row, "id")
    record.run_id = row_str(row, "run_id")
    record.status = row_str(row, "status")
    record.score = row_int(row, "score")
    record.passed = row_bool(row, "passed")
    record.model = row_str(row, "model")
    record.created_by = row_int(row, "created_by")
    created = row_time(row, "created_at")
    if created is not None:
        record.created_at = created
    finished = row_time(row, "finished_at")
    if finished is not None:
        record.finished_at = finished
    return record


async def _insert_ignore(
    conn: AsyncConnection,
    table: str,
    values: dict[str, Any],
    *,
    is_mysql: bool,
) -> bool:
    from ._db import insert_ignore

    return await insert_ignore(conn, table, values, is_mysql=is_mysql)


def _usage_is_zero(usage: models.TokenUsage) -> bool:
    return (
        usage.total_tokens == 0
        and usage.input_tokens == 0
        and usage.output_tokens == 0
        and usage.cache_read_tokens == 0
        and usage.cache_write_tokens == 0
        and usage.reasoning_tokens == 0
        and usage.cost_usd == 0
    )


def _usage_total(usage: models.TokenUsage) -> int:
    if usage.total_tokens > 0:
        return usage.total_tokens
    return (
        usage.input_tokens
        + usage.output_tokens
        + usage.cache_read_tokens
        + usage.cache_write_tokens
        + usage.reasoning_tokens
    )


def _is_utf8(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_mysql_data_too_long(err: BaseException, column: str) -> bool:
    orig = getattr(err, "__cause__", None) or err
    args = getattr(orig, "args", ())
    if not args or args[0] != 1406:
        return False
    message = str(args[1]) if len(args) > 1 else str(orig)
    return "'" + column + "'" in message


__all__ = [
    "ARTIFACT_BLOB_CHUNK_BYTES",
    "MAX_RUN_EVALS_PER_RUN",
    "SIDEBAR_RUN_INPUT_CHARS",
    "SOP_DETECTION_ID_PREFIX",
    "WORKSPACE_EDIT_TTL",
    "RunIssueAsset",
    "RunsExtrasMixin",
    "SidebarRunMeta",
    "WorkspaceEditRequest",
    "read_artifact_blob",
    "save_artifact_blob",
    "sop_detection_eval_id",
    "workspace_paused",
]