"""Entry point checks for the agentflow-mcp bridge."""

from __future__ import annotations

import asyncio

from hhcortex import mcpserver
from hhcortex.cli import mcp


def test_missing_api_url_warns_and_serves(monkeypatch, capsys):
    monkeypatch.delenv("AGENTFLOW_API_URL", raising=False)
    captured: dict[str, object] = {}

    async def fake_serve():
        captured["called"] = True

    monkeypatch.setattr(mcp, "serve_remote_stdio", fake_serve)

    assert mcp.main() == 0
    out, err = capsys.readouterr()
    assert out == ""
    assert err.strip() == "agentflow-mcp: set AGENTFLOW_API_URL to the running HHCortex server"
    assert captured == {"called": True}


def test_configured_api_url_does_not_warn(monkeypatch, capsys):
    monkeypatch.setenv("AGENTFLOW_API_URL", "http://127.0.0.1:8080")

    async def fake_serve():
        return None

    monkeypatch.setattr(mcp, "serve_remote_stdio", fake_serve)
    assert mcp.main() == 0
    out, err = capsys.readouterr()
    assert out == "" and err == ""


def test_serve_failure_is_reported(monkeypatch, capsys):
    monkeypatch.setenv("AGENTFLOW_API_URL", "http://127.0.0.1:8080")

    async def failing():
        raise RuntimeError("boom")

    monkeypatch.setattr(mcp, "serve_remote_stdio", failing)
    assert mcp.main() == 1
    _, err = capsys.readouterr()
    assert err.strip() == "boom"


def test_cancelled_serve_returns_zero(monkeypatch, capsys):
    monkeypatch.setenv("AGENTFLOW_API_URL", "http://127.0.0.1:8080")

    async def cancelled():
        raise asyncio.CancelledError

    monkeypatch.setattr(mcp, "serve_remote_stdio", cancelled)
    assert mcp.main() == 0
    out, err = capsys.readouterr()
    assert out == "" and err == ""


def test_serve_remote_stdio_module_default_is_exported():
    assert mcpserver.serve_remote_stdio is mcp.serve_remote_stdio