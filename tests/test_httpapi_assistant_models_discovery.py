"""Regression tests for assistant engine model discovery."""

from __future__ import annotations

from hhcortex.httpapi import assistant_engine_cli, assistant_models


class _User:
    agent_cli_credentials = {
        "pi": {
            "api_key": "sk-test",
            "base_url": "https://api.example.com",
            "models": [],
        },
        "codex_api_key": "",
        "codex_base_url": "",
        "claude_code_api_key": "",
        "claude_code_base_url": "",
        "code_buddy_api_key": "",
        "code_buddy_base_url": "",
    }


def test_cached_engine_discovery_unwraps_cli_tuple(monkeypatch):
    """assistant_engine_cli.discover_assistant_engine_models returns (models, error)."""
    monkeypatch.setattr(
        assistant_engine_cli,
        "discover_assistant_engine_models",
        lambda ctx, engine, anthropic, api_key, base_url: (
            [assistant_models.AssistantDiscoveredModel(id="deepseek-chat", name="DeepSeek Chat")],
            None,
        ),
    )
    assistant_models._discovery_cache.clear()
    try:
        models, unavailable = assistant_models._cached_engine_discovery(
            None, "pi", "sk-test", "https://api.example.com"
        )
        assert unavailable is False
        assert [model.id for model in models] == ["deepseek-chat"]

        listed, pending = assistant_models.assistant_models_for_engine(None, _User(), "pi")
        assert pending is False
        assert [model.id for model in listed] == ["deepseek-chat"]
    finally:
        assistant_models._discovery_cache.clear()


def test_models_for_engine_skips_malformed_discovery_rows(monkeypatch):
    """A non-model row must never raise ``'list' object has no attribute 'id'``."""
    monkeypatch.setattr(
        assistant_engine_cli,
        "discover_assistant_engine_models",
        lambda ctx, engine, anthropic, api_key, base_url: (
            [["not-a-model"], {"id": "dict-model", "name": "Dict Model"}],
            None,
        ),
    )
    assistant_models._discovery_cache.clear()
    try:
        listed, pending = assistant_models.assistant_models_for_engine(None, _User(), "pi")
        assert pending is False
        assert [model.id for model in listed] == ["dict-model"]
    finally:
        assistant_models._discovery_cache.clear()