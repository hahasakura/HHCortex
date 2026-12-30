"""Conversation workspace sandbox configuration and CLI provisioning."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import sys
from typing import Any

from .conversation_assets import CONVERSATION_GUARD_FILES
from .conversation_docker_process import TOOLCHAIN_PATH_SETUP

DOCKER_CLI_SHARED_PATH = "/opt/hhcortex/conversation-cli/bin:/opt/hhcortex/conversation-cli/.local/bin"
DOCKER_CLI_SHARED_PATH_SETUP = "PATH=" + DOCKER_CLI_SHARED_PATH + ":$PATH\nexport PATH\n"

DOCKER_CLI_PROBE = """cli_path=$(command -v "$1") || exit 127
[ -f "$cli_path" ] && [ -x "$cli_path" ] || exit 127
printf '%s\\n' "$cli_path"
"""

CONVERSATION_CLI_IDENTITY_SETUP = r"""python3 - "$1" "$2" "$3" <<'HHCORTEX_CLI_IDENTITY'
import fcntl, pwd, sys
uid, gid = map(int, sys.argv[1:3])
home = sys.argv[3]
try:
    pwd.getpwuid(uid)
except KeyError:
    if not home.startswith("/") or any(c in home for c in "\0:\r\n"):
        sys.exit("Invalid native CLI HOME for passwd identity")
    try:
        with open("/etc/passwd", "a+", encoding="utf-8") as passwd:
            fcntl.flock(passwd, fcntl.LOCK_EX)
            try:
                pwd.getpwuid(uid)
            except KeyError:
                name = "hhcortex-cli-" + str(uid)
                names = {entry.pw_name for entry in pwd.getpwall()}
                while name in names:
                    name += "_"
                passwd.seek(0)
                previous = passwd.read()
                prefix = "" if not previous or previous.endswith("\n") else "\n"
                passwd.write(prefix + f"{name}:!:{uid}:{gid}:HHCortex CLI:{home}:/bin/false\n")
                passwd.flush()
    except OSError as err:
        sys.exit(f"Native CLI UID {uid} has no passwd entry; add it to the workspace image or allow /etc/passwd writes during preparation: {err}")
    pwd.getpwuid(uid)
HHCORTEX_CLI_IDENTITY
"""

AGY_INSTALLER_URL = "https://antigravity.google/cli/install.sh"
CURSOR_INSTALLER_URL = "https://cursor.com/install"
DEEPSEEK_HARNESS_VERSION = "0.2.2-rc.1"


def _shell_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def script_cli_installer(url: str) -> str:
    return (
        "installer_url="
        + _shell_single_quote(url)
        + "\n"
        + """installer_file=$(mktemp)
trap 'rm -f "$installer_file"' EXIT
download_installer() {
  curl -fsSL --proto '=https' --tlsv1.2 --connect-timeout 10 --max-time 45 -o "$installer_file" "$installer_url"
}
if ! download_installer; then
  sleep 1
  download_installer
