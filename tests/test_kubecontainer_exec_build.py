"""Exec script translation and BuildKit Job state machine tests."""

from __future__ import annotations

import json
import os
import shlex
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.kubecontainer import build as kbuild
from hhcortex.kubecontainer import exec as kexec
from hhcortex.kubecontainer import settings as ksettings


def _settings(**env: str) -> ksettings.KubeSettings:
    base = {
        "HHCORTEX_KUBE_NAMESPACE": "hhcortex",
        "HHCORTEX_KUBE_DATA_ROOT": "/data",
        "HHCORTEX_KUBE_NODE_NAME": "k8s-node02",
        "HHCORTEX_KUBE_BUILD_REPOSITORY": "registry.example.com/ns/sbx",
    }
    base.update(env)
    return ksettings.load_settings(base)


def _proc(returncode: int = 0, stdout: str = "", stderr: str = "") -> Any:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


# --------------------------------------------------------------------------- exec


def test_parse_exec_argv_options_and_command() -> None:
    request = kexec.parse_docker_exec_argv(
        ["-it", "-e", "A=1", "-e", "FROM_ENV", "--workdir", "/tmp", "agentflow-demo", "sh", "-c", "echo hi"],
        environ={"FROM_ENV": "x"},
    )
    assert request.container == "agentflow-demo"
    assert request.interactive is True and request.tty is True
    assert request.workdir == "/tmp"
    assert request.env == {"A": "1", "FROM_ENV": "x"}
    assert request.command == ["sh", "-c", "echo hi"]


def test_parse_exec_rejects_bad_inputs() -> None:
    with pytest.raises(kexec.ExecRequestError):
        kexec.parse_docker_exec_argv(["-i"])
    with pytest.raises(kexec.ExecRequestError):
        kexec.parse_docker_exec_argv(["agentflow-demo"])
    with pytest.raises(kexec.ExecRequestError):
        kexec.parse_docker_exec_argv(["-e", "1BAD=x", "agentflow-demo", "sh"])
    with pytest.raises(kexec.ExecRequestError):
        kexec.parse_docker_exec_argv(["--user", "1000", "agentflow-demo", "sh"])
    with pytest.raises(kexec.ExecRequestError):
        kexec.parse_docker_exec_argv(["-w", "relative", "agentflow-demo", "sh"])


def test_build_exec_script_quotes_and_self_deletes() -> None:
    request = kexec.ExecRequest(
        container="agentflow-demo",
        command=["sh", "-c", "echo 'hi there'"],
        workdir="/workspace",
        env={"TOKEN": "s'ecret value", "PLAIN": "v"},
    )
    script = kexec.build_exec_script(request)
    lines = script.splitlines()
    assert lines[0] == "#!/bin/sh"
    assert lines[1] == 'rm -f "$0"'
    assert "export TOKEN=" + shlex.quote("s'ecret value") in lines
    assert "export PLAIN=v" in lines
    assert "cd /workspace" in lines
    assert lines[-1].startswith("exec ") and shlex.quote("echo 'hi there'") in lines[-1]


def test_write_exec_script_creates_private_file_and_cleans(tmp_path: Any) -> None:
    workspace = tmp_path / "workspaces" / "demo"
    workspace.mkdir(parents=True)
    platform_path, pod_path = kexec.write_exec_script(str(workspace), "#!/bin/sh\necho ok\n")
    assert os.path.isfile(platform_path)
    assert pod_path.startswith("/workspace/.agentflow/runtime/kubernetes-exec/")
    assert os.path.dirname(platform_path).endswith(os.path.join(".agentflow", "runtime", "kubernetes-exec"))
    if os.name != "nt":
        assert (os.stat(platform_path).st_mode & 0o777) == 0o600
        assert (os.stat(os.path.dirname(platform_path)).st_mode & 0o777) == 0o700


