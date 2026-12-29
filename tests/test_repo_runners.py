"""Runner store, scrub, cases and gated model tests."""

from __future__ import annotations

import datetime as dt
import json
import os

import pytest
from sqlalchemy import text

from hhcortex import apperr, repo
from hhcortex.domain import constants, models
from hhcortex.domain import runner as runner_rules


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def _store() -> repo.MysqlStore:
    return await repo.open_test()


async def _put_queued(
    st: repo.MysqlStore, task_id: str, provider: str, runner_id: str
) -> models.RunnerTask:
    task = models.RunnerTask(
        id=task_id,
        runner_id=runner_id,
        provider=provider,
        prompt="do something",
        status=constants.RunnerTaskQueued,
        max_attempts=1,
    )
    await st.runners.put_runner_task(task)
    return task


async def _raw_payload(st: repo.MysqlStore, task_id: str) -> bytes:
    async with st.engine.connect() as conn:
        raw = (
            await conn.execute(
                text("SELECT payload FROM runner_tasks WHERE id = :id"), {"id": task_id}
            )
        ).scalar()
    assert raw
    return raw if isinstance(raw, bytes) else str(raw).encode()


async def _assert_payload_scrubbed(st: repo.MysqlStore, task_id: str) -> None:
    raw = await _raw_payload(st, task_id)
    for secret in (
        "cb-secret",
        "cc-secret",
        "agy-secret",
        "https://agy.example.com",
        "legacy-token",
        "token-a",
        "token-b",
    ):
        assert secret.encode() not in raw
    payload = json.loads(raw.decode("utf-8"))
    invocation = payload.get("invocation")
    assert invocation is not None
    assert len(invocation["repositories"]) == 2
    assert invocation["repositories"][0]["cloneUrl"] == "git@example.com/a.git"
    assert invocation["repositories"][0]["dir"] == "a"
    assert payload["prompt"] == "run the node"
    assert payload["runId"] == "run-1"
    assert payload["workspace"] == "/tmp/ws"


# --- Runner store ---


async def test_runner_project_mode_overrides_personal_default():
    st = await _store()
    try:
        owner, project = 1, "mode-project"
        await st.projects.put_project(
            models.Project(
                id=project,
                name=project,
                owner_id=owner,
                members=[models.ProjectMember(user_id=2, role=constants.ProjectRoleViewer)],
            )
        )
        runner = models.Runner(
            id="preferred",
            owner_user_id=owner,
            runner_version=constants.RunnerVersionConversationCLI,
            status=constants.RunnerStatusOnline,
        )
        await st.runners.put_runner(runner)
        await st.runners.set_runner_shared_projects(runner.id, owner, [project])
        await st.runners.set_default_runner(owner, runner.id, _now())

        with pytest.raises(repo.RunnerProjectDeniedError):
            await st.runners.set_project_runner_preference(
                2, project, "", constants.RunnerSelectionModeAuto
            )

        for mode in (
            constants.RunnerSelectionModeAuto,
            constants.RunnerSelectionModePlatform,
        ):
            await st.runners.set_project_runner_preference(owner, project, "", mode)
            for defaults in (
                await st.runners.resolve_runner_defaults(owner, project),
                await st.runners.resolve_conversation_runner_defaults(owner, project),
            ):
                assert defaults.project_runner_mode == mode
                assert defaults.runner.id == ""
                assert defaults.project_runner_id == ""
                assert defaults.personal_runner_id == runner.id

            await st.runners.set_project_default_runner(owner, project, runner.id)
            got = await st.runners.resolve_runner_defaults(owner, project)
            assert got.project_runner_mode == ""
            assert got.project_runner_id == runner.id

        await st.runners.set_project_default_runner(owner, project, "")
        got = await st.runners.resolve_runner_defaults(owner, project)
        assert got.project_runner_mode == ""
        assert got.project_runner_id == ""
        assert got.runner.id == runner.id
    finally:
        await st.close()