fi
bash -o pipefail "$installer_file" >&2"""
    )


def _conversation_binary(provider: str) -> str:
    if provider == "codebuddy":
        return "codebuddy"
    if provider == "codex":
        return "codex"
    if provider == "claude-code":
        return "claude"
    if provider == "cursor":
        return "cursor-agent"
    return provider


def _file_is_executable(path: str) -> bool:
    try:
        info = os.stat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and (info.st_mode & 0o111) != 0


def explicit_native_cli_path(provider: str) -> str:
    override = "AGENTFLOW_" + provider.upper().replace("-", "_") + "_BIN"
    if provider == "claude-code":
        override = "AGENTFLOW_CLAUDE_BIN"
    binary = (os.environ.get(override) or "").strip()
    if binary != "" and _file_is_executable(binary):
        return binary
    return ""


def on_demand_cli_path(provider: str) -> tuple[str, bool]:
    try:
        from . import cli_ondemand  # type: ignore[attr-defined]

        fn = getattr(cli_ondemand, "on_demand_cli_path", None)
        if fn is not None:
            return fn(provider)
    except ImportError:
        pass
    return "", False


def _unwrap(sandbox: Any) -> Any:
    current = sandbox
    for _ in range(16):
        method = getattr(current, "unwrap", None)
        if not callable(method):
            break
        inner = method()
        if inner is None or inner is current:
            break
        current = inner
    return current


def _class_name(obj: Any) -> str:
    return type(obj).__name__


async def configure_conversation_sandbox(ctx: Any, sandbox: Any, root: str) -> None:
    root = os.path.abspath(root)
    os.makedirs(os.path.join(root, "ws"), mode=0o700, exist_ok=True)
    inner = _unwrap(sandbox)
    name = _class_name(inner)
    if "processsandbox" in name.lower():
        await _configure_process_conversation_sandbox(inner, root)
        return
    if "dockersandbox" not in name.lower():
        raise ValueError("对话工作区只支持 Docker 或 native 沙箱")
    gate = getattr(inner, "exec_gate", None)
    if gate is None:
        gate = getattr(inner, "execGate", None)
    if gate is not None and hasattr(gate, "__aenter__"):
        async with gate:
            await _configure_docker(inner, ctx, root)
        return
    if gate is not None and hasattr(gate, "acquire"):
        gate.acquire()
        try:
            await _configure_docker(inner, ctx, root)
        finally:
            if hasattr(gate, "release"):
                gate.release()
        return
    await _configure_docker(inner, ctx, root)


async def _configure_docker(sandbox: Any, ctx: Any, root: str) -> None:
    requirements = getattr(sandbox, "requirements", None)
    if requirements is None:
        requirements = getattr(sandbox, "sandbox_requirements", None)
    current = getattr(requirements, "conversation_root", "") if requirements is not None else ""
    if current == root:
        return
    if requirements is not None:
        requirements.conversation_root = root
    try:
        recreate = getattr(sandbox, "recreate", None)
        if recreate is not None:
            result = recreate(ctx)
            if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
                await result
    except Exception:
        if requirements is not None:
            requirements.conversation_root = current
        raise


async def _configure_process_conversation_sandbox(sandbox: Any, root: str) -> None:
    driver = getattr(sandbox, "driver", "")
    if callable(driver):
        driver = driver()
    if driver not in ("bwrap", "seatbelt"):
        raise ValueError("对话工作区只支持 Docker 或 native 沙箱")
    os.makedirs(os.path.join(root, "home"), mode=0o700, exist_ok=True)
    requirements = getattr(sandbox, "requirements", None)
    if requirements is not None:
        requirements.conversation_root = root


def conversation_guard_mounts(root: str) -> list[str]:
    parents, files = conversation_guard_paths(root)
    mounts: list[str] = []
    for parent in parents:
        mounts.extend(["-v", parent + ":" + parent])
    for file in files:
        mounts.extend(["-v", file + ":" + file + ":ro"])
    return mounts


def conversation_guard_paths(root: str) -> tuple[list[str], list[str]]:
    anchors: dict[str, bool] = {}
    files: list[str] = []
    home_root = os.path.join(root, "home")
    for rel in CONVERSATION_GUARD_FILES:
        file = os.path.join(root, rel.replace("/", os.sep))
        parent = os.path.dirname(file)
        while parent != home_root:
            anchors[parent] = True
            next_parent = os.path.dirname(parent)
            if next_parent == parent:
                break
            parent = next_parent
        os.makedirs(os.path.dirname(file), mode=0o700, exist_ok=True)
        if not os.path.exists(file):
            with open(file, "wb") as handle:
                handle.write(b"{}")
            try:
                os.chmod(file, 0o600)
            except OSError:
                pass
        files.append(file)
    return sorted(anchors.keys()), files


def resolve_native_conversation_binary(provider: str) -> str:
    binary = _conversation_binary(provider)
    path = explicit_native_cli_path(provider)
    if path != "":
        return path
    root = (os.environ.get("AGENTFLOW_MANAGED_CLI_ROOT") or "").strip()
    if root != "":
        try:
            from hhcortex.managedcli import read_inventory

            inventory = read_inventory(root)
            result = inventory.binary_for(provider)
            if isinstance(result, tuple):
                path, ok = result
                if ok:
                    return path
            elif result:
                return str(result)
        except Exception:
            pass
    found = shutil.which(binary)
    if found:
        return found
    try:
        home = os.path.expanduser("~")
    except Exception:
        home = ""
    if home.strip() != "":
        candidate = os.path.join(home, ".local", "bin", binary)
        if _file_is_executable(candidate):
            return candidate
    for candidate in ("/usr/local/bin/" + binary, "/usr/bin/" + binary):
        if _file_is_executable(candidate):
            return candidate
    on_demand, ok = on_demand_cli_path(provider)
    if ok:
        return on_demand
    raise ValueError(f"执行机器未安装 CLI {provider}：executable file not found in PATH")


async def ensure_conversation_cli(ctx: Any, sandbox: Any, provider: str, home: str) -> str:
    inner = _unwrap(sandbox)
    name = _class_name(inner).lower()
    if "processsandbox" in name:
        return resolve_native_conversation_binary(provider)
    if "dockersandbox" not in name:
        raise ValueError("对话工作区只支持 Docker 或 native 沙箱")
    gate = getattr(inner, "exec_gate", None)
    if gate is not None and hasattr(gate, "acquire") and hasattr(gate, "release") and hasattr(gate, "RLock"):
        pass
    try:
        return await ensure_docker_cli(ctx, inner, provider, home)
    finally:
        pass


def docker_cli_setup(provider: str, binary: str) -> str:
    catalog = {
        "codex": {"Package": "@openai/codex", "InstallerURL": "", "RelaxEngines": False},
        "codebuddy": {"Package": "@tencent-ai/codebuddy-code", "InstallerURL": "", "RelaxEngines": False},
        "claude-code": {"Package": "@anthropic-ai/claude-code", "InstallerURL": "", "RelaxEngines": False},
        "opencode": {"Package": "opencode-ai", "InstallerURL": "", "RelaxEngines": False},
        "cursor": {"Package": "", "InstallerURL": CURSOR_INSTALLER_URL, "RelaxEngines": False},
        "agy": {"Package": "", "InstallerURL": AGY_INSTALLER_URL, "RelaxEngines": False},
        "kimi": {"Package": "@moonshot-ai/kimi-code", "InstallerURL": "", "RelaxEngines": False},
        "pi": {"Package": "@earendil-works/pi-coding-agent", "InstallerURL": "", "RelaxEngines": False},
        "dsh": {
            "Package": "@deepseek-ai/dsh@" + DEEPSEEK_HARNESS_VERSION,
            "InstallerURL": "",
            "RelaxEngines": True,
        },
    }
    try:
        from . import cli_ondemand  # type: ignore[attr-defined]

        catalog_fn = getattr(cli_ondemand, "on_demand_cli_catalog", None)
        if catalog_fn is not None:
            raw_catalog = catalog_fn()
            converted = {}
            for key, spec in raw_catalog.items():
                if isinstance(spec, dict):
                    converted[key] = spec
                else:
                    converted[key] = {
                        "Package": getattr(spec, "package", ""),
                        "InstallerURL": getattr(spec, "installer_url", ""),
                        "RelaxEngines": getattr(spec, "relax_engines", False),
                    }
            catalog = converted
    except ImportError:
        pass
    spec = catalog.get(provider) or {"Package": "", "InstallerURL": "", "RelaxEngines": False}
    installer = ""
    package = spec.get("Package") or spec.get("package") or ""
    installer_url = spec.get("InstallerURL") or spec.get("installer_url") or ""
    relax = spec.get("RelaxEngines", spec.get("relax_engines", False))
    if package != "":
        flags = "--engine-strict=false " if relax else ""
        installer = (
            "npm install --no-audit --no-fund "
            + flags
            + "--prefix /opt/hhcortex/conversation-cli "
            + _shell_single_quote(package)
            + " >&2\nln -sf ../node_modules/.bin/"
            + _shell_single_quote(binary)
            + " /opt/hhcortex/conversation-cli/bin/"
            + _shell_single_quote(binary)
        )
    elif installer_url != "":
        installer = "export HOME=/opt/hhcortex/conversation-cli\n" + script_cli_installer(installer_url)
    elif provider == "zcode":
        installer = (
            "echo 'ZCode CLI 未安装；请在工作区镜像中预装官方 ZCode CLI 并将 zcode 加入 PATH' >&2; exit 1"
        )
    else:
        raise ValueError(f"不支持的会话CLI {provider}")
    return (
        "set -eu\n"
        + DOCKER_CLI_SHARED_PATH_SETUP
        + TOOLCHAIN_PATH_SETUP
        + """export TAR_OPTIONS=--no-same-owner
