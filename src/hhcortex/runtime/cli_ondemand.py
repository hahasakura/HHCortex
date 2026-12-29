"""On-demand CLI installation helpers."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from typing import Any

from .agent_cli import AGENT_CLI_CURSOR, agent_cli_label, shell_single_quote
from .claude_install import (
    claude_code_binary,
    ensure_claude_code,
    file_is_executable,
    run_combined,
    runtime_cli_dir,
    tail_output,
    user_home_dir,
)
from .cli_install_progress import (
    CLI_INSTALL_INSTALLING,
    CLI_INSTALL_PREPARING,
    CLI_INSTALL_VERIFYING,
    CLIInstallReporter,
    report_phase,
)

CURSOR_INSTALLER_URL = "https://cursor.com/install"
AGY_INSTALLER_URL = "https://antigravity.google/cli/install.sh"

# DeepSeekHarnessVersion is the dsh release the Dockerfile bundles and an
# installation without it downloads.
DEEP_SEEK_HARNESS_VERSION = "0.2.2-rc.1"

CURSOR_CLI_BINARY = "cursor-agent"


@dataclass
class OnDemandCLI:
    engine: str = ""
    binary: str = ""
    package: str = ""
    installer_url: str = ""
    relax_engines: bool = False
    bundled: bool = False


onDemandCLI = OnDemandCLI

# A single-slot gate: a second caller waits until the first finishes.
on_demand_install_slot = threading.Lock()


def on_demand_cli_catalog() -> dict[str, OnDemandCLI]:
    return {
        "codex": OnDemandCLI(engine="codex", binary="codex", package="@openai/codex", bundled=True),
        "codebuddy": OnDemandCLI(
            engine="codebuddy", binary="codebuddy", package="@tencent-ai/codebuddy-code", bundled=True
        ),
        "claude-code": OnDemandCLI(
            engine="claude-code", binary="claude", package="@anthropic-ai/claude-code"
        ),
        "opencode": OnDemandCLI(engine="opencode", binary="opencode", package="opencode-ai"),
        "cursor": OnDemandCLI(
            engine="cursor", binary=CURSOR_CLI_BINARY, installer_url=CURSOR_INSTALLER_URL
        ),
        "agy": OnDemandCLI(engine="agy", binary="agy", installer_url=AGY_INSTALLER_URL),
        "kimi": OnDemandCLI(engine="kimi", binary="kimi", package="@moonshot-ai/kimi-code"),
        "pi": OnDemandCLI(engine="pi", binary="pi", package="@earendil-works/pi-coding-agent"),
        "dsh": OnDemandCLI(
            engine="dsh",
            binary="dsh",
            package="@deepseek-ai/dsh@" + DEEP_SEEK_HARNESS_VERSION,
            relax_engines=True,
            bundled=True,
        ),
    }


def on_demand_installable(engine: str) -> bool:
    return engine in on_demand_cli_catalog()


def on_demand_cli_path(engine: str) -> tuple[str, bool]:
    spec = on_demand_cli_catalog().get(engine)
    if spec is None:
        return "", False
    if engine == AGENT_CLI_CURSOR:
        from .cursor_install import shared_cursor_cli_path

        path = shared_cursor_cli_path()
        if file_is_executable(path):
            return path, True
    path = on_demand_binary(spec)
    if path == "" or not file_is_executable(path):
        return "", False
    return path, True


def on_demand_binary(spec: OnDemandCLI) -> str:
    if spec.installer_url != "":
        home, err = user_home_dir()
        if err is not None or home.strip() == "":
            return ""
        return os.path.join(home, ".local", "bin", spec.binary)
    root = runtime_cli_dir()
    if root == "":
        return ""
    if spec.engine == "claude-code":
        return claude_code_binary(root)
    return os.path.join(root, spec.engine, "current", "node_modules", ".bin", spec.binary)


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:
            return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            return bool(cancelled())
        except Exception:
            return False
    return False


async def install_on_demand_cli(ctx: Any, engine: str) -> str:
    return await install_on_demand_cli_with_progress(ctx, engine, None)


async def install_on_demand_cli_with_progress(
    ctx: Any, engine: str, report: CLIInstallReporter | None = None
) -> str:
    spec = on_demand_cli_catalog().get(engine)
    if spec is None:
        raise RuntimeError(f"不能从对话安装 {engine}")
    while not on_demand_install_slot.acquire(blocking=False):
        if _ctx_cancelled(ctx):
            raise RuntimeError("等待安装超时或已取消：context canceled")
        await asyncio.sleep(0.01)
    try:
        report_phase(report, CLI_INSTALL_PREPARING)
        path, ok = on_demand_cli_path(engine)
        if ok:
            return path
        try:
            if spec.engine == "claude-code":
                path = await ensure_claude_code(ctx, report)
            elif spec.engine == AGENT_CLI_CURSOR:
                from .cursor_install import prepare_shared_cursor_cli, shared_cursor_cli_path

                if shared_cursor_cli_path() != "":
                    path = await prepare_shared_cursor_cli(ctx, True, report)
                else:
                    path = await _install_script_engine(ctx, spec, report)
            elif spec.installer_url != "":
                path = await _install_script_engine(ctx, spec, report)
            else:
                path = await install_npm_cli(ctx, spec, report)
        except Exception as exc:
            raise RuntimeError(f"安装 {on_demand_cli_label(spec.engine)} 失败：{exc}") from exc
        return path
    finally:
        on_demand_install_slot.release()


async def _install_script_engine(ctx: Any, spec: OnDemandCLI, report: CLIInstallReporter | None) -> str:
    home, home_err = user_home_dir()
    if home_err is not None or home.strip() == "":
        raise RuntimeError("无法确定安装用户的主目录")
    from .cli_script_install import install_script_cli

    return await install_script_cli(ctx, spec, home, report)


def on_demand_cli_label(engine: str) -> str:
    if engine == "codex":
        return "Codex"
    if engine == "codebuddy":
        return "CodeBuddy"
    if engine == "claude-code":
        return "Claude Code"
    return agent_cli_label(engine)


async def install_npm_cli(ctx: Any, spec: OnDemandCLI, report: CLIInstallReporter | None) -> str:
    root = runtime_cli_dir()
    if root == "":
        raise RuntimeError("没有配置 CLI 安装目录")
    if shutil.which("npm") is None:
        raise RuntimeError("服务器上没有 npm，无法安装")
    parent = os.path.join(root, spec.engine)
    try:
        os.makedirs(parent, 0o755, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"准备安装目录失败：{exc}") from exc
    try:
        stage = tempfile.mkdtemp(prefix=".install-", dir=parent)
    except OSError as exc:
        raise RuntimeError(f"准备安装目录失败：{exc}") from exc
    try:
        try:
            os.chmod(stage, 0o755)
        except OSError as exc:
            raise RuntimeError(str(exc)) from exc
        argv = ["npm", *npm_cli_install_args(stage, spec)]
        report_phase(report, CLI_INSTALL_INSTALLING)
        out, err = await run_combined(argv, cwd=stage)
        if err is not None:
            raise RuntimeError(install_command_error(ctx, err, out))
        report_phase(report, CLI_INSTALL_VERIFYING)
        return activate_npm_stage(parent, stage, spec.binary)
    finally:
        if os.path.isdir(stage):
            shutil.rmtree(stage, ignore_errors=True)


def npm_cli_install_args(stage: str, spec: OnDemandCLI) -> list[str]:
    args = ["install", "--prefix", stage, "--no-audit", "--no-fund", "--omit=dev", "--save-exact"]
    if spec.relax_engines:
        args.append("--engine-strict=false")
    else:
        args.append("--engine-strict")
    args.append(spec.package)
    return args


def activate_npm_stage(parent: str, stage: str, binary: str) -> str:
    staged = os.path.join(stage, "node_modules", ".bin", binary)
    if not file_is_executable(staged):
        raise RuntimeError(f"安装后没有找到可执行文件 {binary}")
    target = os.path.join(parent, "current")
    try:
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target)
        elif os.path.lexists(target):
            os.remove(target)
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    try:
        os.rename(stage, target)
    except OSError as exc:
        raise RuntimeError(f"启用安装结果失败：{exc}") from exc
    return os.path.join(target, "node_modules", ".bin", binary)


SCRIPT_CLI_INSTALLER_BODY = """installer_file=$(mktemp)
trap 'rm -f "$installer_file"' EXIT
download_installer() {
  curl -fsSL --proto '=https' --tlsv1.2 --connect-timeout 10 --max-time 45 -o "$installer_file" "$installer_url"
}
if ! download_installer; then
  sleep 1
  download_installer
