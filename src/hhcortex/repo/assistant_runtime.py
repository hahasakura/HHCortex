"""Assistant generations, approvals, replies, preferences and reads."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import bindparam, text

from hhcortex.domain import assistant_diagnostics as diagnostics_rules
from hhcortex.domain import models
from hhcortex.domain.assistant import effective_approval_review_mode
from hhcortex.domain.constants import AssistantModePlatform, AssistantModeWorkspace

from ._db import (
    json_text,
    time_ptr,
    upsert,
    upsert_columns,
    utc_now,
)
from ._rows import (
    row_bool,
    row_get,
    row_int,
    row_str,
    row_time,
)
from .assistant import (
    AssistantSessionProjectChangedError,
    assistant_record_id,
    encode_assistant_session,
    is_zero_time,
)

ASSISTANT_HEARTBEAT_TIMEOUT = dt.timedelta(seconds=45)
_ASSISTANT_HEARTBEAT_TIMEOUT_US = 45_000_000
_ASSISTANT_GENERATION_ENDED_MESSAGE = "生成已结束或不存在"
_ASSISTANT_REPLY_NOT_FOUND_MESSAGE = "对话不存在或还没有回复"
_ASSISTANT_INTERRUPTED_ERROR = "服务端生成已中断，请检查已执行操作后重试"
_ASSISTANT_INTERRUPTED_SUGGESTION = "检查已执行操作后再重试；可下载诊断信息交给管理员排查。"
_ASSISTANT_CHECKPOINT_LOST_MESSAGE = "超过 45 秒未收到运行实例心跳，生成已中断"


class AssistantGenerationEndedError(ValueError):
    """Error raised when an assistant generation has ended."""

    def __init__(self) -> None:
        super().__init__(_ASSISTANT_GENERATION_ENDED_MESSAGE)


class AssistantReplyNotFoundError(LookupError):
    """Assistant reply not found error."""

    def __init__(self) -> None:
        super().__init__(_ASSISTANT_REPLY_NOT_FOUND_MESSAGE)


class _AssistantRecordNotFoundError(LookupError):
    """Stand-in for ``gorm.ErrRecordNotFound`` on locked row lookups."""

    def __init__(self) -> None:
        super().__init__("record not found")


@dataclass
class AssistantGenerationLease:
    """The workspace lease a reaped turn held."""

    run_id: str = ""
    token: str = ""


@dataclass
class AssistantGenerationState:
    """The latest reply of a conversation as the history list shows it."""

    id: str = ""
    status: str = ""
    finished_at: dt.datetime | None = None
    seen: bool = False
    stale: bool = False


@dataclass
class AssistantPreferencesKeep:
    """Stored settings a save leaves as they are."""

    skills: bool = False
    memory_enabled: bool = False
    memory: bool = False


@dataclass
class _NativeApprovalState:
    """Public approval state plus private fields."""

    approval: models.AssistantNativeApproval = field(
        default_factory=models.AssistantNativeApproval
    )
    phase: str = ""
    input_digest: str = ""

    def to_wire(self) -> dict[str, Any]:
        wire = self.approval.to_wire()
        wire["phase"] = self.phase
        wire["inputDigest"] = self.input_digest
        return wire

    @classmethod
    def from_wire(cls, data: Any) -> _NativeApprovalState:
        approval = models.AssistantNativeApproval.from_wire(data)
        digest = ""
        phase = ""
        if isinstance(data, dict):
            raw_digest = data.get("inputDigest")
            if isinstance(raw_digest, str):
                digest = raw_digest
            raw_phase = data.get("phase")
            if isinstance(raw_phase, str):
                phase = raw_phase
        approval.input_digest = digest
        return cls(approval=approval, phase=phase, input_digest=digest)


@dataclass
class _AssistantGenerationPayload:
    """Public generation snapshot plus private state."""

    generation: models.AssistantGeneration = field(
        default_factory=models.AssistantGeneration
    )
    native_approvals: list[_NativeApprovalState] = field(default_factory=list)
    steering_closed: bool = False

    def to_wire(self) -> dict[str, Any]:
        wire = self.generation.to_wire()
        if self.native_approvals:
            wire["nativeApprovals"] = [item.to_wire() for item in self.native_approvals]
        if self.steering_closed:
            wire["steeringClosed"] = True
        return wire

    @classmethod
    def from_payload(cls, raw: Any) -> _AssistantGenerationPayload:
        data: Any = raw
        if isinstance(raw, bytes | bytearray):
            raw = bytes(raw).decode("utf-8", "replace")
        if isinstance(raw, str):
            try:
                data = json.loads(raw) if raw.strip() else {}
            except ValueError:
                data = {}
        if not isinstance(data, dict):
            data = {}
        try:
            generation = models.AssistantGeneration.from_wire(data)
        except (TypeError, ValueError, KeyError, AttributeError):
            generation = models.AssistantGeneration()
        approvals: list[_NativeApprovalState] = []
        raw_approvals = data.get("nativeApprovals")
        if isinstance(raw_approvals, list):
            for entry in raw_approvals:
                try:
                    approvals.append(_NativeApprovalState.from_wire(entry))
                except (TypeError, ValueError, KeyError, AttributeError):
                    continue
        steering_closed = False
        raw_closed = data.get("steeringClosed")
        if isinstance(raw_closed, bool):
            steering_closed = raw_closed
        return cls(
            generation=generation,
            native_approvals=approvals,
            steering_closed=steering_closed,
        )


@dataclass
class _AssistantGenerationRow:
    session_id: str = ""
    user_id: int = 0
    generation_id: str = ""
    status: str = ""
    cancel_requested: bool = False
    payload: Any = None
    updated_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None
    workspace_run_id: str = ""
    workspace_lease: str = ""

    @property
    def expired(self) -> bool:
        return is_zero_time(self.updated_at)


_ASSISTANT_GENERATION_COLUMNS = (
    "session_id, user_id, generation_id, status, cancel_requested, payload, "
    "updated_at, finished_at, workspace_run_id, workspace_lease"
)


def _generation_row(row) -> _AssistantGenerationRow:
    mapping = row._mapping if hasattr(row, "_mapping") else row
    return _AssistantGenerationRow(
        session_id=row_str(mapping, "session_id"),
        user_id=row_int(mapping, "user_id"),
        generation_id=row_str(mapping, "generation_id"),
        status=row_str(mapping, "status"),
        cancel_requested=row_bool(mapping, "cancel_requested"),
        payload=row_get(mapping, "payload"),
        updated_at=row_time(mapping, "updated_at"),
        finished_at=row_time(mapping, "finished_at"),
        workspace_run_id=row_str(mapping, "workspace_run_id"),
        workspace_lease=row_str(mapping, "workspace_lease"),
    )


def _generation_from_row(row: _AssistantGenerationRow) -> models.AssistantGeneration:
    """Decode a generation payload plus runtime row columns."""
    payload = _AssistantGenerationPayload.from_payload(row.payload)
    generation = payload.generation
    generation.user_id = row.user_id
    generation.status = row.status
    generation.cancel_requested = row.cancel_requested
    generation.updated_at = row.updated_at
    return generation


def _decode_generation_payload(row: _AssistantGenerationRow) -> _AssistantGenerationPayload:
    return _AssistantGenerationPayload.from_payload(row.payload)


def _json_wire(value: Any) -> Any:
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    if isinstance(value, list | tuple):
        return [_json_wire(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_wire(item) for key, item in value.items()}
    return value


def _raw_json_bytes(value: Any) -> bytes | None:
    """Raw JSON bytes of a raw message field; ``None`` when invalid."""
    if value is None:
        return None
    if isinstance(value, bytes | bytearray):
        raw = bytes(value)
        try:
            raw.decode("utf-8")
            json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        return raw
    if isinstance(value, str):
        try:
            json.loads(value)
        except ValueError:
            return None
        return value.encode("utf-8")
    try:
        return json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError):
        return None


def _raw_message_wire(message: models.AssistantMessage) -> bytes:
    return json.dumps(
        message.to_wire(), ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _messages_prefix_equal(
    old_messages: list[models.AssistantMessage],
    next_messages: list[models.AssistantMessage],
) -> bool:
    if len(next_messages) < len(old_messages):
        return False
    for index, message in enumerate(old_messages):
        try:
            if _raw_message_wire(message) != _raw_message_wire(next_messages[index]):
                return False
        except (TypeError, ValueError):
            return False
    return True


def _trim(raw: str | None) -> str:
    return (raw or "").strip()


def initial_generation_diagnostics(
    generation: models.AssistantGeneration,
) -> models.AssistantDiagnostics:
    """Initial assistant diagnostics payload."""
    return models.AssistantDiagnostics(
        version=2,
        generation_id=generation.id,
        session_id=generation.session_id,
        status=generation.status,
        started_at=generation.started_at,
        updated_at=utc_now(),
        failure=generation.failure,
        attempts=[],
    )


async def checkpoint_assistant_diagnostics(
    conn,
    generation: models.AssistantGeneration,
    reports: list[models.AssistantDiagnostics] | None = None,
    *,
    is_mysql: bool = False,
) -> None:
    """Checkpoint assistant diagnostics inside an existing transaction."""
    now = utc_now()
    if reports:
        report = copy.deepcopy(reports[0])
        report.last_checkpoint_at = now
        report.generation_id, report.session_id = generation.id, generation.session_id
        report.status, report.failure, report.updated_at = (
            generation.status,
            generation.failure,
            now,
        )
        diagnostics_rules.analyze_assistant_diagnostics(report)
        await upsert_columns(
            conn,
            "assistant_diagnostics",
            {
                "generation_id": generation.id,
                "session_id": generation.session_id,
                "user_id": generation.user_id,
                "payload": json_text(report),
                "updated_at": time_ptr(now),
            },
            ["payload", "updated_at"],
            is_mysql=is_mysql,
        )
        return
    row = (
        await conn.execute(
            text(
                "SELECT generation_id, session_id, user_id, payload, updated_at "
                "FROM assistant_diagnostics "
                "WHERE generation_id = :gid AND session_id = :sid AND user_id = :uid "
                "LIMIT 1"
            ),
            {
                "gid": generation.id,
                "sid": generation.session_id,
                "uid": generation.user_id,
            },
        )
    ).first()
    report = initial_generation_diagnostics(generation)
    if row is not None:
        mapping = row._mapping
        raw_payload = row_get(mapping, "payload")
        if raw_payload is not None:
            try:
                decoded_obj = _payload_object(raw_payload)
            except (TypeError, ValueError):
                decoded_obj = None
            if isinstance(decoded_obj, dict):
                merged = report.to_wire()
                merged.update(decoded_obj)
                try:
                    decoded = models.AssistantDiagnostics.from_wire(merged)
                except (TypeError, ValueError, KeyError, AttributeError):
                    decoded = None
                if decoded is not None:
                    report = decoded
        row_updated = row_time(mapping, "updated_at")
        if report.last_checkpoint_at is None and not is_zero_time(row_updated):
            report.last_checkpoint_at = row_updated
    if generation.status == "interrupted" and report.termination is None:
        report.termination = models.AssistantDiagnosticTermination(
            at=now,
            code="CHECKPOINT_LOST",
            source="platform",
            message=_ASSISTANT_CHECKPOINT_LOST_MESSAGE,
        )
        seq = len(report.timeline) + 1
        if report.timeline and report.timeline[-1].sequence >= seq:
            seq = report.timeline[-1].sequence + 1
        report.timeline.append(
            models.AssistantDiagnosticEvent(
                at=now,
                sequence=seq,
                source="platform",
                kind="generation.termination",
                code="CHECKPOINT_LOST",
                message=report.termination.message,
            )
        )
    report.generation_id, report.session_id = generation.id, generation.session_id
    report.status, report.failure, report.updated_at = (
        generation.status,
        generation.failure,
        now,
    )
    diagnostics_rules.analyze_assistant_diagnostics(report)
    if row is None:
        await upsert(
            conn,
            "assistant_diagnostics",
            {
                "generation_id": generation.id,
                "session_id": generation.session_id,
                "user_id": generation.user_id,
                "payload": json_text(report),
                "updated_at": time_ptr(now),
            },
            is_mysql=is_mysql,
        )
        return
    await conn.execute(
        text(
            "UPDATE assistant_diagnostics SET payload = :payload, updated_at = :updated "
            "WHERE generation_id = :gid"
        ),
        {
            "payload": json_text(report),
            "updated": time_ptr(now),
            "gid": generation.id,
        },
    )


def _payload_object(raw: Any) -> Any:
    if raw is None:
        return None
    if isinstance(raw, dict | list):
        return raw
    if isinstance(raw, bytes | bytearray):
        raw = bytes(raw).decode("utf-8", "replace")
    return json.loads(raw)


def _stale_running_report(
    report: models.AssistantDiagnostics,
    row_updated_at: dt.datetime | None,
    now: dt.datetime,
) -> bool:
    if report.status != "running" or is_zero_time(row_updated_at):
        return False
    return now - row_updated_at > ASSISTANT_HEARTBEAT_TIMEOUT


def _mark_report_checkpoint_lost(
    report: models.AssistantDiagnostics,
    row_updated_at: dt.datetime | None,
    now: dt.datetime,
) -> None:
    report.status = "interrupted"
    if report.last_checkpoint_at is None:
        report.last_checkpoint_at = row_updated_at
    if report.termination is None:
        report.termination = models.AssistantDiagnosticTermination(
            at=now,
            code="CHECKPOINT_LOST",
            source="platform",
            message=_ASSISTANT_CHECKPOINT_LOST_MESSAGE,
        )
    if report.failure is None:
        report.failure = models.AssistantFailure(
            code="EXECUTION_INTERRUPTED",
            phase="server",
            message=_ASSISTANT_INTERRUPTED_ERROR,
            suggestion=_ASSISTANT_INTERRUPTED_SUGGESTION,
        )


def _float_time(value: dt.datetime | None) -> float:
    if is_zero_time(value):
        return 0.0
    assert value is not None
    if value.tzinfo is not None:
        value = value.astimezone(dt.UTC).replace(tzinfo=None)
    return (value - dt.datetime(1970, 1, 1)).total_seconds()


def _seconds_between(later: dt.datetime | None, earlier: dt.datetime | None) -> float:
    if is_zero_time(later) or is_zero_time(earlier):
        return 0.0
    return _float_time(later) - _float_time(earlier)


def _time_from_unix_seconds(value: float) -> dt.datetime:
    return dt.datetime(1970, 1, 1) + dt.timedelta(seconds=value)


def _mysql_datetime_from_epoch_micros(value: Any) -> dt.datetime | None:
    """Decode asyncmy's ``SELECT UTC_TIMESTAMP(3)`` result (``datetime`` or int)."""
    if isinstance(value, dt.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(dt.UTC).replace(tzinfo=None)
        return None if is_zero_time(value) else value
    if isinstance(value, str):
        try:
            parsed = dt.datetime.fromisoformat(value.strip())
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(dt.UTC).replace(tzinfo=None)
        return None if is_zero_time(parsed) else parsed
    if isinstance(value, int | float) and not isinstance(value, bool):
        micros = value / 1_000_000 if abs(value) > 10**11 else float(value)
        return _time_from_unix_seconds(micros)
    return None


# ---------------------------------------------------------------------------
# generations


class AssistantRuntimeMixin:
    """Assistant generation, approval, reply, preference and read repository helpers."""

    def _is_mysql(self) -> bool:  # pragma: no cover - overridden by AssistantRepo
        return self.engine.dialect.name == "mysql"

    def _lock_clause(self) -> str:  # pragma: no cover - overridden by AssistantRepo
        return " FOR UPDATE" if self._is_mysql() else ""

    async def _heartbeat_now(self, conn) -> tuple[dt.datetime | None, bool]:
        """Clock used to measure a heartbeat's age."""
        if not self._is_mysql():
            return utc_now(), True
        try:
            row = (
                await conn.execute(text("SELECT UTC_TIMESTAMP(3) AS now"))
            ).first()
        except Exception:
            return None, False
        if row is None:
            return None, False
        mapping = row._mapping if hasattr(row, "_mapping") else row
        now = _mysql_datetime_from_epoch_micros(mapping["now"])
        if now is None:
            return None, False
        return now, True

    async def _heartbeat_late(self, conn, updated_at: dt.datetime | None) -> bool:
        now, ok = await self._heartbeat_now(conn)
        return ok and now is not None and _seconds_between(now, updated_at) > 45

    def _late_heartbeat_sql(self) -> str:
        if not self._is_mysql():
            return ""
        return (
            " AND updated_at < UTC_TIMESTAMP(3) - INTERVAL "
            f"{_ASSISTANT_HEARTBEAT_TIMEOUT_US} MICROSECOND"
        )

    def _generation_clock_sql(self) -> tuple[str, str]:
        """SQL expression for the commit-time heartbeat clock plus its bind name."""
        if self._is_mysql():
            return "UTC_TIMESTAMP(3)", ""
        return ":clock", "clock"

    async def _load_assistant_generation(
        self, user_id: int, session_id: str
    ) -> _AssistantGenerationRow | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {_ASSISTANT_GENERATION_COLUMNS} "
                        "FROM assistant_generations "
                        "WHERE session_id = :sid AND user_id = :uid LIMIT 1"
                    ),
                    {"sid": session_id, "uid": user_id},
                )
            ).first()
        return None if row is None else _generation_row(row)

    async def _lock_running_generation(
        self, conn, user_id: int, session_id: str, generation_id: str
    ) -> _AssistantGenerationRow | None:
        row = (
            await conn.execute(
                text(
                    f"SELECT {_ASSISTANT_GENERATION_COLUMNS} "
                    "FROM assistant_generations "
                    "WHERE session_id = :sid AND user_id = :uid "
                    "AND generation_id = :gid AND status = 'running'"
                    + self._lock_clause()
                ),
                {"sid": session_id, "uid": user_id, "gid": generation_id},
            )
        ).first()
        return None if row is None else _generation_row(row)

    async def peek_assistant_generation(
        self, user_id: int, session_id: str
    ) -> models.AssistantGeneration | None:
        """Read the latest turn without declaring a late heartbeat dead."""
        row = await self._load_assistant_generation(user_id, session_id)
        if row is None:
            return None
        return _generation_from_row(row)

    async def completed_assistant_generation(
        self, user_id: int, session_id: str, generation_id: str
    ) -> tuple[models.AssistantGeneration | None, dt.datetime | None]:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT g.session_id, g.user_id, g.generation_id, g.status, "
                        "g.cancel_requested, g.updated_at, "
                        "JSON_REMOVE(g.payload, '$.events', '$.stream', '$.reply') AS payload, "
                        "s.updated_at AS session_updated_at "
                        "FROM assistant_generations AS g "
                        "JOIN assistant_sessions AS s "
                        "ON s.id = g.session_id AND s.user_id = g.user_id "
                        "WHERE g.session_id = :sid AND g.user_id = :uid "
                        "AND g.generation_id = :gid AND g.status = 'completed' "
                        "LIMIT 1"
                    ),
                    {"sid": session_id, "uid": user_id, "gid": generation_id},
                )
            ).first()
        if row is None:
            return None, None
        mapping = row._mapping
        generation = _generation_from_row(_generation_row(row))
        generation.events = []
        generation.stream = None
        generation.reply = None
        return generation, row_time(mapping, "session_updated_at")

    async def assistant_generation(
        self, user_id: int, session_id: str
    ) -> models.AssistantGeneration | None:
        generation, _ = await self.reap_assistant_generation(user_id, session_id)
        return generation

    async def reap_assistant_generation(
        self, user_id: int, session_id: str
    ) -> tuple[models.AssistantGeneration | None, AssistantGenerationLease | None]:
        row = await self._load_assistant_generation(user_id, session_id)
        if row is None:
            return None, None
        lease: AssistantGenerationLease | None = None
        if row.status == "running":
            async with self.engine.connect() as conn:
                late = await self._heartbeat_late(conn, row.updated_at)
            if late:
                generation = _generation_from_row(row)
                generation.status = "interrupted"
                generation.error = _ASSISTANT_INTERRUPTED_ERROR
                generation.failure = models.AssistantFailure(
                    code="EXECUTION_INTERRUPTED",
                    phase="server",
                    message=generation.error,
                    suggestion=_ASSISTANT_INTERRUPTED_SUGGESTION,
                )
                try:
                    async with self._write_tx() as conn:
                        clock_sql, clock_name = self._generation_clock_sql()
                        params: dict[str, Any] = {
                            "status": generation.status,
                            "payload": json_text(generation),
                            "sid": session_id,
                            "gid": row.generation_id,
                            "updated": time_ptr(row.updated_at),
                        }
                        if clock_name:
                            params[clock_name] = time_ptr(utc_now())
                        result = await conn.execute(
                            text(
                                "UPDATE assistant_generations SET status = :status, "
                                f"payload = :payload, updated_at = {clock_sql} "
                                "WHERE session_id = :sid AND generation_id = :gid "
                                "AND status = 'running' AND updated_at = :updated"
                                + self._late_heartbeat_sql()
                            ),
                            params,
                        )
                        if (result.rowcount or 0) == 1:
                            await checkpoint_assistant_diagnostics(
                                conn, generation, None, is_mysql=self._is_mysql()
                            )
                            lease = AssistantGenerationLease(
                                run_id=row.workspace_run_id,
                                token=row.workspace_lease,
                            )
                except Exception:
                    lease = None
                reloaded = await self._load_assistant_generation(user_id, session_id)
                if reloaded is None:
                    return None, None
                row = reloaded
        return _generation_from_row(row), lease

    async def record_assistant_generation_workspace_lease(
        self,
        user_id: int,
        session_id: str,
        generation_id: str,
        run_id: str,
        token: str,
    ) -> None:
        async with self._write_tx() as conn:
            await conn.execute(
                text(
                    "UPDATE assistant_generations SET workspace_run_id = :run, "
                    "workspace_lease = :token WHERE session_id = :sid "
                    "AND user_id = :uid AND generation_id = :gid "
                    "AND status = 'running'"
                ),
                {
                    "run": run_id,
                    "token": token,
                    "sid": session_id,
                    "uid": user_id,
                    "gid": generation_id,
                },
            )

    async def begin_assistant_generation(
        self,
        generation: models.AssistantGeneration,
        pending: models.AssistantSession | None = None,
    ) -> None:
        g = generation

        async def attempt() -> None:
            async with self._write_tx() as conn:
                session_row = (
                    await conn.execute(
                        text(
                            "SELECT id, user_id, project_id, title, model, source, "
                            "task_id, payload, created_at, updated_at "
                            "FROM assistant_sessions WHERE id = :sid"
                            + self._lock_clause()
                        ),
                        {"sid": g.session_id},
                    )
                ).first()
                if (
                    session_row is not None
                    and row_int(session_row._mapping, "user_id") != g.user_id
                ):
                    raise ValueError("无权访问会话")
                if pending is not None:
                    next_session = copy.deepcopy(pending)
                    next_session.execution_target_locked = True
                    next_session.title_edited = False
                    if session_row is not None:
                        old_session = self._decode_session_row(session_row)
                    else:
                        old_session = models.AssistantSession()
                    if next_session.issue_id != old_session.issue_id:
                        raise ValueError("关联需求已更新，请重新发送")
                    if not _messages_prefix_equal(
                        old_session.messages, next_session.messages
                    ):
                        raise ValueError("会话已更新，请重新打开后发送")
                    await self._put_assistant_session_in_tx(
                        conn, g.user_id, next_session, g.client_request_id
                    )
                elif session_row is not None and row_str(
                    session_row._mapping, "id"
                ) != "":
                    item = self._decode_session_row(session_row)
                    item.execution_target_locked = True
                    await conn.execute(
                        text(
                            "UPDATE assistant_sessions SET payload = :payload "
                            "WHERE id = :id"
                        ),
                        {"payload": encode_assistant_session(item), "id": item.id},
                    )

                old_row = (
                    await conn.execute(
                        text(
                            f"SELECT {_ASSISTANT_GENERATION_COLUMNS} "
                            "FROM assistant_generations WHERE session_id = :sid"
                            + self._lock_clause()
                        ),
                        {"sid": g.session_id},
                    )
                ).first()
                if old_row is not None:
                    old = _generation_row(old_row)
                    if old.user_id != g.user_id:
                        raise ValueError("无权访问会话")
                    if old.status == "running":
                        raise ValueError("此会话正在生成，请等待完成或停止")
                    clock_sql, clock_name = self._generation_clock_sql()
                    params: dict[str, Any] = {
                        "gid": g.id,
                        "payload": json_text(g),
                        "sid": g.session_id,
                    }
                    if clock_name:
                        params[clock_name] = time_ptr(utc_now())
                    await conn.execute(
                        text(
                            "UPDATE assistant_generations SET generation_id = :gid, "
                            "status = 'running', cancel_requested = 0, "
                            "payload = :payload, "
                            f"updated_at = {clock_sql}, finished_at = NULL, "
                            "workspace_run_id = '', workspace_lease = '' "
                            "WHERE session_id = :sid"
                        ),
                        params,
                    )
                    await checkpoint_assistant_diagnostics(
                        conn, g, None, is_mysql=self._is_mysql()
                    )
                    return
                await upsert(
                    conn,
                    "assistant_generations",
                    {
                        "session_id": g.session_id,
                        "user_id": g.user_id,
                        "generation_id": g.id,
                        "status": "running",
                        "cancel_requested": 0,
                        "payload": json_text(g),
                        "updated_at": time_ptr(utc_now()),
                        "finished_at": None,
                        "workspace_run_id": "",
                        "workspace_lease": "",
                    },
                    is_mysql=self._is_mysql(),
                )
                if self._is_mysql():
                    await conn.execute(
                        text(
                            "UPDATE assistant_generations "
                            "SET updated_at = UTC_TIMESTAMP(3) "
                            "WHERE session_id = :sid"
                        ),
                        {"sid": g.session_id},
                    )
                await checkpoint_assistant_diagnostics(
                    conn, g, None, is_mysql=self._is_mysql()
                )

        await self._retry_assistant_deadlock(attempt)

    async def checkpoint_assistant_generation(
        self,
        generation: models.AssistantGeneration,
        diagnostics: models.AssistantDiagnostics
        | list[models.AssistantDiagnostics]
        | None = None,
    ) -> None:
        await self._checkpoint_assistant_generation(
            generation, True, _normalize_diagnostics(diagnostics)
        )

    async def heartbeat_assistant_generation(
        self, generation: models.AssistantGeneration
    ) -> None:
        await self._checkpoint_assistant_generation(generation, False, [])

    async def _checkpoint_assistant_generation(
        self,
        g: models.AssistantGeneration,
        with_diagnostics: bool,
        diagnostics: list[models.AssistantDiagnostics],
    ) -> None:
        async with self._write_tx() as conn:
            row = await self._lock_running_generation(
                conn, g.user_id, g.session_id, g.id
            )
            if row is None:
                raise ValueError("生成状态已变化")
            current = _decode_generation_payload(row)
            prior_payload = (
                json_text(current)
                if g.status == "running" and row.status == "running"
                else None
            )
            next_generation = copy.deepcopy(g)
            if next_generation.steer is None and current.generation.steer is not None:
                next_generation.steer = copy.deepcopy(current.generation.steer)
            current.generation = next_generation
            if next_generation.status != "running" or row.cancel_requested:
                current.native_approvals = []
            now = utc_now()
            next_payload = json_text(current)
            clock_sql, clock_name = self._generation_clock_sql()
            params: dict[str, Any] = {"sid": row.session_id}
            if clock_name:
                params[clock_name] = time_ptr(now)
            sets = [f"updated_at = {clock_sql}"]
            if (
                next_generation.status != "running"
                or row.status != "running"
                or next_payload != prior_payload
            ):
                sets.append("status = :status")
                sets.append("payload = :payload")
                params["status"] = next_generation.status
                params["payload"] = next_payload
            if next_generation.status != "running":
                sets.append("finished_at = :finished_at")
                params["finished_at"] = time_ptr(now)
            result = await conn.execute(
                text(
                    f"UPDATE assistant_generations SET {', '.join(sets)} "
                    "WHERE session_id = :sid"
                ),
                params,
            )
            if (result.rowcount or 0) != 1:
                if next_generation.status != "running":
                    raise ValueError("生成状态已变化")
                again = (
                    await conn.execute(
                        text(
                            "SELECT session_id FROM assistant_generations "
                            "WHERE session_id = :sid AND user_id = :uid "
                            "AND generation_id = :gid AND status = 'running' "
                            "LIMIT 1"
                        ),
                        {"sid": g.session_id, "uid": g.user_id, "gid": g.id},
                    )
                ).first()
                if again is None:
                    raise ValueError("生成状态已变化")
            if not with_diagnostics:
                return
            await checkpoint_assistant_diagnostics(
                conn,
                next_generation,
                diagnostics,
                is_mysql=self._is_mysql(),
            )

    async def close_assistant_generation_steering(
        self, user_id: int, session_id: str, generation_id: str
    ) -> models.AssistantSteer | None:
        steer: models.AssistantSteer | None = None
        async with self._write_tx() as conn:
            row = await self._lock_running_generation(
                conn, user_id, session_id, generation_id
            )
            if row is None:
                raise LookupError("record not found")
            payload = _decode_generation_payload(row)
            steer = payload.generation.steer
            if steer is not None or payload.steering_closed:
                return steer
            payload.steering_closed = True
            clock_sql, clock_name = self._generation_clock_sql()
            params: dict[str, Any] = {
                "payload": json_text(payload),
                "sid": row.session_id,
            }
            if clock_name:
                params[clock_name] = time_ptr(utc_now())
            await conn.execute(
                text(
                    "UPDATE assistant_generations SET payload = :payload, "
                    f"updated_at = {clock_sql} WHERE session_id = :sid"
                ),
                params,
            )
        return steer

    async def steer_assistant_generation(
        self,
        user_id: int,
        session_id: str,
        generation_id: str,
        steer: models.AssistantSteer,
    ) -> None:
        async with self._write_tx() as conn:
            row = await self._lock_running_generation(
                conn, user_id, session_id, generation_id
            )
            if row is None:
                raise AssistantGenerationEndedError()
            payload = _decode_generation_payload(row)
            if payload.generation.steer is not None:
                raise ValueError("本轮已有待处理的引导，请稍后重试")
            if payload.steering_closed:
                raise AssistantGenerationEndedError()
            payload.generation.steer = copy.deepcopy(steer)
            payload.native_approvals = []
            clock_sql, clock_name = self._generation_clock_sql()
            params: dict[str, Any] = {
                "payload": json_text(payload),
                "sid": row.session_id,
            }
            if clock_name:
                params[clock_name] = time_ptr(utc_now())
            await conn.execute(
                text(
                    "UPDATE assistant_generations SET cancel_requested = 1, "
                    f"payload = :payload, updated_at = {clock_sql} "
                    "WHERE session_id = :sid"
                ),
                params,
            )

    async def cancel_assistant_generation(
        self, user_id: int, session_id: str, generation_id: str
    ) -> None:
        async with self._write_tx() as conn:
            result = await conn.execute(
                text(
                    "UPDATE assistant_generations SET cancel_requested = 1 "
                    "WHERE session_id = :sid AND user_id = :uid "
                    "AND generation_id = :gid AND status = 'running'"
                ),
                {"sid": session_id, "uid": user_id, "gid": generation_id},
            )
            if (result.rowcount or 0) != 1:
                raise AssistantGenerationEndedError()

    async def assistant_generation_statuses(
        self, reader_id: int, ids: list[str]
    ) -> dict[str, AssistantGenerationState]:
        out: dict[str, AssistantGenerationState] = {}
        if not ids:
            return out
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT g.session_id, g.generation_id, g.status, "
                            "g.updated_at, g.finished_at, "
                            "r.generation_id AS read_id "
                            "FROM assistant_generations AS g "
                            "LEFT JOIN assistant_session_reads AS r "
                            "ON r.session_id = g.session_id AND r.user_id = :reader "
                            "WHERE g.session_id IN :ids"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"reader": reader_id, "ids": list(ids)},
                    )
                ).fetchall()
                now, clock_ok = await self._heartbeat_now(conn)
        except Exception:
            return {}
        for row in rows:
            mapping = row._mapping
            session_id = row_str(mapping, "session_id")
            generation_id = row_str(mapping, "generation_id")
            status = row_str(mapping, "status")
            updated_at = row_time(mapping, "updated_at")
            stale = (
                status == "running"
                and clock_ok
                and now is not None
                and _seconds_between(now, updated_at) > 45
            )
            if stale:
                status = "interrupted"
            read_id = row_get(mapping, "read_id")
            out[session_id] = AssistantGenerationState(
                id=generation_id,
                status=status,
                finished_at=row_time(mapping, "finished_at"),
                seen=read_id is not None and str(read_id) == generation_id,
                stale=stale,
            )
        return out


