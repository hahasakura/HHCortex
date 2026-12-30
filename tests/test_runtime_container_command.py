"""Container command factory and Kubernetes runtime wiring tests."""

from __future__ import annotations

import asyncio
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.runtime import container_command as cc
from hhcortex.runtime import conversation_network
from hhcortex.runtime import sandbox_manager as sm
from hhcortex.runtime.core import CommandSpec
from hhcortex.runtime.workspace_terminal_sandbox import docker_terminal_command


def _make_exec(tmp_path: Any, name: str) -> str:
    path = tmp_path / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv("AGENTFLOW_CONTAINER_COMMAND", raising=False)
    monkeypatch.delenv("AGENTFLOW_CONTAINER_BACKEND", raising=False)
    monkeypatch.delenv("AGENTFLOW_REQUIRE_CONTAINER_SANDBOX", raising=False)
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.delenv("AGENTFLOW_CONVERSATION_RELAY_HOST", raising=False)
    monkeypatch.delenv("AGENTFLOW_CONVERSATION_DOCKER_NETWORK", raising=False)
    cc.reset_caches()
    yield
    cc.reset_caches()


def test_default_backend_is_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    assert cc.configured_command() == ""
    assert cc.container_backend() == cc.BACKEND_DOCKER
    argv = ["docker", "ps", "-aq"]
    assert cc.resolve_container_argv(argv)[1:] == ["ps", "-aq"]
    assert cc.resolve_container_argv(["sh", "-c", "x"]) == ["sh", "-c", "x"]


