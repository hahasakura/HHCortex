"""Workspace Pod template, Docker create argv mapping and inspect restoration."""

from __future__ import annotations

import json
from typing import Any

import pytest

from hhcortex.kubecontainer import client
from hhcortex.kubecontainer import inspect as kinspect
from hhcortex.kubecontainer import pod as kpod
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


def _create_argv(name: str = "agentflow-demo", workspace: str = "/data/workspaces/demo") -> list[str]:
    return [
        "--name",
        name,
        "--label",
        "agentflow.sandbox-limits=0/0/0",
        "--init",
        "--cap-drop=ALL",
        "--security-opt",
        "no-new-privileges",
        "-v",
        workspace + ":/workspace",
        "--mount",
        "type=bind,src=" + workspace + "/.agentflow/runtime/git-tools,dst=/opt/hhcortex/git-tools,readonly",
        "-e",
        "FOO=bar",
        "--entrypoint",
        "sh",
        "registry.example.com/ns/runtime:0.4.5",
        "-lc",
        "trap : TERM INT; sleep infinity & wait",
    ]


def test_parse_docker_create_argv_maps_options() -> None:
    spec = kpod.parse_docker_create_argv(_create_argv())
    assert spec.name == "agentflow-demo"
    assert spec.image == "registry.example.com/ns/runtime:0.4.5"
    assert spec.entrypoint == ["sh"]
    assert spec.command == ["-lc", "trap : TERM INT; sleep infinity & wait"]
    assert spec.labels["agentflow.sandbox-limits"] == "0/0/0"
    assert spec.env["FOO"] == "bar"
    assert spec.init is True
    assert len(spec.mounts) == 2
    assert spec.mounts[0].source == "/data/workspaces/demo"
    assert spec.mounts[0].target == "/workspace"
    assert spec.mounts[1].read_only is True


def test_parse_create_rejects_unknown_option() -> None:
    with pytest.raises(kpod.CreateSpecError, match="unsupported docker option"):
        kpod.parse_docker_create_argv(["--unknown-flag", "x", "img"])


def test_parse_create_env_without_value_reads_process_env() -> None:
    spec = kpod.parse_docker_create_argv(["-e", "SECRET_KEY", "--name", "agentflow-x", "img"], environ={"SECRET_KEY": "v"})
    assert spec.env["SECRET_KEY"] == "v"


def test_validate_rejects_privileged_and_limits() -> None:
    s = _settings()
    with pytest.raises(kpod.CreateSpecError, match="privileged"):
        kpod.validate_create_spec(kpod.parse_docker_create_argv(["--name", "agentflow-x", "--privileged", "img"]), s)
    with pytest.raises(kpod.CreateSpecError, match="CPU/内存/存储"):
        kpod.validate_create_spec(
            kpod.parse_docker_create_argv(["--name", "agentflow-x", "--cpus", "1", "img"]), s
        )
    with pytest.raises(kpod.CreateSpecError, match="readOnlyRootFS"):
        kpod.validate_create_spec(
            kpod.parse_docker_create_argv(["--name", "agentflow-x", "--read-only", "img"]), s
        )
    with pytest.raises(kpod.CreateSpecError, match="networkDisabled"):
        kpod.validate_create_spec(
            kpod.parse_docker_create_argv(["--name", "agentflow-x", "--network", "none", "img"]), s
        )


def test_mount_source_must_stay_under_data_root() -> None:
    s = _settings()
    with pytest.raises(kpod.CreateSpecError, match="数据根目录本身"):
        kpod.validate_create_spec(
            kpod.parse_docker_create_argv(["--name", "agentflow-x", "-v", "/data:/workspace", "img"]), s
        )
    with pytest.raises(kpod.CreateSpecError, match="不在数据根"):
        kpod.validate_create_spec(
            kpod.parse_docker_create_argv(["--name", "agentflow-x", "-v", "/etc:/workspace", "img"]), s
        )
    with pytest.raises(kpod.CreateSpecError, match="不能包含"):
        kpod.validate_create_spec(
            kpod.parse_docker_create_argv(["--name", "agentflow-x", "-v", "/data/../etc:/workspace", "img"]), s
        )
    with pytest.raises(kpod.CreateSpecError, match="重复的挂载目标"):
        kpod.validate_create_spec(
            kpod.parse_docker_create_argv(
                ["--name", "agentflow-x", "-v", "/data/a:/workspace", "-v", "/data/b:/workspace", "img"]
            ),
            s,
        )


