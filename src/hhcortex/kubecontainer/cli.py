"""``agentflow-kubernetes`` executable: Docker CLI subset backed by kubectl."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import Any

from . import build as build_mod
from . import exec as exec_mod
from . import gotmpl
from . import inspect as inspect_mod
from .client import (
    KIND_ALREADY_EXISTS,
    KIND_NOT_FOUND,
    KubectlError,
    OwnershipError,
    create_pod,
    delete_pod,
    get_pod,
    list_pods,
    patch_pod_annotations,
    run_kubectl,
    verify_owned_pod,
    wait_pod_ready,
)
from .names import (
    ANNOT_BROWSER_BINDING,
    BUILT_IMAGE_PREFIX,
    LABEL_MANAGED_BY,
    LABEL_ROLE,
    LEGACY_SCRIPT_SUFFIX,
    MANAGED_BY_VALUE,
    ROLE_BUILD,
    ROLE_SANDBOX,
    TEMP_IMAGE_PREFIX,
    browser_base_name,
    image_id_from_job,
    is_browser_name,
    job_name,
    pod_name,
)
from .pod import (
    CreateSpecError,
    build_pod_spec,
    parse_docker_create_argv,
)
from .settings import KubeSettings, KubeSettingsError, load_settings


def _err(message: str) -> None:
    print(message, file=sys.stderr)


def _load_settings() -> KubeSettings:
    settings = load_settings()
    settings.validate()
    return settings


def _image_inspect_data(image: str) -> dict[str, Any]:
    return {
        "Id": inspect_mod.image_id(image),
        "RepoTags": [image],
        "Config": {"User": ""},
    }


def _print_not_found(name: str) -> None:
    _err(f"Error response from daemon: No such container: {name}")


def _cmd_version(settings: KubeSettings, args: list[str]) -> int:
    selector = f"{LABEL_MANAGED_BY}={MANAGED_BY_VALUE},{LABEL_ROLE}={ROLE_SANDBOX}"
    try:
        run_kubectl(
            settings,
            ["-n", settings.namespace, "get", "pods", "-l", selector, "-o", "name"],
            timeout=10.0,
        )
    except KubectlError as exc:
        _err(f"agentflow-kubernetes: {exc}")
        return 1
    print("kubernetes")
    return 0


def _owned_record(settings: KubeSettings, logical: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Fetch a Pod by logical name and verify ownership.

    Returns ``(pod, record)``; prints the error and returns ``(None, None)`` on failure.
    """
    pod_obj = get_pod(settings, pod_name(logical))
    if pod_obj is None:
        return None, None
    try:
        return pod_obj, verify_owned_pod(pod_obj, logical)
    except OwnershipError as exc:
        _err(f"agentflow-kubernetes: 拒绝操作 {logical}: {exc}")
        return None, None


def _cmd_create(settings: KubeSettings, args: list[str]) -> int:
    try:
        spec = parse_docker_create_argv(args)
        pod = build_pod_spec(spec, settings)
    except CreateSpecError as exc:
        _err(f"agentflow-kubernetes: {exc}")
        return 1
    name = spec.name
    try:
        create_pod(settings, pod)
    except KubectlError as exc:
        if exc.kind == KIND_ALREADY_EXISTS:
            existing = get_pod(settings, pod_name(name))
            if existing is not None:
                try:
                    verify_owned_pod(existing, name)
                except OwnershipError as ownership_exc:
                    _err(f"agentflow-kubernetes: 同名资源归属校验失败: {ownership_exc}")
                    return 1
            print(name)
            return 0
        _err(f"agentflow-kubernetes: {exc}")
        return 1
    print(name)
    return 0


def _cmd_start(settings: KubeSettings, args: list[str]) -> int:
    if not args:
        _err("agentflow-kubernetes: start requires a container name")
        return 2
    name = args[0].strip().lstrip("/")
    pod_obj, _record = _owned_record(settings, name)
    if pod_obj is None:
        if get_pod(settings, pod_name(name)) is None:
            _print_not_found(name)
        return 1
    try:
        wait_pod_ready(settings, pod_name(name))
    except KubectlError as exc:
        _err(f"agentflow-kubernetes: {exc}")
        return 1
    print(name)
    return 0