async def test_runner_task_claim_is_exclusive():
    st = await _store()
    try:
        await _put_queued(st, "rt-1", "codex", "")
        now = _now()

        first, claimed = await st.runners.claim_runner_task(
            "runner-a", ["codex"], now, dt.timedelta(minutes=2)
        )
        assert claimed and first is not None
        assert first.id == "rt-1"
        assert first.status == constants.RunnerTaskLeased
        assert first.lease_owner == "runner-a"
        assert first.attempt == 1

        _, claimed = await st.runners.claim_runner_task(
            "runner-b", ["codex"], now, dt.timedelta(minutes=2)
        )
        assert not claimed
    finally:
        await st.close()


async def test_runner_heartbeat_preserves_runtime_auth_mode():
    st = await _store()
    try:
        now = _now()
        await st.runners.put_runner(
            models.Runner(
                id="runner-auth",
                status=constants.RunnerStatusOnline,
                runner_version="0.1.0",
                runtimes=[
                    models.RunnerRuntime(
                        provider="codex", status=constants.RuntimeStatusOnline
                    )
                ],
            )
        )
        await st.runners.set_runner_runtime_auth_mode(
            "runner-auth", "codex", constants.RuntimeAuthPersonal, now
        )
        await st.runners.runner_heartbeat(
            "runner-auth",
            models.RunnerHeartbeat(
                runtimes=[
                    models.RunnerRuntime(
                        provider="codex", status=constants.RuntimeStatusOnline
                    )
                ]
            ),
            now + dt.timedelta(seconds=1),
            now + dt.timedelta(days=30),
        )
        runner = await st.runners.runner("runner-auth")
        assert runner is not None
        assert runner_rules.runner_runtime_auth_mode(runner, "codex") == (
            constants.RuntimeAuthPersonal
        )
        assert runner.runner_version == "0.1.0"
        assert runner.session_expires_at is not None
        assert runner.session_expires_at > now + dt.timedelta(days=29)

        with pytest.raises(ValueError):
            await st.runners.set_runner_runtime_auth_mode(
                "runner-auth", "codebuddy", constants.RuntimeAuthLocal, now
            )
    finally:
        await st.close()


async def test_agent_cli_heartbeat_forces_personal_auth():
    st = await _store()
    try:
        now = _now()
        await st.runners.put_runner(
            models.Runner(
                id="runner-agy",
                status=constants.RunnerStatusOnline,
                runtimes=[
                    models.RunnerRuntime(
                        provider="opencode",
                        status=constants.RuntimeStatusOnline,
                        auth_mode=constants.RuntimeAuthLocal,
                    )
                ],
            )
        )
        runner = await st.runners.runner("runner-agy")
        assert runner is not None
        assert runner_rules.runner_runtime_auth_mode(runner, "opencode") == (
            constants.RuntimeAuthPersonal
        )
        with pytest.raises(ValueError):
            await st.runners.set_runner_runtime_auth_mode(
                "runner-agy", "opencode", constants.RuntimeAuthLocal, now
            )

        await st.runners.runner_heartbeat(
            "runner-agy",
            models.RunnerHeartbeat(
                runtimes=[
                    models.RunnerRuntime(
                        provider="opencode", status=constants.RuntimeStatusOnline
                    )
                ],
                version="1",
            ),
            now,
            now + dt.timedelta(hours=1),
        )
        runner = await st.runners.runner("runner-agy")
        assert runner is not None
        assert len(runner.runtimes) == 1
        assert runner.runtimes[0].auth_mode == constants.RuntimeAuthPersonal
    finally:
        await st.close()


async def test_antigravity_heartbeat_preserves_selected_authentication():
    st = await _store()
    try:
        now = _now()
        await st.runners.put_runner(
            models.Runner(
                id="agy-auth",
                status=constants.RunnerStatusOnline,
                runtimes=[
                    models.RunnerRuntime(
                        provider="agy", status=constants.RuntimeStatusOnline
                    )
                ],
            )
        )
        for mode in (constants.RuntimeAuthLocal, constants.RuntimeAuthPersonal):
            await st.runners.set_runner_runtime_auth_mode("agy-auth", "agy", mode, now)
            await st.runners.runner_heartbeat(
                "agy-auth",
                models.RunnerHeartbeat(
                    runtimes=[
                        models.RunnerRuntime(
                            provider="agy", status=constants.RuntimeStatusOnline
                        )
                    ],
                    version="1",
                ),
                now,
                now + dt.timedelta(hours=1),
            )
            runner = await st.runners.runner("agy-auth")
            assert runner is not None
            assert runner_rules.runner_runtime_auth_mode(runner, "agy") == mode
            assert runner.runtimes[0].auth_mode == mode
    finally:
        await st.close()


