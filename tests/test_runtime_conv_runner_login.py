"""Conversation runner native-login staging, OAuth env, and writeback rejection.

Windows adaptations: shell checks run as Python child processes; POSIX mode assertions are skipped on Windows; the planted-symlink subtest is skipped when the host cannot create symlinks. External/live gateway and protocol probes remain documented gaps in the migration gap notes.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from hhcortex.runtime.conversation_process import (
    ConversationCommand,
    ConversationProcessPool,
    ConversationProcessRequest,
)
from hhcortex.runtime.conversation_runner_login import (
    prepare_conversation_runner_login,
    runner_login_spec,
)
from hhcortex.runtime.core import ProviderCredential, RunCredentials

WIN32 = sys.platform == "win32"


async def _conversation_poll(
    pool: ConversationProcessPool, ctx: Any, root: str, process_id: str
) -> str:
    out: list[str] = []
    after = 0
    while True:
        result = await pool.handle(
            ctx,
            root,
            req=ConversationProcessRequest(operation="poll", id=process_id, after=after),
        )
        for event in result.events:
            out.append(event.message)
        after = result.sequence
        if result.done:
            if result.error:
                raise AssertionError(result.error)
            return "".join(out)


@pytest.mark.parametrize("provider", ["codex", "claude-code"])
async def test_conversation_runner_login_uses_only_native_auth_in_isolated_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    if provider == "codex" and shutil.which("python3") is None:
        pytest.skip("python3 unavailable")
    login = runner_login_spec(provider)
    assert login is not None
    host = tmp_path / "host"
    host.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv(login.config_env, str(host))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "host-key")
    monkeypatch.setenv("OPENAI_API_KEY", "host-key")
    login_file = host / login.file
    login_file.write_text("{}", encoding="utf-8")
    (host / "settings.json").write_text("host settings", encoding="utf-8")

    script = (
        "import os, pathlib, sys\n"
        "home = pathlib.Path(os.environ['HOME'])\n"
        "assert (home / sys.argv[1] / sys.argv[2]).is_file()\n"
        "assert not (home / sys.argv[1] / 'settings.json').exists()\n"
        "assert not any(os.environ.get(k) for k in "
        "('OPENAI_API_KEY', 'CODEX_API_KEY', 'ANTHROPIC_API_KEY'))\n"
        "print('local-auth-ok', flush=True)\n"
    )
    argv = [sys.executable, "-u", "-c", script, login.dir, login.file]
    credentials = RunCredentials(
        codex=ProviderCredential(api_key="personal"),
        claude_code=ProviderCredential(api_key="personal"),
    )

    def request(runner_login: bool, creds: RunCredentials) -> ConversationProcessRequest:
        return ConversationProcessRequest(
            operation="start",
            command=ConversationCommand(
                argv=list(argv),
                provider=provider,
                bindings=[login.binding],
                runner_login=runner_login,
                credentials=creds,
            ),
        )

    pool = ConversationProcessPool()
    started = await asyncio.wait_for(
        pool.handle(None, str(root), req=request(True, credentials)), 10.0
    )
    output = await asyncio.wait_for(
        _conversation_poll(pool, None, str(root), started.id), 10.0
    )
    assert output.strip() == "local-auth-ok"
    await pool.handle(
        None,
        str(root),
        req=ConversationProcessRequest(operation="stop", id=started.id),
    )
    staged = root / "home" / login.dir / login.file
    assert not staged.exists()
    assert login_file.read_text(encoding="utf-8") == "{}"

    staged.write_text("{}", encoding="utf-8")
    with pytest.raises(Exception, match="API Key"):
        await pool.handle(
            None, str(root), req=request(False, RunCredentials())
        )
    assert not staged.exists()

    login_file.unlink()
    with pytest.raises(Exception, match="本机登录态不可用"):
        await pool.handle(
            None, str(root), req=request(True, RunCredentials())
        )


async def test_conversation_runner_login_supports_claude_oauth_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    config_dir = tmp_path / "host-claude"
    config_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "runner-fixture")
    script = (
        "import os, pathlib\n"
        "assert os.environ.get('CLAUDE_CODE_OAUTH_TOKEN') == 'runner-fixture'\n"
        "assert not (pathlib.Path(os.environ['CLAUDE_CONFIG_DIR']) / "
        "'.credentials.json').exists()\n"
        "print('ok', flush=True)\n"
    )
    request = ConversationProcessRequest(
        operation="start",
        command=ConversationCommand(
            provider="claude-code",
            bindings=["claude-code"],
            runner_login=True,
            argv=[sys.executable, "-u", "-c", script],
        ),
    )
    pool = ConversationProcessPool()
    started = await asyncio.wait_for(
        pool.handle(None, str(root), req=request), 10.0
    )
    output = await asyncio.wait_for(
        _conversation_poll(pool, None, str(root), started.id), 10.0
    )
    assert output.strip() == "ok"


ORIGINAL_CODEX = (
    '{"auth_mode":"chatgpt","tokens":{"account_id":"acct-1",'
    '"access_token":"fake-access","refresh_token":"r1"},"last_refresh":"2026-11-01"}'
)
REFRESHED_CODEX = (
    '{"auth_mode":"chatgpt","tokens":{"account_id":"acct-1",'
    '"access_token":"fake-access","refresh_token":"r2"},"last_refresh":"2026-11-17"}'
)


def _setup_codex_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, Path, Path, Any]:
    login = runner_login_spec("codex")
    assert login is not None
    host = tmp_path / "host"
    host.mkdir(parents=True)
    auth_dir = tmp_path / "auth-state"
    auth_dir.mkdir()
    monkeypatch.setenv(login.config_env, str(host))
    monkeypatch.setenv("AGENTFLOW_RUNNER_AUTH_DIR", str(auth_dir))
    path = host / login.file
    path.write_text(ORIGINAL_CODEX, encoding="utf-8")
    if not WIN32:
        os.chmod(path, 0o600)
    root = tmp_path / "root"
    root.mkdir()
    cleanup, _env = prepare_conversation_runner_login(str(root), login, True)
    return login, host, root / "home" / login.dir / login.file, cleanup


def test_runner_login_rejects_sandbox_token_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    login, host, copy, cleanup = _setup_codex_login(tmp_path, monkeypatch)
    copy.write_text(REFRESHED_CODEX, encoding="utf-8")
    cleanup()
    host_path = host / login.file
    assert host_path.read_text(encoding="utf-8") == ORIGINAL_CODEX
    if not WIN32:
        assert (host_path.stat().st_mode & 0o777) == 0o600
    assert not copy.exists()
    assert len(list(host.iterdir())) == 1

    login, host, _copy, cleanup = _setup_codex_login(
        tmp_path / "unchanged", monkeypatch
    )
    host_path = host / login.file
    before = host_path.stat().st_mtime_ns
    cleanup()
    after = host_path.stat().st_mtime_ns
    assert after == before and host_path.read_text(encoding="utf-8") == ORIGINAL_CODEX

    login, host, copy, cleanup = _setup_codex_login(
        tmp_path / "host-first", monkeypatch
    )
    host_refresh = (
        '{"auth_mode":"chatgpt","tokens":{"account_id":"acct-1",'
        '"access_token":"fake-access","refresh_token":"host"},"last_refresh":"2026-11-17"}'
    )
    host_path = host / login.file
    host_path.write_text(host_refresh, encoding="utf-8")
    copy.write_text(REFRESHED_CODEX, encoding="utf-8")
    cleanup()
    assert host_path.read_text(encoding="utf-8") == host_refresh

    login, host, copy, cleanup = _setup_codex_login(
        tmp_path / "other-account", monkeypatch
    )
    copy.write_text(
        '{"auth_mode":"chatgpt","tokens":{"account_id":"acct-evil",'
        '"refresh_token":"x"},"last_refresh":"2026-11-17"}',
        encoding="utf-8",
    )
    cleanup()
    assert (host / login.file).read_text(encoding="utf-8") == ORIGINAL_CODEX


def test_runner_login_rejects_planted_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    login, host, copy, cleanup = _setup_codex_login(tmp_path, monkeypatch)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(REFRESHED_CODEX, encoding="utf-8")
    copy.unlink()
    try:
        copy.symlink_to(elsewhere)
    except OSError as exc:
        if WIN32:
            pytest.skip(f"symlink unavailable: {exc}")
        raise
    cleanup()
    assert (host / login.file).read_text(encoding="utf-8") == ORIGINAL_CODEX


async def test_conversation_runner_login_rejects_edits_through_process_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    login = runner_login_spec("codex")
    assert login is not None
    host = tmp_path / "host"
    host.mkdir()
    auth_dir = tmp_path / "auth-state"
    auth_dir.mkdir()
    monkeypatch.setenv(login.config_env, str(host))
    monkeypatch.setenv("AGENTFLOW_RUNNER_AUTH_DIR", str(auth_dir))
    monkeypatch.setenv("OPENAI_API_KEY", "")
    original = (
        '{"auth_mode":"chatgpt","tokens":{"account_id":"acct-1",'
        '"access_token":"fake-access","refresh_token":"r1"}}'
    )
    refreshed = (
        '{"auth_mode":"chatgpt","tokens":{"account_id":"acct-1",'
        '"access_token":"fake-access","refresh_token":"r2"}}'
    )
    (host / login.file).write_text(original, encoding="utf-8")
    root = tmp_path / "root"
    root.mkdir()
    script = (
        "import os, pathlib, sys\n"
        "target = pathlib.Path(os.environ['CODEX_HOME']) / 'auth.json'\n"
        "target.write_text(sys.argv[2], encoding='utf-8')\n"
        "print('refreshed', flush=True)\n"
    )
    pool = ConversationProcessPool()
    started = await asyncio.wait_for(
        pool.handle(
            None,
            str(root),
            req=ConversationProcessRequest(
                operation="start",
                command=ConversationCommand(
                    argv=[sys.executable, "-u", "-c", script, "refresh", refreshed],
                    provider="codex",
                    bindings=[login.binding],
                    runner_login=True,
                ),
            ),
        ),
        10.0,
    )
    output = await asyncio.wait_for(
        _conversation_poll(pool, None, str(root), started.id), 10.0
    )
    assert output.strip() == "refreshed"
    await pool.handle(
        None,
        str(root),
        req=ConversationProcessRequest(operation="stop", id=started.id),
    )
    staged = root / "home" / login.dir / login.file
    assert not staged.exists()
    assert (host / login.file).read_text(encoding="utf-8") == original


def _probe_credential(provider: str, account: str, access: str, refresh: str) -> bytes:
    if provider == "codex":
        doc: dict[str, Any] = {
            "auth_mode": "chatgpt",
            "last_refresh": "2026-11-17T00:00:00Z",
            "tokens": {
                "account_id": account,
                "id_token": "fake-id-token",
                "access_token": access,
                "refresh_token": refresh,
            },
        }
    elif provider == "claude-code":
        doc = {
            "claudeAiOauth": {
                "accessToken": access,
                "refreshToken": refresh,
                "expiresAt": 0,
                "scopes": ["user:profile", "user:inference"],
                "subscriptionType": "fake-plan",
                "rateLimitTier": "fake-tier",
            }
        }
    elif provider == "agy":
        doc = {
            "auth_method": "consumer",
            "id_token_email": account + "@example.test",
            "token": {
                "access_token": access,
                "refresh_token": refresh,
                "expiry": "2026-12-01T00:00:00Z",
                "token_type": "Bearer",
            },
        }
    else:
        raise AssertionError(f"unknown test provider: {provider}")
    return json.dumps(doc, separators=(",", ":")).encode("utf-8")


@pytest.mark.parametrize("provider", ["codex", "claude-code", "agy"])
def test_runner_login_sandbox_edits_not_written_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    login = runner_login_spec(provider)
    assert login is not None
    cases = [
        ("edited token pair", "account-a", "fake-renewed-a", "fake-rotated-a"),
        ("whole account swap", "account-b", "fake-access-b", "fake-refresh-b"),
        ("swap with forged local identity", "account-a", "fake-access-b", "fake-refresh-b"),
        ("refresh token only", "account-a", "fake-access-a", "fake-refresh-b"),
    ]
    original = _probe_credential(provider, "account-a", "fake-access-a", "fake-refresh-a")
    for name, metadata, access, refresh in cases:
        case_dir = tmp_path / name.replace(" ", "-")
        home = case_dir / "home"
        home.mkdir(parents=True)
        auth_state = case_dir / "auth-state"
        auth_state.mkdir()
        monkeypatch.setenv("AGENTFLOW_RUNNER_AUTH_DIR", str(auth_state))
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "")
        monkeypatch.setenv("SSH_CONNECTION", "127.0.0.1 1 127.0.0.1 2")
        source = home / login.dir / login.file
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(original)
        workspace = case_dir / "workspace"
        workspace.mkdir()
        cleanup, _env = prepare_conversation_runner_login(str(workspace), login, True)
        assert cleanup is not None
        candidate = _probe_credential(provider, metadata, access, refresh)
        copy_path = workspace / "home" / login.dir / login.file
        copy_path.write_bytes(candidate)
        cleanup()
        got = source.read_bytes()
        accepted = got == candidate
        assert not accepted, f"{provider}/{name}: sandbox edit was accepted"
        assert got == original, f"{provider}/{name}: rejection changed the host login"
