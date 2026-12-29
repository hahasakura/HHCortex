"""Distribution of the agentflow runner binary."""

from __future__ import annotations

import os
import subprocess
import tempfile
import threading

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .binary_artifact import serve_binary_artifact
from .gate_mcp_binary import (
    binary_download_platform,
    clip_build_output,
    runner_source_digest,
    runner_source_root,
)

RUNNER_BINARY_MU = threading.Lock()
runnerBinaryMu = RUNNER_BINARY_MU


def serve_runner_artifact(path: str, request: Request | None = None) -> Response:
    return serve_binary_artifact(path, "agentflow-runner", request)


def serve_runner_binary(request: Request) -> Response:
    target_os, target_arch, error_response = binary_download_platform(request)
    if error_response is not None:
        return error_response
    pattern = os.environ.get("AGENTFLOW_RUNNER_BINARY", "").strip()
    if pattern:
        path = pattern.replace("{os}", target_os).replace("{arch}", target_arch)
        try:
            stat = os.stat(path)
        except OSError:
            stat = None
        if stat is None or os.path.isdir(path) or stat.st_size == 0:
            return gh.json_response(
                {"error": f"runner binary {target_os}/{target_arch} is not deployed"}, 404
            )
        return serve_runner_artifact(path, request)
    with RUNNER_BINARY_MU:
        root = runner_source_root()
        if not root:
            return gh.json_response(
                {
                    "error": (
                        "此平台未配置 runner 二进制分发：请设置 AGENTFLOW_RUNNER_BINARY（预编译产物）"
                        "或 AGENTFLOW_SOURCE_ROOT（源码目录）后重启服务，"
                        "或在执行机上使用 bind-cli.sh --from <二进制> 安装"
                    )
                },
                404,
            )
        try:
            source_hash = runner_source_digest(root)
        except Exception as exc:
            return gh.json_response({"error": f"计算 runner 源码摘要失败：{exc}"}, 500)
        cache = os.path.join(
            tempfile.gettempdir(),
            f"agentflow-runner-{target_os}-{target_arch}-{source_hash[:16]}",
        )
        cache_info = None
        try:
            cache_info = os.stat(cache)
        except OSError:
            cache_info = None
        if cache_info is None or os.path.isdir(cache) or cache_info.st_size == 0:
            try:
                fd, tmp_name = tempfile.mkstemp(prefix=".agentflow-runner-build-", dir=tempfile.gettempdir())
                os.close(fd)
            except OSError as exc:
                return gh.json_response({"error": f"创建 runner 构建文件失败：{exc}"}, 500)
            try:
                env = dict(os.environ)
                env.update({"CGO_ENABLED": "0", "GOOS": target_os, "GOARCH": target_arch})
                try:
                    proc = subprocess.run(
                        ["go", "build", "-o", tmp_name, "./cmd/agentflow-runner"],
                        cwd=root,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        check=False,
                    )
                except OSError as exc:
                    return gh.json_response(
                        {"error": f"构建 runner 二进制失败：{exc}："}, 500
                    )
                if proc.returncode != 0:
                    return gh.json_response(
                        {
                            "error": (
                                f"构建 runner 二进制失败：exit status {proc.returncode}："
                                f"{clip_build_output(proc.stdout or b'')}"
                            )
                        },
                        500,
                    )
                try:
                    os.replace(tmp_name, cache)
                except OSError as exc:
                    return gh.json_response({"error": f"保存 runner 二进制失败：{exc}"}, 500)
            finally:
                try:
                    if os.path.exists(tmp_name):
                        os.remove(tmp_name)
                except OSError:
                    pass
        return serve_runner_artifact(cache, request)


async def serve_runner_binary_handler(request: Request) -> Response:
    return serve_runner_binary(request)


def register_routes(server: object) -> None:
    server.get("/runners/agentflow-runner", serve_runner_binary_handler)  # type: ignore[attr-defined]
    server.get("/deploy/agentflow-runner", serve_runner_binary_handler)  # type: ignore[attr-defined]


serveRunnerBinary = serve_runner_binary
serveRunnerArtifact = serve_runner_artifact

__all__ = [
    "register_routes",
    "runnerBinaryMu",
    "serveRunnerArtifact",
    "serveRunnerBinary",
    "serve_runner_artifact",
    "serve_runner_binary",
    "serve_runner_binary_handler",
]