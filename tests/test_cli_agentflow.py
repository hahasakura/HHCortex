"""Tests for hhcortex.cli.agentflow."""

from __future__ import annotations

import asyncio
import io
import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from hhcortex import credcrypt
from hhcortex.cli import agentflow
from hhcortex.managedcli import ManagedCLIError, Report
from hhcortex.repo.bot_credentials import CredentialReport

ENV_KEYS = (
    "AGENTFLOW_AUTH_REQUIRED",
    "AGENTFLOW_CREDENTIAL_KEYS",
    "AGENTFLOW_DRAIN_TIMEOUT",
    "AGENTFLOW_EXECUTE_RUNS",
    "AGENTFLOW_INSTANCE_ID",
    "AGENTFLOW_LISTEN_FD",
    "AGENTFLOW_MANAGED_CLI_CONFIG",
    "AGENTFLOW_MANAGED_CLI_ROOT",
    "AGENTFLOW_MCP_TOKEN",
    "AGENTFLOW_MYSQL_DSN",
    "AGENTFLOW_READY_FD",
    "AGENTFLOW_ROLE",
    "AGENTFLOW_RUN_LEASE_TTL",
    "AGENTFLOW_SESSION_SECRET",
    "AGENTFLOW_WORKSPACE",
    "NOTIFY_SOCKET",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


# ---------------------------------------------------------------------------
# Managed CLI updater shutdown matrix (TestManagedCLIShutdown)
# ---------------------------------------------------------------------------


def test_managed_cli_shutdown_matrix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_CONFIG", "invalid-policy.json")
    cases = [
        ("worker", True, str(tmp_path)),
        ("all", True, str(tmp_path)),
        ("api", True, str(tmp_path)),
        ("runner", True, str(tmp_path)),
        ("worker", False, str(tmp_path)),
        ("all", False, str(tmp_path)),
        ("worker", True, ""),
        ("all", True, "  "),
    ]
    for role, execute, root in cases:
        monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_ROOT", root)
        ctx = agentflow.CancelContext()
        ctx.cancel()
        stop = agentflow.start_managed_cli_updates(ctx, role, execute)
        done = threading.Event()

        def _run_stop(_stop=stop, _done=done) -> None:
            _stop()
            _stop()
            _done.set()

        worker = threading.Thread(target=_run_stop, daemon=True)
        worker.start()
        assert done.wait(3.0), f"shutdown blocked: {role} {execute} {root!r}"


def test_managed_cli_updater_invokes_starter_and_stops(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_ROOT", str(tmp_path))
    ctx = agentflow.CancelContext()
    calls: list[str] = []
    stopped = threading.Event()

    def starter(root: str) -> Any:
        calls.append(root)

        def stop_updater() -> None:
            calls.append("stop")
            stopped.set()

        return stop_updater

    stop = agentflow.start_managed_cli_updates(ctx, "worker", True, start_fn=starter)
    stop_thread = threading.Thread(target=stop, daemon=True)
    stop_thread.start()
    stop_thread.join(3.0)
    assert not stop_thread.is_alive()
    assert calls == [str(tmp_path), "stop"]
    assert stopped.is_set()
    stop()


def test_managed_cli_updater_skips_ineligible(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_ROOT", str(tmp_path))
    called: list[str] = []

    def starter(root: str) -> Any:
        called.append(root)
        return lambda: None

    for role, execute, root in (
        ("api", True, str(tmp_path)),
        ("runner", True, str(tmp_path)),
        ("worker", False, str(tmp_path)),
        ("worker", True, ""),
        ("worker", True, "   "),
    ):
        monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_ROOT", root)
        agentflow.start_managed_cli_updates(agentflow.CancelContext(), role, execute, start_fn=starter)()
    cancelled = agentflow.CancelContext()
    cancelled.cancel()
    monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_ROOT", str(tmp_path))
    agentflow.start_managed_cli_updates(cancelled, "worker", True, start_fn=starter)()
    assert called == []


# ---------------------------------------------------------------------------
# CLI administration (TestCLIAdmin / TestCLIAdminIgnoresLegacyConfig)
# ---------------------------------------------------------------------------


def test_cli_admin_matrix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_CONFIG", str(root / "invalid.json"))
    cases = [
        ("status", "", str(root), 60.0, ""),
        ("update", "", str(root), 1e-9, "context deadline exceeded"),
        ("rollback", "unknown", str(root), 60.0, "known provider"),
        ("rollback", "", str(root), 60.0, "known provider"),
        ("rollback", "codex", str(root), 60.0, "no previous managed version"),
        ("install", "", str(root), 60.0, "invalid -cli-action"),
        ("status", "codex", str(root), 60.0, "only supported with rollback"),
        ("update", "codex", str(root), 60.0, "only supported with rollback"),
        ("status", "", "relative", 60.0, "absolute"),
        ("status", "", "", 60.0, "required"),
        ("status", "", str(root), 0.0, "positive"),
        ("status", "", str(root), -1.0, "positive"),
    ]
    for action, provider, root_value, timeout, want_error in cases:
        monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_ROOT", root_value)
        out = io.StringIO()
        if want_error == "":
            agentflow.run_cli(agentflow.CancelContext(), action, provider, timeout, out)
            json.loads(out.getvalue())
        else:
            with pytest.raises(Exception) as excinfo:
                agentflow.run_cli(agentflow.CancelContext(), action, provider, timeout, out)
            assert want_error in str(excinfo.value)

    monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_ROOT", str(root))
    cancelled = agentflow.CancelContext()
    cancelled.cancel()
    with pytest.raises(agentflow.ContextCanceled):
        agentflow.run_cli(cancelled, "update", "", 60.0, io.StringIO())


def test_cli_admin_ignores_legacy_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for content in ('{"enabled":false}', "invalid JSON"):
        root = tmp_path / "absent" / content[:4]
        config = tmp_path / f"legacy-{abs(hash(content))}.json"
        config.write_text(content, encoding="utf-8")
        monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_ROOT", str(root))
        monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_CONFIG", str(config))
        out = io.StringIO()
        agentflow.run_cli(agentflow.CancelContext(), "status", "", 60.0, out)
        json.loads(out.getvalue())
        with pytest.raises(agentflow.ContextDeadlineExceeded):
            agentflow.run_cli(agentflow.CancelContext(), "update", "", 1e-9, out)
        assert not root.exists()


def test_cli_admin_fake_manager_encoding_and_close(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_ROOT", str(tmp_path))
    managers: list[Any] = []

    class FakeManager:
        def __init__(self) -> None:
            self.error: BaseException | None = None
            self.rollback_provider: str | None = None
            self.closed = False

        async def update(self) -> Report:
            if self.error is not None:
                raise self.error
            return Report(action="update")

        async def rollback(self, provider: str) -> Report:
            self.rollback_provider = provider
            if self.error is not None:
                raise self.error
            return Report(action="rollback", error="partial")

        def close(self) -> None:
            self.closed = True

    def factory(root: str) -> Any:
        assert root == str(tmp_path)
        manager = FakeManager()
        managers.append(manager)
        return manager

    out = io.StringIO()
    agentflow.run_cli(agentflow.CancelContext(), "update", "", 60.0, out, manager_factory=factory)
    assert json.loads(out.getvalue())["action"] == "update"
    assert managers[-1].closed

    out = io.StringIO()
    agentflow.run_cli(agentflow.CancelContext(), "rollback", "codex", 60.0, out, manager_factory=factory)
    payload = json.loads(out.getvalue())
    assert payload["action"] == "rollback"
    assert payload["error"] == "partial"
    assert managers[-1].rollback_provider == "codex"
    assert managers[-1].closed

    manager = FakeManager()
    managers.append(manager)
    manager.error = ManagedCLIError("boom", report=Report(action="partial", error="boom"))
    out = io.StringIO()
    with pytest.raises(ManagedCLIError, match="boom"):
        agentflow.run_cli(
            agentflow.CancelContext(),
            "update",
            "",
            60.0,
            out,
            manager_factory=lambda _root: manager,
        )
    assert json.loads(out.getvalue())["action"] == "partial"
    assert manager.closed

    manager = FakeManager()
    managers.append(manager)
    manager.error = RuntimeError("plain failure")
    out = io.StringIO()
    with pytest.raises(RuntimeError, match="plain failure"):
        agentflow.run_cli(
            agentflow.CancelContext(),
            "update",
            "",
            60.0,
            out,
            manager_factory=lambda _root: manager,
        )
    payload = json.loads(out.getvalue())
    assert payload["action"] == ""
    assert payload["results"] == []
    assert manager.closed


def test_cli_admin_zero_timeout_validation_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_ROOT", str(tmp_path))
    with pytest.raises(ValueError, match="AGENTFLOW_MANAGED_CLI_ROOT and a positive -cli-timeout"):
        agentflow.run_cli(agentflow.CancelContext(), "bogus", "", 0.0, io.StringIO())
    with pytest.raises(ValueError, match="invalid -cli-action"):
        agentflow.run_cli(agentflow.CancelContext(), "bogus", "codex", 60.0, io.StringIO())
    with pytest.raises(ValueError, match="only supported with rollback"):
        agentflow.run_cli(agentflow.CancelContext(), "status", "codex", 60.0, io.StringIO())


# ---------------------------------------------------------------------------
# main exits before services (TestCLIAdminExitsBeforeServices)
# ---------------------------------------------------------------------------


def test_main_cli_admin_exits_before_services(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "absent"
    monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_ROOT", str(root))
    monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_CONFIG", str(root / "invalid.json"))
    monkeypatch.setenv("AGENTFLOW_MYSQL_DSN", "invalid")
    monkeypatch.setenv("AGENTFLOW_ROLE", "invalid")
    cases = [
        (["-cli-action=status"], 0, ""),
        (["-cli-action=update", "-cli-timeout=1ns"], 1, "context deadline exceeded"),
        (
            ["-cli-action=rollback", "-cli-provider=codex", "-cli-timeout=1ns"],
            1,
            "context deadline exceeded",
        ),
        (["-cli-action=unknown"], 1, "invalid -cli-action"),
        (["-cli-action=status", "-cli-timeout=0"], 1, "positive"),
        (["-cli-action=status", "-cli-provider=codex"], 1, "only supported with rollback"),
        (["-cli-action=status", "extra"], 1, "does not accept positional arguments"),
    ]
    for argv, want_code, want_error in cases:
        code = agentflow.main(argv)
        captured = capsys.readouterr()
        assert code == want_code, f"{argv}: stdout={captured.out!r} stderr={captured.err!r}"
        if want_error == "":
            json.loads(captured.out)
        else:
            assert want_error in captured.err
    assert not root.exists()


def test_main_requires_session_secret(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    code = agentflow.main([])
    captured = capsys.readouterr()
    assert code == 1
    assert "AGENTFLOW_SESSION_SECRET is required" in captured.err


def test_main_invalid_role_fails_before_storage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "secret")
    code = agentflow.main(["-role=scheduler"])
    captured = capsys.readouterr()
    assert code == 1
    assert "invalid role" in captured.err
    assert "scheduler" in captured.err


def test_main_help_and_flag_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    assert agentflow.main(["-h"]) == 0
    captured = capsys.readouterr()
    assert captured.err.startswith("Usage of agentflow:")
    assert "-cli-action" in captured.err

    assert agentflow.main(["-unknown"]) == 2
    captured = capsys.readouterr()
    assert "flag provided but not defined: -unknown" in captured.err
    assert "Usage of agentflow:" in captured.err

    monkeypatch.setattr("sys.argv", ["agentflow", "--help"])
    assert agentflow.main() == 0
    assert "Usage of agentflow:" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_resolve_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_ROLE", "")
    assert agentflow.resolve_role("") == "all"
    assert agentflow.resolve_role("API") == "api"
    with pytest.raises(ValueError, match="invalid role"):
        agentflow.resolve_role("scheduler")
    monkeypatch.setenv("AGENTFLOW_ROLE", " Worker ")
    assert agentflow.resolve_role("") == "worker"
    assert agentflow.resolve_role(" api ") == "api"


def test_resolve_workspace_root(monkeypatch: pytest.MonkeyPatch) -> None:
    assert agentflow.resolve_workspace_root("  /tmp/ws  ") == "/tmp/ws"
    monkeypatch.setattr(os.path, "expanduser", lambda _value: "/home/tester")
    assert agentflow.resolve_workspace_root("") == os.path.join("/home/tester", ".agentflow", "workspace")
    monkeypatch.setattr(os.path, "expanduser", lambda _value: "~")
    with pytest.raises(ValueError, match="user home is empty"):
        agentflow.resolve_workspace_root("")


def test_resolve_drain_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_DRAIN_TIMEOUT", "")
    assert agentflow.resolve_drain_timeout() == 7200.0
    monkeypatch.setenv("AGENTFLOW_DRAIN_TIMEOUT", "90s")
    assert agentflow.resolve_drain_timeout() == 90.0
    monkeypatch.setenv("AGENTFLOW_DRAIN_TIMEOUT", "bogus")
    assert agentflow.resolve_drain_timeout() == 7200.0
    monkeypatch.setenv("AGENTFLOW_DRAIN_TIMEOUT", "-5s")
    assert agentflow.resolve_drain_timeout() == 7200.0


def test_dotenv_apply_and_search_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("KEEP_ORIGINAL", "original")
    monkeypatch.setenv("EMPTY_SLOT", "")
    agentflow.apply_dotenv_text(
        "# comment\n"
        "KEEP_ORIGINAL=from-file\n"
        "EMPTY_SLOT=from-file\n"
        'export QUOTED="with quotes"\n'
        "SINGLE='single'\n"
        "NO_EQUALS\n"
        "=ignored\n"
        "\n"
    )
    assert os.environ["KEEP_ORIGINAL"] == "original"
    assert os.environ["EMPTY_SLOT"] == "from-file"
    assert os.environ["QUOTED"] == "with quotes"
    assert os.environ["SINGLE"] == "single"
    monkeypatch.delenv("KEEP_ORIGINAL", raising=False)
    monkeypatch.delenv("EMPTY_SLOT", raising=False)
    monkeypatch.delenv("QUOTED", raising=False)
    monkeypatch.delenv("SINGLE", raising=False)

    root = tmp_path / "project"
    parent = root / "sub"
    child = parent / "deep"
    child.mkdir(parents=True)
    (root / ".env").write_text("DOTENV_SOURCE=root\nDOTENV_ONLY_ROOT=yes\n", encoding="utf-8")
    (parent / ".env").write_text("DOTENV_SOURCE=parent\n", encoding="utf-8")
    monkeypatch.setenv("DOTENV_SOURCE", "")
    monkeypatch.delenv("DOTENV_ONLY_ROOT", raising=False)
    agentflow.load_dotenv(cwd=str(child), executable="")
    assert os.environ["DOTENV_SOURCE"] == "parent"
    assert "DOTENV_ONLY_ROOT" not in os.environ

    # Up to three parents; the executable directory is the fallback.
    deeper = root / "a" / "b" / "c"
    deeper.mkdir(parents=True)
    exe_dir = tmp_path / "bin"
    exe_dir.mkdir()
    (exe_dir / ".env").write_text("DOTENV_EXE=exe-value\n", encoding="utf-8")
    for env_path in (root / ".env", parent / ".env"):
        env_path.unlink()
    agentflow.load_dotenv(cwd=str(deeper), executable=str(exe_dir / "agentflow"))
    assert os.environ["DOTENV_EXE"] == "exe-value"
    monkeypatch.delenv("DOTENV_SOURCE", raising=False)
    monkeypatch.delenv("DOTENV_EXE", raising=False)


def test_dotenv_aliases() -> None:
    assert agentflow.loadDotEnv is agentflow.load_dotenv
    assert agentflow.resolveRole is agentflow.resolve_role
    assert agentflow.resolveWorkspaceRoot is agentflow.resolve_workspace_root
    assert agentflow.resolveDrainTimeout is agentflow.resolve_drain_timeout
    assert agentflow.runCLI is agentflow.run_cli
    assert agentflow.startManagedCLIUpdates is agentflow.start_managed_cli_updates
    assert agentflow.runCredentialAction is agentflow.run_credential_action
    assert agentflow.listenMain is agentflow.listen_main
    assert agentflow.inheritedListener is agentflow.inherited_listener
    assert agentflow.signalReady is agentflow.signal_ready
    assert agentflow.sdNotify is agentflow.sd_notify
    assert agentflow.withoutHandoverEnv is agentflow.without_handover_env
    assert agentflow.predecessorExited is agentflow.predecessor_exited
    assert agentflow.workerHandler is agentflow.worker_handler
    assert agentflow.buildServer is agentflow.build_server


# ---------------------------------------------------------------------------
# Flags and durations
# ---------------------------------------------------------------------------


def test_flag_parsing_defaults_and_forms() -> None:
    defaults = agentflow.parse_flags([])
    assert defaults.addr == ""
    assert defaults.worker_concurrency == 8
    assert defaults.cli_timeout == 4800.0
    assert defaults.browser_image is False
    assert defaults.args == []

    options = agentflow.parse_flags(
        [
            "-addr",
            ":9000",
            "--role=API",
            "-worker-concurrency",
            "0x10",
            "-browser-image=false",
            "-cli-timeout=90s",
            "-credential-action=status",
            "positional",
            "-not-a-flag",
        ]
    )
    assert options.addr == ":9000"
    assert options.role == "API"
    assert options.worker_concurrency == 16
    assert options.browser_image is False
    assert options.cli_timeout == 90.0
    assert options.credential_action == "status"
    assert options.args == ["positional", "-not-a-flag"]

    parsed = agentflow.parse_flags(["--", "-addr", ":1"])
    assert parsed.addr == ""
    assert parsed.args == ["-addr", ":1"]

    truthy = agentflow.parse_flags(["-browser-image"])
    assert truthy.browser_image is True
    # Boolean flags only accept =value; a separate token stays positional.
    separate = agentflow.parse_flags(["-browser-image", "false"])
    assert separate.browser_image is True
    assert separate.args == ["false"]


def test_flag_errors_and_usage() -> None:
    with pytest.raises(agentflow.FlagHelp):
        agentflow.parse_flags(["-h"])
    with pytest.raises(agentflow.FlagHelp):
        agentflow.parse_flags(["--help"])
    with pytest.raises(agentflow.FlagParseError, match="flag provided but not defined: -nope"):
        agentflow.parse_flags(["-nope"])
    with pytest.raises(agentflow.FlagParseError, match="flag needs an argument: -addr"):
        agentflow.parse_flags(["-addr"])
    with pytest.raises(agentflow.FlagParseError, match="bad flag syntax: ---addr"):
        agentflow.parse_flags(["---addr"])
    with pytest.raises(agentflow.FlagParseError, match='invalid value "x" for flag -cli-timeout'):
        agentflow.parse_flags(["-cli-timeout=x"])
    with pytest.raises(agentflow.FlagParseError, match='time: invalid duration "x"'):
        agentflow.parse_flags(["-cli-timeout=x"])
    with pytest.raises(agentflow.FlagParseError, match='invalid value "x" for flag -worker-concurrency'):
        agentflow.parse_flags(["-worker-concurrency=x"])
    with pytest.raises(agentflow.FlagParseError, match='invalid value "maybe" for flag -browser-image'):
        agentflow.parse_flags(["-browser-image=maybe"])

    usage = agentflow.agentflow_flagset().usage_text()
    assert usage.startswith("Usage of agentflow:\n")
    assert usage.index("-addr") < usage.index("-browser-image") < usage.index("-worker-concurrency")
    assert "maximum concurrent node sandboxes for this worker (default 8)" in usage
    assert "total managed CLI operation timeout (default 1h20m0s)" in usage
    assert 'addressed' not in usage


def test_duration_helpers() -> None:
    assert agentflow.parse_go_duration("1h20m0s") == 4800.0
    assert agentflow.parse_go_duration("500ms") == 0.5
    assert agentflow.parse_go_duration("-1.5s") == -1.5
    assert agentflow.parse_go_duration("0") == 0.0
    assert agentflow.parse_go_duration("") is None
    assert agentflow.parse_go_duration("bogus") is None
    assert agentflow.format_go_duration(0) == "0s"
    assert agentflow.format_go_duration(7200) == "2h0m0s"
    assert agentflow.format_go_duration(90) == "1m30s"
    assert agentflow.format_go_duration(1.5) == "1.5s"
    assert agentflow.format_go_duration(0.5) == "500ms"
    assert agentflow.format_go_duration(1.5e-6) == "1.5µs"
    assert agentflow.format_go_duration(5e-9) == "5ns"
    assert agentflow.format_go_duration(-2.5) == "-2.5s"


# ---------------------------------------------------------------------------
# Helper dispatch
# ---------------------------------------------------------------------------


def test_helper_dispatch_mcp_and_git(monkeypatch: pytest.MonkeyPatch) -> None:
    from hhcortex.runtime import git_credential_helper, mcp_call

    async def fake_mcp(args: list[str], stdout: Any = None, stderr: Any = None) -> bool:
        if args and args[0] == "mcp":
            raise SystemExit(7)
        return False

    monkeypatch.setattr(mcp_call, "run_mcp_call_cli", fake_mcp)
    assert agentflow.run_mcp_call_cli(["other"]) is False
    with pytest.raises(SystemExit) as excinfo:
        agentflow.run_mcp_call_cli(["mcp", "x"])
    assert excinfo.value.code == 7
    assert agentflow.main(["mcp"]) == 7

    git_calls: list[list[str]] = []

    def fake_git(args: list[str]) -> int | None:
        git_calls.append(args)
        if args and args[0] == "git-credential":
            return 4
        return None

    monkeypatch.setattr(git_credential_helper, "run_git_helper_cli", fake_git)
    assert agentflow.run_git_helper_cli(["git-credential"]) == 4
    assert agentflow.run_git_helper_cli(["anything"]) is None
    assert agentflow.main(["git-credential"]) == 4
    assert ["git-credential"] in git_calls
    assert agentflow.main(["--invalid-flag"]) == 2


# ---------------------------------------------------------------------------
# Credential administration
# ---------------------------------------------------------------------------


def test_credential_action_status_and_reencrypt() -> None:
    report = CredentialReport(
        current_kid="k2",
        total=3,
        plaintext=1,
        by_kid={"k1": 1, "k2": 1},
        rewrapped=0,
        skipped=0,
        failed=[],
    )
    calls: list[str] = []

    class Store:
        async def bot_credential_status(self) -> CredentialReport:
            calls.append("status")
            return report

        async def reencrypt_bot_credentials(self) -> CredentialReport:
            calls.append("reencrypt")
            return CredentialReport(current_kid="k2", total=1, rewrapped=1, skipped=0, failed=[])

    out = io.StringIO()
    agentflow.run_credential_action(Store(), "status", out)
    assert out.getvalue() == f"bot credentials status: {report}\n"
    out = io.StringIO()
    agentflow.run_credential_action(Store(), "reencrypt", out)
    assert "bot credentials reencrypt:" in out.getvalue()
    assert "rewrapped=1" in out.getvalue()
    assert calls == ["status", "reencrypt"]


def test_credential_action_failures_and_errors() -> None:
    class FailingStore:
        async def bot_credential_status(self) -> CredentialReport:
            return CredentialReport(failed=["bot 1: decrypt failed", "bot 2: decrypt failed"])

    out = io.StringIO()
    with pytest.raises(RuntimeError, match="2 credential\\(s\\) failed"):
        agentflow.run_credential_action(FailingStore(), "status", out)
    assert "failed bot 1: decrypt failed\n" in out.getvalue()
    assert "failed bot 2: decrypt failed\n" in out.getvalue()

    class KeyMissingStore:
        async def reencrypt_bot_credentials(self) -> CredentialReport:
            raise credcrypt.CredentialKeyMissing()

    out = io.StringIO()
    with pytest.raises(RuntimeError, match="AGENTFLOW_CREDENTIAL_KEYS is required for reencrypt"):
        agentflow.run_credential_action(KeyMissingStore(), "reencrypt", out)
    assert "bot credentials reencrypt:" in out.getvalue()
    assert "failed=0" in out.getvalue()

    class BrokenStore:
        async def bot_credential_status(self) -> CredentialReport:
            raise RuntimeError("database down")

    out = io.StringIO()
    with pytest.raises(RuntimeError, match="database down"):
        agentflow.run_credential_action(BrokenStore(), "status", out)
    assert out.getvalue() == ""

    with pytest.raises(ValueError, match="-credential-action must be status or reencrypt"):
        agentflow.run_credential_action(BrokenStore(), "bogus", io.StringIO())


def test_credential_action_camel_alias_and_nested_users() -> None:
    class Users:
        async def BotCredentialStatus(self) -> CredentialReport:
            return CredentialReport(current_kid="k1", total=1)

    class Store:
        users = Users()

    out = io.StringIO()
    agentflow.run_credential_action(Store(), "status", out)
    assert out.getvalue().startswith("bot credentials status: current_kid=k1 total=1")


# ---------------------------------------------------------------------------
# sd_notify / signal_ready
# ---------------------------------------------------------------------------


def test_sd_notify_and_signal_ready(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("NOTIFY_SOCKET", "/tmp/notify.sock")
    captured: list[tuple[str, str]] = []

    def sender(address: str, state: str) -> None:
        captured.append((address, state))

    agentflow.signal_ready(agentflow.HANDOVER_STATUS, sender=sender, pid=1234)
    assert len(captured) == 1
    address, payload = captured[0]
    assert address == "/tmp/notify.sock"
    assert payload == (
        f"MAINPID=1234\nREADY=1\nSTATUS={agentflow.HANDOVER_STATUS}\n"
    )
    assert "handover" in payload

    monkeypatch.setenv("NOTIFY_SOCKET", "@abstract")
    captured.clear()
    agentflow.sd_notify("READY=1", sender=sender)
    assert captured == [("\x00abstract", "READY=1")]

    monkeypatch.setenv("NOTIFY_SOCKET", "")
    captured.clear()
    assert agentflow.sd_notify("READY=1", sender=sender) is None
    assert captured == []

    def failing_sender(_address: str, _state: str) -> None:
        raise OSError("notify failed")

    monkeypatch.setenv("NOTIFY_SOCKET", "/tmp/notify.sock")
    agentflow.signal_ready("serving", sender=failing_sender, pid=1)
    assert "sd_notify: notify failed" in capsys.readouterr().err


def test_signal_ready_writes_ready_fd(monkeypatch: pytest.MonkeyPatch) -> None:
    read_fd, write_fd = os.pipe()
    try:
        if write_fd < 3:
            pytest.skip("pipe fd below 3 on this platform")
        monkeypatch.setenv("AGENTFLOW_READY_FD", str(write_fd))
        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
        agentflow.signal_ready("serving", pid=2)
        assert "AGENTFLOW_READY_FD" not in os.environ
        assert os.read(read_fd, 32) == b"ready\n"
    finally:
        for fd in (read_fd, write_fd):
            try:
                os.close(fd)
            except OSError:
                pass


def test_signal_ready_ignores_invalid_ready_fd(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_READY_FD", "not-a-fd")
    agentflow.signal_ready("serving", pid=2)
    assert "AGENTFLOW_READY_FD" not in os.environ
    monkeypatch.setenv("AGENTFLOW_READY_FD", "2")
    agentflow.signal_ready("serving", pid=2)
    assert "AGENTFLOW_READY_FD" not in os.environ


# ---------------------------------------------------------------------------
# Listen / listener inheritance
# ---------------------------------------------------------------------------


def test_listen_main_binds_or_inherits(monkeypatch: pytest.MonkeyPatch) -> None:
    bound: list[str] = []

    class FakeListener:
        def __init__(self, name: str) -> None:
            self.name = name

    def fake_listen(addr: str) -> FakeListener:
        bound.append(addr)
        return FakeListener(addr)

    monkeypatch.delenv("AGENTFLOW_LISTEN_FD", raising=False)
    ln, inherited = agentflow.listen_main("127.0.0.1:0", listen=fake_listen)
    assert ln.name == "127.0.0.1:0"
    assert inherited is False
    ln, inherited = agentflow.listen_main("", listen=fake_listen)
    assert ln.name == ":http"
    assert inherited is False
    assert bound == ["127.0.0.1:0", ":http"]

    monkeypatch.setenv("AGENTFLOW_LISTEN_FD", "nope")
    with pytest.raises(ValueError, match="invalid AGENTFLOW_LISTEN_FD"):
        agentflow.listen_main("127.0.0.1:0", listen=fake_listen)
    assert "AGENTFLOW_LISTEN_FD" not in os.environ

    monkeypatch.setenv("AGENTFLOW_LISTEN_FD", "2")
    with pytest.raises(ValueError, match="invalid AGENTFLOW_LISTEN_FD"):
        agentflow.listen_main("127.0.0.1:0", listen=fake_listen)

    seen_fds: list[int] = []

    def fake_file_listener(fd: int) -> FakeListener:
        seen_fds.append(fd)
        return FakeListener(f"fd:{fd}")

    monkeypatch.setenv("AGENTFLOW_LISTEN_FD", " 5 ")
    ln, inherited = agentflow.listen_main("127.0.0.1:0", listen=fake_listen, file_listener=fake_file_listener)
    assert ln.name == "fd:5"
    assert inherited is True
    assert seen_fds == [5]
    assert "AGENTFLOW_LISTEN_FD" not in os.environ

    def failing_file_listener(_fd: int) -> Any:
        raise OSError("bad descriptor")

    monkeypatch.setenv("AGENTFLOW_LISTEN_FD", "6")
    with pytest.raises(OSError, match="inherit listener fd 6: bad descriptor"):
        agentflow.listen_main("", listen=fake_listen, file_listener=failing_file_listener)


# ---------------------------------------------------------------------------
# Worker HTTP handler / build_server
# ---------------------------------------------------------------------------


def _test_client(app: Any) -> Any:
    from fastapi.testclient import TestClient

    return TestClient(app)


def test_worker_handler_health_and_controls() -> None:
    class Engine:
        def __init__(self) -> None:
            self.interrupted: list[tuple[str, str]] = []
            self.promoted: list[str] = []
            self.checkpoints: list[tuple[Any, str]] = []

        def active_run_count(self) -> int:
            return 3

        async def handle_run_interrupt(self, token: str, run_id: str) -> tuple[int, str, Any]:
            self.interrupted.append((token, run_id))
            if token != "secret":
                return 401, "unauthorized\n", {}
            return 200, "", {"interrupted": True}

        def handle_queued_run_promotion(self, token: str) -> tuple[int, str]:
            self.promoted.append(token)
            if token != "secret":
                return 401, "unauthorized\n"
            return 204, ""

        async def handle_workspace_checkpoint(self, request: Any, token: str) -> tuple[int, Any]:
            self.checkpoints.append((request, token))
            if token != "secret":
                return 401, "unauthorized\n"
            return 200, {"ok": True}

    engine = Engine()
    client = _test_client(agentflow.worker_handler(engine))
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.text == '{"status":"ok","role":"worker","activeRuns":3}'
    assert response.headers["content-type"] == "application/json; charset=utf-8"

    response = client.post("/api/health")
    assert response.status_code == 405
    assert response.text == "method not allowed\n"
    assert response.headers["content-type"].startswith("text/plain")

    response = client.post("/internal/runs/r1/interrupt", headers={"X-Agentflow-Control-Token": "secret"})
    assert response.status_code == 200
    assert response.text == '{"interrupted":true}\n'
    assert engine.interrupted == [("secret", "r1")]

    response = client.post("/internal/runs/r1/interrupt", headers={"X-Agentflow-Control-Token": "wrong"})
    assert response.status_code == 401
    assert response.text == "unauthorized\n"

    response = client.post("/internal/runs/promote", headers={"X-Agentflow-Control-Token": "secret"})
    assert response.status_code == 204
    assert engine.promoted == ["secret"]

    response = client.post("/internal/runs/promote", headers={"X-Agentflow-Control-Token": "wrong"})
    assert response.status_code == 401

    response = client.post("/internal/workspace-checkpoint", content=b"{bad json")
    assert response.status_code == 400
    assert response.text == "invalid request\n"

    response = client.post(
        "/internal/workspace-checkpoint",
        headers={"X-Agentflow-Control-Token": "secret"},
        json={"runId": "r1", "operation": "checkpoint"},
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert engine.checkpoints[-1][1] == "secret"


def test_worker_handler_missing_engine_methods() -> None:
    class EmptyEngine:
        pass

    client = _test_client(agentflow.worker_handler(EmptyEngine()))
    assert client.get("/api/health").json() == {"status": "ok", "role": "worker", "activeRuns": 0}
    response = client.post("/internal/runs/r1/interrupt")
    assert response.status_code == 500
    assert "interrupts" in response.text
    response = client.post("/internal/runs/promote")
    assert response.status_code == 500
    assert "promotion" in response.text
    response = client.post("/internal/workspace-checkpoint", content=b"{}")
    assert response.status_code == 500
    assert "checkpoints" in response.text


def test_build_server_with_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    from hhcortex.httpapi import domain_registry

    registered: list[Any] = []
    monkeypatch.setattr(domain_registry, "register_all_routes", lambda server: registered.append(server))

    captured: dict[str, Any] = {}

    class FakeServer:
        pass

    server_obj = FakeServer()

    def server_factory(**kwargs: Any) -> FakeServer:
        captured.update(kwargs)
        return server_obj

    app_obj = object()
    web = agentflow.build_server(
        store="store",
        engine="engine",
        basic_user="u",
        basic_pass="p",
        recovery_gate="gate",
        server_factory=server_factory,
        app_factory=lambda _server: app_obj,
    )
    assert web.server is server_obj
    assert web.app is app_obj
    assert registered == [server_obj]
    assert captured["store"] == "store"
    assert captured["basic_user"] == "u"
    assert captured["basic_pass"] == "p"
    assert captured["background"] is web.background
    assert web.background.recovery_gate == "gate"
    app, background = web
    assert app is app_obj
    assert background is web.background


def test_build_server_registers_real_routes() -> None:
    web = agentflow.build_server()
    assert isinstance(web, agentflow.WebServer)
    assert web.app is not None
    assert "runs" in web.server.handlers or len(web.server.handlers) > 0


# ---------------------------------------------------------------------------
# Graceful shutdown
# ---------------------------------------------------------------------------


def test_shutdown_services_order_and_logs() -> None:
    events: list[str] = []

    class Engine:
        def __init__(self) -> None:
            self.active = 2

        def active_run_count(self) -> int:
            return self.active

        async def drain(self, timeout: float) -> None:
            events.append(f"drain:{timeout}")
            self.active = 0

    class Background:
        def inflight(self) -> int:
            return 1

        async def wait_inflight(self, timeout: float) -> None:
            events.append(f"wait_inflight:{timeout}")

        def stop_claiming(self) -> None:
            events.append("stop_claiming")

        def stop(self) -> None:
            events.append("stop")

    class Sync:
        async def stop_mr_state_sync(self) -> None:
            events.append("stop_mr")

        def stop_auto_sync(self) -> None:
            events.append("stop_auto")

    class Store:
        async def close(self) -> None:
            events.append("store_close")

    logs: list[str] = []

    async def http_stopper() -> None:
        events.append("http_stop")

    asyncio.run(
        agentflow.shutdown_services(
            role="all",
            engine=Engine(),
            background=Background(),
            sync_svc=Sync(),
            stop_cli_updates=lambda: events.append("stop_cli"),
            stop_claim=lambda: events.append("stop_claim"),
            drain_timeout=5.0,
            store=Store(),
            http_stopper=http_stopper,
            notify=logs.append,
        )
    )
    assert events[0] == "stop_claim"
    assert "stop_claiming" in events
    assert events.index("stop_mr") < events.index("stop_auto")
    assert events.index("stop_cli") < events.index("drain:5.0")
    assert events.index("drain:5.0") < events.index("wait_inflight:5.0")
    assert events.index("wait_inflight:5.0") < events.index("http_stop")
    assert events.index("http_stop") < events.index("stop")
    assert events.index("stop") < events.index("store_close")
    assert "all local runs drained" in logs
    assert any("waiting up to 5s for 1 in-process task(s)" in line for line in logs)
    assert "all in-process tasks drained" in logs


def test_shutdown_services_drain_timeout_logs() -> None:
    class Engine:
        def active_run_count(self) -> int:
            return 2

        async def drain(self, _timeout: float) -> None:
            raise TimeoutError("context deadline exceeded")

    class Background:
        def inflight(self) -> int:
            return 1

        async def wait_inflight(self, _timeout: float) -> None:
            raise TimeoutError("context deadline exceeded")

    logs: list[str] = []
    asyncio.run(
        agentflow.shutdown_services(
            role="worker",
            engine=Engine(),
            background=Background(),
            sync_svc=None,
            stop_cli_updates=lambda: None,
            stop_claim=lambda: None,
            drain_timeout=0.5,
            notify=logs.append,
        )
    )
    assert any("drain timeout with 2 active run(s)" in line for line in logs)
    assert any("drain timeout with 1 in-process task(s)" in line for line in logs)


def test_run_async_open_store_failure_returns_one(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agentflow, "set_repository_cache_root", lambda _root: None)

    def failing_open(_dsn: str) -> Any:
        raise RuntimeError("invalid DSN")

    options = agentflow.AgentflowOptions(role="api", workspaces=str(tmp_path / "ws"))
    code = asyncio.run(agentflow.run_async(options, open_store_fn=failing_open))
    captured = capsys.readouterr()
    assert code == 1
    assert "invalid DSN" in captured.err


def test_run_async_requires_valid_dsn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agentflow, "set_repository_cache_root", lambda _root: None)

    class Store:
        def set_credential_keyring(self, _keyring: Any) -> None:
            return None

        def storage_info(self) -> dict[str, Any]:
            return {"driver": "mysql", "database": True}

    options = agentflow.AgentflowOptions(role="api", workspaces=str(tmp_path / "ws"))
    code = asyncio.run(agentflow.run_async(options, open_store_fn=lambda _dsn: Store()))
    captured = capsys.readouterr()
    assert code == 1
    assert "invalid DSN" in captured.err