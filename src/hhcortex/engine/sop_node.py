"""Child LOOP (SOP) node execution, cycle guard, and artifact handoff."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import datetime as dt
import hashlib
import inspect
import re
from typing import Any

from hhcortex.domain.models import Artifact, ArtifactContract, Run, TelemetryEvent, WorkflowDefinition, WorkflowNode
from hhcortex.domain.run import run_repository_contexts
from hhcortex.domain.run_eval import terminal_run_status
from hhcortex.gofmt import go_quote
from hhcortex.locale import text as locale_text

from ._common import ensure_utc, is_zero_time, maybe_await
from .legacy_handoff import GROUP_SOP_HANDOFF_NODE
from .run_state import is_live_status
from .workflow_graph import ancestors
from .workspace_owner import workspace_run_id

MAX_SOP_NESTING = 6
ERR_SOP_ARTIFACT_WRITE = "保存子 LOOP 产物失败"
_RESUME_PAUSED_CHILD_ACTIVITY = "等待继续子 LOOP"
_LEGACY_RESUME_PAUSED_CHILD_ACTIVITY = "等待继续子 SOP"
_FORMAT_RE = re.compile(r"%[qsdw]")


class SOPArtifactWriteError(Exception):
    """Wrap a cause while matching the SOP artifact write error."""

    def __init__(self, msg: str, cause: BaseException) -> None:
        self.msg = msg
        self.cause = cause
        super().__init__(self._message())
        self.__cause__ = cause

    def _message(self) -> str:
        return self.msg + ": " + str(self.cause)

    def __str__(self) -> str:
        return self._message()


def format_go(template: str, *args: Any) -> str:
    iterator = iter(args)

    def replace(match: re.Match[str]) -> str:
        try:
            value = next(iterator)
        except StopIteration:
            return match.group(0)
        verb = match.group(0)[1]
        if verb == "q":
            return go_quote(str(value))
        return str(value)

    return _FORMAT_RE.sub(replace, template)


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    for name in ("is_cancelled", "cancelled"):
        attr = getattr(ctx, name, None)
        if callable(attr):
            try:
                return bool(attr())
            except Exception:
                return False
        if attr is True:
            return True
    err_fn = getattr(ctx, "err", None)
    if callable(err_fn):
        try:
            return err_fn() is not None
        except Exception:
            return False
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:
            return False
    return False


def _ctx_error(ctx: Any) -> BaseException:
    err_fn = getattr(ctx, "err", None)
    if callable(err_fn):
        try:
            err = err_fn()
            if isinstance(err, BaseException):
                return err
            if err is not None:
                return RuntimeError(str(err))
        except Exception:
            pass
    return RuntimeError("context canceled")


def _is_resume_paused_child_activity(activity: str) -> bool:
    return activity in (_RESUME_PAUSED_CHILD_ACTIVITY, _LEGACY_RESUME_PAUSED_CHILD_ACTIVITY)


def _unwrap_pair(result: Any) -> Any:
    if isinstance(result, tuple) and len(result) == 2:
        value, err = result
        if err is not None:
            raise err if isinstance(err, BaseException) else RuntimeError(str(err))
        return value
    return result


async def _invoke_ctx(fn: Any, ctx: Any, *args: Any) -> Any:
    """Call fn passing ctx first when its signature accepts a leading ctx."""
    call_args = args
    try:
        sig = inspect.signature(fn)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        names = [p.name for p in params]
        if names and names[0] in ("ctx", "context") and len(params) == len(args) + 1:
            call_args = (ctx,) + args
    except (TypeError, ValueError):
        call_args = args
    return await maybe_await(fn(*call_args))


def _artifact_time(value: Any) -> dt.datetime:
    value = ensure_utc(value)
    if value is None:
        return dt.datetime.min.replace(tzinfo=dt.UTC)
    return value


def sop_child_input(parent: Run, node: WorkflowNode) -> str:
    text = (parent.input or "").strip()
    prior = ancestors(parent.workflow_snapshot, node.id)
    names: list[str] = []
    seen: set[str] = set()
    for art in parent.artifacts or []:
        name = art.name or ""
        if name == "" or name == "repository-patch" or name in seen:
            continue
        if len(prior) > 0 and art.node_id not in prior:
            continue
        seen.add(name)
        names.append(name)
    if node.artifact_outputs:
        text += (
            "\n\nThis LOOP node will publish these artifacts to the next parent step: "
            + join_artifact_names(node.artifact_outputs)
        )
    if not names:
        return text
    text += "\n\nHandoff from previous nodes in the parent flow:"
    for name in names:
        text += "\n- " + name
    text += "\nContinue from those deliverables; do not redo the previous LOOP."
    return text


def join_artifact_names(contracts: list[ArtifactContract] | None) -> str:
    names: list[str] = []
    for contract in contracts or []:
        name = (contract.name or "").strip()
        if name != "":
            names.append(name)
    return ", ".join(names)


def import_child_artifacts(
    parent_id: str,
    node: WorkflowNode,
    attempt: int,
    child: Run,
    *languages: str,
) -> list[Artifact]:
    lang = languages[0] if languages else ""
    want: dict[str, bool] = {}
    for contract in node.artifact_outputs or []:
        name = (contract.name or "").strip()
        if name != "":
            want[name] = True
    now = dt.datetime.now(dt.UTC)
    latest: dict[str, Artifact] = {}
    order: list[str] = []
    handoff = getattr(child.workflow_snapshot, "group_sop_handoff", None)
    for artifact in child.artifacts or []:
        if (
            handoff is not None
            and artifact.node_id == GROUP_SOP_HANDOFF_NODE
            and (artifact.id == handoff.summary_artifact_id or artifact.id == handoff.transcript_artifact_id)
        ):
            continue
        name = (artifact.name or "").strip()
        if name == "" or name == "repository-patch":
            continue
        if len(want) > 0 and not want.get(name):
            continue
        previous = latest.get(name)
        if previous is None:
            order.append(name)
            latest[name] = artifact
        elif _artifact_time(artifact.created_at) > _artifact_time(previous.created_at):
            latest[name] = artifact
    imported: list[Artifact] = []
    have: dict[str, bool] = {}
    for name in order:
        artifact = copy.copy(latest[name])
        have[name] = True
        key = (
            go_quote(parent_id)
            + "/"
            + go_quote(node.id)
            + "/"
            + str(attempt)
            + "/"
            + go_quote(child.id)
            + "/"
            + go_quote(name)
        )
        digest = hashlib.sha256(key.encode("utf-8")).digest()
        artifact.id = "art-" + digest[:20].hex()
        artifact.run_id = parent_id
        artifact.node_id = node.id
        artifact.attempt = attempt
        artifact.created_at = now
        imported.append(artifact)
    for name in sorted(want):
        if not have.get(name):
            template = locale_text(lang, "子 LOOP 没有交出产物 %q", "Child LOOP did not produce required artifact %q.")
            raise ValueError(format_go(template, name))
    return imported


class SopNodeMixin:
    async def execute_sop_node(
        self,
        ctx: Any,
        run_id: str,
        wf: WorkflowDefinition,
        node: WorkflowNode,
        attempt: int,
        generation: int,
    ) -> None:
        from .node_outcome import node_rejects, should_commit_node_outcome

        async def fail(err: BaseException | None) -> None:
            if err is None:
                return
            if _ctx_cancelled(ctx):
                return
            await self.node_failed_at(run_id, node, attempt, generation, err, node_rejects(node))

        parent = await self.repo.runs.run_state(run_id)
        if parent is None:
            await fail(RuntimeError("parent run disappeared"))
            return
        lang = parent.execution_context.language or ""
        child_id = (node.sop_workflow_id or "").strip()
        if child_id == "":
            await fail(
                ValueError(
                    locale_text(lang, "LOOP 节点未选择要跑的流程", "Select a child LOOP for this node.")
                )
            )
            return
        try:
            await self.guard_sop_cycle(parent, child_id)
        except Exception as exc:
            await fail(exc)
            return
        if await self.repo.catalog.workflow(child_id) is None:
            message = format_go(
                locale_text(lang, "LOOP 流程 %q 不存在", "Child LOOP %q was not found."),
                child_id,
            )
            await fail(ValueError(message))
            return
        if not is_zero_time(parent.workspace_cleaned_at):
            restore_fn = getattr(self, "restore_checkpoint_for_execution", None)
            if restore_fn is not None:
                try:
                    await _invoke_ctx(restore_fn, ctx, parent, None)
                except Exception as exc:
                    await fail(exc)
                    return
        child: Run | None = None
        nr = (parent.nodes or {}).get(node.id)
        if nr is not None and (nr.child_run_id or "") != "":
            prev = await self.repo.runs.run_state(nr.child_run_id)
            if prev is not None:
                if prev.workflow_id == child_id:
                    child = prev
                elif is_live_status(prev.status):
                    cancel_fn = getattr(self, "cancel", None)
                    if cancel_fn is not None:
                        try:
                            await maybe_await(cancel_fn(prev.id))
                        except Exception:
                            pass
        if child is None:
            bind_fn = getattr(self, "bind_pool_runner", None)
            if bind_fn is not None:
                try:
                    bound = _unwrap_pair(await _invoke_ctx(bind_fn, ctx, parent, node.id))
                except Exception as exc:
                    await fail(exc)
                    return
                if bound is not None:
                    parent = bound
            child_input = sop_child_input(parent, node)
            execution = copy.copy(parent.execution_context)
            execution.parent_run_id = parent.id
            execution.parent_node_id = node.id
            execution.workspace_run_id = workspace_run_id(parent)
            execution.run_id = ""
            execution.trace_id = parent.execution_context.trace_id
            start_fn = getattr(self, "start_with_repositories", None)
            if start_fn is None:
                await fail(RuntimeError("start_with_repositories is not available in this build"))
                return
            try:
                started = _unwrap_pair(
                    await _invoke_ctx(
                        start_fn,
                        ctx,
                        child_id,
                        child_input,
                        run_repository_contexts(parent),
                        execution,
                    )
                )
            except Exception as exc:
                message = format_go(
                    locale_text(lang, "启动子 LOOP：%w", "Start the child LOOP: %w"),
                    exc,
                )
                await fail(RuntimeError(message))
                return
            child = started

            def mutate_started(r: Run) -> None:
                current = (r.nodes or {}).get(node.id)
                if current is not None:
                    current.child_run_id = child.id
                    current.activity = (
                        locale_text(lang, "正在执行子 LOOP ", "Running child LOOP ") + child_id
                    )
                self.event(
                    r,
                    node.id,
                    "sop.started",
                    node.name
                    + locale_text(lang, " 启动子流程 ", " started child LOOP ")
                    + child_id,
                )

            await self.update_run(run_id, mutate_started)
            await self.observe(
                run_id,
                node.id,
                TelemetryEvent(
                    category="orchestration",
                    name="sop.child.started",
                    phase="start",
                    message=locale_text(lang, "子 LOOP 已启动", "Child LOOP started."),
                    attributes={"childRunId": child.id, "sopWorkflowId": child_id},
                ),
            )
        else:
            nr = (parent.nodes or {}).get(node.id)
            if (
                nr is not None
                and _is_resume_paused_child_activity(nr.activity or "")
                and child.status == "waiting"
                and child.pause_requested
            ):
                resume_fn = getattr(self, "resume_paused_context", None)
                if resume_fn is not None:
                    try:
                        await _invoke_ctx(resume_fn, ctx, child.id, nr.feedback)
                    except Exception as exc:
                        message = format_go(
                            locale_text(lang, "继续子 LOOP %s：%w", "Resume child LOOP %s: %w"),
                            child.id,
                            exc,
                        )
                        await fail(RuntimeError(message))
                        return

            def mutate_reattached(r: Run) -> None:
                current = (r.nodes or {}).get(node.id)
                if current is not None:
                    current.activity = (
                        locale_text(lang, "正在执行子 LOOP ", "Running child LOOP ") + child_id
                    )

            await self.update_run(run_id, mutate_reattached)
            await self.observe(
                run_id,
                node.id,
                TelemetryEvent(
                    category="orchestration",
                    name="sop.child.reattached",
                    phase="start",
                    message=locale_text(
                        lang, "重新接上仍在运行的子 LOOP", "Reattached to the running child LOOP."
                    ),
                    attributes={"childRunId": child.id, "sopWorkflowId": child_id},
                ),
            )
        try:
            finished = await self.wait_child_run(ctx, run_id, child.id, lang)
        except Exception as exc:
            await fail(exc)
            return
        if finished.status != "succeeded":
            message = format_go(
                locale_text(lang, "子 LOOP %s %s", "Child LOOP %s finished with status %s."),
                child_id,
                finished.status,
            )
            await fail(RuntimeError(message))
            return
        try:
            imported = import_child_artifacts(parent.id, node, attempt, finished, lang)
        except Exception as exc:
            await fail(exc)
            return
        applied = False

        def mutate_finished(r: Run) -> None:
            nonlocal applied
            current = (r.nodes or {}).get(node.id)
            if not should_commit_node_outcome(r, current, generation, attempt, True):
                return
            applied = True
            current.child_run_id = finished.id
            r.artifacts = list(r.artifacts or []) + list(imported)
            template = locale_text(
                lang,
                "子 LOOP %s 已完成，交接 %d 个产物",
                "Child LOOP %s completed and handed off %d artifacts.",
            )
            current.output = format_go(template, child_id, len(imported))
            current.error = ""
            current.status = "succeeded"
            current.finished_at = dt.datetime.now(dt.UTC)
            self.event(
                r,
                node.id,
                "node.succeeded",
                node.name + locale_text(lang, " 已完成", " completed"),
            )

        try:
            err = await self.update_run_err(run_id, mutate_finished)
        except Exception as exc:
            err = exc
        if not applied:
            return
        if err is not None:
            if not _ctx_cancelled(ctx):
                prefix = locale_text(lang, ERR_SOP_ARTIFACT_WRITE, "Could not save child LOOP artifacts")
                wrapped = SOPArtifactWriteError(prefix, err)
                await self.node_failed_at(run_id, node, attempt, generation, wrapped, False)
            return
        for artifact in imported:
            await self.observe(
                run_id,
                node.id,
                TelemetryEvent(
                    category="artifact",
                    name="artifact.published",
                    phase="finish",
                    message=artifact.name,
                    attributes={
                        "artifactId": artifact.id,
                        "path": artifact.path,
                        "childRunId": finished.id,
                    },
                ),
            )

    async def guard_sop_cycle(self, parent: Run, child_workflow_id: str) -> None:
        lang = parent.execution_context.language or ""
        child_id = (child_workflow_id or "").strip()
        seen: set[str] = set()
        depth = 0
        current = parent
        while True:
            wf_id = (current.workflow_id or "").strip()
            if wf_id != "":
                if wf_id == child_id:
                    template = locale_text(
                        lang,
                        "LOOP 节点不能循环引用流程 %q",
                        "LOOP node cannot circularly reference workflow %q.",
                    )
                    raise ValueError(format_go(template, child_id))
                if wf_id in seen:
                    raise ValueError(
                        locale_text(lang, "LOOP 嵌套链出现循环", "Circular LOOP nesting detected.")
                    )
                seen.add(wf_id)
            depth += 1
            if depth >= MAX_SOP_NESTING:
                template = locale_text(
                    lang,
                    "LOOP 嵌套超过 %d 层",
                    "LOOP nesting exceeds the limit of %d levels.",
                )
                raise ValueError(format_go(template, MAX_SOP_NESTING))
            parent_id = (current.execution_context.parent_run_id or "").strip()
            if parent_id == "":
                return
            next_run = await self.repo.runs.run_state(parent_id)
            if next_run is None:
                return
            current = next_run

    async def wait_child_run(
        self, ctx: Any, parent_id: str, child_id: str, *languages: str
    ) -> Run:
        lang = languages[0] if languages else ""

        async def cancel_child_if_parent_cancelled() -> None:
            parent = await self.repo.runs.run_state(parent_id)
            if parent is not None and (parent.cancel_requested or parent.status == "cancelled"):
                cancel_fn = getattr(self, "cancel", None)
                if cancel_fn is not None:
                    try:
                        await maybe_await(cancel_fn(child_id))
                    except Exception:
                        pass

        while True:
            if _ctx_cancelled(ctx):
                await cancel_child_if_parent_cancelled()
                raise _ctx_error(ctx)
            await asyncio.sleep(0.2)
            if _ctx_cancelled(ctx):
                await cancel_child_if_parent_cancelled()
                raise _ctx_error(ctx)
            parent = await self.repo.runs.run_progress(parent_id)
            if parent is not None and (parent.cancel_requested or parent.status == "cancelled"):
                cancel_fn = getattr(self, "cancel", None)
                if cancel_fn is not None:
                    try:
                        await maybe_await(cancel_fn(child_id))
                    except Exception:
                        pass
                raise RuntimeError(locale_text(lang, "父流程已取消", "Parent LOOP was canceled."))
            child = await self.repo.runs.run_progress(child_id)
            if child is None:
                raise RuntimeError(
                    locale_text(lang, "子 LOOP 运行消失", "Child LOOP run was not found.")
                )
            if terminal_run_status(child.status):
                full = await self.repo.runs.run_state(child_id)
                if full is None:
                    template = locale_text(
                        lang,
                        "读取子 LOOP %s 的产物失败",
                        "Could not read artifacts from child LOOP %s.",
                    )
                    raise RuntimeError(format_go(template, child_id))
                return full


executeSOPNode = SopNodeMixin.execute_sop_node
guardSOPCycle = SopNodeMixin.guard_sop_cycle
waitChildRun = SopNodeMixin.wait_child_run
sopChildInput = sop_child_input
joinArtifactNames = join_artifact_names
importChildArtifacts = import_child_artifacts
errSOPArtifactWrite = ERR_SOP_ARTIFACT_WRITE

__all__ = [
    "ERR_SOP_ARTIFACT_WRITE",
    "MAX_SOP_NESTING",
    "SOPArtifactWriteError",
    "SopNodeMixin",
    "errSOPArtifactWrite",
    "executeSOPNode",
    "format_go",
    "guardSOPCycle",
    "importChildArtifacts",
    "import_child_artifacts",
    "joinArtifactNames",
    "join_artifact_names",
    "sopChildInput",
    "sop_child_input",
    "waitChildRun",
]

# Keep dataclasses imported for parity helpers that may swap artifact copies.
_ = dataclasses
