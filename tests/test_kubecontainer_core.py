"""kubecontainer settings, naming and Go-template subset tests."""

from __future__ import annotations

import json
from typing import Any

import pytest

from hhcortex.kubecontainer import gotmpl, names
from hhcortex.kubecontainer import settings as ksettings


def _settings(**env: str) -> ksettings.KubeSettings:
    base = {
        "HHCORTEX_KUBE_NAMESPACE": "hhcortex",
        "HHCORTEX_KUBE_DATA_ROOT": "/data",
        "HHCORTEX_KUBE_BUILD_REPOSITORY": "registry.example.com/ns/sbx",
    }
    base.update(env)
    return ksettings.load_settings(base)


def test_settings_defaults_and_validate() -> None:
    s = _settings()
    s.validate()
    assert s.namespace == "hhcortex"
    assert s.data_pvc == "hhcortex-data"
    assert s.data_root == "/data"
    assert s.kubectl == "kubectl"
    assert s.wait_ready_timeout == 180.0
    assert s.rm_timeout == 45.0
    assert s.poll_interval == 2.0
    assert s.build_deadline == 2400
    assert s.image_pull_secrets == ("hhcortex-registry",)
    assert s.registry_secret == "hhcortex-registry-push"


def test_settings_require_namespace_and_absolute_root() -> None:
    with pytest.raises(ksettings.KubeSettingsError):
        ksettings.load_settings({"HHCORTEX_KUBE_NAMESPACE": "", "HHCORTEX_KUBE_DATA_ROOT": "/data"}).validate()
    bad = _settings(HHCORTEX_KUBE_DATA_ROOT="data")
    with pytest.raises(ksettings.KubeSettingsError):
        bad.validate()


def test_settings_durations_and_overrides() -> None:
    assert ksettings.parse_duration_seconds("180s", 0) == 180.0
    assert ksettings.parse_duration_seconds("5m", 0) == 300.0
    assert ksettings.parse_duration_seconds("", 7.0) == 7.0
    with pytest.raises(ksettings.KubeSettingsError):
        ksettings.parse_duration_seconds("abc", 1.0)
    s = _settings(
        HHCORTEX_KUBE_WAIT_READY_TIMEOUT="30s",
        HHCORTEX_KUBE_RM_TIMEOUT="10",
        HHCORTEX_KUBE_CPU_REQUEST="500m",
        HHCORTEX_KUBE_CPU_LIMIT="1",
        HHCORTEX_KUBE_IMAGE_PULL_SECRETS="a,b",
        AGENTFLOW_KUBE_DISABLE_CUSTOM_BUILD="true",
    )
    assert s.wait_ready_timeout == 30.0
    assert s.rm_timeout == 10.0
    assert s.cpu_request == "500m"
    assert s.cpu_limit == "1"
    assert s.image_pull_secrets == ("a", "b")
    assert s.disable_custom_build is True


def test_settings_trusted_prefixes_and_browser_switch() -> None:
    s = _settings(
        AGENTFLOW_ISOLATED_IMAGE="registry.example.com/ns/runtime:0.4.5",
        AGENTFLOW_BROWSER_IMAGE="registry.example.com/ns/browser:0.4.5",
    )
    assert s.is_trusted_image("registry.example.com/ns/runtime:0.4.5") is True
    assert s.is_trusted_image("registry.example.com/ns/browser:0.4.5") is True
    assert s.is_trusted_image("registry.example.com/ns/sbx:abc") is False
    assert s.is_trusted_image("docker.io/library/alpine:3") is False
    extra = _settings(HHCORTEX_KUBE_TRUSTED_IMAGE_PREFIXES="mirror.example.com/base/")
    assert extra.is_trusted_image("mirror.example.com/base/x:1") is True
    assert s.browser_enabled is True
    off = _settings(
        AGENTFLOW_BROWSER_IMAGE="registry.example.com/ns/browser:0.4.5",
        AGENTFLOW_BROWSER="off",
    )
    assert off.browser_enabled is False


def test_names_are_stable_dns_labels() -> None:
    assert names.logical_name("abc123") == "agentflow-abc123"
    assert names.logical_stem("agentflow-abc123") == "abc123"
    assert names.pod_name("agentflow-abc123") == "hh-sbx-abc123"
    assert names.pod_name("hh-sbx-abc123") == "hh-sbx-abc123"
    assert names.job_name("ctx_123") == "hh-bld-ctx123"
    assert names.browser_base_name("agentflow-x-browser") == "agentflow-x"
    assert names.is_browser_name("agentflow-x-browser") is True
    assert names.is_browser_name("agentflow-x") is False
    long_id = "A" * 100
    assert len(names.pod_name(names.logical_name(long_id))) <= 63
    assert names.safe_id("UPPER_case-1") == "uppercase-1"
    assert names.safe_id("---") == "---"