def _run_browser_binding(settings: KubeSettings, spec: Any) -> int:
    base = browser_base_name(spec.name)
    if not settings.browser_enabled or not settings.browser_image:
        _err("agentflow-kubernetes: 未配置 AGENTFLOW_BROWSER_IMAGE，无法启动浏览器 sidecar")
        return 1
    if spec.image != settings.browser_image:
        _err(
            "agentflow-kubernetes: 浏览器镜像与 AGENTFLOW_BROWSER_IMAGE 不一致: "
            f"{spec.image!r} != {settings.browser_image!r}"
        )
        return 1
    network = spec.network or ""
    if not network.startswith("container:") or network[len("container:"):].strip() != base:
        _err("agentflow-kubernetes: 浏览器容器只允许 --network container:<base>")
        return 1
    pod_obj, record = _owned_record(settings, base)
    if pod_obj is None:
        _print_not_found(spec.name)
        return 1
    containers = ((pod_obj.get("spec") or {}).get("containers") or [])
    if not any(c.get("name") == "browser" for c in containers):
        _err(
            "agentflow-kubernetes: 工作区 Pod 未启用浏览器 sidecar（需配置 AGENTFLOW_BROWSER_IMAGE 并重建 Pod）"
        )
        return 1
    run_id = str(spec.labels.get(inspect_mod.BROWSER_RUN_LABEL, "") or "")
    if run_id == "":
        _err("agentflow-kubernetes: 浏览器容器缺少运行标识标签")
        return 1
    try:
        patch_pod_annotations(settings, pod_name(base), {ANNOT_BROWSER_BINDING: run_id})
    except KubectlError as exc:
        _err(f"agentflow-kubernetes: 绑定浏览器失败: {exc}")
        return 1
    print(inspect_mod.container_id(spec.name))
    return 0


def _cmd_run(settings: KubeSettings, args: list[str]) -> int:
    try:
        spec = parse_docker_create_argv(args)
    except CreateSpecError as exc:
        _err(f"agentflow-kubernetes: {exc}")
        return 1
    if spec.name == "":
        _err("agentflow-kubernetes: run requires --name")
        return 1
    if is_browser_name(spec.name):
        return _run_browser_binding(settings, spec)
    try:
        pod = build_pod_spec(spec, settings)
    except CreateSpecError as exc:
        _err(f"agentflow-kubernetes: {exc}")
        return 1
    try:
        create_pod(settings, pod)
    except KubectlError as exc:
        if exc.kind != KIND_ALREADY_EXISTS:
            _err(f"agentflow-kubernetes: {exc}")
            return 1
        existing = get_pod(settings, pod_name(spec.name))
        if existing is None:
            _err(f"agentflow-kubernetes: 并发创建冲突: {exc}")
            return 1
        try:
            verify_owned_pod(existing, spec.name)
        except OwnershipError as ownership_exc:
            _err(f"agentflow-kubernetes: 同名资源归属校验失败: {ownership_exc}")
            return 1
    try:
        wait_pod_ready(settings, pod_name(spec.name))
    except KubectlError as exc:
        _err(f"agentflow-kubernetes: {exc}")
        return 1
    print(inspect_mod.container_id(spec.name))
    return 0


def _parse_inspect_args(args: list[str]) -> tuple[str, list[str]]:
    fmt = ""
    names: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token in ("--type",):
            index += 2
            continue
        if token.startswith("--type="):
            index += 1
            continue
        if token in ("-f", "--format"):
            index += 1
            if index >= len(args):
                raise CreateSpecError("inspect --format requires a value")
            fmt = args[index]
        elif token.startswith("--format="):
            fmt = token.split("=", 1)[1]
        elif token.startswith("-"):
            raise CreateSpecError(f"unsupported inspect option: {token}")
        else:
            names.append(token)
        index += 1
    if not names:
        raise CreateSpecError("inspect requires a container name")
    return fmt, names


def _cmd_inspect(settings: KubeSettings, args: list[str]) -> int:
    try:
        fmt, names = _parse_inspect_args(args)
    except CreateSpecError as exc:
        _err(f"agentflow-kubernetes: {exc}")
        return 2
    exit_code = 0
    for name in names:
        clean = name.strip().lstrip("/")
        data: dict[str, Any] | None = None
        if is_browser_name(clean):
            base = browser_base_name(clean)
            pod_obj = get_pod(settings, pod_name(base))
            if pod_obj is not None:
                try:
                    record = verify_owned_pod(pod_obj, base)
                except OwnershipError as exc:
                    _err(f"agentflow-kubernetes: 拒绝操作 {name}: {exc}")
                    return 1
                if inspect_mod.browser_binding(pod_obj):
                    data = inspect_mod.browser_inspect_data(pod_obj, record, settings.browser_image)
        else:
            pod_obj, record = _owned_record(settings, clean)
            if pod_obj is None:
                if get_pod(settings, pod_name(clean)) is None:
                    _print_not_found(name)
                    exit_code = 1
                    continue
                return 1
            data = inspect_mod.docker_inspect_data(pod_obj, record)
        if data is None:
            _print_not_found(name)
            exit_code = 1
            continue
        try:
            if fmt:
                print(gotmpl.render(fmt, data))
            else:
                print(json.dumps([data], ensure_ascii=False, separators=(",", ":")))
        except gotmpl.TemplateError as exc:
            _err(f"agentflow-kubernetes: {exc}")
            return 2
    return exit_code


