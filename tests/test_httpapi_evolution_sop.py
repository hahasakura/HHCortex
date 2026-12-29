"""HTTP API and handler tests for SOP evolution.

The workbench and detection
config endpoint smoke tests already live in test_httpapi_evolution.py.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hhcortex.auth.types import AuthUser
from hhcortex.domain import constants, models
from hhcortex.domain.evolution import content_hash
from hhcortex.httpapi import catalog, create_app, evolution, new_server
from hhcortex.httpapi.assistant_sponsor import err_assistant_sponsored_model
from hhcortex.httpapi.evolution_jobs import set_evo_improve_for_test
from hhcortex.httpapi.evolution_sop import (
    reset_assistant_edit_source,
    with_assistant_edit_source,
)
from hhcortex.httpapi.feature_model import (
    FEATURE_CREDENTIALS_ERROR,
    feature_default_model,
)
from hhcortex.repo import open_test
from hhcortex.repo import users as users_repo
from hhcortex.repo.users_aux import PlatformCodeBuddyKeyUpdate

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
    await store.users.put_user(
        models.User(id=3101, login_name="evo-owner", chinese_name="进化")
    )
    await store.users.put_user(
        models.User(id=3102, login_name="evo-viewer", chinese_name="查看")
    )
    await store.users.put_user(
        models.User(id=3103, login_name="evo-outsider", chinese_name="外部")
    )
    await store.users.put_user(
        models.User(id=3104, login_name="evo-admin", chinese_name="管理员")
    )
    await store.users.put_user(
        models.User(id=3105, login_name="evo-editor", chinese_name="编辑")
    )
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
    await store.projects.put_project(
        models.Project(id="evo-other", key="OTH", name="其他项目", owner_id=3101)
    )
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


async def _server(store: Any, seed: SimpleNamespace, *, with_catalog: bool = False) -> Any:
    server = new_server(store=store, engine=None, docker_ready=False, auth_client=seed.auth_client)
    evolution.register_routes(server)
    if with_catalog:
        catalog.register_routes(server)
    return server


def _node(
    node_id: str = "code",
    status: str = "succeeded",
    *,
    attempt: int = 1,
    rework_count: int = 0,
    error: str = "",
    total_tokens: int = 0,
    tool_calls: int = 0,
    finished_at: dt.datetime | None = None,
) -> Any:
    return models.NodeRun(
        node_id=node_id,
        status=status,
        attempt=attempt,
        rework_count=rework_count,
        error=error,
        usage=models.TokenUsage(total_tokens=total_tokens),
        tool_calls=tool_calls,
        finished_at=finished_at,
    )


def _run(
    run_id: str,
    *,
    workflow: Any,
    status: str = "succeeded",
    snapshot: Any = None,
    created_at: dt.datetime | None = None,
    updated_at: dt.datetime | None = None,
    input_text: str = "",
    total_tokens: int = 0,
    tool_calls: int = 0,
    execution_ms: int | None = None,
    nodes: dict[str, Any] | None = None,
    project_id: str = "evo-p",
    responsible_user_id: int = 0,
) -> Any:
    at = created_at or _now()
    return models.Run(
        id=run_id,
        workflow_id=workflow.id,
        workflow_snapshot=snapshot if snapshot is not None else workflow,
        status=status,
        input=input_text,
        execution_context=models.TelemetryContext(
            project_id=project_id,
            responsible_user_id=responsible_user_id,
        ),
        nodes=nodes or {},
        usage=models.TokenUsage(total_tokens=total_tokens),
        tool_calls=tool_calls,
        timing=models.RunTiming(execution_ms=execution_ms) if execution_ms is not None else None,
        created_at=at,
        updated_at=updated_at or at,
    )


async def _seed_run(
    store: Any,
    seed: SimpleNamespace,
    run_id: str,
    status: str = "succeeded",
    node_status: str = "succeeded",
    node_error: str = "",
) -> Any:
    now = _now()
    run = _run(
        run_id,
        workflow=seed.wf,
        status=status,
        input_text="实现登录页 " + run_id,
        created_at=now,
        nodes={"code": _node("code", node_status, error=node_error, finished_at=now)},
    )
    await store.runs.put_run(run)
    return run


async def _drain_background(handler: Any, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if not getattr(handler, "_background_tasks", None):
            return
        await asyncio.sleep(0.01)


@pytest.fixture(autouse=True)
def _reset_evo_improve_override() -> AsyncIterator[None]:
    yield
    set_evo_improve_for_test(None)


async def test_evolution_sop_workbench_versions_gray_rounds_and_change_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        now = _now()
        wf_v1 = copy.deepcopy(seed.wf)
        wf_v1.version = 1
        wf_v2 = copy.deepcopy(seed.wf)
        wf_v2.version = 2
        await store.catalog.put_workflow(wf_v2)

        runs = [
            _run(
                "sop-r1",
                workflow=wf_v2,
                snapshot=wf_v1,
                status="failed",
                created_at=now - dt.timedelta(hours=4),
                total_tokens=96000,
                tool_calls=24,
                execution_ms=140000,
                nodes={"code": _node("code", "failed", attempt=2, rework_count=1)},
            ),
            _run(
                "sop-r2",
                workflow=wf_v2,
                created_at=now - dt.timedelta(hours=2),
                total_tokens=48000,
                tool_calls=10,
                execution_ms=70000,
                nodes={"code": _node("code", "succeeded", attempt=1)},
            ),
            _run(
                "sop-r3",
                workflow=wf_v2,
                created_at=now - dt.timedelta(hours=1),
                total_tokens=42000,
                tool_calls=8,
                execution_ms=60000,
                nodes={"code": _node("code", "succeeded", attempt=1)},
            ),
        ]
        for run in runs:
            await store.runs.put_run(run)

        server = await _server(store, seed)
        handler = server.handlers["evolution"]
        async with _client(server) as client:
            policy_response = await client.put(
                f"/api/evolution/sops/{wf_v2.id}/policy",
                json={
                    "projectId": "evo-p",
                    "enabled": True,
                    "preferences": ["tokens", "tools", "clean"],
                    "batchSize": 15,
                },
            )
            assert policy_response.status_code == 200, policy_response.text
            saved_policy = policy_response.json()
            assert saved_policy["enabled"] is True
            assert saved_policy["batchSize"] == 15
            assert len(saved_policy["preferences"]) == 3
            await _drain_background(handler)

            cand_body = seed.agent.prompt + "\n先查看目录摘要再定位文件，减少重复 grep。"
            proposal = models.EvoProposal(
                id="evp-sop-canary",
                project_id="evo-p",
                asset_kind=constants.EvoAssetAgent,
                asset_id=seed.agent.id,
                asset_name=seed.agent.name,
                title="精简检索路径减少 Token 与工具调用",
                base_content=seed.agent.prompt,
                base_hash=content_hash(seed.agent.prompt),
                base_version=2,
                candidate_content=cand_body,
                status=constants.EvoProposalCanary,
                canary=models.EvoCanary(
                    percent=50,
                    min_runs=5,
                    status=constants.EvoCanaryRunning,
                    started_at=now - dt.timedelta(hours=3),
                ),
            )
            await store.evolution.put_evo_proposal(proposal)
            await store.evolution.put_run_asset_pins(
                [
                    models.RunAssetPin(
                        run_id="sop-r2",
                        asset_kind=constants.EvoAssetAgent,
                        asset_id=seed.agent.id,
                        version=2,
                        hash=proposal.base_hash,
                        created_at=now - dt.timedelta(hours=2),
                    ),
                    models.RunAssetPin(
                        run_id="sop-r3",
                        asset_kind=constants.EvoAssetAgent,
                        asset_id=seed.agent.id,
                        version=3,
                        hash=content_hash(cand_body),
                        created_at=now - dt.timedelta(hours=1),
                    ),
                ]
            )

            overview = await client.get("/api/evolution/overview?projectId=evo-p")
            assert overview.status_code == 200, overview.text
            overview_body = overview.json()
            assert len(overview_body["sops"]) == 1
            assert overview_body["sops"][0]["stage"] == constants.EvoSOPStageGray
            assert overview_body["sops"][0]["batchSize"] == 15

            detail = await client.get(f"/api/evolution/sops/{wf_v2.id}?projectId=evo-p")
            assert detail.status_code == 200, detail.text
            detail_body = detail.json()
            assert detail_body["stage"] == constants.EvoSOPStageGray
            assert detail_body["currentVersion"] == "v2"
            assert len(detail_body["versions"]) == 2
            assert len(detail_body["grayRounds"]) == 1
            assert detail_body["grayRounds"][0]["control"]["runs"] == 1
            assert detail_body["grayRounds"][0]["candidate"]["runs"] == 1
            assert len(detail_body["changeFiles"]) == 1
            assert len(detail_body["changeFiles"][0]["lines"]) > 0


async def test_evolution_sop_tracks_chatbot_and_manual_asset_edits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        now = _now()
        wf = copy.deepcopy(seed.wf)
        wf.version = 2
        await store.catalog.put_workflow(wf)

        before_run = _run(
            "chat-before",
            workflow=wf,
            status="failed",
            created_at=now - dt.timedelta(hours=2),
            total_tokens=90000,
            tool_calls=22,
            nodes={"code": _node("code", "failed", attempt=2, rework_count=1)},
        )
        await store.runs.put_run(before_run)

        server = await _server(store, seed, with_catalog=True)
        async with _client(server) as client:
            updated_agent = copy.deepcopy(seed.agent)
            updated_agent.executor_id = "codebuddy"
            updated_agent.prompt = seed.agent.prompt + "\n先检查测试失败栈，避免重复全局搜索。"
            token = with_assistant_edit_source(constants.EvoVersionChatbot)
            try:
                response = await client.put(
                    "/api/agents",
                    json=updated_agent.to_wire(),
                    headers=_headers("owner-token"),
                )
            finally:
                reset_assistant_edit_source(token)
            assert response.status_code == 200, response.text

            versions = await store.evolution.asset_versions(
                constants.EvoAssetAgent, seed.agent.id
            )
            assert len(versions) == 2
            assert versions[0].source == constants.EvoVersionChatbot
            assert versions[1].source == constants.EvoVersionBaseline

            after_time = versions[0].created_at + dt.timedelta(seconds=1)
            after_run = _run(
                "chat-after",
                workflow=wf,
                created_at=after_time,
                total_tokens=35000,
                tool_calls=7,
                nodes={"code": _node("code", "succeeded", attempt=1)},
            )
            await store.runs.put_run(after_run)

            detail = await client.get(f"/api/evolution/sops/{wf.id}?projectId=evo-p")
            assert detail.status_code == 200, detail.text
            detail_body = detail.json()
            recent_edits = detail_body.get("recentEdits") or []
            assert len(recent_edits) == 1
            assert recent_edits[0]["source"] == constants.EvoVersionChatbot
            assert len(recent_edits[0]["diff"]["lines"]) > 0
            assert len(detail_body["versions"]) == 2
            assert detail_body["versions"][1]["source"] == constants.EvoVersionChatbot
            assert detail_body["versions"][1]["current"] is True
            assert detail_body["versions"][0]["metrics"]["avgTokens"] == 90000
            assert detail_body["versions"][1]["metrics"]["avgTokens"] == 35000
            assets = detail_body.get("assets") or []
            assert len(assets) == 1
            assert assets[0]["id"] == seed.agent.id
            assert assets[0]["currentVersion"] == 2
            assert assets[0]["versionCount"] == 2
            assert detail_body["versions"][0]["rollbackVersion"] == 1
            assert detail_body["versions"][0]["assetId"] == seed.agent.id


async def test_evolution_sop_auto_batch_optimization_triggers_at_batch_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    prompts: list[str] = []
    prompt_seen = asyncio.Event()

    async def fake_improve(ctx: Any, proposal: Any, system: str, prompt: str, user: Any) -> tuple[str, Any]:
        prompts.append(prompt)
        prompt_seen.set()
        return "", RuntimeError("test-stop-after-prompt")

    set_evo_improve_for_test(fake_improve)
    async with _store() as store:
        seed = await _seed(store)
        now = _now()
        await store.evolution.put_evo_sop_policy(
            models.EvoSOPPolicy(
                workflow_id=seed.wf.id,
                project_id="evo-p",
                enabled=True,
                preferences=[constants.EvoPrefTokens],
                batch_size=5,
                updated_by=3101,
                updated_at=now - dt.timedelta(hours=1),
            )
        )
        for i in range(5):
            rework = 1 if i == 0 else 0
            at = now + dt.timedelta(minutes=i - 10)
            await store.runs.put_run(
                _run(
                    "batch-r-" + chr(ord("1") + i),
                    workflow=seed.wf,
                    created_at=at,
                    input_text='{"ticketId":"TOKEN-01","message":"我想看看包裹送到哪了"}',
                    total_tokens=438500,
                    tool_calls=12,
                    execution_ms=191000,
                    nodes={
                        "code": _node(
                            "code",
                            "succeeded",
                            attempt=1 + rework,
                            rework_count=rework,
                            total_tokens=438500,
                            tool_calls=12,
                        )
                    },
                )
            )

        server = await _server(store, seed)
        handler = server.handlers["evolution"]
        await handler.sweepSOPBatches(now)

        proposals = await store.evolution.evo_proposals("evo-p", 20)
        assert len(proposals) == 1

        await asyncio.wait_for(prompt_seen.wait(), 3.0)
        assert len(prompts) == 1
        assert "减少 Token 消耗" in prompts[0]
        assert "438500" in prompts[0]

        await handler.sweepSOPBatches(now + dt.timedelta(minutes=1))
        again = await store.evolution.evo_proposals("evo-p", 20)
        assert len(again) == 1
        await _drain_background(handler)


async def test_evolution_sop_detection_runs_for_enabled_policy_without_global_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        await store.users.update_user_credentials(
            3101,
            users_repo.UserCredentialUpdate(
                codex_api_key="fixture", code_buddy_api_key_clear=True
            ),
        )
        now = _now()
        await store.evolution.put_evo_sop_policy(
            models.EvoSOPPolicy(
                workflow_id=seed.wf.id,
                project_id="evo-p",
                enabled=True,
                preferences=[constants.EvoPrefTokens],
                batch_size=5,
                model="codex:gpt-5",
                updated_by=3101,
                updated_at=now - dt.timedelta(minutes=1),
            )
        )
        run = await _seed_run(store, seed, "sop-policy-detect")

        server = await _server(store, seed)
        handler = server.handlers["evolution"]
        seen_projects: list[str] = []
        seen_runs: list[str] = []
        seen_models: list[str] = []

        async def evaluate(project_id: str, cfg: Any, target: Any) -> Any:
            seen_projects.append(project_id)
            seen_models.append(cfg.model)
            seen_runs.append(target.id)
            return models.RunEvalResult(passed=True, score=92)

        await handler.sweepSOPDetections(None, evaluate)
        await handler.sweepSOPDetections(None, evaluate)

        assert seen_projects and all(p == "evo-p" for p in seen_projects)
        assert seen_runs == [run.id]
        assert seen_models and all(m == "codex:gpt-5" for m in seen_models)


async def test_evolution_sop_auto_batch_opt_in_shared_key_and_viewer_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        now = _now()
        await store.users.update_user_credentials(
            3101, users_repo.UserCredentialUpdate(code_buddy_api_key_clear=True)
        )
        await store.users.set_platform_code_buddy_key(
            PlatformCodeBuddyKeyUpdate(
                api_key="ck_shared_test_key",
                internet_environment="internal",
                models=["claude-sonnet-5"],
            ),
            3101,
        )
        viewer = await store.users.user_by_login_name("evo-viewer")
        assert viewer is not None
        await store.users.update_user_credentials(
            viewer.id,
            users_repo.UserCredentialUpdate(code_buddy_api_key="ck_viewer_secret"),
        )

        await store.evolution.put_evo_proposal(
            models.EvoProposal(
                id="evp-old-failed",
                project_id="evo-p",
                asset_kind=constants.EvoAssetAgent,
                asset_id=seed.agent.id,
                asset_name=seed.agent.name,
                title="旧失败提案",
                status=constants.EvoProposalFailed,
                error="测试失败原因",
                created_at=now - dt.timedelta(minutes=30),
                updated_at=now - dt.timedelta(minutes=25),
            )
        )
        for i in range(10):
            at = now + dt.timedelta(minutes=i - 15)
            await store.runs.put_run(
                _run(
                    "default-batch-r-" + chr(ord("a") + i),
                    workflow=seed.wf,
                    created_at=at,
                    input_text='{"ticketId":"T-1"}',
                    total_tokens=320000,
                    tool_calls=14,
                    execution_ms=90000,
                    responsible_user_id=viewer.id,
                    nodes={
                        "code": _node(
                            "code",
                            "succeeded",
                            attempt=1,
                            total_tokens=320000,
                            tool_calls=14,
                        )
                    },
                )
            )

        server = await _server(store, seed)
        handler = server.handlers["evolution"]
        default_policy = await store.evolution.evo_sop_policy("evo-p", seed.wf.id)
        assert default_policy.enabled is False
        await handler.sweepSOPBatches(now + dt.timedelta(minutes=20))
        proposals = await store.evolution.evo_proposals("evo-p", 20)
        assert len(proposals) == 1

        viewer_policy = models.EvoSOPPolicy(
            workflow_id=seed.wf.id,
            project_id="evo-p",
            enabled=True,
            batch_size=10,
            updated_by=viewer.id,
        )
        _, _, viewer_ok = await handler.resolveSOPActorUser(viewer_policy, seed.wf)
        assert viewer_ok is False

        owner_policy = models.EvoSOPPolicy(
            workflow_id=seed.wf.id,
            project_id="evo-p",
            enabled=True,
            preferences=[constants.EvoPrefTokens],
            batch_size=10,
            updated_by=3101,
            updated_at=now - dt.timedelta(hours=1),
        )
        await store.evolution.put_evo_sop_policy(owner_policy)

        _, _, shared_ok = await handler.resolveSOPActorUser(owner_policy, seed.wf)
        assert shared_ok is False
        monkeypatch.setenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", "true")
        actor, model, ok = await handler.resolveSOPActorUser(owner_policy, seed.wf)
        assert ok is True
        assert actor.code_buddy_api_key == "ck_shared_test_key"
        assert model == "claude-sonnet-5"

        async with _client(server) as client:
            overview = await client.get("/api/evolution/overview?projectId=evo-p")
            assert overview.status_code == 200, overview.text
        assert len(await store.evolution.evo_proposals("evo-p", 20)) == 1

        triggered = asyncio.Event()

        async def fake_improve(ctx: Any, proposal: Any, system: str, prompt: str, user: Any) -> tuple[str, Any]:
            triggered.set()
            return "", RuntimeError("test-stop-after-trigger")

        set_evo_improve_for_test(fake_improve)
        await handler.sweepSOPBatches(now)
        assert len(await store.evolution.evo_proposals("evo-p", 20)) == 1
        await handler.sweepSOPBatches(now + dt.timedelta(minutes=15))
        assert len(await store.evolution.evo_proposals("evo-p", 20)) == 2
        await asyncio.wait_for(triggered.wait(), 3.0)
        await _drain_background(handler)


async def test_evolution_inherited_model_uses_the_actors_own_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        user = await store.users.user(3101)
        assert user is not None
        role = copy.deepcopy(seed.agent)
        role.executor_id = "codex"
        role.model = "fixture-model"
        await store.catalog.put_agent(role)
        want = feature_default_model(user, "codebuddy")

        server = await _server(store, seed)
        handler = server.handlers["evolution"]
        actor, model, err = await handler.sopModelCredentials(user, "", seed.wf, False)
        assert err is None
        assert actor.id == user.id
        assert actor.code_buddy_api_key == user.code_buddy_api_key
        assert model == want

        policy = models.EvoSOPPolicy(
            project_id="evo-p",
            workflow_id=seed.wf.id,
            updated_by=user.id,
            enabled=True,
        )
        _, resolved, ok = await handler.resolveSOPActorUser(policy, seed.wf)
        assert ok is True
        assert resolved == want

        policy.model = "codex:fixture-model"
        _, _, strict_ok = await handler.resolveSOPActorUser(policy, seed.wf)
        assert strict_ok is False


async def test_evolution_model_keeps_selected_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    model = "claude-code:fixture-flash"
    async with _store() as store:
        seed = await _seed(store)
        await store.users.update_user_credentials(
            3101,
            users_repo.UserCredentialUpdate(
                code_buddy_api_key_clear=True, claude_code_api_key="fixture"
            ),
        )
        user = await store.users.user(3101)
        assert user is not None
        role = copy.deepcopy(seed.agent)
        role.executor_id = "claude"
        role.model = "fixture-flash"
        await store.catalog.put_agent(role)

        server = await _server(store, seed)
        handler = server.handlers["evolution"]
        assert await handler.workflowPreferredModel(seed.wf) == model
        async with _client(server) as client:
            response = await client.put(
                f"/api/evolution/sops/{seed.wf.id}/policy",
                json={"projectId": "evo-p", "model": model},
                headers=_headers("owner-token"),
            )
            assert response.status_code == 200, response.text
            assert response.json()["model"] == model
        await _drain_background(handler)

        await store.users.set_platform_code_buddy_key(
            PlatformCodeBuddyKeyUpdate(
                api_key="shared-fixture", models=["allowed-flash"]
            ),
            user.id,
        )
        for chosen in ("codex:fixture-flash", "codebuddy:unlisted"):
            _, _, err = await handler.sopModelCredentials(user, chosen, seed.wf, True)
            assert err is not None
        _, _, err = await handler.sopModelCredentials(
            user, "codebuddy:unlisted", seed.wf, True
        )
        assert err is not None
        assert str(err) == err_assistant_sponsored_model(["allowed-flash"])

        actor, got, err = await handler.sopModelCredentials(
            user, "codebuddy:allowed-flash", seed.wf, True
        )
        assert err is None
        assert got == "allowed-flash"
        assert actor.code_buddy_api_key == "shared-fixture"


async def test_evolution_refine_shared_credential_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        await store.users.update_user_credentials(
            3101, users_repo.UserCredentialUpdate(code_buddy_api_key_clear=True)
        )
        user = await store.users.user(3101)
        assert user is not None
        await store.projects.put_project(models.Project(id="evo-p", owner_id=user.id))
        await store.users.set_platform_code_buddy_key(
            PlatformCodeBuddyKeyUpdate(
                api_key="shared-fixture", models=["allowed-flash"]
            ),
            user.id,
        )
        server = await _server(store, seed)
        handler = server.handlers["evolution"]
        cases = [
            (seed.wf.id, "codebuddy:allowed-flash", "false", False),
            (seed.wf.id, "codebuddy:allowed-flash", "true", True),
            (seed.wf.id, "codex:allowed-flash", "true", False),
            (seed.wf.id, "codebuddy:unlisted", "true", False),
            ("", "codebuddy:allowed-flash", "true", False),
        ]
        for workflow_id, model, opt_in, want_shared in cases:
            monkeypatch.setenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", opt_in)
            proposal = models.EvoProposal(
                project_id="evo-p",
                workflow_id=workflow_id,
                model=model,
                created_by=user.id,
            )
            actor, resolved, ok = await handler.resolveRefineActor(proposal)
            assert ok is want_shared, (workflow_id, model, opt_in)
            if ok:
                assert actor.code_buddy_api_key == "shared-fixture"
                assert resolved == "allowed-flash"


async def test_evolution_sop_policy_isolation_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        await store.projects.put_project(
            models.Project(id="evo-other", name="其他项目", owner_id=3101)
        )
        await store.evolution.put_evo_sop_policy(
            models.EvoSOPPolicy(
                workflow_id=seed.wf.id,
                project_id="evo-p",
                enabled=True,
                batch_size=12,
                preferences=[constants.EvoPrefTokens],
                updated_by=3101,
            )
        )
        server = await _server(store, seed)
        async with _client(server) as client:
            cross = await client.put(
                f"/api/evolution/sops/{seed.wf.id}/policy",
                json={"projectId": "evo-other", "enabled": False, "batchSize": 30},
            )
            assert cross.status_code == 404, cross.text
            after = await store.evolution.evo_sop_policy("evo-p", seed.wf.id)
            assert after.enabled is True
            assert after.batch_size == 12

            missing = await client.put(
                "/api/evolution/sops/nonexistent-wf/policy",
                json={"projectId": "evo-p", "enabled": True, "batchSize": 10},
            )
            assert missing.status_code == 404, missing.text

            invalid = await client.put(
                f"/api/evolution/sops/{seed.wf.id}/policy",
                json={
                    "projectId": "evo-p",
                    "enabled": True,
                    "batchSize": 10,
                    "model": "bad model with spaces!",
                },
            )
            assert invalid.status_code == 400, invalid.text


async def test_evolution_sop_shared_agent_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        now = _now()
        wf_b = models.WorkflowDefinition(
            id="evo-wf-b",
            name="另一条共享角色 SOP",
            project_id="evo-p",
            nodes=[
                models.WorkflowNode(
                    id="code",
                    name="开发",
                    type="agent",
                    agent_id=seed.agent.id,
                    executor_id="mock",
                    max_attempts=1,
                )
            ],
        )
        await store.catalog.put_workflow(wf_b)
        stored_wf_b = await store.catalog.workflow(wf_b.id)
        await store.runs.put_run(
            _run(
                "run-wf-a",
                workflow=seed.wf,
                created_at=now - dt.timedelta(minutes=10),
                updated_at=now - dt.timedelta(minutes=10),
            )
        )
        await store.runs.put_run(
            _run(
                "run-wf-b",
                workflow=wf_b,
                created_at=now - dt.timedelta(minutes=5),
                updated_at=now - dt.timedelta(minutes=5),
            )
        )
        finding_a = models.EvoFinding(
            id="evf-wf-a",
            project_id="evo-p",
            asset_kind=constants.EvoAssetAgent,
            asset_id=seed.agent.id,
            asset_name=seed.agent.name,
            status=constants.EvoFindingProposed,
            proposal_id="evp-wf-a",
            workflow_ids=[seed.wf.id],
            sample_run_ids=["run-wf-a"],
            created_at=now - dt.timedelta(minutes=9),
            updated_at=now - dt.timedelta(minutes=9),
        )
        await store.evolution.put_evo_finding(finding_a)
        cand_body = seed.agent.prompt + "\n仅针对 A 的修改"
        prop_a = models.EvoProposal(
            id="evp-wf-a",
            project_id="evo-p",
            finding_id=finding_a.id,
            asset_kind=constants.EvoAssetAgent,
            asset_id=seed.agent.id,
            asset_name=seed.agent.name,
            title="SOP A 专属优化",
            base_content=seed.agent.prompt,
            base_hash=content_hash(seed.agent.prompt),
            candidate_content=cand_body,
            status=constants.EvoProposalCanary,
            canary=models.EvoCanary(
                percent=50,
                min_runs=5,
                status=constants.EvoCanaryRunning,
                started_at=now - dt.timedelta(minutes=20),
            ),
        )
        await store.evolution.put_evo_proposal(prop_a)
        await store.evolution.put_run_asset_pins(
            [
                models.RunAssetPin(
                    run_id="run-wf-a",
                    asset_kind=constants.EvoAssetAgent,
                    asset_id=seed.agent.id,
                    version=2,
                    hash=content_hash(cand_body),
                    created_at=now - dt.timedelta(minutes=10),
                )
            ]
        )
        server = await _server(store, seed)
        async with _client(server) as client:
            detail = await client.get(
                f"/api/evolution/sops/{stored_wf_b.id}?projectId=evo-p"
            )
            assert detail.status_code == 200, detail.text
            body = detail.json()
            assert body["stage"] == constants.EvoSOPStageMonitor
            assert body.get("grayRounds") == []
            assert body.get("activeProposal") is None


async def test_evolution_sop_detection_skips_disabled_workflows_head_of_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        now = _now()
        disabled_wf = models.WorkflowDefinition(
            id="wf-disabled",
            name="未启用检测 SOP",
            project_id="evo-p",
            nodes=[
                models.WorkflowNode(
                    id="code",
                    name="开发",
                    type="agent",
                    agent_id=seed.agent.id,
                    executor_id="mock",
                    max_attempts=1,
                )
            ],
        )
        await store.catalog.put_workflow(disabled_wf)
        await store.evolution.put_evo_sop_policy(
            models.EvoSOPPolicy(
                workflow_id=seed.wf.id,
                project_id="evo-p",
                enabled=True,
                batch_size=5,
                updated_by=3101,
                updated_at=now - dt.timedelta(hours=1),
            )
        )
        for i in range(10):
            at = now + dt.timedelta(minutes=-30 + i)
            await store.runs.put_run(
                _run(
                    "disabled-run-" + chr(ord("a") + i),
                    workflow=disabled_wf,
                    created_at=at,
                    updated_at=at,
                )
            )
        enabled_run = await _seed_run(store, seed, "enabled-run-1")

        server = await _server(store, seed)
        handler = server.handlers["evolution"]
        seen: list[str] = []

        async def evaluate(project_id: str, cfg: Any, target: Any) -> Any:
            seen.append(target.id)
            return models.RunEvalResult(passed=True, score=90)

        await handler.sweepSOPDetections(None, evaluate)
        assert seen == [enabled_run.id]


async def test_evolution_project_level_sop_detection_skips_explicitly_disabled_sop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        now = _now()
        disabled_wf = models.WorkflowDefinition(
            id="wf-proj-disabled",
            name="显式关闭 SOP",
            project_id="evo-p",
            nodes=[
                models.WorkflowNode(
                    id="code",
                    name="开发",
                    type="agent",
                    agent_id=seed.agent.id,
                    executor_id="mock",
                    max_attempts=1,
                )
            ],
        )
        await store.catalog.put_workflow(disabled_wf)
        await store.projects.put_sop_detection(
            "evo-p",
            models.SOPDetectionConfig(
                enabled=True,
                model="codebuddy:claude-sonnet-5",
                enabled_at=now - dt.timedelta(hours=1),
                configured_by=3101,
            ),
        )
        await store.evolution.put_evo_sop_policy(
            models.EvoSOPPolicy(
                workflow_id=disabled_wf.id,
                project_id="evo-p",
                enabled=False,
                batch_size=5,
                updated_by=3101,
                updated_at=now - dt.timedelta(hours=1),
            )
        )
        await store.evolution.put_evo_sop_policy(
            models.EvoSOPPolicy(
                workflow_id=seed.wf.id,
                project_id="evo-p",
                enabled=True,
                batch_size=5,
                updated_by=3101,
                updated_at=now - dt.timedelta(hours=1),
            )
        )
        for i in range(4):
            at = now + dt.timedelta(minutes=-20 + i)
            await store.runs.put_run(
                _run(
                    "proj-disabled-" + chr(ord("a") + i),
                    workflow=disabled_wf,
                    created_at=at,
                    updated_at=at,
                )
            )
        enabled_run = await _seed_run(store, seed, "proj-enabled-1")

        server = await _server(store, seed)
        handler = server.handlers["evolution"]
        seen: list[str] = []

        async def evaluate(project_id: str, cfg: Any, target: Any) -> Any:
            seen.append(target.id)
            return models.RunEvalResult(passed=True, score=92)

        await handler.sweepSOPDetections(None, evaluate)
        assert seen == [enabled_run.id]


async def test_evolution_sop_rollback_hash_fallback_preserves_pre_rollback_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        now = _now()
        wf = copy.deepcopy(seed.wf)
        wf.version = 2
        await store.catalog.put_workflow(wf)
        v1_prompt = seed.agent.prompt
        v2_prompt = seed.agent.prompt + "\n修改稿 v2"
        v1_hash = content_hash(v1_prompt)
        v2_hash = content_hash(v2_prompt)

        await store.evolution.append_asset_version(
            models.AssetVersion(
                asset_kind=constants.EvoAssetAgent,
                asset_id=seed.agent.id,
                version=1,
                content=v1_prompt,
                hash=v1_hash,
                source=constants.EvoVersionBaseline,
                created_at=now - dt.timedelta(hours=3),
            )
        )
        await store.evolution.append_asset_version(
            models.AssetVersion(
                asset_kind=constants.EvoAssetAgent,
                asset_id=seed.agent.id,
                version=2,
                content=v2_prompt,
                hash=v2_hash,
                source=constants.EvoVersionManual,
                created_at=now - dt.timedelta(hours=2),
            )
        )
        await store.evolution.append_asset_version(
            models.AssetVersion(
                asset_kind=constants.EvoAssetAgent,
                asset_id=seed.agent.id,
                version=3,
                content=v1_prompt,
                hash=v1_hash,
                source=constants.EvoVersionRollback,
                note="回滚到 v1",
                created_at=now - dt.timedelta(minutes=10),
            )
        )

        for i, run_id in enumerate(("pre-rb-1", "pre-rb-2")):
            at = now + dt.timedelta(minutes=-150 + i * 10)
            await store.runs.put_run(
                _run(
                    run_id,
                    workflow=wf,
                    created_at=at,
                    updated_at=at,
                    total_tokens=60000,
                    tool_calls=6,
                    nodes={"code": _node("code", "succeeded", attempt=1)},
                )
            )
            await store.evolution.put_run_asset_pins(
                [
                    models.RunAssetPin(
                        run_id=run_id,
                        asset_kind=constants.EvoAssetAgent,
                        asset_id=seed.agent.id,
                        version=0,
                        hash=v1_hash,
                        created_at=at,
                    )
                ]
            )

        server = await _server(store, seed)
        handler = server.handlers["evolution"]
        detail = await handler.buildSOPDetail("evo-p", wf.id, 14)
        assert detail is not None
        assert len(detail.versions) == 2
        assert detail.versions[0].metrics.runs == 2
        assert detail.versions[1].metrics.runs == 0
        assert detail.versions[1].current is True
        assert detail.versions[1].source == constants.EvoVersionRollback


async def test_evolution_sop_inherited_role_model_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        user = await store.users.user(3101)
        assert user is not None
        project = await store.projects.project("evo-p")
        assert project is not None
        project.owner_id = user.id
        project.members = [models.ProjectMember(user_id=user.id, role="owner")]
        await store.projects.put_project(project)
        policy = models.EvoSOPPolicy(
            project_id="evo-p",
            workflow_id=seed.wf.id,
            enabled=True,
            batch_size=5,
            updated_by=user.id,
        )
        await store.evolution.put_evo_sop_policy(policy)

        async def pin_role(executor: str, model: str) -> None:
            role = copy.deepcopy(seed.agent)
            role.executor_id = executor
            role.model = model
            await store.catalog.put_agent(role)

        server = await _server(store, seed)
        handler = server.handlers["evolution"]
        async with _client(server) as client:
            for executor, model, inherited in (
                ("codex", "gpt-x", "codex:gpt-x"),
                ("claude", "sonnet", "claude-code:sonnet"),
            ):
                await pin_role(executor, model)
                assert await handler.workflowPreferredModel(seed.wf) == inherited
                current = await store.users.user(3101)
                assert current is not None
                actor, resolved, err = await handler.sopModelCredentials(
                    current, "", seed.wf, False
                )
                assert err is None
                assert actor.code_buddy_api_key == "ck_evo_test"
                assert resolved.startswith("codebuddy:")
                _, _, ok = await handler.resolveSOPActorUser(policy, seed.wf)
                assert ok is True
                assert await handler.sopActorCredentialError(current, policy, seed.wf) is None
                response = await client.post(
                    f"/api/evolution/sops/{seed.wf.id}/optimize",
                    json={"projectId": "evo-p"},
                    headers=_headers("owner-token"),
                )
                assert response.status_code == 409, response.text
                assert "API Key" not in str(response.json().get("error", ""))
                _, _, strict_err = await handler.sopModelCredentials(
                    current, inherited, seed.wf, False
                )
                assert strict_err is not None

            strict = copy.deepcopy(policy)
            strict.model = "codex:gpt-x"
            current = await store.users.user(3101)
            assert current is not None
            reason_err = await handler.sopActorCredentialError(current, strict, seed.wf)
            assert reason_err is not None
            assert str(reason_err) != FEATURE_CREDENTIALS_ERROR
            await store.evolution.put_evo_sop_policy(strict)
            reason = await handler.diagnoseSOPAutoBlockReason(
                "evo-p",
                seed.wf,
                strict,
                models.EvoBudgetStatus(),
                [],
                None,
                _now(),
            )
            assert "Codex" in reason
            assert "尚未配置可用的 AI 模型凭据" not in reason
            await store.evolution.put_evo_sop_policy(policy)

            await store.users.update_user_credentials(
                3101, users_repo.UserCredentialUpdate(code_buddy_api_key_clear=True)
            )
            await store.users.put_user(
                models.User(staff_id=3109, login_name="evo-sponsor", chinese_name="赞助")
            )
            sponsor = await store.users.user_by_login_name("evo-sponsor")
            assert sponsor is not None
            await store.users.set_platform_code_buddy_key(
                PlatformCodeBuddyKeyUpdate(
                    api_key="shared-fixture", models=["allowed-flash"]
                ),
                sponsor.id,
            )
            await pin_role("codebuddy", "deepseek-v4-flash-ioa")
            current = await store.users.user(3101)
            assert current is not None
            actor, resolved, err = await handler.sopModelCredentials(
                current, "", seed.wf, True
            )
            assert err is None
            assert resolved == "allowed-flash"
            assert actor.code_buddy_api_key == "shared-fixture"
            _, _, err = await handler.sopModelCredentials(
                current, "codebuddy:deepseek-v4-flash-ioa", seed.wf, True
            )
            assert err is not None
            response = await client.post(
                f"/api/evolution/sops/{seed.wf.id}/optimize",
                json={"projectId": "evo-p"},
                headers=_headers("owner-token"),
            )
            assert response.status_code == 409, response.text
            assert "共享 CodeBuddy" not in str(response.json().get("error", ""))

            monkeypatch.setenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", "false")
            _, _, shared_ok = await handler.resolveSOPActorUser(policy, seed.wf)
            assert shared_ok is False
            reason = await handler.diagnoseSOPAutoBlockReason(
                "evo-p",
                seed.wf,
                policy,
                models.EvoBudgetStatus(),
                [],
                None,
                _now(),
            )
            assert "平台共享 Key" in reason
            monkeypatch.setenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", "true")
            _, model, ok = await handler.resolveSOPActorUser(policy, seed.wf)
            assert ok is True
            assert model == "allowed-flash"


async def test_evolution_sop_gray_round_shows_rolled_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTFLOW_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AGENTFLOW_EVOLUTION_AUTO_ALLOW_SHARED_KEY", raising=False)
    async with _store() as store:
        seed = await _seed(store)
        now = _now()
        wf = copy.deepcopy(seed.wf)
        wf.version = 2
        await store.catalog.put_workflow(wf)
        v1_prompt = seed.agent.prompt
        v2_prompt = seed.agent.prompt + "\n修改稿 v2"
        for run in (
            _run(
                "rb-ctrl",
                workflow=wf,
                created_at=now - dt.timedelta(hours=3),
                total_tokens=50000,
                tool_calls=9,
                nodes={"code": _node("code", "succeeded", attempt=1)},
            ),
            _run(
                "rb-cand",
                workflow=wf,
                created_at=now - dt.timedelta(hours=2),
                total_tokens=44000,
                tool_calls=7,
                nodes={"code": _node("code", "succeeded", attempt=1)},
            ),
        ):
            await store.runs.put_run(run)
        await store.evolution.put_run_asset_pins(
            [
                models.RunAssetPin(
                    run_id="rb-ctrl",
                    asset_kind=constants.EvoAssetAgent,
                    asset_id=seed.agent.id,
                    version=2,
                    hash=content_hash(v1_prompt),
                    created_at=now - dt.timedelta(hours=3),
                ),
                models.RunAssetPin(
                    run_id="rb-cand",
                    asset_kind=constants.EvoAssetAgent,
                    asset_id=seed.agent.id,
                    version=3,
                    hash=content_hash(v2_prompt),
                    created_at=now - dt.timedelta(hours=2),
                ),
            ]
        )
        await store.evolution.put_evo_proposal(
            models.EvoProposal(
                id="evp-rb",
                project_id="evo-p",
                asset_kind=constants.EvoAssetAgent,
                asset_id=seed.agent.id,
                asset_name=seed.agent.name,
                title="回滚的灰度",
                base_content=v1_prompt,
                base_hash=content_hash(v1_prompt),
                base_version=2,
                candidate_content=v2_prompt,
                status=constants.EvoProposalRolledBack,
                canary=models.EvoCanary(
                    percent=50,
                    min_runs=5,
                    status=constants.EvoCanaryPromoted,
                    started_at=now - dt.timedelta(hours=4),
                    ended_at=now - dt.timedelta(hours=1),
                ),
            )
        )
        server = await _server(store, seed)
        handler = server.handlers["evolution"]
        detail = await handler.buildSOPDetail("evo-p", wf.id, 14)
        assert detail is not None
        assert len(detail.gray_rounds) == 1
        assert detail.gray_rounds[0].status == constants.EvoProposalRolledBack
        assert detail.gray_rounds[0].published is False
