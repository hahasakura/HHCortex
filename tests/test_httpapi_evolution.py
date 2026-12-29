"""HTTP API tests for the evolution domain."""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hhcortex.domain import constants, models
from hhcortex.httpapi import create_app, evolution, new_server
from hhcortex.repo import open_test
from hhcortex.repo import users as users_repo

AUTH_COOKIE = "agentflow_user"


class FakeAuthClient:
    def __init__(self, users: dict[str, Any] | None = None) -> None:
        self.users = dict(users or {})
        self._config: dict[str, Any] = {
            "session_secret": "test-secret",
            "app_domain": "",
            "auth_host": "",
            "app_token": "",
            "login_url": "",
        }

    def parse_signed_user(self, token: str) -> Any:
        user = self.users.get(token)
        if user is None:
            raise ValueError("invalid token")
        return user

    def config(self) -> dict[str, Any]:
        return dict(self._config)


def _headers(token: str) -> dict[str, str]:
    return {"Cookie": AUTH_COOKIE + "=" + token, "Origin": "http://testserver"}


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


@asynccontextmanager
async def _store() -> AsyncIterator[Any]:
    store = await open_test()
    try:
        yield store
    finally:
        await store.close()


@asynccontextmanager
async def _client(server: Any) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(server)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
    ) as client:
        yield client


async def _seed(store: Any) -> SimpleNamespace:
    from hhcortex.auth.types import AuthUser

    await store.users.put_user(models.User(id=3101, login_name="evo-owner", chinese_name="进化"))
    await store.users.put_user(models.User(id=3102, login_name="evo-viewer", chinese_name="查看"))
    await store.users.put_user(models.User(id=3103, login_name="evo-outsider", chinese_name="外部"))
    await store.users.put_user(models.User(id=3104, login_name="evo-admin", chinese_name="管理员"))
    await store.users.put_user(models.User(id=3105, login_name="evo-editor", chinese_name="编辑"))
    await store.users.update_user_credentials(
        3101, users_repo.UserCredentialUpdate(code_buddy_api_key="ck_evo_test")
    )
    await store.users.grant_platform_admin("evo-admin")
    await store.projects.put_project(
        models.Project(
            id="evo-p",
            key="EVO",
            name="进化测试",
            owner_id=3101,
            members=[
                models.ProjectMember(user_id=3102, role="viewer"),
                models.ProjectMember(user_id=3105, role="editor"),
            ],
        )
    )
    await store.projects.put_project(models.Project(id="evo-other", key="OTH", name="其他项目", owner_id=3101))
    agent = models.AgentDefinition(
        id="evo-coder",
        name="进化开发",
        project_id="evo-p",
        executor_id="mock",
        prompt="原始正文：请完成开发任务并自测。",
    )
    await store.catalog.put_agent(agent)
    rule = models.RuleDefinition(
        id="evo-rule",
        name="进化规则",
        project_id="evo-p",
        content="规则正文：先写测试。",
    )
    await store.catalog.put_rule(rule)
    wf = models.WorkflowDefinition(
        id="evo-wf",
        name="进化流程",
        project_id="evo-p",
        nodes=[
            models.WorkflowNode(
                id="code",
                name="开发",
                type="agent",
                agent_id=agent.id,
                executor_id="mock",
                max_attempts=1,
            )
        ],
    )
    await store.catalog.put_workflow(wf)
    stored_wf = await store.catalog.workflow(wf.id)
    auth = FakeAuthClient(
        {
            "owner-token": AuthUser(id=3101, login_name="evo-owner", chinese_name="进化"),
            "viewer-token": AuthUser(id=3102, login_name="evo-viewer", chinese_name="查看"),
            "outsider-token": AuthUser(id=3103, login_name="evo-outsider", chinese_name="外部"),
            "admin-token": AuthUser(id=3104, login_name="evo-admin", chinese_name="管理员"),
            "editor-token": AuthUser(id=3105, login_name="evo-editor", chinese_name="编辑"),
        }
    )
    return SimpleNamespace(
        store=store,
        agent=agent,
        rule=rule,
        wf=stored_wf,
        auth_client=auth,
    )


async def _server(store: Any, seed: SimpleNamespace, engine: Any = None) -> Any:
    server = new_server(store=store, engine=engine, docker_ready=False, auth_client=seed.auth_client)
    evolution.register_routes(server)
    return server


async def _seed_run(
    store: Any,
    seed: SimpleNamespace,
    run_id: str,
    status: str = "succeeded",
    node_status: str = "succeeded",
    node_error: str = "",
) -> models.Run:
    now = _now()
    run = models.Run(
        id=run_id,
        workflow_id=seed.wf.id,
        status=status,
        input="实现登录页 " + run_id,
        workflow_snapshot=seed.wf,
        execution_context=models.TelemetryContext(project_id="evo-p"),
        nodes={
            "code": models.NodeRun(
                node_id="code",
                status=node_status,
                error=node_error,
                finished_at=now,
            )
        },
        created_at=now,
        updated_at=now,
    )
    await store.runs.put_run(run)
    return run


async def _seed_finding(store: Any, seed: SimpleNamespace, finding_id: str = "evf-test") -> Any:
    finding = models.EvoFinding(
        id=finding_id,
        project_id="evo-p",
        asset_kind=constants.EvoAssetAgent,
        asset_id=seed.agent.id,
        asset_name=seed.agent.name,
        title="测试问题",
        status=constants.EvoFindingOpen,
        created_at=_now(),
        updated_at=_now(),
    )
    await store.evolution.put_evo_finding(finding)
    stored = await store.evolution.evo_finding(finding_id)
    return stored if stored is not None else finding


