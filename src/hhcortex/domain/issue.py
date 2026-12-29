"""Issue model helpers and prerequisite relations."""

from __future__ import annotations

import datetime as dt

from hhcortex import locale

from .models import (
    Issue,
    IssueOperation,
    IssuePrerequisite,
)
from .user import DomainError
from .workflow import compact_strings

IssueSOPNone = "none"
IssueSOPUse = "sop"

IssueIdentityMarker = "需求身份（平台权威，禁止忽略）"
IssueEnglishIdentityMarker = "Requirement identity"

ClarificationInProgress = "in_progress"
ClarificationReady = "ready"
ClarificationNeedsUser = "needs_user"
ClarificationAnalyzing = "analyzing"
ClarificationKickoff = "请先检查这张工作项的描述和相关代码，告诉我还缺哪些关键信息。"

MaxIssueDependencies = 50

IssuePrerequisiteDependency = "dependency"
IssuePrerequisiteChild = "child"

_MAX_OPERATIONS = 200


def issue_completed(issue: Issue) -> bool:
    return issue.status.strip().lower() in ("done", "closed", "completed")


def issue_requirement_tapd_id(issue: Issue) -> str:
    ref = issue.external_ref
    if ref is not None and (issue.source.strip().lower() == "tapd" or ref.source.strip().lower() == "tapd"):
        ext_id = ref.external_id.strip()
        if ext_id != "":
            return ext_id
    if ref is not None or issue.source.strip().lower() == "gongfeng":
        return ""
    return issue.tapd_id.strip()


def append_issue_operation(issue: Issue, op: IssueOperation) -> None:
    op.action = (op.action or "").strip()
    if op.action == "":
        return
    if op.at is None:
        op.at = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    issue.operations = [*issue.operations, op]
    if len(issue.operations) > _MAX_OPERATIONS:
        issue.operations = issue.operations[-_MAX_OPERATIONS:]


def issue_effective_repository_ids(issue: Issue) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in [*issue.repository_ids, issue.repository_id]:
        value = (raw or "").strip()
        if value == "" or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def issue_work_branch_for_repository(issue: Issue, repository_id: str) -> str:
    if issue.repository_branches is not None:
        return (issue.repository_branches.get(repository_id) or "").strip()
    ids = issue_effective_repository_ids(issue)
    if len(ids) == 0 or (len(ids) == 1 and ids[0] == repository_id):
        return (issue.base_branch or "").strip()
    return ""


def issue_gongfeng_closed(issue: Issue) -> bool:
    if issue.source.strip().lower() != "gongfeng":
        return False
    ref = issue.external_ref
    if ref is None:
        return False
    return ref.external_state.strip().lower() == "closed"


def issue_manually_closed(issue: Issue) -> bool:
    return issue.status.strip().lower() == "closed" and issue.close_source.strip().lower() != "external"


def issue_tracker_closed(issue: Issue) -> bool:
    ref = issue.external_ref
    if ref is None or issue.source not in ("gongfeng", "tapd", "github"):
        return False
    state = ref.external_state.strip().lower()
    return state in ("closed", "已关闭")


def issue_delivery_locked(issue: Issue) -> bool:
    return issue.delivery_state.strip().lower() == "merged"


def issue_delivery_locked_label(issue: Issue) -> str:
    if issue_manually_closed(issue):
        return "关闭"
    state = issue.delivery_mr_state.strip().lower()
    if issue.delivery_mrurl.strip() == "":
        if state == "closed":
            return "已关闭"
        return "交付闭环"
    if state == "merged":
        return "MR 已合入"
    if state == "integrated":
        return "已合入基线"
    if state == "closed":
        return "MR 已关闭"
    return "交付闭环"


def issue_identity_block(issue: Issue) -> str:
    return issue_identity_block_for(issue, locale.CHINESE)