def _cmd_ps(settings: KubeSettings, args: list[str]) -> int:
    quiet = False
    name_filter = ""
    label_filters: dict[str, str] = {}
    fmt = ""
    index = 0
    while index < len(args):
        token = args[index]
        if token in ("-a", "--all", "--no-trunc"):
            index += 1
            continue
        if token in ("-q", "--quiet", "-aq", "-qa", "-aqt"):
            quiet = True
            index += 1
            continue
        if token in ("--filter", "-f"):
            index += 1
            if index >= len(args):
                _err("agentflow-kubernetes: ps --filter requires a value")
                return 2
            value = args[index]
            if value.startswith("name="):
                name_filter = value[len("name="):]
            elif value.startswith("label="):
                key, _sep, label_value = value[len("label="):].partition("=")
                label_filters[key] = label_value
            index += 1
            continue
        if token.startswith("--filter="):
            value = token.split("=", 1)[1]
            if value.startswith("name="):
                name_filter = value[len("name="):]
            elif value.startswith("label="):
                key, _sep, label_value = value[len("label="):].partition("=")
                label_filters[key] = label_value
            index += 1
            continue
        if token == "--format":
            index += 1
            if index < len(args):
                fmt = args[index]
            index += 1
            continue
        index += 1
    try:
        pods = list_pods(settings, role=ROLE_SANDBOX)
    except KubectlError as exc:
        _err(f"agentflow-kubernetes: {exc}")
        return 1
    pattern = None
    if name_filter:
        try:
            pattern = re.compile(name_filter.lstrip("^").rstrip("$"))
        except re.error as exc:
            _err(f"agentflow-kubernetes: invalid name filter {name_filter!r}: {exc}")
            return 2
    for pod in pods:
        meta = pod.get("metadata", {}) or {}
        annotations = meta.get("annotations") or {}
        logical = str(annotations.get("hhcortex.dev/logical-name") or "").strip()
        if logical == "":
            continue
        display = logical
        if label_filters:
            # Browser containers are represented by the binding annotation on
            # the base workspace Pod (agentflow.browser.run / .owner labels).
            binding = str(annotations.get(ANNOT_BROWSER_BINDING) or "")
            matched = True
            for key, value in label_filters.items():
                if key == inspect_mod.BROWSER_RUN_LABEL:
                    if binding == "" or binding != value:
                        matched = False
                elif key == inspect_mod.BROWSER_OWNER_LABEL:
                    if logical != value:
                        matched = False
                else:
                    matched = False
            if not matched:
                continue
            display = logical + "-browser"
        if pattern is not None and pattern.search("/" + display) is None and pattern.search("/" + logical) is None:
            continue
        if "{{.Names}}" in fmt:
            print("/" + display)
        elif quiet or fmt == "":
            print(display)
        elif "{{.Id}}" in fmt:
            print(inspect_mod.container_id(display))
        else:
            print(display)
    return 0


def _cmd_logs(settings: KubeSettings, args: list[str]) -> int:
    tail = 20
    name = ""
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--tail":
            index += 1
            if index < len(args):
                try:
                    tail = int(args[index])
                except ValueError:
                    tail = 20
            index += 1
            continue
        if token.startswith("--tail="):
            try:
                tail = int(token.split("=", 1)[1])
            except ValueError:
                tail = 20
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        name = token
        index += 1
    if not name:
        _err("agentflow-kubernetes: logs requires a container name")
        return 2
    clean = name.strip().lstrip("/")
    container = "workspace"
    if is_browser_name(clean):
        base = browser_base_name(clean)
        container = "browser"
        expected = base
    else:
        expected = clean
    pod_obj = get_pod(settings, pod_name(expected))
    if pod_obj is None:
        _print_not_found(name)
        return 1
    try:
        verify_owned_pod(pod_obj, expected)
    except OwnershipError as exc:
        _err(f"agentflow-kubernetes: 拒绝操作 {name}: {exc}")
        return 1
    env = dict(settings_env(settings))
    proc = subprocess.run(
        [
            settings.kubectl,
            "-n",
            settings.namespace,
            "logs",
            pod_name(expected),
            "-c",
            container,
            f"--tail={tail}",
        ],
        check=False,
        env=env,
    )
    return int(proc.returncode or 0)


