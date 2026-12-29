"""Tracker merge request delivery sync and status tests."""

from __future__ import annotations

import datetime as dt

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.tracker import Service, TapdStory, new_mcp_client
from hhcortex.tracker.merge_mr import utcnow
from tests.test_tracker_helpers import FakeMRDeliveryStore, MCPGateway


async def test_sync_mr_delivery_states_updates_pending_rows():
    store = FakeMRDeliveryStore()
    store.pending = [
        models.MRDeliveryState(
            mr_project="example/team-project", mriid=212, state="unknown"
        )
    ]
    svc = Service()
    svc.gongfeng = new_mcp_client("http://invalid", None)
    merged_at = dt.datetime(2026, 10, 12, 3, 8, 59)
    svc.mr_cache["example/team-project#212"] = {
        "state": "merged",
        "merged_at": merged_at,
        "at": utcnow(),
    }

    await svc.sync_mr_delivery_states(store)
    assert len(store.updates) == 1
    update = store.updates[0]
    assert update[2] == "merged"
    assert update[1] == 212
    assert update[4] == merged_at
    assert update[5] > merged_at


async def test_sync_mr_delivery_states_keeps_merged_rows_on_lookup_failure():
    store = FakeMRDeliveryStore()
    store.pending = [models.MRDeliveryState(mr_project="org/repo", mriid=1, state="merged")]
    svc = Service()
    svc.gongfeng = new_mcp_client("http://invalid", None)
    svc.mr_cache["org/repo#1"] = {"state": "unknown", "at": utcnow()}

    await svc.sync_mr_delivery_states(store)
    assert store.updates == []


async def test_discover_promote_mrs_registers_baseline_to_default():
    def respond(name: str, args: dict) -> str:
        if args.get("state") == "opened":
            return (
                '{"data":[{"iid":284,"state":"opened",'
                '"source_branch":"agentflow/integration","target_branch":"master"}]}'
            )
        return '{"data":[]}'

    gw = MCPGateway(respond)
    store = FakeMRDeliveryStore()
    store.repos = [
        models.Repository(
            gongfeng_project_id="example/team-project",
            default_branch="master",
            integrate_branch="agentflow/integration",
        )
    ]
    svc = Service()
    svc.gongfeng = gw.client()
    await svc.discover_promote_mrs(store)
    baseline = getattr(constants, "BaselinePromoteIssueID", "__baseline_promote__")
    assert len(store.ensured) == 1
    assert store.ensured[0][1] == 284
    assert store.ensured[0][2] == baseline
    assert len(store.updates) == 1
    assert store.updates[0][2] == "opened"
    assert store.updates[0][3] == "master"


async def test_tapd_repeated_sync_preserves_local_status():
    for kind in ("requirement", "bug", "task"):
        store = await repo.open_test()
        try:
            svc = Service()
            record = TapdStory(id="1001", name="original", status="new")
            created = await svc.upsert_tapd_record(
                store, "platform", "10000000", record, kind, 0, False
            )
            want_initial = "todo" if kind == "bug" else "backlog"
            assert created.status == want_initial, kind
            created.status = "todo"
            created.automation_state = "eligible"
            created.operations.append(
                models.IssueOperation(action="update", detail="状态 待规划 → 待处理")
            )
            await store.issues.put_issue(created)
            for remote in ("new", "planned", "open", "done", "closed", "new"):
                record.status = remote
                record.name = "refreshed-" + remote
                got = await svc.upsert_tapd_record(
                    store, "platform", "10000000", record, kind, 0, False
                )
                assert got.status == "todo", remote
                assert got.automation_state == "eligible", remote
                assert got.close_source == "", remote
                assert got.title == record.name, remote
                assert got.external_ref.external_state == remote, remote
                assert len(got.operations) == 1, remote
        finally:
            await store.close()


async def test_gongfeng_repeated_sync_preserves_local_status():
    for remote in ("opened", "closed"):
        payload = (
            '{"data":[{"id":10,"iid":7,"title":"refreshed","state":"' + remote + '"}]}'
        )

        def respond(name: str, args: dict, payload: str = payload) -> str:
            return payload

        gw = MCPGateway(respond)
        store = await repo.open_test()
        try:
            issue = models.Issue(
                id="gf-sync-7",
                project_id="platform",
                repository_id="repo-sync",
                source="gongfeng",
                status="backlog",
                automation_state="eligible",
                delivery_state="merged",
                delivery_mr_state="closed",
                external_ref=models.ExternalRef(
                    source="gongfeng", external_iid=7, external_state="opened"
                ),
            )
            await store.issues.put_issue(issue)
            svc = Service()
            svc.gongfeng = gw.client()
            svc.tapd = gw.client()
            await store.catalog.put_repository(
                models.Repository(
                    id="repo-sync",
                    project_id="platform",
                    provider="gongfeng",
                    gongfeng_project_id="test/repo",
                )
            )
            await svc.pull_all(store)
            got = await store.issues.issue(issue.id)
            assert got is not None
            assert got.status == "backlog"
            assert got.automation_state == "eligible"
            assert got.title == "refreshed"
            assert got.external_ref.external_state == remote
        finally:
            await store.close()