"""Docker sandbox resource limits and storage quota handling."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain import constants as domain_constants
from hhcortex.domain.assets import validate_resource_limits

DOCKER_SANDBOX_LIMIT_PREFIX = "AGENTFLOW_DOCKER_SANDBOX_"
DOCKER_SANDBOX_LIMITS_LABEL = "agentflow.sandbox-limits"
dockerSandboxLimitPrefix = DOCKER_SANDBOX_LIMIT_PREFIX
dockerSandboxLimitsLabel = DOCKER_SANDBOX_LIMITS_LABEL

_LOG = logging.getLogger(__name__)


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            if cancelled():
                return True
        except Exception:
            return True
    elif bool(cancelled):
        return True
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            if is_set():
                return True
        except Exception:
            return True
    check = getattr(ctx, "check", None)
    if callable(check):
        try:
            return check() is not None
        except Exception:
            return True
    return False


def _ctx_cancel_reason(ctx: Any) -> BaseException:
    if ctx is not None:
        check = getattr(ctx, "check", None)
        if callable(check):
            try:
                result = check()
                if isinstance(result, BaseException):
                    return result
            except Exception:
                pass
    return RuntimeError("context canceled")


_STRICT_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1


def _resolve_docker_executable(argv: list[str]) -> list[str]:
    resolved = list(argv)
    if resolved and resolved[0] == "docker":
        resolved[0] = shutil.which("docker") or "docker"
    return resolved


async def _run_output_separate(
    ctx: Any, args: list[str], env: dict[str, str] | None = None
) -> tuple[bytes, bytes, BaseException | None]:
    """Run a process capturing stdout and stderr separately."""
    if _ctx_cancelled(ctx):
        return b"", b"", _ctx_cancel_reason(ctx)
    try:
        proc = await asyncio.create_subprocess_exec(
            *_resolve_docker_executable(args),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except OSError as exc:
        return b"", b"", exc
    communicate = asyncio.create_task(proc.communicate())
    try:
        while True:
            done, _ = await asyncio.wait({communicate}, timeout=0.05)
            if communicate in done:
                out, err_out = communicate.result()
                break
            if _ctx_cancelled(ctx):
                try:
                    proc.kill()
                except OSError:
                    pass
                await proc.wait()
                return b"", b"", _ctx_cancel_reason(ctx)
    finally:
        if not communicate.done():
            communicate.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await communicate
    if proc.returncode != 0:
        return out or b"", err_out or b"", RuntimeError(f"exit status {proc.returncode}")
    return out or b"", err_out or b"", None


async def _run_combined(ctx: Any, args: list[str], env: dict[str, str] | None = None) -> tuple[bytes, BaseException | None]:
    if _ctx_cancelled(ctx):
        return b"", _ctx_cancel_reason(ctx)
    try:
        proc = await asyncio.create_subprocess_exec(
            *_resolve_docker_executable(args),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
    except OSError as exc:
        return b"", exc
    communicate = asyncio.create_task(proc.communicate())
    try:
        while True:
            done, _ = await asyncio.wait({communicate}, timeout=0.05)
            if communicate in done:
                out, _ = communicate.result()
                break
            if _ctx_cancelled(ctx):
                try:
                    proc.kill()
                except OSError:
                    pass
                await proc.wait()
                return b"", _ctx_cancel_reason(ctx)
    finally:
        if not communicate.done():
            communicate.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await communicate
    if proc.returncode != 0:
        return out or b"", RuntimeError(f"exit status {proc.returncode}")
    return out or b"", None


def _utf8(data: bytes | str) -> str:
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


@dataclass
class DockerHostLimits:
    """Host-reported container limits from docker inspect."""

    nano_cpus: int = 0
    memory: int = 0
    pids_limit: int = 0
    storage_opt: dict[str, str] = field(default_factory=dict)

    @property
    def NanoCPUs(self) -> int:
        return self.nano_cpus

    @property
    def NanoCpus(self) -> int:
        return self.nano_cpus

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> DockerHostLimits:
        if not isinstance(data, dict):
            return cls()
        storage = data.get("StorageOpt")
        if not isinstance(storage, dict):
            storage = {}
        return cls(
            nano_cpus=_int_value(data.get("NanoCpus", data.get("NanoCPUs", 0))),
            memory=_int_value(data.get("Memory", 0)),
            pids_limit=_int_value(data.get("PidsLimit", 0)),
            storage_opt={str(key): str(value) for key, value in storage.items() if value is not None},
        )


def _int_value(value: Any) -> int:
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


@dataclass
class DockerSandboxLimits:
    cpu_millicores: int = 0
    memory_bytes: int = 0
    pids: int = 0
    storage_bytes: int = 0

    def is_zero(self) -> bool:
        return (
            self.cpu_millicores == 0
            and self.memory_bytes == 0
            and self.pids == 0
            and self.storage_bytes == 0
        )

    def __bool__(self) -> bool:
        return not self.is_zero()

    def storage_size(self) -> str:
        return str(self.storage_bytes)

    def label_value(self, skip_storage: bool) -> str:
        if self.is_zero():
            return ""
        label = f"{self.cpu_millicores}/{self.memory_bytes}/{self.pids}"
        if self.storage_bytes != 0:
            label += "/" + self.storage_size()
            if skip_storage:
                label += "/unsupported"
        return label

    def create_args(self, skip_storage: bool) -> list[str]:
        args: list[str] = []
        if self.cpu_millicores != 0:
            args.extend(["--cpus", f"{self.cpu_millicores // 1000}.{self.cpu_millicores % 1000:03d}"])
        if self.memory_bytes != 0:
            args.extend(["--memory", str(self.memory_bytes)])
        if self.pids != 0:
            args.extend(["--pids-limit", str(self.pids)])
        if self.storage_bytes != 0 and not skip_storage:
            args.extend(["--storage-opt", "size=" + self.storage_size()])
        # Override any label inherited from the image, including for an empty policy.
        return [*args, "--label", DOCKER_SANDBOX_LIMITS_LABEL + "=" + self.label_value(skip_storage)]

    def matches(self, metadata: Any) -> bool:
        if metadata is None:
            return False
        limits = _metadata_attr(metadata, "limits", None)
        host = DockerHostLimits.from_dict(limits) if isinstance(limits, dict) else limits
        if host is None:
            host = DockerHostLimits()
        if isinstance(host, DockerHostLimits):
            nano = host.nano_cpus
            memory = host.memory
            pids = host.pids_limit
            storage_opt = host.storage_opt or {}
        else:
            nano = _int_value(_metadata_attr(host, "NanoCpus", _metadata_attr(host, "nano_cpus", 0)))
            memory = _int_value(_metadata_attr(host, "Memory", _metadata_attr(host, "memory", 0)))
            pids = _int_value(_metadata_attr(host, "PidsLimit", _metadata_attr(host, "pids_limit", 0)))
            raw_storage = _metadata_attr(host, "StorageOpt", _metadata_attr(host, "storage_opt", None))
            storage_opt = dict(raw_storage) if isinstance(raw_storage, dict) else {}
        storage_size = storage_opt.get("size", "") if isinstance(storage_opt, dict) else ""
        label = _metadata_attr(metadata, "limitsLabel", _metadata_attr(metadata, "limits_label", ""))
        return (
            label == self.label_value(storage_size == "")
            and (self.cpu_millicores == 0 or nano == self.cpu_millicores * 1_000_000)
            and (self.memory_bytes == 0 or memory == self.memory_bytes)
            and (self.pids == 0 or pids == self.pids)
            and (self.storage_bytes == 0 or storage_size == "" or storage_size == self.storage_size())
        )

    async def skip_storage_quota(self, ctx: Any) -> tuple[bool, BaseException | None]:
        if self.storage_bytes == 0:
            return False, None
        out, stderr, err = await _run_output_separate(
            ctx, ["docker", "info", "--format", "{{json .DriverStatus}}"]
        )
        if err is not None:
            return False, RuntimeError(
                f"inspect Docker storage driver: {err}: {_utf8(stderr).strip()}"
            )
        try:
            status = json.loads(_utf8(out) or "null")
        except ValueError as exc:
            return False, RuntimeError(f"decode Docker storage driver status: {exc}")
        if status is None:
            status = []
        if not isinstance(status, list):
            return False, RuntimeError("decode Docker storage driver status: invalid driver status")
        for pair in status:
            if (
                isinstance(pair, (list, tuple))
                and len(pair) >= 2
                and pair[0] == "driver-type"
                and pair[1] == "io.containerd.snapshotter.v1"
            ):
                return True, None
        return False, None

    async def create_container(
        self,
        ctx: Any,
        name: str,
        args: list[str],
        skip_storage: bool,
    ) -> BaseException | None:
        async def create(skip: bool) -> tuple[bytes, BaseException | None]:
            create_args = ["create", "--name", name, *self.create_args(skip), *args]
            return await _run_combined(ctx, ["docker", *create_args])

        if skip_storage:
            _LOG.info(
                "Docker sandbox %s: storage quota skipped because the containerd image store ignores storage options",
                name,
            )
        out, err = await create(skip_storage)
        if (
            err is not None
            and self.storage_bytes != 0
            and not skip_storage
            and docker_storage_quota_unsupported(_utf8(out))
        ):
            _LOG.info(
                "Docker sandbox %s: storage quota skipped: %s",
                name,
                _utf8(out).strip(),
            )
            out, err = await create(True)
        if err is not None:
            return RuntimeError(f"docker create: {err}: {_utf8(out).strip()}")
        return None

    StorageSize = storage_size
    LabelValue = label_value
    CreateArgs = create_args
    Matches = matches
    SkipStorageQuota = skip_storage_quota
    CreateContainer = create_container


dockerSandboxLimits = DockerSandboxLimits
dockerHostLimits = DockerHostLimits


def _metadata_attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def docker_storage_quota_unsupported(output: str) -> bool:
    msg = (output or "").lower()
    return (
        "--storage-opt is supported only for overlay" in msg
        or "--storage-opt is not supported" in msg
        or "filesystem does not support or has not enabled quotas" in msg
        or "filesystem does not support, or has not enabled quotas" in msg
        or ("failed to enable btrfs quota" in msg and "operation not supported" in msg)
    )


dockerStorageQuotaUnsupported = docker_storage_quota_unsupported


def read_docker_sandbox_limits(profile: Any) -> DockerSandboxLimits:
    validate_resource_limits(profile)
    cpu, err = _read_limit(
        "CPU_MILLICORES",
        domain_constants.DockerSandboxMinCPUMillicores,
        domain_constants.DockerSandboxMaxCPUMillicores,
    )
    if err is not None:
        raise err
    memory, err = _read_limit(
        "MEMORY_MIB",
        domain_constants.DockerSandboxMinMemoryMiB,
        domain_constants.DockerSandboxMaxMemoryMiB,
    )
    if err is not None:
        raise err
    pids, err = _read_limit("PIDS", 1, 2147483647)
    if err is not None:
        raise err
    storage, err = _read_limit(
        "STORAGE_MIB",
        1,
        domain_constants.DockerSandboxMaxStorageMiB,
    )
    if err is not None:
        raise err
    profile_cpu = int(getattr(profile, "cpu_millicores", 0) or 0)
    profile_memory = int(getattr(profile, "memory_mib", 0) or 0)
    profile_storage = int(getattr(profile, "storage_mib", 0) or 0)
    return DockerSandboxLimits(
        cpu_millicores=lower_docker_limit(cpu, profile_cpu),
        memory_bytes=lower_docker_limit(memory, profile_memory) << 20,
        pids=pids,
        storage_bytes=lower_docker_limit(storage, profile_storage) << 20,
    )


readDockerSandboxLimits = read_docker_sandbox_limits


def lower_docker_limit(host: int, profile: int) -> int:
    if host == 0:
        return profile
    if profile == 0:
        return host
    return min(host, profile)


lowerDockerLimit = lower_docker_limit


def _read_limit(key: str, minimum: int, maximum: int) -> tuple[int, BaseException | None]:
    name = DOCKER_SANDBOX_LIMIT_PREFIX + key
    raw = (os.environ.get(name) or "").strip()
    if raw == "":
        return 0, None
    message = f"{name} must be 0 or an integer between {minimum} and {maximum}"
    if _STRICT_INT_RE.match(raw) is None:
        return 0, RuntimeError(message)
    try:
        value = int(raw, 10)
    except ValueError:
        return 0, RuntimeError(message)
    if value < _INT64_MIN or value > _INT64_MAX:
        return 0, RuntimeError(message)
    if value != 0 and (value < minimum or value > maximum):
        return 0, RuntimeError(message)
    return value, None


def read_docker_sandbox_limit(key: str, minimum: int, maximum: int) -> int:
    value, err = _read_limit(key, minimum, maximum)
    if err is not None:
        raise err
    return value


readDockerSandboxLimit = read_docker_sandbox_limit


__all__ = [
    "DOCKER_SANDBOX_LIMITS_LABEL",
    "DOCKER_SANDBOX_LIMIT_PREFIX",
    "DockerHostLimits",
    "DockerSandboxLimits",
    "dockerHostLimits",
    "dockerSandboxLimitPrefix",
    "dockerSandboxLimits",
    "dockerSandboxLimitsLabel",
    "dockerStorageQuotaUnsupported",
    "docker_storage_quota_unsupported",
    "lowerDockerLimit",
    "lower_docker_limit",
    "readDockerSandboxLimit",
    "readDockerSandboxLimits",
    "read_docker_sandbox_limit",
    "read_docker_sandbox_limits",
]
