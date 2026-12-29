"""Distribution of the platform Agent CLI gate MCP helper binary."""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import threading
from pathlib import Path

from starlette.requests import Request
from starlette.responses import Response

from hhcortex.httpapi import gin_helpers as gh
from hhcortex.httpapi.binary_artifact import serve_binary_artifact

GATE_MCP_BINARY_MU = threading.Lock()


def sanitize_platform_param(value: str) -> str:
    text = (value or "").strip().lower()
    if len(text) > 16:
        return ""
    if not all(("a" <= ch <= "z") or ("0" <= ch <= "9") for ch in text):
        return ""
    return text


def binary_download_platform(request: Request) -> tuple[str, str, Response | None]:
    target_os = sanitize_platform_param(gh.query(request, "os"))
    target_arch = sanitize_platform_param(gh.query(request, "arch"))
    if not target_os:
        target_os = "darwin"
    if not target_arch:
        target_arch = "amd64"
    if target_os not in ("darwin", "linux"):
        return (
            "",
            "",
            gh.json_response({"error": f"unsupported os {gh.go_quote(target_os)} (darwin, linux)"}, 400),
        )
    if target_arch not in ("amd64", "arm64"):
        return (
            "",
            "",
            gh.json_response({"error": f"unsupported arch {gh.go_quote(target_arch)} (amd64, arm64)"}, 400),
        )
    return target_os, target_arch, None


def dir_exists(path: str) -> bool:
    try:
        return Path(path).is_dir()
    except OSError:
        return False


def runner_source_root() -> str:
    root = os.environ.get("AGENTFLOW_SOURCE_ROOT", "").strip()
    if root:
        if dir_exists(os.path.join(root, "cmd", "agentflow-runner")):
            return root
        return ""
    try:
        cwd = os.getcwd()
    except OSError:
        return ""
    if dir_exists(os.path.join(cwd, "cmd", "agentflow-runner")):
        return cwd
    return ""


def runner_source_digest(root: str) -> str:
    digest = hashlib.sha256()
    digest.update(b"python")
    relative_paths = ["go.mod", "go.sum"]
    for directory in ("cmd/agentflow-runner", "cmd/agentflow-gate-mcp", "internal"):
        base = os.path.join(root, directory)
        if not os.path.isdir(base):
            raise OSError(f"lstat {base}: no such file or directory")
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [name for name in dirnames if name != "testdata"]
            for name in filenames:
                full = os.path.join(dirpath, name)
                if name.endswith("_test.go"):
                    continue
                if not os.path.isfile(full):
                    continue
                relative_paths.append(os.path.relpath(full, root))
    for rel in relative_paths:
        digest.update(rel.encode("utf-8"))
        digest.update(b"\x00")
        with open(os.path.join(root, rel), "rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
    return digest.hexdigest()


def clip_build_output(output: bytes) -> str:
    text = output.decode("utf-8", errors="replace").strip()
    if len(text) > 400:
        text = text[-400:]
    return text


def serve_gate_mcp_file(path: str, request: Request | None = None) -> Response:
    return serve_binary_artifact(path, "agentflow-gate-mcp", request)


def serve_gate_mcp_binary(request: Request) -> Response:
    target_os, target_arch, error_response = binary_download_platform(request)
    if error_response is not None:
        return error_response
    pattern = os.environ.get("AGENTFLOW_GATE_MCP_BINARY", "").strip()
    if pattern:
        path = pattern.replace("{os}", target_os).replace("{arch}", target_arch)
        try:
            stat = os.stat(path)
        except OSError:
            stat = None
        if stat is None or os.path.isdir(path) or stat.st_size == 0:
            return gh.json_response(
                {"error": f"gate MCP binary {target_os}/{target_arch} is not deployed"}, 404
            )
        return serve_gate_mcp_file(path, request)
    with GATE_MCP_BINARY_MU:
        root = runner_source_root()
        if not root or not dir_exists(os.path.join(root, "cmd", "agentflow-gate-mcp")):
            return gh.json_response(
                {
                    "error": (
                        "此平台未配置 Gate MCP 二进制分发：请设置 AGENTFLOW_GATE_MCP_BINARY（预编译产物）"
                        "或 AGENTFLOW_SOURCE_ROOT（源码目录）后重启服务"
                    )
                },
                404,
            )
        try:
            source_hash = runner_source_digest(root)
        except Exception as exc:
            return gh.json_response({"error": f"计算 Gate MCP 源码摘要失败：{exc}"}, 500)
        cache = os.path.join(
            tempfile.gettempdir(),
            f"agentflow-gate-mcp-download-{target_os}-{target_arch}-{source_hash[:16]}",
        )
        cache_info = None
        try:
            cache_info = os.stat(cache)
        except OSError:
            cache_info = None
        if cache_info is None or os.path.isdir(cache) or cache_info.st_size == 0:
            try:
                fd, tmp_name = tempfile.mkstemp(prefix=".agentflow-gate-mcp-build-", dir=tempfile.gettempdir())
                os.close(fd)
            except OSError as exc:
                return gh.json_response({"error": f"创建 Gate MCP 构建文件失败：{exc}"}, 500)
            try:
                env = dict(os.environ)
                env.update({"CGO_ENABLED": "0", "GOOS": target_os, "GOARCH": target_arch})
                try:
                    proc = subprocess.run(
                        ["go", "build", "-o", tmp_name, "./cmd/agentflow-gate-mcp"],
                        cwd=root,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        check=False,
                    )
                except OSError as exc:
                    return gh.json_response(
                        {"error": f"构建 Gate MCP 二进制失败：{exc}：{''}"}, 500
                    )
                if proc.returncode != 0:
                    err_text = f"exit status {proc.returncode}"
                    return gh.json_response(
                        {"error": f"构建 Gate MCP 二进制失败：{err_text}：{clip_build_output(proc.stdout or b'')}"},
                        500,
                    )
                try:
                    os.replace(tmp_name, cache)
                except OSError as exc:
                    return gh.json_response({"error": f"保存 Gate MCP 二进制失败：{exc}"}, 500)
            finally:
                try:
                    if os.path.exists(tmp_name):
                        os.remove(tmp_name)
                except OSError:
                    pass
        return serve_gate_mcp_file(cache, request)


async def serve_gate_mcp_binary_handler(request: Request) -> Response:
    return serve_gate_mcp_binary(request)


def register_routes(server: object) -> None:
    server.get("/runners/agentflow-gate-mcp", serve_gate_mcp_binary_handler)  # type: ignore[attr-defined]
    server.get("/deploy/agentflow-gate-mcp", serve_gate_mcp_binary_handler)  # type: ignore[attr-defined]


binaryDownloadPlatform = binary_download_platform
clipBuildOutput = clip_build_output
runnerSourceDigest = runner_source_digest
runnerSourceRoot = runner_source_root
serveGateMCPBinary = serve_gate_mcp_binary

__all__ = [
    "binaryDownloadPlatform",
    "binary_download_platform",
    "register_routes",
    "serveGateMCPBinary",
    "serve_gate_mcp_binary",
    "serve_gate_mcp_binary_handler",
]