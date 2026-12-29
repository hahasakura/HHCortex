"""Claude Code installation helpers."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat as stat_module
import tempfile
import threading
from typing import Any

from .cli_install_progress import (
    CLI_INSTALL_INSTALLING,
    CLI_INSTALL_VERIFYING,
    CLIInstallReporter,
    report_phase,
)

# ClaudeCodeVersion is installed from npm on first use. Published platform
# images do not redistribute Claude Code, so each installation downloads it
# from Anthropic's registry package itself.
CLAUDE_CODE_VERSION = "2.1.326"

claude_install_mu = threading.Lock()


def runtime_cli_dir() -> str:
    """Shared directory (AGENTFLOW_RUNTIME_CLI_DIR) holding on-demand CLIs."""
    return os.environ.get("AGENTFLOW_RUNTIME_CLI_DIR", "").strip()


CLAUDE_CODE_PACKAGE_BINARY = os.path.join(
    "node_modules", "@anthropic-ai", "claude-code", "bin", "claude.exe"
)


def claude_code_binary(root: str) -> str:
    return os.path.join(root, "claude-code", CLAUDE_CODE_VERSION, CLAUDE_CODE_PACKAGE_BINARY)


def claude_code_bin_dir() -> str:
    """The npm bin directory exposing the on-demand `claude`."""
    return os.path.join(runtime_cli_dir(), "claude-code", CLAUDE_CODE_VERSION, "node_modules", ".bin")


def file_is_executable(path: str) -> bool:
    if path == "":
        return False
    try:
        info = os.stat(path)
    except OSError:
        return False
    return stat_module.S_ISREG(info.st_mode) and (stat_module.S_IMODE(info.st_mode) & 0o111) != 0


def user_home_dir() -> tuple[str, Exception | None]:
    """Return the user's home directory (HOME on Unix, USERPROFILE on Windows)."""
    if os.name == "nt":
        home = os.environ.get("USERPROFILE", "")
        if home == "":
            drive = os.environ.get("HOMEDRIVE", "")
            path = os.environ.get("HOMEPATH", "")
            home = drive + path
        if home == "":
            return "", RuntimeError("%USERPROFILE% is not defined")
        return home, None
    home = os.environ.get("HOME", "")
    if home == "":
        return "", RuntimeError("$HOME is not defined")
    return home, None


def tail_output(out: bytes | str) -> str:
    """Trim output and keep its last 2000 bytes."""
    if isinstance(out, bytes):
        text = out.decode("utf-8", errors="replace").strip()
    else:
        text = out.strip()
    if len(text.encode("utf-8")) > 2000:
        raw = text.encode("utf-8")
        text = "…" + raw[-2000:].decode("utf-8", errors="replace")
    return text


def exit_status_text(returncode: int) -> str:
    if returncode >= 0:
        return f"exit status {returncode}"
    signum = -returncode
    try:
        import signal

        name = signal.Signals(signum).name.lower().removeprefix("sig")
        return f"signal: {name}"
    except (ValueError, ImportError):
        return f"signal: {signum}"


def _look_path(name: str) -> str | None:
    return shutil.which(name)


def _spawn_failure(name: str, exc: OSError) -> str:
    if isinstance(exc, FileNotFoundError):
        return f'exec: "{name}": executable file not found in $PATH'
    return str(exc)


async def run_combined(
    argv: list[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> tuple[bytes, str | None]:
    """Run a command and capture combined output, returning (output, error text)."""
    executable = argv[0]
    if executable and os.path.dirname(executable) == "":
        resolved = shutil.which(executable)
        if resolved is not None:
            executable = resolved
    try:
        proc = await asyncio.create_subprocess_exec(
            executable,
            *argv[1:],
            cwd=cwd or None,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as exc:
        return b"", _spawn_failure(argv[0], exc)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return b"", "context deadline exceeded"
    if proc.returncode != 0:
        return out, exit_status_text(proc.returncode)
    return out, None


async def resolve_claude_code(ctx: Any = None) -> str:
    """Return a claude executable: one on PATH, otherwise the pinned install."""
    del ctx
    path = _look_path("claude")
    if path is not None:
        return path
    return await ensure_claude_code()


async def ensure_claude_code(ctx: Any = None, report: CLIInstallReporter | None = None) -> str:
    root = runtime_cli_dir()
    if root == "":
        raise RuntimeError("claude CLI 未安装")
    binary = claude_code_binary(root)
    if file_is_executable(binary):
        return binary
    await asyncio.to_thread(claude_install_mu.acquire)
    try:
        if file_is_executable(binary):
            return binary
        parent = os.path.join(root, "claude-code")
        try:
            os.makedirs(parent, 0o755, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(f"prepare Claude Code directory: {exc}") from exc
        try:
            stage = tempfile.mkdtemp(prefix=".install-", dir=parent)
        except OSError as exc:
            raise RuntimeError(f"prepare Claude Code install: {exc}") from exc
        try:
            try:
                os.chmod(stage, 0o755)
            except OSError as exc:
                raise RuntimeError(str(exc)) from exc
            install_argv = [
                "npm",
                "install",
                "--prefix",
                stage,
                "--no-audit",
                "--no-fund",
                "--omit=dev",
                "--save-exact",
                "@anthropic-ai/claude-code@" + CLAUDE_CODE_VERSION,
            ]
            report_phase(report, CLI_INSTALL_INSTALLING)
            out, err = await run_combined(install_argv, cwd=stage, timeout=_ctx_timeout(ctx))
            if err is not None:
                raise RuntimeError(
                    f"install Claude Code {CLAUDE_CODE_VERSION} from npm: {err}: {tail_output(out)}"
                )
            staged = os.path.join(stage, CLAUDE_CODE_PACKAGE_BINARY)
            report_phase(report, CLI_INSTALL_VERIFYING)
            out, err = await run_combined([staged, "--version"], timeout=_ctx_timeout(ctx))
            if err is not None:
                raise RuntimeError(
                    f"installed Claude Code does not run on this platform: {err}: {tail_output(out)}"
                )
            target = os.path.join(parent, CLAUDE_CODE_VERSION)
            try:
                os.rename(stage, target)
            except OSError as exc:
                if not file_is_executable(binary):
                    raise RuntimeError(f"activate Claude Code install: {exc}") from exc
            return binary
        finally:
            if os.path.isdir(stage):
                shutil.rmtree(stage, ignore_errors=True)
    finally:
        claude_install_mu.release()


def _ctx_timeout(ctx: Any) -> float | None:
    if isinstance(ctx, (int, float)) and not isinstance(ctx, bool):
        return float(ctx)
    return None


__all__ = [
    "CLAUDE_CODE_VERSION",
    "claude_code_bin_dir",
    "claude_code_binary",
    "ensure_claude_code",
    "file_is_executable",
    "resolve_claude_code",
    "runtime_cli_dir",
    "tail_output",
    "user_home_dir",
]