async def test_runner_task_claim_respects_provider_and_targeting():
    st = await _store()
    try:
        await _put_queued(st, "rt-codex", "codex", "")
        await _put_queued(st, "rt-claude", "claude-code", "")
        await _put_queued(st, "rt-pinned", "codex", "runner-c")
        now = _now()

        task, claimed = await st.runners.claim_runner_task(
            "runner-a", ["claude-code"], now, dt.timedelta(minutes=1)
        )
        assert claimed and task is not None and task.id == "rt-claude"

        task, claimed = await st.runners.claim_runner_task(
            "runner-b", ["codex"], now, dt.timedelta(minutes=1)
        )
        assert claimed and task is not None and task.id == "rt-codex"

        _, claimed = await st.runners.claim_runner_task(
            "runner-d", ["codex"], now, dt.timedelta(minutes=1)
        )
        assert not claimed

        task, claimed = await st.runners.claim_runner_task(
            "runner-c", ["codex"], now, dt.timedelta(minutes=1)
        )
        assert claimed and task is not None and task.id == "rt-pinned"
    finally:
        await st.close()


async def test_runner_task_lease_lifecycle():
    st = await _store()
    try:
        seed = await _put_queued(st, "rt-1", "codex", "")
        seed.invocation = models.RunnerInvocation(
            credential_source=constants.RuntimeAuthPersonal,
            codex_api_key="codex-secret",
            codex_base_url="https://gateway.example/v1",
            repository=models.RunnerRepository(git_token="git-secret"),
        )
        await st.runners.put_runner_task(seed)
        now = _now()

        task, claimed = await st.runners.claim_runner_task(
            "runner-a", ["codex"], now, dt.timedelta(minutes=1)
        )
        assert claimed and task is not None

        with pytest.raises(repo.RunnerTaskLeaseLostError):
            await st.runners.renew_runner_task_lease(
                task.id, "runner-b", dt.timedelta(minutes=1), now
            )

        await st.runners.cancel_runner_task(task.id, now)
        desired = await st.runners.renew_runner_task_lease(
            task.id, "runner-a", dt.timedelta(minutes=1), now
        )
        assert desired == constants.RunnerTaskDesiredCancel

        await st.runners.complete_runner_task(
            task.id,
            "runner-a",
            constants.RunnerTaskSuccess,
            0,
            "done",
            "",
            {"plan": "# plan"},
            None,
            now,
        )
        final = await st.runners.runner_task(task.id)
        assert final is not None
        assert final.status == constants.RunnerTaskSuccess
        assert final.lease_owner == ""
        assert final.exit_code == 0
        assert final.artifacts["plan"] == "# plan"
        invocation = final.invocation
        assert invocation is not None
        assert invocation.codex_api_key == ""
        assert invocation.codex_base_url == ""
        assert invocation.repository is not None
        assert invocation.repository.git_token == ""

        with pytest.raises(repo.RunnerTaskLeaseLostError):
            await st.runners.complete_runner_task(
                task.id,
                "runner-a",
                constants.RunnerTaskFailed,
                None,
                "",
                "",
                None,
                None,
                now,
            )
    finally:
        await st.close()


async def test_canceled_queued_runner_task_scrubs_credentials():
    st = await _store()
    try:
        task = await _put_queued(st, "rt-cancel-secret", "claude-code", "")
        task.invocation = models.RunnerInvocation(
            credential_source=constants.RuntimeAuthPersonal,
            claude_code_api_key="claude-secret",
            claude_code_base_url="https://claude.example",
        )
        await st.runners.put_runner_task(task)
        await st.runners.cancel_runner_task(task.id, _now())

        final = await st.runners.runner_task(task.id)
        assert final is not None
        invocation = final.invocation
        assert invocation is not None
        assert invocation.claude_code_api_key == ""
        assert invocation.claude_code_base_url == ""
    finally:
        await st.close()