def settings_env(settings: KubeSettings) -> dict[str, str]:
    env = dict(os.environ)
    if settings.kubeconfig:
        env["KUBECONFIG"] = settings.kubeconfig
    return env


def _cmd_rm(settings: KubeSettings, args: list[str]) -> int:
    names = [a for a in args if not a.startswith("-")]
    if not names:
        _err("agentflow-kubernetes: rm requires a container name")
        return 2
    for name in names:
        clean = name.strip().lstrip("/")
        if clean.endswith(LEGACY_SCRIPT_SUFFIX):
            continue
        if is_browser_name(clean):
            base = browser_base_name(clean)
            pod_obj = get_pod(settings, pod_name(base))
            if pod_obj is None:
                continue
            try:
                verify_owned_pod(pod_obj, base)
                patch_pod_annotations(settings, pod_name(base), {ANNOT_BROWSER_BINDING: None})
            except OwnershipError as exc:
                _err(f"agentflow-kubernetes: 拒绝删除 {name}: {exc}")
                return 1
            except KubectlError as exc:
                if exc.kind != KIND_NOT_FOUND:
                    _err(f"agentflow-kubernetes: {exc}")
                    return 1
            continue
        pod_obj, _record = _owned_record(settings, clean)
        if pod_obj is None:
            if get_pod(settings, pod_name(clean)) is None:
                # Missing container is success for rm -f.
                continue
            return 1
        try:
            delete_pod(settings, pod_name(clean), timeout=settings.rm_timeout)
        except KubectlError as exc:
            if exc.kind == KIND_NOT_FOUND:
                continue
            _err(f"agentflow-kubernetes: {exc}")
            return 1
        print(clean)
    return 0


def _cmd_image(settings: KubeSettings, args: list[str]) -> int:
    if not args:
        _err("agentflow-kubernetes: image requires a subcommand")
        return 2
    sub = args[0]
    rest = args[1:]
    if sub in ("rm", "remove"):
        return _cmd_rmi(settings, rest)
    if sub != "inspect":
        _err(f"agentflow-kubernetes: unsupported image subcommand: {sub}")
        return 2
    fmt = ""
    images: list[str] = []
    index = 0
    while index < len(rest):
        token = rest[index]
        if token in ("-f", "--format"):
            index += 1
            if index < len(rest):
                fmt = rest[index]
            index += 1
            continue
        if token.startswith("--format="):
            fmt = token.split("=", 1)[1]
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        images.append(token)
        index += 1
    exit_code = 0
    for image in images:
        exists = False
        if settings.is_trusted_image(image):
            exists = True
        elif settings.build_repository and image.startswith(settings.build_repository + ":"):
            exists = build_mod.build_record_succeeded(settings, image)
        if not exists:
            _err(f"Error response from daemon: No such image: {image}")
            exit_code = 1
            continue
        data = _image_inspect_data(image)
        if fmt:
            try:
                print(gotmpl.render(fmt, data))
            except gotmpl.TemplateError as exc:
                _err(f"agentflow-kubernetes: {exc}")
                return 2
        else:
            print(json.dumps([data], ensure_ascii=False, separators=(",", ":")))
    return exit_code


def _cmd_pull(settings: KubeSettings, args: list[str]) -> int:
    image = ""
    for token in reversed(args):
        if not token.startswith("-"):
            image = token
            break
    if image == "":
        _err("agentflow-kubernetes: pull requires an image")
        return 2
    first = image.split("/", 1)[0]
    if "/" not in image or not ("." in first or ":" in first or first == "localhost"):
        _err(f"agentflow-kubernetes: pull requires a repository path: {image!r}")
        return 1
    print(f"Image {image} pull delegated to kubelet")
    return 0


def _cmd_images(settings: KubeSettings, args: list[str]) -> int:
    try:
        jobs = _list_jobs(settings)
    except KubectlError as exc:
        _err(f"agentflow-kubernetes: {exc}")
        return 1
    for job in jobs:
        annotations = ((job.get("metadata", {}) or {}).get("annotations") or {})
        image = str(annotations.get("hhcortex.dev/image") or "").strip()
        if image:
            print(f"{image}\t{image_id_from_job(job.get('metadata', {}).get('name', ''))}")
    return 0


