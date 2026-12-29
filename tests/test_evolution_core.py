from __future__ import annotations

from hhcortex import locale
from hhcortex.domain.constants import (
    EvoAssetAgent,
    EvoAssetRule,
    EvoFindingOpen,
    EvoGroupDiagnosis,
    EvoGroupHoldout,
    EvoGroupPinned,
    EvoGroupRegression,
    EvoLevelOff,
    EvoLevelPropose,
    EvoOutcomeBlocked,
    EvoOutcomeChanged,
    EvoOutcomeFixed,
    EvoOutcomeRegressed,
    EvoOutcomeSame,
    RunEvalSucceeded,
    RunPurposeEvolutionReplay,
)
from hhcortex.domain.models import (
    AgentDefinition,
    EvoFinding,
    EvoReplay,
    EvoSignal,
    NodeRun,
    RepositoryContext,
    RuleDefinition,
    Run,
    RunEvalFinding,
    RunEvalRecord,
    RunEvalResult,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.evolution import (
    DiagnoseInput,
    SignalEvalLow,
    SignalNodeFailed,
    SignalUserFeedback,
    build_evidence,
    build_improver_prompt,
    diagnose,
    feedback_sample,
    improver,
    outcome,
    parse_candidate,
    plan_samples,
    replay_repositories,
    replay_waiting,
    run_score,
    static_check,
    summarize,
)


def make_workflow() -> WorkflowDefinition:
    return WorkflowDefinition(
        id="wf",
        nodes=[
            WorkflowNode(id="plan", agent_id="planner"),
            WorkflowNode(id="code", agent_id="coder"),
            WorkflowNode(id="gate", type="approval"),
            WorkflowNode(id="build", agent_id="preview-build"),
        ],
    )


def make_run(id: str, status: str, nodes: dict[str, NodeRun]) -> Run:
    return Run(
        id=id,
        workflow_id="wf",
        status=status,
        workflow_snapshot=make_workflow(),
        nodes=nodes,
    )


def make_input(runs: list[Run]) -> DiagnoseInput:
    agents = {
        "planner": AgentDefinition(id="planner", name="规划师", rules=["r1"]),
        "coder": AgentDefinition(id="coder", name="开发"),
    }

    def agent(_wf: WorkflowDefinition, id: str) -> tuple[AgentDefinition, bool]:
        return agents.get(id, AgentDefinition()), id in agents

    def rule(id: str) -> tuple[RuleDefinition, bool]:
        if id == "r1":
            return RuleDefinition(id="r1", name="提交规范"), True
        return RuleDefinition(), False

    return DiagnoseInput(
        project_id="p1",
        runs=runs,
        agent=agent,
        rule=rule,
        level=lambda _kind, _id: EvoLevelPropose,
    )


def test_diagnose_attributes_failures_to_agents() -> None:
    runs = [
        make_run(
            "r-a",
            "failed",
            {"plan": NodeRun(status="succeeded"), "code": NodeRun(status="failed", error="编译失败")},
        ),
        make_run(
            "r-b",
            "failed",
            {"plan": NodeRun(status="succeeded"), "code": NodeRun(status="failed", error="测试失败")},
        ),
        make_run(
            "r-c",
            "succeeded",
            {
                "plan": NodeRun(status="succeeded", rework_count=1, feedback="计划太粗"),
                "code": NodeRun(status="succeeded"),
            },
        ),
    ]
    found = diagnose(make_input(runs))
    assert len(found) == 1
    f = found[0]
    assert f.asset_kind == EvoAssetAgent
    assert f.asset_id == "coder"
    assert f.status == EvoFindingOpen
    assert f.project_id == "p1"
    assert f.severity == "medium"
    assert len(f.sample_run_ids) == 2
    assert "2 次节点失败" in f.title
    assert "编译失败" in f.summary


def test_diagnose_eval_and_feedback_signals() -> None:
    import datetime as dt

    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    run = make_run(
        "r-a",
        "succeeded",
        {
            "plan": NodeRun(status="succeeded", finished_at=now - dt.timedelta(hours=1)),
            "code": NodeRun(status="succeeded", finished_at=now),
        },
    )
    inp = make_input([run])
    inp.evals = {
        "r-a": RunEvalRecord(
            status=RunEvalSucceeded,
            passed=False,
            result=RunEvalResult(
                findings=[
                    RunEvalFinding(severity="high", rule_id="r1", message="提交信息不符合规范"),
                    RunEvalFinding(severity="medium", rule_id="r1", message="缺少 issue 号"),
                    RunEvalFinding(severity="info", node_id="plan", message="忽略"),
                ]
            ),
        )
    }
    inp.feedback = [
        EvoSignal(run_id="r-a", detail="代码风格差"),
        EvoSignal(run_id="r-a", node_id="code", detail="没有写测试"),
        EvoSignal(run_id="other", detail="不在窗口内"),
    ]
    found = diagnose(inp)
    by_id = {f.asset_kind + ":" + f.asset_id: f for f in found}
    rule = by_id.get(EvoAssetRule + ":r1")
    assert rule is not None and len(rule.signals) == 2 and rule.signals[0].kind == SignalEvalLow
    coder = by_id.get(EvoAssetAgent + ":coder")
    assert coder is not None and len(coder.signals) == 2
    assert EvoAssetAgent + ":planner" not in by_id


def test_diagnose_keeps_one_explicit_feedback_on_successful_run() -> None:
    run = make_run("feedback-once", "succeeded", {"code": NodeRun(status="succeeded")})
    inp = make_input([run])
    inp.feedback = [
        EvoSignal(
            id="human",
            run_id=run.id,
            node_id="code",
            kind=SignalUserFeedback,
            detail="预期定位第 4 行，实际选择第 1 行",
        )
    ]
    found = diagnose(inp)
    assert len(found) == 1
    assert found[0].asset_id == "coder"
    assert len(found[0].signals) == 1
    assert found[0].signals[0].id == "human"
    run.nodes["code"].rework_count = 1
    inp = make_input([run])
    assert diagnose(inp) == []


def test_diagnose_skips_replays_and_disabled_assets() -> None:
    replay = make_run("r-replay", "failed", {"code": NodeRun(status="failed")})
    replay.execution_context.purpose = RunPurposeEvolutionReplay
    normal = make_run(
        "r-a",
        "failed",
        {"code": NodeRun(status="failed"), "build": NodeRun(status="failed")},
    )
    inp = make_input([replay, normal])
    got = diagnose(inp)
    assert len(got) == 1
    assert len(got[0].sample_run_ids) == 1
    assert got[0].sample_run_ids[0] == "r-a"
    inp.level = lambda _kind, _id: EvoLevelOff
    assert diagnose(inp) == []


def test_run_score_and_outcome() -> None:
    cases = [
        (Run(status="succeeded", nodes={"a": NodeRun()}), 2),
        (Run(status="succeeded", nodes={"a": NodeRun(rework_count=2)}), 1),
        (Run(status="failed"), 0),
        (Run(status="cancelled"), 0),
        (Run(status="running"), -1),
    ]
    for run, want in cases:
        assert run_score(run) == want
    assert outcome(0, 2) == EvoOutcomeFixed
    assert outcome(2, 1) == EvoOutcomeRegressed
    assert outcome(1, 1) == EvoOutcomeSame
    assert replay_waiting(Run(status="running", nodes={"g": NodeRun(status="waiting_approval")}))
    assert not replay_waiting(Run(status="running", nodes={"g": NodeRun(status="running")}))


def replays(*outcomes: str) -> list[EvoReplay]:
    return [EvoReplay(group=EvoGroupDiagnosis, outcome=o) for o in outcomes]


def test_summarize_feedback_only_finding() -> None:
    def clean(group: str, outcome_value: str) -> EvoReplay:
        return EvoReplay(group=group, source_score=2, outcome=outcome_value)

    s = summarize(
        [
            clean(EvoGroupDiagnosis, EvoOutcomeSame),
            clean(EvoGroupRegression, EvoOutcomeSame),
        ]
    )
    assert s.passed
    assert "反馈类问题" in s.verdict
    assert "结论也没有变化" in s.verdict

    s = summarize(
        [
            clean(EvoGroupDiagnosis, EvoOutcomeChanged),
            clean(EvoGroupRegression, EvoOutcomeSame),
        ]
    )
    assert s.passed and s.changed == 1 and s.unchanged == 1
    assert "1 个回放按新正文改变了结论" in s.verdict

    s = summarize(
        [
            clean(EvoGroupDiagnosis, EvoOutcomeRegressed),
            clean(EvoGroupRegression, EvoOutcomeSame),
        ]
    )
    assert not s.passed
    assert "1 个退化" in s.verdict

    s = summarize(
        [
            EvoReplay(group=EvoGroupDiagnosis, source_score=0, outcome=EvoOutcomeSame),
            clean(EvoGroupDiagnosis, EvoOutcomeSame),
        ]
    )
    assert not s.passed


def test_feedback_sample() -> None:
    ok = Run(id="r1", status="succeeded")
    finding = EvoFinding(
        signals=[
            EvoSignal(run_id="r1", kind=SignalUserFeedback),
            EvoSignal(run_id="r2", kind=SignalNodeFailed),
        ]
    )
    assert feedback_sample(ok, finding)
    assert not feedback_sample(Run(id="r3", status="succeeded"), finding)
    assert not feedback_sample(Run(id="r1", status="running"), finding)


def test_summarize_verdict() -> None:
    cases = [
        ("empty", [], False, "没有可回放"),
        ("in progress", replays(EvoOutcomeFixed, ""), False, "回放进行中 1/2"),
        ("fixed", replays(EvoOutcomeFixed, EvoOutcomeSame), True, "通过"),
        (
            "fixed with one regression",
            replays(EvoOutcomeFixed, EvoOutcomeFixed, EvoOutcomeRegressed),
            True,
            "通过",
        ),
        ("tie", replays(EvoOutcomeFixed, EvoOutcomeRegressed), False, "未通过：修好 1"),
        (
            "two regressions",
            replays(
                EvoOutcomeFixed,
                EvoOutcomeFixed,
                EvoOutcomeFixed,
                EvoOutcomeRegressed,
                EvoOutcomeRegressed,
            ),
            False,
            "未通过",
        ),
        ("nothing fixed", replays(EvoOutcomeSame), False, "未通过：没有修好"),
        ("all blocked", replays(EvoOutcomeBlocked), False, "全部回放被"),
    ]
    for name, inp, passed, prefix in cases:
        s = summarize(inp)
        assert s.passed == passed and s.verdict.startswith(prefix), (name, s.passed, s.verdict)
    s = summarize(replays(EvoOutcomeFixed, EvoOutcomeBlocked))
    assert s.passed and s.blocked == 1 and "1 个样本被阻塞" in s.verdict


def test_plan_samples_groups_and_dedup() -> None:
    def mk(*ids: str) -> list[Run]:
        return [Run(id=i, workflow_id="wf") for i in ids]

    replay = Run(id="x", workflow_id="wf")
    replay.execution_context.purpose = RunPurposeEvolutionReplay
    failing = [*mk("f1", "f2", "f3", "f4", "f5"), replay, Run(id="noflow")]
    plans = plan_samples(failing, mk("s1", "f1", "s2", "s3"), mk("s1", "p1"))
    got: dict[str, list[str]] = {}
    for p in plans:
        got.setdefault(p.group, []).append(p.run.id)
    want = {
        EvoGroupDiagnosis: "f1,f2",
        EvoGroupHoldout: "f3,f4",
        EvoGroupPinned: "s1,p1",
        EvoGroupRegression: "s2,s3",
    }
    for group, ids in want.items():
        assert ",".join(got.get(group, [])) == ids, (group, got)


def test_replay_repositories_isolates_branches() -> None:
    source = Run(
        repositories=[
            RepositoryContext(
                repository_id="app",
                work_branch="feature/x",
                base_branch="",
                default_branch="main",
                workspace_dir="/tmp/ws",
                integrate_branch="release",
                require_existing_work_branch=True,
                create_new_work_branch=True,
            ),
            RepositoryContext(
                repository_id="docs",
                read_only=True,
                work_branch="main",
                base_branch="main",
            ),
            RepositoryContext(),
        ]
    )
    out = replay_repositories(source, "evr-1")
    assert len(out) == 2
    app = out[0]
    assert app.work_branch == "evo/evr-1"
    assert app.base_branch == "main"
    assert app.workspace_dir == ""
    assert app.integrate_branch == ""
    assert not app.require_existing_work_branch
    assert not app.create_new_work_branch
    assert out[1].work_branch == ""
    assert out[1].base_branch == "main"
    assert source.repositories[0].work_branch == "feature/x"


def test_parse_candidate() -> None:
    c = parse_candidate(
        '好的，结果如下：\n```json\n{"title":" 补充测试要求 ","rationale":"r","content":" 新正文 "}\n```'
    )
    assert c.title == "补充测试要求" and c.content == "新正文"
    c = parse_candidate('{"content":"x"}')
    assert c.title == "改进正文"
    raw = (
        '{"title":"补充 e2e","rationale":"第一行\n第二行","content":"工作领域：评审。\n\t- 必须检查 '
        '\\"端到端\\" 用例\r\n- 缺失即 REJECT"}'
    )
    c = parse_candidate(raw)
    assert c.content == '工作领域：评审。\n\t- 必须检查 "端到端" 用例\r\n- 缺失即 REJECT'
    assert c.rationale == "第一行\n第二行"
    raw = (
        '{"title":"修正定位策略","rationale":"原策略取第一条以 "ERROR/FAIL" 开头的行, 会误判",'
        '"content":"取最后一条 "FAIL:" 行，再看 "ERROR"。","review":{"problem":"定位错行",'
        '"changes":[{"title":"改为取末条","before":"","after":"取最后一条 "FAIL:" 行"}]}}'
    )
    c = parse_candidate(raw)
    assert c.content == '取最后一条 "FAIL:" 行，再看 "ERROR"。'
    assert c.rationale == '原策略取第一条以 "ERROR/FAIL" 开头的行, 会误判'
    assert c.review is not None
    assert c.review.changes[0].after == '取最后一条 "FAIL:" 行'
    for raw in ["", "no json", '{"title":"t","content":"  "}', '{"title":']:
        try:
            parse_candidate(raw)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected error for {raw!r}")


def test_static_check() -> None:
    base = "请根据 {{input}} 完成任务。" + "保持原有要求。" * 40
    static_check(base, base + "\n补充：必须写单元测试。")
    bad = {
        "empty": "  ",
        "unchanged": " " + base + " ",
        "oversized": base + "x" * improver.maxCandidateBytes,
        "stub": "请根据 {{input}} 完成任务。",
        "placeholder": base.replace("{{input}}", "输入") + "补充",
    }
    for name, candidate in bad.items():
        try:
            static_check(base, candidate)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{name}: expected rejection")


def test_build_evidence_and_prompt() -> None:
    run = make_run(
        "r-a",
        "failed",
        {"code": NodeRun(status="failed", error="节点错误", output="输出")},
    )
    run.input = "做一个登录页"
    finding = EvoFinding(
        asset_id="coder",
        title="开发角色失败",
        signals=[
            EvoSignal(run_id="r-a", node_id="code", kind=SignalNodeFailed, detail="编译失败")
        ],
    )
    ev = build_evidence(run, finding)
    assert ev.node_id == "code"
    assert ev.error == "编译失败"
    assert ev.output == "输出"
    assert ev.input == "做一个登录页"
    system, prompt = build_improver_prompt(
        locale.CHINESE,
        EvoAssetRule,
        "提交规范",
        "旧正文",
        finding,
        [ev],
        ["上次补充了自测清单"],
    )
    assert "规则正文" in system and '"content"' in system
    for want in ["旧正文", "开发角色失败", "上次补充了自测清单", "编译失败"]:
        assert want in prompt