async def test_runner_task_expire_requeues_or_fails():
    st = await _store()
    try:
        retryable = await _put_queued(st, "rt-retry", "codex", "")
        retryable.max_attempts = 2
        await st.runners.put_runner_task(retryable)
        await _put_queued(st, "rt-final", "codex", "")

        now = _now()
        _, claimed = await st.runners.claim_runner_task(
            "runner-a", ["codex"], now, dt.timedelta(seconds=1)
        )
        assert claimed
        _, claimed = await st.runners.claim_runner_task(
            "runner-b", ["codex"], now, dt.timedelta(seconds=1)
        )
        assert claimed

        recovered = await st.runners.expire_runner_tasks(
            now + dt.timedelta(seconds=2)
        )
        assert len(recovered) == 2

        retry = await st.runners.runner_task("rt-retry")
        assert retry is not None
        assert retry.status == constants.RunnerTaskQueued
        assert retry.attempt == 1

        final = await st.runners.runner_task("rt-final")
        assert final is not None
        assert final.status == constants.RunnerTaskFailed
    finally:
        await st.close()


async def test_runner_task_events_idempotent():
    st = await _store()
    try:
        await _put_queued(st, "rt-1", "codex", "")
        events = [
            models.RunnerTaskEvent(seq=1, type="stdout", data="line-1"),
            models.RunnerTaskEvent(seq=2, type="stdout", data="line-2"),
        ]
        assert await st.runners.append_runner_task_events("rt-1", events) == 2

        duplicate = [
            models.RunnerTaskEvent(seq=1, type="stdout", data="line-1"),
            models.RunnerTaskEvent(seq=3, type="stdout", data="line-3"),
        ]
        assert await st.runners.append_runner_task_events("rt-1", duplicate) == 1

        stored = await st.runners.runner_task_events("rt-1")
        assert len(stored) == 3
        assert stored[2].data == "line-3"
    finally:
        await st.close()


async def test_runner_task_payload_time_formats():
    st = await _store()
    try:
        cases = {
            "mysql-datetime": '{"prompt":"p","startedAt":"2026-09-08 10:31:58.280893"}',
            "rfc3339": '{"prompt":"p","startedAt":"2026-09-08T10:31:58.280893Z"}',
            "mixed": (
                '{"prompt":"p","startedAt":"2026-09-08T10:31:58.280893+08:00",'
                '"completedAt":"2026-09-08 10:32:01"}'
            ),
            "garbage": '{"prompt":"p","startedAt":"not-a-timestamp"}',
        }
        async with st.engine.begin() as conn:
            for task_id, raw in cases.items():
                await conn.execute(
                    text(
                        "INSERT INTO runner_tasks "
                        "(id, runner_id, provider, status, attempt, max_attempts, payload) "
                        "VALUES (:id, '', 'codex', 'queued', 0, 1, :payload)"
                    ),
                    {"id": task_id, "payload": raw},
                )

        for task_id, raw in cases.items():
            task = await st.runners.runner_task(task_id)
            assert task is not None
            assert task.prompt == "p", raw

        parsed = await st.runners.runner_task("mysql-datetime")
        assert parsed is not None and parsed.started_at is not None
        assert parsed.started_at.year == 2026

        mixed = await st.runners.runner_task("mixed")
        assert mixed is not None and mixed.started_at is not None
        assert mixed.started_at == dt.datetime(2026, 9, 8, 2, 31, 58, 280893)
        assert mixed.completed_at == dt.datetime(2026, 9, 8, 10, 32, 1)

        garbage = await st.runners.runner_task("garbage")
        assert garbage is not None and garbage.started_at is None
    finally:
        await st.close()


async def test_runner_session_lookup():
    st = await _store()
    try:
        now = _now()
        runner = models.Runner(
            id="runner-1",
            name="mac-1",
            os="darwin",
            arch="arm64",
            status=constants.RunnerStatusOnline,
            max_concurrency=2,
            runtimes=[
                models.RunnerRuntime(
                    provider="codex",
                    binary_path="/usr/local/bin/codex",
                    status=constants.RuntimeStatusOnline,
                )
            ],
            session_token_hash="hash-1",
            session_expires_at=now + dt.timedelta(hours=1),
        )
        await st.runners.put_runner(runner)
        assert await st.runners.runner_session_by_hash("hash-1") is not None
        assert await st.runners.runner_session_by_hash("hash-2") is None

        await st.runners.put_runner(
            models.Runner(
                id="runner-2",
                session_token_hash="hash-old",
                session_expires_at=now - dt.timedelta(minutes=1),
            )
        )
        assert await st.runners.runner_session_by_hash("hash-old") is None
    finally:
        await st.close()


