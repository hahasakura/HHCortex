"""Workflow graph and definition validation helpers."""

from __future__ import annotations

from hhcortex import locale as _locale
from hhcortex.gofmt import go_quote

from .constants import BaselineAlignWorkflowID, ExecutionScopeRepositories, ExecutionScopeRun
from .metrics import (
    MetricCategoryBugfix,
    MetricCategoryOther,
    MetricCategoryRequirement,
    normalize_metric_category,
)
from .models import (
    AgentDefinition,
    IssueSOPBinding,
    Project,
    Run,
    ScheduleJob,
    SOPPlaybook,
    SyncConfig,  # noqa: F401  (re-exported type)
    WorkflowDefinition,
)
from .user import DomainError

DefaultIntegrateBranch = "agentflow/integration"
FreeCollaborationWorkflowID = "free-collaboration"

MaxScheduleDispatch = 10
ScheduleIssueStatusOptions: list[str] = ["backlog", "todo", "in_progress", "in_review", "blocked"]
DefaultScheduleIssueStatuses: list[str] = ["backlog", "todo"]
RequirementLaneOrder: list[str] = ["product", "frontend", "backend"]

SOPLaneProduct = "product"
SOPLaneFrontend = "frontend"
SOPLaneBackend = "backend"
SOPLaneDesign = "design"
SOPLaneRepair = "repair"
SOPLaneOther = "other"

DefaultWorkBranchPrefix = "feature/"
WorkBranchNamingPrefix = "prefix"
WorkBranchNamingAI = "ai"


# ---------------------------------------------------------------------------
# Workflow validation


def validate_workflow_dag(workflow: WorkflowDefinition) -> None:
    indegree: dict[str, int] = {}
    for node in workflow.nodes:
        if node.id == "":
            raise DomainError("node id is required")
        if node.id in indegree:
            raise DomainError(f"duplicate node {node.id}")
        indegree[node.id] = 0
    outgoing: dict[str, list[str]] = {}
    for edge in workflow.edges:
        if edge.source not in indegree or edge.target not in indegree:
            raise DomainError("edge references missing node")
        indegree[edge.target] += 1
        outgoing.setdefault(edge.source, []).append(edge.target)
    queue = [node_id for node_id, count in indegree.items() if count == 0]
    i = 0
    while i < len(queue):
        for target in outgoing.get(queue[i], []):
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
        i += 1
    if len(queue) != len(workflow.nodes):
        raise DomainError("workflow must be a DAG; use rejectTo for controlled rework")


def validate_workflow_reject_targets(workflow: WorkflowDefinition) -> None:
    names = {node.id: node.name for node in workflow.nodes}

    def label(node_id: str) -> str:
        return names.get(node_id) or node_id

    nxt: dict[str, list[str]] = {}
    for edge in workflow.edges:
        nxt.setdefault(edge.source, []).append(edge.target)

    def reaches(start: str, goal: str) -> bool:
        seen = {start}
        queue = [start]
        while queue:
            cur = queue.pop(0)
            for target in nxt.get(cur, []):
                if target == goal:
                    return True
                if target not in seen:
                    seen.add(target)
                    queue.append(target)
        return False

    for node in workflow.nodes:
        target = node.reject_to
        if target == "":
            continue
        if target not in names:
            raise DomainError(f"节点「{label(node.id)}」的失败打回目标 {target} 不存在")
        if target == node.id:
            raise DomainError(f"节点「{label(node.id)}」不能打回到自己")
        if not reaches(target, node.id):
            raise DomainError(f"节点「{label(node.id)}」只能打回到上游节点，「{label(target)}」不在它的上游")


def validate_workflow_runner_bindings(workflow: WorkflowDefinition) -> None:
    for node in workflow.nodes:
        if node.execution_runner_id.strip() == "":
            continue
        if workflow.generic or workflow.project_id.strip() == "":
            raise DomainError("请在项目 LOOP 中绑定执行机器")
        if node.type not in ("agent", "script", "command", "sop"):
            raise DomainError(f"步骤「{node.name}」不能绑定执行机器")


def validate_workflow_metric_stages(workflow: WorkflowDefinition) -> None:
    for node in workflow.nodes:
        if node.metric_stage in ("", "clarification", "development", "testing", "none"):
            continue
        raise DomainError(f"workflow node {go_quote(node.id)} has unsupported metricStage {go_quote(node.metric_stage)}")