async def _seed_pending_proposal(
    store: Any, seed: SimpleNamespace, proposal_id: str = "evp-pending", status: str = constants.EvoProposalPending
) -> Any:
    proposal = models.EvoProposal(
        id=proposal_id,
        project_id="evo-p",
        asset_kind=constants.EvoAssetAgent,
        asset_id=seed.agent.id,
        asset_name=seed.agent.name,
        title="补充自测要求",
        status=status,
        base_content=seed.agent.prompt,
        base_hash=seed.agent.prompt and __import__(
            "hhcortex.domain.evolution", fromlist=["content_hash"]
        ).content_hash(seed.agent.prompt),
        candidate_content=seed.agent.prompt + "\n提交前必须运行单元测试。",
        summary=models.EvoReplaySummary(total=1, finished=1, fixed=1, passed=True, verdict="通过"),
        created_at=_now(),
        updated_at=_now(),
    )
    await store.evolution.put_evo_proposal(proposal)
    stored = await store.evolution.evo_proposal(proposal_id)
    return stored if stored is not None else proposal


async def test_evolution_overview_windows_and_project_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        first = server.handlers["evolution"]
        evolution.register_routes(server)
        assert server.handlers["evolution"] is first and server.evolution is first
        async with _client(server) as client:
            missing = await client.get("/api/evolution/overview")
            assert missing.status_code == 400
            assert missing.json()["error"] == "请先选择项目"

            unknown = await client.get("/api/evolution/overview?projectId=ghost")
            assert unknown.status_code == 404
            assert unknown.json()["error"] == "项目不存在"

            default_days = await client.get("/api/evolution/overview?projectId=evo-p")
            assert default_days.status_code == 200
            body = default_days.json()
            assert body["projectId"] == "evo-p"
            assert body["windowDays"] == 14
            assert body["autoEnabled"] is False
            assert body["findings"] == []
            assert body["health"] == []
            assert isinstance(body["sops"], list)

            capped = await client.get("/api/evolution/overview?projectId=evo-p&days=999")
            assert capped.status_code == 200
            assert capped.json()["windowDays"] == 60

            invalid = await client.get("/api/evolution/overview?projectId=evo-p&days=abc")
            assert invalid.status_code == 200
            assert invalid.json()["windowDays"] == 14


async def test_evolution_auth_reader_writer_and_platform_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        async with _client(server) as client:
            anon = await client.get("/api/evolution/overview?projectId=evo-p")
            assert anon.status_code == 401
            assert anon.json()["error"] == "authentication required"

            outsider = await client.get(
                "/api/evolution/overview?projectId=evo-p", headers=_headers("outsider-token")
            )
            assert outsider.status_code == 403
            assert outsider.json()["error"] == "只有项目成员可以查看该项目的RSI工作台"

            viewer = await client.get("/api/evolution/overview?projectId=evo-p", headers=_headers("viewer-token"))
            assert viewer.status_code == 200

            denied_write = await client.put(
                "/api/evolution/policies/agent/evo-coder",
                json={"level": 1},
                headers=_headers("viewer-token"),
            )
            assert denied_write.status_code == 403
            assert denied_write.json()["error"] == "只有项目成员、项目 Owner 或平台管理员可以修改该项目的内容"

            editor_write = await client.put(
                "/api/evolution/policies/agent/evo-coder",
                json={"level": 1},
                headers=_headers("editor-token"),
            )
            assert editor_write.status_code == 200
            assert editor_write.json()["level"] == 1

            admin_write = await client.put(
                "/api/evolution/policies/agent/evo-coder",
                json={"level": 1},
                headers=_headers("admin-token"),
            )
            assert admin_write.status_code == 200


