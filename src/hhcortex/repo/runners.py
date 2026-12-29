"""CLI runner registry, runner tasks and the default-execution-machine
preferences.

Task state is always durable: a runner
disconnect only affects delivery, never the task itself.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex import apperr
from hhcortex.domain import constants, models
from hhcortex.domain import project as project_rules
from hhcortex.domain import runner as runner_rules
from hhcortex.domain import user as user_rules
from hhcortex.gofmt import go_quote

from ._db import (
    as_datetime,
    insert_ignore,
    json_text,
    payload_value,
    time_ptr,
    upsert,
    upsert_columns,
    utc_now,
)
from .run_admission import (
    PlatformAdmissionBucketKey,
    admission_transaction,
    runner_admission_bucket_key,
)

if TYPE_CHECKING:
    from .projects import ProjectsRepo

PLATFORM_RUNNER_SETTINGS_ID = 1
QUEUED_TASK_OFFLINE_GRACE = dt.timedelta(minutes=2)
RUN_LIMIT_MESSAGE = "最多同时运行条数需为非负整数（0 表示不限制）"
INVALID_PROJECT_RUNNER_MODE = "无效的项目执行模式"


class RunnerNotFoundError(Exception):
    def __init__(self, message: str = "runner not found") -> None:
        super().__init__(message)


class RunnerRenameForbiddenError(Exception):
    def __init__(self, message: str = "只能重命名自己绑定的执行机器") -> None:
        super().__init__(message)


class RunnerShareForbiddenError(Exception):
    def __init__(self, message: str = "只有机器绑定人可以管理共享项目") -> None:
        super().__init__(message)


class RunnerProjectDeniedError(Exception):
    def __init__(
        self, message: str = "执行机器未向该项目共享，或你没有该项目的执行权限"
    ) -> None:
        super().__init__(message)


class RunnerTaskNotClaimableError(Exception):
    def __init__(self, message: str = "runner task is not claimable") -> None:
        super().__init__(message)


class RunnerTaskLeaseLostError(Exception):
    def __init__(self, message: str = "runner task lease ownership changed") -> None:
        super().__init__(message)


@dataclass
class RunnerDefaults:
    """Effective machine plus the saved preference IDs (repo.RunnerDefaults)."""

    runner: models.Runner = field(default_factory=models.Runner)
    personal_runner_id: str = ""
    project_runner_id: str = ""
    project_runner_mode: str = ""


@dataclass
class RunnerProjectView:
    """A visible machine with its project/conversation permissions."""

    runner: models.Runner = field(default_factory=models.Runner)
    can_use_in_project: bool = False
    can_use_in_conversation: bool = False
    supports_conversation: bool = False
    load: models.RunnerLoad | None = None

    def to_wire(self) -> dict:
        out = self.runner.to_wire()
        if self.can_use_in_project:
            out["canUseInProject"] = True
        out["canUseInConversation"] = self.can_use_in_conversation
        out["supportsConversation"] = self.supports_conversation
        if self.load is not None:
            out["load"] = self.load.to_wire()
        return out


# ---------------------------------------------------------------------------
# Row helpers


def _decode_json(raw: object) -> object:
    if raw is None:
        return None
    if isinstance(raw, dict | list):
        return raw
    if isinstance(raw, bytes | bytearray):
        raw = bytes(raw).decode("utf-8", "replace")
    try:
        return json.loads(str(raw))
    except ValueError:
        return None


def _decode_str_list(raw: object) -> list[str]:
    value = _decode_json(raw)
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _decode_runtimes(raw: object) -> list[models.RunnerRuntime]:
    value = _decode_json(raw)
    if not isinstance(value, list):
        return []
    out: list[models.RunnerRuntime] = []
    for item in value:
        if not isinstance(item, dict):
            return []
        try:
            out.append(models.RunnerRuntime.from_wire(item))
        except (ValueError, TypeError):
            return []
    return out


def _decode_login_models(raw: object) -> dict[str, list[models.CLIModel]]:
    value = _decode_json(raw)
    if not isinstance(value, dict):
        return {}
    out: dict[str, list[models.CLIModel]] = {}
    for provider, entries in value.items():
        if not isinstance(entries, list):
            continue
        per_provider: list[models.CLIModel] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            try:
                per_provider.append(models.CLIModel.from_wire(entry))
            except (ValueError, TypeError):
                continue
        out[str(provider)] = per_provider
    return out


def runner_from_row(row) -> models.Runner:
    mapping = row._mapping
    value = models.Runner(
        id=str(mapping["id"]),
        name=str(mapping["name"] or ""),
        status=str(mapping["status"] or ""),
        os=str(mapping["os"] or ""),
        arch=str(mapping["arch"] or ""),
        runner_version=str(mapping["runner_version"] or ""),
        max_concurrency=int(mapping["max_concurrency"] or 0),
        native_sandbox_available=bool(mapping["native_sandbox_available"]),
        allow_privileged_sandbox=bool(mapping["allow_privileged_sandbox"]),
        session_token_hash=str(mapping["session_token_hash"] or ""),
        session_expires_at=as_datetime(mapping["session_expires_at"]),
        last_seen_at=as_datetime(mapping["last_seen_at"]),
        created_at=as_datetime(mapping["created_at"]),
        updated_at=as_datetime(mapping["updated_at"]),
        labels=_decode_str_list(mapping["labels"]),
        runtimes=_decode_runtimes(mapping["runtimes"]),
        login_models=_decode_login_models(mapping["login_model_catalogs"]),
        shared_project_ids=_decode_str_list(mapping["shared_project_ids"]),
    )
    display_name = str(mapping["display_name"] or "")
    if display_name != "":
        value.name = display_name
    value.owner_user_id = int(mapping["owner_user_id"] or 0)
    run_limit = mapping["run_limit"]
    if run_limit is not None and int(run_limit) > 0:
        value.run_limit = int(run_limit)
    return value


def runner_write_values(value: models.Runner) -> dict[str, object]:
    """Columns written by PutRunner/RegisterRunner (display name excluded)."""
    if (value.id or "").strip() == "":
        raise ValueError("runner id is required")
    now = utc_now()
    if value.created_at is None or value.created_at.year <= 1:
        value.created_at = now
    value.updated_at = now
    if value.status == "":
        value.status = constants.RunnerStatusOffline
    value.max_concurrency = max(value.max_concurrency, 1)
    return {
        "id": value.id,
        "name": value.name,
        "status": value.status,
        "os": value.os,
        "arch": value.arch,
        "runner_version": value.runner_version,
        "labels": json_text(value.labels or None),
        "max_concurrency": value.max_concurrency,
        "native_sandbox_available": 1 if value.native_sandbox_available else 0,
        "owner_user_id": value.owner_user_id or None,
        "session_token_hash": value.session_token_hash,
        "session_expires_at": time_ptr(value.session_expires_at),
        "runtimes": json_text(
            [runtime.to_wire() for runtime in value.runtimes] or None
        ),
        "last_seen_at": time_ptr(value.last_seen_at),
        "created_at": time_ptr(value.created_at),
        "updated_at": time_ptr(value.updated_at),
    }


# ---------------------------------------------------------------------------
# Runner task payload


def _payload_time(value: dt.datetime | None) -> str | None:
    """Marshal one task timestamp like runnerTaskTime.MarshalJSON."""
    if value is None or value.year <= 1:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(dt.UTC).replace(tzinfo=None)
    out = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        out += f".{value.microsecond:06d}".rstrip("0")
    return out + "Z"


def _parse_payload_time(value: object) -> dt.datetime | None:
    """Decode every timestamp shape written by both write paths.

    An unparseable value resolves to the zero time (``None``) instead of
    discarding the whole payload.
    """
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        parsed = value
    else:
        raw = str(value).strip().strip('"')
        if raw == "" or raw == "null":
            return None
        try:
            parsed = dt.datetime.fromisoformat(raw)
        except ValueError:
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(dt.UTC).replace(tzinfo=None)
    if parsed.year <= 1:
        return None
    return parsed


def runner_task_payload_bytes(value: models.RunnerTask) -> str:
    invocation = value.invocation
    if invocation is not None and (
        invocation.git_ssh_keys or invocation.git_http_credentials
    ):
        invocation = copy.copy(invocation)
        invocation.git_ssh_keys = {}
        invocation.git_http_credentials = {}
    payload: dict[str, object] = {"prompt": value.prompt}
    if value.workspace:
        payload["workspace"] = value.workspace
    if value.args:
        payload["args"] = list(value.args)
    if value.exit_code is not None:
        payload["exitCode"] = value.exit_code
    if value.result:
        payload["result"] = value.result
    if value.error:
        payload["error"] = value.error
    started_at = _payload_time(value.started_at)
    if started_at is not None:
        payload["startedAt"] = started_at
    completed_at = _payload_time(value.completed_at)
    if completed_at is not None:
        payload["completedAt"] = completed_at
    if value.run_id:
        payload["runId"] = value.run_id
    if value.node_id:
        payload["nodeId"] = value.node_id
    if invocation is not None:
        payload["invocation"] = invocation.to_wire()
    if value.sandbox is not None:
        payload["sandbox"] = value.sandbox.to_wire()
    if value.command:
        payload["command"] = value.command
    if value.action:
        payload["action"] = value.action
    if value.preview_archive is not None:
        payload["previewArchive"] = value.preview_archive.to_wire()
    if value.work_branch_message:
        payload["workBranchMessage"] = value.work_branch_message
    if value.integration_label:
        payload["integrationLabel"] = value.integration_label
    if value.artifacts:
        payload["artifacts"] = dict(value.artifacts)
    if value.outputs is not None:
        payload["outputs"] = value.outputs.to_wire()
    if value.project_credential_ids:
        payload["projectCredentialIds"] = list(value.project_credential_ids)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _base_runner_task(row) -> models.RunnerTask:
    mapping = row._mapping
    return models.RunnerTask(
        id=str(mapping["id"]),
        runner_id=str(mapping["runner_id"] or ""),
        provider=str(mapping["provider"] or ""),
        status=str(mapping["status"] or ""),
        lease_owner=str(mapping["lease_owner"] or ""),
        desired_state=str(mapping["desired_state"] or ""),
        lease_until=as_datetime(mapping["lease_until"]),
        attempt=int(mapping["attempt"] or 0),
        max_attempts=int(mapping["max_attempts"] or 0),
        created_at=as_datetime(mapping["created_at"]),
        updated_at=as_datetime(mapping["updated_at"]),
    )


def runner_task_from_row(row) -> models.RunnerTask:
    task = _base_runner_task(row)
    try:
        payload = payload_value(row._mapping["payload"])
    except ValueError:
        return task
    if not isinstance(payload, dict):
        return task
    try:
        task.prompt = str(payload.get("prompt") or "")
        task.workspace = str(payload.get("workspace") or "")
        task.args = [str(item) for item in payload.get("args") or []]
        exit_code = payload.get("exitCode")
        task.exit_code = int(exit_code) if exit_code is not None else None
        task.result = str(payload.get("result") or "")
        task.error = str(payload.get("error") or "")
        task.started_at = _parse_payload_time(payload.get("startedAt"))
        task.completed_at = _parse_payload_time(payload.get("completedAt"))
        task.run_id = str(payload.get("runId") or "")
        task.node_id = str(payload.get("nodeId") or "")
        task.project_credential_ids = [
            str(item) for item in payload.get("projectCredentialIds") or []
        ]
        invocation = payload.get("invocation")
        if isinstance(invocation, dict):
            task.invocation = models.RunnerInvocation.from_wire(invocation)
        if isinstance(payload.get("sandbox"), dict):
            task.sandbox = models.RunnerSandboxSpec.from_wire(payload["sandbox"])
        task.command = str(payload.get("command") or "")
        task.action = str(payload.get("action") or "")
        if isinstance(payload.get("previewArchive"), dict):
            task.preview_archive = models.RunnerPreviewArchiveSpec.from_wire(
                payload["previewArchive"]
            )
        task.work_branch_message = str(payload.get("workBranchMessage") or "")
        task.integration_label = str(payload.get("integrationLabel") or "")
        artifacts = payload.get("artifacts")
        if isinstance(artifacts, dict):
            task.artifacts = {str(k): str(v) for k, v in artifacts.items()}
        outputs = payload.get("outputs")
        if isinstance(outputs, dict):
            task.outputs = models.RunnerTaskOutputs.from_wire(outputs)
    except (ValueError, TypeError, AttributeError):
        return _base_runner_task(row)
    return task


def runner_task_row_values(value: models.RunnerTask) -> dict[str, object]:
    return {
        "id": value.id,
        "runner_id": value.runner_id,
        "provider": value.provider,
        "status": value.status,
        "lease_owner": value.lease_owner,
        "lease_until": time_ptr(value.lease_until),
        "desired_state": value.desired_state,
        "attempt": value.attempt,
        "max_attempts": value.max_attempts,
        "payload": runner_task_payload_bytes(value),
        "created_at": time_ptr(value.created_at),
        "updated_at": time_ptr(value.updated_at),
    }


def scrub_runner_task_credentials(task: models.RunnerTask) -> None:
    """Drop every provider credential from a terminal task payload."""
    invocation = task.invocation
    if invocation is None:
        return
    invocation.code_buddy_api_key = ""
    invocation.code_buddy_base_url = ""
    invocation.code_buddy_internet_environment = ""
    invocation.codex_api_key = ""
    invocation.codex_base_url = ""
    invocation.claude_code_api_key = ""
    invocation.claude_code_base_url = ""
    invocation.agent_cliapi_key = ""
    invocation.agent_cli_base_url = ""
    invocation.git_ssh_user_id = 0
    invocation.git_ssh_keys = {}
    invocation.git_http_user_id = 0
    invocation.git_http_credentials = {}
    if invocation.repository is not None:
        invocation.repository.git_token = ""
    for repository in invocation.repositories:
        repository.git_token = ""


class RunnersRepo:
    """Runner registry, task lease state machine and machine preferences."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        projects: ProjectsRepo,
        assistant: object | None = None,
    ) -> None:
        self.engine = engine
        self.projects = projects
        self.assistant = assistant

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    def _lock_clause(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    # ---------- Runner registry ----------

    async def put_runner(self, value: models.Runner) -> None:
        """Upsert the row as given, preserving sharing and stored limits."""
        values = runner_write_values(copy.deepcopy(value))
        update_columns = sorted(values)
        if value.owner_user_id > 0:
            values["run_limit"] = constants.DefaultRunnerRunLimit
        async with self.engine.begin() as conn:
            await upsert_columns(
                conn, "runners", values, update_columns, is_mysql=self._is_mysql()
            )

    async def register_runner(self, value: models.Runner, renew: bool) -> None:
        """Create a machine or renew a session within its owner scope."""
        values = runner_write_values(copy.deepcopy(value))
        if not renew:
            if value.owner_user_id > 0:
                values["run_limit"] = constants.DefaultRunnerRunLimit
            columns = sorted(values)
            placeholders = ", ".join(f":{name}" for name in columns)
            async with self.engine.begin() as conn:
                await conn.execute(
                    text(
                        f"INSERT INTO runners ({', '.join(columns)}) "
                        f"VALUES ({placeholders})"
                    ),
                    values,
                )
            return
        updates = {
            key: item
            for key, item in values.items()
            if key not in ("id", "owner_user_id", "created_at")
        }
        params: dict[str, object] = dict(updates)
        params["id"] = value.id
        where = "id = :id"
        if value.owner_user_id > 0:
            where += " AND owner_user_id = :owner"
            params["owner"] = value.owner_user_id
        else:
            where += " AND (owner_user_id IS NULL OR owner_user_id = 0)"
        set_clause = ", ".join(f"{column} = :{column}" for column in updates)
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(f"UPDATE runners SET {set_clause} WHERE {where}"), params
            )
            if (result.rowcount or 0) == 0:
                raise RunnerNotFoundError()

    async def set_runner_display_name(
        self, runner_id: str, owner_user_id: int, name: str
    ) -> None:
        if owner_user_id <= 0:
            raise RunnerRenameForbiddenError()
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE runners SET display_name = :name, updated_at = :updated_at "
                    "WHERE id = :id AND owner_user_id = :owner"
                ),
                {
                    "name": name,
                    "updated_at": time_ptr(utc_now()),
                    "id": runner_id,
                    "owner": owner_user_id,
                },
            )
            if (result.rowcount or 0) > 0:
                return
            # MySQL reports zero changed rows for an idempotent update.
            row = (
                await conn.execute(
                    text("SELECT owner_user_id FROM runners WHERE id = :id LIMIT 1"),
                    {"id": runner_id},
                )
            ).first()
        if row is None:
            raise RunnerNotFoundError()
        owner = row._mapping["owner_user_id"]
        if owner is None or int(owner) != owner_user_id:
            raise RunnerRenameForbiddenError()

    async def set_runner_run_limit(self, runner_id: str, limit: int) -> None:
        if limit < 0:
            raise ValueError(RUN_LIMIT_MESSAGE)
        value: int | None = limit if limit > 0 else None
        async with admission_transaction(
            self.engine, runner_admission_bucket_key(runner_id)
        ) as conn:
            result = await conn.execute(
                text(
                    "UPDATE runners SET run_limit = :limit, updated_at = :updated_at "
                    "WHERE id = :id"
                ),
                {
                    "limit": value,
                    "updated_at": time_ptr(utc_now()),
                    "id": runner_id,
                },
            )
            if (result.rowcount or 0) == 0:
                raise RunnerNotFoundError()

    async def platform_runner_run_limit(self) -> int:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT run_limit FROM platform_runner_settings "
                        "WHERE id = :id LIMIT 1"
                    ),
                    {"id": PLATFORM_RUNNER_SETTINGS_ID},
                )
            ).first()
        if row is None:
            return constants.DefaultRunnerRunLimit
        return int(row._mapping["run_limit"] or 0)

    async def set_platform_runner_run_limit(
        self, limit: int, actor_user_id: int
    ) -> None:
        if limit < 0:
            raise ValueError(RUN_LIMIT_MESSAGE)
        async with admission_transaction(
            self.engine, PlatformAdmissionBucketKey
        ) as conn:
            await upsert(
                conn,
                "platform_runner_settings",
                {
                    "id": PLATFORM_RUNNER_SETTINGS_ID,
                    "run_limit": limit,
                    "updated_by": actor_user_id,
                    "updated_at": time_ptr(utc_now()),
                },
                is_mysql=self._is_mysql(),
            )

    async def runner(self, runner_id: str) -> models.Runner | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT * FROM runners WHERE id = :id LIMIT 1"),
                    {"id": runner_id},
                )
            ).first()
        if row is None:
            return None
        return runner_from_row(row)

    async def runners(self) -> list[models.Runner]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(text("SELECT * FROM runners ORDER BY created_at"))
            ).all()
        return [runner_from_row(row) for row in rows]

    async def runner_session_by_hash(self, session_hash: str) -> models.Runner | None:
        """Resolve a session token hash; expired sessions stop working."""
        token_hash = (session_hash or "").strip()
        if token_hash == "":
            return None
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT * FROM runners WHERE session_token_hash = :hash "
                        "LIMIT 1"
                    ),
                    {"hash": token_hash},
                )
            ).first()
        if row is None:
            return None
        expires = as_datetime(row._mapping["session_expires_at"])
        if expires is not None and not expires > utc_now():
            return None
        return runner_from_row(row)

    async def runner_heartbeat(
        self,
        runner_id: str,
        report: models.RunnerHeartbeat,
        now: dt.datetime,
        session_expires_at: dt.datetime,
    ) -> None:
        """Record liveness and the runtime inventory; keep server-side flags."""
        runtimes = [copy.copy(runtime) for runtime in report.runtimes]
        current = await self.runner(runner_id)
        disabled: set[str] = set()
        auth_modes: dict[str, str] = {}
        if current is not None:
            for runtime in current.runtimes:
                if runtime.status == constants.RuntimeStatusDisabled:
                    disabled.add(runtime.provider)
                if runtime.auth_mode in (
                    constants.RuntimeAuthLocal,
                    constants.RuntimeAuthPersonal,
                ):
                    auth_modes[runtime.provider] = runtime.auth_mode
        for runtime in runtimes:
            if runtime.provider in disabled:
                runtime.status = constants.RuntimeStatusDisabled
            if user_rules.is_agent_cli_kind(
                runtime.provider
            ) and not runner_rules.supports_runner_login(runtime.provider):
                runtime.auth_mode = constants.RuntimeAuthPersonal
            elif auth_modes.get(runtime.provider):
                runtime.auth_mode = auth_modes[runtime.provider]
            elif (runtime.provider or "").casefold() == "codebuddy":
                runtime.auth_mode = constants.RuntimeAuthPersonal
            else:
                runtime.auth_mode = constants.RuntimeAuthLocal
        updates: dict[str, object] = {
            "native_sandbox_available": 1 if report.native_sandbox_available else 0,
            "status": constants.RunnerStatusOnline,
            "last_seen_at": time_ptr(now),
            "runtimes": json_text([runtime.to_wire() for runtime in runtimes] or None),
            "session_expires_at": time_ptr(session_expires_at),
            "updated_at": time_ptr(now),
        }
        version = (report.version or "").strip()
        if version != "":
            updates["runner_version"] = version
        # The daemon can only report its applied capacity, never change run_limit.
        if report.max_concurrency is not None and report.max_concurrency >= 0:
            updates["max_concurrency"] = report.max_concurrency
        set_clause = ", ".join(f"{name} = :{name}" for name in updates)
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(f"UPDATE runners SET {set_clause} WHERE id = :id"),
                {**updates, "id": runner_id},
            )
            if (result.rowcount or 0) == 0:
                raise RunnerNotFoundError()

    async def set_runner_runtime_auth_mode(
        self, runner_id: str, provider: str, auth_mode: str, now: dt.datetime
    ) -> None:
        if auth_mode not in (constants.RuntimeAuthLocal, constants.RuntimeAuthPersonal):
            raise ValueError(f"invalid runtime auth mode {go_quote(auth_mode)}")
        if (provider or "").casefold() == "codebuddy" and (
            auth_mode != constants.RuntimeAuthPersonal
        ):
            raise ValueError("CodeBuddy 仅支持个人凭证")
        if (
            user_rules.is_agent_cli_kind(provider)
            and not runner_rules.supports_runner_login(provider)
            and auth_mode != constants.RuntimeAuthPersonal
        ):
            raise ValueError(f"{provider} 仅支持个人凭证")

        def mutate(runtimes: list[models.RunnerRuntime]) -> None:
            found = False
            for runtime in runtimes:
                if (runtime.provider or "").casefold() == (provider or "").casefold():
                    runtime.auth_mode = auth_mode
                    found = True
            if not found:
                raise ValueError(
                    f"runtime {go_quote(provider)} not found on runner {runner_id}"
                )

        await self._update_runner_runtimes(runner_id, mutate, now)

    async def set_runner_runtime_status(
        self, runner_id: str, provider: str, status: str, now: dt.datetime
    ) -> None:
        if status not in (constants.RuntimeStatusOnline, constants.RuntimeStatusDisabled):
            raise ValueError(f"invalid runtime status {go_quote(status)}")

        def mutate(runtimes: list[models.RunnerRuntime]) -> None:
            found = False
            for runtime in runtimes:
                if (runtime.provider or "").casefold() == (provider or "").casefold():
                    runtime.status = status
                    found = True
            if not found:
                raise ValueError(
                    f"runtime {go_quote(provider)} not found on runner {runner_id}"
                )

        await self._update_runner_runtimes(runner_id, mutate, now)

    async def _update_runner_runtimes(
        self, runner_id: str, mutate, now: dt.datetime
    ) -> None:
        current = await self.runner(runner_id)
        if current is None:
            raise RunnerNotFoundError()
        mutate(current.runtimes)
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE runners SET runtimes = :runtimes, updated_at = :updated_at "
                    "WHERE id = :id"
                ),
                {
                    "runtimes": json_text(
                        [runtime.to_wire() for runtime in current.runtimes] or None
                    ),
                    "updated_at": time_ptr(now),
                    "id": runner_id,
                },
            )

    async def mark_offline_runners(
        self, threshold: dt.timedelta, now: dt.datetime
    ) -> None:
        cutoff = now - threshold
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE runners SET status = :offline, updated_at = :now "
                    "WHERE status <> :offline AND last_seen_at IS NOT NULL "
                    "AND last_seen_at < :cutoff"
                ),
                {
                    "offline": constants.RunnerStatusOffline,
                    "now": time_ptr(now),
                    "cutoff": time_ptr(cutoff),
                },
            )

    async def mark_runner_offline(self, runner_id: str, now: dt.datetime) -> None:
        trimmed = (runner_id or "").strip()
        if trimmed == "":
            raise RunnerNotFoundError()
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE runners SET status = :offline, updated_at = :now "
                    "WHERE id = :id"
                ),
                {
                    "offline": constants.RunnerStatusOffline,
                    "now": time_ptr(now),
                    "id": trimmed,
                },
            )
            if (result.rowcount or 0) == 0:
                raise RunnerNotFoundError()

    # ---------- Runner tasks ----------

    async def put_runner_task(self, value: models.RunnerTask) -> None:
        task = copy.deepcopy(value)
        if (task.id or "").strip() == "":
            raise ValueError("runner task id is required")
        if (task.provider or "").strip() == "":
            raise ValueError("runner task provider is required")
        now = utc_now()
        if task.created_at is None or task.created_at.year <= 1:
            task.created_at = now
        if task.status == "":
            task.status = constants.RunnerTaskQueued
        task.max_attempts = max(task.max_attempts, 1)
        task.updated_at = now
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "runner_tasks",
                runner_task_row_values(task),
                is_mysql=self._is_mysql(),
            )

    async def runner_task(self, task_id: str) -> models.RunnerTask | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT * FROM runner_tasks WHERE id = :id LIMIT 1"),
                    {"id": task_id},
                )
            ).first()
        if row is None:
            return None
        return runner_task_from_row(row)

    async def runner_task_control(self, task_id: str) -> models.RunnerTask | None:
        """Read only the lease and state polled by active runners."""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, desired_state, status, lease_owner "
                        "FROM runner_tasks WHERE id = :id LIMIT 1"
                    ),
                    {"id": task_id},
                )
            ).first()
        if row is None:
            return None
        mapping = row._mapping
        return models.RunnerTask(
            id=str(mapping["id"]),
            desired_state=str(mapping["desired_state"] or ""),
            status=str(mapping["status"] or ""),
            lease_owner=str(mapping["lease_owner"] or ""),
        )

    async def runner_tasks(self) -> list[models.RunnerTask]:
        # Sort ids only: a payload larger than sort_buffer_size breaks MySQL.
        async with self.engine.connect() as conn:
            ids = [
                str(row._mapping["id"])
                for row in (
                    await conn.execute(
                        text(
                            "SELECT id FROM runner_tasks "
                            "ORDER BY created_at DESC LIMIT 200"
                        )
                    )
                ).all()
            ]
            if not ids:
                return []
            placeholders = ", ".join(f":id{n}" for n in range(len(ids)))
            params = {f"id{n}": value for n, value in enumerate(ids)}
            rows = (
                await conn.execute(
                    text(f"SELECT * FROM runner_tasks WHERE id IN ({placeholders})"),
                    params,
                )
            ).all()
        by_id = {str(row._mapping["id"]): row for row in rows}
        return [
            runner_task_from_row(by_id[task_id])
            for task_id in ids
            if task_id in by_id
        ]

    @staticmethod
    def _allowed_providers(providers: list[str] | None) -> list[str]:
        if not providers:
            return []
        return [value.strip() for value in providers if (value or "").strip()]

    async def runner_task_available(
        self, runner_id: str, providers: list[str] | None
    ) -> bool:
        if (runner_id or "").strip() == "":
            return False
        allowed = self._allowed_providers(providers)
        if not allowed:
            return False
        placeholders = ", ".join(f":p{n}" for n in range(len(allowed)))
        params: dict[str, object] = {
            "queued": constants.RunnerTaskQueued,
            "runner": runner_id,
        }
        params.update({f"p{n}": value for n, value in enumerate(allowed)})
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id FROM runner_tasks WHERE status = :queued "
                        "AND (runner_id = '' OR runner_id = :runner) "
                        f"AND provider IN ({placeholders}) LIMIT 1"
                    ),
                    params,
                )
            ).first()
        return row is not None

    async def claim_runner_task(
        self,
        runner_id: str,
        providers: list[str] | None,
        now: dt.datetime,
        lease_ttl: dt.timedelta,
    ) -> tuple[models.RunnerTask | None, bool]:
        """Atomically lease the oldest eligible queued task."""
        if (runner_id or "").strip() == "":
            raise ValueError("runner id is required")
        allowed = self._allowed_providers(providers)
        if not allowed:
            return None, False
        placeholders = ", ".join(f":p{n}" for n in range(len(allowed)))
        params: dict[str, object] = {
            "queued": constants.RunnerTaskQueued,
            "runner": runner_id,
        }
        params.update({f"p{n}": value for n, value in enumerate(allowed)})
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, attempt FROM runner_tasks WHERE status = :queued "
                        "AND (runner_id = '' OR runner_id = :runner) "
                        f"AND provider IN ({placeholders}) "
                        f"ORDER BY created_at LIMIT 1{self._lock_clause()}"
                    ),
                    params,
                )
            ).first()
            if row is None:
                return None, False
            task_id = str(row._mapping["id"])
            attempt = int(row._mapping["attempt"] or 0)
            result = await conn.execute(
                text(
                    "UPDATE runner_tasks SET status = :leased, lease_owner = :runner, "
                    "lease_until = :until, attempt = :attempt, desired_state = '', "
                    "updated_at = :now WHERE id = :id AND status = :queued"
                ),
                {
                    "leased": constants.RunnerTaskLeased,
                    "runner": runner_id,
                    "until": time_ptr(now + lease_ttl),
                    "attempt": attempt + 1,
                    "now": time_ptr(now),
                    "id": task_id,
                    "queued": constants.RunnerTaskQueued,
                },
            )
            if (result.rowcount or 0) == 0:
                return None, False
            claimed = await self._task_row(conn, task_id)
            if claimed is None:
                raise RuntimeError(f"claimed task {task_id} disappeared")
            return runner_task_from_row(claimed), True

    @staticmethod
    async def _task_row(conn, task_id: str):
        return (
            await conn.execute(
                text("SELECT * FROM runner_tasks WHERE id = :id LIMIT 1"),
                {"id": task_id},
            )
        ).first()

    async def _take_runner_task_for_lease(self, conn, task_id: str, runner_id: str):
        return (
            await conn.execute(
                text(
                    "SELECT * FROM runner_tasks WHERE id = :id "
                    "AND lease_owner = :runner AND status IN (:leased, :running)"
                    f" LIMIT 1{self._lock_clause()}"
                ),
                {
                    "id": task_id,
                    "runner": runner_id,
                    "leased": constants.RunnerTaskLeased,
                    "running": constants.RunnerTaskRunning,
                },
            )
        ).first()

    async def start_runner_task(
        self, task_id: str, runner_id: str, now: dt.datetime
    ) -> None:
        async with self.engine.begin() as conn:
            row = await self._take_runner_task_for_lease(conn, task_id, runner_id)
            if row is None:
                raise RunnerTaskLeaseLostError()
            task = runner_task_from_row(row)
            task.status = constants.RunnerTaskRunning
            if task.started_at is None:
                task.started_at = now
            task.updated_at = now
            await conn.execute(
                text(
                    "UPDATE runner_tasks SET status = :status, payload = :payload, "
                    "updated_at = :now WHERE id = :id"
                ),
                {
                    "status": task.status,
                    "payload": runner_task_payload_bytes(task),
                    "now": time_ptr(now),
                    "id": task_id,
                },
            )

    async def renew_runner_task_lease(
        self,
        task_id: str,
        runner_id: str,
        ttl: dt.timedelta,
        now: dt.datetime,
    ) -> str:
        async with self.engine.begin() as conn:
            row = await self._take_runner_task_for_lease(conn, task_id, runner_id)
            if row is None:
                raise RunnerTaskLeaseLostError()
            desired = str(row._mapping["desired_state"] or "")
            await conn.execute(
                text(
                    "UPDATE runner_tasks SET lease_until = :until, updated_at = :now "
                    "WHERE id = :id"
                ),
                {"until": time_ptr(now + ttl), "now": time_ptr(now), "id": task_id},
            )
        return desired

    async def complete_runner_task(
        self,
        task_id: str,
        runner_id: str,
        status: str,
        exit_code: int | None,
        result: str,
        error: str,
        artifacts: dict[str, str] | None,
        outputs: models.RunnerTaskOutputs | None,
        now: dt.datetime,
    ) -> None:
        if status not in (
            constants.RunnerTaskSuccess,
            constants.RunnerTaskFailed,
            constants.RunnerTaskCanceled,
        ):
            raise ValueError(f"invalid final task status {go_quote(status)}")
        async with self.engine.begin() as conn:
            row = await self._take_runner_task_for_lease(conn, task_id, runner_id)
            if row is None:
                raise RunnerTaskLeaseLostError()
            task = runner_task_from_row(row)
            task.status = status
            task.exit_code = exit_code
            task.result = result
            task.error = error
            if artifacts is not None:
                task.artifacts = dict(artifacts)
            if outputs is not None:
                task.outputs = outputs
            scrub_runner_task_credentials(task)
            task.completed_at = now
            task.lease_owner = ""
            task.lease_until = None
            task.updated_at = now
            await self._write_task(conn, task)

    @staticmethod
    async def _write_task(conn, task: models.RunnerTask) -> None:
        values = runner_task_row_values(task)
        set_clause = ", ".join(f"{name} = :{name}" for name in values)
        await conn.execute(
            text(f"UPDATE runner_tasks SET {set_clause} WHERE id = :id"),
            {**values, "id": task.id},
        )

    async def cancel_runner_task(self, task_id: str, now: dt.datetime) -> None:
        """Cancel queued tasks outright; flag live tasks for the runner."""
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE runner_tasks SET status = :canceled, lease_owner = '', "
                    "lease_until = NULL, desired_state = '', updated_at = :now "
                    "WHERE id = :id AND status = :queued"
                ),
                {
                    "canceled": constants.RunnerTaskCanceled,
                    "now": time_ptr(now),
                    "id": task_id,
                    "queued": constants.RunnerTaskQueued,
                },
            )
            if (result.rowcount or 0) > 0:
                row = await self._task_row(conn, task_id)
                if row is None:
                    return
                task = runner_task_from_row(row)
                scrub_runner_task_credentials(task)
                task.completed_at = now
                await conn.execute(
                    text(
                        "UPDATE runner_tasks SET payload = :payload, "
                        "updated_at = :now WHERE id = :id"
                    ),
                    {
                        "payload": runner_task_payload_bytes(task),
                        "now": time_ptr(now),
                        "id": task_id,
                    },
                )
                return
            await conn.execute(
                text(
                    "UPDATE runner_tasks SET desired_state = :cancel, "
                    "updated_at = :now "
                    "WHERE id = :id AND status IN (:leased, :running)"
                ),
                {
                    "cancel": constants.RunnerTaskDesiredCancel,
                    "now": time_ptr(now),
                    "id": task_id,
                    "leased": constants.RunnerTaskLeased,
                    "running": constants.RunnerTaskRunning,
                },
            )

    async def expire_runner_tasks(
        self, now: dt.datetime
    ) -> list[models.RunnerTask]:
        """Recover expired leases and fail queued work whose machine vanished."""
        recovered: list[models.RunnerTask] = []
        async with self.engine.begin() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT * FROM runner_tasks "
                        "WHERE status IN (:leased, :running) "
                        "AND lease_until IS NOT NULL AND lease_until < :now"
                        f"{self._lock_clause()}"
                    ),
                    {
                        "leased": constants.RunnerTaskLeased,
                        "running": constants.RunnerTaskRunning,
                        "now": time_ptr(now),
                    },
                )
            ).all()
            for row in rows:
                task = runner_task_from_row(row)
                if task.attempt < task.max_attempts:
                    task.status = constants.RunnerTaskQueued
                else:
                    task.status = constants.RunnerTaskFailed
                    task.error = "lease expired"
                    task.completed_at = now
                    scrub_runner_task_credentials(task)
                task.lease_owner = ""
                task.lease_until = None
                task.desired_state = ""
                task.updated_at = now
                await self._write_task(conn, task)
                recovered.append(task)

            # Fail queued non-cleanup tasks whose assigned runner is offline or
            # missing past the grace period so a waiter cannot hang forever.
            cutoff = now - QUEUED_TASK_OFFLINE_GRACE
            queued_rows = (
                await conn.execute(
                    text(
                        "SELECT * FROM runner_tasks WHERE status = :queued "
                        "AND runner_id <> '' AND updated_at < :cutoff"
                        f"{self._lock_clause()}"
                    ),
                    {
                        "queued": constants.RunnerTaskQueued,
                        "cutoff": time_ptr(cutoff),
                    },
                )
            ).all()
            if not queued_rows:
                return recovered
            runner_ids = list(
                dict.fromkeys(str(row._mapping["runner_id"]) for row in queued_rows)
            )
            placeholders = ", ".join(f":r{n}" for n in range(len(runner_ids)))
            runner_params = {f"r{n}": value for n, value in enumerate(runner_ids)}
            runner_rows = (
                await conn.execute(
                    text(f"SELECT id, status FROM runners WHERE id IN ({placeholders})"),
                    runner_params,
                )
            ).all()
            online = {
                str(row._mapping["id"])
                for row in runner_rows
                if str(row._mapping["status"] or "") == constants.RunnerStatusOnline
            }
            for row in queued_rows:
                if str(row._mapping["runner_id"]) in online:
                    continue
                task = runner_task_from_row(row)
                if task.action == constants.RunnerTaskActionCleanupRun:
                    continue
                task.status = constants.RunnerTaskFailed
                task.error = "execution machine went offline before claiming task"
                task.completed_at = now
                task.lease_owner = ""
                task.lease_until = None
                task.desired_state = ""
                task.updated_at = now
                scrub_runner_task_credentials(task)
                await self._write_task(conn, task)
                recovered.append(task)
        return recovered

    async def append_runner_task_events(
        self, task_id: str, events: list[models.RunnerTaskEvent]
    ) -> int:
        """Store batched runner output; (task_id, seq) is the idempotency key."""
        trimmed = (task_id or "").strip()
        if trimmed == "":
            raise ValueError("task id is required")
        if not events:
            return 0
        accepted = 0
        async with self.engine.begin() as conn:
            for event in events:
                inserted = await insert_ignore(
                    conn,
                    "runner_task_events",
                    {
                        "task_id": trimmed,
                        "seq": event.seq,
                        "type": event.type,
                        "data": event.data,
                        "ts": time_ptr(event.ts),
                    },
                    is_mysql=self._is_mysql(),
                )
                if inserted:
                    accepted += 1
        return accepted

    async def runner_task_events(self, task_id: str) -> list[models.RunnerTaskEvent]:
        return await self.runner_task_events_after(task_id, 0)

    async def runner_task_events_after(
        self, task_id: str, after: int
    ) -> list[models.RunnerTaskEvent]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT task_id, seq, type, data, ts FROM runner_task_events "
                        "WHERE task_id = :id AND seq > :after ORDER BY seq"
                    ),
                    {"id": task_id, "after": after},
                )
            ).all()
        return [
            models.RunnerTaskEvent(
                seq=int(row._mapping["seq"] or 0),
                type=str(row._mapping["type"] or ""),
                data=str(row._mapping["data"] or ""),
                ts=as_datetime(row._mapping["ts"]),
            )
            for row in rows
        ]

    async def deregister_runner(self, runner_id: str, now: dt.datetime) -> None:
        """Remove a machine, its queued tasks and the prefs that target it."""
        trimmed = (runner_id or "").strip()
        if trimmed == "":
            raise ValueError("runner id is required")
        async with self.engine.begin() as conn:
            if await self._lock_runner(conn, trimmed) is None:
                raise RunnerNotFoundError()
            rows = (
                await conn.execute(
                    text(
                        "SELECT * FROM runner_tasks WHERE runner_id = :id "
                        "AND status = :queued"
                    ),
                    {"id": trimmed, "queued": constants.RunnerTaskQueued},
                )
            ).all()
            for row in rows:
                task = runner_task_from_row(row)
                task.status = constants.RunnerTaskCanceled
                task.lease_owner = ""
                task.lease_until = None
                scrub_runner_task_credentials(task)
                task.completed_at = now
                task.updated_at = now
                await self._write_task(conn, task)
            await conn.execute(
                text("DELETE FROM user_runner_prefs WHERE default_runner_id = :id"),
                {"id": trimmed},
            )
            await conn.execute(
                text(
                    "DELETE FROM user_project_runner_prefs "
                    "WHERE default_runner_id = :id"
                ),
                {"id": trimmed},
            )
            result = await conn.execute(
                text("DELETE FROM runners WHERE id = :id"), {"id": trimmed}
            )
            if (result.rowcount or 0) == 0:
                raise RunnerNotFoundError()

    async def _lock_runner(self, conn, runner_id: str):
        return (
            await conn.execute(
                text(f"SELECT * FROM runners WHERE id = :id LIMIT 1{self._lock_clause()}"),
                {"id": runner_id},
            )
        ).first()

    # ---------- Default execution machine ----------

    async def default_runner(self, user_id: int) -> str:
        if user_id <= 0:
            return ""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT default_runner_id FROM user_runner_prefs "
                        "WHERE user_id = :uid AND default_runner_id IN ("
                        "SELECT id FROM runners "
                        "WHERE owner_user_id IS NULL OR owner_user_id IN (0, :uid)"
                        ") LIMIT 1"
                    ),
                    {"uid": user_id},
                )
            ).first()
        if row is None:
            return ""
        return str(row._mapping["default_runner_id"] or "").strip()

    async def set_default_runner(
        self, user_id: int, runner_id: str, now: dt.datetime
    ) -> None:
        if user_id <= 0:
            raise ValueError("user id is required")
        trimmed = (runner_id or "").strip()
        if trimmed != "" and await self.runner(trimmed) is None:
            raise RunnerNotFoundError()
        async with self.engine.begin() as conn:
            if trimmed == "":
                await conn.execute(
                    text("DELETE FROM user_runner_prefs WHERE user_id = :uid"),
                    {"uid": user_id},
                )
                return
            await upsert(
                conn,
                "user_runner_prefs",
                {
                    "user_id": user_id,
                    "default_runner_id": trimmed,
                    "updated_at": time_ptr(now),
                },
                is_mysql=self._is_mysql(),
            )

    async def set_runner_login_models(
        self,
        runner_id: str,
        owner_id: int,
        provider: str,
        cli_models: list[models.CLIModel],
    ) -> None:
        """Save the owner's account catalog, independently of the API catalog."""
        try:
            normalized = user_rules.normalize_cli_models(cli_models)
        except Exception as err:
            raise apperr.new(apperr.Kind.INVALID, str(err)) from err
        async with self.engine.begin() as conn:
            row = await self._lock_runner(conn, runner_id)
            if row is None:
                raise RunnerNotFoundError()
            runner = runner_from_row(row)
            if owner_id <= 0 or runner.owner_user_id != owner_id:
                raise apperr.new(apperr.Kind.FORBIDDEN, "只能管理自己绑定的执行机器")
            catalogs = dict(runner.login_models)
            if not normalized:
                catalogs.pop(provider, None)
            else:
                catalogs[provider] = normalized
            await conn.execute(
                text(
                    "UPDATE runners SET login_model_catalogs = :catalogs, "
                    "updated_at = :updated_at WHERE id = :id"
                ),
                {
                    "catalogs": json.dumps(
                        {
                            key: [item.to_wire() for item in values]
                            for key, values in catalogs.items()
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    "updated_at": time_ptr(utc_now()),
                    "id": runner_id,
                },
            )

    # ---------- Privileged sandbox ----------

    async def platform_runner_privileged_sandbox(self) -> bool:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT allow_privileged_sandbox "
                        "FROM platform_runner_settings WHERE id = :id LIMIT 1"
                    ),
                    {"id": PLATFORM_RUNNER_SETTINGS_ID},
                )
            ).first()
        if row is None:
            return False
        return bool(row._mapping["allow_privileged_sandbox"])

    async def runner_privileged_sandbox(self, runner: models.Runner) -> bool:
        """Follow the platform policy on platform-owned (pool) machines."""
        if runner.owner_user_id == 0:
            return await self.platform_runner_privileged_sandbox()
        return runner.allow_privileged_sandbox

    async def set_platform_runner_privileged_sandbox(
        self, allowed: bool, actor_user_id: int
    ) -> None:
        async with self.engine.begin() as conn:
            await upsert_columns(
                conn,
                "platform_runner_settings",
                {
                    "id": PLATFORM_RUNNER_SETTINGS_ID,
                    "run_limit": constants.DefaultRunnerRunLimit,
                    "allow_privileged_sandbox": 1 if allowed else 0,
                    "updated_by": actor_user_id,
                    "updated_at": time_ptr(utc_now()),
                },
                ["allow_privileged_sandbox", "updated_by", "updated_at"],
                is_mysql=self._is_mysql(),
            )

    async def set_runner_privileged_sandbox(
        self, runner_id: str, owner_user_id: int, allowed: bool
    ) -> None:
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE runners SET allow_privileged_sandbox = :allowed, "
                    "updated_at = :updated_at "
                    "WHERE id = :id AND owner_user_id = :owner"
                ),
                {
                    "allowed": 1 if allowed else 0,
                    "updated_at": time_ptr(utc_now()),
                    "id": runner_id,
                    "owner": owner_user_id,
                },
            )
            if (result.rowcount or 0) > 0:
                return
            row = (
                await conn.execute(
                    text(
                        "SELECT id FROM runners WHERE id = :id "
                        "AND owner_user_id = :owner LIMIT 1"
                    ),
                    {"id": runner_id, "owner": owner_user_id},
                )
            ).first()
        if row is None:
            raise RunnerNotFoundError()

    # ---------- Active tasks of a Run ----------

    async def active_runner_tasks_for_run(
        self, run_id: str
    ) -> list[models.RunnerTask] | None:
        trimmed = (run_id or "").strip()
        if trimmed == "":
            return None
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT * FROM runner_tasks "
                        "WHERE status IN (:queued, :leased, :running)"
                    ),
                    {
                        "queued": constants.RunnerTaskQueued,
                        "leased": constants.RunnerTaskLeased,
                        "running": constants.RunnerTaskRunning,
                    },
                )
            ).all()
        out: list[models.RunnerTask] = []
        for row in rows:
            task = runner_task_from_row(row)
            if task.run_id == trimmed:
                out.append(task)
        return out

    async def cancel_runner_tasks_for_run(
        self, run_id: str, now: dt.datetime
    ) -> list[str]:
        tasks = await self.active_runner_tasks_for_run(run_id)
        ids: list[str] = []
        for task in tasks or []:
            await self.cancel_runner_task(task.id, now)
            ids.append(task.id)
        return ids

    # ---------- Sharing with projects ----------

    async def _writable_project(
        self, project_id: str, user_id: int
    ) -> models.Project | None:
        """Membership-checked project read (writableRunnerProject)."""
        if (project_id or "") == "" or user_id <= 0:
            return None
        project = await self.projects.project(project_id)
        if (
            project is None
            or project.id != project_id
            or project.archived_at is not None
        ):
            return None
        if not project_rules.project_has_writable_member(project, user_id):
            return None
        return project

    @staticmethod
    def _shared_by_writable_owner(
        runner: models.Runner, project: models.Project
    ) -> bool:
        return runner_rules.runner_shared_with_project(
            runner, project.id
        ) and project_rules.project_has_writable_member(project, runner.owner_user_id)

    async def can_assign_project_run(
        self,
        conn,
        context: models.TelemetryContext,
        runner: models.Runner | None,
    ) -> bool:
        """Admission-time membership and grant recheck on the caller's link."""
        project_id = (context.project_id or "").strip()
        if project_id == "":
            return False
        project = await self.projects.project_in_tx(conn, project_id)
        if project is None or not (
            project.id == project_id
            and project.archived_at is None
            and project_rules.project_has_writable_member(
                project, context.responsible_user_id
            )
        ):
            return False
        if runner is not None:
            return runner.id == context.execution_runner_id and (
                self._shared_by_writable_owner(runner, project)
            )
        if (context.execution_runner_id or "") == "":
            return True
        row = (
            await conn.execute(
                text(
                    "SELECT owner_user_id, status FROM runners WHERE id = :id LIMIT 1"
                ),
                {"id": context.execution_runner_id},
            )
        ).first()
        if row is None:
            return False
        owner = row._mapping["owner_user_id"]
        return (owner is None or int(owner) == 0) and (
            row._mapping["status"] == constants.RunnerStatusOnline
        )

    @staticmethod
    def _in_conversation(
        project_id: str, owned: bool, shared: bool, writable: bool
    ) -> bool:
        return shared or (owned and (project_id == "" or writable))

    async def can_use_runner(
        self, runner: models.Runner, project_id: str, user_id: int
    ) -> bool:
        if project_id == "":
            return user_id > 0 and runner.owner_user_id == user_id
        project = await self._writable_project(project_id, user_id)
        return project is not None and self._shared_by_writable_owner(runner, project)

    async def can_use_conversation_runner(
        self, runner: models.Runner, project_id: str, user_id: int
    ) -> bool:
        project = await self._writable_project(project_id, user_id)
        owned = user_id > 0 and runner.owner_user_id == user_id
        shared = project is not None and self._shared_by_writable_owner(
            runner, project
        )
        return self._in_conversation(project_id, owned, shared, project is not None)

    async def runners_for_user(
        self, user_id: int, project_id: str
    ) -> list[RunnerProjectView]:
        project = await self._writable_project(project_id, user_id)
        writable = project is not None
        out: list[RunnerProjectView] = []
        for runner in await self.runners():
            owned = user_id > 0 and runner.owner_user_id == user_id
            shared = writable and self._shared_by_writable_owner(runner, project)
            if not (owned or shared):
                continue
            out.append(
                RunnerProjectView(
                    runner=runner,
                    can_use_in_project=shared,
                    can_use_in_conversation=self._in_conversation(
                        project_id, owned, shared, writable
                    ),
                    supports_conversation=runner_rules.runner_supports_conversation_cli(
                        runner
                    ),
                )
            )
        return out

    async def set_runner_shared_projects(
        self, runner_id: str, user_id: int, project_ids: list[str]
    ) -> None:
        """Replace the grant list and clear preferences for revoked projects."""
        ids = sorted({(value or "").strip() for value in project_ids})
        for project_id in ids:
            if await self._writable_project(project_id, user_id) is None:
                raise RunnerProjectDeniedError()
        async with self.engine.begin() as conn:
            row = await self._lock_runner(conn, runner_id)
            if row is None:
                raise RunnerNotFoundError()
            owner = row._mapping["owner_user_id"]
            if user_id <= 0 or owner is None or int(owner) != user_id:
                raise RunnerShareForbiddenError()
            await conn.execute(
                text(
                    "UPDATE runners SET shared_project_ids = :ids, "
                    "updated_at = :updated_at WHERE id = :id"
                ),
                {
                    "ids": json_text(ids or None),
                    "updated_at": time_ptr(utc_now()),
                    "id": runner_id,
                },
            )
            if ids:
                placeholders = ", ".join(f":p{n}" for n in range(len(ids)))
                params: dict[str, object] = {"id": runner_id}
                params.update({f"p{n}": value for n, value in enumerate(ids)})
                await conn.execute(
                    text(
                        "DELETE FROM user_project_runner_prefs "
                        "WHERE default_runner_id = :id "
                        f"AND project_id NOT IN ({placeholders})"
                    ),
                    params,
                )
            else:
                await conn.execute(
                    text(
                        "DELETE FROM user_project_runner_prefs "
                        "WHERE default_runner_id = :id"
                    ),
                    {"id": runner_id},
                )

    async def _project_runner_preference(
        self, user_id: int, project_id: str
    ) -> tuple[models.Runner | None, str]:
        project = await self._writable_project(project_id, user_id)
        if project is None:
            return None, ""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT default_runner_id, selection_mode "
                        "FROM user_project_runner_prefs "
                        "WHERE user_id = :uid AND project_id = :pid LIMIT 1"
                    ),
                    {"uid": user_id, "pid": project_id},
                )
            ).first()
        if row is None:
            return None, ""
        mode = str(row._mapping["selection_mode"] or "")
        if mode in (
            constants.RunnerSelectionModeAuto,
            constants.RunnerSelectionModePlatform,
        ):
            return None, mode
        runner = await self.runner(str(row._mapping["default_runner_id"] or ""))
        if runner is None or not self._shared_by_writable_owner(runner, project):
            return None, ""
        return runner, ""

    async def project_default_runner(
        self, user_id: int, project_id: str
    ) -> models.Runner | None:
        runner, _ = await self._project_runner_preference(user_id, project_id)
        return runner

    async def resolve_runner_defaults(
        self, user_id: int, project_id: str
    ) -> RunnerDefaults:
        return await self._resolve_runner_defaults(user_id, project_id, False)

    async def resolve_conversation_runner_defaults(
        self, user_id: int, project_id: str
    ) -> RunnerDefaults:
        return await self._resolve_runner_defaults(user_id, project_id, True)

    async def _resolve_runner_defaults(
        self, user_id: int, project_id: str, conversation: bool
    ) -> RunnerDefaults:
        defaults = RunnerDefaults(
            personal_runner_id=await self.default_runner(user_id)
        )
        runner, mode = await self._project_runner_preference(user_id, project_id)
        if mode != "":
            # Both modes suppress the personal fallback; conversations use the
            # platform even when SOPs in the project are assigned automatically.
            defaults.project_runner_mode = mode
            return defaults
        if runner is not None:
            defaults.project_runner_id = runner.id
            if not conversation or runner_rules.runner_supports_conversation_cli(
                runner
            ):
                defaults.runner = runner
                return defaults
        if defaults.personal_runner_id == "":
            return defaults
        personal = await self.runner(defaults.personal_runner_id)
        if personal is None:
            return defaults
        if conversation:
            if runner_rules.runner_supports_conversation_cli(
                personal
            ) and await self.can_use_conversation_runner(personal, project_id, user_id):
                defaults.runner = personal
        elif (project_id == "" and personal.owner_user_id == 0) or await self.can_use_runner(
            personal, project_id, user_id
        ):
            defaults.runner = personal
        return defaults

    async def set_project_default_runner(
        self, user_id: int, project_id: str, runner_id: str
    ) -> None:
        await self.set_project_runner_preference(
            user_id, project_id, runner_id, ""
        )

    async def set_project_runner_preference(
        self, user_id: int, project_id: str, runner_id: str, mode: str
    ) -> None:
        if user_id <= 0 or project_id == "":
            raise RunnerProjectDeniedError()
        if mode == "" and runner_id == "":
            async with self.engine.begin() as conn:
                await conn.execute(
                    text(
                        "DELETE FROM user_project_runner_prefs "
                        "WHERE user_id = :uid AND project_id = :pid"
                    ),
                    {"uid": user_id, "pid": project_id},
                )
            return
        project = await self._writable_project(project_id, user_id)
        if project is None:
            raise RunnerProjectDeniedError()
        values = {
            "user_id": user_id,
            "project_id": project_id,
            "default_runner_id": runner_id,
            "selection_mode": mode,
        }
        if mode != "":
            if runner_id != "" or mode not in (
                constants.RunnerSelectionModeAuto,
                constants.RunnerSelectionModePlatform,
            ):
                raise ValueError(INVALID_PROJECT_RUNNER_MODE)
            async with self.engine.begin() as conn:
                await upsert(
                    conn, "user_project_runner_prefs", values, is_mysql=self._is_mysql()
                )
            return
        async with self.engine.begin() as conn:
            row = await self._lock_runner(conn, runner_id)
            if row is None:
                raise RunnerNotFoundError()
            if not self._shared_by_writable_owner(runner_from_row(row), project):
                raise RunnerProjectDeniedError()
            await upsert(
                conn, "user_project_runner_prefs", values, is_mysql=self._is_mysql()
            )


__all__ = [
    "INVALID_PROJECT_RUNNER_MODE",
    "PLATFORM_RUNNER_SETTINGS_ID",
    "QUEUED_TASK_OFFLINE_GRACE",
    "RUN_LIMIT_MESSAGE",
    "RunnerDefaults",
    "RunnerNotFoundError",
    "RunnerProjectDeniedError",
    "RunnerProjectView",
    "RunnerRenameForbiddenError",
    "RunnerShareForbiddenError",
    "RunnerTaskLeaseLostError",
    "RunnerTaskNotClaimableError",
    "RunnersRepo",
    "runner_from_row",
    "runner_task_from_row",
    "runner_task_payload_bytes",
    "runner_task_row_values",
    "runner_write_values",
    "scrub_runner_task_credentials",
]