fi
bash -o pipefail "$installer_file" >&2"""


def script_cli_installer(url: str) -> str:
    """The sandbox installer script that downloads and runs the official installer."""
    return "installer_url=" + shell_single_quote(url) + "\n" + SCRIPT_CLI_INSTALLER_BODY


INSTALL_ERROR_LIMIT = 180


def install_command_error(ctx: Any, err: Any, out: bytes | str) -> str:
    err_text = str(err)
    deadline = isinstance(err, TimeoutError) or err_text in ("context deadline exceeded", "context canceled")
    if _ctx_cancelled(ctx) or deadline:
        return "安装超时或已取消"
    text = " ".join(tail_output(out).split())
    if text == "":
        text = err_text
    runes = list(text)
    if len(runes) > INSTALL_ERROR_LIMIT:
        head, tail = INSTALL_ERROR_LIMIT * 2 // 5, INSTALL_ERROR_LIMIT * 3 // 5 - 1
        cause = text.find(" reason: ")
        if cause >= 0:
            end = len(list(text[:cause])) + tail
            if end < len(runes):
                return "".join(runes[:head]) + "…" + "".join(runes[end - tail : end])
        text = "".join(runes[:head]) + "…" + "".join(runes[len(runes) - tail :])
    return text


__all__ = [
    "AGY_INSTALLER_URL",
    "CURSOR_CLI_BINARY",
    "CURSOR_INSTALLER_URL",
    "DEEP_SEEK_HARNESS_VERSION",
    "INSTALL_ERROR_LIMIT",
    "OnDemandCLI",
    "activate_npm_stage",
    "install_command_error",
    "install_npm_cli",
    "install_on_demand_cli",
    "install_on_demand_cli_with_progress",
    "npm_cli_install_args",
    "onDemandCLI",
    "on_demand_binary",
    "on_demand_cli_catalog",
    "on_demand_cli_label",
    "on_demand_cli_path",
    "on_demand_installable",
    "script_cli_installer",
]