# --- Runner cases ---


async def test_runner_registry_validation_runtime_and_preferences():
    st = await _store()
    try:
        now = _now()
        with pytest.raises(ValueError, match="runner id is required"):
            await st.runners.put_runner(models.Runner())

        expires = now + dt.timedelta(hours=1)
        runner = models.Runner(
            id="cve-runner-more",
            name="Runner",
            status=constants.RunnerStatusOnline,
            owner_user_id=12,
            session_token_hash="session-hash",
            session_expires_at=expires,
            labels=["one"],
            runtimes=[
                models.RunnerRuntime(
                    provider="codex",
                    status=constants.RuntimeStatusOnline,
                    auth_mode=constants.RuntimeAuthLocal,
                ),
                models.RunnerRuntime(
                    provider="codebuddy",
                    status=constants.RuntimeStatusOnline,
                    auth_mode=constants.RuntimeAuthPersonal,
                ),
            ],
            last_seen_at=now,
        )
        await st.runners.put_runner(runner)

        got = await st.runners.runner(runner.id)
        assert got is not None
        assert got.owner_user_id == 12
        assert len(got.labels) == 1
        assert len(got.runtimes) == 2
        assert len(await st.runners.runners()) == 1

        session = await st.runners.runner_session_by_hash("session-hash")
        assert session is not None and session.id == runner.id
        assert await st.runners.runner_session_by_hash("") is None

        with pytest.raises(ValueError):
            await st.runners.set_runner_run_limit(runner.id, -1)
        with pytest.raises(repo.RunnerNotFoundError):
            await st.runners.set_runner_run_limit("missing", 1)

        await st.runners.set_runner_run_limit(runner.id, 3)
        got = await st.runners.runner(runner.id)
        assert got is not None and got.run_limit == 3
        await st.runners.set_runner_run_limit(runner.id, 0)

        with pytest.raises(repo.RunnerNotFoundError):
            await st.runners.runner_heartbeat(
                "missing", models.RunnerHeartbeat(), now, expires
            )

        with pytest.raises(ValueError):
            await st.runners.set_runner_runtime_auth_mode(
                runner.id, "codex", "bad", now
            )
        with pytest.raises(ValueError):
            await st.runners.set_runner_runtime_auth_mode(
                runner.id, "codebuddy", constants.RuntimeAuthLocal, now
            )
        with pytest.raises(ValueError):
            await st.runners.set_runner_runtime_auth_mode(
                runner.id, "missing", constants.RuntimeAuthPersonal, now
            )
        with pytest.raises(ValueError):
            await st.runners.set_runner_runtime_status(runner.id, "codex", "bad", now)
        with pytest.raises(repo.RunnerNotFoundError):
            await st.runners.set_runner_runtime_status(
                "missing", "codex", constants.RuntimeStatusDisabled, now
            )
        with pytest.raises(ValueError):
            await st.runners.set_runner_runtime_status(
                runner.id, "missing", constants.RuntimeStatusDisabled, now
            )
        await st.runners.set_runner_runtime_status(
            runner.id, "codex", constants.RuntimeStatusDisabled, now
        )

        await st.runners.runner_heartbeat(
            runner.id,
            models.RunnerHeartbeat(
                runtimes=[
                    models.RunnerRuntime(provider="codex"),
                    models.RunnerRuntime(provider="claude-code"),
                    models.RunnerRuntime(provider="codebuddy"),
                ],
                version=" 1.2.3 ",
            ),
            now + dt.timedelta(minutes=1),
            expires,
        )
        heartbeat = await st.runners.runner(runner.id)
        assert heartbeat is not None
        assert heartbeat.runtimes[0].status == constants.RuntimeStatusDisabled
        assert heartbeat.runtimes[1].auth_mode == constants.RuntimeAuthLocal
        assert heartbeat.runtimes[2].auth_mode == constants.RuntimeAuthPersonal
        assert heartbeat.runner_version == "1.2.3"

        with pytest.raises(repo.RunnerNotFoundError):
            await st.runners.mark_runner_offline("", now)
        with pytest.raises(repo.RunnerNotFoundError):
            await st.runners.mark_runner_offline("missing", now)
        await st.runners.mark_runner_offline(runner.id, now)

        with pytest.raises(ValueError, match="user id is required"):
            await st.runners.set_default_runner(0, runner.id, now)
        with pytest.raises(repo.RunnerNotFoundError):
            await st.runners.set_default_runner(12, "missing", now)
        await st.runners.set_default_runner(12, runner.id, now)
        assert await st.runners.default_runner(12) == runner.id
        await st.runners.set_default_runner(12, "", now)
        assert await st.runners.default_runner(12) == ""
    finally:
        await st.close()