def validate_workflow_preparation(workflow: WorkflowDefinition) -> None:
    for node in workflow.nodes:
        if node.run_on_workspace_rebuild and node.type not in ("script", "command"):
            raise DomainError(f"node {node.id}: only script nodes may run on workspace rebuild")


# ---------------------------------------------------------------------------
# Schedule job helpers


def normalize_integrate_branch(name: str) -> str:
    return name.strip()


def schedule_job_resolve_workflow(job: ScheduleJob, issue) -> str:
    if job.use_issue_workflow:
        workflow_id = (issue.workflow_id or "").strip()
        if workflow_id != "":
            return workflow_id
    return (job.workflow_id or "").strip()


def schedule_job_dispatches_sop(job: ScheduleJob) -> bool:
    return not job.skip_dispatch and (job.workflow_id or "").strip() != ""


def schedule_job_dispatch_limit(job: ScheduleJob) -> int:
    if job.max_dispatch < 1 or job.max_dispatch > MaxScheduleDispatch:
        return MaxScheduleDispatch
    return job.max_dispatch


def normalize_schedule_issue_statuses(values: list[str] | None) -> list[str]:
    want = {raw.strip().lower() for raw in (values or []) if raw.strip() != ""}
    return [status for status in ScheduleIssueStatusOptions if status in want]


def schedule_job_trigger_issue_statuses(job: ScheduleJob) -> list[str] | None:
    if job.skip_dispatch:
        return None
    out = normalize_schedule_issue_statuses(job.issue_statuses)
    if len(out) > 0:
        return out
    return list(ScheduleIssueStatusOptions)


def normalize_schedule_source(raw: str) -> str:
    value = raw.strip().lower()
    if value in ("", "all", "both"):
        return ""
    if value in ("github", "gongfeng", "tapd"):
        return value
    raise DomainError("来源只能是工蜂、TAPD，或两边都同步")


def schedule_job_matches_issue_source(job: ScheduleJob, source: str) -> bool:
    want = (job.source or "").strip().lower()
    if want in ("", "all", "both"):
        return True
    return (source or "").strip().lower() == want


def schedule_job_matches_issue_status(job: ScheduleJob, status: str) -> bool:
    status = (status or "").strip().lower()
    if status == "":
        status = "backlog"
    statuses = schedule_job_trigger_issue_statuses(job) or []
    return status in statuses


# ---------------------------------------------------------------------------
# Work branch naming


def valid_git_branch_name(branch: str) -> bool:
    if (
        branch == ""
        or branch == "HEAD"
        or branch.startswith("-")
        or branch.endswith(".")
        or ".." in branch
        or "@{" in branch
        or any(ch in branch for ch in "~^:?*[\\")
    ):
        return False
    for ch in branch:
        if ch <= " " or ord(ch) == 127:
            return False
    for component in branch.split("/"):
        if component == "" or component.startswith(".") or component.endswith(".lock"):
            return False
    return True


def valid_new_work_branch_name(branch: str) -> bool:
    return valid_git_branch_name(branch) and branch != "@" and not branch.startswith("refs/heads/")


def _safe_git_ref_segment(value: str) -> str:
    out_chars: list[str] = []
    for ch in value.lower():
        if ("a" <= ch <= "z") or ("0" <= ch <= "9") or ch in "-_":
            out_chars.append(ch)
        elif len(out_chars) > 0:
            out_chars.append("-")
        if len(out_chars) >= 64:
            break
    result = "".join(out_chars).strip("-.")
    if result == "":
        return "run"
    return result


def safe_git_ref_segment(value: str) -> str:
    return _safe_git_ref_segment(value)


def _tapd_story_id(issue) -> str:
    ext = getattr(issue, "external_ref", None)
    if ext is not None:
        external_id = (ext.external_id or "").strip()
        if external_id != "":
            return external_id
    return (issue.id or "").strip().removeprefix("tapd-")


def _gongfeng_issue_number(issue) -> int:
    ext = getattr(issue, "external_ref", None)
    if ext is not None and ext.external_iid > 0:
        return ext.external_iid
    return issue.number


