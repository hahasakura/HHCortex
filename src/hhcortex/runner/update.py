"""Runner self-update and companion binary updates."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import stat
import sys
import tempfile
from dataclasses import dataclass
from typing import Any

import httpx

from .client import ContextCancelled, ctx_cancelled
from .detect import goarch, goos

log = logging.getLogger(__name__)

ERR_UPDATE_READY = "runner update ready"
ERR_RUNNER_UPDATE_BUSY = "runner is busy"
MAX_RUNNER_BINARY_SIZE = 512 << 20
maxRunnerBinarySize = MAX_RUNNER_BINARY_SIZE
errRunnerUpdateBusy = ERR_RUNNER_UPDATE_BUSY

_UPDATE_HTTP_TIMEOUT = 120.0
_DOWNLOAD_HTTP_TIMEOUT = 300.0
http_client_factory = lambda timeout=60.0: httpx.AsyncClient(timeout=timeout, follow_redirects=False)


class RunnerUpdateBusy(Exception):
    def __init__(self) -> None:
        super().__init__(ERR_RUNNER_UPDATE_BUSY)


def _raise_busy() -> None:
    raise RunnerUpdateBusy(ERR_RUNNER_UPDATE_BUSY)


def _is_busy(err: BaseException | None) -> bool:
    if isinstance(err, RunnerUpdateBusy):
        return True
    return isinstance(err, Exception) and str(err) == ERR_RUNNER_UPDATE_BUSY


@dataclass
class RunnerBinaryMetadata:
    sha256: str = ""


@dataclass
class _BinaryMetadata:
    sha256: str = ""


def _ctx_error(ctx: Any) -> BaseException | None:
    if ctx_cancelled(ctx):
        return ContextCancelled("context canceled")
    return None


async def http_get(ctx: Any, url: str, timeout: float) -> tuple[bytes, int]:
    if ctx_cancelled(ctx):
        raise ContextCancelled("context canceled")
    async with http_client_factory(timeout) as client:
        response = await client.get(url)
        try:
            return response.content, response.status_code
        finally:
            await response.aclose()


async def check_updates_before_claim(daemon, ctx: Any) -> None:
    try:
        await check_gate_mcp_updates(daemon, ctx)
    except Exception as exc:
        if not ctx_cancelled(ctx):
            log.warning("gate MCP update: %s", exc)
    try:
        binary = current_runner_executable()
    except Exception as exc:
        log.warning("runner update: locate executable: %s", exc)
        return
    try:
        await check_for_update(daemon, ctx, binary)
    except Exception as exc:
        if not ctx_cancelled(ctx):
            log.warning("runner update: %s", exc)


async def check_gate_mcp_updates(daemon, ctx: Any) -> None:
    pattern = (os.environ.get("AGENTFLOW_GATE_MCP_BINARY") or "").strip()
    if not pattern or daemon.running != 0:
        return
    target_oses = [goos()]
    if goos() == "darwin" and "{os}" in pattern:
        target_oses.append("linux")
    for target_os in target_oses:
        path = pattern.replace("{os}", target_os).replace("{arch}", goarch())
        endpoint = f"{daemon.client.base}/runners/agentflow-gate-mcp?os={target_os}&arch={goarch()}"
        try:
            await check_companion_binary_update(daemon, ctx, "gate MCP", endpoint, path, None, True)
        except Exception as exc:
            raise RuntimeError(f"{target_os}/{goarch()}: {exc}") from exc
    return


async def refresh_docker_runner_helper(daemon, ctx: Any, repair_only: bool) -> bool:
    try:
        await check_docker_runner_helper_update(daemon, ctx, repair_only)
    except Exception as exc:
        if not ctx_cancelled(ctx):
            log.warning("Docker Git/MCP helper update: %s", exc)
        return False
    return True


def _docker_runner_helper_path() -> str:
    from hhcortex.runtime.mcp_call import docker_runner_helper_path

    return docker_runner_helper_path()


async def check_docker_runner_helper_update(daemon, ctx: Any, repair_only: bool) -> None:
    path = _docker_runner_helper_path()

    def validate_installed(candidate: str) -> None:
        validate_docker_runner_helper(candidate, False)

    if repair_only:
        try:
            validate_installed(path)
            return
        except Exception:
            pass
    try:
        os.makedirs(os.path.dirname(path) or ".", mode=0o755, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"create Docker Git/MCP helper directory: {exc}") from exc
    await check_companion_binary_update(
        daemon,
        ctx,
        "Docker Git/MCP helper",
        runner_update_endpoint(daemon, "linux"),
        path,
        validate_installed,
        False,
    )
    return


def with_docker_runner_helper_wait(daemon, ctx: Any) -> Any:
    if daemon.docker_helper_sync_done is None:
        return ctx
    try:
        from hhcortex.runtime.mcp_call import with_docker_runner_helper_wait as _with_wait

        return _with_wait(ctx, lambda wait_ctx, path: wait_for_docker_runner_helper(daemon, wait_ctx, path))
    except Exception:
        try:
            ctx.docker_runner_helper_wait = lambda wait_ctx, path: wait_for_docker_runner_helper(daemon, wait_ctx, path)
        except Exception:
            pass
        return ctx


async def wait_for_docker_runner_helper(daemon, ctx: Any, path: str) -> None:
    done = daemon.docker_helper_sync_done
    if done is None or (hasattr(done, "is_set") and done.is_set()):
        return
    try:
        validate_docker_runner_helper(path, True)
        return
    except Exception:
        pass
    # Wait up to 5 seconds for the sync event.
    deadline = 5.0
    if hasattr(done, "wait"):
        try:
            result = done.wait()
            if hasattr(result, "__await__"):
                try:
                    await asyncio.wait_for(result, timeout=deadline)
                    return
                except TimeoutError:
                    raise RuntimeError("Docker Git/MCP helper is still syncing: context deadline exceeded") from None
            else:
                import threading

                if isinstance(done, threading.Event):
                    if await asyncio.to_thread(done.wait, deadline):
                        return
                    raise RuntimeError("Docker Git/MCP helper is still syncing: context deadline exceeded")
        except Exception as exc:
            if isinstance(exc, RuntimeError) and "still syncing" in str(exc):
                raise
    import time

    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if getattr(done, "is_set", lambda: False)():
            return
        await asyncio.sleep(0.02)
    if getattr(done, "is_set", lambda: False)():
        return
    raise RuntimeError("Docker Git/MCP helper is still syncing: context deadline exceeded")


def validate_docker_runner_helper(path: str, for_workspace: bool) -> None:
    arch = goarch()
    if arch == "arm64":
        expected_machine = 183  # EM_AARCH64
    elif arch == "amd64":
        expected_machine = 62  # EM_X86_64
    else:
        raise RuntimeError(f"unsupported Linux helper architecture {arch}")
    try:
        info = os.stat(path)
    except OSError:
        raise
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"expected regular Linux/{arch} helper file")
    if not for_workspace and (stat.S_IMODE(info.st_mode) & 0o111) == 0:
        raise RuntimeError(f"expected executable Linux/{arch} helper")
    with open(path, "rb") as handle:
        data = handle.read()
    if for_workspace and data[:2] == b"#!":
        return
    parse_docker_runner_helper_elf(data, len(data), arch, expected_machine)


def parse_docker_runner_helper_elf(data: bytes, size: int, arch: str, expected_machine: int) -> None:
    if len(data) < 64 or data[:4] != b"\x7fELF":
        raise RuntimeError(f"expected Linux/{arch} ELF helper: bad magic number")
    ei_class = data[4]
    ei_data = data[5]
    ei_osabi = data[7]
    e_type = int.from_bytes(data[16:18], "little")
    e_machine = int.from_bytes(data[18:20], "little")
    e_phoff = int.from_bytes(data[32:40], "little")
    e_phentsize = int.from_bytes(data[54:56], "little")
    e_phnum = int.from_bytes(data[56:58], "little")

    class_names = {0: "ELFCLASSNONE", 1: "ELFCLASS32", 2: "ELFCLASS64"}
    data_names = {0: "ELFDATANONE", 1: "ELFDATA2LSB", 2: "ELFDATA2MSB"}
    type_names = {0: "ET_NONE", 1: "ET_REL", 2: "ET_EXEC", 3: "ET_DYN", 4: "ET_CORE"}
    osabi_names = {0: "ELFOSABI_NONE", 3: "ELFOSABI_LINUX"}
    machine_names = {62: "EM_X86_64", 183: "EM_AARCH64"}

    if (
        ei_class != 2
        or ei_data != 1
        or e_machine != expected_machine
        or ei_osabi not in (0, 3)
        or e_type not in (2, 3)
    ):
        raise RuntimeError(
            f"expected Linux/{arch} executable, got ELF "
            f"{class_names.get(ei_class, str(ei_class))} "
            f"{data_names.get(ei_data, str(ei_data))} "
            f"{machine_names.get(e_machine, str(e_machine))} "
            f"{osabi_names.get(ei_osabi, str(ei_osabi))} "
            f"{type_names.get(e_type, str(e_type))}"
        )

    has_executable_segment = False
    for index in range(e_phnum):
        offset = e_phoff + index * e_phentsize
        if offset + 56 > len(data):
            raise RuntimeError(f"expected Linux/{arch} ELF helper: unexpected EOF")
        p_type = int.from_bytes(data[offset : offset + 4], "little")
        p_flags = int.from_bytes(data[offset + 4 : offset + 8], "little")
        p_offset = int.from_bytes(data[offset + 8 : offset + 16], "little")
        p_filesz = int.from_bytes(data[offset + 32 : offset + 40], "little")
        p_memsz = int.from_bytes(data[offset + 40 : offset + 48], "little")
        if p_type != 0 and p_filesz > 0 and (p_offset > size or p_filesz > size - p_offset):
            raise RuntimeError(f"incomplete Linux/{arch} ELF helper segment")
        if p_type == 1:  # PT_LOAD
            if p_filesz > p_memsz:
                raise RuntimeError(f"invalid Linux/{arch} ELF helper load segment")
            if p_filesz > 0 and (p_flags & 1):  # PF_X
                has_executable_segment = True
    if not has_executable_segment:
        raise RuntimeError(f"Linux/{arch} ELF helper has no executable load segment")


async def check_companion_binary_update(
    daemon,
    ctx: Any,
    name: str,
    endpoint: str,
    path: str,
    validate,
    require_idle: bool,
) -> None:
    metadata = await runner_binary_metadata(ctx, endpoint)
    local_hash = ""
    try:
        local_hash = hash_file(path)
    except FileNotFoundError:
        local_hash = ""
    except OSError:
        raise
    valid = True
    if validate is not None:
        try:
            validate(path)
        except Exception:
            valid = False
    if local_hash.casefold() == metadata.sha256.casefold() and valid:
        return
    tmp = await download_runner_binary(ctx, endpoint, path, metadata.sha256)
    try:
        if validate is not None:
            try:
                validate(tmp)
            except Exception as exc:
                raise RuntimeError(f"validate {name}: {exc}") from exc
        if require_idle:
            if not daemon.update_mu.try_lock():
                return
            try:
                if daemon.runner_execution_active():
                    return
            finally:
                daemon.update_mu.unlock()
        if daemon.update_ready or ctx_cancelled(ctx):
            return
        current = ""
        try:
            current = hash_file(path)
        except FileNotFoundError:
            current = ""
        if current != local_hash:
            raise RuntimeError(f"{name} executable changed during update")
        try:
            os.replace(tmp, path)
        except OSError as exc:
            raise RuntimeError(f"replace {name} executable: {exc}") from exc
        log.info("%s update installed (%s) at %s", name, metadata.sha256[:12], path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return


def current_runner_executable() -> str:
    proc_exe = "/proc/self/exe"
    if os.path.exists(proc_exe):
        binary = os.path.realpath(proc_exe)
    else:
        binary = sys.executable or (sys.argv[0] if sys.argv else "")
    if not binary:
        raise FileNotFoundError("unable to locate runner executable")
    try:
        return os.path.realpath(binary)
    except OSError:
        return binary


def runner_update_endpoint(daemon, target_os: str) -> str:
    return f"{daemon.client.base}/runners/agentflow-runner?os={target_os}&arch={goarch()}"


async def runner_update_hashes(daemon, ctx: Any, binary: str) -> tuple[str, str]:
    local = hash_file(binary)
    remote = await runner_binary_metadata(ctx, runner_update_endpoint(daemon, goos()))
    return local, remote.sha256


async def check_for_update(daemon, ctx: Any, binary: str) -> None:
    try:
        result = await install_runner_update(daemon, ctx, binary)
    except Exception as exc:
        if _is_busy(exc):
            return
        raise
    error = result[1] if isinstance(result, tuple) and len(result) >= 2 else None
    if error is not None and not _is_busy(error):
        raise error
    return


def runner_work_active(daemon) -> bool:
    with daemon.maintenance.mu:
        updating_cli = daemon.maintenance.active != "" and daemon.maintenance.active != "runner"
    return updating_cli or daemon.runner_execution_active()


def runner_execution_active(daemon) -> bool:
    return (
        daemon.running != 0
        or daemon.conversation_processes.active()
        or daemon.workspace_terminals.active()
        or daemon.checkpoint_transfers.active()
    )


async def install_runner_update(daemon, ctx: Any, binary: str) -> tuple[bool, BaseException | None]:
    if runner_work_active(daemon) or not daemon.update_download_mu.try_lock():
        return False, RunnerUpdateBusy()
    try:
        if daemon.update_ready:
            return True, None
        try:
            local_hash, expected_hash = await runner_update_hashes(daemon, ctx, binary)
        except Exception as exc:
            return False, exc
        if local_hash.casefold() == expected_hash.casefold():
            return False, None
        try:
            tmp = await download_runner_binary(ctx, runner_update_endpoint(daemon, goos()), binary, expected_hash)
        except Exception as exc:
            return False, exc
        try:
            if not daemon.update_mu.try_lock():
                return False, RunnerUpdateBusy()
            try:
                if runner_work_active(daemon):
                    return False, RunnerUpdateBusy()
                if ctx_cancelled(ctx):
                    return False, ContextCancelled("context canceled")
                try:
                    current = hash_file(binary)
                except Exception as exc:
                    return False, RuntimeError(f"check runner executable before update: {exc}")
                if current != local_hash:
                    return False, RuntimeError("runner executable changed during update")
                try:
                    os.replace(tmp, binary)
                except OSError as exc:
                    return False, RuntimeError(f"replace runner executable: {exc}")
                daemon.update_ready = True
                log.info("runner update installed (%s); restarting", expected_hash[:12])
                return True, None
            finally:
                daemon.update_mu.unlock()
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    finally:
        daemon.update_download_mu.unlock()


async def runner_binary_metadata(ctx: Any, endpoint: str) -> _BinaryMetadata:
    url = endpoint + "&metadata=1"
    try:
        content, status = await http_get(ctx, url, _UPDATE_HTTP_TIMEOUT)
    except Exception:
        raise
    if status != 200:
        raise RuntimeError(f"runner metadata: HTTP {status}")
    try:
        data = json.loads(content[: 1 << 20].decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(f"decode runner metadata: {exc}") from exc
    sha = str((data or {}).get("sha256") or "") if isinstance(data, dict) else ""
    if len(sha) != 64:
        raise RuntimeError("invalid runner checksum")
    try:
        bytes.fromhex(sha)
    except ValueError as exc:
        raise RuntimeError(f"invalid runner checksum: {exc}") from exc
    return _BinaryMetadata(sha256=sha)


async def download_runner_binary(ctx: Any, endpoint: str, binary: str, expected_hash: str) -> str:
    content, status = await http_get(ctx, endpoint, _DOWNLOAD_HTTP_TIMEOUT)
    if status != 200:
        raise RuntimeError(f"download runner: HTTP {status}")
    if len(content) > maxRunnerBinarySize:
        data = content[: maxRunnerBinarySize + 1]
        raise RuntimeError("runner binary is empty or too large")
    data = content
    if len(data) == 0 or len(data) > maxRunnerBinarySize:
        raise RuntimeError("runner binary is empty or too large")
    digest = hashlib.sha256(data).hexdigest()
    if digest.casefold() != (expected_hash or "").casefold():
        raise RuntimeError(f"runner checksum mismatch: expected {expected_hash}, got {digest}")
    directory = os.path.dirname(os.path.abspath(binary)) or "."
    fd, name = tempfile.mkstemp(prefix=".agentflow-runner-update-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(name, 0o755)
    except Exception:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise
    return name


def hash_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1 << 16)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


__all__ = [
    "ERR_RUNNER_UPDATE_BUSY",
    "ERR_UPDATE_READY",
    "MAX_RUNNER_BINARY_SIZE",
    "RunnerBinaryMetadata",
    "RunnerUpdateBusy",
    "check_companion_binary_update",
    "check_docker_runner_helper_update",
    "check_for_update",
    "check_gate_mcp_updates",
    "check_updates_before_claim",
    "current_runner_executable",
    "download_runner_binary",
    "hash_file",
    "install_runner_update",
    "parse_docker_runner_helper_elf",
    "refresh_docker_runner_helper",
    "runner_binary_metadata",
    "runner_execution_active",
    "runner_update_endpoint",
    "runner_update_hashes",
    "runner_work_active",
    "validate_docker_runner_helper",
    "wait_for_docker_runner_helper",
    "with_docker_runner_helper_wait",
]