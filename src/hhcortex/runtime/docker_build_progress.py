"""Docker build progress step reporting."""

from __future__ import annotations

import contextvars
import re
from collections.abc import Callable
from typing import Any

from hhcortex.domain.models import WorkspaceImageBuildProgress

_docker_build_progress_var: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "docker_build_progress_report", default=None
)
dockerBuildProgressKey = object()

BUILD_KIT_LINE = re.compile(r"^#[0-9]+ ")
BUILD_KIT_STEP = re.compile(
    r"^\[(?:([a-zA-Z0-9._/-]+(?: [a-zA-Z0-9._-]+)?) )?([0-9]{1,6}/[0-9]{1,6})\] ([A-Z]+)(?: |$)"
)
LEGACY_STEP = re.compile(r"^Step ([0-9]{1,6}/[0-9]{1,6}) : ([A-Z]+)(?: |$)")

buildKitLine = BUILD_KIT_LINE
buildKitStep = BUILD_KIT_STEP
legacyStep = LEGACY_STEP


class _BuildProgressContext:
    def __init__(self, base: Any = None, report: Callable[[WorkspaceImageBuildProgress], None] | None = None) -> None:
        self.base = base
        self.report = report

    @property
    def docker_build_progress(self) -> Callable[[WorkspaceImageBuildProgress], None] | None:
        return self.report

    @docker_build_progress.setter
    def docker_build_progress(self, observer: Callable[[WorkspaceImageBuildProgress], None] | None) -> None:
        self.report = observer

    def value(self, key: Any = None) -> Any:
        if key is dockerBuildProgressKey or key == "docker_build_progress":
            return self.report
        getter = getattr(self.base, "value", None)
        if callable(getter):
            try:
                return getter(key)
            except Exception:
                return None
        return None

    def check(self) -> BaseException | None:
        check = getattr(self.base, "check", None)
        if callable(check):
            try:
                return check()
            except Exception as exc:
                return exc
        return None

    def cancelled(self) -> bool:
        base = self.base
        if base is None:
            return False
        value = getattr(base, "cancelled", None)
        if callable(value):
            try:
                return bool(value())
            except Exception:
                return False
        if isinstance(value, bool):
            return value
        reason = getattr(base, "reason", None)
        if isinstance(reason, BaseException):
            return True
        return self.is_set()

    def is_cancelled(self) -> bool:
        return self.cancelled()

    def is_set(self) -> bool:
        base = self.base
        if base is None:
            return False
        fn = getattr(base, "is_set", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
        done = getattr(base, "done", None)
        if callable(done):
            try:
                return bool(done())
            except Exception:
                pass
        return self.cancelled()

    def done(self) -> bool:
        return self.is_set()

    def err(self) -> BaseException | None:
        base = self.base
        if base is None:
            return None
        for name in ("err", "error"):
            fn = getattr(base, name, None)
            if callable(fn):
                try:
                    value = fn()
                except Exception:
                    return None
                if isinstance(value, BaseException):
                    return value
                if value:
                    return TimeoutError("context deadline exceeded")
        return None

    async def wait(self) -> None:
        base = self.base
        wait = getattr(base, "wait", None) if base is not None else None
        if callable(wait):
            await wait()
            return
        # A progress wrapper without a cancellable base never cancels.
        import asyncio

        await asyncio.Event().wait()


def with_docker_build_progress(ctx: Any, report: Callable[[WorkspaceImageBuildProgress], None] | None) -> Any:
    return _BuildProgressContext(ctx, report)


WithDockerBuildProgress = with_docker_build_progress


def docker_build_progress_observer(ctx: Any) -> Callable[[WorkspaceImageBuildProgress], None] | None:
    if ctx is None:
        return _docker_build_progress_var.get()
    if isinstance(ctx, _BuildProgressContext):
        if callable(ctx.report):
            return ctx.report
        report = getattr(ctx, "docker_build_progress", None)
        if callable(report):
            return report
    if isinstance(ctx, dict):
        report = ctx.get("docker_build_progress")
        if callable(report):
            return report
    value = getattr(ctx, "report", None) if isinstance(ctx, WorkspaceImageBuildProgress) else None
    if callable(value) and type(ctx).__name__ == "_BuildProgressContext":
        return value
    getter = getattr(ctx, "value", None)
    if callable(getter):
        try:
            for key in (dockerBuildProgressKey, "docker_build_progress"):
                report = getter(key)
                if callable(report):
                    return report
        except Exception:
            pass
    report_attr = getattr(ctx, "docker_build_progress", None)
    if callable(report_attr):
        return report_attr
    try:
        return _docker_build_progress_var.get()
    except Exception:
        return None


DockerBuildProgressObserver = docker_build_progress_observer


def docker_instruction_step(stage: str, step: str, instruction: str) -> str:
    if stage:
        if instruction == "FROM":
            return f"准备 Dockerfile 阶段 {stage} 的基础镜像"
        return f"执行 Dockerfile 阶段 {stage} 的第 {step} 步"
    if instruction == "FROM":
        return "准备基础镜像"
    return f"执行 Dockerfile 第 {step} 步"


dockerInstructionStep = docker_instruction_step


def docker_build_step(line: str) -> str:
    match = LEGACY_STEP.match(line)
    if match:
        return docker_instruction_step("", match.group(1), match.group(2))
    header = BUILD_KIT_LINE.match(line)
    if not header:
        return ""
    line = line[header.end() :]
    match = BUILD_KIT_STEP.match(line)
    if match:
        return docker_instruction_step(match.group(1) or "", match.group(2), match.group(3))
    if line.startswith("[internal] load build definition "):
        return "读取 Dockerfile"
    if line.startswith("[internal] load metadata for "):
        return "读取基础镜像信息"
    if line.startswith("[internal] load build context"):
        return "传输构建上下文"
    if line.startswith("exporting to "):
        return "导出镜像"
    return ""


dockerBuildStep = docker_build_step

__all__ = [
    "BUILD_KIT_LINE",
    "BUILD_KIT_STEP",
    "LEGACY_STEP",
    "DockerBuildProgressObserver",
    "WithDockerBuildProgress",
    "buildKitLine",
    "buildKitStep",
    "dockerBuildProgressKey",
    "dockerBuildStep",
    "dockerInstructionStep",
    "docker_build_progress_observer",
    "docker_build_step",
    "docker_instruction_step",
    "legacyStep",
    "with_docker_build_progress",
]
