"""Assistant runtime repository tests using SQLite via repo.open_test."""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import os

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import models
from hhcortex.repo import assistant_runtime as runtime
from hhcortex.repo._db import json_text, time_ptr, utc_now
from hhcortex.repo.assistant import (
    AssistantRepo,
    AssistantSessionProjectChangedError,
)
from hhcortex.repo.assistant_runtime import (
    AssistantGenerationEndedError,
    AssistantGenerationLease,
    AssistantPreferencesKeep,
    AssistantReplyNotFoundError,
)

_Assistant = AssistantRepo


def _assistant(store: repo.MysqlStore) -> _Assistant:
    return _Assistant(store.engine, users=store.users, notifications=store.notifications)


async def _sql(store: repo.MysqlStore, statement: str, params: dict | None = None) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(text(statement), params or {})


async def _fetch_one(store: repo.MysqlStore, statement: str, params: dict | None = None):
    async with store.engine.connect() as conn:
        return (await conn.execute(text(statement), params or {})).first()


async def _payload(store: repo.MysqlStore, session_id: str) -> dict:
    row = await _fetch_one(
        store,
        "SELECT payload FROM assistant_generations WHERE session_id = :sid",
        {"sid": session_id},
    )
    assert row is not None
    raw = row._mapping["payload"]
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8")
    return json.loads(raw)


def _msg(role: str, content: str) -> models.AssistantMessage:
    return models.AssistantMessage(role=role, content=content)


@pytest.fixture
async def store():
    st = await repo.open_test()
    try:
        yield st
    finally:
        await st.close()


async def test_steering_conflict_close_and_next_turn(store) -> None:
    a = _assistant(store)
    session_id = "steer-conflict"
    g = models.AssistantGeneration(
        id=session_id + "-first", session_id=session_id, user_id=91, status="running"
    )
    await a.begin_assistant_generation(g)
    steer_a = models.AssistantSteer(content="first tab", trigger_id="steer-a")
    steer_b = models.AssistantSteer(content="second tab", trigger_id="steer-b")
    results = await asyncio.gather(
        a.steer_assistant_generation(g.user_id, g.session_id, g.id, steer_a),
        a.steer_assistant_generation(g.user_id, g.session_id, g.id, steer_b),
        return_exceptions=True,
    )
    errors = [item for item in results if isinstance(item, Exception)]
    accepted = [index for index, item in enumerate(results) if item is None]
    assert len(accepted) == 1
    assert len(errors) == 1 and "已有待处理的引导" in str(errors[0])
    accepted_steer = (steer_a, steer_b)[accepted[0]]
    saved = await a.peek_assistant_generation(g.user_id, g.session_id)
    assert saved is not None
    assert saved.cancel_requested
    assert saved.steer is not None
    assert saved.steer.trigger_id == accepted_steer.trigger_id
    assert saved.steer.content == accepted_steer.content
    pending = await a.close_assistant_generation_steering(
        g.user_id, g.session_id, g.id
    )
    assert pending is not None and pending.trigger_id == accepted_steer.trigger_id
    g.status = "cancelled"
    await a.checkpoint_assistant_generation(g)
    g.id, g.status = session_id + "-next", "running"
    await a.begin_assistant_generation(g)
    pending = await a.close_assistant_generation_steering(
        g.user_id, g.session_id, g.id
    )
    assert pending is None
    await a.heartbeat_assistant_generation(g)
    with pytest.raises(AssistantGenerationEndedError):
        await a.steer_assistant_generation(g.user_id, g.session_id, g.id, steer_b)
    saved = await a.peek_assistant_generation(g.user_id, g.session_id)
    assert saved is not None
    assert saved.status == "running"
    assert not saved.cancel_requested
    assert saved.steer is None
    g.status = "completed"
    await a.checkpoint_assistant_generation(g)
    g.id, g.status = session_id + "-third", "running"
    await a.begin_assistant_generation(g)
    await a.steer_assistant_generation(g.user_id, g.session_id, g.id, steer_b)


async def test_claim_checkpoint_privacy_and_stale_worker(store) -> None:
    a = _assistant(store)
    g = models.AssistantGeneration(id="one", session_id="chat", user_id=11, status="running")
    await a.begin_assistant_generation(g)
    with pytest.raises(ValueError, match="此会话正在生成"):
        await a.begin_assistant_generation(g)
    assert await a.assistant_generation(12, "chat") is None
    with pytest.raises(AssistantGenerationEndedError):
        await a.cancel_assistant_generation(12, "chat", "one")
    await a.cancel_assistant_generation(11, "chat", "one")
    g.events = [
        models.AssistantGenerationEvent(
            sequence=1, data={"kind": "status", "text": "正在处理"}
        )
    ]
    await a.checkpoint_assistant_generation(g)
    saved = await a.assistant_generation(11, "chat")
    assert saved is not None
    assert saved.cancel_requested and len(saved.events) == 1
    assert saved.events[0].data == {"kind": "status", "text": "正在处理"}
    g.status = "cancelled"
    await a.checkpoint_assistant_generation(g)
    g.id, g.status = "two", "running"
    await a.begin_assistant_generation(g)
    stale = copy.deepcopy(g)
    stale.id, stale.status = "one", "completed"
    with pytest.raises(ValueError, match="生成状态已变化"):
        await a.checkpoint_assistant_generation(stale)
    await _sql(
        store,
        "UPDATE assistant_generations SET updated_at = :old WHERE session_id = :sid",
        {"old": time_ptr(utc_now() - dt.timedelta(minutes=1)), "sid": "chat"},
    )
    saved = await a.assistant_generation(11, "chat")
    assert saved is not None and saved.status == "interrupted"
    assert saved.error == "服务端生成已中断，请检查已执行操作后重试"
    assert saved.failure is not None
    assert saved.failure.code == "EXECUTION_INTERRUPTED"
    assert saved.failure.phase == "server"


