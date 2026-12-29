"""Native CLI self-update support."""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile

from hhcortex.domain.models import RunnerMaintenanceResult

from .detect import default_providers, extra_search_paths

log = logging.getLogger(__name__)

_ENV_ALLOWLIST = (
    "HOME",
    "USERPROFILE",
    "USER",
    "LOGNAME",
    "LANG",
    "SHELL",
    "TMPDIR",
    "LOCALAPPDATA",
    "APPDATA",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
)


def cli_lists_update(ctx, binary: str, subcommand: str) -> bool:
    env = cli_update_environment(binary)
    env_map = dict(item.split("=", 1) for item in env)
    try:
        completed = subprocess.run(
            [binary, "--help"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=4,
            cwd=tempfile.gettempdir(),
            env=env_map,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if completed.returncode != 0:
        return False
    text = completed.stdout.decode("utf-8", errors="replace")
    in_commands = False
    base = os.path.basename(binary)
    for line in text.split("\n"):
        trimmed = line.strip()
        lowered = trimmed.lower()
        if lowered in ("commands:", "available commands:", "available subcommands:"):
            in_commands = True
            continue
        if lowered == "":
            continue
        if line == trimmed:
            in_commands = False
        if not in_commands:
            continue
        fields = trimmed.split()
        if not fields:
            continue
        name = fields[0]
        if name == base and len(fields) > 1:
            name = fields[1]
        if subcommand in name.split("|"):
            return True
    return False


def cli_update_environment(binary: str) -> list[str]:
    paths = [os.path.dirname(binary), *extra_search_paths(), os.environ.get("PATH", "")]
    env = [
        "PATH=" + os.pathsep.join(paths),
        "CI=1",
        "NO_COLOR=1",
    ]
    for key in _ENV_ALLOWLIST:
        value = os.environ.get(key)
        if value is not None:
            env.append(key + "=" + value)
    return env


def cli_update_manual_result() -> RunnerMaintenanceResult:
    return RunnerMaintenanceResult(
        status="manual",
        message="请在执行机器上使用该 CLI 原来的安装方式更新",
    )


def _cli_update_env_map(binary: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in cli_update_environment(binary):
        if "=" in item:
            key, value = item.split("=", 1)
            result[key] = value
    return result


def cli_update_requires_manual(output: str) -> bool:
    lowered = (output or "").lower()
    for message in (
        "update manually",
        "upgrade manually",
        "manual update",
        "manual upgrade",
        "update through the package manager",
        "use your package manager",
        "not supported for this installation",
        "not installed via",
        "cannot self-update",
    ):
        if message in lowered:
            return True
    return False


def apply_native_cli_update(daemon, ctx, runtime) -> RunnerMaintenanceResult:
    index = next((i for i, spec in enumerate(default_providers) if spec.kind == runtime.provider), -1)
    if index < 0 or not default_providers[index].update or not runtime.binary_path:
        return cli_update_manual_result()
    spec = default_providers[index]
    if not cli_lists_update(ctx, runtime.binary_path, spec.update):
        return cli_update_manual_result()
    if not daemon.update_mu.acquire(blocking=False):
        return RunnerMaintenanceResult(status="failed", message="机器上有运行中的工作，请空闲后重试")
    try:
        if daemon.update_ready or daemon.runner_execution_active():
            return RunnerMaintenanceResult(status="failed", message="机器上有运行中的工作，请空闲后重试")
        try:
            directory = tempfile.mkdtemp(prefix="hhcortex-cli-update-")
        except OSError:
            return RunnerMaintenanceResult(status="failed", message="无法创建 CLI 更新目录")
        try:
            try:
                completed = subprocess.run(
                    [runtime.binary_path, spec.update],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=45 * 60,
                    cwd=directory,
                    env=_cli_update_env_map(runtime.binary_path),
                    check=False,
                )
                output = completed.stdout.decode("utf-8", errors="replace")
                err: BaseException | None = None if completed.returncode == 0 else RuntimeError(f"exit status {completed.returncode}")
            except (OSError, subprocess.TimeoutExpired) as exc:
                output = ""
                err = exc
            if not _ctx_cancelled(ctx) and cli_update_requires_manual(output):
                return cli_update_manual_result()
            if err is not None:
                log.warning("native CLI update (%s): %s", runtime.provider, err)
                return RunnerMaintenanceResult(
                    status="failed",
                    message="CLI 自更新失败，请检查执行机器的网络和安装状态",
                )
            daemon.refresh_runtimes(ctx)
            daemon.wake_heartbeat()
            for updated in daemon.current_runtimes():
                if updated.provider != runtime.provider or updated.version == "":
                    continue
                status = "current" if updated.version == runtime.version else "updated"
                return RunnerMaintenanceResult(status=status, version=updated.version)
            return RunnerMaintenanceResult(
                status="failed",
                message="CLI 更新后无法读取版本，请在执行机器上检查安装",
            )
        finally:
            _remove_tree(directory)
    finally:
        daemon.update_mu.release()


def _ctx_cancelled(ctx) -> bool:
    try:
        return ctx is not None and ctx.is_set() if hasattr(ctx, "is_set") else bool(ctx and getattr(ctx, "cancelled", lambda: False)())
    except Exception:
        return False


def _remove_tree(path: str) -> None:
    import shutil

    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


__all__ = [
    "apply_native_cli_update",
    "cli_lists_update",
    "cli_update_environment",
    "cli_update_manual_result",
    "cli_update_requires_manual",
]