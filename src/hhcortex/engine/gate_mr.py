"""Mode=mr gate checks for delivered work branches."""

from __future__ import annotations

import inspect
import re
from dataclasses import dataclass

from hhcortex.domain._util import go_quote
from hhcortex.domain.models import BranchMRQuery, DeliveryMR
from hhcortex.domain.run import run_repository_contexts


class MRUnverifiableError(Exception):
    """MR cannot be verified on the hosting platform."""


ERR_MR_UNVERIFIABLE = "MR cannot be verified on the hosting platform"

MR_PENDING_COMMAND = (
    'refs="$(git ls-remote origin "refs/heads/$AGENTFLOW_WORK_BRANCH")" || exit 2\n'
    'tip="$(printf \'%s\\n\' "$refs" | cut -f1)"\n'
    'if [ -z "$tip" ]; then echo "- 0"; exit 0; fi\n'
    'git cat-file -e "$tip^{commit}" 2>/dev/null || git fetch -q origin "refs/heads/$AGENTFLOW_WORK_BRANCH" || exit 2\n'
    'printf \'%s %s\\n\' "$tip" "$(git rev-list --count "$tip" --not "refs/remotes/origin/$AGENTFLOW_BASE_BRANCH")"'
)


@dataclass
class PushedWork:
    tip: str = ""
    ahead: int = 0


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


def _callback(engine, snake_name: str, go_name: str):
    callback = getattr(engine, snake_name, None)
    if callback is None:
        callback = getattr(engine, go_name, None)
    return callback


def writable_work_branch(repository) -> str:
    if repository.read_only:
        return ""
    return (repository.work_branch or "").strip()


def repository_base_branch(repository) -> str:
    branch = (repository.base_branch or "").strip()
    if branch:
        return branch
    branch = (repository.default_branch or "").strip()
    if branch:
        return branch
    return "master"


def delivery_mr_state(mr: DeliveryMR) -> str:
    state = (mr.gongfeng_state or "").strip()
    if not state:
        state = (mr.state or "").strip()
    if state == "reopened":
        return "opened"
    return state


def mr_coverage_problem(mrs: list[DeliveryMR], tip: str) -> str:
    stale: list[str] = []
    merged: list[str] = []
    closed = 0
    for mr in mrs or []:
        head = (mr.head_sha or "").strip()
        state = delivery_mr_state(mr)
        if state == "opened":
            if head == "" or head == tip:
                return ""
            stale.append(f"{mr.url} 的源提交是 {head}")
        elif state == "merged":
            if head == tip:
                return ""
            merged.append(mr.url)
        else:
            closed += 1
    if stale:
        return f"的 MR 还没有包含远端工作分支的 {tip}：{'，'.join(stale)}"
    if merged:
        return f"只有已合并的 MR {'，'.join(merged)}，不包含本轮推送的 {tip}，需要创建新的 MR"
    if closed > 0:
        return "的 MR 已关闭，需要重新打开或创建新的 MR"
    return "在托管平台上没有 MR/PR，需要创建"


_ATOI_RE = re.compile(r"^[+-]?[0-9]+$")


def parse_mr_pending(output: str) -> PushedWork:
    lines = (output or "").strip().split("\n")
    last = lines[-1].strip()
    fields = last.split()
    if len(fields) != 2 or not _ATOI_RE.match(fields[1]):
        raise ValueError(f"unexpected output {go_quote(last)}")
    return PushedWork(tip=fields[0], ahead=int(fields[1]))


class GateMrMixin:
    async def verify_run_mrs(self, run, git_token: str, pending) -> None:
        problems: list[str] = []
        unverifiable = False
        for rc in run_repository_contexts(run):
            work = writable_work_branch(rc)
            if work == "":
                continue
            label = (rc.name or "").strip()
            if label == "":
                label = rc.repository_id
            base = repository_base_branch(rc)
            try:
                result = pending(rc)
                result = await _maybe_await(result)
                if isinstance(result, tuple) and len(result) == 2:
                    pushed, error = result
                    if error is not None:
                        raise error if isinstance(error, BaseException) else RuntimeError(str(error))
                    pushed = pushed if isinstance(pushed, PushedWork) else PushedWork(*pushed)
                else:
                    pushed = result
            except Exception as exc:
                problems.append(f"{label}：无法读取远端工作分支 {work}：{exc}")
                continue
            if pushed is None:
                problems.append(f"{label}：无法读取远端工作分支 {work}：error")
                continue
            if pushed.ahead == 0:
                continue
            project = (rc.gongfeng_project_id or "").strip()
            find = _callback(self, "find_branch_mrs_into", "FindBranchMRsInto")
            if find is None or project == "":
                problems.append(f"{label}：托管平台不支持自动核验 MR，请人工确认已创建 {work} → {base} 的 MR")
                unverifiable = True
                continue
            query = BranchMRQuery(
                project_id=run.execution_context.project_id,
                remote_project=project,
                source_branch=work,
                target_branch=base,
                git_token=git_token,
                responsible_user_id=run.execution_context.responsible_user_id,
            )
            try:
                mrs = await _maybe_await(find(query))
                if isinstance(mrs, tuple) and len(mrs) == 2:
                    mrs, error = mrs
                    if error is not None:
                        raise error if isinstance(error, BaseException) else RuntimeError(str(error))
            except Exception as exc:
                problems.append(f"{label}：查询 {work} → {base} 的 MR 失败：{exc}")
                unverifiable = True
                continue
            problem = mr_coverage_problem(mrs or [], pushed.tip)
            if problem:
                problems.append(f"{label}：{work} → {base} {problem}")
        if not problems:
            return
        joined = "；".join(problems)
        if unverifiable:
            raise MRUnverifiableError(f"{ERR_MR_UNVERIFIABLE}：{joined}")
        raise ValueError(joined)


__all__ = [
    "ERR_MR_UNVERIFIABLE",
    "MR_PENDING_COMMAND",
    "GateMrMixin",
    "MRUnverifiableError",
    "PushedWork",
    "delivery_mr_state",
    "mr_coverage_problem",
    "parse_mr_pending",
    "repository_base_branch",
    "writable_work_branch",
]