async def test_peek_leaves_stale_turn_running_and_heartbeat(store) -> None:
    a = _assistant(store)
    g = models.AssistantGeneration(
        id="live", session_id="live-chat", user_id=11, status="running"
    )
    await a.begin_assistant_generation(g)
    await _sql(
        store,
        "UPDATE assistant_generations SET updated_at = :old WHERE session_id = :sid",
        {"old": time_ptr(utc_now() - dt.timedelta(minutes=1)), "sid": "live-chat"},
    )
    peek = await a.peek_assistant_generation(11, "live-chat")
    assert peek is not None and peek.status == "running"
    await a.heartbeat_assistant_generation(g)
    await a.heartbeat_assistant_generation(g)
    peek = await a.peek_assistant_generation(11, "live-chat")
    assert peek is not None and peek.status == "running"
    assert peek.updated_at is not None
    assert utc_now() - peek.updated_at < dt.timedelta(seconds=5)

    before_payload = await _payload(store, "live-chat")
    before_updated = peek.updated_at
    await asyncio.sleep(0.005)
    await a.heartbeat_assistant_generation(g)
    after_payload = await _payload(store, "live-chat")
    peek = await a.peek_assistant_generation(11, "live-chat")
    assert peek is not None and peek.updated_at is not None
    assert after_payload == before_payload
    assert peek.updated_at > before_updated

    g.events = [models.AssistantGenerationEvent(sequence=1, data={"kind": "status"})]
    await a.heartbeat_assistant_generation(g)
    peek = await a.peek_assistant_generation(11, "live-chat")
    assert peek is not None and len(peek.events) == 1


async def test_reap_returns_recorded_lease_once(store) -> None:
    a = _assistant(store)
    g = models.AssistantGeneration(
        id="dead", session_id="dead-chat", user_id=11, status="running"
    )
    await a.begin_assistant_generation(g)
    await a.record_assistant_generation_workspace_lease(
        11, "dead-chat", "dead", "run-1", "token-1"
    )
    stale = utc_now() - dt.timedelta(minutes=1)
    await _sql(
        store,
        "UPDATE assistant_generations SET updated_at = :old WHERE session_id = :sid",
        {"old": time_ptr(stale), "sid": "dead-chat"},
    )
    await a.record_assistant_generation_workspace_lease(
        11, "dead-chat", "dead", "run-1", "token-1"
    )
    peek = await a.peek_assistant_generation(11, "dead-chat")
    assert peek is not None and peek.updated_at is not None
    assert utc_now() - peek.updated_at > dt.timedelta(seconds=50)
    states = await a.assistant_generation_statuses(11, ["dead-chat"])
    assert states["dead-chat"].stale is True
    assert states["dead-chat"].status == "interrupted"
    reaped, lease = await a.reap_assistant_generation(11, "dead-chat")
    assert reaped is not None and reaped.status == "interrupted"
    assert lease == AssistantGenerationLease(run_id="run-1", token="token-1")
    states = await a.assistant_generation_statuses(11, ["dead-chat"])
    assert states["dead-chat"].stale is False
    _, second_lease = await a.reap_assistant_generation(11, "dead-chat")
    assert second_lease is None

    next_g = models.AssistantGeneration(
        id="next", session_id="dead-chat", user_id=11, status="running"
    )
    await a.begin_assistant_generation(next_g)
    await a.record_assistant_generation_workspace_lease(
        12, "dead-chat", "next", "run-1", "intruder"
    )
    await _sql(
        store,
        "UPDATE assistant_generations SET updated_at = :old WHERE session_id = :sid",
        {"old": time_ptr(stale), "sid": "dead-chat"},
    )
    _, lease = await a.reap_assistant_generation(11, "dead-chat")
    assert lease == AssistantGenerationLease()


async def test_record_lease_only_on_running_turn(store) -> None:
    a = _assistant(store)
    first = models.AssistantGeneration(
        id="first", session_id="fenced-chat", user_id=11, status="running"
    )
    await a.begin_assistant_generation(first)
    await a.record_assistant_generation_workspace_lease(
        11, "fenced-chat", "other-turn", "run-1", "stray"
    )
    row = await _fetch_one(
        store,
        "SELECT workspace_run_id, workspace_lease FROM assistant_generations "
        "WHERE session_id = :sid",
        {"sid": "fenced-chat"},
    )
    assert row is not None
    assert tuple(row._mapping) == ("", "") or (
        row._mapping["workspace_run_id"] == ""
        and row._mapping["workspace_lease"] == ""
    )
    first.status = "completed"
    await a.checkpoint_assistant_generation(first)
    await a.record_assistant_generation_workspace_lease(
        11, "fenced-chat", "first", "run-1", "late"
    )
    row = await _fetch_one(
        store,
        "SELECT workspace_run_id, workspace_lease FROM assistant_generations "
        "WHERE session_id = :sid",
        {"sid": "fenced-chat"},
    )
    assert row is not None
    assert row._mapping["workspace_run_id"] == ""
    assert row._mapping["workspace_lease"] == ""
    next_g = models.AssistantGeneration(
        id="next", session_id="fenced-chat", user_id=11, status="running"
    )
    await a.begin_assistant_generation(next_g)
    await a.record_assistant_generation_workspace_lease(
        11, "fenced-chat", "next", "run-2", "own"
    )
    await _sql(
        store,
        "UPDATE assistant_generations SET updated_at = :old WHERE session_id = :sid",
        {"old": time_ptr(utc_now() - dt.timedelta(minutes=1)), "sid": "fenced-chat"},
    )
    _, lease = await a.reap_assistant_generation(11, "fenced-chat")
    assert lease == AssistantGenerationLease(run_id="run-2", token="own")


async def test_generation_statuses_and_completed_small_response(store) -> None:
    a = _assistant(store)
    await a.put_assistant_session(11, models.AssistantSession(id="chat", title="chat"))
    g = models.AssistantGeneration(id="one", session_id="chat", user_id=11, status="running")
    await a.begin_assistant_generation(g)
    states = await a.assistant_generation_statuses(11, ["chat"])
    assert states["chat"].id == "one"
    assert states["chat"].status == "running"
    assert states["chat"].finished_at is None
    assert states["chat"].seen is False
    assert await a.assistant_generation_statuses(11, []) == {}
    g.events = [
        models.AssistantGenerationEvent(
            sequence=1, data={"kind": "status", "text": "hi"}
        )
    ]
    g.stream = models.AssistantStreamSnapshot(sequence=2, answer="answer")
    g.reply = {"role": "assistant", "content": "done"}
    g.status = "completed"
    await a.checkpoint_assistant_generation(g)
    done, session_updated = await a.completed_assistant_generation(11, "chat", "one")
    assert done is not None
    assert done.status == "completed"
    assert done.events == []
    assert done.stream is None
    assert done.reply is None
    assert session_updated is not None
    assert await a.completed_assistant_generation(11, "chat", "other") == (None, None)
    assert await a.completed_assistant_generation(12, "chat", "one") == (None, None)
    states = await a.assistant_generation_statuses(11, ["chat"])
    assert states["chat"].status == "completed"
    assert states["chat"].finished_at is not None
    assert states["chat"].seen is False


