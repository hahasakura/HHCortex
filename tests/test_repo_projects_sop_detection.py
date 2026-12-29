"""Project SOP detection settings and RSI preservation tests."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import models


async def test_put_sop_detection_preserves_enabled_at_while_enabled() -> None:
    st = await repo.open_test()
    try:
        projects = st.projects
        await projects.put_project(models.Project(id="sop-p", name="SOP", owner_id=1))
        first = dt.datetime(2026, 1, 2, 3, 4, 5)
        await projects.put_sop_detection(
            "sop-p",
            models.SOPDetectionConfig(
                enabled=True, model="model-a", enabled_at=first, configured_by=7
            ),
        )
        stored = await projects.project("sop-p")
        assert stored is not None and stored.sop_detection is not None
        assert stored.sop_detection.enabled
        assert stored.sop_detection.model == "model-a"
        assert stored.sop_detection.configured_by == 7
        assert stored.sop_detection.enabled_at == first

        # Updating an already-enabled config keeps the original enabledAt.
        later = dt.datetime(2026, 2, 2, 3, 4, 5)
        await projects.put_sop_detection(
            "sop-p",
            models.SOPDetectionConfig(enabled=True, model="model-b", enabled_at=later),
        )
        stored = await projects.project("sop-p")
        assert stored is not None and stored.sop_detection is not None
        assert stored.sop_detection.model == "model-b"
        assert stored.sop_detection.enabled_at == first

        # Disabling stores the given value; re-enabling keeps the new value.
        await projects.put_sop_detection(
            "sop-p", models.SOPDetectionConfig(enabled=False)
        )
        stored = await projects.project("sop-p")
        assert stored is not None and stored.sop_detection is not None
        assert not stored.sop_detection.enabled
        assert stored.sop_detection.enabled_at is None

        await projects.put_sop_detection(
            "sop-p",
            models.SOPDetectionConfig(enabled=True, enabled_at=later),
        )
        stored = await projects.project("sop-p")
        assert stored is not None and stored.sop_detection is not None
        assert stored.sop_detection.enabled_at == later

        with pytest.raises(LookupError, match="record not found"):
            await projects.put_sop_detection(
                "missing", models.SOPDetectionConfig(enabled=True)
            )
    finally:
        await st.close()


async def test_sop_detection_projects_lists_only_enabled_live_projects() -> None:
    st = await repo.open_test()
    try:
        projects = st.projects
        await projects.put_project(models.Project(id="b-proj", name="B", owner_id=1))
        await projects.put_project(models.Project(id="a-proj", name="A", owner_id=1))
        await projects.put_project(models.Project(id="off-proj", name="Off", owner_id=1))
        await projects.put_sop_detection(
            "b-proj", models.SOPDetectionConfig(enabled=True, model="m-b")
        )
        await projects.put_sop_detection(
            "a-proj", models.SOPDetectionConfig(enabled=True, model="m-a")
        )
        await projects.put_sop_detection(
            "off-proj", models.SOPDetectionConfig(enabled=False)
        )
        listed = await projects.sop_detection_projects()
        assert [item.id for item in listed] == ["a-proj", "b-proj"]
        assert listed[0].config.model == "m-a"
        assert listed[1].config.model == "m-b"

        # Archived projects are skipped even when detection stays enabled.
        await projects.set_project_archived(
            "a-proj", dt.datetime(2026, 3, 1, 0, 0, 0), 1
        )
        listed = await projects.sop_detection_projects()
        assert [item.id for item in listed] == ["b-proj"]

        with pytest.raises(LookupError, match="record not found"):
            await projects.put_sop_detection(
                "a-proj", models.SOPDetectionConfig(enabled=True)
            )

        # A row whose payload is not a project object is skipped.
        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO projects (id, business_domain_id, project_key, name, "
                    "owner_user_id, payload, created_at, updated_at) "
                    "VALUES (:id, '', '', 'Broken', 1, :payload, NULL, NULL)"
                ),
                {"id": "broken-proj", "payload": '"broken"'},
            )
        listed = await projects.sop_detection_projects()
        assert [item.id for item in listed] == ["b-proj"]
    finally:
        await st.close()


async def test_general_project_save_preserves_rsi_settings() -> None:
    st = await repo.open_test()
    try:
        projects = st.projects
        await projects.put_project(models.Project(id="rsi-p", name="RSI", owner_id=1))
        await projects.put_sop_detection(
            "rsi-p", models.SOPDetectionConfig(enabled=True, model="m")
        )
        budget = models.EvoBudgetConfig(
            daily_token_limit=1000, monthly_token_limit=20000, updated_by=3
        )
        await projects.put_evolution_budget("rsi-p", budget)

        saved = await projects.project("rsi-p")
        assert saved is not None
        assert saved.evolution_budget is not None
        assert saved.evolution_budget.daily_token_limit == 1000
        assert saved.evolution_budget.monthly_token_limit == 20000
        assert saved.evolution_budget.updated_by == 3

        # Saving general project settings must not clear dedicated fields.
        saved.name = "Renamed"
        saved.sop_detection = None
        saved.evolution_budget = None
        await projects.put_project(saved)
        reloaded = await projects.project("rsi-p")
        assert reloaded is not None
        assert reloaded.name == "Renamed"
        assert reloaded.sop_detection is not None
        assert reloaded.sop_detection.enabled
        assert reloaded.sop_detection.model == "m"
        assert reloaded.evolution_budget is not None
        assert reloaded.evolution_budget.monthly_token_limit == 20000

        with pytest.raises(LookupError, match="record not found"):
            await projects.put_evolution_budget(
                "missing", models.EvoBudgetConfig(daily_token_limit=1)
            )
    finally:
        await st.close()