def default_work_branch(issue, now) -> str:
    suffix = now.astimezone().strftime("%Y%m%d-%H%M")
    source = (issue.source or "").strip().lower()
    kind = (issue.kind or "").strip().lower()
    if source == "tapd" or (issue.id or "").strip().startswith("tapd-"):
        story_id = _tapd_story_id(issue)
        if story_id != "":
            return DefaultWorkBranchPrefix + "story-" + _safe_git_ref_segment(story_id) + "-" + suffix
    if source == "gongfeng" or kind == "issue":
        number = _gongfeng_issue_number(issue)
        if number > 0:
            return f"{DefaultWorkBranchPrefix}fix-issue-{number}-{suffix}"
    if (kind == "requirement" or source in ("", "local")) and issue.number > 0:
        return f"{DefaultWorkBranchPrefix}requirement-{issue.number}-{suffix}"
    if issue.number > 0:
        return f"{DefaultWorkBranchPrefix}fix-issue-{issue.number}-{suffix}"
    if issue.id != "":
        return DefaultWorkBranchPrefix + _safe_git_ref_segment(issue.id) + "-" + suffix
    return DefaultWorkBranchPrefix + "fix-" + suffix


def work_branch_naming_normalize(naming) -> object:
    from dataclasses import replace

    out = replace(naming)
    if out.mode == WorkBranchNamingPrefix:
        out.prefix = out.prefix.strip()
        out.executor_id = ""
        out.model = ""
        out.prompt = ""
        if not valid_new_work_branch_name(out.prefix + "work-branch"):
            raise DomainError("工作分支前缀不能生成合法的 Git 分支名")
        return out
    if out.mode == WorkBranchNamingAI:
        out.executor_id = out.executor_id.strip()
        out.model = out.model.strip()
        out.prompt = out.prompt.strip()
        out.prefix = ""
        if out.executor_id == "" or out.model == "" or out.model in ("default", "default-model"):
            raise DomainError("请在仓库设置中为 AI 分支命名选择 CLI 和具体模型")
        if out.model.startswith("-"):
            raise DomainError("模型 ID 不能以 - 开头")
        from .user import validate_cli_model_id

        validate_cli_model_id(out.model)
        if len(out.prompt) > 2000:
            raise DomainError("分支命名要求最多 2000 个字符")
        return out
    raise DomainError("工作分支命名方式必须是 prefix 或 ai")


# ---------------------------------------------------------------------------
# SOP lanes


def normalize_sop_lane(raw: str) -> str:
    value = (raw or "").strip().lower()
    if value in (SOPLaneProduct, "产品", "prd"):
        return SOPLaneProduct
    if value in (SOPLaneFrontend, "front", "前端"):
        return SOPLaneFrontend
    if value in (SOPLaneBackend, "back", "后端"):
        return SOPLaneBackend
    if value in (SOPLaneDesign, "设计", "uiux"):
        return SOPLaneDesign
    if value in (SOPLaneRepair, "fix", "issue", "bugfix", "修复", "缺陷"):
        return SOPLaneRepair
    return SOPLaneOther


def sop_lane_label(lane: str) -> str:
    normalized = normalize_sop_lane(lane)
    if normalized == SOPLaneProduct:
        return "产品"
    if normalized == SOPLaneFrontend:
        return "前端"
    if normalized == SOPLaneBackend:
        return "后端"
    if normalized == SOPLaneDesign:
        return "设计"
    if normalized == SOPLaneRepair:
        return "修复"
    return "其他"


def infer_sop_lane(workflow: WorkflowDefinition) -> str:
    if (workflow.sop_lane or "").strip() != "":
        return normalize_sop_lane(workflow.sop_lane)
    parts = [workflow.id, workflow.name, *(workflow.tags or [])]
    hay = " ".join(parts).lower()
    if (
        "generic-product" in hay
        or "产品交付" in hay
        or ("product" in hay and ("delivery" in hay or "prd" in hay))
    ):
        return SOPLaneProduct
    if "generic-frontend" in hay or "前端交付" in hay or ("frontend" in hay and "delivery" in hay):
        return SOPLaneFrontend
    if "generic-design" in hay or "设计交付" in hay or ("设计" in hay and "需求开发" not in hay):
        return SOPLaneDesign
    if (
        "generic-backend" in hay
        or "后端交付" in hay
        or "requirement-development" in hay
        or "hhcortex" in hay
        or "需求开发" in hay
    ):
        return SOPLaneBackend
    if "issue-fix" in hay or "缺陷修复" in hay or ("修复" in hay and "交付" not in hay):
        return SOPLaneRepair
    return SOPLaneOther