async def test_evolution_findings_dismiss_snooze_and_queue_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        finding = await _seed_finding(store, seed)
        async with _client(server) as client:
            listed = await client.get("/api/evolution/findings?projectId=evo-p&status=open")
            assert listed.status_code == 200
            assert [item["id"] for item in listed.json()] == [finding.id]

            empty = await client.get("/api/evolution/findings?projectId=evo-p&status=resolved")
            assert empty.status_code == 200
            assert empty.json() == []

            missing = await client.post("/api/evolution/findings/ghost/dismiss", json={"reason": "误报"})
            assert missing.status_code == 404
            assert missing.json()["error"] == "问题不存在"

            snoozed = await client.post(
                "/api/evolution/findings/" + finding.id + "/snooze", json={"days": 7}
            )
            assert snoozed.status_code == 200
            assert snoozed.json()["snoozedUntil"] != ""

            dismissed = await client.post(
                "/api/evolution/findings/" + finding.id + "/dismiss", json={"reason": "误报"}
            )
            assert dismissed.status_code == 200
            assert dismissed.json()["status"] == "dismissed"
            assert dismissed.json()["closeNote"] == "误报"

            again = await client.post(
                "/api/evolution/findings/" + finding.id + "/snooze", json={"days": 3}
            )
            assert again.status_code == 409
            assert again.json()["error"] == "只有待处理的问题可以暂缓"

        blocked = await _seed_finding(store, seed, "evf-blocked")
        proposal = models.EvoProposal(
            id="evp-blocked",
            project_id="evo-p",
            finding_id=blocked.id,
            asset_kind=constants.EvoAssetAgent,
            asset_id=seed.agent.id,
            status=constants.EvoProposalValidating,
        )
        await store.evolution.put_evo_proposal(proposal)
        blocked.status = constants.EvoFindingProposed
        blocked.proposal_id = proposal.id
        await store.evolution.put_evo_finding(blocked)
        async with _client(server) as client:
            refused = await client.post(
                "/api/evolution/findings/" + blocked.id + "/dismiss", json={"reason": "误报"}
            )
            assert refused.status_code == 409
            assert refused.json()["error"] == "该问题已进入改进流程，请先驳回或关闭对应的改进提案"
            stored = await store.evolution.evo_finding(blocked.id)
            assert stored is not None and stored.status == constants.EvoFindingProposed

        queued_finding = models.EvoFinding(
            id="evf-queued",
            project_id="evo-p",
            asset_kind=constants.EvoAssetRule,
            asset_id=seed.rule.id,
            asset_name=seed.rule.name,
            title="排队的问题",
            status=constants.EvoFindingOpen,
            created_at=_now(),
            updated_at=_now(),
        )
        await store.evolution.put_evo_finding(queued_finding)
        await store.evolution.submit_evo_proposal(
            models.EvoProposal(
                id="evp-q-current",
                project_id="evo-p",
                asset_kind=constants.EvoAssetRule,
                asset_id=seed.rule.id,
                status=constants.EvoProposalPending,
            ),
            "evq-seed-current",
            "",
        )
        _seeded_proposal, seeded_queue, _created = await store.evolution.submit_evo_proposal(
            models.EvoProposal(
                id="evp-q-next",
                project_id="evo-p",
                finding_id=queued_finding.id,
                asset_kind=constants.EvoAssetRule,
                asset_id=seed.rule.id,
                status=constants.EvoProposalDrafting,
            ),
            "evq-1",
            "",
        )
        assert seeded_queue is not None and seeded_queue.status == "queued"
        async with _client(server) as client:
            refused_queue = await client.post(
                "/api/evolution/findings/" + queued_finding.id + "/dismiss", json={"reason": "误报"}
            )
            assert refused_queue.status_code == 409
            assert refused_queue.json()["error"] == "该问题已排入后续改进，请先在改进任务里取消排队"


async def test_evolution_diagnose_health_and_finding_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        bad = await _seed_run(store, seed, "run-bad", "failed", "failed", "compile failed line 12")
        good = await _seed_run(store, seed, "run-good", "succeeded", "succeeded", "")
        _ = bad
        _ = good
        async with _client(server) as client:
            diag = await client.post("/api/evolution/diagnose", json={"projectId": "evo-p"})
            assert diag.status_code == 200
            body = diag.json()
            assert body["runs"] == 2
            assert body["windowDays"] == 14
            assert body["archived"] == 0
            assert len(body["findings"]) == 1
            finding = body["findings"][0]
            assert finding["assetKind"] == "agent"
            assert finding["assetId"] == seed.agent.id
            assert finding["status"] == "open"

            overview = await client.get("/api/evolution/overview?projectId=evo-p")
            assert overview.status_code == 200
            health = overview.json()["health"]
            assert len(health) == 1
            assert health[0]["assetId"] == seed.agent.id
            assert health[0]["runs"] == 2
            assert health[0]["succeeded"] == 1
            assert health[0]["failed"] == 1
            assert health[0]["openFindings"] == 1
            assert abs(health[0]["successRate"] - 0.5) < 1e-9

            first_cluster = finding["clusters"][0]
            runs = await client.get(
                "/api/evolution/findings/" + finding["id"] + "/runs?cluster=" + first_cluster["id"]
            )
            assert runs.status_code == 200
            runs_body = runs.json()
            assert runs_body["total"] == 1
            assert runs_body["complete"] is True
            assert runs_body["items"][0]["runId"] == bad.id
            assert runs_body["items"][0]["detail"] == "compile failed line 12"
            assert runs_body["items"][0]["workflowName"] == seed.wf.name

            missing_cluster = await client.get(
                "/api/evolution/findings/" + finding["id"] + "/runs?cluster=forged"
            )
            assert missing_cluster.status_code == 404

            rerun = await client.post("/api/evolution/diagnose", json={"projectId": "evo-p"})
            assert rerun.status_code == 200
            assert len(rerun.json()["findings"]) == 1
            assert rerun.json()["findings"][0]["id"] == finding["id"]