async def test_generation_begin_with_pending_session_and_rejection(store) -> None:
    a = _assistant(store)
    owner = 41
    session = models.AssistantSession(
        id="draft-machine",
        execution_target=models.AssistantExecutionTarget(pool="cloud"),
    )
    await a.put_assistant_session(owner, session)
    saved = await a.assistant_session(owner, session.id)
    assert saved is not None and not saved.execution_target_locked
    saved.messages = [_msg("user", "first turn")]
    g = models.AssistantGeneration(id="first", session_id=saved.id, user_id=owner)
    await a.begin_assistant_generation(g, saved)
    after = await a.assistant_session(owner, saved.id)
    assert after is not None
    assert after.execution_target_locked
    assert after.execution_target is not None
    assert after.execution_target.pool == "cloud"
    # A stale pending transcript or changed issue is rejected.
    stale = copy.deepcopy(saved)
    stale.id = "missing-pending"
    bad = copy.deepcopy(stale)
    bad.issue_id = "other-issue"
    with pytest.raises(ValueError, match="关联需求已更新"):
        await a.begin_assistant_generation(
            models.AssistantGeneration(
                id="bad-issue", session_id=bad.id, user_id=owner
            ),
            bad,
        )
    bad2 = copy.deepcopy(saved)
    bad2.messages = [_msg("user", "edited")]
    with pytest.raises(ValueError, match="会话已更新，请重新打开后发送"):
        await a.begin_assistant_generation(
            models.AssistantGeneration(
                id="bad-messages", session_id=bad2.id, user_id=owner
            ),
            bad2,
        )
    other_user = models.AssistantGeneration(
        id="intruder", session_id=saved.id, user_id=99, status="running"
    )
    with pytest.raises(ValueError, match="无权访问会话"):
        await a.begin_assistant_generation(other_user)


async def test_native_approval_lifecycle_and_exact_actor(store) -> None:
    a = _assistant(store)
    session_id = "approval-session"
    await a.put_assistant_session(41, models.AssistantSession(id=session_id))
    g = models.AssistantGeneration(
        id="g-approval", session_id=session_id, user_id=41, status="running"
    )
    await a.begin_assistant_generation(g)
    item = models.AssistantNativeApproval(
        id="a1",
        actor_id=42,
        generation_id=g.id,
        tool="Bash",
        input={"command": "printf approved"},
    )
    await a.create_native_approval(41, session_id, "phase", item)
    with pytest.raises(ValueError, match="审批已失效或不属于当前发起人"):
        await a.decide_native_approval(41, 41, session_id, item.id, "allow")
    await a.decide_native_approval(41, 42, session_id, item.id, "allow")
    with pytest.raises(ValueError, match="审批已作出不同决定"):
        await a.decide_native_approval(41, 42, session_id, item.id, "deny")
    got = await a.native_approval(41, session_id, item.id)
    assert got is not None and got.decision == "allow"
    assert got.input is None
    assert got.input_digest != ""
    item2 = copy.deepcopy(item)
    item2.id = "a2"
    item2.input = json.dumps({"command": "printf second"})
    await a.create_native_approval(41, session_id, "phase", item2)
    pending = await a.pending_native_approvals(41, session_id)
    assert [entry.id for entry in pending] == ["a2"]
    await a.cancel_assistant_generation(41, session_id, g.id)
    assert await a.pending_native_approvals(41, session_id) == []
    with pytest.raises(ValueError, match="本轮已结束，审批已失效"):
        await a.decide_native_approval(41, 42, session_id, item2.id, "allow")
    item3 = copy.deepcopy(item)
    item3.id = "a3"
    item3.generation_id = ""
    with pytest.raises(ValueError, match="原生工具审批参数无效"):
        await a.create_native_approval(41, session_id, "phase", item3)
    bad_input = copy.deepcopy(item)
    bad_input.id = "a4"
    bad_input.input = "{not json"
    with pytest.raises(ValueError, match="原生工具审批参数无效"):
        await a.create_native_approval(41, session_id, "phase", bad_input)
    with pytest.raises(ValueError, match="无效审批结果"):
        await a.decide_native_approval(41, 42, session_id, item.id, "maybe")


async def test_native_approvals_survive_checkpoints_and_are_private(store) -> None:
    a = _assistant(store)
    table = await _fetch_one(
        store,
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name = 'assistant_native_approvals'",
    )
    assert table is None
    started = utc_now() - dt.timedelta(hours=24)
    g = models.AssistantGeneration(
        id="approval-generation",
        session_id="approval-control",
        user_id=41,
        actor_id=42,
        status="running",
        started_at=started,
    )
    await a.begin_assistant_generation(g)
    item = models.AssistantNativeApproval(
        id="exact-one",
        generation_id=g.id,
        actor_id=42,
        tool="Bash",
        input='{"command":"printf private-argument"}',
    )
    await a.create_native_approval(41, g.session_id, "phase-a", item)
    await a.decide_native_approval(41, 42, g.session_id, item.id, "allow")
    g.events = [
        models.AssistantGenerationEvent(sequence=1, data={"kind": "thinking"})
    ]
    await a.checkpoint_assistant_generation(g)
    await a.create_native_approval(41, g.session_id, "phase-a", item)
    got = await a.native_approval(41, g.session_id, item.id)
    assert got is not None and got.decision == "allow"
    visible = await a.assistant_generation(41, g.session_id)
    assert visible is not None
    raw = json.dumps(visible.to_wire(), ensure_ascii=False)
    assert "private-argument" not in raw
    assert "nativeApprovals" not in raw
    assert "steeringClosed" not in raw
    changed = copy.deepcopy(item)
    changed.input = '{"command":"different"}'
    with pytest.raises(ValueError, match="审批调用标识已被其他操作使用"):
        await a.create_native_approval(41, g.session_id, "phase-a", changed)
    with pytest.raises(ValueError, match="审批调用标识已被其他操作使用"):
        await a.create_native_approval(41, g.session_id, "phase-b", item)
    item2 = copy.deepcopy(item)
    item2.id = "exact-two"
    await a.create_native_approval(41, g.session_id, "phase-b", item2)
    await a.decide_native_approval(41, 42, g.session_id, item2.id, "deny")
    await a.release_native_approvals(41, g.session_id, g.id, "phase-a")
    assert await a.native_approval(41, g.session_id, "exact-one") is None
    pending = await a.pending_native_approvals(41, g.session_id)
    assert pending == []
    assert await a.native_approval(41, g.session_id, "exact-two") is not None
    await a.release_native_approval(41, g.session_id, g.id, "phase-b", "exact-two")
    assert await a.native_approval(41, g.session_id, "exact-two") is None
    g.status = "completed"
    await a.checkpoint_assistant_generation(g)
    stored = await _payload(store, g.session_id)
    assert stored.get("nativeApprovals", []) == []
    assert stored.get("steeringClosed", False) is False