def issue_identity_block_for(issue: Issue, lang: str) -> str:
    ident = (issue.id or "").strip()
    if ident == "":
        return ""
    source = (issue.source or "").strip().lower()
    if source == "":
        source = "local"
    parts: list[str] = []
    parts.append(locale.text(lang, IssueIdentityMarker, IssueEnglishIdentityMarker))
    parts.append(locale.text(lang, "：\n", ":\n"))
    parts.append(locale.text(lang, "- 平台工作项：", "- Platform work item: "))
    parts.append(ident)
    parts.append(locale.text(lang, "\n- 来源：", "\n- Source: "))
    if source == "tapd":
        parts.append("TAPD")
    elif source == "gongfeng":
        parts.append(locale.text(lang, "工蜂", "Gongfeng"))
    else:
        parts.append(locale.text(lang, "本地", "Local"))
    parts.append("\n")
    ref = issue.external_ref
    if ref is None:
        tapd_id = issue_requirement_tapd_id(issue)
        if tapd_id != "":
            parts.append(locale.text(lang, "- 统计关联 TAPD ID：", "- TAPD ID for reporting: "))
            parts.append(tapd_id)
            parts.append(
                locale.text(
                    lang,
                    "（仅用于指标归集，不代表 TAPD 同步关系）\n",
                    " (reporting only; no TAPD sync)\n",
                )
            )
        else:
            parts.append(locale.text(lang, "- 外部 ID：无\n", "- External ID: None\n"))
        return "".join(parts)
    kind = (ref.external_type or "").strip()
    if kind != "":
        parts.append(locale.text(lang, "- 类型：", "- Type: "))
        parts.append(kind)
        parts.append("\n")
    ext_id = (ref.external_id or "").strip()
    if ext_id != "":
        parts.append(locale.text(lang, "- 外部 ID：", "- External ID: "))
        parts.append(ext_id)
        parts.append("\n")
    if ref.external_iid != 0:
        parts.append(locale.text(lang, "- 外部编号：", "- External number: "))
        parts.append(str(ref.external_iid))
        parts.append("\n")
    url = (ref.external_url or "").strip()
    if url != "":
        parts.append(locale.text(lang, "- 链接：", "- URL: "))
        parts.append(url)
        parts.append("\n")
    return "".join(parts)


def issue_has_identity_block(text: str) -> bool:
    return IssueIdentityMarker in text or (IssueEnglishIdentityMarker + ":") in text


def issue_without_sop(issue: Issue) -> bool:
    return issue.sop_mode.strip().lower() == IssueSOPNone


def issue_execution_blocked_reason(issue: Issue) -> str:
    if issue_manually_closed(issue):
        return "工作项已关闭，请先重新打开后再触发 LOOP"
    if issue_tracker_closed(issue) or (issue.status == "closed" and issue.close_source == "external"):
        return "外部工作项已关闭，请先在外部系统重新打开"
    if issue_delivery_locked(issue):
        label = issue_delivery_locked_label(issue)
        if label == "已关闭":
            return "工作项已关闭，请先重新打开后再触发 LOOP"
        if label == "MR 已合入":
            return "关联 MR 已合入，请先重新打开工作项再触发 LOOP"
        if label == "已合入基线":
            return "已合入基线，请先重新打开工作项再触发 LOOP"
        if label == "MR 已关闭":
            return "关联 MR 已关闭，请先重新打开工作项再触发 LOOP"
        return "工作项已交付闭环，请先重新打开后再触发 LOOP"
    return ""


def should_resume_clarification(issue: Issue) -> bool:
    return (issue.id or "").strip() != "" and issue.clarification.status == ClarificationAnalyzing


# ---------------------------------------------------------------------------
# Issue relations


def normalize_issue_relations(issue: Issue) -> None:
    issue.parent_id = (issue.parent_id or "").strip()
    issue.depends_on = compact_strings(issue.depends_on)


def issue_prerequisite_of(issue: Issue, relation: str) -> IssuePrerequisite:
    return IssuePrerequisite(
        id=issue.id,
        number=issue.number,
        title=issue.title,
        status=issue.status,
        relation=relation,
    )


def unmet_issue_prerequisites(issue: Issue, project_issues: list[Issue]) -> list[IssuePrerequisite]:
    by_id: dict[str, Issue] = {}
    for other in project_issues:
        if other.project_id == issue.project_id:
            by_id[other.id] = other
    out: list[IssuePrerequisite] = []
    for raw in issue.depends_on:
        dep = by_id.get((raw or "").strip())
        if dep is None or dep.id == issue.id or issue_completed(dep):
            continue
        out.append(issue_prerequisite_of(dep, IssuePrerequisiteDependency))
    children: list[IssuePrerequisite] = []
    for child in by_id.values():
        if (
            child.id == issue.id
            or (child.parent_id or "").strip() != issue.id
            or issue_completed(child)
            or child.status == "cancelled"
        ):
            continue
        children.append(issue_prerequisite_of(child, IssuePrerequisiteChild))
    children.sort(key=lambda p: p.number)
    return [*out, *children]


def _short_issue_title(title: str) -> str:
    trimmed = (title or "").strip()
    if len(trimmed) > 40:
        return trimmed[:40] + "…"
    return trimmed