def test_build_pod_spec_layout() -> None:
    s = _settings()
    spec = kpod.parse_docker_create_argv(_create_argv())
    pod = kpod.build_pod_spec(spec, s)
    assert pod["kind"] == "Pod"
    meta = pod["metadata"]
    assert meta["name"] == "hh-sbx-demo"
    assert meta["namespace"] == "hhcortex"
    assert meta["labels"] == {
        "hhcortex.dev/managed-by": "hhcortex-runtime",
        "hhcortex.dev/role": "sandbox",
        "hhcortex.dev/logical-name": "agentflow-demo",
    }
    ann = meta["annotations"]
    assert ann["hhcortex.dev/logical-name"] == "agentflow-demo"
    assert ann["hhcortex.dev/image"] == "registry.example.com/ns/runtime:0.4.5"
    mounts = json.loads(ann["hhcortex.dev/mounts"])
    assert mounts[0] == {"source": "/data/workspaces/demo", "target": "/workspace", "readOnly": False}
    assert json.loads(ann["hhcortex.dev/labels"])["agentflow.sandbox-limits"] == "0/0/0"
    assert json.loads(ann["hhcortex.dev/env"])["FOO"] == "bar"

    p = pod["spec"]
    assert p["restartPolicy"] == "Never"
    assert p["automountServiceAccountToken"] is False
    assert p["enableServiceLinks"] is False
    assert p["terminationGracePeriodSeconds"] == 15
    assert p["nodeSelector"] == {"kubernetes.io/hostname": "k8s-node02"}
    assert p["imagePullSecrets"] == [{"name": "hhcortex-registry"}]
    assert [c["name"] for c in p["containers"]] == ["workspace"]

    workspace = p["containers"][0]
    assert workspace["image"] == "registry.example.com/ns/runtime:0.4.5"
    assert workspace["workingDir"] == "/workspace"
    assert workspace["command"][0] == "sh"
    assert {"name": "HOME", "value": "/workspace"} in workspace["env"]
    assert {"name": "FOO", "value": "bar"} in workspace["env"]
    assert workspace["securityContext"] == {
        "runAsUser": 0,
        "runAsGroup": 0,
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert workspace["resources"] == {
        "requests": {"cpu": "250m", "memory": "256Mi"},
        "limits": {"cpu": "2", "memory": "4Gi"},
    }
    mounts_by_path = {m["mountPath"]: m for m in workspace["volumeMounts"]}
    assert mounts_by_path["/workspace"]["subPath"] == "workspaces/demo"
    assert mounts_by_path["/workspace"]["readOnly"] is False
    assert mounts_by_path["/opt/hhcortex/git-tools"]["subPath"] == "workspaces/demo/.agentflow/runtime/git-tools"
    assert mounts_by_path["/opt/hhcortex/git-tools"]["readOnly"] is True
    assert mounts_by_path["/tmp"]["name"] == "tmp"
    volume_names = {v["name"]: v for v in p["volumes"]}
    assert volume_names["tmp"] == {"name": "tmp", "emptyDir": {"sizeLimit": "1Gi"}}
    pvc_volumes = [v for v in p["volumes"] if "persistentVolumeClaim" in v]
    assert pvc_volumes and all(v["persistentVolumeClaim"]["claimName"] == "hhcortex-data" for v in pvc_volumes)


def test_build_pod_spec_with_browser_sidecar() -> None:
    s = _settings(
        AGENTFLOW_BROWSER_IMAGE="registry.example.com/ns/browser:0.4.5",
        HHCORTEX_KUBE_BROWSER_CPU_LIMIT="1",
    )
    pod = kpod.build_pod_spec(kpod.parse_docker_create_argv(_create_argv()), s)
    containers = pod["spec"]["containers"]
    assert [c["name"] for c in containers] == ["workspace", "browser"]
    browser = containers[1]
    assert browser["image"] == "registry.example.com/ns/browser:0.4.5"
    assert {"name": "AGENTFLOW_BROWSER_OUTPUT", "value": "/workspace/.agentflow/browser"} in browser["env"]
    assert browser["resources"] == {
        "requests": {"cpu": "100m", "memory": "256Mi"},
        "limits": {"cpu": "1", "memory": "2Gi"},
    }
    volume_names = {v["name"]: v for v in pod["spec"]["volumes"]}
    assert volume_names["dshm"] == {"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": "512Mi"}}
    workspace_mount = next(m for m in browser["volumeMounts"] if m["mountPath"] == "/workspace")
    assert workspace_mount["subPath"] == "workspaces/demo"
    assert workspace_mount["name"] in volume_names
    assert volume_names[workspace_mount["name"]]["persistentVolumeClaim"]["claimName"] == "hhcortex-data"


