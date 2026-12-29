"""Codex user-provider argv and model context-window tests."""

from __future__ import annotations

import pytest

from hhcortex.domain.models import CLIModel, ExecutorDefinition
from hhcortex.runtime.command_binding import codex_user_provider_argv
from hhcortex.runtime.core import InvocationOptions
from hhcortex.runtime.materialize import CompiledConfig
from hhcortex.runtime.provider import provider_invocation
from hhcortex.runtime.provider_codex import codex_model_context_window, codex_provider


def test_codex_model_context_window_before_resume() -> None:
    models = [CLIModel(id="custom", context_window=65536)]
    assert codex_model_context_window(models, "other") == 0
    command = codex_provider().prepare(
        provider_invocation(
            executor=ExecutorDefinition(
                kind="codex", binary="codex", model="custom", args=["exec"]
            ),
            compiled=CompiledConfig(args=[]),
            prompt="review",
            options=InvocationOptions(
                resume_session_id="session-one",
                codex_context_window=codex_model_context_window(models, "custom"),
            ),
        )
    )
    try:
        window = command.argv.index("model_context_window=65536")
        resume = command.argv.index("resume")
    except ValueError as exc:  # pragma: no cover - assertion helper
        raise AssertionError(f"missing context/resume argv: {command.argv}") from exc
    assert resume > window, command.argv


def test_codex_user_provider_argv_inserts_provider_before_prompt() -> None:
    cases = [
        ("default base url", "", "https://api.openai.com/v1"),
        ("blank base url", "   ", "https://api.openai.com/v1"),
        ("custom base url is trimmed", "  https://proxy.example/v1 ", "https://proxy.example/v1"),
    ]

    def provider_args(base_url: str) -> list[str]:
        return [
            "-c",
            'model_provider="agentflow_user"',
            "-c",
            'model_providers.agentflow_user.name="User API"',
            "-c",
            f'model_providers.agentflow_user.base_url="{base_url}"',
            "-c",
            'model_providers.agentflow_user.env_key="CODEX_API_KEY"',
            "-c",
            'model_providers.agentflow_user.wire_api="responses"',
            "-c",
            "model_providers.agentflow_user.requires_openai_auth=false",
        ]

    for name, base_url, want_url in cases:
        original = ["codex", "exec", "--json", "prompt"]
        incoming = list(original)
        got = codex_user_provider_argv(incoming, base_url)
        assert got == [
            "codex",
            "exec",
            "--json",
            *provider_args(want_url),
            "prompt",
        ], name
        assert incoming == original, name


def test_codex_user_provider_argv_rejects_short_invocation() -> None:
    for argv in ([], ["codex"]):
        with pytest.raises(ValueError, match="invalid Codex invocation"):
            codex_user_provider_argv(argv, "")
        try:
            codex_user_provider_argv(argv, "")
        except ValueError as exc:
            assert str(exc) == "invalid Codex invocation"