# --- native approvals -------------------------------------------------

    async def _native_approval_generation_active(self, conn, row: _AssistantGenerationRow) -> bool:
        if row.status != "running" or row.cancel_requested:
            return False
        return not await self._heartbeat_late(conn, row.updated_at)

    async def _update_native_approvals(
        self,
        owner: int,
        session: str,
        generation: str,
        require_live: bool,
        update,
    ) -> None:
        async with self._write_tx() as conn:
            row_result = (
                await conn.execute(
                    text(
                        f"SELECT {_ASSISTANT_GENERATION_COLUMNS} "
                        "FROM assistant_generations "
                        "WHERE session_id = :sid AND user_id = :uid "
                        "AND generation_id = :gid" + self._lock_clause()
                    ),
                    {"sid": session, "uid": owner, "gid": generation},
                )
            ).first()
            if row_result is None:
                raise ValueError("本轮已结束，审批已失效")
            row = _generation_row(row_result)
            if require_live and not await self._native_approval_generation_active(conn, row):
                raise ValueError("本轮已结束，审批已失效")
            payload = _decode_generation_payload(row)
            update(payload)
            await conn.execute(
                text(
                    "UPDATE assistant_generations SET payload = :payload "
                    "WHERE session_id = :sid"
                ),
                {"payload": json_text(payload), "sid": row.session_id},
            )

    async def create_native_approval(
        self,
        owner: int,
        session: str,
        phase: str,
        item: models.AssistantNativeApproval,
    ) -> None:
        raw_input = _raw_json_bytes(item.input)
        if (
            item.generation_id == ""
            or item.id == ""
            or phase == ""
            or item.actor_id <= 0
            or item.tool == ""
            or raw_input is None
        ):
            raise ValueError("原生工具审批参数无效")
        digest = hashlib.sha256(raw_input).hexdigest()

        def update(payload: _AssistantGenerationPayload) -> None:
            for old in payload.native_approvals:
                if old.approval.id != item.id:
                    continue
                if (
                    old.phase != phase
                    or old.approval.actor_id != item.actor_id
                    or old.approval.tool != item.tool
                    or old.input_digest != digest
                ):
                    raise ValueError("审批调用标识已被其他操作使用")
                return
            entry = copy.deepcopy(item)
            entry.decision = "pending"
            if is_zero_time(entry.created_at):
                entry.created_at = utc_now()
            entry.input_digest = digest
            payload.native_approvals.append(
                _NativeApprovalState(
                    approval=entry, phase=phase, input_digest=digest
                )
            )

        await self._update_native_approvals(
            owner, session, item.generation_id, True, update
        )

    async def native_approval(
        self, owner: int, session: str, approval_id: str
    ) -> models.AssistantNativeApproval | None:
        row = await self._load_assistant_generation(owner, session)
        if row is None:
            return None
        async with self.engine.connect() as conn:
            if not await self._native_approval_generation_active(conn, row):
                return None
        payload = _decode_generation_payload(row)
        for entry in payload.native_approvals:
            if entry.approval.id == approval_id:
                return entry.approval
        return None

    async def pending_native_approvals(
        self, owner: int, session: str
    ) -> list[models.AssistantNativeApproval]:
        out: list[models.AssistantNativeApproval] = []
        row = await self._load_assistant_generation(owner, session)
        if row is None:
            return out
        async with self.engine.connect() as conn:
            if not await self._native_approval_generation_active(conn, row):
                return out
        payload = _decode_generation_payload(row)
        for entry in payload.native_approvals:
            if entry.approval.decision == "pending":
                out.append(entry.approval)
        return out

    async def decide_native_approval(
        self,
        owner: int,
        actor: int,
        session: str,
        approval_id: str,
        decision: str,
    ) -> None:
        if decision not in ("allow", "deny"):
            raise ValueError("无效审批结果")
        row = await self._load_assistant_generation(owner, session)
        if row is None:
            raise ValueError("本轮已结束，审批已失效")

        def update(payload: _AssistantGenerationPayload) -> None:
            for entry in payload.native_approvals:
                item = entry.approval
                if item.id != approval_id or item.actor_id != actor:
                    continue
                if item.decision != "pending" and item.decision != decision:
                    raise ValueError("审批已作出不同决定")
                item.decision = decision
                item.input = None
                return
            raise ValueError("审批已失效或不属于当前发起人")

        await self._update_native_approvals(
            owner, session, row.generation_id, True, update
        )

    async def release_native_approval(
        self,
        owner: int,
        session: str,
        generation: str,
        phase: str,
        approval_id: str,
    ) -> None:
        def update(payload: _AssistantGenerationPayload) -> None:
            payload.native_approvals = [
                entry
                for entry in payload.native_approvals
                if not (entry.phase == phase and entry.approval.id == approval_id)
            ]

        await self._update_native_approvals(owner, session, generation, False, update)

    async def release_native_approvals(
        self,
        owner: int,
        session: str,
        generation: str,
        phase: str,
    ) -> None:
        def update(payload: _AssistantGenerationPayload) -> None:
            payload.native_approvals = [
                entry for entry in payload.native_approvals if entry.phase != phase
            ]

        await self._update_native_approvals(owner, session, generation, False, update)

    # --- replies ----------------------------------------------------------

    async def put_assistant_generation_reply(
        self, owner_id: int, generation_id: str, next_session: models.AssistantSession
    ) -> None:
        await self._commit_generation_transcript(
            owner_id, generation_id, next_session, False
        )

    async def commit_assistant_transcript(
        self, owner_id: int, generation_id: str, next_session: models.AssistantSession
    ) -> None:
        await self._commit_generation_transcript(
            owner_id, generation_id, next_session, True
        )

    async def _commit_generation_transcript(
        self,
        owner_id: int,
        generation_id: str,
        next_session: models.AssistantSession,
        allow_stopped: bool,
    ) -> None:
        async with self._write_tx() as conn:
            session_row = (
                await conn.execute(
                    text(
                        "SELECT id, user_id, project_id, title, model, source, "
                        "task_id, payload, created_at, updated_at "
                        "FROM assistant_sessions "
                        "WHERE id = :sid AND user_id = :uid" + self._lock_clause()
                    ),
                    {"sid": next_session.id, "uid": owner_id},
                )
            ).first()
            if session_row is None:
                raise _AssistantRecordNotFoundError()
            generation_row = (
                await conn.execute(
                    text(
                        f"SELECT {_ASSISTANT_GENERATION_COLUMNS} "
                        "FROM assistant_generations "
                        "WHERE session_id = :sid AND user_id = :uid"
                        + self._lock_clause()
                    ),
                    {"sid": next_session.id, "uid": owner_id},
                )
            ).first()
            if generation_row is None:
                raise _AssistantRecordNotFoundError()
            generation = _generation_row(generation_row)
            if (
                generation.generation_id != generation_id
                or generation.status != "running"
                or (not allow_stopped and generation.cancel_requested)
            ):
                raise ValueError("会话生成已取消或被替代，不能保存旧回复")
            old = self._decode_session_row(session_row)
            if not _messages_prefix_equal(old.messages, next_session.messages):
                raise ValueError("会话已更新，请重新打开")
            next_copy = copy.deepcopy(next_session)
            next_copy.title_edited = False
            await self._put_assistant_session_in_tx(conn, owner_id, next_copy)

    async def append_unfinished_assistant_reply(
        self,
        owner_id: int,
        session_id: str,
        generation_id: str,
        message_count: int,
        message: models.AssistantMessage,
    ) -> bool:
        if message_count <= 0 or generation_id == "":
            return False
        appended = False
        async with self._write_tx() as conn:
            generation_row = (
                await conn.execute(
                    text(
                        f"SELECT {_ASSISTANT_GENERATION_COLUMNS} "
                        "FROM assistant_generations "
                        "WHERE session_id = :sid AND user_id = :uid"
                        + self._lock_clause()
                    ),
                    {"sid": session_id, "uid": owner_id},
                )
            ).first()
            if generation_row is None:
                raise _AssistantRecordNotFoundError()
            generation = _generation_row(generation_row)
            if generation.generation_id != generation_id:
                return False
            session_row = (
                await conn.execute(
                    text(
                        "SELECT id, user_id, project_id, title, model, source, "
                        "task_id, payload, created_at, updated_at "
                        "FROM assistant_sessions "
                        "WHERE id = :sid AND user_id = :uid" + self._lock_clause()
                    ),
                    {"sid": session_id, "uid": owner_id},
                )
            ).first()
            if session_row is None:
                raise _AssistantRecordNotFoundError()
            session = self._decode_session_row(session_row)
            if (
                len(session.messages) != message_count
                or session.messages[message_count - 1].role != "user"
            ):
                return False
            session.messages.append(copy.deepcopy(message))
            session.updated_at = None
            await self._put_assistant_session_in_tx(conn, owner_id, session)
            appended = True
        return appended

    # --- proposals / execution -------------------------------------------

    async def put_assistant_session_if_unchanged(
        self,
        user_id: int,
        next_session: models.AssistantSession,
        expected: models.AssistantSession,
    ) -> None:
        async with self._write_tx() as conn:
            session_row = (
                await conn.execute(
                    text(
                        "SELECT id, user_id, project_id, title, model, source, "
                        "task_id, payload, created_at, updated_at "
                        "FROM assistant_sessions "
                        "WHERE id = :sid AND user_id = :uid" + self._lock_clause()
                    ),
                    {"sid": assistant_record_id(next_session.id), "uid": user_id},
                )
            ).first()
            if session_row is None:
                raise _AssistantRecordNotFoundError()
            old = self._decode_session_row(session_row)
            if (
                not _same_time(old.updated_at, expected.updated_at)
                or _messages_wire(old.messages) != _messages_wire(expected.messages)
            ):
                raise ValueError("会话已更新，请重新打开")
            active = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) AS total FROM assistant_generations "
                        "WHERE session_id = :sid AND status = 'running'"
                    ),
                    {"sid": row_str(session_row._mapping, "id")},
                )
            ).first()
            if active is not None and row_int(active._mapping, "total") > 0:
                raise ValueError("生成期间不能改写会话")
            next_copy = copy.deepcopy(next_session)
            next_copy.updated_at = None
            next_copy.title_edited = False
            await self._put_assistant_session_in_tx(conn, user_id, next_copy)

    async def set_assistant_runtime_mode(
        self,
        user_id: int,
        session_id: str,
        project_id: str,
        mode: str,
        generation_id: str = "",
    ) -> None:
        if mode not in (AssistantModePlatform, AssistantModeWorkspace):
            raise ValueError("无效的会话模式")
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, user_id, project_id, title, model, source, "
                        "task_id, payload, created_at, updated_at "
                        "FROM assistant_sessions "
                        "WHERE id = :sid AND user_id = :uid" + self._lock_clause()
                    ),
                    {"sid": assistant_record_id(session_id), "uid": user_id},
                )
            ).first()
            if row is None:
                raise _AssistantRecordNotFoundError()
            item = self._decode_session_row(row)
            active_row = (
                await conn.execute(
                    text(
                        f"SELECT {_ASSISTANT_GENERATION_COLUMNS} "
                        "FROM assistant_generations "
                        "WHERE session_id = :sid AND status = 'running' LIMIT 1"
                    ),
                    {"sid": row_str(row._mapping, "id")},
                )
            ).first()
            if active_row is not None:
                active = _generation_row(active_row)
                if (
                    generation_id == ""
                    or active.generation_id != generation_id
                    or active.cancel_requested
                ):
                    raise ValueError("请先停止当前生成再切换模式")
            if _trim(item.project_id) != _trim(project_id):
                raise AssistantSessionProjectChangedError()
            if (
                mode == AssistantModeWorkspace
                and item.workspace_run_id == ""
                and item.run_id == ""
            ):
                raise ValueError("请先打开工作区")
            item.runtime_mode = mode
            await conn.execute(
                text(
                    "UPDATE assistant_sessions SET payload = :payload "
                    "WHERE id = :id AND user_id = :uid"
                ),
                {
                    "payload": encode_assistant_session(item),
                    "id": row_str(row._mapping, "id"),
                    "uid": user_id,
                },
            )

    # --- diagnostics ------------------------------------------------------

    async def assistant_diagnostics(
        self, user_id: int, session_id: str, generation_id: str
    ) -> models.AssistantDiagnostics | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT generation_id, session_id, user_id, payload, updated_at "
                        "FROM assistant_diagnostics "
                        "WHERE user_id = :uid AND session_id = :sid "
                        "AND generation_id = :gid LIMIT 1"
                    ),
                    {"uid": user_id, "sid": session_id, "gid": generation_id},
                )
            ).first()
        if row is None:
            return None
        mapping = row._mapping
        raw_payload = row_get(mapping, "payload")
        if raw_payload is None:
            return None
        try:
            report = models.AssistantDiagnostics.from_wire(_payload_object(raw_payload))
        except (TypeError, ValueError, KeyError, AttributeError):
            return None
        row_updated_at = row_time(mapping, "updated_at")
        now = utc_now()
        if _stale_running_report(report, row_updated_at, now):
            _mark_report_checkpoint_lost(report, row_updated_at, now)
        diagnostics_rules.analyze_assistant_diagnostics(report)
        return report

    # --- preferences ------------------------------------------------------

    async def assistant_preferences(self, user_id: int) -> models.AssistantPreferences:
        out = models.AssistantPreferences()
        if user_id <= 0:
            return out
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT user_id, proactive_roles, proactive_sops, steer_on_send, "
                        "workspace_driver, instructions, skills_json, memory_enabled, "
                        "memory, approval_review_mode, approval_review_model, "
                        "approval_review_api_json, updated_at "
                        "FROM assistant_preferences WHERE user_id = :uid LIMIT 1"
                    ),
                    {"uid": user_id},
                )
            ).first()
        if row is None:
            return out
        mapping = row._mapping
        out.proactive_roles = row_bool(mapping, "proactive_roles")
        out.proactive_sops = row_bool(mapping, "proactive_sops")
        out.steer_on_send = row_bool(mapping, "steer_on_send")
        out.workspace_driver = row_str(mapping, "workspace_driver")
        out.instructions = row_str(mapping, "instructions")
        raw_skills = row_get(mapping, "skills_json")
        if raw_skills is not None and isinstance(raw_skills, str) and raw_skills.strip() != "":
            try:
                decoded_skills = json.loads(raw_skills)
            except ValueError:
                decoded_skills = None
            if isinstance(decoded_skills, list) and all(
                isinstance(item, str) for item in decoded_skills
            ):
                out.skills = list(decoded_skills)
        out.memory_enabled = row_bool(mapping, "memory_enabled")
        out.memory = row_str(mapping, "memory")
        out.approval_review_mode = _trim(row_str(mapping, "approval_review_mode"))
        out.approval_review_model = _trim(row_str(mapping, "approval_review_model"))
        raw_api = row_get(mapping, "approval_review_api_json")
        if raw_api is not None and isinstance(raw_api, str) and raw_api.strip() != "":
            try:
                api_data = json.loads(raw_api)
            except ValueError:
                api_data = None
            if isinstance(api_data, dict):
                try:
                    cfg = models.ApprovalReviewAPIConfig.from_wire(api_data)
                except (TypeError, ValueError, KeyError, AttributeError):
                    cfg = None
                if cfg is not None:
                    cfg.protocol = _trim(cfg.protocol)
                    cfg.base_url = _trim(cfg.base_url)
                    cfg.model = _trim(cfg.model)
                    cfg.api_key = _trim(cfg.api_key)
                    cfg.api_key_configured = cfg.api_key != ""
                    cfg.api_key_clear = False
                    if (
                        cfg.protocol != ""
                        or cfg.base_url != ""
                        or cfg.model != ""
                        or cfg.api_key != ""
                    ):
                        out.approval_review_api = cfg
        out.approval_review_mode = effective_approval_review_mode(out)
        updated = row_time(mapping, "updated_at")
        if updated is not None:
            out.updated_at = updated
        return out

    async def save_assistant_preferences(
        self,
        user_id: int,
        preferences: models.AssistantPreferences,
        keep: AssistantPreferencesKeep | None = None,
    ) -> models.AssistantPreferences:
        keep = keep or AssistantPreferencesKeep()
        if user_id <= 0:
            raise ValueError("user id is required")
        now = utc_now()
        api_json: str | None = None
        if preferences.approval_review_api is not None:
            clean = models.ApprovalReviewAPIConfig(
                protocol=_trim(preferences.approval_review_api.protocol),
                base_url=_trim(preferences.approval_review_api.base_url),
                model=_trim(preferences.approval_review_api.model),
                api_key=_trim(preferences.approval_review_api.api_key),
            )
            if (
                clean.protocol != ""
                or clean.base_url != ""
                or clean.model != ""
                or clean.api_key != ""
            ):
                try:
                    api_json = json_text(clean)
                except (TypeError, ValueError):
                    api_json = None
        skills_json: str | None = None
        if preferences.skills:
            try:
                skills_json = json_text(list(preferences.skills))
            except (TypeError, ValueError):
                skills_json = None
        values: dict[str, Any] = {
            "user_id": user_id,
            "proactive_roles": 1 if preferences.proactive_roles else 0,
            "proactive_sops": 1 if preferences.proactive_sops else 0,
            "steer_on_send": 1 if preferences.steer_on_send else 0,
            "workspace_driver": _trim(preferences.workspace_driver),
            "instructions": _trim(preferences.instructions),
            "skills_json": skills_json,
            "memory_enabled": 1 if preferences.memory_enabled else 0,
            "memory": _trim(preferences.memory),
            "approval_review_mode": effective_approval_review_mode(preferences),
            "approval_review_model": _trim(preferences.approval_review_model),
            "approval_review_api_json": api_json,
            "updated_at": time_ptr(now),
        }
        columns = [
            "proactive_roles",
            "proactive_sops",
            "steer_on_send",
            "workspace_driver",
            "instructions",
            "approval_review_mode",
            "approval_review_model",
            "approval_review_api_json",
            "updated_at",
        ]
        if not keep.skills:
            columns.append("skills_json")
        if not keep.memory_enabled:
            columns.append("memory_enabled")
        if not keep.memory:
            columns.append("memory")
        async with self._write_tx() as conn:
            await upsert_columns(
                conn,
                "assistant_preferences",
                values,
                columns,
                is_mysql=self._is_mysql(),
            )
        return await self.assistant_preferences(user_id)

    async def put_assistant_preferences(
        self, user_id: int, preferences: models.AssistantPreferences
    ) -> models.AssistantPreferences:
        return await self.save_assistant_preferences(
            user_id, preferences, AssistantPreferencesKeep()
        )

    async def put_assistant_memory(self, user_id: int, memory: str) -> None:
        if user_id <= 0:
            raise ValueError("user id is required")
        async with self._write_tx() as conn:
            result = await conn.execute(
                text(
                    "UPDATE assistant_preferences SET memory = :memory, "
                    "updated_at = :updated WHERE user_id = :uid "
                    "AND memory_enabled = 1"
                ),
                {
                    "memory": _trim(memory),
                    "updated": time_ptr(utc_now()),
                    "uid": user_id,
                },
            )
            if (result.rowcount or 0) == 0:
                raise ValueError("memory is turned off")

    # --- session reads ----------------------------------------------------

    async def mark_assistant_session_read(
        self, reader_id: int, owner_id: int, session_id: str, generation_id: str
    ) -> bool:
        clean_session = assistant_record_id(session_id)
        clean_generation = _trim(generation_id)
        if (
            reader_id <= 0
            or owner_id <= 0
            or clean_session == ""
            or clean_generation == ""
        ):
            raise AssistantReplyNotFoundError()
        async with self.engine.connect() as conn:
            latest_row = (
                await conn.execute(
                    text(
                        "SELECT generation_id FROM assistant_generations "
                        "WHERE session_id = :sid AND user_id = :uid LIMIT 1"
                    ),
                    {"sid": clean_session, "uid": owner_id},
                )
            ).first()
        if latest_row is None:
            raise AssistantReplyNotFoundError()
        latest = row_str(latest_row._mapping, "generation_id")
        if latest != clean_generation:
            return False
        async with self._write_tx() as conn:
            await upsert_columns(
                conn,
                "assistant_session_reads",
                {
                    "user_id": reader_id,
                    "session_id": clean_session,
                    "generation_id": clean_generation,
                    "updated_at": time_ptr(utc_now()),
                },
                ["generation_id", "updated_at"],
                is_mysql=self._is_mysql(),
            )
        return True