async def test_evolution_feedback_samples_and_asset_pins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        good = await _seed_run(store, seed, "run-feedback", "succeeded", "succeeded", "")
        failed = await _seed_run(store, seed, "run-failed", "failed", "failed", "boom")
        async with _client(server) as client:
            bad_feedback = await client.post(
                "/api/runs/" + good.id + "/feedback", json={"detail": "   "}, headers=_headers("owner-token")
            )
            assert bad_feedback.status_code == 400
            assert bad_feedback.json()["error"] == "请写下哪里不好"

            feedback = await client.post(
                "/api/runs/" + good.id + "/feedback",
                json={"nodeId": "code", "detail": "命名不规范"},
                headers=_headers("owner-token"),
            )
            assert feedback.status_code == 201
            fb = feedback.json()
            assert fb["projectId"] == "evo-p"
            assert fb["kind"] == "user_feedback"
            assert fb["findingId"] != ""
            assert fb["clusterId"] != ""

            again = await client.post(
                "/api/runs/" + good.id + "/feedback",
                json={"nodeId": "code", "detail": "命名不规范"},
                headers=_headers("owner-token"),
            )
            assert again.status_code == 201
            assert again.json()["findingId"] == fb["findingId"]

            overview = await client.get("/api/evolution/overview?projectId=evo-p")
            assert overview.status_code == 200
            assert any(item["id"] == fb["findingId"] for item in overview.json()["findings"])

            pinned = await client.post(
                "/api/runs/" + good.id + "/pin-sample", json={"note": "典型"}
            )
            assert pinned.status_code == 201
            assert pinned.json()["runId"] == good.id
            assert pinned.json()["note"] == "典型"

            cannot_pin = await client.post("/api/runs/" + failed.id + "/pin-sample", json={})
            assert cannot_pin.status_code == 409
            assert cannot_pin.json()["error"] == "只能把成功的业务运行设为回归样本"

            samples = await client.get("/api/evolution/samples?projectId=evo-p")
            assert samples.status_code == 200
            assert [item["runId"] for item in samples.json()] == [good.id]

            deleted = await client.delete("/api/runs/" + good.id + "/pin-sample")
            assert deleted.status_code == 200
            assert deleted.json() == {"status": "deleted"}
            samples = await client.get("/api/evolution/samples?projectId=evo-p")
            assert samples.json() == []

            missing_run = await client.get("/api/runs/ghost/asset-pins")
            assert missing_run.status_code == 404
            assert missing_run.json()["error"] == "run not found"

            pins = await client.get("/api/runs/" + good.id + "/asset-pins")
            assert pins.status_code == 200
            assert pins.json() == []

            missing_feedback = await client.post(
                "/api/runs/ghost/feedback", json={"detail": "x"}, headers=_headers("owner-token")
            )
            assert missing_feedback.status_code == 404


async def test_evolution_policies_level_guards_and_shared_assets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ENABLED", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        shared = models.AgentDefinition(
            id="evo-shared",
            name="共享角色",
            project_id="",
            shared=True,
            prompt="共享正文",
        )
        await store.catalog.put_agent(shared)
        server = await _server(store, seed)
        async with _client(server) as client:
            policies = await client.get("/api/evolution/policies?projectId=evo-p")
            assert policies.status_code == 200
            assert policies.json() == []

            missing = await client.put("/api/evolution/policies/agent/ghost", json={"level": 1})
            assert missing.status_code == 404
            assert missing.json()["error"] == "资产不存在"

            saved = await client.put(
                "/api/evolution/policies/agent/evo-coder", json={"level": 2}, headers=_headers("owner-token")
            )
            assert saved.status_code == 200
            assert saved.json()["assetKind"] == "agent"
            assert saved.json()["assetId"] == "evo-coder"
            assert saved.json()["level"] == 2

            listed = await client.get("/api/evolution/policies?projectId=evo-p")
            assert listed.status_code == 200
            assert [item["assetId"] for item in listed.json()] == ["evo-coder"]

            no_auto = await client.put(
                "/api/evolution/policies/agent/evo-coder", json={"level": 3}, headers=_headers("owner-token")
            )
            assert no_auto.status_code == 409
            assert no_auto.json()["error"] == "自动进化尚未启用，当前可使用 L0–L2"

            shared_denied = await client.put(
                "/api/evolution/policies/agent/evo-shared", json={"level": 2}, headers=_headers("owner-token")
            )
            assert shared_denied.status_code == 409

            shared_denied_admin = await client.put(
                "/api/evolution/policies/agent/evo-shared", json={"level": 2}, headers=_headers("admin-token")
            )
            assert shared_denied_admin.status_code == 409


async def test_evolution_asset_versions_rollback_and_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        async with _client(server) as client:
            missing = await client.get("/api/evolution/assets/agent/ghost/versions")
            assert missing.status_code == 404

            edited = await store.evolution.record_asset_edit(
                constants.EvoAssetAgent,
                seed.agent.id,
                seed.agent.prompt,
                seed.agent.prompt + "\n改进 v2",
                "manual",
                "手动编辑",
                3101,
            )
            assert edited[0] is not None
            current_agent = await store.catalog.agent(seed.agent.id)
            assert current_agent is not None
            current_agent.prompt = seed.agent.prompt + "\n改进 v2"
            await store.catalog.put_agent(current_agent)

            versions = await client.get("/api/evolution/assets/agent/evo-coder/versions")
            assert versions.status_code == 200
            body = versions.json()
            assert body["assetKind"] == "agent"
            assert body["assetId"] == "evo-coder"
            assert body["assetName"] == seed.agent.name
            assert body["liveContent"].endswith("改进 v2")
            assert body["drifted"] is False
            assert body["currentVersion"] >= 1
            assert len(body["versions"]) == 2
            by_version = {item["version"]: item for item in body["versions"]}
            assert by_version[body["currentVersion"]].get("current") is True
            assert all(
                item.get("current") is not True
                for version, item in by_version.items()
                if version != body["currentVersion"]
            )

            missing_version = await client.post(
                "/api/evolution/assets/agent/evo-coder/rollback", json={"version": 99}
            )
            assert missing_version.status_code == 404
            assert missing_version.json()["error"] == "版本不存在"

            same = await client.post(
                "/api/evolution/assets/agent/evo-coder/rollback", json={"version": body["currentVersion"]}
            )
            assert same.status_code == 409
            assert same.json()["error"] == "当前已是该版本的内容"

            await _seed_pending_proposal(store, seed, "evp-open")
            blocked = await client.post(
                "/api/evolution/assets/agent/evo-coder/rollback", json={"version": 1}
            )
            assert blocked.status_code == 409
            blocked_body = blocked.json()
            assert blocked_body["error"] == "该资产有进行中的提案或试用，请先打回再回滚"
            assert blocked_body["proposalId"] == "evp-open"


