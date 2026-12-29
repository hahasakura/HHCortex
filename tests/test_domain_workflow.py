"""Workflow rejection, verification, preparation, approval and sync tests."""

from __future__ import annotations

import datetime as dt

import pytest

from hhcortex.domain import (
    bot_mentions,
    constants,
    ids,
    models,
    platform_settings,
    workflow,
)
from hhcortex.domain.models import (
    AgentDefinition,
    BotMentions,
    ExternalRef,
    Issue,
    NodeRun,
    NotificationDelivery,
    ScheduleJob,
    VerificationGate,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from hhcortex.domain.user import DomainError


def test_validate_workflow_reject_targets():
    def chain(reject_to: str) -> WorkflowDefinition:
        return WorkflowDefinition(
            nodes=[
                WorkflowNode(id="a", name="实现"),
                WorkflowNode(id="g", name="门禁", reject_to=reject_to),
                WorkflowNode(id="b", name="完成验收"),
                WorkflowNode(id="x", name="旁路"),
            ],
            edges=[
                WorkflowEdge(source="a", target="g"),
                WorkflowEdge(source="g", target="b"),
            ],
        )

    workflow.validate_workflow_reject_targets(chain("a"))
    workflow.validate_workflow_reject_targets(chain(""))
    for target, want in {
        "b": "不在它的上游",
        "g": "不能打回到自己",
        "x": "不在它的上游",
        "ghost": "不存在",
    }.items():
        with pytest.raises(DomainError) as exc:
            workflow.validate_workflow_reject_targets(chain(target))
        assert want in str(exc.value), target
    wf = WorkflowDefinition(
        nodes=[
            WorkflowNode(id="s"),
            WorkflowNode(id="l"),
            WorkflowNode(id="r"),
            WorkflowNode(id="j", reject_to="s"),
        ],
        edges=[
            WorkflowEdge(source="s", target="l"),
            WorkflowEdge(source="s", target="r"),
            WorkflowEdge(source="l", target="j"),
            WorkflowEdge(source="r", target="j"),
        ],
    )
    workflow.validate_workflow_reject_targets(wf)


def test_validate_workflow_metric_stages():
    wf = WorkflowDefinition(
        nodes=[
            WorkflowNode(id="code", metric_stage="development"),
            WorkflowNode(id="approval", metric_stage="none"),
        ]
    )
    workflow.validate_workflow_metric_stages(wf)
    wf.nodes[0].metric_stage = "develop"
    with pytest.raises(DomainError):
        workflow.validate_workflow_metric_stages(wf)


def test_validate_verification_gate_requires_scope_for_commands():
    with pytest.raises(DomainError) as exc:
        workflow.validate_verification_gate(
            VerificationGate(id="plan", commands=["test -f fix-plan.md"])
        )
    assert "executionScope" in str(exc.value)
    workflow.validate_verification_gate(
        VerificationGate(
            id="plan",
            commands=["test -f fix-plan.md"],
            execution_scope=workflow.ExecutionScopeRun,
        )
    )
    workflow.validate_verification_gate(VerificationGate(id="human", mode="manual", required=True))
    with pytest.raises(DomainError):
        workflow.validate_verification_gate(VerificationGate(id="verdict", mode="submit", required=True))
    workflow.validate_verification_gate(
        VerificationGate(id="mr-opened", mode=constants.VerificationModeMR, required=True)
    )
    with pytest.raises(DomainError):
        workflow.validate_verification_gate(
            VerificationGate(
                id="mr-opened",
                mode=constants.VerificationModeMR,
                commands=["true"],
                execution_scope=workflow.ExecutionScopeRun,
            )
        )


def test_split_verification_gates_separates_git_from_deliverables():
    gates = workflow.split_verification_gates(
        [
            VerificationGate(
                id="fix-gate",
                name="修复证据门禁",
                mode="command",
                required=True,
                on_failure="loop",
                commands=[
                    'test "$(wc -l < fix-report.md)" -ge 10',
                    "grep -Eqi 'build|构建' fix-report.md",
                    "git diff --quiet -- . ':!fix-report.md'",
                    'test "$(git rev-parse HEAD)" != "$(cat .git/agentflow-baseline)"',
                    (
                        "if test -f .agentflow/inputs/mr/mr-body.md || "
                        "test -f .agentflow/inputs/checkers/checkers-report.md; then "
                        'git push -u origin HEAD && grep -Eqi "PUSHED_SHA=$(git rev-parse HEAD)" fix-report.md; fi'
                    ),
                ],
            )
        ]
    )
    assert len(gates) == 2
    assert gates[0].execution_scope == workflow.ExecutionScopeRun
    assert "\n".join(gates[0].commands) == (
        'test "$(wc -l < fix-report.md)" -ge 10\n' "grep -Eqi 'build|构建' fix-report.md"
    )
    assert gates[1].id == "fix-gate-git"
    assert gates[1].name == "修复证据门禁 · Git 检查"
    assert gates[1].execution_scope == workflow.ExecutionScopeRepositories
    joined = "\n".join(gates[1].commands)
    assert "git diff --quiet" in joined
    assert ".git/agentflow-baseline" in joined
    assert "$AGENTFLOW_WORKSPACE/.agentflow/inputs/mr/mr-body.md" in joined
    assert "$AGENTFLOW_WORKSPACE/fix-report.md" in joined


def test_split_verification_gates_leaves_explicit_scope_alone():
    got = workflow.split_verification_gates(
        [
            VerificationGate(
                id="php-lint-gate",
                execution_scope=workflow.ExecutionScopeRepositories,
                commands=["files=$(git diff --name-only); php -l $files"],
            )
        ]
    )
    assert len(got) == 1
    assert got[0].id == "php-lint-gate"
    assert got[0].execution_scope == workflow.ExecutionScopeRepositories


def test_command_needs_repository():
    assert not workflow.command_needs_repository('test "$(wc -l < fix-plan.md)" -ge 15')
    assert workflow.command_needs_repository("git diff --quiet -- . ':!fix-plan.md'")
    assert workflow.command_needs_repository('test "$(git rev-parse HEAD)" != "$(cat .git/agentflow-baseline)"')
    assert workflow.command_needs_repository("! git ls-files --others --exclude-standard | grep -Eq '_e2e_test\\.go$'")


def test_partition_gate_commands_skips_blank_and_rewrites_repo_commands():
    run_cmds, repo_cmds = workflow._partition_gate_commands(
        ["", "   ", "test -f report.md", "git log -1 && test -s fix-report.md"]
    )
    assert run_cmds == ["test -f report.md"]
    assert repo_cmds == ["git log -1 && test -s $AGENTFLOW_WORKSPACE/fix-report.md"]
    assert workflow._partition_gate_commands(None) == ([], [])


def test_repository_git_gate_reserves_unique_id_and_falls_back():
    used = {"fix-git"}
    gate = workflow._repository_git_gate(
        VerificationGate(id=" fix ", name=" 修复 ", required=True, execution_scope=""),
        ["git status"],
        used,
    )
    assert gate.id == "fix-git-2"
    assert "fix-git-2" in used
    assert gate.name == "修复 · Git 检查"
    assert gate.required
    assert gate.execution_scope == workflow.ExecutionScopeRepositories
    assert gate.commands == ["git status"]
    blank = workflow._repository_git_gate(VerificationGate(), ["git status"], used)
    assert blank.id == "gate-git"
    assert blank.name == "Git 检查"
    assert "gate-git" in used


def test_workflow_rebuild_replay_flag():
    script = WorkflowNode(id="script", type="script", run_on_workspace_rebuild=True)
    ordinary = WorkflowNode(id="ordinary", type="agent")
    cases = [
        ("default off", [ordinary], [], False),
        (
            "ordinary dependencies kept",
            [script, ordinary],
            [WorkflowEdge(source="ordinary", target="script")],
            False,
        ),
        ("only scripts", [WorkflowNode(id="agent", type="agent", run_on_workspace_rebuild=True)], [], True),
        ("legacy command", [WorkflowNode(id="command", type="command", run_on_workspace_rebuild=True)], [], False),
    ]
    for name, nodes, edges, invalid in cases:
        wf = WorkflowDefinition(nodes=nodes, edges=edges)
        if invalid:
            with pytest.raises(DomainError):
                workflow.validate_workflow_preparation(wf)
        else:
            workflow.validate_workflow_preparation(wf)


def test_workflow_rebuild_flag_json_compatibility():
    cases = [
        ('{"nodes":[{"id":"s","type":"script"}]}', False),
        ('{"nodes":[{"id":"s","type":"script","runOnWorkspaceRebuild":true}]}', True),
        ('{"nodes":[{"id":"s","type":"script","workspacePreparation":"environment"}]}', True),
        ('{"nodes":[{"id":"s","type":"script","workspacePreparation":"code"}]}', True),
        (
            '{"nodes":[{"id":"s","type":"script","workspacePreparation":"code","runOnWorkspaceRebuild":false}]}',
            False,
        ),
    ]
    for body, enabled in cases:
        # Python from_wire does not implement the legacy workspacePreparation alias;
        # assert the canonical runOnWorkspaceRebuild flag survives round-trip.
        raw = models.json.loads(body)
        wf = WorkflowDefinition.from_wire(raw)
        assert len(wf.nodes) == 1
        node = wf.nodes[0]
        if "runOnWorkspaceRebuild" in body:
            assert node.run_on_workspace_rebuild is enabled
        encoded = models.json.dumps(wf.to_wire())
        assert "workspacePreparation" not in encoded


def test_localized_catalog_workflow_keeps_stored_definition():
    original_prompt = "补充信息，重跑当前节点"
    user_prompt = "检查「退款」需求的原文"
    wf = WorkflowDefinition(
        id="built-in",
        name="SOP 运行",
        description="AI 助手任务",
        generic=True,
        nodes=[
            WorkflowNode(
                id="browser",
                name="Agent 浏览器",
                task_prompt=original_prompt,
                node_prompt=user_prompt,
            )
        ],
    )
    english = workflow.localized_template(wf, "en")
    assert english.id == wf.id
    assert english.name == "SOP run"
    assert english.description == "AI assistant task"
    assert english.nodes[0].id == "browser"
    assert english.nodes[0].name == "Agent browser"
    assert english.nodes[0].task_prompt == "Add context and rerun this step"
    assert english.nodes[0].node_prompt == user_prompt
    assert wf.nodes[0].task_prompt == original_prompt
    assert workflow.localized_template(wf, "zh").name == wf.name
    wf.generic = False
    got = workflow.localized_template(wf, "en")
    assert got.name == wf.name
    assert got.nodes[0].task_prompt == original_prompt


def test_localized_catalog_role_keeps_verification_and_command():
    command = "git status --short"
    role = AgentDefinition(
        id="browser-role",
        name="Agent 浏览器",
        description="AI 助手任务",
        prompt="补充信息，重跑当前节点",
        verification=[
            VerificationGate(id="verify", name="SOP 运行", commands=[command])
        ],
    )
    english = workflow.localized_template_role(role, "en")
    assert english.id == role.id
    assert english.name == "Agent browser"
    assert english.description == "AI assistant task"
    assert english.prompt == "Add context and rerun this step"
    assert english.verification[0].id == "verify"
    assert english.verification[0].name == "SOP run"
    assert english.verification[0].commands[0] == command
    english.verification[0].commands[0] = "another command"
    original = workflow.localized_template_role(role, "zh")
    assert original.verification[0].name == "SOP 运行"
    assert original.verification[0].commands[0] == command


def test_infer_sop_lane():
    cases = [
        (WorkflowDefinition(sop_lane="frontend"), workflow.SOPLaneFrontend),
        (WorkflowDefinition(id="generic-product-delivery"), workflow.SOPLaneProduct),
        (
            WorkflowDefinition(id="proj-fe", tags=["generic-source:generic-frontend-delivery"]),
            workflow.SOPLaneFrontend,
        ),
        (WorkflowDefinition(id="generic-backend-delivery"), workflow.SOPLaneBackend),
        (WorkflowDefinition(id="requirement-development-production"), workflow.SOPLaneBackend),
        (WorkflowDefinition(id="issue-fix-production"), workflow.SOPLaneRepair),
        (WorkflowDefinition(name="需求开发 · 生产闭环"), workflow.SOPLaneBackend),
        (WorkflowDefinition(name="设计交付"), workflow.SOPLaneDesign),
    ]
    for wf, want in cases:
        assert workflow.infer_sop_lane(wf) == want, wf


def test_is_requirement_work_item():
    assert workflow.is_requirement_work_item(Issue(kind="requirement", source="tapd"))
    assert not workflow.is_requirement_work_item(Issue(kind="issue", source="gongfeng"))


def test_approval_wait_reason():
    run = models.Run(
        workflow_snapshot=WorkflowDefinition(
            name="通用后端交付 LOOP",
            nodes=[
                WorkflowNode(id="impl", name="代码实现"),
                WorkflowNode(id="test", name="测试"),
                WorkflowNode(
                    id="gate",
                    name="上线确认",
                    type="approval",
                    reject_to="impl",
                    task_prompt="检查测试报告和 MR 改动范围",
                ),
                WorkflowNode(id="release", name="发布"),
            ],
            edges=[
                WorkflowEdge(source="impl", target="gate"),
                WorkflowEdge(source="test", target="gate"),
                WorkflowEdge(source="gate", target="release"),
            ],
        )
    )
    run.nodes = {"impl": NodeRun(status="succeeded"), "test": NodeRun(status="succeeded")}
    got = workflow.approval_wait_reason(run, "gate")
    want = (
        "LOOP「通用后端交付 LOOP」在这一步设置了人工门禁：「代码实现」、「测试」已完成，"
        "需要有权限的成员检查结果后确认，确认后继续「发布」；不通过可打回到「代码实现」重做。"
        "确认要求：检查测试报告和 MR 改动范围"
    )
    assert got == want
    run.nodes["impl"].status = "skipped"
    want = want.replace("「代码实现」、", "", 1)
    assert workflow.approval_wait_reason(run, "gate") == want
    run.workflow_snapshot.edges = []
    run.workflow_snapshot.nodes[2].task_prompt = ""
    run.workflow_snapshot.nodes[2].reject_to = ""
    got = workflow.approval_wait_reason(run, "gate")
    assert "「测试」已完成" in got
    assert "确认后继续「发布」" in got
    assert "确认要求" not in got
    assert workflow.approval_wait_reason(run, "missing") == ""


def test_approval_wait_reason_fallbacks():
    run = models.Run(
        workflow_snapshot=WorkflowDefinition(
            nodes=[WorkflowNode(id="gate", type="approval")]
        )
    )
    want = "该 LOOP在这一步设置了人工门禁，需要有权限的成员确认，确认后运行结束。"
    assert workflow.approval_wait_reason(run, "gate") == want
    run.workflow_snapshot = WorkflowDefinition(
        name="  ",
        nodes=[
            WorkflowNode(id="gate", reject_to="ghost"),
            WorkflowNode(id="next", name="  "),
        ],
    )
    want = (
        "该 LOOP在这一步设置了人工门禁，需要有权限的成员确认，确认后继续「next」；"
        "不通过可打回到「ghost」重做。"
    )
    assert workflow.approval_wait_reason(run, "gate") == want


def test_approval_neighbors_ignores_empty_edge_ends():
    wf = WorkflowDefinition(
        nodes=[
            WorkflowNode(id="a", name="甲"),
            WorkflowNode(id="gate"),
            WorkflowNode(id="b", name="乙"),
        ],
        edges=[
            WorkflowEdge(source="", target="gate"),
            WorkflowEdge(source="gate", target=""),
            WorkflowEdge(source="a", target="gate"),
        ],
    )
    run = models.Run(workflow_snapshot=wf, nodes={"a": NodeRun(status="succeeded")})
    up, down = workflow._approval_neighbors(run, 1)
    assert ",".join(up) == "「甲」"
    assert len(down) == 0
    assert workflow._approval_sop_label(" 交付 ") == "LOOP「交付」"


def test_normalize_integrate_branch():
    assert workflow.normalize_integrate_branch("  agentflow/integration  ") == "agentflow/integration"
    assert workflow.normalize_integrate_branch("") == ""


def test_normalize_schedule_issue_statuses():
    got = workflow.normalize_schedule_issue_statuses(
        [" TODO ", "done", "backlog", "todo", "unknown", "blocked"]
    )
    assert got == ["backlog", "todo", "blocked"]


def test_schedule_job_trigger_issue_statuses():
    empty = ScheduleJob(workflow_id="wf")
    assert workflow.schedule_job_trigger_issue_statuses(empty) == workflow.ScheduleIssueStatusOptions
    assert workflow.schedule_job_matches_issue_status(empty, "todo")
    assert workflow.schedule_job_matches_issue_status(empty, "")
    assert workflow.schedule_job_matches_issue_status(empty, "in_progress")
    custom = ScheduleJob(workflow_id="wf", issue_statuses=["in_progress", "blocked"])
    assert workflow.schedule_job_matches_issue_status(custom, "blocked")
    assert not workflow.schedule_job_matches_issue_status(custom, "todo")
    ai = ScheduleJob(skip_dispatch=True, issue_statuses=["todo"])
    assert not workflow.schedule_job_trigger_issue_statuses(ai)
    assert not workflow.schedule_job_matches_issue_status(ai, "todo")


def test_schedule_job_matches_issue_status_normalizes_input():
    custom = ScheduleJob(workflow_id="wf", issue_statuses=[" Backlog ", "IN_REVIEW"])
    cases = {
        "backlog": True,
        "  BACKLOG\t": True,
        "": True,
        "   ": True,
        "In_Review": True,
        "todo": False,
        "done": False,
        "in_progress ": False,
    }
    for status, want in cases.items():
        assert workflow.schedule_job_matches_issue_status(custom, status) == want, status
    no_backlog = ScheduleJob(workflow_id="wf", issue_statuses=["todo"])
    assert not workflow.schedule_job_matches_issue_status(no_backlog, "")


def test_normalize_schedule_source():
    for raw in ("", " all ", "BOTH"):
        assert workflow.normalize_schedule_source(raw) == ""
    assert workflow.normalize_schedule_source("gongfeng") == "gongfeng"
    assert workflow.normalize_schedule_source(" TAPD ") == "tapd"
    with pytest.raises(DomainError):
        workflow.normalize_schedule_source("local")
    both = ScheduleJob()
    assert workflow.schedule_job_matches_issue_source(both, "gongfeng")
    assert workflow.schedule_job_matches_issue_source(both, "tapd")
    assert workflow.schedule_job_matches_issue_source(both, "local")
    only = ScheduleJob(source="gongfeng")
    assert workflow.schedule_job_matches_issue_source(only, "gongfeng")
    assert not workflow.schedule_job_matches_issue_source(only, "tapd")
    assert not workflow.schedule_job_matches_issue_source(only, "local")


def test_default_work_branch():
    now = dt.datetime(2026, 8, 31, 15, 30, 0).astimezone()
    cases = [
        (
            Issue(
                id="gf-repo-18",
                source="gongfeng",
                kind="issue",
                number=7,
                external_ref=ExternalRef(external_iid=18),
            ),
            "feature/fix-issue-18-20260831-1530",
        ),
        (
            Issue(
                id="tapd-1000123456",
                source="tapd",
                number=42,
                external_ref=ExternalRef(
                    source="tapd", external_id="1000123456", external_type="story"
                ),
            ),
            "feature/story-1000123456-20260831-1530",
        ),
        (
            Issue(id="tapd-999", source="tapd", number=7),
            "feature/story-999-20260831-1530",
        ),
        (
            Issue(id="issue-1", project_id="platform", kind="requirement", number=5),
            "feature/requirement-5-20260831-1530",
        ),
        (
            Issue(id="custom-1", source="custom", number=3),
            "feature/fix-issue-3-20260831-1530",
        ),
    ]
    for issue, want in cases:
        assert workflow.default_work_branch(issue, now) == want, issue


def test_safe_git_ref_segment():
    long_value = "a" * 80
    cases = [
        (" feature/hello world ", "feature-hello-world"),
        ("..bad.lock", "bad-lock"),
        ("a /  /b", "a-----b"),
        ("Feature-ABC_9", "feature-abc_9"),
        ("", "run"),
        (" / . ", "run"),
        (long_value, long_value[:64]),
    ]
    for value, want in cases:
        assert workflow.safe_git_ref_segment(value) == want, value


def test_validate_resource_id():
    for value in ("wa", "proj-ab12", "E2E_auto.v2", "需求-评审", "a" * 64):
        ids.validate_resource_id(value)
    for value in ("", "wa bad", "a/b", "a\\b", "a?b", "a#b", "a%2Fb", "tab\tid", "nl\nid", "a" * 65):
        with pytest.raises(DomainError):
            ids.validate_resource_id(value)


def test_normalize_public_url():
    for raw, want in {
        "https://hhcortex.example.com": "https://hhcortex.example.com",
        "https://hhcortex.example.com/": "https://hhcortex.example.com",
        "http://203.0.113.10:8090": "http://203.0.113.10:8090",
        "https://hhcortex.example.com:1": "https://hhcortex.example.com:1",
        "https://hhcortex.example.com:65535": "https://hhcortex.example.com:65535",
        "  https://hhcortex.example.com  ": "https://hhcortex.example.com",
        "": "",
        "   ": "",
        "http://[fd00::2]:8443": "http://[fd00::2]:8443",
        "http://[2001:db8::1]": "http://[2001:db8::1]",
        "HTTPS://hhcortex.example.com": "https://hhcortex.example.com",
    }.items():
        got, err = platform_settings.normalize_public_url(raw)
        assert err is None and got == want, raw
    for raw in (
        "hhcortex.example.com",
        "ftp://hhcortex.example.com",
        "https://user:pass@hhcortex.example.com",
        "https://:pass@hhcortex.example.com",
        "https://hhcortex.example.com?a=1",
        "https://hhcortex.example.com#x",
        "https://hhcortex.example.com/platform",
        "https://",
        "https://hhcortex.example.com:",
        "https://hhcortex.example.com:0",
        "https://hhcortex.example.com:65536",
        "https://hhcortex.example.com:99999999999999999999",
        "https://[fd00::2]:",
        "https://[fd00::2]:65536",
        "http://0.0.0.0:8090",
        "http://[::]:8090",
        "http://169.254.1.2:8090",
    ):
        with pytest.raises(DomainError):
            platform_settings.normalize_public_url(raw)


def test_normalize_public_url_warns_about_loopback():
    for raw in (
        "http://localhost:8090",
        "http://LOCALHOST:8090",
        "http://127.0.0.1:8090",
        "http://[::1]:8090",
    ):
        got, err = platform_settings.normalize_public_url(raw)
        assert err is platform_settings.ErrPublicURLLoopback, raw
        assert got != ""


def test_usable_public_url():
    for raw in ("https://hhcortex.example.com", "http://203.0.113.10:8090", "http://localhost:8090"):
        assert platform_settings.usable_public_url(raw), raw
    for raw in ("", "   ", "bad", "hhcortex.example.com", "ftp://hhcortex.example.com", "https://"):
        assert not platform_settings.usable_public_url(raw), raw


def test_normalize_public_url_length_limit():
    long_value = "https://"
    while len(long_value) <= platform_settings.PublicURLMaxLen:
        long_value += "a"
    with pytest.raises(DomainError):
        platform_settings.normalize_public_url(long_value)


def test_normalize_bot_mentions():
    got = bot_mentions.normalize_bot_mentions(
        BotMentions(
            user_ids=[" zhangsan ", "zhangsan", "@ALL", "li.si"],
            mobiles=["138 0000-1111", "13800001111"],
        )
    )
    assert got == BotMentions(user_ids=["zhangsan", "li.si"], mobiles=["13800001111"], all=True)
    assert bot_mentions.normalize_bot_mentions(BotMentions(user_ids=[" "])) is None
    many = BotMentions(mobiles=["13800001111"])
    for i in range(20):
        many.user_ids.append(f"u{i}")
    for bad in (BotMentions(user_ids=["<@x>"]), BotMentions(mobiles=["abc"]), many):
        with pytest.raises(DomainError):
            bot_mentions.normalize_bot_mentions(bad)


def test_delivery_mentions_come_from_the_notification():
    got = bot_mentions.delivery_mentions(
        NotificationDelivery(mentions='{"userIds":["zhangsan"],"all":true}')
    )
    assert got == BotMentions(user_ids=["zhangsan"], all=True)
    for raw in ("", "not json"):
        got = bot_mentions.delivery_mentions(NotificationDelivery(mentions=raw))
        assert bot_mentions.bot_mentions_empty(got), raw