"""Shared schedule versions, publishing and asset preflight."""

from __future__ import annotations

import copy
import hashlib

from sqlalchemy import text

from hhcortex.domain import models
from hhcortex.domain.preview import is_preview_build_agent
from hhcortex.domain.shared_schedule import validate_shared_schedule_version

from ._db import json_text, payload_value, time_ptr, upsert_columns, utc_now
from ._rows import row_get

ERR_SHARED_SCHEDULE_VERSION_CONFLICT = "共享任务已有新版本，请刷新后再发布"
ERR_SHARED_SCHEDULE_REFERENCES = "共享任务引用资产不可用"


class SharedScheduleVersionConflictError(Exception):
    """Shared schedule version conflict error."""

    def __init__(self) -> None:
        super().__init__(ERR_SHARED_SCHEDULE_VERSION_CONFLICT)


class SharedScheduleReferencesError(Exception):
    """Shared schedule references error."""

    def __init__(self, detail: str = "") -> None:
        message = ERR_SHARED_SCHEDULE_REFERENCES
        if detail:
            message += "：" + detail
        super().__init__(message)


def _references_error(detail: str) -> SharedScheduleReferencesError:
    return SharedScheduleReferencesError(detail)


def _decode_version(row) -> models.SharedScheduleVersion:
    mapping = row._mapping if hasattr(row, "_mapping") else row
    raw = payload_value(row_get(mapping, "payload"))
    if not isinstance(raw, dict):
        return models.SharedScheduleVersion()
    return models.SharedScheduleVersion.from_wire(raw)


def _decode_job(raw) -> models.ScheduleJob | None:
    value = payload_value(raw)
    if not isinstance(value, dict):
        return None
    try:
        return models.ScheduleJob.from_wire(value)
    except (TypeError, ValueError, KeyError):
        return None