async def test_evolution_proposals_list_detail_and_reject(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        proposal = await _seed_pending_proposal(store, seed, "evp-list", constants.EvoProposalReleased)
        async with _client(server) as client:
            missing = await client.get("/api/evolution/proposals/ghost")
            assert missing.status_code == 404
            assert missing.json()["error"] == "提案不存在"

            listed = await client.get("/api/evolution/proposals?projectId=evo-p")
            assert listed.status_code == 200
            items = listed.json()
            assert len(items) == 1
            assert items[0]["id"] == proposal.id
            assert items[0].get("baseContent", "") == ""
            assert items[0].get("candidateContent", "") == ""

            detail = await client.get("/api/evolution/proposals/" + proposal.id)
            assert detail.status_code == 200
            body = detail.json()
            assert body["id"] == proposal.id
            assert body["baseContent"] == seed.agent.prompt
            assert body["candidateContent"].endswith("单元测试。")
            assert "releaseEvaluation" not in body

            not_open = await client.post("/api/evolution/proposals/" + proposal.id + "/reject", json={})
            assert not_open.status_code == 409
            assert not_open.json()["error"] == "提案已结束，不能打回"

        open_proposal = await _seed_pending_proposal(store, seed, "evp-reject")
        async with _client(server) as client:
            rejected = await client.post(
                "/api/evolution/proposals/" + open_proposal.id + "/reject",
                json={"note": "方向不对"},
                headers=_headers("owner-token"),
            )
            assert rejected.status_code == 200
            out = rejected.json()
            assert out["status"] == "rejected"
            assert out["decisionNote"] == "方向不对"
            assert out["decidedBy"] == 3101
            assert out["decidedAt"] != ""

            missing_reject = await client.post("/api/evolution/proposals/ghost/reject", json={})
            assert missing_reject.status_code == 404


async def test_evolution_proposal_create_validation_and_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        finding = await _seed_finding(store, seed, "evf-create")
        async with _client(server) as client:
            viewer = await client.post(
                "/api/evolution/proposals",
                json={"findingId": finding.id},
                headers=_headers("viewer-token"),
            )
            assert viewer.status_code == 403

            missing_asset = await client.post(
                "/api/evolution/proposals",
                json={"projectId": "evo-p", "assetKind": "agent", "assetId": "ghost"},
                headers=_headers("owner-token"),
            )
            assert missing_asset.status_code == 404
            assert missing_asset.json()["error"] == "资产不存在，或该类型暂不支持进化（P1 仅支持角色 Prompt 与规则）"

            wrong_project = await client.post(
                "/api/evolution/proposals",
                json={"projectId": "evo-other", "assetKind": "agent", "assetId": seed.agent.id},
                headers=_headers("owner-token"),
            )
            assert wrong_project.status_code == 403
            assert wrong_project.json()["error"] == "该资产不属于当前项目"

            await store.evolution.put_evo_policy(
                models.EvoPolicy(asset_kind="agent", asset_id=seed.agent.id, project_id="evo-p", level=0)
            )
            low_level = await client.post(
                "/api/evolution/proposals",
                json={"projectId": "evo-p", "assetKind": "agent", "assetId": seed.agent.id},
                headers=_headers("owner-token"),
            )
            assert low_level.status_code == 409
            assert low_level.json()["error"] == "该资产的进化级别不允许生成提案，请先在策略中调到 L2"

            await store.evolution.put_evo_policy(
                models.EvoPolicy(asset_kind="agent", asset_id=seed.agent.id, project_id="evo-p", level=2)
            )
            shared = models.AgentDefinition(
                id="evo-shared", name="共享", project_id="", shared=True, prompt="共享"
            )
            await store.catalog.put_agent(shared)
            shared_attempt = await client.post(
                "/api/evolution/proposals",
                json={"projectId": "evo-p", "assetKind": "agent", "assetId": "evo-shared"},
                headers=_headers("owner-token"),
            )
            assert shared_attempt.status_code == 409

            no_sample = await client.post(
                "/api/evolution/proposals",
                json={"projectId": "evo-p", "assetKind": "rule", "assetId": seed.rule.id},
                headers=_headers("owner-token"),
            )
            assert no_sample.status_code == 409
            assert no_sample.json()["error"] == "近 14 天没有该资产的失败、打回或反馈信号，没有可用来验证的样本"

            # Existing finding bypasses diagnosis; the job fails fast without samples.
            await store.evolution.put_evo_proposal(
                models.EvoProposal(
                    id="evp-busy",
                    project_id="evo-p",
                    asset_kind=constants.EvoAssetAgent,
                    asset_id=seed.agent.id,
                    status=constants.EvoProposalPending,
                )
            )
            queued = await client.post(
                "/api/evolution/proposals",
                json={"findingId": finding.id},
                headers=_headers("owner-token"),
            )
            assert queued.status_code == 202
            queued_body = queued.json()
            assert queued_body["status"] == "queued"
            assert queued_body["queueId"] != ""
            assert queued_body["queue"]["findingId"] == finding.id

            handler = server.handlers["evolution"]
            busy = await store.evolution.evo_proposal("evp-busy")
            assert busy is not None
            busy.status = constants.EvoProposalReleased
            await store.evolution.put_evo_proposal(busy)
            started = await client.post(
                "/api/evolution/queue/" + queued_body["queueId"] + "/start",
                headers=_headers("owner-token"),
            )
            assert started.status_code == 202
            started_body = started.json()
            assert started_body["id"].startswith("evp-")
            for _ in range(100):
                if not handler._background_tasks:
                    break
                await asyncio.sleep(0.01)


async def test_evolution_queue_start_and_reject(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        finding = await _seed_finding(store, seed, "evf-queue")
        await store.evolution.put_evo_proposal(
            models.EvoProposal(
                id="evp-busy",
                project_id="evo-p",
                asset_kind=constants.EvoAssetAgent,
                asset_id=seed.agent.id,
                status=constants.EvoProposalPending,
            )
        )
        await store.evolution.put_evo_policy(
            models.EvoPolicy(asset_kind="agent", asset_id=seed.agent.id, project_id="evo-p", level=2)
        )
        async with _client(server) as client:
            missing = await client.post("/api/evolution/queue/ghost/reject", headers=_headers("owner-token"))
            assert missing.status_code == 404
            assert missing.json()["error"] == "待处理项不存在"

            queued = await client.post(
                "/api/evolution/proposals",
                json={"findingId": finding.id},
                headers=_headers("owner-token"),
            )
            assert queued.status_code == 202
            queue_id = queued.json()["queueId"]

            viewer_reject = await client.post(
                "/api/evolution/queue/" + queue_id + "/reject", headers=_headers("viewer-token")
            )
            assert viewer_reject.status_code == 403

            rejected = await client.post(
                "/api/evolution/queue/" + queue_id + "/reject", headers=_headers("owner-token")
            )
            assert rejected.status_code == 200
            assert rejected.json()["status"] == "rejected"

            viewer_start = await client.post(
                "/api/evolution/queue/" + queue_id + "/start", headers=_headers("viewer-token")
            )
            assert viewer_start.status_code == 403

            stale = await client.post(
                "/api/evolution/queue/" + queue_id + "/start", headers=_headers("owner-token")
            )
            assert stale.status_code == 409
            assert stale.json()["error"] == "待处理项已变化，请刷新"


async def test_evolution_approve_canary_traffic_and_completed_trial(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        proposal = await _seed_pending_proposal(store, seed, "evp-traffic")
        path = "/api/evolution/proposals/" + proposal.id
        async with _client(server) as client:
            missing = await client.post("/api/evolution/proposals/ghost/approve", json={})
            assert missing.status_code == 404
            assert missing.json()["error"] == "提案不存在"

            unknown_mode = await client.post(path + "/approve", json={"mode": "weird"})
            assert unknown_mode.status_code == 400
            assert unknown_mode.json()["error"] == "未知的发布模式"

            trial = await client.post(path + "/approve", json={"mode": "canary", "percent": 50})
            assert trial.status_code == 200
            trial_body = trial.json()
            assert trial_body["status"] == "canary"
            assert trial_body["canary"]["percent"] == 50
            assert trial_body["canary"]["status"] == "running"

            trial_id = trial_body["id"]
            stored = await store.evolution.evo_proposal(trial_id)
            assert stored is not None
            stored.canary.canary = models.EvoArmStats(runs=5, clean=5)
            stored.canary.control = models.EvoArmStats(runs=5, clean=3, reworked=1, failed=1)
            await store.evolution.put_evo_proposal(stored)
            before = await store.evolution.evo_proposal(trial_id)
            assert before is not None

            changed = await client.post(path + "/canary/traffic", json={"percent": 25})
            assert changed.status_code == 200
            changed_body = changed.json()
            assert changed_body["canary"]["percent"] == 25
            assert changed_body["canary"]["canary"]["runs"] == 5
            assert changed_body["revision"] == before.revision + 1

            for bad_percent in (0, 100):
                invalid = await client.post(path + "/canary/traffic", json={"percent": bad_percent})
                assert invalid.status_code == 400
                assert invalid.json()["error"] == "灰度流量必须在 1% 至 99% 之间"

            again = await client.post(path + "/approve", json={"mode": "canary"})
            assert again.status_code == 409

            live = await store.catalog.agent(seed.agent.id)
            assert live is not None and live.prompt == seed.agent.prompt

            stored = await store.evolution.evo_proposal(trial_id)
            assert stored is not None
            stored.canary.status = constants.EvoCanaryPassed
            await store.evolution.put_evo_proposal(stored)
            completed = await client.post(path + "/canary/traffic", json={"percent": 50})
            assert completed.status_code == 409

            rejected = await client.post(path + "/reject", json={"note": "结束试用"})
            assert rejected.status_code == 200
            rejected_body = rejected.json()
            assert rejected_body["status"] == "rejected"
            assert rejected_body["canary"]["status"] == constants.EvoCanaryAborted
            assert rejected_body["canary"]["verdict"] == "人工终止试用。结束试用"


async def test_evolution_replay_compare_and_project_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        await _seed_pending_proposal(store, seed, "evp-private", constants.EvoProposalValidating)
        source = await _seed_run(store, seed, "evo-private-source", "succeeded", "succeeded", "")
        now = _now()
        replay_ctx = models.TelemetryContext(
            project_id="evo-p",
            purpose="evolution_replay",
            evolution_replay_id="evr-evo-private-replay",
        )
        replay_run = models.Run(
            id="evo-private-replay",
            workflow_id=seed.wf.id,
            status="succeeded",
            workflow_snapshot=seed.wf,
            execution_context=replay_ctx,
            nodes={"code": models.NodeRun(node_id="code", status="succeeded", rework_count=1)},
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(replay_run)
        await store.evolution.put_evo_replay(
            models.EvoReplay(
                id="evr-evo-private-replay",
                proposal_id="evp-private",
                project_id="evo-p",
                group=constants.EvoGroupDiagnosis,
                source_run_id=source.id,
                source_status="succeeded",
                source_score=2,
                run_id=replay_run.id,
                status="succeeded",
                started_at=now,
                finished_at=now,
            )
        )
        path = "/api/evolution/proposals/evp-private/replays/evr-evo-private-replay/compare"
        async with _client(server) as client:
            missing = await client.get("/api/evolution/proposals/evp-private/replays/ghost/compare")
            assert missing.status_code == 404

            compare = await client.get(path)
            assert compare.status_code == 200
            body = compare.json()
            assert body["sourceRunId"] == source.id
            assert body["runId"] == replay_run.id
            assert body["nodes"][0]["id"] == "code"
            assert body["nodes"][0]["changed"] is True
            assert body["nodes"][0]["replay"]["rework"] == 1

        foreign_run = models.Run(
            id="evo-private-foreign-replay",
            workflow_id=seed.wf.id,
            status="succeeded",
            workflow_snapshot=seed.wf,
            execution_context=models.TelemetryContext(
                project_id="evo-other",
                purpose="evolution_replay",
                evolution_replay_id="evr-evo-private-foreign",
            ),
            nodes={"code": models.NodeRun(node_id="code", status="succeeded")},
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(foreign_run)
        await store.evolution.put_evo_replay(
            models.EvoReplay(
                id="evr-evo-private-foreign",
                proposal_id="evp-private",
                project_id="evo-p",
                group=constants.EvoGroupDiagnosis,
                source_run_id=source.id,
                source_status="succeeded",
                source_score=2,
                run_id=foreign_run.id,
                status="succeeded",
                started_at=now,
                finished_at=now,
            )
        )
        async with _client(server) as client:
            foreign = await client.get(
                "/api/evolution/proposals/evp-private/replays/evr-evo-private-foreign/compare"
            )
            assert foreign.status_code == 403
            assert foreign.json()["error"] == "回放运行不属于提案项目"


async def test_evolution_sop_workbench_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        await _seed_run(store, seed, "run-sop-1", "succeeded", "succeeded", "")
        await _seed_run(store, seed, "run-sop-2", "failed", "failed", "assert failed")
        await _seed_run(store, seed, "run-sop-3", "succeeded", "succeeded", "")
        await _seed_run(store, seed, "run-sop-4", "succeeded", "succeeded", "")
        async with _client(server) as client:
            sops = await client.get("/api/evolution/sops?projectId=evo-p")
            assert sops.status_code == 200
            assert isinstance(sops.json(), list)

            missing = await client.get("/api/evolution/sops/ghost?projectId=evo-p")
            assert missing.status_code == 404

            detail = await client.get("/api/evolution/sops/evo-wf?projectId=evo-p")
            assert detail.status_code == 200
            assert detail.json()["workflowId"] == "evo-wf"

            policy = await client.put(
                "/api/evolution/sops/evo-wf/policy",
                json={"projectId": "evo-p", "batchSize": 2, "autoOptimize": False},
            )
            assert policy.status_code == 200

            generated_missing = await client.post(
                "/api/evolution/sops/evo-wf/assertions/generate", json={"projectId": "evo-p"}
            )
            assert generated_missing.status_code == 400
            assert generated_missing.json()["error"] == "请输入一句话结果验收描述"

            suggest = await client.post(
                "/api/evolution/sops/evo-wf/assertions/suggest", json={"projectId": "evo-p"}
            )
            assert suggest.status_code == 200
            assert isinstance(suggest.json()["candidates"], list)

            saved = await client.put(
                "/api/evolution/sops/evo-wf/assertions",
                json={
                    "projectId": "evo-p",
                    "assertions": [
                        {
                            "id": "a1",
                            "name": "必须包含验收步骤",
                            "kind": "output_regex",
                            "regex": "验收",
                            "enabled": True,
                        }
                    ],
                },
            )
            assert saved.status_code == 200
            assert saved.json()["assertions"][0]["id"] == "a1"

            invalid = await client.put(
                "/api/evolution/sops/evo-wf/assertions",
                json={"projectId": "evo-p", "assertions": [{"id": "a2", "kind": "bad"}]},
            )
            assert invalid.status_code == 400

            reset = await client.post("/api/evolution/sops/evo-wf/baseline/reset", json={"projectId": "evo-p"})
            assert reset.status_code == 200

            budget_bad = await client.put("/api/evolution/budget", json={"projectId": "evo-p", "dailyTokenLimit": -1})
            assert budget_bad.status_code == 400
            assert budget_bad.json()["error"] == "Token 预算不能为负数"

            budget_order = await client.put(
                "/api/evolution/budget",
                json={"projectId": "evo-p", "dailyTokenLimit": 200000, "monthlyTokenLimit": 100000},
            )
            assert budget_order.status_code == 400
            assert budget_order.json()["error"] == "每月 Token 预算不能小于每日 Token 预算"

            budget = await client.put(
                "/api/evolution/budget",
                json={"projectId": "evo-p", "dailyTokenLimit": 100000, "monthlyTokenLimit": 1000000},
            )
            assert budget.status_code == 200
            budget_body = budget.json()
            assert budget_body["dailyTokenLimit"] == 100000
            assert budget_body["monthlyTokenLimit"] == 1000000

            wake = await client.post("/api/evolution/sops/evo-wf/wake", json={"projectId": "evo-p"})
            assert wake.status_code == 200
            assert wake.json()["enabled"] is True

            disabled_policy = await client.put(
                "/api/evolution/sops/evo-wf/policy",
                json={"projectId": "evo-p", "enabled": False},
            )
            assert disabled_policy.status_code == 200

            optimize_unauth = await client.post("/api/evolution/sops/evo-wf/optimize", json={"projectId": "evo-p"})
            assert optimize_unauth.status_code == 401
            assert optimize_unauth.json()["error"] == "请先登录后再发起优化"

            optimize_disabled = await client.post(
                "/api/evolution/sops/evo-wf/optimize",
                json={"projectId": "evo-p"},
                headers=_headers("owner-token"),
            )
            assert optimize_disabled.status_code == 409
            assert optimize_disabled.json()["error"] == "该 LOOP 已关闭自动进化，请先开启进化开关"


async def test_evolution_sop_detection_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        async with _client(server) as client:
            missing_project = await client.put(
                "/api/evolution/sop-detection", json={"enabled": False}, headers=_headers("owner-token")
            )
            assert missing_project.status_code == 400
            assert missing_project.json()["error"] == "请选择项目"

            anon = await client.put("/api/evolution/sop-detection?projectId=evo-p", json={"enabled": False})
            assert anon.status_code == 401

            disabled = await client.put(
                "/api/evolution/sop-detection?projectId=evo-p",
                json={"enabled": False},
                headers=_headers("owner-token"),
            )
            assert disabled.status_code == 200
            assert disabled.json()["enabled"] is False

            no_model = await client.put(
                "/api/evolution/sop-detection?projectId=evo-p",
                json={"enabled": True},
                headers=_headers("owner-token"),
            )
            assert no_model.status_code == 400
            assert no_model.json()["error"] == "请选择检测模型"

            project = await store.projects.project("evo-p")
            assert project is not None and project.sop_detection is not None
            assert project.sop_detection.enabled is False


async def test_evolution_approve_release_and_rollback_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        proposal = await _seed_pending_proposal(store, seed, "evp-release")
        path = "/api/evolution/proposals/" + proposal.id
        async with _client(server) as client:
            approved = await client.post(path + "/approve", json={"note": "可以发布"})
            assert approved.status_code == 200
            body = approved.json()
            assert body["status"] == "released"
            assert body["releasedVersion"] >= 1
            assert body["watch"] is not None

            live = await store.catalog.agent(seed.agent.id)
            assert live is not None
            assert live.prompt == proposal.candidate_content

            versions = await client.get("/api/evolution/assets/agent/evo-coder/versions")
            assert versions.status_code == 200
            assert len(versions.json()["versions"]) >= 2

            rolled = await client.post(
                "/api/evolution/assets/agent/evo-coder/rollback",
                json={"version": 1, "note": "回退验证"},
            )
            assert rolled.status_code == 200
            assert rolled.json()["version"] == 3

            restored = await store.catalog.agent(seed.agent.id)
            assert restored is not None and restored.prompt == seed.agent.prompt

            proposal_after = await store.evolution.evo_proposal(proposal.id)
            assert proposal_after is not None
            assert proposal_after.status == constants.EvoProposalRolledBack


async def test_evolution_route_registration_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        server = await _server(store, seed)
        handler = server.handlers["evolution"]
        assert handler.server is server
        assert handler.store is store
        fresh = new_server(store=store, engine=None, docker_ready=False, auth_client=seed.auth_client)
        before_routes = len(fresh._routes)
        evolution.register_routes(fresh)
        assert len(fresh._routes) - before_routes == 35
        assert handler.evoWindowDays("30") == 30
        assert handler.evoWindowDays("-1") == 14
        assert handler.evoWindowDays("") == 14
        loaded = await handler.loadAsset("agent", "evo-coder")
        assert loaded is not None and loaded.id == "evo-coder"
        assert loaded.content == seed.agent.prompt
        assert await handler.loadAsset("rule", "evo-rule") is not None
        assert await handler.loadAsset("unknown", "x") is None
        assert await handler.latestVersion("agent", "evo-coder") == 0
        assert await handler.runProject(models.Run()) == ""
        issue = models.Issue(id="issue-evo", project_id="evo-p")
        await store.issues.put_issue(issue)
        run = models.Run(id="run-issue", execution_context=models.TelemetryContext(issue_id="issue-evo"))
        assert await handler.runProject(run) == "evo-p"