def is_requirement_work_item(issue) -> bool:
    kind = (issue.kind or "").strip().lower()
    source = (issue.source or "").strip().lower()
    if source == "gongfeng" or kind == "issue":
        return False
    return kind == "requirement" or source in ("tapd", "local", "")


# ---------------------------------------------------------------------------
# SOP bindings and playbooks


def normalize_sop_bindings(items: list[IssueSOPBinding] | None) -> list[IssueSOPBinding]:
    from dataclasses import replace

    seen: set[str] = set()
    staged: list[tuple[int, IssueSOPBinding]] = []
    for idx, raw in enumerate(items or []):
        wf = (raw.workflow_id or "").strip()
        if wf == "" or wf in seen:
            continue
        seen.add(wf)
        binding = replace(raw)
        binding.workflow_id = wf
        binding.id = (binding.id or "").strip()
        if binding.id == "":
            binding.id = "sop-" + wf
        binding.handoff = compact_strings(binding.handoff)
        binding.depends_on = compact_strings(binding.depends_on)
        if binding.order <= 0:
            binding.order = (idx + 1) * 10
        staged.append((idx, binding))
    staged.sort(key=lambda pair: (pair[1].order, pair[0]))
    ids: set[str] = set()
    out: list[IssueSOPBinding] = []
    for pos, (_, binding) in enumerate(staged):
        binding.order = pos + 1
        ids.add(binding.id)
        out.append(binding)
    for binding in out:
        binding.depends_on = [dep for dep in binding.depends_on if dep in ids and dep != binding.id]
    return out


def compact_strings(items: list[str] | None) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in items or []:
        value = (raw or "").strip()
        if value == "" or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def bindings_from_workflow(workflow_id: str, assignee_user_id: int) -> list[IssueSOPBinding]:
    wf = (workflow_id or "").strip()
    if wf == "":
        return []
    return [
        IssueSOPBinding(
            id="sop-default",
            workflow_id=wf,
            order=1,
            assignee_user_id=assignee_user_id,
        )
    ]


def issue_effective_sop_bindings(issue) -> list[IssueSOPBinding]:
    if issue.sop_bindings is not None:
        return normalize_sop_bindings(issue.sop_bindings)
    return bindings_from_workflow(issue.workflow_id, issue.assignee_user_id)


def normalize_sop_playbooks(items: list[SOPPlaybook] | None) -> list[SOPPlaybook]:
    from dataclasses import replace

    seen: set[str] = set()
    out: list[SOPPlaybook] = []
    for idx, raw in enumerate(items or []):
        book = replace(raw)
        book.name = (book.name or "").strip()
        book.id = (book.id or "").strip()
        if book.id == "":
            book.id = "pb-" + book.name
            if book.id == "pb-":
                book.id = f"pb-{idx + 1}"
        if book.id in seen:
            continue
        seen.add(book.id)
        if book.name == "":
            book.name = "未命名套餐"
        book.bindings = normalize_sop_bindings(book.bindings)
        out.append(book)
    has_default = any(book.default for book in out)
    if not has_default and out:
        out[0].default = True
    if has_default:
        found = False
        for book in out:
            if book.default and not found:
                found = True
                continue
            book.default = False
    return out


def project_playbooks(project: Project) -> list[SOPPlaybook]:
    if project.sop_playbooks:
        return normalize_sop_playbooks(project.sop_playbooks)
    bindings = normalize_sop_bindings(project.sop_bindings)
    if not bindings:
        bindings = bindings_from_workflow(project.workflow_id, 0)
    if not bindings:
        return []
    return [SOPPlaybook(id="default", name="默认流程", default=True, bindings=bindings)]


def project_playbook(project: Project, playbook_id: str) -> tuple[SOPPlaybook, bool]:
    playbook_id = (playbook_id or "").strip()
    for book in project_playbooks(project):
        if book.id == playbook_id:
            return book, True
    return SOPPlaybook(), False