def test_run_exec_uses_kubectl_with_script_path_and_cleans_up(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "demo"
    workspace.mkdir()
    settings = _settings()
    pod = {
        "metadata": {"name": "hh-sbx-demo"},
        "spec": {"containers": [{"name": "workspace"}]},
        "status": {"phase": "Running"},
    }
    record = {
        "pod_name": "hh-sbx-demo",
        "logical_name": "agentflow-demo",
        "image": "img",
        "mounts": [{"source": "/data/workspaces/demo", "target": "/workspace", "readOnly": False}],
        "labels": {},
        "env": {},
        "started_at": "",
        "annotations": {},
    }
    monkeypatch.setattr(kexec, "get_pod", lambda s, n: pod)
    monkeypatch.setattr(kexec, "verify_owned_pod", lambda p, logical: record)
    monkeypatch.setattr(kexec, "_workspace_dir", lambda rec: str(workspace))
    captured: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        name = os.path.basename(argv[-1])
        platform_script = os.path.join(str(workspace), ".agentflow", "runtime", "kubernetes-exec", name)
        captured["script_exists"] = os.path.exists(platform_script)
        with open(platform_script, encoding="utf-8") as handle:
            captured["script_text"] = handle.read()
        return _proc(0)

    monkeypatch.setattr(kexec.subprocess, "run", fake_run)
    code = kexec.run_exec(
        settings,
        ["-it", "-e", "API_KEY=secret-value", "-w", "/tmp", "agentflow-demo", "sh", "-lc", "echo hi"],
        environ={},
    )
    assert code == 0
    argv = captured["argv"]
    assert argv[:6] == [settings.kubectl, "-n", "hhcortex", "exec", "hh-sbx-demo", "-c"]
    assert argv[6:9] == ["workspace", "-i", "-t"]
    assert argv[9] == "--" and argv[10] == "sh"
    assert argv[11].startswith("/workspace/.agentflow/runtime/kubernetes-exec/")
    assert captured["script_exists"] is True
    assert "API_KEY" not in " ".join(argv) and "secret-value" not in " ".join(argv)
    # Script is removed after the command finishes.
    assert not os.path.exists(
        os.path.join(
            str(workspace),
            ".agentflow",
            "runtime",
            "kubernetes-exec",
            os.path.basename(argv[11]),
        )
    )


# --------------------------------------------------------------------------- build


def test_parse_build_argv_and_reject_browser_local_build() -> None:
    request = kbuild.parse_docker_build_argv(["-t", "registry.example.com/ns/sbx:ctx", "/data/workspaces/demo/.agentflow/docker/ctx"])
    assert request.image == "registry.example.com/ns/sbx:ctx"
    assert request.context_dir.endswith("/ctx")
    with pytest.raises(kbuild.BuildRequestError, match="不支持选项"):
        kbuild.parse_docker_build_argv(["-t", "img", "--build-arg", "A=B", "/tmp/x"])
    with pytest.raises(kbuild.BuildRequestError):
        kbuild.parse_docker_build_argv(["-t", "img"])


def test_build_job_spec_layout() -> None:
    s = _settings()
    job = kbuild.build_job_spec(
        s,
        image_id="ctx",
        context_subpath="workspaces/demo/.agentflow/docker/ctx",
        image_ref="registry.example.com/ns/sbx:ctx",
    )
    assert job["kind"] == "Job"
    meta = job["metadata"]
    assert meta["name"] == "hh-bld-ctx"
    assert meta["labels"]["hhcortex.dev/role"] == "build"
    assert meta["labels"]["hhcortex.dev/managed-by"] == "hhcortex-runtime"
    assert meta["annotations"]["hhcortex.dev/image"] == "registry.example.com/ns/sbx:ctx"
    assert job["spec"]["backoffLimit"] == 0
    assert job["spec"]["activeDeadlineSeconds"] == 2400
    pod_spec = job["spec"]["template"]["spec"]
    assert pod_spec["restartPolicy"] == "Never"
    assert pod_spec["automountServiceAccountToken"] is False
    assert pod_spec["nodeSelector"] == {"kubernetes.io/hostname": "k8s-node02"}
    container = pod_spec["containers"][0]
    assert container["name"] == "buildkit"
    assert container["securityContext"] == {"privileged": True}
    assert "type=image,name=registry.example.com/ns/sbx:ctx,push=true" in container["args"]
    mounts = {m["name"] + ":" + m["mountPath"]: m for m in container["volumeMounts"]}
    context_mount = mounts["data:/context"]
    assert context_mount["subPath"] == "workspaces/demo/.agentflow/docker/ctx"
    assert context_mount["readOnly"] is True
    assert mounts["data:/var/lib/buildkit"]["subPath"] == "buildkit-cache/ctx"
    assert mounts["registry:/root/.docker"]["readOnly"] is True
    volumes = {v["name"]: v for v in pod_spec["volumes"]}
    assert volumes["data"]["persistentVolumeClaim"]["claimName"] == "hhcortex-data"
    assert volumes["registry"]["secret"]["secretName"] == "hhcortex-registry-push"


def test_run_build_state_machine_creates_waits_and_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings()
    jobs: dict[str, dict[str, Any]] = {}
    calls: list[list[str]] = []

    def fake_kubectl(settings: Any, args: list[str], **kwargs: Any) -> Any:
        calls.append(list(args))
        if args[2] == "get":
            name = args[4]
            job = jobs.get(name)
            if job is None:
                return _proc(1, "", f'Error from server (NotFound): jobs.batch "{name}" not found')
            return _proc(0, json.dumps(job), "")
        if args[2] == "create":
            spec = json.loads(kwargs["input_text"])
            name = spec["metadata"]["name"]
            jobs[name] = {**spec, "status": {"active": 1}}
            return _proc(0, "{}", "")
        if args[2] == "delete":
            jobs.pop(args[4], None)
            return _proc(0, "", "")
        raise AssertionError(f"unexpected kubectl args: {args}")

    polls = 0

    def fake_sleep(seconds: float) -> None:
        nonlocal polls
        polls += 1
        if polls >= 2:
            job = jobs["hh-bld-ctx"]
            job["status"] = {"succeeded": 1}

    monkeypatch.setattr(kbuild, "run_kubectl", fake_kubectl)
    code = kbuild.run_build(
        settings,
        ["-t", "registry.example.com/ns/sbx:ctx", "/data/workspaces/demo/.agentflow/docker/ctx"],
        sleep=fake_sleep,
    )
    assert code == 0
    assert "hh-bld-ctx" in jobs
    creates = [c for c in calls if c[2] == "create"]
    assert len(creates) == 1


def test_run_build_failed_job_logs_deletes_and_rebuilds(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    settings = _settings()
    state = {"jobs": {}, "builds": 0, "logs": 0}

    def fake_kubectl(settings: Any, args: list[str], **kwargs: Any) -> Any:
        if args[2] == "get":
            job = state["jobs"].get(args[4])
            if job is None:
                return _proc(1, "", "NotFound")
            return _proc(0, json.dumps(job), "")
        if args[2] == "create":
            spec = json.loads(kwargs["input_text"])
            state["builds"] += 1
            if state["builds"] == 1:
                spec["status"] = {"failed": 1}
            else:
                spec["status"] = {"succeeded": 1}
            state["jobs"][spec["metadata"]["name"]] = spec
            return _proc(0, "{}", "")
        if args[2] == "logs":
            state["logs"] += 1
            return _proc(0, "build failure tail", "")
        if args[2] == "delete":
            state["jobs"].pop(args[4], None)
            return _proc(0, "", "")
        raise AssertionError(args)

    monkeypatch.setattr(kbuild, "run_kubectl", fake_kubectl)
    code = kbuild.run_build(
        settings,
        ["-t", "registry.example.com/ns/sbx:ctx", "/data/workspaces/demo/.agentflow/docker/ctx"],
        sleep=lambda _s: None,
    )
    assert code == 0
    assert state["builds"] == 2
    assert state["logs"] == 1
    assert "build failure tail" in capsys.readouterr().err


def test_run_build_query_error_aborts_without_create(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings()
    calls: list[list[str]] = []

    def fake_kubectl(settings: Any, args: list[str], **kwargs: Any) -> Any:
        calls.append(list(args))
        return _proc(1, "", "Error from server (Forbidden): jobs.batch is forbidden")

    monkeypatch.setattr(kbuild, "run_kubectl", fake_kubectl)
    code = kbuild.run_build(
        settings,
        ["-t", "registry.example.com/ns/sbx:ctx", "/data/workspaces/demo/.agentflow/docker/ctx"],
        sleep=lambda _s: None,
    )
    assert code == 1
    assert all(c[2] != "create" for c in calls)


def test_run_build_respects_disable_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(AGENTFLOW_KUBE_DISABLE_CUSTOM_BUILD="true")

    def fail_kubectl(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("kubectl must not be called when custom build is disabled")

    monkeypatch.setattr(kbuild, "run_kubectl", fail_kubectl)
    code = kbuild.run_build(
        settings,
        ["-t", "registry.example.com/ns/sbx:ctx", "/data/workspaces/demo/.agentflow/docker/ctx"],
        sleep=lambda _s: None,
    )
    assert code == 1


def test_run_build_rejects_context_outside_data_root(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings()
    code = kbuild.run_build(settings, ["-t", "registry.example.com/ns/sbx:ctx", "/tmp/browser-build"], sleep=lambda _s: None)
    assert code == 1