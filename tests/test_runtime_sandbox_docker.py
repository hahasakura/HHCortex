"""Docker sandbox driver tests (fake Docker CLI / inspection, no daemon)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.domain.models import (
    DockerfileDefinition,
    SandboxProfile,
    WorkspaceImageBuildProgress,
)
from hhcortex.runtime import sandbox_docker as sd
from hhcortex.runtime import sandbox_docker_limits as limits_mod
from hhcortex.runtime.core import CommandSpec, SandboxRequirements
from hhcortex.runtime.docker_build_progress import with_docker_build_progress
from hhcortex.runtime.privileged_sandbox import with_privileged_sandbox_setting


class FakeImageCache:
    def __init__(self, image: str = "fake:image", err: BaseException | None = None) -> None:
        self.image = image
        self.err = err
        self.acquired: list[tuple[str, str]] = []
        self.retained: list[str] = []
        self.released = 0

    async def acquire(self, ctx: Any, workspace: str, dockerfile: Any) -> tuple[str, Any, BaseException | None]:
        self.acquired.append((workspace, dockerfile.content))
        if self.err is not None:
            return "", None, self.err

        def release() -> None:
            self.released += 1

        return self.image, release, None

    def retain(self, ctx: Any, image: str) -> tuple[Any, BaseException | None]:
        self.retained.append(image)
        if self.err is not None:
            return None, self.err
        return (lambda: None), None


class FakeLimits:
    def __init__(self) -> None:
        self.storage_bytes = 0
        self.created: list[tuple[str, list[str], bool]] = []
        self.create_error: BaseException | None = None
        self.matches_result = True

    def is_zero(self) -> bool:
        return True

    def matches(self, metadata: Any) -> bool:
        return self.matches_result

    def label_value(self, skip_storage: bool) -> str:
        return ""

    def create_args(self, skip_storage: bool) -> list[str]:
        return []

    async def skip_storage_quota(self, ctx: Any) -> tuple[bool, BaseException | None]:
        return False, None

    async def create_container(
        self, ctx: Any, name: str, args: list[str], skip_storage: bool
    ) -> BaseException | None:
        self.created.append((name, list(args), skip_storage))
        return self.create_error


def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "AGENTFLOW_ISOLATED_IMAGE",
        "AGENTFLOW_SKIP_CODEBUDDY_INSTALL",
        "AGENTFLOW_DOCKER_NETWORK",
        "AGENTFLOW_RUNTIME_CLI_DIR",
    ):
        monkeypatch.delenv(key, raising=False)


def _sandbox(
    tmp_path: Path,
    *,
    profile: SandboxProfile | None = None,
    dockerfile: DockerfileDefinition | None = None,
    requirements: SandboxRequirements | None = None,
    cache: FakeImageCache | None = None,
    limits: FakeLimits | None = None,
) -> sd.DockerSandbox:
    return sd.DockerSandbox(
        id="run-1",
        workspace=str(tmp_path),
        profile=profile or SandboxProfile(driver="docker"),
        requirements=requirements or SandboxRequirements(),
        dockerfile=dockerfile or DockerfileDefinition(id="df1", name="base", content="FROM scratch\n"),
        limits=limits if limits is not None else FakeLimits(),
        image_cache=cache if cache is not None else FakeImageCache(),
    )


def test_naming_and_navigation_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    assert sd.docker_container_name("abc") == "agentflow-abc"
    assert sd.temp_docker_image_name("abc") == "agentflow-tmp-abc"
    assert sd.temp_docker_image_name("a/b c") == "agentflow-tmp-abc"
    assert sd.ephemeral_docker_image(" agentflow-tmp-one ") is True
    assert sd.ephemeral_docker_image("agentflow-one") is False
    gate = sd.docker_gate_container_name("run/id")
    assert gate.startswith("agentflow-gate-") and "/" not in gate
    monkeypatch.setattr(sd, "_docker_mcp_call_launch_text", lambda: "cd /workspace\n")
    assert sd._docker_mcp_call_launch_text().startswith("cd /workspace")


def test_process_and_workspace_argv_rewrites(tmp_path: Path) -> None:
    command = CommandSpec(argv=["sh", "-lc", "pwd"], working_dir="")
    argv = sd.docker_process_argv(command)
    assert argv[0] == "sh" and argv[1] == "-lc"
    assert 'exec "$0" "$@"' in argv[2]
    assert argv[-3:] == ["sh", "-c", "pwd"]
    with_dir = sd.docker_process_argv(CommandSpec(argv=["bash", "--login", "-c", "ls"], working_dir="/workspace"))
    assert with_dir[0] == "sh" and with_dir[1] == "-lc"
    assert 'cd "$1" && shift && exec "$@"' in with_dir[2]
    assert with_dir[3:5] == ["conversation", "/workspace"]
    assert with_dir[5:] == ["bash", "-c", "ls"]
    assert sd.drop_shell_login_flag(["sh", "-lc", "x"]) == ["sh", "-c", "x"]
    assert sd.drop_shell_login_flag(["python", "-lc", "x"]) == ["python", "-lc", "x"]


def test_network_isolated_run_args_masks_credentials() -> None:
    profile = SandboxProfile(driver="docker", read_only_root_fs=True, environment={"BAD": "1", "SHARED": "p"})
    command = CommandSpec(
        argv=["sh", "-lc", "cat triage.json"],
        stdin=None,
        environment={"SHARED": "c", "PUBLIC": "value"},
        project_credential_env={"SECRET": "token"},
    )
    args = sd.docker_network_isolated_run_args(
        "agentflow-gate-t1", "/tmp/ws", "img:local", profile, limits_mod.DockerSandboxLimits(), False, "1000:1000", command
    )
    joined = " ".join(args)
    for want in (
        "run --rm --init",
        "--name agentflow-gate-t1",
        "--network none",
        "--cap-drop=ALL",
        "--security-opt no-new-privileges",
        "-v /tmp/ws:/workspace",
        "--user 1000:1000",
        "--read-only",
        "--entrypoint sh img:local",
    ):
        assert want in joined
    assert "-e" in args and "SHARED=c" in args and "PUBLIC=value" in args
    assert "-e" in args and "SECRET=token" not in args
    assert args[args.index("--entrypoint") :][:3] == ["--entrypoint", "sh", "img:local"]
    assert args[-3:] == ["sh", "-c", "cat triage.json"]


async def test_network_isolated_rejects_privileged_sandbox(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path, profile=SandboxProfile(driver="docker", privileged=True))
    out, err = await sandbox.exec(
        None, CommandSpec(argv=["true"], network_isolated=True), None
    )
    assert out == ""
    assert err is not None
    assert "特权 Docker 沙箱不允许执行网络隔离门禁命令" in str(err)


def test_error_classifiers_and_interrupt_excerpt() -> None:
    missing = "Error response from daemon: No such container: abc"
    assert sd.looks_like_docker_exec_gone(missing)
    assert sd.looks_like_docker_exec_gone("Error response from daemon: container x is not running")
    assert not sd.looks_like_docker_exec_gone("permission denied")
    assert sd.is_missing_docker_exec(RuntimeError("no such exec instance"))
    assert not sd.is_missing_docker_exec(None)
    annotated = sd.annotate_docker_exec_error(
        "agent text\nError response from daemon: No such exec instance\n", RuntimeError("exit status 1")
    )
    assert annotated is not None and "No such exec instance" in str(annotated)
    old = "Error response from daemon: No such container\n" + "\n".join(["line"] * 8)
    assert sd.docker_interrupt_excerpt(old) == ""
    long_line = "Error response from daemon: No such container " + "x" * 400
    assert len(sd.docker_interrupt_excerpt(long_line)) == 300
    assert sd.is_docker_cwd_unsafe("", RuntimeError("exit status 126"))
    assert not sd.is_docker_cwd_unsafe(
        "OCI runtime exec failed: echo", RuntimeError("exit status 126")
    )
    assert sd.is_cwd_mount_failure(RuntimeError("current working directory is outside of container mount namespace"))
    assert sd.is_sandbox_interrupt(RuntimeError("signal: killed"))
    assert not sd.is_sandbox_interrupt(None)


async def test_inspect_parse_and_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "mounts": [
            {"Destination": "/workspace", "Source": str(tmp_path), "RW": True},
            {"Destination": sd.DOCKER_GIT_TOOLS_MOUNT, "Source": "/gt", "RW": False},
            {"Destination": "/etc/passwd", "Source": "/pw", "RW": False},
            {"Destination": sd.DEPENDENCY_CACHE_MOUNT, "Source": "/cache", "RW": True},
            {"Destination": "/workspace/.agentflow/isolation/empty-dir", "Source": "/e", "RW": False},
        ],
        "imageID": "sha256:img",
        "user": "1000:1000",
        "privileged": False,
        "cgroupnsMode": "private",
        "limitsLabel": "1000/2048/64",
        "limits": {"NanoCpus": 1_000_000_000, "Memory": 2048, "PidsLimit": 64, "StorageOpt": None},
    }

    async def ok(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
        return json.dumps(payload).encode(), None

    monkeypatch.setattr(sd, "_run_combined", ok)
    info, err = await sd.inspect_docker_workspace(None, "box")
    assert err is None and info is not None
    assert info.source == str(tmp_path)
    assert info.git_tools == "/gt" and info.passwd == "/pw"
    assert info.dependency_cache == "/cache" and info.legacy_masks is True
    assert info.image_id == "sha256:img" and info.user == "1000:1000"
    assert info.limits_label == "1000/2048/64"
    assert info.limits.nano_cpus == 1_000_000_000 and info.limits.pids_limit == 64

    async def gone(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
        return b"Error: No such container", RuntimeError("exit status 1")

    monkeypatch.setattr(sd, "_run_combined", gone)
    assert await sd.inspect_docker_workspace(None, "box") == (None, None)

    async def broken(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
        return b"not json", None

    monkeypatch.setattr(sd, "_run_combined", broken)
    info, err = await sd.inspect_docker_workspace(None, "box")
    assert info is None and err is not None
    assert "decode Docker workspace for box: " in str(err)


def test_parse_docker_sandbox_mounts(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    one = root / "one"
    nested = root / "one" / "deep"
    other = tmp_path / "other" / "two"
    for item in (one, nested, other):
        item.mkdir(parents=True)
    out = "\n".join(
        [
            f"/agentflow-one\t{one}",
            f"agentflow-deep\t{nested}",
            f"agentflow-other\t{other}",
            "agentflow-missing",
            "agentflow-empty\t",
        ]
    )
    assert sd.parse_docker_sandbox_mounts(out, str(root)) == {"agentflow-one": "one"}


async def test_wait_workspace_ready_success_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def ready(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
        assert args[:3] == ["docker", "exec", "box"]
        return b"/workspace\n", None

    monkeypatch.setattr(sd, "_run_combined", ready)
    assert await sd.wait_docker_workspace_ready(None, "box") is None

    async def wrong(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
        return b"changed-dir\n", None

    monkeypatch.setattr(sd, "_run_combined", wrong)
    ticks = iter([0.0, 25.0])

    async def no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(sd, "time", SimpleNamespace(monotonic=lambda: next(ticks, 1e9)))
    monkeypatch.setattr(sd, "asyncio", SimpleNamespace(sleep=no_sleep))
    err = await sd.wait_docker_workspace_ready(None, "box")
    assert err is not None
    assert "unexpected pwd output" in str(err)
    assert "docker workspace not ready" in str(err)


def test_prepare_dockerfile_build_context(tmp_path: Path) -> None:
    dockerfile = DockerfileDefinition(
        id="cvR",
        content="FROM scratch\n",
        files={"asset.txt": "asset", "dir/nested.txt": "nested", "Dockerfile": "ignored"},
    )
    root, err = sd.prepare_dockerfile_build_context(str(tmp_path), dockerfile)
    assert err is None and root != ""
    root_path = Path(root)
    assert (root_path / "Dockerfile").read_text(encoding="utf-8") == "FROM scratch\n"
    assert (root_path / "asset.txt").read_text(encoding="utf-8") == "asset"
    assert (root_path / "dir" / "nested.txt").read_text(encoding="utf-8") == "nested"

    _root, err = sd.prepare_dockerfile_build_context(
        str(tmp_path), DockerfileDefinition(id="x", content="   ")
    )
    assert err is not None and "dockerfile content is empty" in str(err)

    _root, err = sd.prepare_dockerfile_build_context(
        str(tmp_path), DockerfileDefinition(id="x", content="FROM scratch\n", files={"../evil": "x"})
    )
    assert err is not None and str(err).startswith("dockerfile file: ")


def test_isolated_recipes_and_effective_dockerfile(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_env(monkeypatch)
    built_in = DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE)
    assert sd.is_built_in_isolated_dockerfile(built_in)
    assert sd.is_built_in_isolated_dockerfile(
        DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE_BASE + sd.SEEDED_ISOLATED_DOCKERFILE_CLIS)
    )
    assert sd.is_built_in_isolated_dockerfile(
        DockerfileDefinition(
            content=sd.LEGACY_ISOLATED_DOCKERFILE_BASE + sd.ISOLATED_DOCKERFILE_CLIS
        )
    )
    assert not sd.is_built_in_isolated_dockerfile(
        DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE, files={"a": "b"})
    )
    assert not sd.is_built_in_isolated_dockerfile(
        DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE + "RUN echo x\n")
    )
    assert sd.dockerfile_reuses_runtime_image(sd.ISOLATED_DOCKERFILE)
    assert not sd.dockerfile_reuses_runtime_image("FROM scratch")

    old = DockerfileDefinition(content=sd.LEGACY_ISOLATED_DOCKERFILE_BASE + sd.SEEDED_ISOLATED_DOCKERFILE_CLIS)
    effective = sd.effective_isolated_dockerfile(old)
    assert effective.content == sd.ISOLATED_DOCKERFILE_BASE + sd.SEEDED_ISOLATED_DOCKERFILE_CLIS
    assert old.content == sd.LEGACY_ISOLATED_DOCKERFILE_BASE + sd.SEEDED_ISOLATED_DOCKERFILE_CLIS

    monkeypatch.setenv("AGENTFLOW_SKIP_CODEBUDDY_INSTALL", "1")
    skipped = sd.effective_isolated_dockerfile(old)
    assert "ARG CODEBUDDY_PACKAGE=\n" in skipped.content
    assert "ARG CODEBUDDY_PACKAGE=@tencent-ai/codebuddy-code" not in skipped.content
    assert sd.is_built_in_isolated_dockerfile(old)

    custom = DockerfileDefinition(content="FROM scratch\n")
    assert sd.effective_isolated_dockerfile(custom) is custom

    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", " hhcortex-platform:tested ")
    assert sd.isolated_runtime_image(built_in) == "hhcortex-platform:tested"
    assert sd.isolated_runtime_image(custom) == ""
    assert sd.isolated_runtime_image_env() == "hhcortex-platform:tested"
    error = sd.runtime_image_missing_error("img:missing")
    assert '"img:missing"' in str(error)
    assert "AGENTFLOW_ISOLATED_IMAGE" in str(error)
    assert "该镜像由 AGENTFLOW_ISOLATED_IMAGE 指定" in str(error)


async def test_preloaded_runtime_image_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", "platform:test")
    dockerfile = DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE)
    seen: list[str] = []

    async def missing(ctx: Any, image: str) -> bool:
        seen.append(image)
        return False

    monkeypatch.setattr(sd, "docker_image_exists", missing)
    assert await sd.preloaded_runtime_image_missing(None, dockerfile) is True
    assert await sd.preloaded_runtime_image_missing(
        None, DockerfileDefinition(content="FROM scratch\n")
    ) is False
    assert seen == ["platform:test"]


def test_build_watch_label_and_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_env(monkeypatch)
    watch = sd.docker_build_watch(DockerfileDefinition(id="id1", name=" backend "))
    assert watch.stage == "image"
    assert watch.label == "构建沙箱镜像 backend"
    assert watch.stall == 0.0 and watch.timeout == 0.0
    assert watch.stall_env == sd.DOCKER_BUILD_STALL_ENV
    monkeypatch.setenv(sd.DOCKER_BUILD_STALL_ENV, "300ms")
    monkeypatch.setenv(sd.DOCKER_BUILD_TIMEOUT_ENV, "2s")
    watch = sd.docker_build_watch(DockerfileDefinition(id="id1"))
    assert watch.label == "构建沙箱镜像 id1"
    assert watch.stall == pytest.approx(0.3) and watch.timeout == pytest.approx(2.0)


async def test_ensure_docker_image_builds_and_reports_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_env(monkeypatch)
    events: list[WorkspaceImageBuildProgress] = []
    commands: list[list[str]] = []
    exists = iter([False, False, False])

    async def image_exists(ctx: Any, image: str) -> bool:
        return next(exists, False)

    async def lock(ctx: Any, image: str) -> tuple[Any, BaseException | None]:
        return (lambda: None), None

    async def run_combined(ctx: Any, args: list[str], env: Any = None, timeout: Any = None):
        commands.append(list(args))
        return b"", None

    async def fake_run(build: Any, watch: Any, *, deadline: Any = None) -> str:
        assert watch.label == "构建沙箱镜像 base"
        assert watch.on_line is not None
        watch.on_line("#1 [internal] load metadata for docker.io/library/node")
        watch.on_line("unparsed line")
        return ""

    monkeypatch.setattr(sd, "docker_image_exists", image_exists)
    monkeypatch.setattr(sd, "lock_docker_image", lock)
    monkeypatch.setattr(sd, "_run_combined", run_combined)
    monkeypatch.setattr(sd.procwatch, "command_builder", lambda argv, **kw: (lambda control: None))
    monkeypatch.setattr(sd.procwatch, "run", fake_run)
    ctx = with_docker_build_progress(None, events.append)
    dockerfile = DockerfileDefinition(id="df1", name="base", content="FROM scratch\n")
    err = await sd.ensure_docker_image(ctx, str(tmp_path), dockerfile, "fake:image", "legacy:image")
    assert err is None
    assert commands == []
    assert events[0].step == "启动构建" and events[0].id != "" and events[0].done is False
    assert events[1].step == "读取基础镜像信息" and events[1].id == events[0].id
    assert events[-1].done is True and events[-1].failed is False


async def test_ensure_docker_image_failure_keeps_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_env(monkeypatch)

    async def image_exists(ctx: Any, image: str) -> bool:
        return False

    async def lock(ctx: Any, image: str) -> tuple[Any, BaseException | None]:
        return (lambda: None), None

    async def fail_run(build: Any, watch: Any, *, deadline: Any = None) -> str:
        exc = RuntimeError("exit status 1")
        exc.tail = "last build lines"  # type: ignore[attr-defined]
        raise exc

    monkeypatch.setattr(sd, "docker_image_exists", image_exists)
    monkeypatch.setattr(sd, "lock_docker_image", lock)
    monkeypatch.setattr(sd.procwatch, "run", fail_run)
    dockerfile = DockerfileDefinition(id="df1", content="FROM scratch\n")
    err = await sd.ensure_docker_image(None, str(tmp_path), dockerfile, "fake:image", "")
    assert err is not None
    assert str(err) == "docker build: exit status 1: last build lines"


async def test_create_docker_validates_content_and_privileged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_env(monkeypatch)
    profile = SandboxProfile(driver="docker")
    sandbox, err = await sd.create_docker(
        None, "run-1", str(tmp_path), profile, SandboxRequirements(), DockerfileDefinition(content="  ")
    )
    assert sandbox is None and err is not None
    assert str(err) == "docker sandbox requires a dockerfile"

    sandbox, err = await sd.create_docker(
        None,
        "run-1",
        str(tmp_path),
        profile,
        SandboxRequirements(),
        DockerfileDefinition(content="FROM scratch\n"),
    )
    assert err is None and sandbox is not None
    assert sandbox.id() == "run-1" and sandbox.name == "agentflow-run-1"
    assert sandbox.driver() == "docker"
    assert sandbox.workspace_path == str(tmp_path)

    privileged = SandboxProfile(driver="docker", privileged=True)
    sandbox, err = await sd.create_docker(
        None, "run-2", str(tmp_path), privileged, SandboxRequirements(), DockerfileDefinition(content="FROM scratch\n")
    )
    assert sandbox is None and err is not None and "特权" in str(err)

    enabled = with_privileged_sandbox_setting(None, lambda ctx: True)
    sandbox, err = await sd.create_docker(
        enabled,
        "run-2",
        str(tmp_path),
        privileged,
        SandboxRequirements(),
        DockerfileDefinition(content="FROM scratch\n"),
    )
    assert err is None and sandbox is not None
    assert sandbox.profile.privileged is True


async def test_ensure_started_creates_container_with_expected_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr(sd, "_geteuid", lambda: 0)
    monkeypatch.setattr(sd, "_getegid", lambda: 0)
    from hhcortex.runtime import git_workspace_tools

    monkeypatch.setattr(git_workspace_tools, "ensure_docker_git_tools_directory", lambda root: None)
    cache = FakeImageCache("fake:image")
    limits = FakeLimits()
    sandbox = _sandbox(tmp_path, cache=cache, limits=limits)
    monkeypatch.setattr(
        sd,
        "inspect_docker_workspace",
        lambda ctx, name: _async((None, None)),
    )
    monkeypatch.setattr(sd, "start_existing_docker_workspace", lambda ctx, name, priv: _async(False))
    monkeypatch.setattr(sd, "inherits_platform_entrypoint", lambda ctx, image: _async(False))
    monkeypatch.setattr(sd, "wait_docker_workspace_ready", lambda ctx, name: _async(None))
    commands: list[list[str]] = []

    async def run_combined(ctx: Any, args: list[str], env: Any = None, timeout: Any = None):
        commands.append(list(args))
        return b"", None

    monkeypatch.setattr(sd, "_run_combined", run_combined)
    err = await sandbox.ensure_started(None)
    assert err is None
    assert sandbox.started is True and sandbox.built_image == "fake:image"
    assert sandbox.mapped_user_ready is True
    assert len(limits.created) == 1
    name, args, skip_storage = limits.created[0]
    assert name == "agentflow-run-1" and skip_storage is False
    joined = " ".join(args)
    assert "--init" in args
    assert "--cap-drop=ALL --security-opt no-new-privileges" in joined
    assert f"-v {tmp_path}:/workspace" in joined
    assert "--mount type=bind,src=" in joined and f"dst={sd.DOCKER_GIT_TOOLS_MOUNT},readonly" in joined
    assert "fake:image" in args
    assert "trap : TERM INT; sleep infinity & wait" in args
    assert commands[-1] == ["docker", "start", "agentflow-run-1"]
    assert cache.released == 1
    # Reuse short-circuits once started.
    assert await sandbox.ensure_started(None) is None
    assert len(limits.created) == 1


async def test_ensure_started_uses_platform_entrypoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", "platform:test")
    monkeypatch.setattr(sd, "_geteuid", lambda: 0)
    from hhcortex.runtime import git_workspace_tools

    monkeypatch.setattr(git_workspace_tools, "ensure_docker_git_tools_directory", lambda root: None)
    sandbox = _sandbox(
        tmp_path,
        dockerfile=DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE),
        cache=FakeImageCache("platform:test"),
    )
    monkeypatch.setattr(sd, "inspect_docker_workspace", lambda ctx, name: _async((None, None)))
    monkeypatch.setattr(sd, "start_existing_docker_workspace", lambda ctx, name, priv: _async(False))
    monkeypatch.setattr(sd, "wait_docker_workspace_ready", lambda ctx, name: _async(None))
    monkeypatch.setattr(sd, "inherits_platform_entrypoint", lambda ctx, image: _async(False))
    monkeypatch.setattr(sd, "_run_combined", lambda *a, **k: _async((b"", None)))
    err = await sandbox.ensure_started(None)
    assert err is None
    _name, args, _skip = sandbox.limits.created[0]
    index = args.index("--entrypoint")
    assert args[index:] == ["--entrypoint", "sh", "platform:test", "-lc", "trap : TERM INT; sleep infinity & wait"]


async def test_ensure_started_reuses_existing_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_env(monkeypatch)
    from hhcortex.runtime import git_workspace_tools

    git_tools = git_workspace_tools.docker_git_tools_directory(str(tmp_path), "agentflow-run-1")
    sandbox = _sandbox(tmp_path)
    inspection = sd.DockerWorkspaceInspection(
        source=str(tmp_path),
        git_tools=git_tools,
        user="",
        cgroupns_mode="private",
        privileged=False,
    )
    monkeypatch.setattr(sd, "inspect_docker_workspace", lambda ctx, name: _async((inspection, None)))
    calls: list[tuple[str, str, bool]] = []

    async def start_existing(ctx: Any, name: str, privileged: bool) -> bool:
        calls.append(("start", name, privileged))
        return True

    monkeypatch.setattr(sd, "start_existing_docker_workspace", start_existing)

    async def no_dep_match(self: Any, source: str, image: str) -> bool:
        return False

    async def no_probe(self: Any, ctx: Any) -> bool:
        return False

    monkeypatch.setattr(sd.DockerSandbox, "matches_dependency_cache_mount", no_dep_match)
    monkeypatch.setattr(sd.DockerSandbox, "probe_dependency_cache", no_probe)
    err = await sandbox.ensure_started(None)
    assert err is None
    assert calls == [("start", "agentflow-run-1", False)]
    assert sandbox.started is True and sandbox.git_tools_root == git_tools
    assert sandbox.mapped_user_ready is True
    assert sandbox.dependency_cache_ready is False


async def test_ensure_started_rejects_foreign_workspace_bind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_env(monkeypatch)
    sandbox = _sandbox(tmp_path)
    inspection = sd.DockerWorkspaceInspection(source=str(tmp_path / "other"))
    monkeypatch.setattr(sd, "inspect_docker_workspace", lambda ctx, name: _async((inspection, None)))
    err = await sandbox.ensure_started(None)
    assert err is not None
    assert str(err) == f"docker sandbox agentflow-run-1 is bound to {tmp_path / 'other'}, not {tmp_path}"
    assert sandbox.started is False


async def test_ensure_started_returns_image_cache_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_env(monkeypatch)
    cache = FakeImageCache(err=sd.runtime_image_missing_error("platform:test"))
    sandbox = _sandbox(tmp_path, cache=cache)
    monkeypatch.setattr(sd, "inspect_docker_workspace", lambda ctx, name: _async((None, None)))
    monkeypatch.setattr(sd, "start_existing_docker_workspace", lambda ctx, name, priv: _async(False))
    err = await sandbox.ensure_started(None)
    assert err is not None and "AGENTFLOW_ISOLATED_IMAGE" in str(err)
    assert sandbox.started is False


async def test_exec_recreates_once_on_cwd_outside_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_env(monkeypatch)
    sandbox = _sandbox(tmp_path)
    sandbox.started = True
    attempts = 0
    recreates = 0

    async def exec_once(ctx: Any, command: CommandSpec, sink: Any) -> tuple[str, BaseException | None]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return "oci", RuntimeError("current working directory is outside of container mount namespace")
        return "ok", None

    async def recreate(ctx: Any) -> BaseException | None:
        nonlocal recreates
        recreates += 1
        return None

    monkeypatch.setattr(sandbox, "exec_once", exec_once)
    monkeypatch.setattr(sandbox, "recreate", recreate)
    out, err = await sandbox.exec(None, CommandSpec(argv=["true"]), None)
    assert out == "ok" and err is None
    assert attempts == 2 and recreates == 1


async def test_exec_recreate_failure_reports_cwd_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_env(monkeypatch)
    sandbox = _sandbox(tmp_path)
    sandbox.started = True

    async def exec_once(ctx: Any, command: CommandSpec, sink: Any) -> tuple[str, BaseException | None]:
        return "out", RuntimeError("current working directory is outside of container mount namespace")

    async def recreate(ctx: Any) -> BaseException | None:
        return RuntimeError("recreate failed")

    monkeypatch.setattr(sandbox, "exec_once", exec_once)
    monkeypatch.setattr(sandbox, "recreate", recreate)
    out, err = await sandbox.exec(None, CommandSpec(argv=["true"]), None)
    assert out == "out"
    assert err is not None
    assert str(err).startswith("current working directory is outside of container mount namespace: ")


async def test_exec_annotates_docker_gone_and_invalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_env(monkeypatch)
    sandbox = _sandbox(tmp_path)
    sandbox.started = True

    async def exec_once(ctx: Any, command: CommandSpec, sink: Any) -> tuple[str, BaseException | None]:
        return "Error response from daemon: No such container: agentflow-run-1\n", RuntimeError("exit status 1")

    monkeypatch.setattr(sandbox, "exec_once", exec_once)
    _out, err = await sandbox.exec(None, CommandSpec(argv=["true"]), None)
    assert err is not None
    assert "No such container" in str(err)
    assert sandbox.started is False


async def test_exec_once_masks_secret_environment_and_uses_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_env(monkeypatch)
    sandbox = _sandbox(
        tmp_path,
        profile=SandboxProfile(driver="docker", environment={"PROFILE_KEY": "profile"}),
    )
    sandbox.toolchain_exec_env = lambda: None  # type: ignore[method-assign]
    captured: list[Any] = []

    async def run_command(invocation: Any, sink: Any, command: Any, ctx: Any) -> tuple[str, BaseException | None]:
        captured.append(invocation)
        return "ok", None

    monkeypatch.setattr(sd, "run_command", run_command)
    command = CommandSpec(
        argv=["echo", "hi"],
        stdin=b"input",
        environment={"KEY": "secret-key", "PUBLIC": "value"},
        project_credential_env={"SECRET": "secret-token"},
        credential_env_keys=["KEY"],
    )
    out, err = await sandbox.exec_once(None, command, None)
    assert out == "ok" and err is None
    invocation = captured[0]
    argv = invocation.argv
    assert argv[:2] == ["docker", "exec"]
    assert argv[2] == "-i"
    assert "agentflow-run-1" in argv
    assert "SECRET" in argv and "SECRET=secret-token" not in argv
    assert "KEY" in argv and "KEY=secret-key" not in argv
    assert "PUBLIC=value" in argv and "PROFILE_KEY=profile" in argv
    assert "secret-token" not in " ".join(argv)
    assert invocation.stdin == b"input"
    assert invocation.env is not None and "SECRET=secret-token" in invocation.env


async def test_close_removes_container_image_and_git_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _sandbox(tmp_path, cache=FakeImageCache("agentflow-tmp-run-1"))
    sandbox.started = True
    sandbox.built_image = "agentflow-tmp-run-1"
    git_root = tmp_path / "git-tools"
    git_root.mkdir()
    sandbox.git_tools_root = str(git_root)
    removed: list[tuple[Any, str, str]] = []

    async def remove(ctx: Any, name: str, image: str) -> None:
        removed.append((ctx, name, image))

    monkeypatch.setattr(sd, "remove_docker_sandbox", remove)
    err = await sandbox.close(None)
    assert err is None
    assert removed == [(None, "agentflow-run-1", "agentflow-tmp-run-1")]
    assert sandbox.started is False and sandbox.built_image == ""
    assert not git_root.exists()


def test_dependency_cache_environment_flag() -> None:
    sandbox = sd.DockerSandbox(id="x", workspace="", profile=SandboxProfile(driver="docker"))
    assert sandbox.dependency_cache_environment() is None
    sandbox.dependency_cache_ready = True
    env = sandbox.dependency_cache_environment()
    assert env is not None and env["NPM_CONFIG_CACHE"].startswith(sd.DEPENDENCY_CACHE_MOUNT)
    sandbox.dependency_cache_ready = False
    assert sandbox.dependency_cache_environment() is None
    sandbox.dependencyCacheReady = True
    assert sandbox.dependency_cache_environment() is not None


def _async(value: Any) -> Any:
    async def run() -> Any:
        return value

    return run()