async def test_native_approval_traffic_cannot_revive_dead_generation(store) -> None:
    a = _assistant(store)
    g = models.AssistantGeneration(
        id="dead-worker",
        session_id="dead-approval",
        user_id=41,
        status="running",
    )
    await a.begin_assistant_generation(g)
    item = models.AssistantNativeApproval(
        id="waiting",
        generation_id=g.id,
        actor_id=41,
        tool="Write",
        input="{}",
    )
    await a.create_native_approval(41, g.session_id, "phase", item)
    await _sql(
        store,
        "UPDATE assistant_generations SET updated_at = :old WHERE session_id = :sid",
        {"old": time_ptr(utc_now() - dt.timedelta(minutes=1)), "sid": g.session_id},
    )
    assert await a.pending_native_approvals(41, g.session_id) == []
    with pytest.raises(ValueError, match="本轮已结束，审批已失效"):
        await a.decide_native_approval(41, 41, g.session_id, item.id, "allow")
    new_item = copy.deepcopy(item)
    new_item.id = "new"
    with pytest.raises(ValueError, match="本轮已结束，审批已失效"):
        await a.create_native_approval(41, g.session_id, "phase", new_item)


async def test_reply_writer_rejects_cancelled_and_replaced_turns(store) -> None:
    a = _assistant(store)
    owner = 91
    session = models.AssistantSession(id="reply-chat", title="reply", messages=[
        _msg("user", "原始用户消息")
    ])
    await a.put_assistant_session(owner, session)
    stored = await a.assistant_session(owner, session.id)
    assert stored is not None
    first = models.AssistantGeneration(
        id="old-writer", session_id=session.id, user_id=owner, actor_id=92, status="running"
    )
    await a.begin_assistant_generation(first, stored)
    reply = copy.deepcopy(stored)
    reply.messages = [*stored.messages, _msg("assistant", "旧回复")]
    await a.cancel_assistant_generation(owner, session.id, first.id)
    with pytest.raises(ValueError, match="会话生成已取消或被替代"):
        await a.put_assistant_generation_reply(owner, first.id, reply)
    first.status = "interrupted"
    await a.checkpoint_assistant_generation(first)
    next_session = copy.deepcopy(stored)
    next_session.messages = [*stored.messages, _msg("user", "新发言")]
    second = models.AssistantGeneration(
        id="new-writer", session_id=session.id, user_id=owner, actor_id=93, status="running"
    )
    await a.begin_assistant_generation(second, next_session)
    with pytest.raises(ValueError):
        await a.put_assistant_generation_reply(owner, first.id, reply)
    current = await a.assistant_session(owner, session.id)
    assert current is not None and len(current.messages) == 2
    assert current.messages[1].content == "新发言"
    reply.messages = [*next_session.messages, _msg("assistant", "新回复")]
    await a.put_assistant_generation_reply(owner, second.id, reply)
    current = await a.assistant_session(owner, session.id)
    assert current is not None and len(current.messages) == 3
    assert current.messages[2].content == "新回复"
    # The stopped owner may still commit while cancel is merely requested.
    await a.cancel_assistant_generation(owner, session.id, second.id)
    with pytest.raises(ValueError, match="会话生成已取消或被替代"):
        await a.put_assistant_generation_reply(owner, second.id, reply)
    await a.commit_assistant_transcript(owner, second.id, reply)
    current = await a.assistant_session(owner, session.id)
    assert current is not None and len(current.messages) == 3
    # Transcript rewrites cannot drop an earlier message.
    second.status = "cancelled"
    await a.checkpoint_assistant_generation(second)
    third = models.AssistantGeneration(
        id="third-writer", session_id=session.id, user_id=owner, status="running"
    )
    await a.begin_assistant_generation(third, reply)
    shrunk = copy.deepcopy(reply)
    shrunk.messages = [_msg("assistant", "replaced")]
    with pytest.raises(ValueError, match="会话已更新，请重新打开"):
        await a.put_assistant_generation_reply(owner, third.id, shrunk)


async def test_append_unfinished_reply_checks_owner_and_tail(store) -> None:
    a = _assistant(store)
    owner = 51
    session = models.AssistantSession(id="unfinished-chat", title="unfinished")
    await a.put_assistant_session(owner, session)
    stored = await a.assistant_session(owner, session.id)
    assert stored is not None
    stored.messages = [_msg("user", "question")]
    g = models.AssistantGeneration(
        id="unfinished-gen", session_id=session.id, user_id=owner, status="running"
    )
    await a.begin_assistant_generation(g, stored)
    message = models.AssistantMessage(
        role="assistant", content="partial", unfinished="stopped"
    )
    assert await a.append_unfinished_assistant_reply(owner, session.id, "", 1, message) is False
    assert await a.append_unfinished_assistant_reply(owner, session.id, g.id, 0, message) is False
    assert await a.append_unfinished_assistant_reply(owner, session.id, "other", 1, message) is False
    assert await a.append_unfinished_assistant_reply(owner, session.id, g.id, 2, message) is False
    assert await a.append_unfinished_assistant_reply(owner, session.id, g.id, 1, message) is True
    after = await a.assistant_session(owner, session.id)
    assert after is not None and len(after.messages) == 2
    assert after.messages[1].content == "partial"
    assert after.messages[1].unfinished == "stopped"
    with pytest.raises(LookupError):
        await a.append_unfinished_assistant_reply(owner + 1, session.id, g.id, 1, message)
    # A retry after the tail moved is a no-op.
    assert await a.append_unfinished_assistant_reply(owner, session.id, g.id, 1, message) is False