def test_build_pod_spec_browser_disabled_by_switch() -> None:
    s = _settings(AGENTFLOW_BROWSER_IMAGE="registry.example.com/ns/browser:0.4.5", AGENTFLOW_BROWSER="off")
    pod = kpod.build_pod_spec(kpod.parse_docker_create_argv(_create_argv()), s)
    assert [c["name"] for c in pod["spec"]["containers"]] == ["workspace"]


def _running_pod(pod: dict[str, Any]) -> dict[str, Any]:
    pod = json.loads(json.dumps(pod))
    pod["metadata"]["uid"] = "pod-uid-1"
    pod["status"] = {
        "phase": "Running",
        "containerStatuses": [
            {"name": "workspace", "ready": True, "state": {"running": {"startedAt": "2026-12-29T00:00:00Z"}}}
        ],
    }
    return pod


def test_verify_owned_pod_and_inspect_roundtrip() -> None:
    s = _settings()
    pod = _running_pod(kpod.build_pod_spec(kpod.parse_docker_create_argv(_create_argv()), s))
    record = client.verify_owned_pod(pod, "agentflow-demo")
    assert record["logical_name"] == "agentflow-demo"
    assert record["image"] == "registry.example.com/ns/runtime:0.4.5"
    assert len(record["mounts"]) == 2

    data = kinspect.docker_inspect_data(pod, record)
    assert len(data["Id"]) == 64
    assert data["Name"] == "/agentflow-demo"
    assert data["State"]["Running"] is True
    assert data["Config"]["Image"] == "registry.example.com/ns/runtime:0.4.5"
    assert data["Config"]["Labels"]["agentflow.sandbox-limits"] == "0/0/0"
    assert data["HostConfig"]["Privileged"] is False
    assert data["Mounts"][0]["Source"] == "/data/workspaces/demo"
    assert data["Mounts"][0]["Destination"] == "/workspace"


def test_verify_owned_pod_rejects_mismatches() -> None:
    s = _settings()
    pod = _running_pod(kpod.build_pod_spec(kpod.parse_docker_create_argv(_create_argv()), s))
    tampered = json.loads(json.dumps(pod))
    tampered["metadata"]["labels"]["hhcortex.dev/managed-by"] = "someone-else"
    with pytest.raises(client.OwnershipError):
        client.verify_owned_pod(tampered, "agentflow-demo")
    tampered = json.loads(json.dumps(pod))
    tampered["metadata"]["labels"]["hhcortex.dev/role"] = "build"
    with pytest.raises(client.OwnershipError):
        client.verify_owned_pod(tampered, "agentflow-demo")
    with pytest.raises(client.OwnershipError):
        client.verify_owned_pod(pod, "agentflow-other")


def test_browser_inspect_data_reflects_binding() -> None:
    s = _settings(AGENTFLOW_BROWSER_IMAGE="registry.example.com/ns/browser:0.4.5")
    pod = _running_pod(kpod.build_pod_spec(kpod.parse_docker_create_argv(_create_argv()), s))
    record = client.verify_owned_pod(pod, "agentflow-demo")
    assert kinspect.browser_binding(pod) == ""
    data = kinspect.browser_inspect_data(pod, record, "registry.example.com/ns/browser:0.4.5")
    assert data["State"]["Running"] is False
    pod["metadata"]["annotations"]["hhcortex.dev/browser-binding"] = "run-7"
    data = kinspect.browser_inspect_data(pod, record, "registry.example.com/ns/browser:0.4.5")
    assert data["State"]["Running"] is True
    assert data["Config"]["Image"] == "registry.example.com/ns/browser:0.4.5"
    assert data["Config"]["Labels"]["agentflow.browser.run"] == "run-7"
    assert data["Config"]["Labels"]["agentflow.browser.owner"] == "agentflow-demo"