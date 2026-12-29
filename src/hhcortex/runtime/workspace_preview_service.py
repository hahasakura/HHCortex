"""Docker workspace preview service control."""

from __future__ import annotations

import asyncio
import inspect
import json
from typing import Any

from hhcortex.domain.models import (
    WorkspacePreviewServiceRequest,
    WorkspacePreviewServiceState,
)
from hhcortex.domain.workspace_preview_service import (
    validate_workspace_preview_service_request,
)

from .conversation_docker_process import (
    DOCKER_CONVERSATION_PROCESS_STOP,
    DOCKER_CONVERSATION_PROCESS_SUPERVISOR,
    DOCKER_PROCESS_STAT,
)
from .core import CommandSpec, sandbox_driver
from .sandbox_docker_orphans import unwrap_sandbox

WORKSPACE_PREVIEW_SERVICE_TIMEOUT = 20.0
workspacePreviewServiceTimeout = WORKSPACE_PREVIEW_SERVICE_TIMEOUT

DOCKER_WORKSPACE_PREVIEW_SERVICE = (
    "import fcntl,json,os,subprocess,sys,time\n"
    + DOCKER_PROCESS_STAT
    + r"""
operation,name,command,supervise,stop=sys.argv[1:]
directory='/dev/shm/hhcortex-preview'
os.makedirs(directory,mode=0o700,exist_ok=True)
path=os.path.join(directory,name+'.json')
guardian=path+'.guard'

def supervisor_status(record_path):
    try:
        with open(record_path) as f:
            record=json.load(f)
    except FileNotFoundError:
        return 'stopped'
    if record['status']=='done':
        return 'exited'
    identity=stat(record['pid'])
    return 'running' if identity is not None and identity[1]==record['start'] else 'stopped'

def status():
    current=supervisor_status(path)
    if current=='stopped':
        guard_status=supervisor_status(guardian)
        if guard_status=='running':
            return 'stopping'
        if guard_status=='exited':
            return 'exited'
    return current

def clear():
    for file in (path,path+'.stop',guardian,guardian+'.stop'):
        try:
            os.unlink(file)
        except FileNotFoundError:
            pass

def stop_service():
    for record_path in (guardian,path):
        if supervisor_status(record_path)=='running':
            result=subprocess.run([sys.executable,'-c',stop,record_path],
                capture_output=True,text=True,timeout=9)
            if result.returncode!=0 and supervisor_status(record_path)=='running':
                raise RuntimeError(result.stderr.strip() or '预览服务未停止')

def start():
    stop_service()
    clear()
    process=subprocess.Popen([sys.executable,'-c',supervise,guardian,
        sys.executable,'-c',supervise,path,'sh','-c',command],
        stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
        start_new_session=True)
    deadline=time.monotonic()+5
    while not os.path.exists(path):
        if process.poll() is not None:
            raise RuntimeError('预览服务进程未启动')
        if time.monotonic()>=deadline:
            process.terminate()
            process.wait(timeout=7)
            clear()
            raise RuntimeError('预览服务启动超时')
        time.sleep(0.02)

with open(os.path.join(directory,'lock'),'a') as lock:
    fcntl.flock(lock,fcntl.LOCK_EX)
    if operation=='start' and supervisor_status(path)!='running':
        start()
    elif operation=='stop':
        stop_service()
        clear()
    print(json.dumps({'name':name,'status':status()}))
"""
)
dockerWorkspacePreviewService = DOCKER_WORKSPACE_PREVIEW_SERVICE


def _is_docker_sandbox(sandbox: Any) -> bool:
    if sandbox is None:
        return False
    if sandbox_driver(sandbox) == "docker":
        return True
    return "dockersandbox" in type(sandbox).__name__.lower()


def _as_request(req: Any) -> WorkspacePreviewServiceRequest:
    if isinstance(req, dict):
        return WorkspacePreviewServiceRequest.from_wire(req)
    if isinstance(req, WorkspacePreviewServiceRequest):
        return req
    return WorkspacePreviewServiceRequest(
        operation=str(getattr(req, "operation", "") or ""),
        name=str(getattr(req, "name", "") or ""),
        command=str(getattr(req, "command", "") or ""),
    )


async def _exec_preview(sandbox: Any, ctx: Any, command: CommandSpec) -> tuple[str, BaseException | None]:
    method = getattr(sandbox, "exec", None)
    if not callable(method):
        method = getattr(sandbox, "Exec", None)
    if not callable(method):
        return "", RuntimeError("sandbox does not support exec")
    try:
        result = method(ctx, command, None)
        if inspect.isawaitable(result):
            result = await result
    except BaseException as exc:
        return "", exc
    if isinstance(result, tuple):
        out = result[0] if len(result) > 0 else ""
        err = result[1] if len(result) > 1 else None
        if err is not None and not isinstance(err, BaseException):
            err = RuntimeError(str(err))
        return str(out or ""), err
    return str(result or ""), None


async def workspace_preview_service(
    ctx: Any,
    sandbox: Any,
    req: Any,
) -> WorkspacePreviewServiceState:
    request = _as_request(req)
    validate_workspace_preview_service_request(request)
    unwrapped = unwrap_sandbox(sandbox)
    if not _is_docker_sandbox(unwrapped):
        raise RuntimeError("持续预览仅支持 Docker 工作区")
    command = CommandSpec(
        argv=[
            "python3",
            "-c",
            DOCKER_WORKSPACE_PREVIEW_SERVICE,
            request.operation,
            request.name,
            request.command,
            DOCKER_CONVERSATION_PROCESS_SUPERVISOR,
            DOCKER_CONVERSATION_PROCESS_STOP,
        ]
    )
    try:
        out, err = await asyncio.wait_for(
            _exec_preview(unwrapped, ctx, command),
            timeout=WORKSPACE_PREVIEW_SERVICE_TIMEOUT,
        )
    except TimeoutError:
        out, err = "", RuntimeError("context deadline exceeded")
    if err is not None:
        raise RuntimeError(
            f"操作预览服务 {request.name} 失败: {err}: {out.strip()}"
        )
    try:
        payload = json.loads(out)
        state = WorkspacePreviewServiceState.from_wire(payload)
    except Exception as exc:
        raise RuntimeError(f"读取预览服务 {request.name} 状态失败: {exc}") from None
    return state


WorkspacePreviewService = workspace_preview_service

__all__ = [
    "DOCKER_WORKSPACE_PREVIEW_SERVICE",
    "WORKSPACE_PREVIEW_SERVICE_TIMEOUT",
    "WorkspacePreviewService",
    "dockerWorkspacePreviewService",
    "workspacePreviewServiceTimeout",
    "workspace_preview_service",
]