async def test_session_save_if_unchanged_and_running_generation_block(store) -> None:
    a = _assistant(store)
    owner = 61
    session = models.AssistantSession(id="proposal-chat", title="proposal")
    await a.put_assistant_session(owner, session)
    expected = await a.assistant_session(owner, session.id)
    assert expected is not None
    next_session = copy.deepcopy(expected)
    next_session.messages = [_msg("user", "accepted proposal")]
    await a.put_assistant_session_if_unchanged(owner, next_session, expected)
    stored = await a.assistant_session(owner, session.id)
    assert stored is not None and len(stored.messages) == 1
    with pytest.raises(ValueError, match="会话已更新，请重新打开"):
        await a.put_assistant_session_if_unchanged(owner, next_session, expected)
    fresh = await a.assistant_session(owner, session.id)
    assert fresh is not None
    g = models.AssistantGeneration(
        id="proposal-run", session_id=session.id, user_id=owner, status="running"
    )
    await a.begin_assistant_generation(g)
    edited = copy.deepcopy(fresh)
    edited.messages = [*fresh.messages, _msg("user", "second")]
    with pytest.raises(ValueError, match="生成期间不能改写会话"):
        await a.put_assistant_session_if_unchanged(owner, edited, fresh)
    with pytest.raises(LookupError):
        missing = copy.deepcopy(edited)
        missing.id = "missing-proposal"
        await a.put_assistant_session_if_unchanged(owner, missing, fresh)


async def test_runtime_mode_fence_and_errors(store) -> None:
    a = _assistant(store)
    owner = 41
    session = models.AssistantSession(
        id="mode-fence", project_id="proj", workspace_run_id="workspace"
    )
    await a.put_assistant_session(owner, session)
    g = models.AssistantGeneration(
        id="generation", session_id=session.id, user_id=owner, status="running"
    )
    await a.begin_assistant_generation(g)
    with pytest.raises(ValueError, match="请先停止当前生成再切换模式"):
        await a.set_assistant_runtime_mode(owner, session.id, "proj", "workspace")
    await a.set_assistant_runtime_mode(owner, session.id, "proj", "workspace", g.id)
    stored = await a.assistant_session(owner, session.id)
    assert stored is not None and stored.runtime_mode == "workspace"
    await a.cancel_assistant_generation(owner, session.id, g.id)
    with pytest.raises(ValueError, match="请先停止当前生成再切换模式"):
        await a.set_assistant_runtime_mode(owner, session.id, "proj", "platform", g.id)
    with pytest.raises(ValueError, match="无效的会话模式"):
        await a.set_assistant_runtime_mode(owner, session.id, "proj", "other")
    g.status = "cancelled"
    await a.checkpoint_assistant_generation(g)
    with pytest.raises(AssistantSessionProjectChangedError):
        await a.set_assistant_runtime_mode(owner, session.id, "other", "platform")
    await a.set_assistant_runtime_mode(owner, session.id, " proj ", "platform")
    stored = await a.assistant_session(owner, session.id)
    assert stored is not None and stored.runtime_mode == "platform"
    no_workspace = models.AssistantSession(id="no-workspace", project_id="proj")
    await a.put_assistant_session(owner, no_workspace)
    with pytest.raises(ValueError, match="请先打开工作区"):
        await a.set_assistant_runtime_mode(owner, no_workspace.id, "proj", "workspace")
    with pytest.raises(LookupError):
        await a.set_assistant_runtime_mode(owner, "missing-mode", "proj", "platform")


async def test_diagnostics_checkpoint_upsert_and_heartbeat(store) -> None:
    a = _assistant(store)
    owner = 21
    await a.put_assistant_session(owner, models.AssistantSession(id="upsert-session"))
    g = models.AssistantGeneration(
        id="upsert-turn",
        session_id="upsert-session",
        user_id=owner,
        status="running",
        started_at=utc_now(),
    )
    await a.begin_assistant_generation(g)
    report = runtime.initial_generation_diagnostics(g)
    report.attempts = [models.AssistantCLIAttempt(id="upsert-turn/1", engine="codex")]
    await a.checkpoint_assistant_generation(g, report)
    await a.checkpoint_assistant_generation(g, report)
    row = await _fetch_one(
        store,
        "SELECT payload, updated_at FROM assistant_diagnostics "
        "WHERE generation_id = :gid",
        {"gid": g.id},
    )
    assert row is not None
    before_payload = row._mapping["payload"]
    count = await _fetch_one(
        store,
        "SELECT COUNT(*) AS total FROM assistant_diagnostics "
        "WHERE generation_id = :gid",
        {"gid": g.id},
    )
    assert count is not None and count._mapping["total"] == 1
    await a.heartbeat_assistant_generation(g)
    after = await _fetch_one(
        store,
        "SELECT payload, updated_at FROM assistant_diagnostics "
        "WHERE generation_id = :gid",
        {"gid": g.id},
    )
    assert after is not None and after._mapping["payload"] == before_payload
    stored = await a.assistant_diagnostics(owner, g.session_id, g.id)
    assert stored is not None
    assert stored.status == "running"
    assert len(stored.attempts) == 1
    assert stored.last_checkpoint_at is not None
    g.status = "completed"
    await a.heartbeat_assistant_generation(g)
    with pytest.raises(ValueError, match="生成状态已变化"):
        await a.heartbeat_assistant_generation(g)


async def test_diagnostics_survive_retry_and_delete_with_session(store) -> None:
    a = _assistant(store)
    owner = 11
    await a.put_assistant_session(
        owner, models.AssistantSession(id="diagnostic-history")
    )
    g = models.AssistantGeneration(
        id="first-diagnostic",
        session_id="diagnostic-history",
        user_id=owner,
        status="running",
        started_at=utc_now(),
    )
    await a.begin_assistant_generation(g)
    g.status = "failed"
    g.failure = models.AssistantFailure(code="NETWORK_ERROR", message="网络连接中断")
    report = runtime.initial_generation_diagnostics(g)
    report.error = "connection reset"
    report.attempts = [
        models.AssistantCLIAttempt(id="first/1", engine="codebuddy")
    ]
    await a.checkpoint_assistant_generation(g, report)
    first = copy.deepcopy(g)
    g.id, g.status, g.failure = "second-diagnostic", "running", None
    await a.begin_assistant_generation(g)
    with pytest.raises(ValueError, match="生成状态已变化"):
        await a.checkpoint_assistant_generation(first, report)
    stored = await a.assistant_diagnostics(owner, g.session_id, first.id)
    assert stored is not None
    assert stored.status == "failed"
    assert stored.failure is not None and stored.failure.code == "NETWORK_ERROR"
    assert len(stored.attempts) == 1
    assert stored.error == "connection reset"
    assert await a.assistant_diagnostics(owner + 1, g.session_id, first.id) is None
    assert await a.assistant_diagnostics(owner, "wrong-session", first.id) is None
    g.status = "completed"
    await a.checkpoint_assistant_generation(g)
    await a.delete_assistant_session(owner, g.session_id)
    assert await a.assistant_diagnostics(owner, g.session_id, first.id) is None