def _issue_status_text(status: str, lang: str) -> str:
    if status == "backlog":
        return locale.text(lang, "待规划", "Backlog")
    if status == "todo":
        return locale.text(lang, "待处理", "Todo")
    if status == "in_progress":
        return locale.text(lang, "进行中", "In progress")
    if status == "in_review":
        return locale.text(lang, "评审中", "In review")
    if status == "blocked":
        return locale.text(lang, "已阻塞", "Blocked")
    if status == "cancelled":
        return locale.text(lang, "已取消", "Cancelled")
    if status == "":
        return locale.text(lang, "未开始", "Not started")
    return status


def issue_prerequisites_blocked_reason(unmet: list[IssuePrerequisite], lang: str) -> str:
    deps: list[str] = []
    children: list[str] = []
    for p in unmet:
        status_text = _issue_status_text(p.status, lang)
        label = f"#{p.number} {_short_issue_title(p.title)}{locale.text(lang, '（' + status_text + '）', ' (' + status_text + ')')}"
        if p.relation == IssuePrerequisiteChild:
            children.append(label)
        else:
            deps.append(label)
    sep = locale.text(lang, "、", ", ")
    parts: list[str] = []
    if deps:
        parts.append(locale.text(lang, "前置需求未完成：", "Prerequisites not completed: ") + sep.join(deps))
    if children:
        parts.append(locale.text(lang, "子需求未完成：", "Child requirements not completed: ") + sep.join(children))
    return locale.text(lang, "；", "; ").join(parts)


def _issue_wait_cycle(start: str, by_id: dict[str, Issue]) -> list[str]:
    if start == "":
        return []
    children: dict[str, list[str]] = {}
    for ident, issue in by_id.items():
        parent = (issue.parent_id or "").strip()
        if parent != "":
            children.setdefault(parent, []).append(ident)
    for ids in children.values():
        ids.sort()

    def waits(ident: str) -> list[str]:
        current = by_id.get(ident)
        deps = list(current.depends_on) if current is not None else []
        return [*deps, *children.get(ident, [])]

    visited: set[str] = set()
    path: list[str] = []

    def walk(ident: str) -> bool:
        for nxt in waits(ident):
            if nxt not in by_id:
                continue
            if nxt == start:
                path.append(nxt)
                return True
            if nxt in visited:
                continue
            visited.add(nxt)
            path.append(nxt)
            if walk(nxt):
                return True
            path.pop()
        return False

    path.append(start)
    if walk(start):
        return path
    return []


def validate_issue_relations(issue: Issue, project_issues: list[Issue], lang: str) -> None:
    by_id: dict[str, Issue] = {}
    for other in project_issues:
        if other.project_id == issue.project_id:
            by_id[other.id] = other
    if issue.id != "":
        stored = by_id.get(issue.id)
        if stored is not None and issue.number == 0:
            issue.number = stored.number
        by_id[issue.id] = issue
    if len(issue.depends_on) > MaxIssueDependencies:
        raise DomainError(
            locale.text(
                lang,
                f"前置需求最多 {MaxIssueDependencies} 条",
                f"A requirement can list at most {MaxIssueDependencies} prerequisites",
            )
        )
    if issue.parent_id != "":
        if issue.parent_id == issue.id:
            raise DomainError(locale.text(lang, "父需求不能是它自己", "A requirement cannot be its own parent"))
        if issue.parent_id not in by_id:
            raise DomainError(
                locale.text(
                    lang,
                    "父需求不存在或不属于当前项目：" + issue.parent_id,
                    "The parent requirement does not exist in this project: " + issue.parent_id,
                )
            )
        seen: set[str] = set()
        current = issue.parent_id
        while current != "":
            if current == issue.id:
                raise DomainError(
                    locale.text(
                        lang,
                        "不能把需求挂到它自己的子需求下面",
                        "A requirement cannot be placed under one of its own children",
                    )
                )
            if current in seen:
                break
            seen.add(current)
            current = (by_id[current].parent_id or "").strip()
    for ident in issue.depends_on:
        if ident == issue.id:
            raise DomainError(locale.text(lang, "需求不能依赖它自己", "A requirement cannot depend on itself"))
        if ident not in by_id:
            raise DomainError(
                locale.text(
                    lang,
                    "前置需求不存在或不属于当前项目：" + ident,
                    "The prerequisite does not exist in this project: " + ident,
                )
            )
    cycle = _issue_wait_cycle(issue.id, by_id)
    if cycle:
        labels = [f"#{by_id[ident].number}" for ident in cycle]
        raise DomainError(
            locale.text(lang, "依赖会形成循环等待：", "The dependencies would wait on each other: ") + " → ".join(labels)
        )