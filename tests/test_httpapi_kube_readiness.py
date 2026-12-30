"""Readiness endpoint behaviour for the Kubernetes sandbox runtime."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from hhcortex.httpapi import create_app, new_server
from hhcortex.httpapi import server as server_module
from hhcortex.repo import open_test


async def _get(server: object, path: str) -> httpx.Response:
    app = create_app(server)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path)


async def test_ready_strict_mode_checks_container_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_REQUIRE_CONTAINER_SANDBOX", "true")
    monkeypatch.delenv("AGENTFLOW_CONTAINER_COMMAND", raising=False)
    store = await open_test()
    try:
        server = new_server(store=store)
        monkeypatch.setattr(server_module, "_docker_ready_cached", lambda: False)
        response = await _get(server, "/api/health?ready=1")
        assert response.status_code == 503
        assert response.json() == {"status": "unavailable", "reason": "container"}
        # Liveness stays independent of the container backend.
        assert (await _get(server, "/api/health")).status_code == 200
        monkeypatch.setattr(server_module, "_docker_ready_cached", lambda: True)
        ready = await _get(server, "/api/health?ready=1")
        assert ready.status_code == 200
        assert ready.json() == {"status": "ready"}
    finally:
        await store.close()


async def test_ready_reports_draining_before_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_REQUIRE_CONTAINER_SANDBOX", raising=False)
    store = await open_test()
    try:
        server = new_server(store=store, engine=SimpleNamespace(draining=True))
        response = await _get(server, "/api/health?ready=1")
        assert response.status_code == 503
        assert response.json() == {"status": "draining"}
    finally:
        await store.close()


async def test_bootstrap_capabilities_follow_container_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_CONTAINER_COMMAND", raising=False)
    store = await open_test()
    try:
        server = new_server(store=store, docker_ready=True)
        response = await _get(server, "/api/bootstrap")
        assert response.status_code == 200
        payload = response.json()
        assert payload["capabilities"] == {"docker": True, "kubernetes": False}
    finally:
        await store.close()