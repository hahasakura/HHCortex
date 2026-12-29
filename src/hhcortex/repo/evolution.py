"""Asset evolution persistence: policies, findings, proposals, replays, versions.

Every asset-scoped
mutation runs inside :meth:`EvolutionRepo.asset_tx`, which serializes on the
``evo_asset_gates`` row so concurrent queue admission, publication and
rollback cannot interleave.
"""

from __future__ import annotations

import copy
import datetime as dt
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import constants, models
from hhcortex.domain import evolution as evolution_domain

from ._db import (
    insert_ignore,
    json_text,
    payload_value,
    time_ptr,
    upsert,
    utc_now,
)
from ._rows import row_get, row_int, row_str, row_time
from .catalog import CatalogRepo
from .git_credentials import RecordNotFoundError


class EvoStaleError(Exception):
    """Proposal state or asset baseline changed."""

    def __init__(self) -> None:
        super().__init__("进化状态或资产基线已变化，请刷新后重试")


class EvoBusyError(Exception):
    """The asset already has a current improvement."""

    def __init__(self) -> None:
        super().__init__("该资产已有当前改进，请等待其结束")


class EvoParallelError(Exception):
    """Historical parallel proposals need an administrator."""

    def __init__(self) -> None:
        super().__init__("该资产存在历史并行改进冲突，需要管理员处理")


def content_hash(content: str) -> str:
    return evolution_domain.content_hash(content or "")


def _is_zero(value: dt.datetime | None) -> bool:
    return value is None or value.year <= 1


def _is_duplicate_error(err: BaseException) -> bool:
    """Whether a driver error is a unique-constraint violation."""
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        orig = getattr(current, "orig", current)
        args = getattr(orig, "args", ()) or ()
        if args and isinstance(args[0], int) and args[0] in (1062, 1586):
            return True
        lowered = str(current).lower()
        if "duplicate" in lowered or "unique" in lowered:
            return True
        current = current.__cause__ or current.__context__
    return False


def _decode(payload: Any, cls: Any) -> Any:
    """Decode one JSON payload column, returning None when it is invalid."""
    try:
        raw = payload_value(payload)
    except (TypeError, ValueError):
        return None
    if raw is None:
        return None
    try:
        return cls.from_wire(raw)
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def _raw_text(raw: Any) -> str:
    if raw is None:
        return "{}"
    if isinstance(raw, bytes | bytearray):
        return bytes(raw).decode("utf-8", "replace")
    return str(raw)


def _raw_bytes(raw: Any) -> bytes:
    if raw is None:
        return b"{}"
    if isinstance(raw, bytes | bytearray):
        return bytes(raw)
    return str(raw).encode("utf-8")


def _status_filter(prefix: str, statuses: list[str] | str | None) -> tuple[list[str], dict[str, Any]]:
    if statuses is None:
        return [], {}
    if isinstance(statuses, str):
        statuses = [statuses]
    names: list[str] = []
    params: dict[str, Any] = {}
    for index, status in enumerate(statuses):
        name = f"{prefix}{index}"
        params[name] = status
        names.append(f":{name}")
    return names, params