async def test_runner_task_lease_events_expiry_cancellation_and_deregister():
    st = await _store()
    try:
        now = _now()
        runner = models.Runner(
            id="cve-task-runner",
            status=constants.RunnerStatusOnline,
            runtimes=[
                models.RunnerRuntime(
                    provider="codex", status=constants.RuntimeStatusOnline
                )
            ],
        )
        await st.runners.put_runner(runner)

        with pytest.raises(ValueError):
            await st.runners.put_runner_task(models.RunnerTask())
        with pytest.raises(ValueError):
            await st.runners.put_runner_task(models.RunnerTask(id="no-provider"))

        task = models.RunnerTask(
            id="cve-task",
            runner_id=runner.id,
            provider="codex",
            run_id="run-one",
            max_attempts=2,
            invocation=models.RunnerInvocation(
                codex_api_key="secret",
                repository=models.RunnerRepository(git_token="git"),
                repositories=[models.RunnerRepository(git_token="git-two")],
            ),
        )
        await st.runners.put_runner_task(task)

        assert not await st.runners.runner_task_available("", ["codex"])
        assert not await st.runners.runner_task_available(runner.id, [" "])
        assert await st.runners.runner_task_available(runner.id, ["codex"])

        with pytest.raises(ValueError):
            await st.runners.claim_runner_task(
                "", ["codex"], now, dt.timedelta(minutes=1)
            )
        empty, claimed = await st.runners.claim_runner_task(
            runner.id, None, now, dt.timedelta(minutes=1)
        )
        assert empty is None and not claimed

        claimed_task, claimed = await st.runners.claim_runner_task(
            runner.id, ["codex"], now, dt.timedelta(seconds=-1)
        )
        assert claimed
        assert claimed_task is not None
        assert claimed_task.status == constants.RunnerTaskLeased
        assert claimed_task.attempt == 1

        with pytest.raises(repo.RunnerTaskLeaseLostError):
            await st.runners.start_runner_task(task.id, "wrong", now)
        await st.runners.start_runner_task(task.id, runner.id, now)

        with pytest.raises(repo.RunnerTaskLeaseLostError):
            await st.runners.renew_runner_task_lease(
                task.id, "wrong", dt.timedelta(minutes=1), now
            )

        await st.runners.cancel_runner_task(task.id, now)
        desired = await st.runners.renew_runner_task_lease(
            task.id, runner.id, dt.timedelta(minutes=1), now
        )
        assert desired == constants.RunnerTaskDesiredCancel

        control = await st.runners.runner_task_control(task.id)
        assert control is not None
        assert control.desired_state == constants.RunnerTaskDesiredCancel

        with pytest.raises(ValueError):
            await st.runners.complete_runner_task(
                task.id, runner.id, "invalid", None, "", "", None, None, now
            )

        outputs = models.RunnerTaskOutputs(files={"result.md": "ok"})
        await st.runners.complete_runner_task(
            task.id,
            runner.id,
            constants.RunnerTaskSuccess,
            0,
            "done",
            "",
            {"result": "body"},
            outputs,
            now,
        )
        completed = await st.runners.runner_task(task.id)
        assert completed is not None
        assert completed.status == constants.RunnerTaskSuccess
        invocation = completed.invocation
        assert invocation is not None
        assert invocation.codex_api_key == ""
        assert invocation.repository is not None
        assert invocation.repository.git_token == ""
        assert invocation.repositories[0].git_token == ""

        with pytest.raises(repo.RunnerTaskLeaseLostError):
            await st.runners.complete_runner_task(
                task.id,
                runner.id,
                constants.RunnerTaskSuccess,
                None,
                "",
                "",
                None,
                None,
                now,
            )

        with pytest.raises(ValueError, match="task id is required"):
            await st.runners.append_runner_task_events(
                "", [models.RunnerTaskEvent(seq=1)]
            )
        assert await st.runners.append_runner_task_events(task.id, []) == 0

        events = [
            models.RunnerTaskEvent(seq=1, type="stdout", data="one", ts=now),
            models.RunnerTaskEvent(seq=2, type="stderr", data="two", ts=now),
        ]
        assert await st.runners.append_runner_task_events(task.id, events) == 2
        assert await st.runners.append_runner_task_events(task.id, events) == 0
        assert len(await st.runners.runner_task_events(task.id)) == 2
        after = await st.runners.runner_task_events_after(task.id, 1)
        assert len(after) == 1 and after[0].seq == 2

        expiring = models.RunnerTask(
            id="cve-expire",
            runner_id=runner.id,
            provider="codex",
            run_id="run-two",
            max_attempts=2,
        )
        await st.runners.put_runner_task(expiring)
        _, claimed = await st.runners.claim_runner_task(
            runner.id,
            ["codex"],
            now + dt.timedelta(seconds=1),
            dt.timedelta(seconds=-1),
        )
        assert claimed
        recovered = await st.runners.expire_runner_tasks(now + dt.timedelta(seconds=2))
        assert len(recovered) == 1
        assert recovered[0].status == constants.RunnerTaskQueued

        _, claimed = await st.runners.claim_runner_task(
            runner.id,
            ["codex"],
            now + dt.timedelta(seconds=3),
            dt.timedelta(seconds=-1),
        )
        assert claimed
        recovered = await st.runners.expire_runner_tasks(now + dt.timedelta(seconds=4))
        assert len(recovered) == 1
        assert recovered[0].status == constants.RunnerTaskFailed

        queued = models.RunnerTask(
            id="cve-queued",
            runner_id=runner.id,
            provider="codex",
            run_id="run-three",
            invocation=models.RunnerInvocation(codex_api_key="secret"),
        )
        await st.runners.put_runner_task(queued)
        active = await st.runners.active_runner_tasks_for_run("run-three")
        assert active is not None and len(active) == 1

        ids = await st.runners.cancel_runner_tasks_for_run("run-three", now)
        assert ids == [queued.id]
        canceled = await st.runners.runner_task(queued.id)
        assert canceled is not None
        assert canceled.status == constants.RunnerTaskCanceled
        assert canceled.invocation is not None
        assert canceled.invocation.codex_api_key == ""

        await st.runners.set_default_runner(22, runner.id, now)
        deregister_task = models.RunnerTask(
            id="cve-deregister",
            runner_id=runner.id,
            provider="codex",
            invocation=models.RunnerInvocation(codex_api_key="secret"),
        )
        await st.runners.put_runner_task(deregister_task)

        with pytest.raises(ValueError):
            await st.runners.deregister_runner("", now)
        await st.runners.deregister_runner(runner.id, now)
        assert await st.runners.runner(runner.id) is None
        assert await st.runners.default_runner(22) == ""
        with pytest.raises(repo.RunnerNotFoundError):
            await st.runners.deregister_runner(runner.id, now)
    finally:
        await st.close()