def project_default_playbook(project: Project) -> tuple[SOPPlaybook, bool]:
    books = project_playbooks(project)
    for book in books:
        if book.default:
            return book, True
    if books:
        return books[0], True
    return SOPPlaybook(), False


def project_effective_sop_bindings(project: Project) -> list[IssueSOPBinding]:
    book, ok = project_default_playbook(project)
    if ok:
        return list(book.bindings)
    return []


def resolve_sop_bindings(issue, project: Project) -> list[IssueSOPBinding]:
    if issue.sop_bindings is not None:
        return normalize_sop_bindings(issue.sop_bindings)
    return issue_effective_sop_bindings(issue)


def _binding_for_workflow(bindings: list[IssueSOPBinding], workflow_id: str) -> tuple[IssueSOPBinding, bool]:
    workflow_id = (workflow_id or "").strip()
    if workflow_id == "":
        return IssueSOPBinding(), False
    for binding in bindings:
        if binding.workflow_id == workflow_id:
            return binding, True
    return IssueSOPBinding(), False


def issue_sop_binding_for_workflow(issue, workflow_id: str) -> tuple[IssueSOPBinding, bool]:
    return _binding_for_workflow(normalize_sop_bindings(issue.sop_bindings), workflow_id)


def resolve_sop_binding(issue, project: Project, workflow_id: str) -> tuple[IssueSOPBinding, bool]:
    return _binding_for_workflow(resolve_sop_bindings(issue, project), workflow_id)


# ---------------------------------------------------------------------------
# Verification gates


def _command_has_content(gate) -> bool:
    return any((command or "").strip() != "" for command in gate.commands)


def _gate_mode(gate) -> str:
    mode = (gate.mode or "").strip().lower()
    if mode == "" and _command_has_content(gate):
        return "command"
    return mode


def command_needs_repository(command: str) -> bool:
    cmd = (command or "").strip()
    if cmd.startswith("set -e"):
        cmd = cmd[len("set -e") :].strip()
    if cmd == "":
        return False
    return "git " in cmd or "git\t" in cmd or ".git/" in cmd or "$(git" in cmd


def rewrite_repository_workspace_refs(command: str) -> str:
    out = command
    if (
        ".agentflow/" in out
        and "$AGENTFLOW_WORKSPACE/.agentflow/" not in out
        and "${AGENTFLOW_WORKSPACE}/.agentflow/" not in out
    ):
        out = out.replace(".agentflow/", "$AGENTFLOW_WORKSPACE/.agentflow/")
    if "git " in out or "git\t" in out:
        for name in ("change-report.md", "fix-report.md", "e2e-cases.md"):
            if ":!" + name in out or ":(exclude)" + name in out:
                continue
            prefixed = "$AGENTFLOW_WORKSPACE/" + name
            if prefixed not in out:
                out = out.replace(name, prefixed)
    return out


def _unique_gate_id(base: str, used: set[str]) -> str:
    gate_id = (base or "").strip()
    if gate_id == "":
        gate_id = "gate-git"
    if gate_id not in used:
        return gate_id
    n = 2
    while True:
        candidate = f"{gate_id}-{n}"
        if candidate not in used:
            return candidate
        n += 1


def validate_verification_gate(gate) -> None:
    mode = _gate_mode(gate)
    if mode not in ("", "command", "manual", "mr"):
        raise DomainError(f"verification gate {gate.id} has invalid mode {go_quote(gate.mode)}")
    scope = (gate.execution_scope or "").strip()
    if scope not in ("", ExecutionScopeRun, ExecutionScopeRepositories):
        raise DomainError(f"verification gate {gate.id} has invalid executionScope {go_quote(gate.execution_scope)}")
    if mode == "mr" and _command_has_content(gate):
        raise DomainError(f"verification gate {gate.id}: mode {go_quote('mr')} takes no commands")
    if mode == "manual" or not _command_has_content(gate):
        return
    if scope == "":
        gate_id = (gate.id or "").strip() or (gate.name or "").strip() or "unnamed"
        raise DomainError(
            f"verification gate {gate_id} requires executionScope {go_quote(ExecutionScopeRun)} "
            f"or {go_quote(ExecutionScopeRepositories)}"
        )