class EvolutionRepo:
    """EvolutionRepo owns asset evolution state and run asset pins."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        catalog: CatalogRepo | None = None,
    ) -> None:
        self.engine = engine
        self.catalog = catalog if catalog is not None else CatalogRepo(engine)

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    def _lock(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    async def _with_tx(
        self,
        fn: Callable[[Any], Awaitable[Any]],
        *,
        read_committed: bool,
    ) -> Any:
        """Run ``fn(conn)`` in one transaction.

        MySQL uses READ COMMITTED for asset mutations so rows inserted by a
        competing admission are visible right after the gate lock is acquired.
        """
        if read_committed and self._is_mysql():
            async with self.engine.connect() as conn:
                await conn.execution_options(isolation_level="READ COMMITTED")
                async with conn.begin():
                    return await fn(conn)
        async with self.engine.begin() as conn:
            return await fn(conn)

    async def asset_tx(
        self, kind: str, asset_id: str, fn: Callable[[Any], Awaitable[Any]]
    ) -> Any:
        if not evolution_domain.valid_evo_asset_kind(kind) or not (asset_id or "").strip():
            raise ValueError("invalid evolution asset")

        async def run(conn) -> Any:
            # Locking with a shared INSERT IGNORE then upgrading via SELECT ... FOR UPDATE
            # deadlocks on MySQL under contention, so the gate row is locked exclusively
            # up front.
            if self._is_mysql():
                await conn.execute(
                    text(
                        "INSERT INTO evo_asset_gates (asset_kind, asset_id) "
                        "VALUES (:kind, :id) ON DUPLICATE KEY UPDATE asset_id = asset_id"
                    ),
                    {"kind": kind, "id": asset_id},
                )
            else:
                await insert_ignore(
                    conn,
                    "evo_asset_gates",
                    {"asset_kind": kind, "asset_id": asset_id},
                    is_mysql=False,
                )
            row = (
                await conn.execute(
                    text(
                        "SELECT asset_kind, asset_id FROM evo_asset_gates "
                        "WHERE asset_kind = :kind AND asset_id = :id" + self._lock()
                    ),
                    {"kind": kind, "id": asset_id},
                )
            ).first()
            if row is None:
                raise RecordNotFoundError()
            return await fn(conn)

        return await self._with_tx(run, read_committed=True)

    # --- Catalog bridge ---

    async def _evolution_asset(
        self, conn, kind: str, asset_id: str
    ) -> tuple[str, bytes]:
        """Read an evolvable body and its raw stored payload under lock."""
        if kind == constants.EvoAssetAgent:
            table = "agents"
        elif kind == constants.EvoAssetRule:
            table = "rules"
        else:
            raise ValueError("unsupported evolution asset")
        row = (
            await conn.execute(
                text(f"SELECT payload FROM {table} WHERE id = :id" + self._lock()),
                {"id": asset_id},
            )
        ).first()
        if row is None:
            raise RecordNotFoundError()
        raw = row_get(row._mapping, "payload")
        payload = payload_value(raw)
        if kind == constants.EvoAssetAgent:
            asset = models.AgentDefinition.from_wire(payload)
            return asset.prompt, _raw_bytes(raw)
        asset = models.RuleDefinition.from_wire(payload)
        return asset.content, _raw_bytes(raw)

    async def _write_evolution_asset(
        self, conn, kind: str, asset_id: str, content: str, original: bytes
    ) -> None:
        """Replace the live body only while the stored payload is unchanged."""
        now = utc_now()
        if kind == constants.EvoAssetAgent:
            table = "agents"
            asset: Any = models.AgentDefinition.from_wire(payload_value(original))
            asset.prompt = content
            asset.updated_at = now
        elif kind == constants.EvoAssetRule:
            table = "rules"
            asset = models.RuleDefinition.from_wire(payload_value(original))
            asset.content = content
            asset.updated_at = now
        else:
            raise ValueError("unsupported evolution asset")
        payload = json_text(asset)
        if self._is_mysql():
            compare = "CAST(payload AS CHAR) = CAST(:original AS CHAR)"
        else:
            compare = "CAST(payload AS TEXT) = CAST(:original AS TEXT)"
        result = await conn.execute(
            text(
                f"UPDATE {table} SET payload = :payload, updated_at = :updated "
                f"WHERE id = :id AND {compare}"
            ),
            {
                "payload": payload,
                "updated": time_ptr(now),
                "id": asset_id,
                "original": original.decode("utf-8", "replace"),
            },
        )
        if (result.rowcount or 0) != 1:
            raise EvoStaleError()

    # --- policies -----------------------------------------------------------

    async def evo_policy(self, kind: str, asset_id: str) -> models.EvoPolicy | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT asset_kind, asset_id, project_id, level, payload "
                        "FROM evo_policies WHERE asset_kind = :kind AND asset_id = :id"
                    ),
                    {"kind": kind, "id": asset_id},
                )
            ).first()
        if row is None:
            return None
        policy = _decode(row_get(row._mapping, "payload"), models.EvoPolicy) or models.EvoPolicy()
        policy.asset_kind = row_str(row._mapping, "asset_kind")
        policy.asset_id = row_str(row._mapping, "asset_id")
        policy.project_id = row_str(row._mapping, "project_id")
        policy.level = row_int(row._mapping, "level")
        return policy

    async def evo_level(self, kind: str, asset_id: str) -> int:
        policy = await self.evo_policy(kind, asset_id)
        if policy is not None:
            return evolution_domain.normalize_evo_level(policy.level)
        return constants.EvoDefaultLevel

    async def evo_policies(self, project_id: str) -> list[models.EvoPolicy]:
        sql = "SELECT asset_kind, asset_id, project_id, level, payload FROM evo_policies"
        params: dict[str, Any] = {}
        project_id = (project_id or "").strip()
        if project_id:
            sql += " WHERE project_id = :project OR project_id = ''"
            params["project"] = project_id
        try:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text(sql), params)).fetchall()
        except Exception:
            return []
        out: list[models.EvoPolicy] = []
        for row in rows:
            policy = _decode(row_get(row._mapping, "payload"), models.EvoPolicy) or models.EvoPolicy()
            policy.asset_kind = row_str(row._mapping, "asset_kind")
            policy.asset_id = row_str(row._mapping, "asset_id")
            policy.project_id = row_str(row._mapping, "project_id")
            policy.level = row_int(row._mapping, "level")
            out.append(policy)
        return out

    async def put_evo_policy(self, value: models.EvoPolicy) -> None:
        value = copy.deepcopy(value)
        if not evolution_domain.valid_evo_asset_kind(value.asset_kind) or not (
            value.asset_id or ""
        ).strip():
            raise ValueError("evolution policy needs a valid asset kind and id")
        value.level = evolution_domain.normalize_evo_level(value.level)
        if _is_zero(value.updated_at):
            value.updated_at = utc_now()
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "evo_policies",
                {
                    "asset_kind": value.asset_kind,
                    "asset_id": value.asset_id,
                    "project_id": value.project_id,
                    "level": value.level,
                    "payload": json_text(value),
                    "updated_at": time_ptr(value.updated_at),
                },
                is_mysql=self._is_mysql(),
            )

    # --- findings -----------------------------------------------------------

    async def put_evo_finding(self, value: models.EvoFinding) -> None:
        value = copy.deepcopy(value)

        async def work(conn) -> None:
            old = await self._evo_finding_in_tx(conn, value.id)
            if old is not None:
                if (
                    old.project_id != value.project_id
                    or old.asset_kind != value.asset_kind
                    or old.asset_id != value.asset_id
                ):
                    raise EvoStaleError()
                proposal_id = old.proposal_id or value.proposal_id
                proposal = await self._evo_proposal_in_tx(conn, proposal_id, with_replays=False)
                if proposal is not None and proposal.finding_id == value.id:
                    value.status, value.proposal_id = old.status, old.proposal_id
                    if evolution_domain.evo_proposal_open(proposal):
                        value.status, value.proposal_id = "proposed", proposal.id
                    elif proposal.status == "released":
                        value.status, value.proposal_id = "resolved", proposal.id
                count = (
                    await conn.execute(
                        text(
                            "SELECT COUNT(*) FROM evo_queue "
                            "WHERE finding_id = :finding AND status = :status"
                        ),
                        {"finding": value.id, "status": "queued"},
                    )
                ).scalar()
                if int(count or 0) > 0:
                    value.status, value.close_note = old.status, old.close_note
            await self._write_finding(conn, value)

        await self.asset_tx(value.asset_kind, value.asset_id, work)

    async def _write_finding(self, conn, finding: models.EvoFinding) -> None:
        finding = copy.deepcopy(finding)
        if not (finding.id or "").strip():
            raise ValueError("finding id is required")
        now = utc_now()
        if _is_zero(finding.created_at):
            finding.created_at = now
        finding.updated_at = now
        await upsert(
            conn,
            "evo_findings",
            {
                "id": finding.id,
                "project_id": finding.project_id,
                "status": finding.status,
                "asset_kind": finding.asset_kind,
                "asset_id": finding.asset_id,
                "payload": json_text(finding),
                "created_at": time_ptr(finding.created_at),
                "updated_at": time_ptr(finding.updated_at),
            },
            is_mysql=self._is_mysql(),
        )

    async def _evo_finding_in_tx(self, conn, finding_id: str) -> models.EvoFinding | None:
        row = (
            await conn.execute(
                text(
                    "SELECT status, payload FROM evo_findings WHERE id = :id"
                ),
                {"id": finding_id},
            )
        ).first()
        if row is None:
            return None
        finding = _decode(row_get(row._mapping, "payload"), models.EvoFinding)
        if finding is None:
            return None
        finding.status = row_str(row._mapping, "status")
        return finding

    async def evo_finding(self, finding_id: str) -> models.EvoFinding | None:
        async with self.engine.connect() as conn:
            return await self._evo_finding_in_tx(conn, finding_id)

    async def evo_findings(
        self, project_id: str, statuses: list[str] | str | None = None
    ) -> list[models.EvoFinding]:
        sql = (
            "SELECT status, payload FROM evo_findings WHERE project_id = :project"
        )
        params: dict[str, Any] = {"project": project_id}
        names, status_params = _status_filter("s", statuses)
        if names:
            sql += " AND status IN (" + ", ".join(names) + ")"
            params.update(status_params)
        sql += " ORDER BY updated_at DESC LIMIT 200"
        try:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text(sql), params)).fetchall()
        except Exception:
            return []
        out: list[models.EvoFinding] = []
        for row in rows:
            finding = _decode(row_get(row._mapping, "payload"), models.EvoFinding)
            if finding is None:
                continue
            finding.status = row_str(row._mapping, "status")
            out.append(finding)
        return out

    async def open_evo_finding_for_asset(
        self, project_id: str, kind: str, asset_id: str
    ) -> models.EvoFinding | None:
        return await self._finding_for_asset(project_id, kind, asset_id, ["open"])

    async def active_evo_finding_for_asset(
        self, project_id: str, kind: str, asset_id: str
    ) -> models.EvoFinding | None:
        return await self._finding_for_asset(project_id, kind, asset_id, ["open", "proposed"])

    async def _finding_for_asset(
        self, project_id: str, kind: str, asset_id: str, statuses: list[str]
    ) -> models.EvoFinding | None:
        names, status_params = _status_filter("s", statuses)
        params: dict[str, Any] = {
            "project": project_id,
            "kind": kind,
            "id": asset_id,
            **status_params,
        }
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT status, payload FROM evo_findings "
                        "WHERE project_id = :project AND asset_kind = :kind "
                        "AND asset_id = :id AND status IN (" + ", ".join(names) + ") "
                        "ORDER BY updated_at DESC LIMIT 1"
                    ),
                    params,
                )
            ).first()
        if row is None:
            return None
        finding = _decode(row_get(row._mapping, "payload"), models.EvoFinding)
        if finding is None:
            return None
        finding.status = row_str(row._mapping, "status")
        return finding

    # --- proposals ----------------------------------------------------------

    async def _current_asset_proposal(
        self, conn, kind: str, asset_id: str
    ) -> tuple[models.EvoProposal | None, bool]:
        statuses = list(evolution_domain.EvoOpenProposalStatuses) + ["released"]
        names, status_params = _status_filter("s", statuses)
        params: dict[str, Any] = {"kind": kind, "id": asset_id, **status_params}
        rows = (
            await conn.execute(
                text(
                    "SELECT revision, status, payload FROM evo_proposals "
                    "WHERE asset_kind = :kind AND asset_id = :id "
                    "AND status IN (" + ", ".join(names) + ")"
                ),
                params,
            )
        ).fetchall()
        current: models.EvoProposal | None = None
        found = False
        for row in rows:
            proposal = self._proposal_from_row(row)
            if proposal is None:
                raise EvoParallelError()
            if evolution_domain.evo_proposal_occupies_asset(proposal):
                if found:
                    raise EvoParallelError()
                current = proposal
                found = True
        return current, found

    async def current_evo_proposal_for_asset(
        self, kind: str, asset_id: str
    ) -> tuple[models.EvoProposal | None, bool]:
        async with self.engine.connect() as conn:
            return await self._current_asset_proposal(conn, kind, asset_id)

    async def _queue_item_in_tx(self, conn, item_id: str) -> models.EvoQueueItem | None:
        row = (
            await conn.execute(
                text("SELECT status, payload FROM evo_queue WHERE id = :id"),
                {"id": item_id},
            )
        ).first()
        if row is None:
            return None
        item = _decode(row_get(row._mapping, "payload"), models.EvoQueueItem)
        if item is None:
            return None
        item.status = row_str(row._mapping, "status")
        return item

    async def evo_queue_item(self, item_id: str) -> models.EvoQueueItem | None:
        async with self.engine.connect() as conn:
            return await self._queue_item_in_tx(conn, item_id)

    async def evo_queue(self, project_id: str) -> list[models.EvoQueueItem]:
        out: list[models.EvoQueueItem] = []
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT status, payload FROM evo_queue "
                            "WHERE project_id = :project AND status = :status "
                            "ORDER BY created_at ASC, id ASC"
                        ),
                        {"project": project_id, "status": "queued"},
                    )
                ).fetchall()
        except Exception:
            return out
        for row in rows:
            item = _decode(row_get(row._mapping, "payload"), models.EvoQueueItem)
            if item is None:
                continue
            item.status = row_str(row._mapping, "status")
            out.append(item)
        return out

    async def _save_queue(self, conn, item: models.EvoQueueItem, *, create: bool) -> None:
        item = copy.deepcopy(item)
        item.updated_at = utc_now()
        if create:
            await conn.execute(
                text(
                    "INSERT INTO evo_queue (id, project_id, status, finding_id, "
                    "asset_kind, asset_id, payload, created_at, updated_at) VALUES "
                    "(:id, :project_id, :status, :finding_id, :asset_kind, :asset_id, "
                    ":payload, :created_at, :updated_at)"
                ),
                {
                    "id": item.id,
                    "project_id": item.project_id,
                    "status": item.status,
                    "finding_id": item.finding_id,
                    "asset_kind": item.asset_kind,
                    "asset_id": item.asset_id,
                    "payload": json_text(item),
                    "created_at": time_ptr(item.created_at),
                    "updated_at": time_ptr(item.updated_at),
                },
            )
            return
        result = await conn.execute(
            text(
                "UPDATE evo_queue SET status = :status, payload = :payload, "
                "updated_at = :updated_at WHERE id = :id AND status = :queued"
            ),
            {
                "status": item.status,
                "payload": json_text(item),
                "updated_at": time_ptr(item.updated_at),
                "id": item.id,
                "queued": "queued",
            },
        )
        if (result.rowcount or 0) != 1:
            raise EvoStaleError()

    async def reject_evo_queue(self, item_id: str) -> models.EvoQueueItem:
        item = await self.evo_queue_item(item_id)
        if item is None:
            raise EvoStaleError()
        result: dict[str, models.EvoQueueItem] = {"item": item}

        async def work(conn) -> None:
            current = await self._queue_item_in_tx(conn, item_id)
            if current is None or current.status != "queued":
                raise EvoStaleError()
            current.status = "rejected"
            await self._save_queue(conn, current, create=False)
            result["item"] = current

        await self.asset_tx(item.asset_kind, item.asset_id, work)
        return result["item"]

    async def submit_evo_proposal(
        self,
        proposal: models.EvoProposal,
        queue_id: str,
        start_id: str,
    ) -> tuple[models.EvoProposal, models.EvoQueueItem | None, bool]:
        """Admit one current improvement, or persist a later intent.

        ``start_id`` is only set by the explicit, re-authorized queue-start
        endpoint. Returns ``(proposal, queued, created)``.
        """
        proposal = copy.deepcopy(proposal)
        state: dict[str, Any] = {"proposal": proposal, "queued": None, "created": False}

        async def work(conn) -> None:
            p = proposal
            current, busy = await self._current_asset_proposal(conn, p.asset_kind, p.asset_id)
            if (
                busy
                and current is not None
                and current.project_id == p.project_id
                and current.finding_id == p.finding_id
                and p.finding_id != ""
            ):
                state["proposal"] = current
                return
            existing_row = (
                await conn.execute(
                    text("SELECT id FROM evo_queue WHERE finding_id = :finding"),
                    {"finding": p.finding_id},
                )
            ).first()
            if existing_row is not None:
                existing_id = row_str(existing_row._mapping, "id")
                existing_item = await self._queue_item_in_tx(conn, existing_id)
                if (
                    existing_item is None
                    or existing_item.project_id != p.project_id
                    or existing_item.asset_kind != p.asset_kind
                    or existing_item.asset_id != p.asset_id
                ):
                    raise EvoStaleError()
                if start_id:
                    if existing_item.id != start_id or existing_item.status != "queued":
                        raise EvoStaleError()
                elif existing_item.status == "queued":
                    state["queued"] = existing_item
                    return
                else:
                    if existing_item.status not in ("started", "rejected"):
                        raise EvoStaleError()
                    deleted = await conn.execute(
                        text("DELETE FROM evo_queue WHERE id = :id AND status = :status"),
                        {"id": existing_item.id, "status": existing_item.status},
                    )
                    if (deleted.rowcount or 0) != 1:
                        raise EvoStaleError()
            elif start_id:
                raise EvoStaleError()
            if busy:
                if start_id:
                    raise EvoBusyError()
                finding = await self._evo_finding_in_tx(conn, p.finding_id)
                if finding is None or finding.project_id != p.project_id:
                    raise EvoStaleError()
                item = models.EvoQueueItem(
                    id=queue_id,
                    project_id=p.project_id,
                    finding_id=p.finding_id,
                    asset_kind=p.asset_kind,
                    asset_id=p.asset_id,
                    asset_name=p.asset_name,
                    title=finding.title,
                    model=p.model,
                    status="queued",
                    created_by=p.created_by,
                    created_at=utc_now(),
                )
                await self._save_queue(conn, item, create=True)
                state["queued"] = item
                return
            if await self._evo_level_in_tx(conn, p.asset_kind, p.asset_id) < constants.EvoLevelPropose:
                raise EvoStaleError()
            content, raw = await self._evolution_asset(conn, p.asset_kind, p.asset_id)
            p.base_content = content
            p.base_hash = content_hash(content)
            p.base_catalog_hash = content_hash(raw.decode("utf-8", "replace"))
            baseline = await self._version_live(conn, p.asset_kind, p.asset_id, content, p.created_by)
            p.base_version = baseline.version
            await self._write_proposal(conn, p)
            if start_id:
                item = await self._queue_item_in_tx(conn, start_id)
                if item is None:
                    item = models.EvoQueueItem(id=start_id)
                item.status, item.proposal_id = "started", p.id
                await self._save_queue(conn, item, create=False)
            stored = await self._evo_proposal_in_tx(conn, p.id, with_replays=True)
            state["proposal"] = stored if stored is not None else p
            state["created"] = True

        await self.asset_tx(proposal.asset_kind, proposal.asset_id, work)
        return state["proposal"], state["queued"], state["created"]

    async def _evo_level_in_tx(self, conn, kind: str, asset_id: str) -> int:
        row = (
            await conn.execute(
                text(
                    "SELECT level FROM evo_policies WHERE asset_kind = :kind AND asset_id = :id"
                ),
                {"kind": kind, "id": asset_id},
            )
        ).first()
        if row is None:
            return constants.EvoDefaultLevel
        return evolution_domain.normalize_evo_level(row_int(row._mapping, "level"))

    async def put_evo_proposal(self, proposal: models.EvoProposal) -> None:
        proposal = copy.deepcopy(proposal)

        async def work(conn) -> None:
            p = proposal
            try:
                current, busy = await self._current_asset_proposal(
                    conn, p.asset_kind, p.asset_id
                )
            except EvoParallelError:
                # Cancelling one candidate stays possible while historical
                # parallel proposals need an administrator.
                if p.status == "rejected":
                    await self._write_proposal(conn, p)
                    return
                raise
            if (
                evolution_domain.evo_proposal_occupies_asset(p)
                and busy
                and current is not None
                and current.id != p.id
            ):
                raise EvoBusyError()
            if (
                busy
                and current is not None
                and current.id == p.id
                and current.status != p.status
                and p.status in ("validating", "canary")
            ):
                content, raw = await self._evolution_asset(conn, p.asset_kind, p.asset_id)
                if content_hash(content) != p.base_hash or (
                    p.base_catalog_hash != ""
                    and content_hash(raw.decode("utf-8", "replace")) != p.base_catalog_hash
                ):
                    raise EvoStaleError()
                if p.base_version > 0:
                    latest = await self._latest_asset_version_in_tx(conn, p.asset_kind, p.asset_id)
                    if latest is None or latest.version != p.base_version:
                        raise EvoStaleError()
            await self._write_proposal(conn, p)

        await self.asset_tx(proposal.asset_kind, proposal.asset_id, work)

    async def _write_proposal(self, conn, proposal: models.EvoProposal) -> None:
        p = copy.deepcopy(proposal)
        if (
            not (p.id or "").strip()
            or not evolution_domain.valid_evo_asset_kind(p.asset_kind)
            or not (p.asset_id or "").strip()
        ):
            raise ValueError("proposal needs id, asset kind and asset id")
        old = (
            await conn.execute(
                text(
                    "SELECT revision, project_id, asset_kind, asset_id, status, payload "
                    "FROM evo_proposals WHERE id = :id"
                ),
                {"id": p.id},
            )
        ).first()
        create = old is None
        if not create:
            if (
                row_int(old._mapping, "revision") != p.revision
                or row_str(old._mapping, "project_id") != p.project_id
                or row_str(old._mapping, "asset_kind") != p.asset_kind
                or row_str(old._mapping, "asset_id") != p.asset_id
            ):
                raise EvoStaleError()
            previous = self._proposal_from_row(old)
            if previous is None or (
                not evolution_domain.evo_proposal_occupies_asset(previous)
                and evolution_domain.evo_proposal_occupies_asset(p)
                and p.status != "released"
            ):
                raise EvoStaleError()
            if previous.status != "drafting" and (
                p.candidate_content != previous.candidate_content
                or p.base_hash != previous.base_hash
            ):
                raise EvoStaleError()
        elif p.revision != 0:
            raise EvoStaleError()
        now = utc_now()
        if _is_zero(p.created_at):
            p.created_at = now
        p.updated_at = now
        p.revision = p.revision + 1
        # Replays are cleared before storing; the replay list is read live.
        p.replays = []
        payload = json_text(p)
        if create:
            await conn.execute(
                text(
                    "INSERT INTO evo_proposals (revision, id, project_id, status, "
                    "asset_kind, asset_id, payload, created_at, updated_at) VALUES "
                    "(:revision, :id, :project_id, :status, :asset_kind, :asset_id, "
                    ":payload, :created_at, :updated_at)"
                ),
                {
                    "revision": p.revision,
                    "id": p.id,
                    "project_id": p.project_id,
                    "status": p.status,
                    "asset_kind": p.asset_kind,
                    "asset_id": p.asset_id,
                    "payload": payload,
                    "created_at": time_ptr(p.created_at),
                    "updated_at": time_ptr(now),
                },
            )
        else:
            result = await conn.execute(
                text(
                    "UPDATE evo_proposals SET status = :status, revision = :revision, "
                    "payload = :payload, updated_at = :updated_at "
                    "WHERE id = :id AND revision = :old_revision"
                ),
                {
                    "status": p.status,
                    "revision": p.revision,
                    "payload": payload,
                    "updated_at": time_ptr(now),
                    "id": p.id,
                    "old_revision": row_int(old._mapping, "revision"),
                },
            )
            if (result.rowcount or 0) != 1:
                raise EvoStaleError()
        if p.finding_id != "":
            finding = await self._evo_finding_in_tx(conn, p.finding_id)
            if finding is not None:
                if evolution_domain.evo_proposal_occupies_asset(p) and p.status != "released":
                    finding.status, finding.proposal_id = "proposed", p.id
                elif finding.proposal_id == p.id:
                    if p.status == "released":
                        finding.status = "resolved"
                    elif p.status in ("failed", "rejected", "rolled_back"):
                        finding.status, finding.proposal_id = "open", ""
                await self._write_finding(conn, finding)

    def _proposal_from_row(self, row: Any) -> models.EvoProposal | None:
        p = _decode(row_get(row._mapping, "payload"), models.EvoProposal)
        if p is None:
            return None
        p.status = row_str(row._mapping, "status")
        p.revision = row_int(row._mapping, "revision")
        return p

    async def _evo_proposal_in_tx(
        self, conn, proposal_id: str, *, with_replays: bool
    ) -> models.EvoProposal | None:
        row = (
            await conn.execute(
                text(
                    "SELECT revision, status, payload FROM evo_proposals WHERE id = :id"
                ),
                {"id": proposal_id},
            )
        ).first()
        if row is None:
            return None
        proposal = self._proposal_from_row(row)
        if proposal is None:
            return None
        if with_replays:
            try:
                proposal.replays = await self._evo_replays_in_tx(conn, proposal.id)
            except Exception:
                proposal.replays = []
        return proposal

    async def evo_proposal(self, proposal_id: str) -> models.EvoProposal | None:
        async with self.engine.connect() as conn:
            return await self._evo_proposal_in_tx(conn, proposal_id, with_replays=True)

    async def evo_proposals(
        self,
        project_id: str,
        limit: int = 0,
        statuses: list[str] | str | None = None,
    ) -> list[models.EvoProposal]:
        sql = "SELECT revision, status, payload FROM evo_proposals"
        clauses: list[str] = []
        params: dict[str, Any] = {}
        if project_id:
            clauses.append("project_id = :project")
            params["project"] = project_id
        names, status_params = _status_filter("s", statuses)
        if names:
            clauses.append("status IN (" + ", ".join(names) + ")")
            params.update(status_params)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        if limit <= 0 or limit > 500:
            limit = 200
        sql += f" ORDER BY updated_at DESC LIMIT {int(limit)}"
        try:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text(sql), params)).fetchall()
                out: list[models.EvoProposal] = []
                for row in rows:
                    proposal = self._proposal_from_row(row)
                    if proposal is None:
                        continue
                    proposal.replays = await self._evo_replays_in_tx(conn, proposal.id)
                    out.append(proposal)
        except Exception:
            return []
        return out

    async def open_evo_proposal_for_asset(
        self, kind: str, asset_id: str
    ) -> models.EvoProposal | None:
        names, status_params = _status_filter("s", evolution_domain.EvoOpenProposalStatuses)
        params: dict[str, Any] = {"kind": kind, "id": asset_id, **status_params}
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT revision, status, payload FROM evo_proposals "
                        "WHERE asset_kind = :kind AND asset_id = :id "
                        "AND status IN (" + ", ".join(names) + ") "
                        "ORDER BY updated_at DESC LIMIT 1"
                    ),
                    params,
                )
            ).first()
        if row is None:
            return None
        return self._proposal_from_row(row)

    async def active_evo_canaries(self) -> list[models.EvoProposal] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT revision, status, payload FROM evo_proposals "
                            "WHERE status = :status ORDER BY updated_at DESC LIMIT 50"
                        ),
                        {"status": "canary"},
                    )
                ).fetchall()
        except Exception:
            return None
        out: list[models.EvoProposal] = []
        for row in rows:
            proposal = self._proposal_from_row(row)
            if proposal is not None and evolution_domain.evo_proposal_trial_active(proposal):
                out.append(proposal)
        return out

    async def evo_canary_override(self, proposal_id: str) -> models.EvoAssetOverride | None:
        if not (proposal_id or "").strip():
            return None
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT revision, status, payload FROM evo_proposals WHERE id = :id"),
                    {"id": proposal_id},
                )
            ).first()
        if row is None:
            return None
        p = self._proposal_from_row(row)
        if p is None or p.canary is None or not (p.candidate_content or "").strip():
            return None
        if p.asset_kind == constants.EvoAssetAgent:
            return models.EvoAssetOverride(agent_prompts={p.asset_id: p.candidate_content})
        if p.asset_kind == constants.EvoAssetRule:
            return models.EvoAssetOverride(rule_contents={p.asset_id: p.candidate_content})
        return None

    # --- replays ------------------------------------------------------------

    async def put_evo_replay(self, value: models.EvoReplay) -> None:
        value = copy.deepcopy(value)
        if not (value.id or "").strip() or not (value.proposal_id or "").strip():
            raise ValueError("replay needs id and proposal id")
        now = utc_now()
        created = now
        async with self.engine.begin() as conn:
            existing = (
                await conn.execute(
                    text("SELECT created_at FROM evo_replays WHERE id = :id"),
                    {"id": value.id},
                )
            ).first()
            if existing is not None:
                previous = row_time(existing._mapping, "created_at")
                if previous is not None:
                    created = previous
            await upsert(
                conn,
                "evo_replays",
                {
                    "id": value.id,
                    "proposal_id": value.proposal_id,
                    "run_id": value.run_id,
                    "status": value.status,
                    "payload": json_text(value),
                    "created_at": time_ptr(created),
                    "updated_at": time_ptr(now),
                },
                is_mysql=self._is_mysql(),
            )

    async def _evo_replays_in_tx(self, conn, proposal_id: str) -> list[models.EvoReplay]:
        rows = (
            await conn.execute(
                text(
                    "SELECT payload FROM evo_replays WHERE proposal_id = :id "
                    "ORDER BY created_at ASC, id ASC"
                ),
                {"id": proposal_id},
            )
        ).fetchall()
        out: list[models.EvoReplay] = []
        for row in rows:
            replay = _decode(row._mapping["payload"], models.EvoReplay)
            if replay is not None:
                out.append(replay)
        return out

    async def evo_replays(self, proposal_id: str) -> list[models.EvoReplay] | None:
        try:
            async with self.engine.connect() as conn:
                return await self._evo_replays_in_tx(conn, proposal_id)
        except Exception:
            return None

    async def evo_replay(self, replay_id: str) -> models.EvoReplay | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT payload FROM evo_replays WHERE id = :id"),
                    {"id": replay_id},
                )
            ).first()
        if row is None:
            return None
        return _decode(row._mapping["payload"], models.EvoReplay)

    async def delete_evo_replays(self, proposal_id: str) -> None:
        if not (proposal_id or "").strip():
            return
        async with self.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM evo_replays WHERE proposal_id = :id"),
                {"id": proposal_id},
            )

    async def evo_replay_overrides(self, replay_id: str) -> models.EvoAssetOverride | None:
        if not (replay_id or "").strip():
            return None
        replay = await self.evo_replay(replay_id)
        if replay is None:
            return None
        return replay.overrides

    # --- versions -----------------------------------------------------------

    async def _append_version(
        self, conn, value: models.AssetVersion, *, keep_created: bool = False
    ) -> models.AssetVersion:
        v = copy.deepcopy(value)
        max_version = (
            await conn.execute(
                text(
                    "SELECT MAX(version) FROM asset_versions "
                    "WHERE asset_kind = :kind AND asset_id = :id"
                ),
                {"kind": v.asset_kind, "id": v.asset_id},
            )
        ).scalar()
        v.version = int(max_version or 0) + 1
        v.hash = content_hash(v.content)
        if not keep_created or _is_zero(v.created_at):
            v.created_at = utc_now()
        await conn.execute(
            text(
                "INSERT INTO asset_versions (asset_kind, asset_id, version, hash, "
                "source, proposal_id, payload, created_at) VALUES "
                "(:kind, :id, :version, :hash, :source, :proposal_id, :payload, :created_at)"
            ),
            {
                "kind": v.asset_kind,
                "id": v.asset_id,
                "version": v.version,
                "hash": v.hash,
                "source": v.source,
                "proposal_id": v.proposal_id,
                "payload": json_text(v),
                "created_at": time_ptr(v.created_at),
            },
        )
        return v

    async def _version_live(
        self, conn, kind: str, asset_id: str, content: str, user_id: int
    ) -> models.AssetVersion:
        latest = await self._latest_asset_version_in_tx(conn, kind, asset_id)
        if latest is not None and latest.hash == content_hash(content):
            return latest
        source = "baseline" if latest is None else "manual"
        return await self._append_version(
            conn,
            models.AssetVersion(
                asset_kind=kind,
                asset_id=asset_id,
                content=content,
                source=source,
                created_by=user_id,
                current=False,
            ),
        )

    async def record_asset_edit(
        self,
        kind: str,
        asset_id: str,
        prev_content: str,
        next_content: str,
        source: str,
        note: str,
        user_id: int,
    ) -> tuple[models.AssetVersion | None, bool]:
        """Snapshot an external (chatbot or manual) body edit.

        Returns ``(saved, recorded)``; invalid inputs or an unchanged body
        return ``(None, False)``.
        """
        if not evolution_domain.valid_evo_asset_kind(kind) or not (asset_id or "").strip():
            return None, False
        if content_hash(prev_content) == content_hash(next_content):
            return None, False
        if source != "chatbot":
            source = "manual"
        state: dict[str, Any] = {"saved": None, "recorded": False}

        async def work(conn) -> None:
            latest = await self._latest_asset_version_in_tx(conn, kind, asset_id)
            if latest is None:
                await self._append_version(
                    conn,
                    models.AssetVersion(
                        asset_kind=kind,
                        asset_id=asset_id,
                        content=prev_content,
                        source="baseline",
                        created_by=user_id,
                        current=False,
                    ),
                )
            elif latest.hash == content_hash(next_content):
                state["saved"] = latest
                return
            saved = await self._append_version(
                conn,
                models.AssetVersion(
                    asset_kind=kind,
                    asset_id=asset_id,
                    content=next_content,
                    source=source,
                    note=evolution_domain.trim_evo_text(note, 200),
                    created_by=user_id,
                    current=False,
                ),
            )
            state["saved"] = saved
            state["recorded"] = True

        await self.asset_tx(kind, asset_id, work)
        return state["saved"], state["recorded"]

    async def release_evo_proposal(
        self,
        expected: models.EvoProposal,
        user_id: int,
        note: str,
        force: bool,
        min_runs: int,
    ) -> models.EvoProposal:
        out = copy.deepcopy(expected)

        async def work(conn) -> None:
            nonlocal out
            current, busy = await self._current_asset_proposal(
                conn, expected.asset_kind, expected.asset_id
            )
            if busy and current is not None and current.id != expected.id:
                raise EvoBusyError()
            p = await self._evo_proposal_in_tx(conn, expected.id, with_replays=False)
            if p is None or p.revision != expected.revision:
                raise EvoStaleError()
            allowed = p.status == "pending" or (
                p.status == "canary"
                and p.canary is not None
                and p.canary.status == "passed"
            )
            if force and p.status == "failed":
                allowed = True
            if (
                not allowed
                or (not force and not p.summary.passed)
                or not (p.candidate_content or "").strip()
            ):
                raise EvoStaleError()
            content, raw = await self._evolution_asset(conn, p.asset_kind, p.asset_id)
            if content_hash(content) != p.base_hash or (
                p.base_catalog_hash != ""
                and content_hash(raw.decode("utf-8", "replace")) != p.base_catalog_hash
            ):
                raise EvoStaleError()
            previous = await self._version_live(conn, p.asset_kind, p.asset_id, content, user_id)
            if p.base_version > 0 and previous.version != p.base_version:
                raise EvoStaleError()
            await self._write_evolution_asset(
                conn, p.asset_kind, p.asset_id, p.candidate_content, raw
            )
            version = await self._append_version(
                conn,
                models.AssetVersion(
                    asset_kind=p.asset_kind,
                    asset_id=p.asset_id,
                    content=p.candidate_content,
                    source="evolution",
                    proposal_id=p.id,
                    note=p.title,
                    created_by=user_id,
                    current=False,
                ),
            )
            now = utc_now()
            if p.canary is not None:
                p.canary.status, p.canary.ended_at = "promoted", now
            p.status, p.released_version, p.decided_by, p.decided_at, p.decision_note = (
                "released",
                version.version,
                user_id,
                now,
                note,
            )
            if force and not p.summary.passed:
                p.decision_note = ("平台管理员强制发布。" + note).strip()
            p.watch = models.EvoWatch(
                version=version.version,
                hash=version.hash,
                prev_version=previous.version,
                prev_hash=previous.hash,
                min_runs=min_runs,
                status="watching",
                started_at=now,
                verdict="发布后观察中",
            )
            await self._write_proposal(conn, p)
            stored = await self._evo_proposal_in_tx(conn, p.id, with_replays=True)
            if stored is not None:
                out = stored

        await self.asset_tx(expected.asset_kind, expected.asset_id, work)
        return out

    async def rollback_evo_asset(
        self,
        kind: str,
        asset_id: str,
        expected_hash: str,
        target_version: int,
        user_id: int,
        note: str,
    ) -> models.AssetVersion:
        state: dict[str, Any] = {"out": None}

        async def work(conn) -> None:
            current, busy = await self._current_asset_proposal(conn, kind, asset_id)
            if busy and current is not None and evolution_domain.evo_proposal_open(current):
                raise EvoBusyError()
            target = await self._asset_version_in_tx(conn, kind, asset_id, target_version)
            if target is None:
                raise EvoStaleError()
            content, raw = await self._evolution_asset(conn, kind, asset_id)
            if content_hash(content) != expected_hash or content_hash(content) == target.hash:
                raise EvoStaleError()
            await self._version_live(conn, kind, asset_id, content, user_id)
            await self._write_evolution_asset(conn, kind, asset_id, target.content, raw)
            out = await self._append_version(
                conn,
                models.AssetVersion(
                    asset_kind=kind,
                    asset_id=asset_id,
                    content=target.content,
                    source="rollback",
                    note=note,
                    created_by=user_id,
                    current=False,
                ),
            )
            rows = (
                await conn.execute(
                    text(
                        "SELECT revision, status, payload FROM evo_proposals "
                        "WHERE asset_kind = :kind AND asset_id = :id AND status = :status"
                    ),
                    {"kind": kind, "id": asset_id, "status": "released"},
                )
            ).fetchall()
            for row in rows:
                p = self._proposal_from_row(row)
                if p is None:
                    raise EvoStaleError()
                watch_active = evolution_domain.evo_watch_active(p.watch)
                if p.released_version <= target.version and not watch_active:
                    continue
                p.status, p.decision_note = "rolled_back", (
                    p.decision_note + "\n已回滚：" + note
                ).strip()
                if watch_active and p.watch is not None:
                    p.watch.status, p.watch.ended_at = "rolled_back", utc_now()
                await self._write_proposal(conn, p)
            state["out"] = out

        await self.asset_tx(kind, asset_id, work)
        return state["out"]

    async def adjust_evo_canary_traffic(
        self, expected: models.EvoProposal, percent: int
    ) -> models.EvoProposal:
        if percent < 1 or percent > 99:
            raise EvoStaleError()
        out = copy.deepcopy(expected)

        async def work(conn) -> None:
            nonlocal out
            current, busy = await self._current_asset_proposal(
                conn, expected.asset_kind, expected.asset_id
            )
            if not busy or current is None or current.id != expected.id:
                raise EvoBusyError()
            p = await self._evo_proposal_in_tx(conn, expected.id, with_replays=False)
            if (
                p is None
                or p.revision != expected.revision
                or p.status != "canary"
                or p.canary is None
                or p.canary.status != "running"
            ):
                raise EvoStaleError()
            content, raw = await self._evolution_asset(conn, p.asset_kind, p.asset_id)
            if content_hash(content) != p.base_hash or (
                p.base_catalog_hash != ""
                and content_hash(raw.decode("utf-8", "replace")) != p.base_catalog_hash
            ):
                raise EvoStaleError()
            if p.base_version > 0:
                latest = await self._latest_asset_version_in_tx(conn, p.asset_kind, p.asset_id)
                if latest is None or latest.version != p.base_version:
                    raise EvoStaleError()
            if p.canary.percent == percent:
                out = await self._with_replays(conn, p)
                return
            p.canary.percent = percent
            await self._write_proposal(conn, p)
            stored = await self._evo_proposal_in_tx(conn, p.id, with_replays=False)
            if stored is not None:
                out = await self._with_replays(conn, stored)

        await self.asset_tx(expected.asset_kind, expected.asset_id, work)
        return out

    async def _with_replays(self, conn, proposal: models.EvoProposal) -> models.EvoProposal:
        proposal.replays = await self._evo_replays_in_tx(conn, proposal.id)
        return proposal

    # --- asset versions -----------------------------------------------------

    def _asset_version_from_row(self, row: Any) -> models.AssetVersion:
        v = _decode(row_get(row._mapping, "payload"), models.AssetVersion) or models.AssetVersion()
        v.asset_kind = row_str(row._mapping, "asset_kind")
        v.asset_id = row_str(row._mapping, "asset_id")
        v.version = row_int(row._mapping, "version")
        v.hash = row_str(row._mapping, "hash")
        v.source = row_str(row._mapping, "source")
        v.proposal_id = row_str(row._mapping, "proposal_id")
        created = row_time(row._mapping, "created_at")
        if created is not None:
            v.created_at = created
        return v

    async def asset_versions(self, kind: str, asset_id: str) -> list[models.AssetVersion]:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT asset_kind, asset_id, version, hash, source, "
                            "proposal_id, payload, created_at FROM asset_versions "
                            "WHERE asset_kind = :kind AND asset_id = :id ORDER BY version DESC"
                        ),
                        {"kind": kind, "id": asset_id},
                    )
                ).fetchall()
        except Exception:
            return []
        return [self._asset_version_from_row(row) for row in rows]

    async def _asset_version_in_tx(
        self, conn, kind: str, asset_id: str, version: int
    ) -> models.AssetVersion | None:
        row = (
            await conn.execute(
                text(
                    "SELECT asset_kind, asset_id, version, hash, source, proposal_id, "
                    "payload, created_at FROM asset_versions "
                    "WHERE asset_kind = :kind AND asset_id = :id AND version = :version"
                ),
                {"kind": kind, "id": asset_id, "version": version},
            )
        ).first()
        if row is None:
            return None
        return self._asset_version_from_row(row)

    async def asset_version(
        self, kind: str, asset_id: str, version: int
    ) -> models.AssetVersion | None:
        async with self.engine.connect() as conn:
            return await self._asset_version_in_tx(conn, kind, asset_id, version)

    async def _latest_asset_version_in_tx(
        self, conn, kind: str, asset_id: str
    ) -> models.AssetVersion | None:
        row = (
            await conn.execute(
                text(
                    "SELECT asset_kind, asset_id, version, hash, source, proposal_id, "
                    "payload, created_at FROM asset_versions "
                    "WHERE asset_kind = :kind AND asset_id = :id "
                    "ORDER BY version DESC LIMIT 1"
                ),
                {"kind": kind, "id": asset_id},
            )
        ).first()
        if row is None:
            return None
        return self._asset_version_from_row(row)

    async def latest_asset_version(
        self, kind: str, asset_id: str
    ) -> models.AssetVersion | None:
        async with self.engine.connect() as conn:
            return await self._latest_asset_version_in_tx(conn, kind, asset_id)

    async def asset_version_by_hash(
        self, kind: str, asset_id: str, digest: str
    ) -> models.AssetVersion | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT asset_kind, asset_id, version, hash, source, proposal_id, "
                        "payload, created_at FROM asset_versions "
                        "WHERE asset_kind = :kind AND asset_id = :id AND hash = :hash "
                        "ORDER BY version DESC LIMIT 1"
                    ),
                    {"kind": kind, "id": asset_id, "hash": digest},
                )
            ).first()
        if row is None:
            return None
        return self._asset_version_from_row(row)

    async def append_asset_version(self, value: models.AssetVersion) -> models.AssetVersion:
        if not evolution_domain.valid_evo_asset_kind(value.asset_kind) or not (
            value.asset_id or ""
        ).strip():
            raise ValueError("asset version needs a valid asset kind and id")
        v = copy.deepcopy(value)
        v.hash = content_hash(v.content)
        v.current = False
        if _is_zero(v.created_at):
            v.created_at = utc_now()

        async def attempt() -> models.AssetVersion:
            async def work(conn) -> models.AssetVersion:
                return await self._append_version(conn, v, keep_created=True)

            return await self._with_tx(work, read_committed=False)

        last: BaseException | None = None
        for _ in range(3):
            try:
                return await attempt()
            except Exception as err:
                last = err
                if not _is_duplicate_error(err):
                    break
        raise RuntimeError(f"asset version write: {last}") from last

    # --- run pins -----------------------------------------------------------

    async def put_run_asset_pins(self, pins: list[models.RunAssetPin]) -> None:
        for pin in pins:
            if pin.run_id == "" or pin.asset_id == "":
                continue
            created = pin.created_at if not _is_zero(pin.created_at) else utc_now()
            async with self.engine.begin() as conn:
                await insert_ignore(
                    conn,
                    "run_asset_pins",
                    {
                        "run_id": pin.run_id,
                        "asset_kind": pin.asset_kind,
                        "asset_id": pin.asset_id,
                        "version": pin.version,
                        "hash": pin.hash,
                        "created_at": time_ptr(created),
                    },
                    is_mysql=self._is_mysql(),
                )

    def _pin_from_row(self, row: Any) -> models.RunAssetPin:
        pin = models.RunAssetPin(
            run_id=row_str(row._mapping, "run_id"),
            asset_kind=row_str(row._mapping, "asset_kind"),
            asset_id=row_str(row._mapping, "asset_id"),
            version=row_int(row._mapping, "version"),
            hash=row_str(row._mapping, "hash"),
        )
        created = row_time(row._mapping, "created_at")
        if created is not None:
            pin.created_at = created
        return pin

    async def run_asset_pins(self, run_id: str) -> list[models.RunAssetPin]:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT run_id, asset_kind, asset_id, version, hash, "
                            "created_at FROM run_asset_pins WHERE run_id = :id"
                        ),
                        {"id": run_id},
                    )
                ).fetchall()
        except Exception:
            return []
        out = [self._pin_from_row(row) for row in rows]
        out.sort(key=lambda pin: (pin.asset_kind, pin.asset_id))
        return out

    async def run_ids_pinned_to(
        self,
        kind: str,
        asset_id: str,
        since: dt.datetime | None,
        limit: int,
    ) -> list[str] | None:
        sql = "SELECT run_id FROM run_asset_pins WHERE asset_kind = :kind AND asset_id = :id"
        params: dict[str, Any] = {"kind": kind, "id": asset_id}
        if not _is_zero(since):
            sql += " AND created_at >= :since"
            params["since"] = time_ptr(since)
        if limit <= 0:
            limit = 200
        sql += f" ORDER BY created_at DESC LIMIT {int(limit)}"
        try:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text(sql), params)).fetchall()
        except Exception:
            return None
        return [row_str(row._mapping, "run_id") for row in rows]

    async def asset_pins_between(
        self,
        kind: str,
        asset_id: str,
        since: dt.datetime | None,
        until: dt.datetime | None,
        limit: int,
    ) -> list[models.RunAssetPin] | None:
        sql = (
            "SELECT run_id, asset_kind, asset_id, version, hash, created_at "
            "FROM run_asset_pins WHERE asset_kind = :kind AND asset_id = :id"
        )
        params: dict[str, Any] = {"kind": kind, "id": asset_id}
        if not _is_zero(since):
            sql += " AND created_at >= :since"
            params["since"] = time_ptr(since)
        if not _is_zero(until):
            sql += " AND created_at < :until"
            params["until"] = time_ptr(until)
        if limit <= 0 or limit > 1000:
            limit = 200
        sql += f" ORDER BY created_at DESC LIMIT {int(limit)}"
        try:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text(sql), params)).fetchall()
        except Exception:
            return None
        return [self._pin_from_row(row) for row in rows]

    # --- signals & samples --------------------------------------------------

    async def add_evo_signal(self, signal: models.EvoSignal) -> None:
        signal = copy.deepcopy(signal)
        if not (signal.id or "").strip() or not (signal.run_id or "").strip():
            raise ValueError("signal needs id and run id")
        if _is_zero(signal.created_at):
            signal.created_at = utc_now()
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "evo_signals",
                {
                    "id": signal.id,
                    "project_id": signal.project_id,
                    "run_id": signal.run_id,
                    "kind": signal.kind,
                    "payload": json_text(signal),
                    "created_at": time_ptr(signal.created_at),
                },
                is_mysql=self._is_mysql(),
            )

    async def evo_signals(
        self, project_id: str, since: dt.datetime | None
    ) -> list[models.EvoSignal]:
        sql = "SELECT payload FROM evo_signals WHERE project_id = :project"
        params: dict[str, Any] = {"project": project_id}
        if not _is_zero(since):
            sql += " AND created_at >= :since"
            params["since"] = time_ptr(since)
        sql += " ORDER BY created_at DESC LIMIT 500"
        try:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text(sql), params)).fetchall()
        except Exception:
            return []
        out: list[models.EvoSignal] = []
        for row in rows:
            signal = _decode(row._mapping["payload"], models.EvoSignal)
            if signal is not None:
                out.append(signal)
        return out

    async def put_evo_sample(self, sample: models.EvoSample) -> None:
        sample = copy.deepcopy(sample)
        if not (sample.project_id or "").strip() or not (sample.run_id or "").strip():
            raise ValueError("sample needs project id and run id")
        if _is_zero(sample.created_at):
            sample.created_at = utc_now()
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "evo_samples",
                {
                    "project_id": sample.project_id,
                    "run_id": sample.run_id,
                    "payload": json_text(sample),
                    "created_at": time_ptr(sample.created_at),
                },
                is_mysql=self._is_mysql(),
            )

    async def delete_evo_sample(self, project_id: str, run_id: str) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM evo_samples WHERE project_id = :project AND run_id = :run"
                ),
                {"project": project_id, "run": run_id},
            )

    async def evo_samples(self, project_id: str) -> list[models.EvoSample]:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT payload FROM evo_samples WHERE project_id = :project "
                            "ORDER BY created_at DESC LIMIT 200"
                        ),
                        {"project": project_id},
                    )
                ).fetchall()
        except Exception:
            return []
        out: list[models.EvoSample] = []
        for row in rows:
            sample = _decode(row._mapping["payload"], models.EvoSample)
            if sample is not None:
                out.append(sample)
        return out

    # --- per-SOP evolution policies ----------------------------------------

    async def evo_sop_policy_stored(
        self, project_id: str, workflow_id: str
    ) -> models.EvoSOPPolicy | None:
        project_id = (project_id or "").strip()
        workflow_id = (workflow_id or "").strip()
        if not project_id or not workflow_id:
            return None
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT project_id, workflow_id, payload FROM evo_sop_policies "
                        "WHERE project_id = :project AND workflow_id = :workflow"
                    ),
                    {"project": project_id, "workflow": workflow_id},
                )
            ).first()
        if row is None:
            return None
        policy = _decode(row._mapping["payload"], models.EvoSOPPolicy)
        if policy is None:
            return None
        policy.project_id = row_str(row._mapping, "project_id")
        policy.workflow_id = row_str(row._mapping, "workflow_id")
        if policy.batch_size <= 0:
            policy.batch_size = 10
        return policy

    async def evo_sop_policy(self, project_id: str, workflow_id: str) -> models.EvoSOPPolicy:
        stored = await self.evo_sop_policy_stored(project_id, workflow_id)
        if stored is not None:
            return stored
        return evolution_domain.default_evo_sop_policy(project_id, workflow_id)

    async def put_evo_sop_policy(self, policy: models.EvoSOPPolicy) -> None:
        p = copy.deepcopy(policy)
        p.workflow_id = (p.workflow_id or "").strip()
        p.project_id = (p.project_id or "").strip()
        if not p.workflow_id or not p.project_id:
            raise ValueError("sop policy needs project id and workflow id")
        if p.batch_size <= 0:
            p.batch_size = 10
        if _is_zero(p.updated_at):
            p.updated_at = utc_now()
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "evo_sop_policies",
                {
                    "workflow_id": p.workflow_id,
                    "project_id": p.project_id,
                    "payload": json_text(p),
                    "updated_at": time_ptr(p.updated_at),
                },
                is_mysql=self._is_mysql(),
            )

    async def evo_sop_policies(self, project_id: str) -> dict[str, models.EvoSOPPolicy]:
        out: dict[str, models.EvoSOPPolicy] = {}
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT project_id, workflow_id, payload FROM evo_sop_policies "
                            "WHERE project_id = :project"
                        ),
                        {"project": (project_id or "").strip()},
                    )
                ).fetchall()
        except Exception:
            return out
        for row in rows:
            policy = _decode(row._mapping["payload"], models.EvoSOPPolicy)
            if policy is None:
                continue
            policy.workflow_id = row_str(row._mapping, "workflow_id")
            policy.project_id = row_str(row._mapping, "project_id")
            if policy.batch_size <= 0:
                policy.batch_size = 10
            out[policy.workflow_id] = policy
        return out

    async def all_enabled_evo_sop_policies(self) -> list[models.EvoSOPPolicy] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text("SELECT project_id, workflow_id, payload FROM evo_sop_policies")
                    )
                ).fetchall()
        except Exception:
            return None
        out: list[models.EvoSOPPolicy] = []
        for row in rows:
            policy = _decode(row._mapping["payload"], models.EvoSOPPolicy)
            if policy is None or not policy.enabled:
                continue
            workflow_id = row_str(row._mapping, "workflow_id")
            project_id = row_str(row._mapping, "project_id")
            if not workflow_id.strip() or not project_id.strip():
                continue
            policy.workflow_id = workflow_id
            policy.project_id = project_id
            if policy.batch_size <= 0:
                policy.batch_size = 10
            out.append(policy)
        return out


__all__ = [
    "EvoBusyError",
    "EvoParallelError",
    "EvoStaleError",
    "EvolutionRepo",
]