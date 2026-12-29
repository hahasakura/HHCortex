"""Every scenario runs against the SQLite test store and the real MySQL dialect when ``AGENTFLOW_TEST_MYSQL_DSN`` is set. Concurrent queue admission is serialized on SQLite because its test store shares one connection; on MySQL it runs 16 interleaved admissions, and a second gated test opens two stores to race across connections."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import datetime as dt
import os
import re
import secrets

import pytest
import sqlalchemy.ext.asyncio as sa_asyncio
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.domain import evolution as evolution_domain
from hhcortex.repo._db import json_text, utc_now
from hhcortex.repo.evolution import content_hash

_WRITE_SQL_RE = re.compile(
    r"^(?:INSERT(?:\s+OR\s+IGNORE|\s+IGNORE)?\s+INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM)"
    r"\s+[`\"]?(\w+)[`\"]?",
    re.IGNORECASE,
)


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
        if request.param == "mysql" and not st.is_mysql():
            raise AssertionError("MySQL acceptance requires the real MySQL dialect")
        yield st
    finally:
        await st.close()


class _InjectedWriteFailure(RuntimeError):
    """Simulates a database write error inside an asset transaction."""


@contextlib.contextmanager
def _fail_writes_to(table: str):
    """Make every write statement targeting ``table`` fail before it runs."""
    state = {"table": table, "hits": 0}
    original = sa_asyncio.AsyncConnection.execute

    async def execute(conn, statement, *args, **kwargs):
        normalized = " ".join(str(statement).split())
        match = _WRITE_SQL_RE.match(normalized)
        if match is not None and match.group(1) == state["table"]:
            state["hits"] += 1
            raise _InjectedWriteFailure("injected evolution write failure")
        return await original(conn, statement, *args, **kwargs)

    sa_asyncio.AsyncConnection.execute = execute
    try:
        yield state
    finally:
        sa_asyncio.AsyncConnection.execute = original


async def _cleanup_base(st: repo.MysqlStore, base: str) -> None:
    """Remove every row keyed by the unique ``base`` prefix (MySQL only)."""
    if not st.is_mysql():
        return
    like = base + "%"
    deletes = (
        "DELETE FROM evo_replays WHERE id LIKE :like OR proposal_id LIKE :like",
        (
            "DELETE FROM evo_queue WHERE id LIKE :like OR finding_id LIKE :like "
            "OR asset_id LIKE :like OR project_id LIKE :like"
        ),
        (
            "DELETE FROM evo_proposals WHERE id LIKE :like OR asset_id LIKE :like "
            "OR project_id LIKE :like"
        ),
        (
            "DELETE FROM evo_findings WHERE id LIKE :like OR asset_id LIKE :like "
            "OR project_id LIKE :like"
        ),
        "DELETE FROM asset_versions WHERE asset_id LIKE :like",
        "DELETE FROM evo_asset_gates WHERE asset_id LIKE :like",
        "DELETE FROM evo_policies WHERE asset_id LIKE :like OR project_id LIKE :like",
        "DELETE FROM evo_sop_policies WHERE project_id LIKE :like OR workflow_id LIKE :like",
        "DELETE FROM run_asset_pins WHERE run_id LIKE :like OR asset_id LIKE :like",
        (
            "DELETE FROM evo_signals WHERE id LIKE :like OR run_id LIKE :like "
            "OR project_id LIKE :like"
        ),
        "DELETE FROM evo_samples WHERE project_id LIKE :like OR run_id LIKE :like",
        "DELETE FROM rules WHERE id LIKE :like",
        "DELETE FROM agents WHERE id LIKE :like",
    )
    async with st.engine.begin() as conn:
        for statement in deletes:
            await conn.execute(text(statement), {"like": like})


async def _queue_fixture(
    st: repo.MysqlStore, base: str
) -> list[models.EvoProposal]:
    await st.catalog.put_rule(
        models.RuleDefinition(
            id=base, name="共享规则", shared=True, content="initial"
        )
    )
    out: list[models.EvoProposal] = []
    for i in range(2):
        project = f"{base}-p{i}"
        finding = models.EvoFinding(
            id=f"{base}-f{i}",
            project_id=project,
            asset_kind=constants.EvoAssetRule,
            asset_id=base,
            status=constants.EvoFindingOpen,
            title=f"问题{i}",
        )
        await st.evolution.put_evo_finding(finding)
        out.append(
            models.EvoProposal(
                id=f"{base}-p{i}",
                project_id=project,
                finding_id=finding.id,
                asset_kind=finding.asset_kind,
                asset_id=base,
                status=constants.EvoProposalDrafting,
            )
        )
    return out


async def _insert_legacy_proposal(
    st: repo.MysqlStore, proposal: models.EvoProposal
) -> None:
    """Insert a proposal row as legacy history without touching findings."""
    async with st.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO evo_proposals (revision, id, project_id, status, "
                "asset_kind, asset_id, payload, created_at, updated_at) VALUES "
                "(0, :id, :project_id, :status, :asset_kind, :asset_id, :payload, NULL, NULL)"
            ),
            {
                "id": proposal.id,
                "project_id": proposal.project_id,
                "status": proposal.status,
                "asset_kind": proposal.asset_kind,
                "asset_id": proposal.asset_id,
                "payload": json_text(proposal),
            },
        )


async def test_evolution_repo_versions_and_proposals(store: repo.MysqlStore) -> None:
    evolution = store.evolution
    base = f"evo-{repo.rand_text()}"
    agent_id = f"{base}-coder"
    p1, p2 = f"{base}-p1", f"{base}-p2"
    proposal_id = f"{base}-evp-1"
    replay_id = f"{base}-evr-1"
    try:
        assert await evolution.evo_level(constants.EvoAssetAgent, agent_id) == (
            constants.EvoDefaultLevel
        )
        await evolution.put_evo_policy(
            models.EvoPolicy(
                asset_kind=constants.EvoAssetAgent,
                asset_id=agent_id,
                project_id=p1,
                level=9,
            )
        )
        assert await evolution.evo_level(constants.EvoAssetAgent, agent_id) == (
            evolution_domain.normalize_evo_level(9)
        )
        with pytest.raises(
            ValueError, match="evolution policy needs a valid asset kind and id"
        ):
            await evolution.put_evo_policy(
                models.EvoPolicy(asset_kind="skill", asset_id="x")
            )

        bodies = ["v1 正文", "v2 正文", "v1 正文"]
        for i, body in enumerate(bodies):
            version = await evolution.append_asset_version(
                models.AssetVersion(
                    asset_kind=constants.EvoAssetAgent,
                    asset_id=agent_id,
                    content=body,
                    source=constants.EvoVersionManual,
                )
            )
            assert version.version == i + 1
            assert version.hash == content_hash(body)
        versions = await evolution.asset_versions(constants.EvoAssetAgent, agent_id)
        assert len(versions) == 3
        assert versions[0].version == 3
        assert versions[0].content == "v1 正文"
        latest = await evolution.latest_asset_version(
            constants.EvoAssetAgent, agent_id
        )
        assert latest is not None and latest.version == 3
        by_hash = await evolution.asset_version_by_hash(
            constants.EvoAssetAgent, agent_id, content_hash("v1 正文")
        )
        assert by_hash is not None and by_hash.version == 3
        v2 = await evolution.asset_version(constants.EvoAssetAgent, agent_id, 2)
        assert v2 is not None and v2.content == "v2 正文"
        other = await evolution.append_asset_version(
            models.AssetVersion(
                asset_kind=constants.EvoAssetRule, asset_id=agent_id, content="rule"
            )
        )
        assert other.version == 1

        p = models.EvoProposal(
            id=proposal_id,
            project_id=p1,
            asset_kind=constants.EvoAssetAgent,
            asset_id=agent_id,
            status=constants.EvoProposalValidating,
            base_content="v1 正文",
        )
        p.replays = [models.EvoReplay(id="ignored")]
        await evolution.put_evo_proposal(p)
        replay = models.EvoReplay(
            id=replay_id,
            proposal_id=proposal_id,
            group=constants.EvoGroupDiagnosis,
            source_run_id="run-a",
            status="running",
            overrides=models.EvoAssetOverride(
                agent_prompts={"coder": "候选正文"}
            ),
        )
        await evolution.put_evo_replay(replay)
        got = await evolution.evo_proposal(proposal_id)
        assert got is not None
        assert len(got.replays) == 1 and got.replays[0].id == replay_id
        overrides = await evolution.evo_replay_overrides(replay_id)
        assert overrides is not None
        assert overrides.agent_prompts["coder"] == "候选正文"
        opened = await evolution.open_evo_proposal_for_asset(
            constants.EvoAssetAgent, agent_id
        )
        assert opened is not None and opened.id == proposal_id
        p = got
        p.status = constants.EvoProposalReleased
        await evolution.put_evo_proposal(p)
        assert (
            await evolution.open_evo_proposal_for_asset(
                constants.EvoAssetAgent, agent_id
            )
            is None
        )
        listed = await evolution.evo_proposals(
            p1, 10, [constants.EvoProposalReleased]
        )
        assert len(listed) == 1
        assert await evolution.evo_proposals(p2, 10) == []
    finally:
        await _cleanup_base(store, base)


async def test_evolution_proposal_cas_and_watch_occupancy(
    store: repo.MysqlStore,
) -> None:
    evolution = store.evolution
    base = f"evo-{repo.rand_text()}"
    try:
        ps = await _queue_fixture(store, base)
        p, queued, created = await evolution.submit_evo_proposal(
            ps[0], f"{base}-q0", ""
        )
        assert created is True and queued is None
        stale = copy.deepcopy(p)
        p.candidate_content = "candidate"
        p.summary.passed = True
        p.status = constants.EvoProposalPending
        await evolution.put_evo_proposal(p)
        loaded = await evolution.evo_proposal(p.id)
        assert loaded is not None
        p = loaded
        p.status = constants.EvoProposalCanary
        p.canary = models.EvoCanary(status=constants.EvoCanaryRunning)
        await evolution.put_evo_proposal(p)
        loaded = await evolution.evo_proposal(p.id)
        assert loaded is not None
        p = loaded
        with pytest.raises(repo.EvoStaleError):
            await evolution.release_evo_proposal(p, 0, "", False, 5)
        assert p.canary is not None
        p.canary.status = constants.EvoCanaryPassed
        await evolution.put_evo_proposal(p)
        loaded = await evolution.evo_proposal(p.id)
        assert loaded is not None
        p = loaded
        released = await evolution.release_evo_proposal(p, 0, "", False, 5)
        assert released.watch is not None
        _, queued, created = await evolution.submit_evo_proposal(
            ps[1], f"{base}-watch-q", ""
        )
        assert queued is not None and created is False
        released.watch.status = constants.EvoWatchDegraded
        await evolution.put_evo_proposal(released)
        with pytest.raises(repo.EvoBusyError):
            await evolution.submit_evo_proposal(
                ps[1], f"{base}-unused", f"{base}-watch-q"
            )
        stale.status = constants.EvoProposalValidating
        with pytest.raises(repo.EvoStaleError):
            await evolution.put_evo_proposal(stale)
        rolled = await evolution.rollback_evo_asset(
            constants.EvoAssetRule,
            base,
            content_hash("candidate"),
            1,
            0,
            "rollback",
        )
        assert rolled.version == 3
        got = await evolution.evo_proposal(p.id)
        assert got is not None
        assert got.status == constants.EvoProposalRolledBack
        assert not evolution_domain.evo_watch_active(got.watch)
        with pytest.raises(repo.EvoStaleError):
            await evolution.release_evo_proposal(p, 0, "", False, 5)
    finally:
        await _cleanup_base(store, base)


async def _drive_admission(
    stores: list[repo.MysqlStore],
    ps: list[models.EvoProposal],
    *,
    concurrent: bool,
) -> None:
    base = ps[0].asset_id

    async def submit(index: int) -> None:
        store = stores[index % len(stores)]
        await store.evolution.submit_evo_proposal(
            ps[index % 2], f"{base}-q{index}", ""
        )

    if concurrent:
        await asyncio.gather(*(submit(index) for index in range(16)))
    else:
        for index in range(16):
            await submit(index)

    st = stores[0]
    evolution = st.evolution
    current, busy = await evolution.current_evo_proposal_for_asset(
        ps[0].asset_kind, ps[0].asset_id
    )
    assert busy and current is not None
    queues: list[models.EvoQueueItem] = []
    for item in await evolution.evo_queue(ps[0].project_id):
        if item.asset_id == base and item.asset_kind == constants.EvoAssetRule:
            queues.append(item)
    for item in await evolution.evo_queue(ps[1].project_id):
        if item.asset_id == base and item.asset_kind == constants.EvoAssetRule:
            queues.append(item)
    assert len(queues) == 1
    assert queues[0].finding_id != current.finding_id

    async def count_proposals() -> int:
        async with st.engine.connect() as conn:
            count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM evo_proposals "
                        "WHERE asset_kind = :kind AND asset_id = :id"
                    ),
                    {"kind": ps[0].asset_kind, "id": base},
                )
            ).scalar()
        return int(count or 0)

    assert await count_proposals() == 1
    p = ps[0] if current.project_id != ps[0].project_id else ps[1]
    with pytest.raises(repo.EvoBusyError):
        await evolution.submit_evo_proposal(p, "unused", queues[0].id)
    current.status = constants.EvoProposalRejected
    await evolution.put_evo_proposal(current)
    assert await count_proposals() == 1
    rule = await st.catalog.rule(base)
    assert rule is not None
    rule.content = "latest live body"
    await st.catalog.put_rule(rule)
    started, queue, created = await evolution.submit_evo_proposal(
        p, "unused", queues[0].id
    )
    assert created is True and queue is None
    assert started.base_content == rule.content
    assert started.base_version == 2
    item = await evolution.evo_queue_item(queues[0].id)
    assert item is not None
    assert item.status == "started"
    assert item.proposal_id == started.id


async def test_evolution_queue_concurrent_admission(store: repo.MysqlStore) -> None:
    base = f"evo-{repo.rand_text()}"
    second: repo.MysqlStore | None = None
    try:
        ps = await _queue_fixture(store, base)
        if store.is_mysql():
            second = await repo.open_store(_dsn())
            stores = [store, second]
        else:
            stores = [store, store]
        await _drive_admission(stores, ps, concurrent=store.is_mysql())
    finally:
        await _cleanup_base(store, base)
        if second is not None:
            await second.close()


async def test_evolution_queue_mysql_concurrent_admission() -> None:
    dsn = _dsn()
    prefix = "mysql-admit-" + secrets.token_hex(6)
    stores: list[repo.MysqlStore] = []
    try:
        for _ in range(2):
            opened = await repo.open_store(dsn)
            if not opened.is_mysql():
                raise AssertionError(
                    "admission acceptance requires the real MySQL dialect"
                )
            stores.append(opened)
        ps = await _queue_fixture(stores[0], prefix)
        await _drive_admission(stores, ps, concurrent=True)
    finally:
        if stores:
            await _cleanup_base(stores[0], prefix)
        for opened in stores:
            await opened.close()


async def test_evolution_publish_and_rollback_atomic_failure(
    store: repo.MysqlStore,
) -> None:
    evolution = store.evolution
    base = f"evo-{repo.rand_text()}"
    try:
        ps = await _queue_fixture(store, base)
        p, _, created = await evolution.submit_evo_proposal(ps[0], f"{base}-q", "")
        assert created is True
        p.candidate_content = "candidate"
        p.status = constants.EvoProposalPending
        p.summary.passed = True
        await evolution.put_evo_proposal(p)
        loaded = await evolution.evo_proposal(p.id)
        assert loaded is not None
        p = loaded

        for table in ("rules", "asset_versions", "evo_proposals", "evo_findings"):
            with (
                _fail_writes_to(table) as state,
                pytest.raises(RuntimeError, match="injected evolution write failure"),
            ):
                await evolution.release_evo_proposal(p, 0, "", False, 5)
            assert state["hits"] >= 1, table
            rule = await store.catalog.rule(base)
            assert rule is not None and rule.content == "initial", table
            got = await evolution.evo_proposal(p.id)
            assert got is not None
            assert got.status == constants.EvoProposalPending, table
            assert got.revision == p.revision, table
            finding = await evolution.evo_finding(p.finding_id)
            assert finding is not None
            assert finding.status == constants.EvoFindingProposed, table
            assert len(await evolution.asset_versions(constants.EvoAssetRule, base)) == 1

        released = await evolution.release_evo_proposal(p, 0, "", False, 5)
        assert released.status == constants.EvoProposalReleased
        for table in ("rules", "asset_versions", "evo_proposals", "evo_findings"):
            with (
                _fail_writes_to(table) as state,
                pytest.raises(RuntimeError, match="injected evolution write failure"),
            ):
                await evolution.rollback_evo_asset(
                    constants.EvoAssetRule,
                    base,
                    content_hash("candidate"),
                    1,
                    0,
                    "rollback",
                )
            assert state["hits"] >= 1, table
            rule = await store.catalog.rule(base)
            assert rule is not None and rule.content == "candidate", table
            got = await evolution.evo_proposal(p.id)
            assert got is not None
            assert got.status == constants.EvoProposalReleased, table
            assert got.watch is not None and evolution_domain.evo_watch_active(
                got.watch
            ), table
            assert len(await evolution.asset_versions(constants.EvoAssetRule, base)) == 2
    finally:
        await _cleanup_base(store, base)


async def test_evolution_publication_rejects_catalog_aba(
    store: repo.MysqlStore,
) -> None:
    evolution = store.evolution
    base = f"evo-{repo.rand_text()}"
    try:
        ps = await _queue_fixture(store, base)
        p, _, _ = await evolution.submit_evo_proposal(ps[0], f"{base}-q", "")
        p.candidate_content = "candidate"
        p.status = constants.EvoProposalPending
        p.summary.passed = True
        await evolution.put_evo_proposal(p)
        loaded = await evolution.evo_proposal(p.id)
        assert loaded is not None
        p = loaded
        rule = await store.catalog.rule(base)
        assert rule is not None
        rule.content = "temporary edit"
        await store.catalog.put_rule(rule)
        rule.content = "initial"
        await store.catalog.put_rule(rule)
        with pytest.raises(repo.EvoStaleError):
            await evolution.release_evo_proposal(p, 0, "", False, 5)
        assert len(await evolution.asset_versions(constants.EvoAssetRule, base)) == 1
    finally:
        await _cleanup_base(store, base)


async def test_evolution_legacy_parallel_conflict_is_blocked(
    store: repo.MysqlStore,
) -> None:
    base = f"evo-{repo.rand_text()}"
    try:
        ps = await _queue_fixture(store, base)
        for proposal in ps:
            await _insert_legacy_proposal(store, proposal)
        with pytest.raises(repo.EvoParallelError):
            await store.evolution.submit_evo_proposal(ps[0], f"{base}-q", "")
    finally:
        await _cleanup_base(store, base)


async def test_evolution_repo_findings_pins_signals_samples(
    store: repo.MysqlStore,
) -> None:
    evolution = store.evolution
    base = f"evo-{repo.rand_text()}"
    project = f"{base}-p1"
    rule_id = f"{base}-r1"
    run_id = f"{base}-run-a"
    try:
        finding = models.EvoFinding(
            id=f"{base}-evf-1",
            project_id=project,
            asset_kind=constants.EvoAssetRule,
            asset_id=rule_id,
            status=constants.EvoFindingOpen,
            title="t",
        )
        await evolution.put_evo_finding(finding)
        opened = await evolution.open_evo_finding_for_asset(
            project, constants.EvoAssetRule, rule_id
        )
        assert opened is not None and opened.id == finding.id
        finding.status = constants.EvoFindingDismissed
        await evolution.put_evo_finding(finding)
        assert (
            await evolution.evo_findings(project, [constants.EvoFindingOpen]) == []
        )
        all_findings = await evolution.evo_findings(project)
        assert len(all_findings) == 1
        assert all_findings[0].status == constants.EvoFindingDismissed

        pins = [
            models.RunAssetPin(
                run_id=run_id,
                asset_kind=constants.EvoAssetAgent,
                asset_id=f"{base}-coder",
                version=1,
                hash="h1",
            ),
            models.RunAssetPin(
                run_id=run_id,
                asset_kind=constants.EvoAssetRule,
                asset_id=rule_id,
                version=0,
                hash="h2",
            ),
        ]
        await evolution.put_run_asset_pins(pins)
        pins[0].hash = "changed"
        await evolution.put_run_asset_pins(pins)
        got = await evolution.run_asset_pins(run_id)
        assert len(got) == 2
        assert got[0].asset_kind == constants.EvoAssetAgent
        assert got[0].hash == "h1"
        pinned = await evolution.run_ids_pinned_to(
            constants.EvoAssetRule, rule_id, None, 10
        )
        assert pinned == [run_id]

        old = utc_now() - dt.timedelta(days=30)
        await evolution.add_evo_signal(
            models.EvoSignal(
                id=f"{base}-evs-old",
                project_id=project,
                run_id=run_id,
                kind="user_feedback",
                created_at=old,
            )
        )
        await evolution.add_evo_signal(
            models.EvoSignal(
                id=f"{base}-evs-new",
                project_id=project,
                run_id=run_id,
                kind="user_feedback",
                detail="差",
            )
        )
        signals = await evolution.evo_signals(
            project, utc_now() - dt.timedelta(days=14)
        )
        assert len(signals) == 1
        assert signals[0].id == f"{base}-evs-new"

        await evolution.put_evo_sample(
            models.EvoSample(project_id=project, run_id=run_id, note="n")
        )
        await evolution.put_evo_sample(
            models.EvoSample(project_id=project, run_id=run_id, note="n2")
        )
        samples = await evolution.evo_samples(project)
        assert len(samples) == 1 and samples[0].note == "n2"
        await evolution.delete_evo_sample(project, run_id)
        assert await evolution.evo_samples(project) == []
    finally:
        await _cleanup_base(store, base)


async def test_evolution_queue_reentry_after_cancel_and_completion(
    store: repo.MysqlStore,
) -> None:
    evolution = store.evolution
    base = f"evo-{repo.rand_text()}"
    try:
        ps = await _queue_fixture(store, base)
        current, _, created = await evolution.submit_evo_proposal(
            ps[0], "unused", ""
        )
        assert created is True
        _, first, _ = await evolution.submit_evo_proposal(
            ps[1], f"{base}-queue-first", ""
        )
        assert first is not None
        await evolution.reject_evo_queue(first.id)
        _, second, _ = await evolution.submit_evo_proposal(
            ps[1], f"{base}-queue-second", ""
        )
        assert second is not None
        assert second.id == f"{base}-queue-second"
        assert second.status == "queued"
        current.status = constants.EvoProposalRejected
        await evolution.put_evo_proposal(current)
        started, queue, created = await evolution.submit_evo_proposal(
            ps[1], "unused", second.id
        )
        assert created is True and queue is None
        started.status = constants.EvoProposalRejected
        await evolution.put_evo_proposal(started)
        rule = await store.catalog.rule(base)
        assert rule is not None
        rule.content = "updated baseline after last attempt"
        await store.catalog.put_rule(rule)
        retry = copy.deepcopy(ps[1])
        retry.id = f"{base}-new-attempt"
        following, queue, created = await evolution.submit_evo_proposal(
            retry, "unused", ""
        )
        assert created is True and queue is None
        assert following.base_content == rule.content
        assert following.candidate_content == ""
        historical = await evolution.evo_proposal(started.id)
        assert historical is not None
        assert historical.status == constants.EvoProposalRejected
    finally:
        await _cleanup_base(store, base)


async def test_evolution_legacy_parallel_can_cancel_without_revival(
    store: repo.MysqlStore,
) -> None:
    evolution = store.evolution
    base = f"evo-{repo.rand_text()}"
    try:
        ps = await _queue_fixture(store, base)
        for proposal in ps:
            await _insert_legacy_proposal(store, proposal)
        loaded = await evolution.evo_proposal(ps[0].id)
        assert loaded is not None
        p = loaded
        stale = copy.deepcopy(p)
        p.status = constants.EvoProposalRejected
        await evolution.put_evo_proposal(p)
        current, busy = await evolution.current_evo_proposal_for_asset(
            p.asset_kind, p.asset_id
        )
        assert busy and current is not None
        assert current.id == ps[1].id
        current.status = constants.EvoProposalRejected
        await evolution.put_evo_proposal(current)
        with pytest.raises(repo.EvoStaleError):
            await evolution.put_evo_proposal(stale)
    finally:
        await _cleanup_base(store, base)


async def test_evolution_traffic_cas_preserves_evidence_and_baseline(
    store: repo.MysqlStore,
) -> None:
    evolution = store.evolution
    base = f"evo-{repo.rand_text()}"
    try:
        ps = await _queue_fixture(store, base)
        p, _, _ = await evolution.submit_evo_proposal(ps[0], "unused", "")
        p.status = constants.EvoProposalPending
        p.candidate_content = "candidate"
        p.summary.passed = True
        await evolution.put_evo_proposal(p)
        loaded = await evolution.evo_proposal(p.id)
        assert loaded is not None
        p = loaded
        p.status = constants.EvoProposalCanary
        p.canary = models.EvoCanary(
            status=constants.EvoCanaryRunning,
            percent=50,
            min_runs=10,
            started_at=utc_now(),
            canary=models.EvoArmStats(runs=5, clean=5),
            control=models.EvoArmStats(runs=5, clean=3, reworked=1, failed=1),
            verdict="waiting",
        )
        await evolution.put_evo_proposal(p)
        loaded = await evolution.evo_proposal(p.id)
        assert loaded is not None
        p = loaded
        changed = await evolution.adjust_evo_canary_traffic(p, 25)
        assert changed.canary is not None and p.canary is not None
        expected = copy.deepcopy(p.canary)
        expected.percent = 25
        assert changed.canary == expected
        assert changed.revision == p.revision + 1
        with pytest.raises(repo.EvoStaleError):
            await evolution.adjust_evo_canary_traffic(p, 10)
        noop = await evolution.adjust_evo_canary_traffic(changed, 25)
        assert noop.revision == changed.revision
        rule = await store.catalog.rule(base)
        assert rule is not None
        rule.content = "external change"
        await store.catalog.put_rule(rule)
        with pytest.raises(repo.EvoStaleError):
            await evolution.adjust_evo_canary_traffic(changed, 50)
        unchanged = await evolution.evo_proposal(p.id)
        assert unchanged is not None and unchanged.canary is not None
        assert unchanged.canary.percent == 25
    finally:
        await _cleanup_base(store, base)