def validate_verification_gates(gates: list) -> None:
    for gate in gates:
        validate_verification_gate(gate)


def _partition_gate_commands(commands: list[str]) -> tuple[list[str], list[str]]:
    run_cmds: list[str] = []
    repo_cmds: list[str] = []
    for command in commands or []:
        if (command or "").strip() == "":
            continue
        if command_needs_repository(command):
            repo_cmds.append(rewrite_repository_workspace_refs(command))
        else:
            run_cmds.append(command)
    return run_cmds, repo_cmds


def _repository_git_gate(gate, repo_cmds: list[str], used: set[str]):
    from dataclasses import replace

    repo_gate = replace(gate)
    base_id = (gate.id or "").strip() or "gate"
    repo_gate.id = _unique_gate_id(base_id + "-git", used)
    used.add(repo_gate.id)
    name = (gate.name or "").strip()
    repo_gate.name = name + " · Git 检查" if name != "" else "Git 检查"
    repo_gate.commands = list(repo_cmds)
    repo_gate.execution_scope = ExecutionScopeRepositories
    return repo_gate


def split_verification_gates(gates: list) -> list:
    from dataclasses import replace

    used: set[str] = set()
    for gate in gates:
        gate_id = (gate.id or "").strip()
        if gate_id != "":
            used.add(gate_id)
    out = []
    for gate in gates:
        if (gate.execution_scope or "").strip() != "":
            out.append(gate)
            continue
        run_cmds, repo_cmds = _partition_gate_commands(gate.commands)
        if not run_cmds and not repo_cmds:
            out.append(gate)
            continue
        if not repo_cmds:
            copy = replace(gate)
            copy.commands = run_cmds
            copy.execution_scope = ExecutionScopeRun
            out.append(copy)
            continue
        if not run_cmds:
            copy = replace(gate)
            copy.commands = repo_cmds
            copy.execution_scope = ExecutionScopeRepositories
            out.append(copy)
            continue
        run_gate = replace(gate)
        run_gate.commands = run_cmds
        run_gate.execution_scope = ExecutionScopeRun
        repo_gate = _repository_git_gate(gate, repo_cmds, used)
        out.append(run_gate)
        out.append(repo_gate)
    return out


# ---------------------------------------------------------------------------
# Catalog localization


def localized_template(workflow: WorkflowDefinition, lang: str) -> WorkflowDefinition:
    from dataclasses import replace

    if lang != _locale.ENGLISH or (not workflow.generic and workflow.id != BaselineAlignWorkflowID):
        return workflow
    out = replace(workflow)
    out.name = _locale.translate(lang, out.name)
    out.description = _locale.translate(lang, out.description)
    nodes = []
    for node in workflow.nodes:
        copy = replace(node)
        copy.name = _locale.translate(lang, copy.name)
        copy.task_prompt = _locale.translate(lang, copy.task_prompt)
        copy.node_prompt = _locale.translate(lang, copy.node_prompt)
        if workflow.id == BaselineAlignWorkflowID:
            copy.script = _locale.translate(lang, copy.script)
        nodes.append(copy)
    out.nodes = nodes
    return out


def localized_template_role(role: AgentDefinition, lang: str) -> AgentDefinition:
    from dataclasses import replace

    if lang != _locale.ENGLISH:
        return role
    out = replace(role)
    out.name = _locale.translate(lang, out.name)
    out.description = _locale.translate(lang, out.description)
    out.prompt = _locale.translate(lang, out.prompt)
    gates = []
    for gate in role.verification:
        copy = replace(gate)
        copy.name = _locale.translate(lang, copy.name)
        copy.commands = [_locale.translate(lang, command) for command in gate.commands]
        gates.append(copy)
    out.verification = gates
    return out


# ---------------------------------------------------------------------------
# Approval wait reason