# --- Runner scrub ---


async def test_runner_task_payload_scrubbed_on_terminal_transitions():
    st = await _store()
    try:
        now = _now()
        task = models.RunnerTask(
            id="task-scrub",
            runner_id="runner-1",
            provider="codebuddy",
            prompt="run the node",
            workspace="/tmp/ws",
            run_id="run-1",
            node_id="impl",
            invocation=models.RunnerInvocation(
                run_id="run-1",
                code_buddy_api_key="cb-secret",
                claude_code_api_key="cc-secret",
                claude_code_base_url="https://cc.example.com",
                agent_cliapi_key="agy-secret",
                agent_cli_base_url="https://agy.example.com",
                repository=models.RunnerRepository(git_token="legacy-token"),
                repositories=[
                    models.RunnerRepository(
                        clone_url="git@example.com/a.git", git_token="token-a", dir="a"
                    ),
                    models.RunnerRepository(
                        clone_url="git@example.com/b.git", git_token="token-b", dir="b"
                    ),
                ],
            ),
        )

        # Queued tasks are canceled outright: the payload is scrubbed and the
        # repository entries (clone URL, dir) survive.
        await st.runners.put_runner_task(task)
        await st.runners.cancel_runner_task("task-scrub", now)
        await _assert_payload_scrubbed(st, "task-scrub")

        # A terminal failure via lease expiry scrubs too.
        expired = models.RunnerTask(
            id="task-expired",
            runner_id="runner-1",
            provider="codebuddy",
            prompt=task.prompt,
            workspace=task.workspace,
            run_id=task.run_id,
            node_id=task.node_id,
            status=constants.RunnerTaskLeased,
            lease_owner="runner-1",
            attempt=1,
            max_attempts=1,
            lease_until=now - dt.timedelta(minutes=1),
            invocation=task.invocation,
        )
        await st.runners.put_runner_task(expired)
        recovered = await st.runners.expire_runner_tasks(now)
        assert len(recovered) == 1
        assert recovered[0].status == constants.RunnerTaskFailed
        await _assert_payload_scrubbed(st, "task-expired")

        # Requeued tasks keep their payload: the next runner still needs the
        # credentials.
        requeued = models.RunnerTask(
            id="task-requeued",
            runner_id="runner-1",
            provider="codebuddy",
            prompt=task.prompt,
            workspace=task.workspace,
            run_id=task.run_id,
            node_id=task.node_id,
            status=constants.RunnerTaskLeased,
            lease_owner="runner-1",
            attempt=0,
            max_attempts=1,
            lease_until=now - dt.timedelta(minutes=1),
            invocation=task.invocation,
        )
        await st.runners.put_runner_task(requeued)
        recovered = await st.runners.expire_runner_tasks(now)
        assert len(recovered) == 1
        assert recovered[0].status == constants.RunnerTaskQueued
        payload = (await _raw_payload(st, "task-requeued")).decode("utf-8")
        assert "token-a" in payload
        assert "token-b" in payload
        assert "agy-secret" in payload

        # Completion by the lease owner scrubs before persisting.
        completed = models.RunnerTask(
            id="task-completed",
            runner_id="runner-1",
            provider="codebuddy",
            prompt=task.prompt,
            workspace=task.workspace,
            run_id=task.run_id,
            node_id=task.node_id,
            status=constants.RunnerTaskRunning,
            lease_owner="runner-1",
            invocation=task.invocation,
        )
        await st.runners.put_runner_task(completed)
        await st.runners.complete_runner_task(
            "task-completed",
            "runner-1",
            constants.RunnerTaskSuccess,
            None,
            "ok",
            "",
            None,
            None,
            now,
        )
        await _assert_payload_scrubbed(st, "task-completed")
    finally:
        await st.close()


