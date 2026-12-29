"""The assertions cover the ingestion contract (idempotency, conflicts, revocation, filters) and leave the analytics merge to its own module test."""

from __future__ import annotations

import asyncio
import datetime as dt
import os

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import models
from hhcortex.repo._db import utc_now


def _dsn() -> str:
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    return dsn


@pytest.fixture(params=["sqlite", "mysql"])
async def store(request: pytest.FixtureRequest) -> repo.MysqlStore:
    if request.param == "sqlite":
        st = await repo.open_test()
    else:
        st = await repo.open_store(_dsn())
    try:
        yield st
    finally:
        await st.close()


async def _drop_source(st: repo.MysqlStore, source_id: str) -> None:
    async with st.engine.begin() as conn:
        await conn.execute(
            text("DELETE FROM insight_executions WHERE source_id = :id"),
            {"id": source_id},
        )
        await conn.execute(
            text("DELETE FROM insight_sources WHERE id = :id"), {"id": source_id}
        )


def _source(source_id: str, project_id: str = "alpha") -> models.InsightSource:
    return models.InsightSource(
        id=source_id,
        project_id=project_id,
        name="external",
        user_mappings={"alice": 7},
        token_prefix="lf1",
        created_at=dt.datetime(2026, 10, 8),
        expires_at=utc_now() + dt.timedelta(hours=1),
    )


def _execution(finished_at: dt.datetime | None = None) -> models.InsightExecution:
    now = dt.datetime(2026, 10, 8, 0, 0, 0)
    return models.InsightExecution(
        id="event1",
        type="workflow_execution",
        external_execution_id="exec1",
        workflow=models.InsightWorkflow(id="flow", name="External flow"),
        external_user_id="alice",
        started_at=now - dt.timedelta(hours=1),
        finished_at=finished_at or now,
        execution_duration_ms=1500,
        status="succeeded",
        usage=[
            models.InsightUsage(
                provider="p",
                model="glm-5.3",
                input_tokens=100,
                output_tokens=20,
                cache_read_tokens=30,
                cost_usd=0.0,
                cost_status="reported",
            ),
            models.InsightUsage(
                provider="p", model="m2", input_tokens=50, output_tokens=10
            ),
        ],
    )


async def test_insight_ingestion_is_idempotent(store: repo.MysqlStore) -> None:
    insights = store.insights
    source = _source(f"ins-{repo.rand_text()}")
    concurrent = store.is_mysql()
    try:
        await insights.create_insight_source(source, f"hash-{source.id}")
        execution = _execution()

        async def ingest() -> bool:
            return await insights.ingest_insight_execution(source, execution)

        rounds = 12
        if concurrent:
            accepted = list(await asyncio.gather(*(ingest() for _ in range(rounds))))
        else:
            # The test database has one SQLite connection; ingest serializes in process
            # instead of opening overlapping write transactions.
            accepted = [await ingest() for _ in range(rounds)]
        assert accepted.count(False) == 1

        changed = _execution()
        changed.status = "failed"
        with pytest.raises(repo.InsightConflictError):
            await insights.ingest_insight_execution(source, changed)

        other_id = _execution()
        other_id.id = "another-event"
        with pytest.raises(repo.InsightConflictError):
            await insights.ingest_insight_execution(source, other_id)

        # A duplicate is reported, not stored twice.
        assert await insights.ingest_insight_execution(source, execution) is True
        stored = await insights.insight_executions(
            models.AnalyticsFilter(project_id=source.project_id)
        )
        assert [row.execution.id for row in stored] == ["event1"]
        assert stored[0].user_id == 7
        assert stored[0].execution.workflow.name == "External flow"

        now = utc_now()
        await insights.revoke_insight_source(source.id, now)
        with pytest.raises(LookupError):
            await insights.ingest_insight_execution(source, execution)
        # Revoking blocks writes but keeps the reported history.
        assert len(await insights.insight_executions(models.AnalyticsFilter())) >= 1
    finally:
        await _drop_source(store, source.id)


async def test_insight_source_lifecycle(store: repo.MysqlStore) -> None:
    insights = store.insights
    source = _source(f"ins-{repo.rand_text()}", "beta")
    token_hash = f"hash-{source.id}"
    try:
        await insights.create_insight_source(source, token_hash)
        stored = await insights.insight_source(source.id)
        assert stored is not None
        assert (stored.project_id, stored.name, stored.token_prefix) == (
            "beta",
            "external",
            "lf1",
        )
        assert stored.expires_at == source.expires_at
        assert stored.revoked_at is None

        listed = await insights.insight_sources("beta")
        assert [item.id for item in listed] == [source.id]

        active = await insights.active_insight_source(token_hash, utc_now())
        assert active is not None and active.id == source.id
        expired = source.expires_at + dt.timedelta(minutes=1)
        assert await insights.active_insight_source(token_hash, expired) is None

        later = utc_now()
        await insights.revoke_insight_source(source.id, later)
        revoked = await insights.insight_source(source.id)
        assert revoked is not None and revoked.revoked_at is not None
        # Revocation is written once; a second call keeps the first timestamp.
        await insights.revoke_insight_source(source.id, later + dt.timedelta(days=1))
        again = await insights.insight_source(source.id)
        assert again is not None and again.revoked_at == revoked.revoked_at
        assert await insights.active_insight_source(token_hash, utc_now()) is None
    finally:
        await _drop_source(store, source.id)


async def test_insight_execution_filters(store: repo.MysqlStore) -> None:
    insights = store.insights
    alpha = _source(f"ins-{repo.rand_text()}")
    beta = _source(f"ins-{repo.rand_text()}", "beta")
    first = _execution(dt.datetime(2026, 10, 8, 10, 0, 0))
    second = _execution(dt.datetime(2026, 10, 8, 12, 0, 0))
    second.id, second.external_execution_id = "event2", "exec2"
    second.external_user_id = "bob"
    foreign = _execution(dt.datetime(2026, 10, 8, 11, 0, 0))
    foreign.id, foreign.external_execution_id = "event3", "exec3"
    try:
        await insights.create_insight_source(alpha, f"hash-{alpha.id}")
        await insights.create_insight_source(beta, f"hash-{beta.id}")
        for value in (first, second):
            assert await insights.ingest_insight_execution(alpha, value) is False
        assert await insights.ingest_insight_execution(beta, foreign) is False

        async def ids(filter: models.AnalyticsFilter) -> list[str]:
            rows = await insights.insight_executions(filter)
            return [row.execution.id for row in rows if row.source_id in (alpha.id, beta.id)]

        assert await ids(models.AnalyticsFilter(project_id="alpha")) == [
            "event1",
            "event2",
        ]
        assert await ids(models.AnalyticsFilter(project_ids=[])) == []
        assert await ids(models.AnalyticsFilter(project_ids=["beta"])) == ["event3"]
        # bob has no mapping, so only mapped executions carry a user id.
        assert await ids(models.AnalyticsFilter(user_id="7")) == ["event1", "event3"]
        assert await ids(models.AnalyticsFilter(user_id="8")) == []
        assert await ids(
            models.AnalyticsFilter(
                from_=dt.datetime(2026, 10, 8, 11, 0, 0),
                to=dt.datetime(2026, 10, 8, 11, 30, 0),
            )
        ) == ["event3"]
    finally:
        await _drop_source(store, alpha.id)
        await _drop_source(store, beta.id)