def approval_wait_reason(run: Run, node_id: str) -> str:
    wf = run.workflow_snapshot
    index = -1
    for i, node in enumerate(wf.nodes):
        if node.id == node_id:
            index = i
            break
    if index < 0:
        return ""
    node = wf.nodes[index]
    upstream, downstream = _approval_neighbors(run, index)
    parts: list[str] = [_approval_sop_label(wf.name) + "在这一步设置了人工门禁"]
    if upstream:
        parts.append("：" + "、".join(upstream) + "已完成，需要有权限的成员检查结果后确认")
    else:
        parts.append("，需要有权限的成员确认")
    if downstream:
        parts.append("，确认后继续" + "、".join(downstream))
    else:
        parts.append("，确认后运行结束")
    if node.reject_to != "":
        parts.append("；不通过可打回到" + _approval_node_label(wf, node.reject_to) + "重做")
    parts.append("。")
    text = "".join(parts)
    instructions = (node.task_prompt or "").strip()
    if instructions != "":
        text += "确认要求：" + instructions
    return text


def _approval_neighbors(run: Run, index: int) -> tuple[list[str], list[str]]:
    wf = run.workflow_snapshot

    def completed(node_id: str) -> bool:
        node = (run.nodes or {}).get(node_id)
        return node is not None and node.status == "succeeded"

    node_id = wf.nodes[index].id
    upstream: list[str] = []
    downstream: list[str] = []
    for edge in wf.edges:
        if edge.target == node_id and edge.source != "" and completed(edge.source):
            upstream.append(_approval_node_label(wf, edge.source))
        if edge.source == node_id and edge.target != "":
            downstream.append(_approval_node_label(wf, edge.target))
    if len(wf.edges) == 0:
        if index > 0 and completed(wf.nodes[index - 1].id):
            upstream = [_approval_node_label(wf, wf.nodes[index - 1].id)]
        if index + 1 < len(wf.nodes):
            downstream = [_approval_node_label(wf, wf.nodes[index + 1].id)]
    return upstream, downstream


def _approval_node_label(wf: WorkflowDefinition, node_id: str) -> str:
    for node in wf.nodes:
        if node.id == node_id:
            if (node.name or "").strip() != "":
                return "「" + node.name + "」"
            break
    return "「" + node_id + "」"


def _approval_sop_label(name: str) -> str:
    name = (name or "").strip()
    if name != "":
        return "LOOP「" + name + "」"
    return "该 LOOP"


__all__ = [
    "DefaultIntegrateBranch",
    "DefaultScheduleIssueStatuses",
    "DefaultWorkBranchPrefix",
    "FreeCollaborationWorkflowID",
    "MaxScheduleDispatch",
    "MetricCategoryBugfix",
    "MetricCategoryOther",
    "MetricCategoryRequirement",
    "RequirementLaneOrder",
    "SOPLaneBackend",
    "SOPLaneDesign",
    "SOPLaneFrontend",
    "SOPLaneOther",
    "SOPLaneProduct",
    "SOPLaneRepair",
    "ScheduleIssueStatusOptions",
    "WorkBranchNamingAI",
    "WorkBranchNamingPrefix",
    "approval_wait_reason",
    "bindings_from_workflow",
    "command_needs_repository",
    "compact_strings",
    "default_work_branch",
    "infer_sop_lane",
    "is_requirement_work_item",
    "issue_effective_sop_bindings",
    "issue_sop_binding_for_workflow",
    "localized_template",
    "localized_template_role",
    "normalize_integrate_branch",
    "normalize_metric_category",
    "normalize_schedule_issue_statuses",
    "normalize_schedule_source",
    "normalize_sop_bindings",
    "normalize_sop_lane",
    "normalize_sop_playbooks",
    "project_default_playbook",
    "project_effective_sop_bindings",
    "project_playbook",
    "project_playbooks",
    "resolve_sop_binding",
    "resolve_sop_bindings",
    "rewrite_repository_workspace_refs",
    "safe_git_ref_segment",
    "schedule_job_dispatch_limit",
    "schedule_job_dispatches_sop",
    "schedule_job_matches_issue_source",
    "schedule_job_matches_issue_status",
    "schedule_job_resolve_workflow",
    "schedule_job_trigger_issue_statuses",
    "sop_lane_label",
    "split_verification_gates",
    "valid_git_branch_name",
    "valid_new_work_branch_name",
    "validate_verification_gate",
    "validate_verification_gates",
    "validate_workflow_dag",
    "validate_workflow_metric_stages",
    "validate_workflow_preparation",
    "validate_workflow_reject_targets",
    "validate_workflow_runner_bindings",
    "work_branch_naming_normalize",
]