# --- Runner models (gated on AGENTFLOW_TEST_MYSQL_DSN) ---


async def test_mysql_runner_login_catalog_survives_reregistration():
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "")
    if dsn == "":
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    store = await repo.open_store(dsn)
    runner = models.Runner(
        id=f"runner-models-{int(dt.datetime.now(dt.UTC).timestamp() * 1e9)}",
        owner_user_id=1,
        name="Model catalog runner",
    )
    try:
        await store.runners.put_runner(runner)
        await store.runners.set_runner_login_models(
            runner.id, runner.owner_user_id, "codex", [models.CLIModel(id="account-model")]
        )
        await store.runners.set_runner_login_models(
            runner.id,
            runner.owner_user_id,
            "claude-code",
            [models.CLIModel(id="account-sonnet")],
        )

        with pytest.raises(apperr.AppError):
            await store.runners.set_runner_login_models(
                runner.id, 999, "codex", [models.CLIModel(id="other")]
            )

        runner.status = constants.RunnerStatusOnline
        await store.runners.put_runner(runner)

        got = await store.runners.runner(runner.id)
        assert got is not None
        assert [model.id for model in got.login_models["codex"]] == ["account-model"]
        assert [model.id for model in got.login_models["claude-code"]] == [
            "account-sonnet"
        ]
        assert got.status == constants.RunnerStatusOnline
    finally:
        await store.runners.deregister_runner(
            runner.id, dt.datetime.now(dt.UTC).replace(tzinfo=None)
        )
        await store.close()