def _same_time(left: dt.datetime | None, right: dt.datetime | None) -> bool:
    if is_zero_time(left) and is_zero_time(right):
        return True
    if is_zero_time(left) or is_zero_time(right):
        return False
    assert left is not None and right is not None
    if left.tzinfo is not None:
        left = left.astimezone(dt.UTC).replace(tzinfo=None)
    if right.tzinfo is not None:
        right = right.astimezone(dt.UTC).replace(tzinfo=None)
    return left == right


def _messages_wire(messages: list[models.AssistantMessage]) -> bytes:
    return json.dumps(
        [message.to_wire() for message in messages],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _normalize_diagnostics(
    diagnostics: models.AssistantDiagnostics
    | list[models.AssistantDiagnostics]
    | tuple[models.AssistantDiagnostics, ...]
    | None,
) -> list[models.AssistantDiagnostics]:
    if diagnostics is None:
        return []
    if isinstance(diagnostics, list | tuple):
        return list(diagnostics)
    return [diagnostics]


__all__: list[str] = [
    "ASSISTANT_HEARTBEAT_TIMEOUT",
    "AssistantGenerationEndedError",
    "AssistantGenerationLease",
    "AssistantGenerationState",
    "AssistantPreferencesKeep",
    "AssistantReplyNotFoundError",
    "AssistantRuntimeMixin",
    "checkpoint_assistant_diagnostics",
    "initial_generation_diagnostics",
]