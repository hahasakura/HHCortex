"""ZCode conversation model reselection protocol."""

from __future__ import annotations

import json
import os

from .agent_cli_zcode import ZCODE_HOST_ENV

_ZCODE_RESUME_PYTHON_HEAD = """import json,os,selectors,subprocess,sys,tempfile,time

def select_model():
    binary,session,denied=sys.argv[1:4]
    source=os.environ["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"]
    with open(source,"rb") as f: config=f.read()
    desired=json.loads(config)["config"]["defaultModelSelection"]
    child_env=dict(os.environ)
    for name in __HOST_ENV__: child_env.pop(name,None)
    # Keep the model-selection process and the actual prompt on independent
    # provider files so shutting down one cannot affect the other.
    fd,temporary=tempfile.mkstemp(prefix="provider_config.preflight-",suffix=".json",dir=os.path.dirname(source))
    proc=None
    try:
        with os.fdopen(fd,"wb") as f: f.write(config)
        child_env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"]=temporary
        proc=subprocess.Popen([binary,"app-server","--stdio"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,env=child_env)
        deadline=time.monotonic()+45
        buffered=b""
        selector=selectors.DefaultSelector()
        selector.register(proc.stdout,selectors.EVENT_READ)
        def request(ident,method,params):
            nonlocal buffered
            proc.stdin.write((json.dumps({"id":ident,"method":method,"params":params})+"\\n").encode())
            proc.stdin.flush()
            while True:
                while b"\\n" not in buffered:
                    remaining=deadline-time.monotonic()
                    if remaining<=0 or not selector.select(remaining): raise RuntimeError("protocol timeout")
                    chunk=os.read(proc.stdout.fileno(),65536)
                    if not chunk: raise RuntimeError("protocol closed")
                    buffered+=chunk
                    if len(buffered)>16*1024*1024: raise RuntimeError("protocol frame too large")
                line,buffered=buffered.split(b"\\n",1)
                if not line.strip(): continue
                frame=json.loads(line)
                # This operation never approves interactive requests or runs
                # a prompt. Only resume and model configuration are permitted.
                if "method" in frame:
                    if "id" in frame:
                        proc.stdin.write((json.dumps({"id":frame["id"],"error":{"code":-32601,"message":"Unsupported preparatory request"}})+"\\n").encode())
                        proc.stdin.flush()
                    continue
                if frame.get("id")!=ident: continue
                if "error" in frame or "result" not in frame: raise RuntimeError("protocol rejected model configuration")
                return frame["result"]
        try:
            cwd=os.getcwd()
            snapshot=request(1,"session/resume",{"sessionId":session,"workspace":{"workspacePath":cwd,"workspaceKey":cwd},"toolDenylist":json.loads(denied) or []})
            model=next((m for m in snapshot["settings"]["model"]["available"] if m.get("ref",{}).get("providerId")==desired["providerId"] and m.get("ref",{}).get("modelId")==desired["modelId"]),None)
            if not model or model.get("disabledReason"): raise RuntimeError("selected model unavailable")
            reasoning=model.get("reasoning",{})
            level=reasoning.get("defaultLevel")
            current=snapshot["settings"]["model"].get("current") or {}
            if current.get("providerId")==desired["providerId"] and current.get("modelId")==desired["modelId"]:
                previous=current.get("options",{}).get("reasoningLevel")
                if any(item.get("value")==previous for item in reasoning.get("levels",[])): level=previous
            if not level: raise RuntimeError("model reasoning selection unavailable")
            selection={**desired,"options":{"reasoningLevel":level}}
            result=request(2,"session/setModel",{"sessionId":session,"model":selection,"persistAsWorkspaceLastUsed":False})
            if result["settings"]["model"].get("current")!=selection: raise RuntimeError("model configuration not applied")
        finally:
            selector.close()
            proc.stdin.close()
        # EOF releases resident state without deleting the native session.
        if proc.wait(timeout=4)!=0: raise RuntimeError("protocol shutdown failed")
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try: proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        try: os.unlink(temporary)
        except FileNotFoundError: pass

try:
    select_model()
except Exception:
    try: os.unlink(os.environ["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"])
    except FileNotFoundError: pass
    print("ZCode 原生会话模型设置失败；历史已保留，请检查官方 CLI 及模型配置",file=sys.stderr)
    sys.exit(1)
os.execvpe(sys.argv[4],sys.argv[4:],os.environ)
"""

CONVERSATION_ZCODE_RESUME_PYTHON = _ZCODE_RESUME_PYTHON_HEAD


def conversation_zcode_resume_argv(root: str, native: list[str], bound: list[str]) -> list[str]:
    session = ""
    denied: list[str] | None = None
    for i in range(1, len(native) - 1):
        if native[i] == "--resume":
            session = native[i + 1]
        elif native[i] == "--disallowed-tools":
            denied = native[i + 1].split()
    if session == "":
        return bound
    deny_json = json.dumps(denied, ensure_ascii=False, separators=(",", ":"))
    return [
        "python3",
        os.path.join(root, "zcode-resume-model.py"),
        native[0],
        session,
        deny_json,
        *bound,
    ]


def conversation_zcode_resume_script() -> bytes:
    host_env = json.dumps(ZCODE_HOST_ENV, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace(
        ">", "\\u003e"
    ).replace("&", "\\u0026")
    return CONVERSATION_ZCODE_RESUME_PYTHON.replace("__HOST_ENV__", host_env).encode("utf-8")