def test_kubernetes_command_routes_docker_argv(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = _make_exec(tmp_path, "agentflow-kubernetes")
    monkeypatch.setenv("AGENTFLOW_CONTAINER_COMMAND", exe)
    assert cc.container_backend() == cc.BACKEND_KUBERNETES
    assert cc.container_executable() == exe
    assert cc.container_available() is True
    resolved = cc.resolve_container_argv(["docker", "exec", "-i", "agentflow-x", "sh"])
    assert resolved == [exe, "exec", "-i", "agentflow-x", "sh"]


def test_docker_basename_with_exe_suffix_is_still_docker(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = _make_exec(tmp_path, "docker.exe")
    monkeypatch.setenv("AGENTFLOW_CONTAINER_COMMAND", exe)
    assert cc.container_backend() == cc.BACKEND_DOCKER


def test_unknown_command_basename_is_rejected(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = _make_exec(tmp_path, "my-wrapper.sh")
    monkeypatch.setenv("AGENTFLOW_CONTAINER_COMMAND", exe)
    with pytest.raises(RuntimeError, match="unsupported"):
        cc.container_backend()


def test_missing_configured_executable_is_error(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_CONTAINER_COMMAND", str(tmp_path / "agentflow-kubernetes"))
    with pytest.raises(RuntimeError, match="not found"):
        cc.container_executable()


def test_container_ready_runs_version_and_caches(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = _make_exec(tmp_path, "docker")
    monkeypatch.setenv("AGENTFLOW_CONTAINER_COMMAND", exe)
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        calls.append(list(argv))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert cc.container_ready(timeout=1.0) is True
    assert cc.container_ready(timeout=1.0) is True
    assert len(calls) == 1
    assert calls[0] == [exe, "version", "--format", "{{.Server.Version}}"]


def test_container_ready_kubernetes_checks_executable_without_spawning(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = _make_exec(tmp_path, "agentflow-kubernetes")
    monkeypatch.setenv("AGENTFLOW_CONTAINER_COMMAND", exe)

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        raise AssertionError("kubernetes readiness must not spawn the adapter")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert cc.container_ready(timeout=1.0) is True
    monkeypatch.setenv("AGENTFLOW_CONTAINER_COMMAND", str(tmp_path / "missing"))
    assert cc.container_ready(timeout=1.0) is False


def test_terminal_command_uses_factory_and_passes_kube_env(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = _make_exec(tmp_path, "agentflow-kubernetes")
    monkeypatch.setenv("AGENTFLOW_CONTAINER_COMMAND", exe)
    monkeypatch.setenv("HHCORTEX_KUBE_NAMESPACE", "hhcortex")
    monkeypatch.setenv("KUBECONFIG", "/tmp/kubeconfig")
    sandbox = SimpleNamespace(name="agentflow-run1", id="run1", profile=None, requirements=None, limits=None)
    command = CommandSpec(argv=["bash"], environment={"FOO": "bar"})
    terminal = docker_terminal_command(sandbox, command)
    assert terminal.argv[0] == exe
    assert terminal.argv[1] == "exec"
    assert "-it" in terminal.argv
    assert "HHCORTEX_KUBE_NAMESPACE=hhcortex" in terminal.environment
    assert "KUBECONFIG=/tmp/kubeconfig" in terminal.environment


def test_conversation_network_kubernetes_short_circuit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_CONVERSATION_DOCKER_NETWORK", "kubernetes")
    monkeypatch.setenv("AGENTFLOW_CONVERSATION_RELAY_HOST", "10.244.0.15")
    host, network, err = asyncio.run(conversation_network.conversation_docker_access(None))
    assert (host, network, err) == ("10.244.0.15", "kubernetes", None)


def test_conversation_network_kubernetes_requires_pod_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_CONVERSATION_DOCKER_NETWORK", "kubernetes")
    host, network, err = asyncio.run(conversation_network.conversation_docker_access(None))
    assert host == "" and network == ""
    assert err is not None and "AGENTFLOW_CONVERSATION_RELAY_HOST" in err


def test_conversation_network_rejects_invalid_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_CONVERSATION_DOCKER_NETWORK", "kubernetes")
    monkeypatch.setenv("AGENTFLOW_CONVERSATION_RELAY_HOST", "not-an-ip")
    host, network, err = asyncio.run(conversation_network.conversation_docker_access(None))
    assert host == "" and err is not None


def test_kubernetes_profile_problem_rejects_unsupported_fields() -> None:
    base = SimpleNamespace(
        privileged=False,
        cpu_millicores=0,
        memory_mib=0,
        storage_mib=0,
        read_only_root_fs=False,
        network_disabled=False,
        dependency_cache=False,
    )
    assert sm.kubernetes_profile_problem(base) == ""
    for field, value, keyword in (
        ("privileged", True, "privileged"),
        ("cpu_millicores", 500, "cpuMillicores"),
        ("memory_mib", 512, "memoryMiB"),
        ("storage_mib", 1024, "storageMiB"),
        ("read_only_root_fs", True, "readOnlyRootFS"),
        ("network_disabled", True, "networkDisabled"),
        ("dependency_cache", True, "dependencyCache"),
    ):
        profile = SimpleNamespace(**{**base.__dict__, field: value})
        problem = sm.kubernetes_profile_problem(profile)
        assert keyword in problem


def test_require_container_sandbox_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    assert sm.require_container_sandbox() is False
    monkeypatch.setenv("AGENTFLOW_REQUIRE_CONTAINER_SANDBOX", "true")
    assert sm.require_container_sandbox() is True


def test_in_cluster_defaults_to_kubernetes_without_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
    assert cc.container_backend() == cc.BACKEND_KUBERNETES
    assert cc.require_container_sandbox() is True
    assert sm.require_container_sandbox() is True
    assert cc.container_executable().replace("\\", "/").endswith("agentflow-kubernetes")
    resolved = cc.resolve_container_argv(["docker", "ps"])
    assert resolved[1] == "ps"
    assert resolved[0].replace("\\", "/").endswith("agentflow-kubernetes")


def test_explicit_backend_overrides_cluster_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
    monkeypatch.setenv("AGENTFLOW_CONTAINER_BACKEND", "docker")
    assert cc.container_backend() == cc.BACKEND_DOCKER
    assert cc.require_container_sandbox() is False
    monkeypatch.setenv("AGENTFLOW_CONTAINER_COMMAND", "docker")
    assert cc.container_backend() == cc.BACKEND_DOCKER
    monkeypatch.setenv("AGENTFLOW_REQUIRE_CONTAINER_SANDBOX", "true")
    assert cc.require_container_sandbox() is True
    monkeypatch.setenv("AGENTFLOW_CONTAINER_BACKEND", "vm")
    monkeypatch.delenv("AGENTFLOW_CONTAINER_COMMAND")
    with pytest.raises(RuntimeError, match="unsupported"):
        cc.container_backend()


def test_explicit_env_disables_strict_in_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
    monkeypatch.setenv("AGENTFLOW_REQUIRE_CONTAINER_SANDBOX", "false")
    assert cc.container_backend() == cc.BACKEND_KUBERNETES
    assert cc.require_container_sandbox() is False