def _inspect_payload() -> dict[str, Any]:
    return {
        "Id": "a" * 64,
        "Name": "agentflow-demo",
        "Image": "sha256:" + "b" * 64,
        "State": {"Running": True, "Status": "running", "StartedAt": "2026-12-29T00:00:00Z"},
        "Config": {
            "Image": "registry.example.com/ns/sbx:ctx",
            "User": "",
            "Labels": {"agentflow.sandbox-limits": "0/0/0", "hhcortex.dev/x": "1"},
            "Entrypoint": None,
        },
        "HostConfig": {
            "Privileged": False,
            "CgroupnsMode": "",
            "NanoCpus": 0,
            "Memory": 0,
            "PidsLimit": 0,
            "StorageOpt": {},
        },
        "Mounts": [
            {"Type": "bind", "Source": "/data/workspaces/demo", "Destination": "/workspace", "RW": True},
        ],
        "NetworkSettings": {"Networks": {}},
    }


def test_gotmpl_field_and_json() -> None:
    data = _inspect_payload()
    assert gotmpl.render("{{.Config.Image}}", data) == "registry.example.com/ns/sbx:ctx"
    assert gotmpl.render("{{json .Mounts}}", data) == json.dumps(data["Mounts"], separators=(",", ":"))
    assert gotmpl.render('{{index .Config.Labels "agentflow.sandbox-limits"}}', data) == "0/0/0"
    assert gotmpl.render('{{index .Config.Labels "missing"}}', data) == ""
    assert gotmpl.render("{{.Config.User}}", data) == ""
    assert gotmpl.render("{{.HostConfig.NanoCpus}}", data) == "0"


def test_gotmpl_renders_session_inspect_template() -> None:
    data = _inspect_payload()
    template = (
        '{"mounts":{{json .Mounts}},"imageID":{{json .Image}},"user":{{json .Config.User}},'
        '"privileged":{{.HostConfig.Privileged}},"cgroupnsMode":{{json .HostConfig.CgroupnsMode}},'
        '"limitsLabel":{{json (index .Config.Labels "agentflow.sandbox-limits")}},'
        '"limits":{"NanoCpus":{{.HostConfig.NanoCpus}},"Memory":{{.HostConfig.Memory}},'
        '"PidsLimit":{{json .HostConfig.PidsLimit}},"StorageOpt":{{json (index .HostConfig "StorageOpt")}}}}'
    )
    parsed = json.loads(gotmpl.render(template, data))
    assert parsed["imageID"] == data["Image"]
    assert parsed["privileged"] is False
    assert parsed["cgroupnsMode"] == ""
    assert parsed["limitsLabel"] == "0/0/0"
    assert parsed["limits"] == {"NanoCpus": 0, "Memory": 0, "PidsLimit": 0, "StorageOpt": {}}
    assert parsed["mounts"][0]["Destination"] == "/workspace"


def test_gotmpl_range_if_and_println() -> None:
    data = _inspect_payload()
    mounts_fmt = '{{.Name}}\t{{range .Mounts}}{{if eq .Destination "/workspace"}}{{.Source}}{{end}}{{end}}'
    assert gotmpl.render(mounts_fmt, data) == "agentflow-demo\t/data/workspaces/demo"
    println_fmt = "{{range .Mounts}}{{println .Source}}{{end}}"
    assert gotmpl.render(println_fmt, data) == "/data/workspaces/demo\n"


def test_gotmpl_browser_and_terminal_formats() -> None:
    data = _inspect_payload()
    browser_fmt = '{{.State.Running}}|{{.Config.Image}}|{{index .Config.Labels "agentflow.browser.run"}}'
    data["Config"]["Labels"]["agentflow.browser.run"] = "run-1"
    assert gotmpl.render(browser_fmt, data) == "true|registry.example.com/ns/sbx:ctx|run-1"
    identity_fmt = "{{.State.Running}}|{{.Id}}|{{.State.StartedAt}}"
    assert gotmpl.render(identity_fmt, data) == f"true|{'a' * 64}|2026-12-29T00:00:00Z"
    assert gotmpl.render("{{json .DriverStatus}}", {"DriverStatus": [["driver-type", "kubernetes"]]}) == (
        '[["driver-type","kubernetes"]]'
    )


def test_gotmpl_rejects_unknown_expression() -> None:
    with pytest.raises(gotmpl.TemplateError):
        gotmpl.render("{{unknown .Config}}", {})