def _list_jobs(settings: KubeSettings) -> list[dict[str, Any]]:
    selector = f"{LABEL_MANAGED_BY}={MANAGED_BY_VALUE},{LABEL_ROLE}={ROLE_BUILD}"
    proc = run_kubectl(
        settings,
        ["-n", settings.namespace, "get", "jobs", "-l", selector, "-o", "json"],
        timeout=15.0,
        check=False,
    )
    if proc.returncode != 0:
        text = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
        kind = "not_found" if "not found" in text.lower() else "other"
        if kind == "not_found":
            return []
        raise KubectlError(kind, text or "list jobs failed")
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return []
    return [item for item in (data.get("items", []) if isinstance(data, dict) else []) if isinstance(item, dict)]


def _cmd_rmi(settings: KubeSettings, args: list[str]) -> int:
    names = [a for a in args if not a.startswith("-")]
    if not names:
        _err("agentflow-kubernetes: rmi requires an image")
        return 2
    for name in names:
        if not name.startswith((TEMP_IMAGE_PREFIX, BUILT_IMAGE_PREFIX)):
            _err(f"agentflow-kubernetes: 只允许删除受管镜像（{TEMP_IMAGE_PREFIX}*、{BUILT_IMAGE_PREFIX}*）: {name}")
            return 1
        image_id = name[len(TEMP_IMAGE_PREFIX):] if name.startswith(TEMP_IMAGE_PREFIX) else name[len(BUILT_IMAGE_PREFIX):]
        build_mod.delete_job(settings, job_name(image_id))
        print(f"Deleted: {name}")
    return 0


def _cmd_tag(settings: KubeSettings, args: list[str]) -> int:
    return 0


def _cmd_info(settings: KubeSettings, args: list[str]) -> int:
    fmt = ""
    index = 0
    while index < len(args):
        if args[index] == "--format" and index + 1 < len(args):
            fmt = args[index + 1]
            index += 2
            continue
        if args[index].startswith("--format="):
            fmt = args[index].split("=", 1)[1]
        index += 1
    if "DriverStatus" in fmt:
        print(json.dumps([["driver-type", "kubernetes"]], separators=(",", ":")))
    elif fmt:
        print("kubernetes")
    else:
        print(json.dumps({"Driver": "kubernetes", "ServerVersion": "kubernetes"}))
    return 0


def _cmd_context(settings: KubeSettings, args: list[str]) -> int:
    if not args or args[0] != "inspect":
        _err("agentflow-kubernetes: only `context inspect` is supported")
        return 2
    fmt = ""
    index = 1
    while index < len(args):
        if args[index] in ("--format", "-f") and index + 1 < len(args):
            fmt = args[index + 1]
            index += 2
            continue
        if args[index].startswith("--format="):
            fmt = args[index].split("=", 1)[1]
        index += 1
    data = {"Endpoints": {"docker": {"Host": settings.kubeconfig or "kubernetes://in-cluster"}}}
    if fmt:
        print(gotmpl.render(fmt, data))
    else:
        print(json.dumps([data]))
    return 0


def _cmd_exec(settings: KubeSettings, args: list[str]) -> int:
    return exec_mod.run_exec(settings, args)


def _cmd_build(settings: KubeSettings, args: list[str]) -> int:
    return build_mod.run_build(settings, args)


_COMMANDS = {
    "version": _cmd_version,
    "create": _cmd_create,
    "start": _cmd_start,
    "run": _cmd_run,
    "inspect": _cmd_inspect,
    "ps": _cmd_ps,
    "exec": _cmd_exec,
    "logs": _cmd_logs,
    "rm": _cmd_rm,
    "image": _cmd_image,
    "pull": _cmd_pull,
    "build": _cmd_build,
    "images": _cmd_images,
    "rmi": _cmd_rmi,
    "tag": _cmd_tag,
    "info": _cmd_info,
    "context": _cmd_context,
}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        _err("usage: agentflow-kubernetes <command> [args...]")
        return 2
    command = args[0]
    handler = _COMMANDS.get(command)
    if handler is None:
        _err(f"agentflow-kubernetes: unsupported command: {command}")
        return 2
    try:
        settings = _load_settings()
    except KubeSettingsError as exc:
        _err(f"agentflow-kubernetes: {exc}")
        return 1
    try:
        return int(handler(settings, args[1:]))
    except KubectlError as exc:
        _err(f"agentflow-kubernetes: {exc}")
        return 1
    except (OwnershipError, CreateSpecError, build_mod.BuildRequestError, exec_mod.ExecRequestError) as exc:
        _err(f"agentflow-kubernetes: {exc}")
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = ["main", "settings_env"]