async def test_diagnostics_stale_running_turns_refresh_to_checkpoint_lost(store) -> None:
    a = _assistant(store)
    owner = 12
    await a.put_assistant_session(
        owner, models.AssistantSession(id="stale-diag-session")
    )
    started = utc_now() - dt.timedelta(minutes=2)
    g = models.AssistantGeneration(
        id="stale-turn-1",
        session_id="stale-diag-session",
        user_id=owner,
        status="running",
        started_at=started,
    )
    await a.begin_assistant_generation(g)
    partial = models.AssistantDiagnostics(
        version=2,
        generation_id=g.id,
        session_id=g.session_id,
        status="running",
        started_at=started,
        environment=models.AssistantDiagnosticEnvironment(
            platform_version="test", instance_id="api-crashed"
        ),
        attempts=[
            models.AssistantCLIAttempt(
                id="stale-turn-1/1",
                engine="codex",
                cli_version="0.163.0",
                status="running",
                process=models.AssistantDiagnosticProcess(pid=99, state="running"),
            )
        ],
        tools=[
            models.AssistantDiagnosticTool(
                id="gateway/1",
                source="gateway",
                name="tapd__bugs_list",
                status="running",
                started_at=started,
            )
        ],
    )
    await a.checkpoint_assistant_generation(g, partial)
    expired = utc_now() - dt.timedelta(minutes=1)
    await _sql(
        store,
        "UPDATE assistant_generations SET updated_at = :old WHERE session_id = :sid",
        {"old": time_ptr(expired), "sid": g.session_id},
    )
    await _sql(
        store,
        "UPDATE assistant_diagnostics SET updated_at = :old WHERE generation_id = :gid",
        {"old": time_ptr(expired), "gid": g.id},
    )
    got_gen = await a.assistant_generation(owner, g.session_id)
    assert got_gen is not None and got_gen.status == "interrupted"
    report = await a.assistant_diagnostics(owner, g.session_id, g.id)
    assert report is not None
    assert report.status == "interrupted"
    assert report.termination is not None
    assert report.termination.code == "CHECKPOINT_LOST"
    assert report.termination.source == "platform"
    assert len(report.tools) == 1 and report.tools[0].status == "unfinished"
    assert report.assessment is not None
    assert report.last_checkpoint_at is not None
    assert any(event.code == "CHECKPOINT_LOST" for event in report.timeline)


async def test_diagnostics_read_refreshes_stale_running_report(store) -> None:
    a = _assistant(store)
    owner = 21
    await a.put_assistant_session(owner, models.AssistantSession(id="diag-read"))
    g = models.AssistantGeneration(
        id="diag-read-1",
        session_id="diag-read",
        user_id=owner,
        status="running",
        started_at=utc_now(),
    )
    await a.begin_assistant_generation(g)
    report = models.AssistantDiagnostics(
        version=2,
        generation_id=g.id,
        session_id=g.session_id,
        status="running",
        started_at=g.started_at,
        attempts=[
            models.AssistantCLIAttempt(
                id=g.id + "/1",
                cli_version="1",
                process=models.AssistantDiagnosticProcess(pid=5, state="running"),
            )
        ],
    )
    await a.checkpoint_assistant_generation(g, report)
    fresh = await a.assistant_diagnostics(owner, g.session_id, g.id)
    assert fresh is not None
    assert fresh.status == "running"
    assert fresh.termination is None and fresh.failure is None
    assert fresh.assessment is not None and fresh.assessment.outcome == "pending"
    stale = utc_now() - dt.timedelta(seconds=46)
    minimal = models.AssistantDiagnostics(
        version=2,
        generation_id=g.id,
        session_id=g.session_id,
        status="running",
        started_at=g.started_at,
    )
    await _sql(
        store,
        "UPDATE assistant_diagnostics SET payload = :payload, updated_at = :updated "
        "WHERE generation_id = :gid",
        {"payload": json_text(minimal), "updated": time_ptr(stale), "gid": g.id},
    )
    got = await a.assistant_diagnostics(owner, g.session_id, g.id)
    assert got is not None
    assert got.status == "interrupted"
    assert got.termination is not None
    assert got.termination.code == "CHECKPOINT_LOST"
    assert got.termination.source == "platform"
    assert got.failure is not None
    assert got.failure.code == "EXECUTION_INTERRUPTED"
    assert got.failure.phase == "server"
    assert got.last_checkpoint_at is not None
    assert abs((got.last_checkpoint_at - stale).total_seconds()) <= 1
    assert got.assessment is not None
    assert got.assessment.outcome == "termination_recorded"
    kept = (utc_now() - dt.timedelta(minutes=10)).replace(microsecond=0)
    original = models.AssistantDiagnostics(
        version=2,
        generation_id=g.id,
        session_id=g.session_id,
        status="running",
        last_checkpoint_at=kept,
        termination=models.AssistantDiagnosticTermination(
            code="USER_STEER", message="用户改了方向"
        ),
        failure=models.AssistantFailure(code="NETWORK_ERROR", message="网络连接中断"),
    )
    await _sql(
        store,
        "UPDATE assistant_diagnostics SET payload = :payload, updated_at = :updated "
        "WHERE generation_id = :gid",
        {"payload": json_text(original), "updated": time_ptr(stale), "gid": g.id},
    )
    got = await a.assistant_diagnostics(owner, g.session_id, g.id)
    assert got is not None
    assert got.status == "interrupted"
    assert got.termination is not None and got.termination.code == "USER_STEER"
    assert got.failure is not None and got.failure.code == "NETWORK_ERROR"
    assert got.last_checkpoint_at == kept
    await _sql(
        store,
        "UPDATE assistant_diagnostics SET payload = :payload WHERE generation_id = :gid",
        {"payload": "{not json", "gid": g.id},
    )
    assert await a.assistant_diagnostics(owner, g.session_id, g.id) is None


