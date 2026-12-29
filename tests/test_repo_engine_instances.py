"""Engine instance repository tests."""

from __future__ import annotations

import asyncio
import datetime as dt

import pytest

from hhcortex import repo


async def test_engine_instance_heartbeat_lookup_and_expiry():
    st = await repo.open_test()
    try:
        registry = st.engine_instances
        assert await registry.engine_instance_control_url("worker-a") == ""

        await registry.heartbeat_engine_instance(
            repo.EngineInstance(
                instance_id="worker-a",
                role="worker",
                control_url="http://worker-a:8081",
                workspace_host="worker-a",
            ),
            dt.timedelta(milliseconds=40),
        )
        await registry.heartbeat_engine_instance(
            repo.EngineInstance(
                instance_id="worker-b",
                role="worker",
                control_url="http://worker-b:8081",
                workspace_host="worker-b",
            ),
            dt.timedelta(seconds=1),
        )
        assert await registry.engine_instance_control_url("worker-a") == "http://worker-a:8081"
        assert sorted(await registry.live_worker_control_urls()) == [
            "http://worker-a:8081",
            "http://worker-b:8081",
        ]
        assert await registry.workspace_host_alive("worker-a") is True
        assert await registry.workspace_host_control_url("worker-b") == "http://worker-b:8081"
        assert await registry.has_live_worker() is True

        await asyncio.sleep(0.06)
        assert await registry.engine_instance_control_url("worker-a") == ""
        assert await registry.workspace_host_alive("worker-a") is False
        assert await registry.engine_instance_control_url("worker-b") == "http://worker-b:8081"

        await registry.delete_engine_instance("worker-b")
        assert await registry.engine_instance_control_url("worker-b") == ""
        assert await registry.has_live_worker() is False
    finally:
        await st.close()


async def test_engine_instance_heartbeat_rejects_empty_id_or_ttl():
    st = await repo.open_test()
    try:
        registry = st.engine_instances
        with pytest.raises(repo.RunLeaseLostError):
            await registry.heartbeat_engine_instance(
                repo.EngineInstance(instance_id="  "), dt.timedelta(seconds=1)
            )
        with pytest.raises(repo.RunLeaseLostError):
            await registry.heartbeat_engine_instance(
                repo.EngineInstance(instance_id="worker-a"), dt.timedelta(0)
            )
        await registry.delete_engine_instance("")
        assert await registry.workspace_host_alive("") is False
        assert await registry.engine_instance_control_url("") == ""
    finally:
        await st.close()