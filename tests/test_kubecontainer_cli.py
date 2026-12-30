"""CLI dispatch tests for agentflow-kubernetes against a fake kubectl."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.kubecontainer import cli


class FakeKube:
    """Tiny in-memory kubectl emulator for pods and jobs."""

    def __init__(self) -> None:
        self.pods: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.calls: list[list[str]] = []
        self.forbid = False

    def _proc(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> Any:
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    def __call__(self, argv: list[str], **kwargs: Any) -> Any:
        args = list(argv[1:])
        self.calls.append(args)
        if self.forbid:
            return self._proc(1, "", "Error from server (Forbidden): pods is forbidden")
        if args[:2] == ["-n", "hhcortex"]:
            rest = args[2:]
        else:
            rest = args
        verb = rest[0]
        if verb == "get":
            resource = rest[1]
            if resource == "pod":
                name = rest[2]
                pod = self.pods.get(name)
                if pod is None:
                    return self._proc(1, "", f'Error from server (NotFound): pods "{name}" not found')
                return self._proc(0, json.dumps(pod), "")
            if resource == "pods":
                return self._proc(0, json.dumps({"items": list(self.pods.values())}), "")
            if resource == "job":
                name = rest[2]
                job = self.jobs.get(name)
                if job is None:
                    return self._proc(1, "", f'Error from server (NotFound): jobs.batch "{name}" not found')
                return self._proc(0, json.dumps(job), "")
            if resource == "jobs":
                return self._proc(0, json.dumps({"items": list(self.jobs.values())}), "")
        if verb == "create":
            payload = json.loads(kwargs.get("input_text") or kwargs.get("input") or "{}")
            kind = payload.get("kind")
            name = payload["metadata"]["name"]
            if kind == "Pod":
                if name in self.pods:
                    return self._proc(1, "", f'Error from server (AlreadyExists): pods "{name}" already exists')
                payload.setdefault("status", {})
                payload["status"] = {
                    "phase": "Running",
                    "containerStatuses": [{"name": "workspace", "ready": True, "state": {"running": {}}}],
                }
                self.pods[name] = payload
                return self._proc(0, json.dumps(payload), "")
            if kind == "Job":
                if name in self.jobs:
                    return self._proc(1, "", f'Error from server (AlreadyExists): jobs.batch "{name}" already exists')
                self.jobs[name] = payload
                return self._proc(0, json.dumps(payload), "")
        if verb == "delete":
            resource = rest[1]
            name = rest[2]
            store = self.pods if resource == "pod" else self.jobs
            if name not in store:
                if "--ignore-not-found=true" in rest:
                    return self._proc(0, "", "")
                return self._proc(1, "", f'Error from server (NotFound): {resource} "{name}" not found')
            del store[name]
            return self._proc(0, f'{resource} "{name}" deleted', "")
        if verb == "patch":
            name = rest[2]
            payload = json.loads(rest[rest.index("-p") + 1])
            pod = self.pods.get(name)
            if pod is None:
                return self._proc(1, "", "NotFound")
            annotations = pod["metadata"].setdefault("annotations", {})
            for key, value in (payload.get("metadata", {}).get("annotations") or {}).items():
                if value is None:
                    annotations.pop(key, None)
                else:
                    annotations[key] = value
            return self._proc(0, json.dumps(pod), "")
        if verb == "logs":
            return self._proc(0, "log-line\n", "")
        if verb == "exec":
            return self._proc(0, "exec-ok\n", "")
        return self._proc(1, "", f"unexpected kubectl args: {rest}")


def _env(**extra: str) -> dict[str, str]:
    base = {
        "HHCORTEX_KUBE_NAMESPACE": "hhcortex",
        "HHCORTEX_KUBE_DATA_ROOT": "/data",
        "HHCORTEX_KUBE_NODE_NAME": "k8s-node02",
        "HHCORTEX_KUBE_BUILD_REPOSITORY": "registry.example.com/ns/sbx",
        "AGENTFLOW_BROWSER_IMAGE": "registry.example.com/ns/browser:0.4.5",
        "AGENTFLOW_ISOLATED_IMAGE": "registry.example.com/ns/runtime:0.4.5",
    }
    base.update(extra)
    return base


@pytest.fixture
def fake_kube(monkeypatch: pytest.MonkeyPatch) -> FakeKube:
    fake = FakeKube()
    monkeypatch.setattr(subprocess, "run", fake)
    for key, value in _env().items():
        monkeypatch.setenv(key, value)
    return fake


_CREATE_ARGV = [
    "create",
    "--name",
    "agentflow-demo",
    "--label",
    "agentflow.sandbox-limits=0/0/0",
    "-e",
    "FOO=bar",
    "-v",
    "/data/workspaces/demo:/workspace",
    "--entrypoint",
    "sh",
    "registry.example.com/ns/runtime:0.4.5",
    "-lc",
    "trap : TERM INT; sleep infinity & wait",
]


def test_version_reports_kubernetes(fake_kube: FakeKube, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("HHCORTEX_KUBE_KUBECTL", "kubectl")
    code = cli.main(["version", "--format", "{{.Server.Version}}"])
    assert code == 0
    assert capsys.readouterr().out.strip() == "kubernetes"
    assert any("get" in call and "pods" in call for call in fake_kube.calls)


def test_version_forbidden_returns_error(fake_kube: FakeKube, capsys: pytest.CaptureFixture[str]) -> None:
    fake_kube.forbid = True
    assert cli.main(["version"]) == 1
    assert "Forbidden" in capsys.readouterr().err


def test_unsupported_command(fake_kube: FakeKube, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["bogus"]) == 2
    assert "unsupported command" in capsys.readouterr().err


def test_create_creates_workspace_pod(fake_kube: FakeKube, capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(_CREATE_ARGV)
    assert code == 0
    assert capsys.readouterr().out.strip() == "agentflow-demo"
    pod = fake_kube.pods["hh-sbx-demo"]
    assert pod["metadata"]["labels"]["hhcortex.dev/role"] == "sandbox"
    assert pod["metadata"]["annotations"]["hhcortex.dev/image"] == "registry.example.com/ns/runtime:0.4.5"
    assert pod["spec"]["containers"][0]["name"] == "workspace"
    assert [c["name"] for c in pod["spec"]["containers"]] == ["workspace", "browser"]


def test_create_is_idempotent_for_same_logical_name(fake_kube: FakeKube, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(_CREATE_ARGV) == 0
    capsys.readouterr()
    assert cli.main(_CREATE_ARGV) == 0
    assert capsys.readouterr().out.strip() == "agentflow-demo"


def test_create_rejects_privileged_without_touching_cluster(fake_kube: FakeKube, capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["create", "--name", "agentflow-x", "--privileged", "-v", "/data/workspaces/x:/workspace", "img"]
    assert cli.main(argv) == 1
    assert "privileged" in capsys.readouterr().err
    assert fake_kube.calls == []


def test_start_waits_until_pod_ready(fake_kube: FakeKube) -> None:
    assert cli.main(_CREATE_ARGV) == 0
    assert cli.main(["start", "agentflow-demo"]) == 0


def test_start_missing_pod_returns_error(fake_kube: FakeKube, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["start", "agentflow-missing"]) == 1
    assert "No such container" in capsys.readouterr().err


def test_inspect_format_reads_annotations(fake_kube: FakeKube, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(_CREATE_ARGV) == 0
    capsys.readouterr()
    assert cli.main(["inspect", "--type", "container", "--format", "{{.Config.Image}}", "agentflow-demo"]) == 0
    assert capsys.readouterr().out.strip() == "registry.example.com/ns/runtime:0.4.5"
    assert cli.main(["inspect", "-f", '{{.State.Running}}|{{.Id}}', "agentflow-demo"]) == 0
    out = capsys.readouterr().out.strip()
    running, cid = out.split("|")
    assert running == "true" and len(cid) == 64


def test_inspect_rejects_foreign_pod(fake_kube: FakeKube, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(_CREATE_ARGV) == 0
    capsys.readouterr()
    pod = fake_kube.pods["hh-sbx-demo"]
    pod["metadata"]["labels"]["hhcortex.dev/managed-by"] = "someone-else"
    assert cli.main(["inspect", "-f", "{{.Id}}", "agentflow-demo"]) == 1
    assert "拒绝操作" in capsys.readouterr().err


def test_ps_lists_managed_pods_with_filter(fake_kube: FakeKube, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(_CREATE_ARGV) == 0
    other = _CREATE_ARGV.copy()
    other[other.index("agentflow-demo")] = "agentflow-other"
    other[other.index("/data/workspaces/demo:/workspace")] = "/data/workspaces/other:/workspace"
    assert cli.main(other) == 0
    capsys.readouterr()
    assert cli.main(["ps", "-aq", "--filter", "name=^/agentflow-demo"]) == 0
    assert capsys.readouterr().out.split() == ["agentflow-demo"]
    assert cli.main(["ps", "-aq"]) == 0
    assert sorted(capsys.readouterr().out.split()) == ["agentflow-demo", "agentflow-other"]


def test_rm_deletes_pod_and_missing_is_success(fake_kube: FakeKube) -> None:
    assert cli.main(_CREATE_ARGV) == 0
    assert cli.main(["rm", "-f", "agentflow-demo"]) == 0
    assert "hh-sbx-demo" not in fake_kube.pods
    assert cli.main(["rm", "-f", "agentflow-demo"]) == 0
    assert cli.main(["rm", "-f", "agentflow-legacy-scripts"]) == 0


def test_rm_browser_only_clears_binding(fake_kube: FakeKube) -> None:
    assert cli.main(_CREATE_ARGV) == 0
    fake_kube.pods["hh-sbx-demo"]["metadata"]["annotations"]["hhcortex.dev/browser-binding"] = "run-1"
    assert cli.main(["rm", "-f", "agentflow-demo-browser"]) == 0
    assert "hh-sbx-demo" in fake_kube.pods
    assert "hhcortex.dev/browser-binding" not in fake_kube.pods["hh-sbx-demo"]["metadata"]["annotations"]


def test_browser_run_binds_annotation(fake_kube: FakeKube, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(_CREATE_ARGV) == 0
    capsys.readouterr()
    browser_argv = [
        "run",
        "-d",
        "--name",
        "agentflow-demo-browser",
        "--label",
        "agentflow.browser.run=run-9",
        "--label",
        "agentflow.browser.owner=agentflow-demo",
        "--network",
        "container:agentflow-demo",
        "-v",
        "/data/workspaces/demo:/workspace",
        "registry.example.com/ns/browser:0.4.5",
    ]
    assert cli.main(browser_argv) == 0
    assert fake_kube.pods["hh-sbx-demo"]["metadata"]["annotations"]["hhcortex.dev/browser-binding"] == "run-9"
    capsys.readouterr()
    assert cli.main(["inspect", "-f", '{{.State.Running}}|{{.Config.Image}}|{{index .Config.Labels "agentflow.browser.run"}}', "agentflow-demo-browser"]) == 0
    assert capsys.readouterr().out.strip() == "true|registry.example.com/ns/browser:0.4.5|run-9"


def test_browser_run_rejects_non_sidecar_network(fake_kube: FakeKube, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(_CREATE_ARGV) == 0
    capsys.readouterr()
    browser_argv = [
        "run",
        "--name",
        "agentflow-demo-browser",
        "--label",
        "agentflow.browser.run=run-9",
        "--network",
        "bridge",
        "-v",
        "/data/workspaces/demo:/workspace",
        "registry.example.com/ns/browser:0.4.5",
    ]
    assert cli.main(browser_argv) == 1
    assert "--network container:" in capsys.readouterr().err


def test_image_inspect_trusted_and_build_repo(fake_kube: FakeKube) -> None:
    assert cli.main(["image", "inspect", "registry.example.com/ns/runtime:0.4.5"]) == 0
    # Build repo image is known only when a succeeded Job record exists.
    assert cli.main(["image", "inspect", "registry.example.com/ns/sbx:ctx"]) == 1
    fake_kube.jobs["hh-bld-ctx"] = {
        "metadata": {
            "name": "hh-bld-ctx",
            "annotations": {"hhcortex.dev/image": "registry.example.com/ns/sbx:ctx"},
        },
        "status": {"succeeded": 1},
    }
    assert cli.main(["image", "inspect", "registry.example.com/ns/sbx:ctx"]) == 0


def test_pull_and_tag_and_info(fake_kube: FakeKube, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["pull", "registry.example.com/ns/runtime:0.4.5"]) == 0
    assert cli.main(["pull", "alpine"]) == 1
    assert cli.main(["tag", "old", "new"]) == 0
    assert cli.main(["info", "--format", "{{json .DriverStatus}}"]) == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == '[["driver-type","kubernetes"]]'


def test_rmi_only_accepts_managed_prefixes(fake_kube: FakeKube) -> None:
    assert cli.main(["rmi", "-f", "registry.example.com/ns/sbx:ctx"]) == 1
    fake_kube.jobs["hh-bld-ctx"] = {"metadata": {"name": "hh-bld-ctx"}, "status": {"succeeded": 1}}
    assert cli.main(["rmi", "-f", "agentflow-img-ctx"]) == 0
    assert "hh-bld-ctx" not in fake_kube.jobs


def test_ps_label_filter_finds_browser_container(fake_kube: FakeKube, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(_CREATE_ARGV) == 0
    capsys.readouterr()
    assert cli.main(["ps", "--filter", "label=agentflow.browser.run=run-9", "--format", "{{.Names}}"]) == 0
    assert capsys.readouterr().out.strip() == ""
    fake_kube.pods["hh-sbx-demo"]["metadata"]["annotations"]["hhcortex.dev/browser-binding"] = "run-9"
    assert cli.main(["ps", "--filter", "label=agentflow.browser.run=run-9", "--format", "{{.Names}}"]) == 0
    assert capsys.readouterr().out.strip() == "/agentflow-demo-browser"


def test_exec_passthrough_returns_kubectl_exit(fake_kube: FakeKube) -> None:
    assert cli.main(_CREATE_ARGV) == 0
    assert cli.main(["exec", "-i", "agentflow-demo", "sh", "-c", "echo hi"]) == 0