class SharedSchedulesMixin:
    """CatalogRepo shared AI schedule versions and publishing."""

    async def shared_schedule_versions(
        self, shared_task_id: str
    ) -> list[models.SharedScheduleVersion]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT payload FROM shared_schedule_versions "
                        "WHERE shared_task_id = :id ORDER BY version DESC"
                    ),
                    {"id": shared_task_id},
                )
            ).fetchall()
        return [_decode_version(row) for row in rows]

    async def shared_schedule_version(
        self, shared_task_id: str, version: int
    ) -> models.SharedScheduleVersion:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT payload FROM shared_schedule_versions "
                        "WHERE shared_task_id = :id AND version = :version LIMIT 1"
                    ),
                    {"id": shared_task_id, "version": version},
                )
            ).first()
        if row is None:
            raise LookupError("record not found")
        return _decode_version(row)

    async def shared_schedule_tasks(self) -> list[models.SharedScheduleVersion]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT v.payload AS payload FROM shared_schedule_versions v "
                        "JOIN (SELECT shared_task_id, MAX(version) AS version "
                        "FROM shared_schedule_versions GROUP BY shared_task_id) latest "
                        "ON v.shared_task_id = latest.shared_task_id "
                        "AND v.version = latest.version ORDER BY v.created_at DESC"
                    )
                )
            ).fetchall()
        return [_decode_version(row) for row in rows]

    async def publish_shared_schedule(
        self,
        job_id: str,
        project_id: str,
        value: models.SharedScheduleVersion,
        base_version: int,
    ) -> models.SharedScheduleVersion:
        value = copy.deepcopy(value)
        validate_shared_schedule_version(value)
        lock = self._lock_clause()
        async with self._write_tx() as conn:
            source = (
                await conn.execute(
                    text(
                        "SELECT payload FROM schedule_jobs WHERE id = :id" + lock
                    ),
                    {"id": job_id},
                )
            ).first()
            if source is None:
                raise LookupError("record not found")
            job = _decode_job(row_get(source._mapping, "payload"))
            if job is None:
                raise ValueError("schedule job payload is invalid")
            if (
                not job.skip_dispatch
                or job.shared_task_id != ""
                or job.project_id != project_id
            ):
                raise ValueError("只能从当前项目的独立 AI 定时任务发布共享版本")
            digest = hashlib.sha256(
                (project_id + "\x00" + job_id).encode("utf-8")
            ).hexdigest()
            shared_task_id = "shared-" + digest[:32]
            latest = (
                await conn.execute(
                    text(
                        "SELECT version FROM shared_schedule_versions "
                        "WHERE shared_task_id = :id ORDER BY version DESC LIMIT 1"
                    ),
                    {"id": shared_task_id},
                )
            ).first()
            latest_version = int(latest[0]) if latest is not None else 0
            if base_version != latest_version:
                raise SharedScheduleVersionConflictError()
            refs = await self._direct_schedule_references_conn(conn, job.references)
            for ref in refs:
                await self._share_schedule_reference_conn(conn, ref, project_id)
            assets = await self._shared_schedule_assets_conn(conn, job.references)
            value.assets = assets
            value.references = []
            for asset in assets:
                ref, shared, ok = await self._shared_schedule_reference_conn(
                    conn,
                    models.AssistantReference(type=asset.type, id=asset.id),
                )
                if not ok or not shared or ref.project_id != asset.project_id:
                    raise _references_error(
                        f"{asset.type}/{asset.id} 的权限或归属已变更"
                    )
                value.references.append(ref)
            value.id = shared_task_id
            value.version = latest_version + 1
            value.source_job_id = job_id
            value.source_project_id = project_id
            value.created_at = utc_now()
            await upsert_columns(
                conn,
                "shared_schedule_versions",
                {
                    "id": f"{shared_task_id}-v{value.version}",
                    "shared_task_id": shared_task_id,
                    "version": value.version,
                    "payload": json_text(value),
                    "created_at": time_ptr(value.created_at),
                },
                ["payload"],
                is_mysql=self._is_mysql(),
            )
        return value

    # --- asset preflight ---------------------------------------------------

    async def _shared_schedule_reference_conn(self, conn, ref):
        ref = copy.deepcopy(ref)
        ref.type = (ref.type or "").strip()
        ref.id = (ref.id or "").strip()
        if ref.type == "agent":
            raw = (
                await conn.execute(
                    text("SELECT payload FROM agents WHERE id = :id"),
                    {"id": ref.id},
                )
            ).first()
            value = payload_value(raw[0]) if raw is not None else None
            if isinstance(value, dict):
                profile = models.AgentDefinition.from_wire(value)
                ref.name, ref.project_id = profile.name, profile.project_id
                platform_owned = (profile.project_id or "").strip() in ("", "platform")
                return ref, profile.shared or platform_owned, True
            return ref, False, False
        if ref.type == "skill":
            raw = (
                await conn.execute(
                    text("SELECT payload FROM skills WHERE id = :id"),
                    {"id": ref.id},
                )
            ).first()
            value = payload_value(raw[0]) if raw is not None else None
            if isinstance(value, dict):
                profile = models.SkillDefinition.from_wire(value)
                ref.name, ref.project_id = profile.name, profile.project_id
                return ref, profile.shared, True
            return ref, False, False
        if ref.type == "sop":
            template = await self._generic_template_in_tx(conn, ref.id)
            if template is not None:
                wf = template.workflow
                ref.name, ref.project_id = wf.name, wf.project_id
                return ref, True, True
            raw = (
                await conn.execute(
                    text("SELECT payload FROM workflows WHERE id = :id"),
                    {"id": ref.id},
                )
            ).first()
            value = payload_value(raw[0]) if raw is not None else None
            if isinstance(value, dict):
                wf = models.WorkflowDefinition.from_wire(value)
                ref.name, ref.project_id = wf.name, wf.project_id
                return ref, wf.shared or wf.generic, True
            return ref, False, False
        return ref, False, False

    async def _direct_schedule_references_conn(self, conn, refs):
        if len(refs) > 12:
            raise _references_error("最多引用 12 个资产")
        out: list[models.AssistantReference] = []
        seen: set[str] = set()
        for raw in refs:
            ref = models.AssistantReference(
                type=(raw.type or "").strip(), id=(raw.id or "").strip()
            )
            if ref.type not in ("agent", "skill", "sop"):
                raise _references_error(
                    f"{ref.type} 不支持随 AI 定时任务共享"
                )
            key = ref.type + "/" + ref.id
            if key in seen:
                continue
            canonical, _shared, found = await self._shared_schedule_reference_conn(
                conn, ref
            )
            if ref.id == "" or not found:
                raise _references_error(f"{key} 不存在")
            seen.add(key)
            out.append(canonical)
        return out

    async def _share_schedule_reference_conn(self, conn, ref, project_id: str) -> None:
        canonical, shared, found = await self._shared_schedule_reference_conn(conn, ref)
        if not found:
            raise _references_error(f"{ref.type}/{ref.id} 不存在")
        if shared and (ref.type != "sop" or canonical.project_id != project_id):
            return
        if canonical.project_id != project_id:
            raise _references_error(
                f"{ref.type}/{ref.id} 不属于当前项目且尚未共享"
            )
        try:
            if ref.type == "agent":
                await self._share_agent_conn(conn, ref.id)
            elif ref.type == "skill":
                await self._share_skill_conn(conn, ref.id)
            elif ref.type == "sop":
                await self._share_workflow_conn(conn, ref.id)
            else:
                raise _references_error(
                    f"{ref.type} 不支持随 AI 定时任务共享"
                )
        except SharedScheduleReferencesError:
            raise
        except Exception as err:
            raise _references_error(
                f"共享 {ref.type}/{ref.id} 失败：{err}"
            ) from err

    async def _share_agent_conn(self, conn, agent_id: str) -> None:
        await self._share_agent_in_conn(conn, agent_id)

    async def _share_skill_conn(self, conn, skill_id: str) -> None:
        await self._share_skill_in_conn(conn, skill_id)

    async def _share_workflow_conn(self, conn, workflow_id: str) -> None:
        await self._share_workflow_in_conn(conn, workflow_id)

    async def _shared_schedule_assets_conn(self, conn, refs):
        direct = await self._direct_schedule_references_conn(conn, refs)
        out: list[models.SharedScheduleAsset] = []
        for ref in direct:
            _canonical, shared, found = await self._shared_schedule_reference_conn(
                conn, ref
            )
            if not found or not shared:
                raise _references_error(
                    f"{ref.type}/{ref.id} 不存在或尚未共享"
                )
            out.append(
                models.SharedScheduleAsset(
                    type=ref.type, id=ref.id, project_id=ref.project_id
                )
            )
        return out

    async def validate_shared_schedule_assets(
        self, version: models.SharedScheduleVersion
    ) -> None:
        async with self.engine.connect() as conn:
            assets = await self._shared_schedule_assets_conn(conn, version.references)
        if len(assets) != len(version.assets):
            raise _references_error("直接引用列表与共享版本不一致")
        for asset in assets:
            present = any(
                item.type == asset.type
                and item.id == asset.id
                and item.project_id == asset.project_id
                for item in version.assets
            )
            if not present:
                raise _references_error(
                    f"{asset.type}/{asset.id} 的归属已变更，请发布新版本"
                )

    async def preview_shared_schedule_publish(
        self, job_id: str, project_id: str
    ) -> models.SharedSchedulePublishPreview:
        out = models.SharedSchedulePublishPreview(
            auto_shared=[],
            already_shared=[],
            blockers=[],
        )
        job = await self.schedule_job(job_id)
        if job is None:
            raise ValueError("定时任务不存在")
        if not job.skip_dispatch or job.shared_task_id != "" or job.project_id != project_id:
            raise ValueError("只能从当前项目的独立 AI 定时任务发布共享版本")
        if len(job.references) > 12:
            out.blockers.append(
                models.SharedSchedulePublishBlocker(message="最多引用 12 个资产")
            )
        auto_seen: set[str] = set()
        already_seen: set[str] = set()

        def add_auto(typ: str, asset_id: str, name: str, via: str) -> None:
            key = typ + "\x00" + asset_id
            if key in auto_seen:
                return
            auto_seen.add(key)
            if (name or "").strip() == "":
                name = asset_id
            out.auto_shared.append(
                models.SharedSchedulePublishAsset(
                    type=typ, id=asset_id, name=name, via=via
                )
            )

        def add_already(typ: str, asset_id: str, name: str) -> None:
            key = typ + "\x00" + asset_id
            if key in already_seen or key in auto_seen:
                return
            already_seen.add(key)
            if (name or "").strip() == "":
                name = asset_id
            out.already_shared.append(
                models.SharedSchedulePublishAsset(type=typ, id=asset_id, name=name)
            )

        async def collect_private_agent(
            agent: models.AgentDefinition, via: str
        ) -> None:
            if not agent.shared:
                add_auto("agent", agent.id, agent.name, via)
            agent_label = agent.name
            if (agent_label or "").strip() == "":
                agent_label = agent.id
            dep_via = f"来自角色「{agent_label}」"
            for rule_id in agent.rules:
                item = await self.rule(rule_id)
                if item is None or item.shared or (
                    item.project_id != "" and item.project_id != agent.project_id
                ):
                    continue
                add_auto("rule", item.id, item.name, dep_via)
            for skill_id in agent.skills:
                item = await self.skill(skill_id)
                if item is None or item.shared or (
                    item.project_id != "" and item.project_id != agent.project_id
                ):
                    continue
                add_auto("skill", item.id, item.name, dep_via)

        seen_ref: set[str] = set()
        for raw in job.references:
            ref = models.AssistantReference(
                type=(raw.type or "").strip(), id=(raw.id or "").strip()
            )
            key = ref.type + "\x00" + ref.id
            if key in seen_ref:
                continue
            seen_ref.add(key)
            if ref.type not in ("agent", "skill", "sop"):
                out.blockers.append(
                    models.SharedSchedulePublishBlocker(
                        type=ref.type,
                        id=ref.id,
                        message=(
                            f"{ref.type}/{ref.id} 不支持随 AI 定时任务共享"
                            "（仅支持角色、技能、LOOP）"
                        ),
                    )
                )
                continue
            canonical, shared, found = await self._shared_schedule_reference_conn_ro(ref)
            if ref.id == "" or not found:
                out.blockers.append(
                    models.SharedSchedulePublishBlocker(
                        type=ref.type,
                        id=ref.id,
                        message=f"{ref.type}/{ref.id} 不存在",
                    )
                )
                continue
            if not shared and canonical.project_id != project_id:
                out.blockers.append(
                    models.SharedSchedulePublishBlocker(
                        type=ref.type,
                        id=ref.id,
                        name=canonical.name,
                        message=(
                            f"{ref.type}「{canonical.name}」不属于当前项目且尚未共享"
                        ),
                    )
                )
                continue
            if ref.type == "skill":
                if shared:
                    add_already("skill", canonical.id, canonical.name)
                else:
                    add_auto("skill", canonical.id, canonical.name, "直接引用")
            elif ref.type == "agent":
                if shared:
                    add_already("agent", canonical.id, canonical.name)
                else:
                    agent = await self.agent(canonical.id)
                    if agent is not None:
                        await collect_private_agent(agent, "直接引用")
            elif ref.type == "sop":
                wf = await self.workflow(canonical.id)
                if wf is None:
                    continue
                if shared and canonical.project_id != project_id:
                    add_already("sop", canonical.id, canonical.name)
                    continue
                wf_label = wf.name
                if (wf_label or "").strip() == "":
                    wf_label = wf.id
                if not shared and not wf.generic:
                    candidate = copy.deepcopy(wf)
                    candidate.shared = True
                    try:
                        await self.validate_workflow_sharing(candidate)
                    except Exception as err:
                        msg = f"LOOP「{wf_label}」无法共享：{err}"
                        blocker = models.SharedSchedulePublishBlocker(
                            type="sandbox",
                            id=wf.sandbox_profile_id,
                            message=msg,
                        )
                        if (wf.sandbox_profile_id or "").strip() != "":
                            profile = await self.sandbox(wf.sandbox_profile_id)
                            if profile is not None:
                                blocker.name = profile.name
                                if not profile.shared:
                                    blocker.message = (
                                        f"LOOP「{wf_label}」绑定的沙箱「{profile.name}」"
                                        "尚未共享（共享 LOOP 只能使用已共享的沙箱，"
                                        "请先共享该沙箱或开启自动选择沙箱）"
                                    )
                        out.blockers.append(blocker)
                    add_auto("sop", wf.id, wf.name, "直接引用")
                else:
                    add_already("sop", wf.id, wf.name)
                if not wf.generic and (wf.project_id or "").strip() != "":
                    wf_owner = (wf.project_id or "").strip()
                    agent_seen: set[str] = set()
                    for node in wf.nodes:
                        if node.type != "agent":
                            continue
                        agent_id = (node.agent_id or "").strip()
                        if (
                            agent_id == ""
                            or is_preview_build_agent(agent_id)
                            or agent_id in agent_seen
                        ):
                            continue
                        agent_seen.add(agent_id)
                        agent = await self.agent(agent_id)
                        if agent is None:
                            out.blockers.append(
                                models.SharedSchedulePublishBlocker(
                                    type="agent",
                                    id=agent_id,
                                    message=f"LOOP「{wf_label}」引用的角色「{agent_id}」不存在",
                                )
                            )
                            continue
                        owner = (agent.project_id or "").strip()
                        if owner == "" or (owner != wf_owner and not agent.shared):
                            out.blockers.append(
                                models.SharedSchedulePublishBlocker(
                                    type="agent",
                                    id=agent.id,
                                    name=agent.name,
                                    message=(
                                        f"LOOP「{wf_label}」引用的角色「{agent.name}」"
                                        "不属于当前项目且尚未共享"
                                    ),
                                )
                            )
                            continue
                        if not agent.shared:
                            await collect_private_agent(
                                agent, f"来自 LOOP「{wf_label}」"
                            )
        out.can_publish = len(out.blockers) == 0
        return out

    async def _shared_schedule_reference_conn_ro(self, ref):
        async with self.engine.connect() as conn:
            return await self._shared_schedule_reference_conn(conn, ref)