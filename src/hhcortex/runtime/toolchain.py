"""Toolchain staging, linking and launcher helpers."""

from __future__ import annotations

import os
import shutil
import struct
import tempfile
import time
from typing import Any

from .claude_install import file_is_executable, run_combined, runtime_cli_dir

# A sandbox of a custom image may lack Node.js, npm or Python 3, which the
# native CLIs and their hooks need. The platform copies its toolchain once.
TOOLCHAIN_ENV = "AGENTFLOW_TOOLCHAIN"

# Paths inside the platform image; tests may point them at a fixture.
toolchain_node_prefix = "/usr/local"
toolchain_python_dir = "/app/python"
toolchain_commit_file = "/app/hhcortex-commit"

TOOLCHAIN_PATH_SETUP = r"""if [ -n "${AGENTFLOW_TOOLCHAIN:-}" ] && [ -r "$AGENTFLOW_TOOLCHAIN/.interp" ]; then
  toolchain_interp=
  read -r toolchain_interp < "$AGENTFLOW_TOOLCHAIN/.interp" || :
  if [ -n "$toolchain_interp" ] && [ -e "$toolchain_interp" ]; then
    PATH=$PATH:$AGENTFLOW_TOOLCHAIN/bin:$AGENTFLOW_TOOLCHAIN/python/bin
    export PATH
  fi
  unset toolchain_interp
fi
"""

# toolchainLockTimeout bounds the wait for another process copying the toolchain.
TOOLCHAIN_LOCK_TIMEOUT = 15 * 60.0

# A test hook called right before a caller waits for the toolchain lock.
def toolchain_before_lock() -> None:
    """No-op hook used by tests before waiting on the toolchain lock."""


def _unlock_file(handle: Any) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        handle.close()
    except OSError:
        pass


def _flock_exclusive(handle: Any, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    if os.name == "nt":
        import msvcrt

        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"\0")
            handle.flush()
        while True:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("context deadline exceeded") from None
                time.sleep(0.05)
    else:
        import fcntl

        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("context deadline exceeded") from None
                time.sleep(0.05)