if ! command -v python3 >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then apt-get update >&2 && apt-get install -y python3 >&2
  elif command -v apk >/dev/null 2>&1; then apk add --no-cache python3 >&2
  else echo 'Python3 is required for native CLI hooks and process supervision' >&2; exit 1; fi
fi
"""
        + CONVERSATION_CLI_IDENTITY_SETUP
        + 'if [ "$4" = install ]; then\nmkdir -p /opt/hhcortex/conversation-cli/bin\n'
        + installer
        + "\nfi\n"
        + "python3 -c 'import json,urllib.request'\n"
    )


def conversation_setup_output(output: bytes | str) -> str:
    def trim(data: bytes) -> bytes:
        if len(data) > 3000:
            data = data[-3000:]
        return data

    if isinstance(output, str):
        return conversation_setup_output(output.encode("utf-8"))
    return trim(output).decode("utf-8", errors="replace").strip()


async def _run_command(ctx: Any, argv: list[str], timeout: float | None = None) -> tuple[int, bytes]:
    from .container_command import resolve_container_argv

    resolved = resolve_container_argv(list(argv))
    if resolved and os.path.dirname(resolved[0]) == "":
        found = shutil.which(resolved[0])
        if found is not None:
            resolved[0] = found
    proc = await asyncio.create_subprocess_exec(
        *resolved,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise TimeoutError("context deadline exceeded") from None
    return proc.returncode or 0, out or b""


async def ensure_docker_cli(ctx: Any, sandbox: Any, provider: str, home: str) -> str:
    binary = _conversation_binary(provider)
    setup = docker_cli_setup(provider, binary)
    name = getattr(sandbox, "name", "")
    profile = getattr(sandbox, "profile", None)
    env = getattr(profile, "environment", {}) if profile is not None else {}
    toolchain = []
    if hasattr(sandbox, "toolchain_cli_exec_env"):
        result = sandbox.toolchain_cli_exec_env(binary)
        if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
            result = await result
        toolchain = list(result or [])
    deadline = 600.0
    code, identity = await _run_command(
        ctx, ["docker", "exec", "--workdir", "/", name, "sh", "-c", "id -u; id -g"], timeout=deadline
    )
    if code != 0:
        raise RuntimeError(f"读取工作区 CLI 用户失败: exit status {code}: {conversation_setup_output(identity)}")
    ids = identity.decode("utf-8", errors="replace").split()
    if len(ids) != 2:
        raise RuntimeError("工作区 CLI 用户未返回 UID/GID")
    for value in ids:
        try:
            parsed = int(value)
        except ValueError:
            raise RuntimeError("工作区 CLI 用户返回了无效 UID/GID") from None
        if parsed <= 0 and value != "0" or value.startswith("-") or parsed >= (1 << 32) - 1:
            raise RuntimeError("工作区 CLI 用户返回了无效 UID/GID")
    task_args = ["exec", "--workdir", "/", *toolchain, name, "sh", "-lc"]
    task_path_setup = DOCKER_CLI_SHARED_PATH_SETUP + TOOLCHAIN_PATH_SETUP
    probe_code, probe_out = await _run_command(
        ctx,
        ["docker", *task_args, task_path_setup + DOCKER_CLI_PROBE, "hhcortex-cli-available", binary],
        timeout=deadline,
    )
    install_mode = "reuse"
    if probe_code != 0:
        if probe_code != 127:
            raise RuntimeError(
                f"探测工作区 CLI {binary} 失败：exit status {probe_code}: {conversation_setup_output(probe_out)}"
            )
        install_mode = "install"
        if provider == "cursor" and sys.platform.startswith("linux"):
            try:
                from .cursor_install import prepare_shared_cursor_cli

                shared_result = await prepare_shared_cursor_cli(ctx, False, None)
                shared = shared_result[0] if isinstance(shared_result, tuple) else shared_result
                if shared:
                    task_path_setup += "PATH=$PATH:" + _shell_single_quote(os.path.dirname(shared)) + "\nexport PATH\n"
                    install_mode = "reuse"
            except Exception:
                pass
    setup_args = ["exec", "--user", "0:0", "--workdir", "/"]
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        if key in env:
            setup_args.extend(["-e", key + "=" + env[key]])
    setup_args.extend(
        [
            *toolchain,
            name,
            "sh",
            "-lc",
            setup,
            "hhcortex-cli-setup",
            ids[0],
            ids[1],
            home,
            install_mode,
        ]
    )
    setup_code, setup_out = await _run_command(ctx, ["docker", *setup_args], timeout=deadline)
    if setup_code != 0:
        raise RuntimeError(
            f"准备 {provider} 原生CLI失败（工作区镜像需支持 Node.js/npm 和 Python3）：exit status {setup_code}: "
            + conversation_setup_output(setup_out)
        )
    check = task_path_setup + "python3 -c 'import os,pwd; pwd.getpwuid(os.geteuid())' || exit\n" + DOCKER_CLI_PROBE
    check_code, check_out = await _run_command(
        ctx,
        ["docker", *task_args, check, "hhcortex-cli-verify", binary],
        timeout=deadline,
    )
    if check_code != 0:
        raise RuntimeError(
            f"验证工作区执行用户可使用 CLI {binary} 失败：exit status {check_code}: "
            + conversation_setup_output(check_out)
        )
    lines = check_out.decode("utf-8", errors="replace").strip().split("\n")
    path = (lines[-1] if lines else "").strip()
    if not path.startswith("/") or any(ch in path for ch in "\r\n\x00"):
        raise RuntimeError(f"工作区执行用户未返回 CLI {binary} 的可执行文件路径")
    return path