async def test_diagnostics_owner_corrupt_payload_returns_none(store) -> None:
    a = _assistant(store)
    await _sql(
        store,
        "INSERT INTO assistant_diagnostics "
        "(generation_id, session_id, user_id, payload, updated_at) "
        "VALUES (:gid, :sid, :uid, :payload, :updated)",
        {
            "gid": "diag-corrupt",
            "sid": "diag-session",
            "uid": 5,
            "payload": "{not json",
            "updated": time_ptr(utc_now()),
        },
    )
    assert await a.assistant_diagnostics(5, "diag-session", "diag-corrupt") is None
    assert await a.assistant_diagnostics(6, "diag-session", "diag-corrupt") is None
    await _sql(
        store,
        "UPDATE assistant_diagnostics SET payload = :payload WHERE generation_id = :gid",
        {"payload": json_text(models.AssistantDiagnostics(version=2, status="completed")), "gid": "diag-corrupt"},
    )
    got = await a.assistant_diagnostics(5, "diag-session", "diag-corrupt")
    assert got is not None and got.status == "completed"


async def test_preferences_and_memory(store) -> None:
    a = _assistant(store)
    user_id = 801036
    default = await a.assistant_preferences(user_id)
    assert default.steer_on_send is False
    assert default.workspace_driver == ""
    assert default.skills == []
    assert await a.assistant_preferences(0) == models.AssistantPreferences()
    for immediate in (True, False):
        saved = await a.put_assistant_preferences(
            user_id,
            models.AssistantPreferences(
                steer_on_send=immediate, instructions="keep this rule"
            ),
        )
        assert saved.steer_on_send is immediate
        assert (await a.assistant_preferences(user_id)).steer_on_send is immediate
        assert saved.instructions == "keep this rule"
        assert (await a.assistant_preferences(user_id + 1)).steer_on_send is False
    with pytest.raises(ValueError, match="user id is required"):
        await a.put_assistant_memory(0, "x")
    with pytest.raises(ValueError, match="memory is turned off"):
        await a.put_assistant_memory(user_id, "too early")

    memory_user = 801457
    saved = await a.put_assistant_preferences(
        memory_user,
        models.AssistantPreferences(
            skills=["a", "b"],
            memory_enabled=True,
            memory=" 用 Go ",
            instructions="keep",
        ),
    )
    assert len(saved.skills) == 2 and saved.skills[1] == "b"
    assert saved.memory_enabled and saved.memory == "用 Go"
    await a.put_assistant_memory(memory_user, " 提交信息用英文 ")
    got = await a.assistant_preferences(memory_user)
    assert got.memory == "提交信息用英文"
    assert got.instructions == "keep"
    assert len(got.skills) == 2
    stale = copy.deepcopy(saved)
    stale.instructions = "changed"
    stale.skills = []
    stale.memory = "stale memory"
    await a.save_assistant_preferences(
        memory_user,
        stale,
        AssistantPreferencesKeep(skills=True, memory_enabled=True, memory=True),
    )
    got = await a.assistant_preferences(memory_user)
    assert got.memory == "提交信息用英文"
    assert got.instructions == "changed"
    assert len(got.skills) == 2
    assert got.memory_enabled

    fresh = memory_user + 10
    await a.save_assistant_preferences(
        fresh,
        models.AssistantPreferences(
            memory_enabled=True, memory="first", instructions="new row"
        ),
        AssistantPreferencesKeep(memory=True),
    )
    got = await a.assistant_preferences(fresh)
    assert got.memory == "first" and got.instructions == "new row"
    assert got.memory_enabled

    await a.put_assistant_preferences(
        memory_user, models.AssistantPreferences(memory="first")
    )
    got = await a.assistant_preferences(memory_user)
    assert got.skills == [] and not got.memory_enabled
    with pytest.raises(ValueError, match="memory is turned off"):
        await a.put_assistant_memory(memory_user, "after off")

    driver_saved = await a.put_assistant_preferences(
        801042,
        models.AssistantPreferences(workspace_driver=" native ", steer_on_send=True),
    )
    assert driver_saved.workspace_driver == "native"
    assert driver_saved.steer_on_send
    assert (await a.assistant_preferences(801043)).workspace_driver == ""


async def test_preferences_approval_review_api_round_trip(store) -> None:
    a = _assistant(store)
    user_id = 801500
    saved = await a.put_assistant_preferences(
        user_id,
        models.AssistantPreferences(
            approval_review_mode="api",
            approval_review_model=" gpt-4.1-mini ",
            approval_review_api=models.ApprovalReviewAPIConfig(
                protocol=" chat ",
                base_url=" https://gateway.example.com/v1 ",
                model=" gpt-4.1-mini ",
                api_key=" sk-secret ",
            ),
        ),
    )
    assert saved.approval_review_mode == "api"
    assert saved.approval_review_model == "gpt-4.1-mini"
    assert saved.approval_review_api is not None
    api = saved.approval_review_api
    assert api.protocol == "chat"
    assert api.base_url == "https://gateway.example.com/v1"
    assert api.model == "gpt-4.1-mini"
    assert api.api_key == "sk-secret"
    assert api.api_key_configured is True
    assert api.api_key_clear is False
    raw = await _fetch_one(
        store,
        "SELECT approval_review_api_json FROM assistant_preferences WHERE user_id = :uid",
        {"uid": user_id},
    )
    assert raw is not None
    stored_api = json.loads(raw._mapping["approval_review_api_json"])
    assert stored_api == {
        "protocol": "chat",
        "baseUrl": "https://gateway.example.com/v1",
        "model": "gpt-4.1-mini",
        "apiKey": "sk-secret",
    }
    # Legacy row without a mode follows the saved model.
    await _sql(
        store,
        "UPDATE assistant_preferences SET approval_review_mode = '' "
        "WHERE user_id = :uid",
        {"uid": user_id},
    )
    got = await a.assistant_preferences(user_id)
    assert got.approval_review_mode == "cli"


