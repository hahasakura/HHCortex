"""Run evaluation endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime as dt
import json
import logging
import secrets
from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import StreamingResponse

from . import gin_helpers as gh
from .run_access import RunAccessMixin
from .runs_helpers import path_param, sorted_map, subrepo, terminal_run_status, wire_obj

logger = logging.getLogger(__name__)

RUN_EVAL_TIMEOUT_SECONDS = 10 * 60
RUN_EVAL_MAX_INFLIGHT = 2
RUN_EVAL_INTERRUPTED_MESSAGE = "评测已中断，请重新评测。"

_exec_override: Any = None


def set_run_eval_exec_for_test(fn: Any) -> None:
    global _exec_override
    _exec_override = fn


def current_run_eval_exec() -> Any:
    return _exec_override


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _random_id() -> str:
    return secrets.token_hex(8)


def _record_to_wire(rec: Any) -> Any:
    to_wire = getattr(rec, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    return wire_obj(rec)


@dataclasses.dataclass
class RunEvalJobEvent:
    seq: int
    type: str
    payload: Any


class RunEvalJob:
    def __init__(self, run_id: str, eval_id: str) -> None:
        self.run_id = run_id
        self.eval_id = eval_id
        self.seq = 0
        self.events: list[RunEvalJobEvent] = []
        self.subs: list[asyncio.Queue[Any]] = []
        self.task: asyncio.Task[Any] | None = None
        self.cancelled = False
        self.done = asyncio.Event()

    def publish(self, event: str, payload: Any) -> None:
        self.seq += 1
        item = RunEvalJobEvent(self.seq, event, payload)
        self.events.append(item)
        for queue in list(self.subs):
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                pass

    def subscribe(self) -> tuple[asyncio.Queue[Any], list[RunEvalJobEvent]]:
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=16)
        self.subs.append(queue)
        return queue, list(self.events)

    def unsubscribe(self, queue: asyncio.Queue[Any]) -> None:
        if queue in self.subs:
            self.subs.remove(queue)
        try:
            queue.put_nowait(None)
        except asyncio.QueueFull:
            pass


class RunEvalHub:
    def __init__(self) -> None:
        self.jobs: dict[str, RunEvalJob] = {}
        self.tokens = asyncio.Semaphore(RUN_EVAL_MAX_INFLIGHT)


def _hub_for(handler: Any) -> RunEvalHub:
    hub = getattr(handler, "eval_jobs", None)
    if hub is None:
        hub = RunEvalHub()
        try:
            handler.eval_jobs = hub
        except Exception:
            pass
    return hub


def _sse_payload(event: str, payload: Any) -> bytes:
    raw = gh.go_json_marshal(_record_to_wire(payload) if hasattr(payload, "to_wire") else payload)
    return f"event: {event}\ndata: {raw}\n\n".encode()


async def _emit_stage(emit: Callable[[str, Any], None], stage: str, text: str) -> None:
    emit("thought", sorted_map({"kind": "thinking", "stage": stage, "text": text}))


async def _run_assistant_cli(prompt: str, model: str, system_prompt: str, user_id: int) -> str:
    """Duck-typed bridge to the assistant CLI runner (owned by another lane)."""
    for module_name in ("hhcortex.httpapi.assistant", "hhcortex.httpapi.assistant_cli"):
        try:
            module = __import__(module_name, fromlist=["run_assistant_cli"])
        except Exception:
            logger.debug("optional collaborator %s unavailable", module_name, exc_info=True)
            continue
        fn = getattr(module, "run_assistant_cli", None)
        if callable(fn):
            result = await gh.await_maybe(
                fn(prompt, model=model, system_prompt=system_prompt, user_id=user_id, review_only=True)
            )
            if isinstance(result, tuple):
                return str(result[0] or "")
            return str(result or "")
    raise RuntimeError("assistant CLI runner is not available")


def _first_non_empty(*values: str) -> str:
    for value in values:
        if value:
            return value
    return ""


def agent_id_from_run(run: Any, node_id: str) -> str:
    snapshot = getattr(run, "workflow_snapshot", None)
    for node in getattr(snapshot, "nodes", None) or []:
        if getattr(node, "id", "") == node_id:
            return getattr(node, "agent_id", "") or ""
    return ""


class RunEvalMixin(RunAccessMixin):
    async def _ensure_project_workflow(self, run: Any, project_id: str, workflow_id: str) -> Any:
        from hhcortex import runeval

        catalog = subrepo(self, "catalog")
        wf = await gh.await_maybe(catalog.workflow(workflow_id)) if catalog is not None else None
        if wf is None or not getattr(wf, "id", ""):
            snapshot = getattr(run, "workflow_snapshot", None)
            if snapshot is not None and getattr(snapshot, "id", ""):
                wf = snapshot
            else:
                wf = None
        if wf is None or not getattr(wf, "id", ""):
            raise ValueError(f"LOOP {json.dumps(workflow_id, ensure_ascii=False)} 不存在")
        wf = _copy(wf)
        if not (getattr(wf, "name", "") or "").strip():
            wf.name = _first_non_empty(getattr(wf, "id", ""), "workflow")
        if not getattr(wf, "generic", False) and (
            getattr(wf, "project_id", "") in ("", project_id)
        ):
            return wf
        clone_id = runeval.clone_id(wf.id, _first_non_empty(project_id, "copy"))
        existing = await gh.await_maybe(catalog.workflow(clone_id)) if catalog is not None else None
        if existing is not None and getattr(existing, "id", ""):
            return existing
        wf.id = clone_id
        wf.name = (getattr(wf, "name", "") or "").strip() + "（评测副本）"
        wf.project_id = project_id
        wf.generic = False
        wf.shared = False
        wf.status, wf.version, wf.revision = "draft", 1, 0
        wf.created_at, wf.updated_at = None, None
        await gh.await_maybe(catalog.put_workflow(wf))
        stored = await gh.await_maybe(catalog.workflow(clone_id)) if catalog is not None else None
        return stored

    async def _ensure_project_agent(self, run: Any, project_id: str, agent_id: str) -> Any:
        from hhcortex import runeval

        catalog = subrepo(self, "catalog")
        agent = await gh.await_maybe(catalog.agent(agent_id)) if catalog is not None else None
        if agent is None or not getattr(agent, "id", ""):
            raise ValueError(f"角色 {json.dumps(agent_id, ensure_ascii=False)} 不存在")
        if not getattr(agent, "shared", False) and getattr(agent, "project_id", "") == project_id:
            return agent
        clone_id = runeval.clone_id(agent.id, _first_non_empty(project_id, "copy"))
        existing = await gh.await_maybe(catalog.agent(clone_id)) if catalog is not None else None
        if existing is not None and getattr(existing, "id", ""):
            return existing
        agent = _copy(agent)
        agent.id = clone_id
        agent.name = (getattr(agent, "name", "") or "").strip() + "（评测副本）"
        agent.project_id = project_id
        agent.shared = False
        agent.version = 1
        agent.updated_at = None
        await gh.await_maybe(catalog.put_agent(agent))
        try:
            wf = await self._ensure_project_workflow(run, project_id, getattr(run, "workflow_id", ""))
        except Exception:
            wf = None
        if wf is not None:
            changed = False
            for i, node in enumerate(getattr(wf, "nodes", None) or []):
                if getattr(node, "agent_id", "") == agent_id:
                    wf.nodes[i].agent_id = clone_id
                    changed = True
            if changed:
                with contextlib.suppress(Exception):
                    await gh.await_maybe(catalog.put_workflow(wf))
        stored = await gh.await_maybe(catalog.agent(clone_id)) if catalog is not None else None
        return stored

    async def _apply_one_recommendation(self, run: Any, project_id: str, rec: Any) -> Any:
        from hhcortex import runeval
        from hhcortex.domain.run_eval import normalize_run_eval_action

        action = normalize_run_eval_action(getattr(rec, "target", ""), getattr(rec, "action", ""))
        catalog = subrepo(self, "catalog")
        if action.startswith("workflow."):
            workflow_id = getattr(run, "workflow_id", "")
            target_id = (getattr(rec, "target_id", "") or "").strip()
            existing = await gh.await_maybe(catalog.workflow(target_id)) if catalog is not None and target_id else None
            if existing is not None and getattr(existing, "id", ""):
                workflow_id = target_id
            wf = await self._ensure_project_workflow(run, project_id, workflow_id)
            runeval.apply_recommendation(rec, wf, None)
            await gh.await_maybe(catalog.put_workflow(wf))
            rec.applied_target_id = wf.id
            return rec
        if action.startswith("agent."):
            agent_id = (getattr(rec, "target_id", "") or "").strip()
            found = await gh.await_maybe(catalog.agent(agent_id)) if catalog is not None and agent_id else None
            if found is None or not getattr(found, "id", ""):
                agent_id = _first_non_empty(agent_id_from_run(run, getattr(rec, "node_id", "")), agent_id)
            agent = await self._ensure_project_agent(run, project_id, agent_id)
            runeval.apply_recommendation(rec, None, agent)
            if getattr(agent, "version", 0) < 1:
                agent.version = 1
            else:
                agent.version += 1
            await gh.await_maybe(catalog.put_agent(agent))
            rec.applied_target_id = agent.id
            return rec
        raise ValueError("unsupported action")

    async def start_run_eval(self, request: Request) -> Any:
        from hhcortex.httpapi.feature_model import resolve_feature_model

        run_id = path_param(request, "id")
        runs = subrepo(self, "runs")
        run = await gh.await_maybe(runs.run(run_id)) if runs is not None else None
        if run is None:
            return gh.json_response({"error": "run not found"}, 404)
        if not terminal_run_status(getattr(run, "status", "")):
            return gh.json_response({"error": "请等 LOOP 跑完后再评测"}, 409)
        from . import auth_context as ac

        current = await ac.request_user(request, True, self.server)
        if current is None:
            return gh.json_response({"error": "请先登录后评测"}, 401)
        users = subrepo(self, "users")
        user = await gh.await_maybe(users.user(getattr(current, "id", 0))) if users is not None else None
        if user is None:
            return gh.json_response({"error": "当前用户不可用"}, 400)
        model = ""
        if request.headers.get("content-length") not in (None, "0"):
            try:
                body = await gh.decode(request)
            except gh.HTTPError as exc:
                return gh.respond(exc)
            if isinstance(body, dict):
                model = str(body.get("model") or "")
        try:
            resolved_model = resolve_feature_model(user, model)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        projects = subrepo(self, "projects")
        project_id = getattr(getattr(run, "execution_context", None), "project_id", "") or ""
        project = await gh.await_maybe(projects.project(project_id)) if projects is not None and project_id else None
        rec = _new_eval_record(run_id, resolved_model, project, getattr(user, "id", 0))
        hub = _hub_for(self)

        async def _live(active: Any) -> bool:
            job = hub.jobs.get(run_id)
            if job is not None:
                return True
            created = getattr(active, "created_at", None)
            if created is None:
                return False
            now = _now_utc()
            if created.tzinfo is not None:
                now = now.replace(tzinfo=dt.UTC)
            return (now - created).total_seconds() < RUN_EVAL_TIMEOUT_SECONDS

        try:
            started = await gh.await_maybe(
                runs.start_run_eval(rec, lambda active: True, RUN_EVAL_INTERRUPTED_MESSAGE)
            )
        except Exception as exc:
            return gh.respond(exc)
        if not started:
            return gh.json_response({"error": "这次运行已有评测在进行"}, 409)
        self._launch_run_eval(rec, run, user)
        return gh.json_response(rec, 202)

    def _launch_run_eval(self, rec: Any, run: Any, user: Any) -> None:
        hub = _hub_for(self)
        job = RunEvalJob(getattr(rec, "run_id", ""), getattr(rec, "id", ""))
        old = hub.jobs.get(job.run_id)
        if old is not None:
            old.cancelled = True
            if old.task is not None and not old.task.done():
                old.task.cancel()
        hub.jobs[job.run_id] = job

        async def _runner() -> None:
            try:
                await self._run_eval_job(hub, job, rec, run, user)
            finally:
                job.done.set()
                if hub.jobs.get(job.run_id) is job:
                    del hub.jobs[job.run_id]

        try:
            loop = asyncio.get_running_loop()
            job.task = loop.create_task(_runner())
        except RuntimeError:
            job.task = None

    async def _run_eval_job(self, hub: RunEvalHub, job: RunEvalJob, rec: Any, run: Any, user: Any) -> None:
        from hhcortex import locale

        def _emit(event: str, payload: Any) -> None:
            job.publish(event, payload)

        lang = locale.from_context()
        await _emit_stage(_emit, "queued", locale.text(lang, "评测已提交，正在等待执行", "Evaluation submitted and waiting to run"))
        try:
            await asyncio.wait_for(hub.tokens.acquire(), timeout=RUN_EVAL_TIMEOUT_SECONDS)
        except Exception:
            self._fail_run_eval(rec, "评测排队超时")
            job.publish("error", {"error": "评测排队超时"})
            return
        try:
            await _emit_stage(_emit, "collecting", locale.text(lang, "正在整理本次 LOOP 轨迹", "Collecting the LOOP trace"))
            exec_fn = current_run_eval_exec() or self._execute_run_eval
            try:
                result = await gh.await_maybe(exec_fn(rec, run, user, _emit))
            except Exception as exc:
                self._fail_run_eval(rec, str(exc))
                job.publish("error", {"error": str(exc)})
                return
            runs = subrepo(self, "runs")
            saved = await gh.await_maybe(runs.run_eval(rec.id)) if runs is not None else None
            if saved is not None:
                rec = saved
            rec.status = "succeeded"
            rec.score = getattr(result, "score", 0.0)
            rec.passed = getattr(result, "passed", False)
            rec.result = result
            rec.finished_at = _now_utc()
            try:
                await gh.await_maybe(runs.put_run_eval(rec))
            except Exception as exc:
                self._fail_run_eval(rec, str(exc))
                job.publish("error", {"error": str(exc)})
                return
            job.publish("done", rec)
        finally:
            hub.tokens.release()

    async def _execute_run_eval(self, rec: Any, run: Any, user: Any, emit: Callable[[str, Any], None]) -> Any:
        from hhcortex import locale, runeval

        catalog_repo = subrepo(self, "catalog")

        def _resolve(agent_id: str) -> Any:
            try:
                value = catalog_repo.agent(agent_id)
                if hasattr(value, "__await__"):
                    return None, False
                if value is None:
                    return None, False
                return value, True
            except Exception:
                return None, False

        catalog = runeval.build_catalog(run, _resolve)
        facts = runeval.build_facts(run, catalog)
        rec.facts = facts
        runs = subrepo(self, "runs")
        if runs is not None:
            with contextlib.suppress(Exception):
                await gh.await_maybe(runs.put_run_eval(rec))
        lang = locale.from_context()
        system, prompt = runeval.build_prompt(rec.policy, facts, lang)
        await _emit_stage(
            emit,
            "evaluating",
            locale.text(lang, "正在用 " + rec.model + " 分析并评分", "Evaluating the run with " + rec.model),
        )
        raw = await _run_assistant_cli(prompt, rec.model, system, int(getattr(user, "id", 0) or 0))
        await _emit_stage(emit, "validating", locale.text(lang, "正在校验评分并保存报告", "Validating the score and saving the report"))
        return runeval.parse_model_result(raw, rec.policy)

    def _fail_run_eval(self, rec: Any, message: str) -> None:
        rec.status = "failed"
        rec.error = message
        rec.finished_at = _now_utc()
        runs = subrepo(self, "runs")
        if runs is None:
            return
        try:
            result = runs.put_run_eval(rec)
            if hasattr(result, "__await__"):
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(result)
                except Exception:
                    logger.debug("no running loop to schedule eval persist", exc_info=True)
        except Exception as exc:
            logger.warning("run eval persist failure %s: %s", getattr(rec, "id", ""), exc)

    async def get_run_eval(self, request: Request) -> Any:

        run_id = path_param(request, "id")
        runs = subrepo(self, "runs")
        if runs is None or not await gh.await_maybe(runs.run_exists(run_id)):
            return gh.json_response({"error": "run not found"}, 404)
        rec = await gh.await_maybe(runs.latest_run_eval(run_id))
        if rec is not None:
            return gh.json_response(rec)
        sop_id = _sop_detection_eval_id(run_id)
        rec = await gh.await_maybe(runs.run_eval(sop_id))
        if rec is not None and getattr(rec, "status", "") != "running":
            return gh.json_response(rec)
        return gh.json_response(sorted_map({"runId": run_id, "status": ""}))

    async def list_run_evals(self, request: Request) -> Any:
        run_id = path_param(request, "id")
        runs = subrepo(self, "runs")
        if runs is None or not await gh.await_maybe(runs.run_exists(run_id)):
            return gh.json_response({"error": "run not found"}, 404)
        records = await gh.await_maybe(runs.list_run_evals(run_id))
        return gh.json_response(records or [])

    async def stream_run_eval(self, request: Request) -> Any:
        run_id = path_param(request, "id")
        runs = subrepo(self, "runs")
        if runs is None or not await gh.await_maybe(runs.run_exists(run_id)):
            return gh.json_response({"error": "run not found"}, 404)
        hub = _hub_for(self)
        job = hub.jobs.get(run_id)
        if job is None:
            rec = await gh.await_maybe(runs.latest_run_eval(run_id))
            if rec is not None:
                if getattr(rec, "status", "") == "running" and _age_seconds(rec) >= RUN_EVAL_TIMEOUT_SECONDS:
                    rec.status = "failed"
                    rec.error = RUN_EVAL_INTERRUPTED_MESSAGE
                async def _single():
                    yield _sse_payload("done", rec)

                return StreamingResponse(_single(), media_type="text/event-stream; charset=utf-8")
            return gh.json_response({"error": "eval not found"}, 404)
        queue, replay = job.subscribe()

        async def _stream():
            try:
                for event in replay:
                    yield _sse_payload(event.type, event.payload)
                    if event.type in ("done", "error"):
                        return
                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=1.0)
                    except TimeoutError:
                        continue
                    if event is None:
                        return
                    yield _sse_payload(event.type, event.payload)
                    if event.type in ("done", "error"):
                        return
            finally:
                job.unsubscribe(queue)

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "content-type": "text/event-stream; charset=utf-8",
                "cache-control": "no-cache",
                "connection": "keep-alive",
                "x-accel-buffering": "no",
            },
        )

    async def apply_run_eval(self, request: Request) -> Any:
        from hhcortex.domain.run_eval import run_eval_recommendation_applyable

        from . import auth_context as ac

        run_id = path_param(request, "id")
        runs = subrepo(self, "runs")
        run = await gh.await_maybe(runs.run(run_id)) if runs is not None else None
        if run is None:
            return gh.json_response({"error": "run not found"}, 404)
        if await ac.request_user(request, True, self.server) is None:
            return gh.json_response({"error": "请先登录后再应用评测建议"}, 401)
        try:
            body = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        eval_id = ""
        rec_ids: list[str] = []
        if isinstance(body, dict):
            eval_id = str(body.get("evalId") or "")
            raw_ids = body.get("recommendationIds")
            if isinstance(raw_ids, list):
                rec_ids = [str(x or "") for x in raw_ids]
        rec = await gh.await_maybe(runs.latest_run_eval(run_id))
        if eval_id != "":
            rec = await gh.await_maybe(runs.run_eval(eval_id))
        if rec is None or getattr(rec, "run_id", "") != run_id:
            return gh.json_response({"error": "eval not found"}, 404)
        if getattr(rec, "status", "") != "succeeded":
            return gh.json_response({"error": "评测尚未完成"}, 409)
        wanted = {(item or "").strip() for item in rec_ids}
        wanted.discard("")
        if not wanted:
            return gh.json_response({"error": "请选择要应用的建议"}, 400)
        ctx = getattr(run, "execution_context", None)
        project_id = getattr(ctx, "project_id", "") if ctx is not None else ""
        changed = False
        result = getattr(rec, "result", None)
        recommendations = getattr(result, "recommendations", None) or []
        for i, item in enumerate(recommendations):
            if getattr(item, "id", "") not in wanted:
                continue
            if getattr(item, "status", "") == "applied":
                continue
            if not run_eval_recommendation_applyable(item):
                recommendations[i].apply_error = "这条建议只能查看，不能一键应用"
                changed = True
                continue
            try:
                applied = await self._apply_one_recommendation(run, project_id, item)
            except Exception as exc:
                recommendations[i].apply_error = str(exc)
                changed = True
                continue
            applied.status = "applied"
            applied.applied_at = _now_utc()
            applied.apply_error = ""
            recommendations[i] = applied
            changed = True
        if changed:
            try:
                await gh.await_maybe(runs.put_run_eval(rec))
            except Exception as exc:
                return gh.respond(exc)
        return gh.json_response(rec)


def _copy(value: Any) -> Any:
    import copy

    try:
        return copy.deepcopy(value)
    except Exception:
        return value


def _age_seconds(rec: Any) -> float:
    created = getattr(rec, "created_at", None)
    if created is None:
        return 0.0
    now = _now_utc()
    if created.tzinfo is not None:
        now = now.replace(tzinfo=dt.UTC)
    return max(0.0, (now - created).total_seconds())


def _sop_detection_eval_id(run_id: str) -> str:
    try:
        from hhcortex.repo.runs_extra import SOPDetectionEvalID
    except Exception:
        return "sopdetect-" + run_id
    return SOPDetectionEvalID(run_id)


def _new_eval_record(run_id: str, model: str, project: Any, user_id: int) -> Any:
    from hhcortex.domain import models
    from hhcortex.domain.run_eval import default_run_eval_policy, effective_run_eval_policy

    policy = default_run_eval_policy()
    if project is not None and getattr(project, "run_eval", None) is not None:
        policy = effective_run_eval_policy(project.run_eval)
    if not isinstance(policy, models.RunEvalPolicy):
        policy = models.RunEvalPolicy()
    return models.RunEvalRecord(
        id="eval-" + _random_id(),
        run_id=run_id,
        status="running",
        model=model,
        policy=policy,
        created_by=user_id,
        created_at=_now_utc(),
    )


def register_routes(server: Any) -> None:
    from .runs import runs_handler

    handler = runs_handler(server)
    server.post("/api/runs/:id/eval", handler.start_run_eval)
    server.get("/api/runs/:id/eval", handler.get_run_eval)
    server.get("/api/runs/:id/evals", handler.list_run_evals)
    server.get("/api/runs/:id/eval/stream", handler.stream_run_eval)
    server.post("/api/runs/:id/eval/apply", handler.apply_run_eval)


__all__ = [
    "RUN_EVAL_INTERRUPTED_MESSAGE",
    "RUN_EVAL_MAX_INFLIGHT",
    "RUN_EVAL_TIMEOUT_SECONDS",
    "RunEvalHub",
    "RunEvalJob",
    "RunEvalJobEvent",
    "RunEvalMixin",
    "agent_id_from_run",
    "current_run_eval_exec",
    "register_routes",
    "set_run_eval_exec_for_test",
]