def lock_toolchain(parent: str) -> Any:
    """Serialize toolchain writers across every process sharing the CLI dir."""
    toolchain_before_lock()
    try:
        os.makedirs(parent, 0o755, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"准备工具链目录失败：{exc}") from exc
    try:
        handle = open(
            os.path.join(parent, ".lock"), "a+b"
        )
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    try:
        _flock_exclusive(handle, TOOLCHAIN_LOCK_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        try:
            handle.close()
        except OSError:
            pass
        raise RuntimeError(f"等待工具链锁失败：{exc}") from exc

    def unlock() -> None:
        _unlock_file(handle)

    return unlock


def _write_stage_file(path: str, data: bytes, mode: int) -> None:
    with open(path, "wb") as handle:
        handle.write(data)
    os.chmod(path, mode)


async def runtime_toolchain_dir() -> str:
    """Return this build's toolchain copy, creating it on first use."""
    dir_path, ok = toolchain_location()
    if not ok:
        return ""
    parent = os.path.dirname(dir_path)
    ready = os.path.join(dir_path, ".ready")
    if os.path.exists(ready):
        return dir_path
    unlock = lock_toolchain(parent)
    try:
        if os.path.exists(ready):
            return dir_path
        try:
            stage = tempfile.mkdtemp(prefix=".stage-", dir=parent)
        except OSError as exc:
            raise RuntimeError(f"准备工具链目录失败：{exc}") from exc
        try:
            try:
                os.chmod(stage, 0o755)
            except OSError as exc:
                raise RuntimeError(str(exc)) from exc
            try:
                await copy_toolchain(stage)
            except Exception as exc:
                raise RuntimeError(f"复制工具链失败：{exc}") from exc
            try:
                _write_stage_file(os.path.join(stage, ".ready"), b"", 0o644)
            except OSError as exc:
                raise RuntimeError(str(exc)) from exc
            try:
                if os.path.isdir(dir_path) and not os.path.islink(dir_path):
                    shutil.rmtree(dir_path)
                elif os.path.lexists(dir_path):
                    os.remove(dir_path)
            except OSError as exc:
                raise RuntimeError(str(exc)) from exc
            try:
                os.rename(stage, dir_path)
            except OSError as exc:
                raise RuntimeError(f"启用工具链失败：{exc}") from exc
            return dir_path
        finally:
            if os.path.isdir(stage):
                shutil.rmtree(stage, ignore_errors=True)
    finally:
        unlock()


# Built-in isolated Dockerfile recipes used only when the
# sandbox lane is not importable yet.
_ISOLATED_DOCKERFILE_HEADER = "FROM node:22-bookworm\nRUN apt-get update && apt-get install -y --no-install-recommends "
_ISOLATED_DOCKERFILE_PACKAGES = (
    "git openssh-client python3 ripgrep ca-certificates curl && rm -rf /var/lib/apt/lists/*\n"
)
_ISOLATED_DOCKERFILE_BASE = _ISOLATED_DOCKERFILE_HEADER + "gh " + _ISOLATED_DOCKERFILE_PACKAGES
_LEGACY_ISOLATED_DOCKERFILE_BASE = _ISOLATED_DOCKERFILE_HEADER + _ISOLATED_DOCKERFILE_PACKAGES
_ISOLATED_DOCKERFILE_CLIS = (
    "RUN npm install -g @openai/codex @anthropic-ai/claude-code\n"
    "ARG CODEBUDDY_PACKAGE=@tencent-ai/codebuddy-code\n"
    'RUN if [ -n "$CODEBUDDY_PACKAGE" ]; then npm install -g "$CODEBUDDY_PACKAGE"; fi\n'
    "WORKDIR /workspace\n"
)
_SEEDED_ISOLATED_DOCKERFILE_CLIS = (
    "RUN npm install -g @openai/codex @anthropic-ai/claude-code @tencent-ai/codebuddy-code\n"
    "WORKDIR /workspace\n"
)
ISOLATED_DOCKERFILE = _ISOLATED_DOCKERFILE_BASE + _ISOLATED_DOCKERFILE_CLIS


def _fallback_isolated_runtime_image(dockerfile: Any) -> str:
    files = getattr(dockerfile, "files", None) or []
    if len(files) != 0:
        return ""
    content = getattr(dockerfile, "content", "")
    built_in = (
        ISOLATED_DOCKERFILE,
        _ISOLATED_DOCKERFILE_BASE + _SEEDED_ISOLATED_DOCKERFILE_CLIS,
        _LEGACY_ISOLATED_DOCKERFILE_BASE + _ISOLATED_DOCKERFILE_CLIS,
        _LEGACY_ISOLATED_DOCKERFILE_BASE + _SEEDED_ISOLATED_DOCKERFILE_CLIS,
    )
    if content not in built_in:
        return ""
    return os.environ.get("AGENTFLOW_ISOLATED_IMAGE", "").strip()


def isolated_runtime_image(dockerfile: Any) -> str:
    try:
        from .sandbox_docker import isolated_runtime_image as sandbox_image

        return sandbox_image(dockerfile)
    except Exception:
        return _fallback_isolated_runtime_image(dockerfile)


def toolchain_location() -> tuple[str, bool]:
    root = runtime_cli_dir()
    if root == "" or not file_is_executable(os.path.join(toolchain_node_prefix, "bin", "node")):
        return "", False
    return os.path.join(root, "toolchain", toolchain_key()), True


def ready_toolchain_dir() -> str:
    """Return the toolchain only when it is already published."""
    dir_path, ok = toolchain_location()
    if not ok:
        return ""
    try:
        os.stat(os.path.join(dir_path, ".ready"))
    except OSError:
        return ""
    return dir_path


def toolchain_key() -> str:
    try:
        with open(toolchain_commit_file, "rb") as handle:
            data = handle.read()
        key = data.decode("utf-8", errors="replace").strip()
        if key != "" and not any(ch in key for ch in "/\\ \t\r\n"):
            return key
    except OSError:
        pass
    try:
        info = os.stat(os.path.join(toolchain_node_prefix, "lib", "node_modules"))
        return "mtime-" + str(int(info.st_mtime))
    except OSError:
        return "default"


async def copy_toolchain(stage: str) -> None:
    bin_dir = os.path.join(stage, "bin")
    modules = os.path.join(stage, "lib", "node_modules")
    os.makedirs(bin_dir, 0o755, exist_ok=True)
    os.makedirs(modules, 0o755, exist_ok=True)
    prefix_bin = os.path.join(toolchain_node_prefix, "bin")
    await copy_preserving(
        bin_dir,
        os.path.join(prefix_bin, "node"),
        os.path.join(prefix_bin, "npm"),
        os.path.join(prefix_bin, "npx"),
    )
    await copy_preserving(modules, os.path.join(toolchain_node_prefix, "lib", "node_modules", "npm"))
    interp = elf_interpreter(os.path.join(prefix_bin, "node"))
    if interp != "":
        _write_stage_file(
            os.path.join(stage, ".interp"), (interp + "\n").encode("utf-8"), 0o644
        )
    try:
        info = os.stat(toolchain_python_dir)
    except OSError:
        return
    if os.path.isdir(toolchain_python_dir) and info is not None:
        await copy_preserving(stage, toolchain_python_dir)


async def ensure_toolchain_cli(dir_path: str, binary: str) -> None:
    """Copy the package behind a bundled CLI into the toolchain at dir."""
    if dir_path == "" or binary == "" or any(ch in binary for ch in "/\\"):
        return
    prefix_bin = os.path.join(toolchain_node_prefix, "bin")
    try:
        target = os.readlink(os.path.join(prefix_bin, binary))
    except OSError:
        return
    pkg, ok = toolchain_package(target)
    if not ok:
        return
    launcher = os.path.join(dir_path, "bin", binary)
    if file_is_executable(launcher):
        return
    unlock = lock_toolchain(os.path.dirname(dir_path))
    try:
        if file_is_executable(launcher):
            return
        await install_toolchain_package(dir_path, binary, pkg)
        link_toolchain_launchers(dir_path, pkg)
    finally:
        unlock()


async def install_toolchain_package(dir_path: str, binary: str, pkg: str) -> None:
    modules = os.path.join(dir_path, "lib", "node_modules")
    dest = os.path.join(modules, *pkg.split("/"))
    try:
        os.makedirs(os.path.dirname(dest), 0o755, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    try:
        stage = tempfile.mkdtemp(prefix=".stage-", dir=os.path.dirname(dest))
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    try:
        try:
            os.chmod(stage, 0o755)
        except OSError as exc:
            raise RuntimeError(str(exc)) from exc
        source = os.path.join(toolchain_node_prefix, "lib", "node_modules", *pkg.split("/"))
        try:
            await copy_preserving(stage, source)
        except Exception as exc:
            raise RuntimeError(f"复制 {binary} 失败：{exc}") from exc
        try:
            if os.path.isdir(dest) and not os.path.islink(dest):
                shutil.rmtree(dest)
            elif os.path.lexists(dest):
                os.remove(dest)
        except OSError as exc:
            raise RuntimeError(str(exc)) from exc
        try:
            os.rename(os.path.join(stage, os.path.basename(dest)), dest)
        except OSError as exc:
            raise RuntimeError(str(exc)) from exc
    finally:
        if os.path.isdir(stage):
            shutil.rmtree(stage, ignore_errors=True)


def link_toolchain_launchers(dir_path: str, pkg: str) -> None:
    prefix_bin = os.path.join(toolchain_node_prefix, "bin")
    try:
        entries = sorted(os.listdir(prefix_bin))
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    for entry in entries:
        try:
            link = os.readlink(os.path.join(prefix_bin, entry))
        except OSError:
            continue
        other, ok = toolchain_package(link)
        if not ok or other != pkg:
            continue
        path = os.path.join(dir_path, "bin", entry)
        try:
            if os.path.lexists(path):
                os.remove(path)
        except OSError:
            pass
        try:
            os.symlink(link, path)
        except OSError as exc:
            raise RuntimeError(str(exc)) from exc


def toolchain_package(link: str) -> tuple[str, bool]:
    prefix = "../lib/node_modules/"
    if not link.startswith(prefix):
        return "", False
    rest = link[len(prefix) :]
    parts = rest.split("/")
    if parts[0].startswith("@"):
        if len(parts) < 3:
            return "", False
        return parts[0] + "/" + parts[1], True
    if len(parts) < 2 or parts[0] == "npm":
        return "", False
    return parts[0], True


def elf_interpreter(path: str) -> str:
    """Return the dynamic loader an ELF executable requests, or ""."""
    try:
        with open(path, "rb") as handle:
            header = handle.read(64)
            if len(header) < 52 or header[:4] != b"\x7fELF":
                return ""
            elf_class = header[4]
            endian = "<" if header[5] == 1 else ">"
            if elf_class == 2:
                if len(header) < 64:
                    return ""
                phoff = struct.unpack(endian + "Q", header[32:40])[0]
                phentsize = struct.unpack(endian + "H", header[54:56])[0]
                phnum = struct.unpack(endian + "H", header[56:58])[0]
                type_fmt, off_pos, size_pos = "I", 8, 32
            elif elf_class == 1:
                phoff = struct.unpack(endian + "I", header[28:32])[0]
                phentsize = struct.unpack(endian + "H", header[42:44])[0]
                phnum = struct.unpack(endian + "H", header[44:46])[0]
                type_fmt, off_pos, size_pos = "I", 4, 16
            else:
                return ""
            for index in range(phnum):
                handle.seek(phoff + index * phentsize)
                prog = handle.read(phentsize)
                if len(prog) < phentsize:
                    return ""
                p_type = struct.unpack(endian + type_fmt, prog[0:4])[0]
                if p_type != 3:
                    continue
                if elf_class == 2:
                    p_offset = struct.unpack(endian + "Q", prog[off_pos : off_pos + 8])[0]
                    p_filesz = struct.unpack(endian + "Q", prog[size_pos : size_pos + 8])[0]
                else:
                    p_offset = struct.unpack(endian + "I", prog[off_pos : off_pos + 4])[0]
                    p_filesz = struct.unpack(endian + "I", prog[size_pos : size_pos + 4])[0]
                handle.seek(p_offset)
                data = handle.read(p_filesz)
                interp = data.decode("latin1").rstrip("\x00")
                if not interp.startswith("/") or any(ch in interp for ch in "\r\n"):
                    return ""
                return interp
    except (OSError, struct.error):
        return ""
    return ""


async def copy_preserving(dst: str, *sources: str) -> None:
    argv = ["cp", "-a", *sources, dst + "/"]
    out, err = await run_combined(argv)
    if err is not None:
        raise RuntimeError(f"{err}: {out.decode('utf-8', errors='replace').strip()}")


async def sandbox_toolchain(sandbox: Any) -> tuple[str, Exception | None]:
    """The toolchain a sandbox of a custom image should see."""
    if isolated_runtime_image(getattr(sandbox, "dockerfile", None)) != "":
        return "", None
    try:
        return await runtime_toolchain_dir(), None
    except Exception as exc:
        return "", exc


def toolchain_exec_env(sandbox: Any) -> list[str] | None:
    """Expose an already published toolchain to a sandbox command."""
    if isolated_runtime_image(getattr(sandbox, "dockerfile", None)) != "":
        return None
    dir_path = ready_toolchain_dir()
    if dir_path == "":
        return None
    return ["-e", TOOLCHAIN_ENV + "=" + dir_path]


async def toolchain_cli_exec_env(sandbox: Any, binary: str) -> tuple[list[str] | None, Exception | None]:
    """Create the toolchain, with binary when the image bundles it."""
    if isolated_runtime_image(getattr(sandbox, "dockerfile", None)) != "":
        return None, None
    try:
        dir_path = await runtime_toolchain_dir()
    except Exception as exc:
        return None, exc
    if dir_path == "":
        return None, None
    try:
        await ensure_toolchain_cli(dir_path, binary)
    except Exception as exc:
        return None, exc
    return ["-e", TOOLCHAIN_ENV + "=" + dir_path], None


def with_toolchain_path(argv: list[str]) -> list[str]:
    """Run argv after toolchainPathSetup for direct docker exec commands."""
    return ["sh", "-c", TOOLCHAIN_PATH_SETUP + 'exec "$0" "$@"', *argv]


__all__ = [
    "ISOLATED_DOCKERFILE",
    "TOOLCHAIN_ENV",
    "TOOLCHAIN_LOCK_TIMEOUT",
    "TOOLCHAIN_PATH_SETUP",
    "copy_preserving",
    "copy_toolchain",
    "elf_interpreter",
    "ensure_toolchain_cli",
    "install_toolchain_package",
    "isolated_runtime_image",
    "link_toolchain_launchers",
    "lock_toolchain",
    "ready_toolchain_dir",
    "runtime_toolchain_dir",
    "sandbox_toolchain",
    "toolchain_cli_exec_env",
    "toolchain_commit_file",
    "toolchain_exec_env",
    "toolchain_key",
    "toolchain_location",
    "toolchain_node_prefix",
    "toolchain_package",
    "toolchain_python_dir",
    "with_toolchain_path",
]