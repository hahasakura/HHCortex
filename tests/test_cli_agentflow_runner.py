"""Tests for hhcortex.cli.agentflow_runner."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
from pathlib import Path
from typing import Any

import pytest

from hhcortex.cli import agentflow_runner
from hhcortex.domain import constants
from hhcortex.runner import update as update_module

ENV_KEYS = (
    "AGENTFLOW_MANAGED_CLI_ROOT",
    "AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN",
    "AGENTFLOW_RUNNER_CONCURRENCY",
    "AGENTFLOW_RUNNER_NAME",
    "AGENTFLOW_RUNNER_STATE_PATH",
    "AGENTFLOW_RUNNER_WORKSPACE",
    "AGENTFLOW_SERVER_URL",
    "DOTENV_SERVER",
    "DOTENV_TOKEN",
    "R_EMPTY",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(agentflow_runner, "daemon_factory", None)
    monkeypatch.setattr(agentflow_runner, "exec_hook", None)
    monkeypatch.setattr(agentflow_runner, "locate_hook", None)


# --- CLI runner entry point tests ---


def test_concurrency_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    cases = [
        ("", 3),
        ("   ", 3),
        ("5", 5),
        (" 7 ", 7),
        ("0", 3),
        ("-2", 3),
        ("abc", 3),
    ]
    for raw, want in cases:
        monkeypatch.setenv("AGENTFLOW_RUNNER_CONCURRENCY", raw)
        assert agentflow_runner.concurrency_from_env(3) == want
    assert agentflow_runner.concurrency_from_env(4, {"AGENTFLOW_RUNNER_CONCURRENCY": "+9"}) == 9
    huge = str(1 << 64)
    assert agentflow_runner.concurrency_from_env(4, {"AGENTFLOW_RUNNER_CONCURRENCY": huge}) == 4


def test_parse_labels() -> None:
    cases = [
        ("", None),
        (" , ,", None),
        ("gpu", ["gpu"]),
        (" gpu , linux,,arm64 ", ["gpu", "linux", "arm64"]),
    ]
    for raw, want in cases:
        assert agentflow_runner.parse_labels(raw) == want


def test_first_non_empty() -> None:
    assert agentflow_runner.first_non_empty() == ""
    assert agentflow_runner.first_non_empty("", "   ", None, " value ") == "value"
    assert agentflow_runner.first_non_empty("", "  ") == ""


def test_load_dotenv_cwd_only_and_precedence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    (parent / ".env").write_text("DOTENV_SERVER=parent\n", encoding="utf-8")
    (child / ".env").write_text(
        "# comment\n"
        "DOTENV_SERVER=child\n"
        "export DOTENV_TOKEN='secret'\n"
        "R_EMPTY=filled\n"
        "NO_EQUALS\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DOTENV_SERVER", "")
    monkeypatch.setenv("R_EMPTY", "")
    monkeypatch.chdir(child)
    agentflow_runner.load_dotenv()
    assert os.environ["DOTENV_SERVER"] == "child"
    assert os.environ["DOTENV_TOKEN"] == "secret"
    assert os.environ["R_EMPTY"] == "filled"

    # An explicit path wins; missing files are ignored.
    other = tmp_path / "other.env"
    other.write_text("DOTENV_SERVER=other\n", encoding="utf-8")
    monkeypatch.setenv("DOTENV_SERVER", "")
    agentflow_runner.load_dotenv(other)
    assert os.environ["DOTENV_SERVER"] == "other"
    agentflow_runner.load_dotenv(tmp_path / "missing.env")


def test_runner_flags_defaults_and_usage() -> None:
    defaults = agentflow_runner.parse_flags([])
    assert defaults.server == ""
    assert defaults.token == ""
    assert defaults.name == ""
    assert defaults.state == ""
    assert defaults.workspace == ""
    assert defaults.concurrency == 1
    assert defaults.heartbeat == 30.0
    assert defaults.long_poll == 35.0
    assert defaults.auto_update is True
    assert defaults.labels == ""
    assert defaults.reuse_run_sandbox is True
    assert defaults.args == []
    assert defaults.state_path == ""
    assert defaults.long_poll_timeout == 35.0

    parsed = agentflow_runner.parse_flags(
        [
            "-server",
            "https://example.test",
            "--token=tok",
            "-name",
            "runner-1",
            "-state=/tmp/state.json",
            "-workspace",
            "/tmp/workspace",
            "-concurrency",
            "5",
            "-heartbeat=45s",
            "-long-poll",
            "40s",
            "-auto-update=false",
            "-labels=gpu, linux",
            "-reuse-run-sandbox=false",
            "positional",
        ]
    )
    assert parsed.server == "https://example.test"
    assert parsed.token == "tok"
    assert parsed.name == "runner-1"
    assert parsed.state == "/tmp/state.json"
    assert parsed.statePath == "/tmp/state.json"
    assert parsed.workspace == "/tmp/workspace"
    assert parsed.concurrency == 5
    assert parsed.heartbeat == 45.0
    assert parsed.long_poll == 40.0
    assert parsed.longPoll == 40.0
    assert parsed.auto_update is False
    assert parsed.autoUpdate is False
    assert parsed.labels == "gpu, linux"
    assert parsed.reuse_run_sandbox is False
    assert parsed.reuseSandbox is False
    assert parsed.args == ["positional"]

    with pytest.raises(agentflow_runner.FlagHelp):
        agentflow_runner.parse_flags(["-h"])
    with pytest.raises(agentflow_runner.FlagParseError, match="flag provided but not defined: -nope"):
        agentflow_runner.parse_flags(["-nope"])
    usage = agentflow_runner.runner_flagset().usage_text()
    assert usage.startswith("Usage of agentflow-runner:\n")
    assert "-heartbeat duration" in usage
    assert "(default 30s)" in usage
    assert "(default 35s)" in usage
    assert "(default true)" in usage
    assert "-server string" in usage


def test_config_from_options_precedence() -> None:
    env = {
        "AGENTFLOW_SERVER_URL": "https://env.test",
        "AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN": " env-token ",
        "AGENTFLOW_RUNNER_STATE_PATH": "/env/state.json",
        "AGENTFLOW_RUNNER_NAME": "env-name",
        "AGENTFLOW_RUNNER_WORKSPACE": " /env/workspace ",
        "AGENTFLOW_RUNNER_CONCURRENCY": " 6 ",
        "AGENTFLOW_MANAGED_CLI_ROOT": " /managed ",
    }
    options = agentflow_runner.parse_flags([])
    cfg = agentflow_runner.config_from_options(options, env)
    assert cfg.server_url == "https://env.test"
    assert cfg.bootstrap_token == "env-token"
    assert cfg.state_path == "/env/state.json"
    assert cfg.name == "env-name"
    assert cfg.default_workspace_root == "/env/workspace"
    assert cfg.max_concurrency == 6
    assert cfg.heartbeat_interval == 30.0
    assert cfg.long_poll_timeout == 35.0
    assert cfg.disable_auto_update is False
    assert cfg.managed_cli_root == "/managed"
    assert cfg.disable_run_sandbox_reuse is False
    assert cfg.labels is None

    override = agentflow_runner.parse_flags(
        [
            "-server=https://flag.test",
            "-token=flag-token",
            "-state=/flag/state.json",
            "-name=flag-name",
            "-workspace=  /raw/workspace  ",
            "-concurrency=7",
            "-heartbeat=12s",
            "-long-poll=13s",
            "-auto-update=false",
            "-labels= gpu, ,linux ",
            "-reuse-run-sandbox=false",
        ]
    )
    cfg = agentflow_runner.config_from_options(override, env)
    assert cfg.server_url == "https://flag.test"
    assert cfg.bootstrap_token == "flag-token"
    assert cfg.state_path == "/flag/state.json"
    assert cfg.name == "flag-name"
    assert cfg.default_workspace_root == "  /raw/workspace  "
    assert cfg.max_concurrency == 6  # env wins over the flag fallback
    assert cfg.heartbeat_interval == 12.0
    assert cfg.long_poll_timeout == 13.0
    assert cfg.disable_auto_update is True
    assert cfg.disable_run_sandbox_reuse is True
    assert cfg.labels == ["gpu", "linux"]

    whitespace = agentflow_runner.parse_flags(["-server=   ", "-workspace=   "])
    cfg = agentflow_runner.config_from_options(whitespace, env)
    assert cfg.server_url == "https://env.test"
    assert cfg.default_workspace_root == "/env/workspace"


def test_normalize_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os.path, "expanduser", lambda _value: "/home/tester")
    monkeypatch.setattr(socket, "gethostname", lambda: "test-host")
    cfg = agentflow_runner.RunnerConfig(
        server_url="https://example.test///",
        managed_cli_root="  /managed  ",
        max_concurrency=0,
        heartbeat_interval=0,
        long_poll_timeout=-1,
    )
    cfg = agentflow_runner.normalize_config(cfg)
    assert cfg.server_url == "https://example.test"
    assert cfg.managed_cli_root == "/managed"
    assert cfg.max_concurrency == 1
    assert cfg.heartbeat_interval == 30.0
    assert cfg.long_poll_timeout == 35.0
    assert cfg.state_path == os.path.join("/home/tester", ".agentflow-runner", "state.json")
    assert cfg.default_workspace_root == os.path.join("/home/tester", ".agentflow-runner", "workspace")
    assert cfg.name == "test-host"

    bounded = agentflow_runner.normalize_config(
        agentflow_runner.RunnerConfig(server_url="https://x", max_concurrency=99, state_path="/state")
    )
    assert bounded.max_concurrency == 32
    assert bounded.state_path == "/state"

    for url in ("", "///"):
        with pytest.raises(ValueError, match="server URL is required"):
            agentflow_runner.normalize_config(agentflow_runner.RunnerConfig(server_url=url))


def test_runner_version_and_aliases() -> None:
    assert agentflow_runner.runner_version() == constants.RunnerVersionRunLimitConcurrency
    assert agentflow_runner.Version() == constants.RunnerVersionRunLimitConcurrency
    assert agentflow_runner.version() == constants.RunnerVersionRunLimitConcurrency
    assert agentflow_runner.concurrencyFromEnv is agentflow_runner.concurrency_from_env
    assert agentflow_runner.parseLabels is agentflow_runner.parse_labels
    assert agentflow_runner.firstNonEmpty is agentflow_runner.first_non_empty
    assert agentflow_runner.loadDotEnv is agentflow_runner.load_dotenv
    assert agentflow_runner.normalizeConfig is agentflow_runner.normalize_config
    assert agentflow_runner.runnerConfigFromOptions is agentflow_runner.config_from_options
    assert agentflow_runner.isUpdateReady is agentflow_runner.is_update_ready
    assert agentflow_runner.restartRunner is agentflow_runner.restart_runner
    assert agentflow_runner.newRunner is agentflow_runner.create_daemon


def test_update_ready_detection() -> None:
    assert agentflow_runner.update_ready_error() == update_module.ERR_UPDATE_READY
    assert agentflow_runner.is_update_ready(None) is False
    assert agentflow_runner.is_update_ready("runner update ready") is True
    assert agentflow_runner.is_update_ready(RuntimeError("runner update ready")) is True
    assert agentflow_runner.is_update_ready(RuntimeError("something else")) is False
    assert agentflow_runner.is_update_ready(update_module.ERR_UPDATE_READY) is True

    class ErrUpdateReady(Exception):
        pass

    class HasCode(Exception):
        code = update_module.ERR_UPDATE_READY

    assert agentflow_runner.is_update_ready(ErrUpdateReady("any message")) is True
    assert agentflow_runner.is_update_ready(HasCode("any message")) is True

    try:
        try:
            raise ValueError("inner")
        except ValueError as inner:
            raise RuntimeError("outer") from inner
    except RuntimeError as outer:
        assert agentflow_runner.is_update_ready(outer) is False

    try:
        try:
            raise RuntimeError(update_module.ERR_UPDATE_READY)
        except RuntimeError as inner:
            raise ValueError("outer") from inner
    except ValueError as outer:
        assert agentflow_runner.is_update_ready(outer) is True


def test_locate_executable_hooks_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agentflow_runner, "locate_hook", lambda: "/opt/runner")
    assert agentflow_runner.locate_executable() == "/opt/runner"
    monkeypatch.setattr(agentflow_runner, "locate_hook", None)
    expected = os.path.realpath(os.sys.executable)
    assert agentflow_runner.locate_executable() == expected

    def failing_current() -> str:
        raise OSError("missing")

    monkeypatch.setattr(update_module, "current_runner_executable", failing_current)
    assert agentflow_runner.locate_executable() == expected

    monkeypatch.setattr(agentflow_runner.sys, "executable", "")
    monkeypatch.setattr(agentflow_runner.sys, "argv", [])
    with pytest.raises(FileNotFoundError):
        agentflow_runner.locate_executable()


def test_runner_signal_context_install_and_stop() -> None:
    original = signal.getsignal(signal.SIGINT)
    ctx = agentflow_runner.RunnerSignalContext()
    ctx.install()
    try:
        installed = signal.getsignal(signal.SIGINT)
        assert installed is not original
        assert callable(installed)
        assert agentflow_runner._agentflow.ctx_cancelled(ctx) is False
    finally:
        ctx.restore()
    assert signal.getsignal(signal.SIGINT) == original
    assert agentflow_runner._agentflow.ctx_cancelled(ctx) is False
    ctx.stop()
    assert agentflow_runner._agentflow.ctx_cancelled(ctx) is True


def test_runner_helper_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    from hhcortex.runtime import git_credential_helper, mcp_call

    async def fake_mcp(args: list[str], **_kwargs: Any) -> bool:
        if args and args[0] == "mcp":
            raise SystemExit(5)
        return False

    monkeypatch.setattr(mcp_call, "run_mcp_call_cli", fake_mcp)
    assert agentflow_runner.main(["mcp"]) == 5

    def fake_git(args: list[str]) -> int | None:
        if args and args[0] == "git-credential":
            return 3
        return None

    monkeypatch.setattr(git_credential_helper, "run_git_helper_cli", fake_git)
    assert agentflow_runner.main(["git-credential"]) == 3

    def failing_mcp(_args: list[str], **_kwargs: Any) -> bool:
        raise RuntimeError("helper exploded")

    monkeypatch.setattr(mcp_call, "run_mcp_call_cli", failing_mcp)
    assert agentflow_runner.main(["anything"]) == 1


def test_main_help_and_parse_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    assert agentflow_runner.main(["-h"]) == 0
    captured = capsys.readouterr()
    assert captured.err.startswith("Usage of agentflow-runner:")
    assert captured.out == ""

    assert agentflow_runner.main(["-nope"]) == 2
    captured = capsys.readouterr()
    assert "flag provided but not defined: -nope" in captured.err
    assert "Usage of agentflow-runner:" in captured.err


def test_main_normal_run_logs_and_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    created: list[agentflow_runner.RunnerConfig] = []

    class Daemon:
        def __init__(self, cfg: agentflow_runner.RunnerConfig) -> None:
            self.cfg = cfg
            self.ctx: Any = None

        def run(self, ctx: Any) -> None:
            self.ctx = ctx
            assert agentflow_runner._agentflow.ctx_cancelled(ctx) is False

    daemon = Daemon(agentflow_runner.RunnerConfig())

    def factory(cfg: agentflow_runner.RunnerConfig) -> Daemon:
        created.append(cfg)
        daemon.cfg = cfg
        return daemon

    monkeypatch.setattr(agentflow_runner, "daemon_factory", factory)
    code = agentflow_runner.main(
        [
            "-server=https://example.test///",
            "-token",
            "tok",
            "-heartbeat=45s",
            "-long-poll",
            "50s",
            "-labels=gpu, linux",
        ]
    )
    assert code == 0
    assert len(created) == 1
    cfg = created[0]
    assert cfg.server_url == "https://example.test"
    assert cfg.bootstrap_token == "tok"
    assert cfg.heartbeat_interval == 45.0
    assert cfg.long_poll_timeout == 50.0
    assert cfg.labels == ["gpu", "linux"]
    assert cfg.state_path.endswith("state.json")
    assert cfg.default_workspace_root.endswith("workspace")
    assert isinstance(daemon.ctx, agentflow_runner.RunnerSignalContext)
    assert agentflow_runner._agentflow.ctx_cancelled(daemon.ctx) is True
    captured = capsys.readouterr()
    expected_version = constants.RunnerVersionRunLimitConcurrency
    assert f"agentflow-runner {expected_version} connecting to https://example.test" in captured.err
    assert "runner stopped" in captured.err


def test_main_loads_dotenv_before_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENTFLOW_SERVER_URL", "")
    (tmp_path / ".env").write_text(
        "AGENTFLOW_SERVER_URL=https://dotenv.test\nAGENTFLOW_RUNNER_BOOTSTRAP_TOKEN=dotenv-token\n",
        encoding="utf-8",
    )
    seen: list[agentflow_runner.RunnerConfig] = []

    class Daemon:
        async def Run(self, _ctx: Any) -> None:
            await asyncio.sleep(0)

    def factory(cfg: agentflow_runner.RunnerConfig) -> Daemon:
        seen.append(cfg)
        return Daemon()

    monkeypatch.setattr(agentflow_runner, "daemon_factory", factory)
    assert agentflow_runner.main([]) == 0
    assert seen[0].server_url == "https://dotenv.test"
    assert seen[0].bootstrap_token == "dotenv-token"
    captured = capsys.readouterr()
    assert "connecting to https://dotenv.test" in captured.err
    assert "runner stopped" in captured.err


def test_main_missing_server_url_fails_before_daemon(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    calls: list[agentflow_runner.RunnerConfig] = []

    def factory(cfg: agentflow_runner.RunnerConfig) -> Any:
        calls.append(cfg)
        raise AssertionError("should not create daemon")

    monkeypatch.setattr(agentflow_runner, "daemon_factory", factory)
    assert agentflow_runner.main([]) == 1
    assert calls == []
    assert "server URL is required" in capsys.readouterr().err


def test_main_daemon_factory_error_and_default_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    def failing_factory(_cfg: agentflow_runner.RunnerConfig) -> Any:
        raise ValueError("load workspace roots: boom")

    monkeypatch.setattr(agentflow_runner, "daemon_factory", failing_factory)
    assert agentflow_runner.main(["-server=https://x"]) == 1
    assert "load workspace roots: boom" in capsys.readouterr().err

    monkeypatch.setattr(agentflow_runner, "daemon_factory", None)
    with pytest.raises(NotImplementedError):
        agentflow_runner.resolve_daemon_factory()
    assert agentflow_runner.main(["-server=https://x"]) == 1
    assert "runner daemon is not available" in capsys.readouterr().err


def test_main_daemon_errors_and_string_result(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    class FailingDaemon:
        def run(self, _ctx: Any) -> None:
            raise RuntimeError("connection refused")

    monkeypatch.setattr(agentflow_runner, "daemon_factory", lambda _cfg: FailingDaemon())
    assert agentflow_runner.main(["-server=https://x"]) == 1
    captured = capsys.readouterr()
    assert "connection refused" in captured.err
    assert "runner stopped" not in captured.err

    class StringDaemon:
        def run(self, _ctx: Any) -> str:
            return "reported failure"

    monkeypatch.setattr(agentflow_runner, "daemon_factory", lambda _cfg: StringDaemon())
    assert agentflow_runner.main(["-server=https://x"]) == 1
    assert "reported failure" in capsys.readouterr().err

    class SystemExitDaemon:
        def run(self, _ctx: Any) -> None:
            raise SystemExit(3)

    monkeypatch.setattr(agentflow_runner, "daemon_factory", lambda _cfg: SystemExitDaemon())
    assert agentflow_runner.main(["-server=https://x"]) == 3


def test_main_update_ready_restarts_via_exec_hook(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agentflow_runner.sys, "argv", ["agentflow-runner", "-server=https://x"])

    class ReadyDaemon:
        def run(self, _ctx: Any) -> None:
            raise RuntimeError(update_module.ERR_UPDATE_READY)

    monkeypatch.setattr(agentflow_runner, "daemon_factory", lambda _cfg: ReadyDaemon())
    monkeypatch.setattr(agentflow_runner, "locate_hook", lambda: "/opt/new/runner")
    exec_calls: list[tuple[str, list[str], dict[str, str]]] = []

    def fake_exec(binary: str, argv: list[str], env: Any) -> None:
        exec_calls.append((binary, list(argv), dict(env)))

    monkeypatch.setattr(agentflow_runner, "exec_hook", fake_exec)
    assert agentflow_runner.main(["-server=https://x"]) == 0
    captured = capsys.readouterr()
    assert "restarting updated runner" in captured.err
    assert "runner stopped" not in captured.err
    assert exec_calls == [
        (
            "/opt/new/runner",
            ["agentflow-runner", "-server=https://x"],
            dict(os.environ),
        )
    ]


def test_main_update_ready_locate_and_exec_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    class ReadyDaemon:
        def run(self, _ctx: Any) -> None:
            raise RuntimeError(update_module.ERR_UPDATE_READY)

    monkeypatch.setattr(agentflow_runner, "daemon_factory", lambda _cfg: ReadyDaemon())

    def bad_locate() -> str:
        raise OSError("cannot locate")

    monkeypatch.setattr(agentflow_runner, "locate_hook", bad_locate)
    assert agentflow_runner.main(["-server=https://x"]) == 1
    assert "locate updated runner: cannot locate" in capsys.readouterr().err

    monkeypatch.setattr(agentflow_runner, "locate_hook", lambda: "/opt/new/runner")

    def bad_exec(_binary: str, _argv: list[str], _env: Any) -> None:
        raise OSError("exec denied")

    monkeypatch.setattr(agentflow_runner, "exec_hook", bad_exec)
    assert agentflow_runner.main(["-server=https://x"]) == 1
    assert "restart updated runner: exec denied" in capsys.readouterr().err


def test_main_update_ready_detected_by_cause(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    class WrappedReadyDaemon:
        def run(self, _ctx: Any) -> None:
            try:
                raise RuntimeError(update_module.ERR_UPDATE_READY)
            except RuntimeError as inner:
                raise ValueError("wrapped") from inner

    monkeypatch.setattr(agentflow_runner, "daemon_factory", lambda _cfg: WrappedReadyDaemon())
    monkeypatch.setattr(agentflow_runner, "locate_hook", lambda: "/opt/new/runner")
    called: list[str] = []
    monkeypatch.setattr(
        agentflow_runner,
        "exec_hook",
        lambda binary, _argv, _env: called.append(binary),
    )
    assert agentflow_runner.main(["-server=https://x"]) == 0
    assert called == ["/opt/new/runner"]
    assert "restarting updated runner" in capsys.readouterr().err