async def test_session_reads_follow_latest_reply(store) -> None:
    a = _assistant(store)
    await a.put_assistant_session(11, models.AssistantSession(id="chat", title="chat"))

    async def state(reader: int):
        return (await a.assistant_generation_statuses(reader, ["chat"]))["chat"]

    async def finish(g: models.AssistantGeneration) -> None:
        await a.begin_assistant_generation(g)
        got = await state(11)
        assert got.id == g.id
        assert got.status == "running"
        assert got.finished_at is None
        assert got.seen is False
        g.status = "completed"
        await a.checkpoint_assistant_generation(g)
        got = await state(11)
        assert got.status == "completed"
        assert got.finished_at is not None
        assert got.seen is False

    await finish(
        models.AssistantGeneration(
            id="one", session_id="chat", user_id=11, status="running"
        )
    )
    assert await a.mark_assistant_session_read(11, 11, "chat", "other") is False
    with pytest.raises(AssistantReplyNotFoundError):
        await a.mark_assistant_session_read(12, 12, "chat", "one")
    assert await a.mark_assistant_session_read(11, 11, "chat", "one") is True
    assert (await state(11)).seen is True
    assert (await state(12)).seen is False
    await finish(
        models.AssistantGeneration(
            id="two", session_id="chat", user_id=11, status="running"
        )
    )
    assert await a.mark_assistant_session_read(11, 11, "chat", "one") is False
    assert (await state(11)).seen is False
    assert await a.mark_assistant_session_read(11, 11, "chat", "two") is True
    assert (await state(11)).seen is True
    with pytest.raises(AssistantReplyNotFoundError):
        await a.mark_assistant_session_read(11, 11, "missing", "two")
    with pytest.raises(AssistantReplyNotFoundError):
        await a.mark_assistant_session_read(0, 11, "chat", "two")
    with pytest.raises(AssistantReplyNotFoundError):
        await a.mark_assistant_session_read(11, 11, "chat", "  ")
    await _sql(
        store,
        "UPDATE assistant_generations SET finished_at = NULL WHERE session_id = :sid",
        {"sid": "chat"},
    )
    assert (await state(12)).finished_at is None
    await a.delete_assistant_session(11, "chat")
    left = await _fetch_one(
        store,
        "SELECT COUNT(*) AS total FROM assistant_session_reads WHERE session_id = :sid",
        {"sid": "chat"},
    )
    assert left is not None and left._mapping["total"] == 0


async def test_checkpoint_clears_approvals_and_steer_metadata_on_cancel(store) -> None:
    a = _assistant(store)
    g = models.AssistantGeneration(
        id="meta-gen", session_id="meta-chat", user_id=31, status="running"
    )
    await a.begin_assistant_generation(g)
    item = models.AssistantNativeApproval(
        id="meta-approval",
        generation_id=g.id,
        actor_id=31,
        tool="Write",
        input={"path": "a.txt"},
    )
    await a.create_native_approval(31, g.session_id, "phase", item)
    await a.cancel_assistant_generation(31, g.session_id, g.id)
    g.events = [models.AssistantGenerationEvent(sequence=1, data={"kind": "status"})]
    await a.checkpoint_assistant_generation(g)
    saved = await a.peek_assistant_generation(31, g.session_id)
    assert saved is not None and saved.cancel_requested
    await a.checkpoint_assistant_generation(saved)
    cancelled = copy.deepcopy(saved)
    cancelled.status = "cancelled"
    await a.checkpoint_assistant_generation(cancelled)
    assert await a.native_approval(31, g.session_id, item.id) is None
    stored = await _payload(store, g.session_id)
    assert "nativeApprovals" not in stored
    # Steer survives a running checkpoint that carries no steer.
    g2 = models.AssistantGeneration(
        id="meta-gen-2", session_id="meta-chat", user_id=31, status="running"
    )
    with pytest.raises(ValueError, match="生成状态已变化"):
        await a.checkpoint_assistant_generation(
            cancelled, runtime.initial_generation_diagnostics(cancelled)
        )
    await a.begin_assistant_generation(g2)
    steer = models.AssistantSteer(content="go left", trigger_id="t1")
    await a.steer_assistant_generation(31, g2.session_id, g2.id, steer)
    plain = models.AssistantGeneration(
        id=g2.id, session_id=g2.session_id, user_id=31, status="running"
    )
    await a.checkpoint_assistant_generation(plain)
    peek = await a.peek_assistant_generation(31, g2.session_id)
    assert peek is not None and peek.steer is not None
    assert peek.steer.content == "go left"
    assert peek.cancel_requested


async def test_begin_accepts_client_request_receipt(store) -> None:
    a = _assistant(store)
    owner = 71
    session = models.AssistantSession(id="receipt-chat", title="receipt")
    await a.put_assistant_session(owner, session)
    stored = await a.assistant_session(owner, session.id)
    assert stored is not None
    stored.messages = [_msg("user", "hello")]
    g = models.AssistantGeneration(
        id="receipt-gen",
        session_id=session.id,
        user_id=owner,
        status="running",
        client_request_id="req-1",
    )
    await a.begin_assistant_generation(g, stored)
    after = await a.assistant_session(owner, session.id)
    assert after is not None
    assert after.recent_client_request_ids == ["req-1"]
    assert after.messages[0].content == "hello"


@pytest.mark.skipif(
    not os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip(),
    reason="AGENTFLOW_TEST_MYSQL_DSN is not set",
)
async def test_mysql_native_approvals_share_generation_control_state() -> None:
    dsn = os.environ["AGENTFLOW_TEST_MYSQL_DSN"].strip()
    store_a = await repo.open_store(dsn)
    store_b = await repo.open_store(dsn)
    try:
        a, b = _assistant(store_a), _assistant(store_b)
        session = "native-approval-mysql"
        for st in (store_a, store_b):
            await _sql(
                st,
                "DELETE FROM assistant_generations WHERE session_id = :sid",
                {"sid": session},
            )
        g = models.AssistantGeneration(
            id=session,
            session_id=session,
            user_id=41,
            actor_id=42,
            status="running",
        )
        await a.begin_assistant_generation(g)
        item = models.AssistantNativeApproval(
            id="cross-instance",
            generation_id=g.id,
            actor_id=42,
            tool="Write",
            input='{"path":"exact.txt"}',
        )
        await a.create_native_approval(41, session, "phase", item)
        pending = await b.pending_native_approvals(41, session)
        assert len(pending) == 1

        async def checkpoint_loop() -> None:
            for _ in range(30):
                await a.checkpoint_assistant_generation(g)

        task = asyncio.create_task(checkpoint_loop())
        await b.decide_native_approval(41, 42, session, item.id, "allow")
        await task
        current = await a.native_approval(41, session, item.id)
        assert current is not None and current.decision == "allow"
        await b.cancel_assistant_generation(41, session, g.id)
        assert await a.native_approval(41, session, item.id) is None
    finally:
        async with store_a.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM assistant_generations WHERE session_id = :sid"),
                {"sid": "native-approval-mysql"},
            )
        await store_a.close()
        await store_b.close()