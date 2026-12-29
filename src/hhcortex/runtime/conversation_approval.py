"""Install provider-owned native approval hooks and extensions."""

from __future__ import annotations

import copy
import json
import os
from typing import Any

from hhcortex.gofmt import go_quote

from .agent_cli import AgentCLIHome, open_agent_cli_home, write_agent_cli_file
from .agent_cli_zcode import ZCODE_CONFIG_PATH
from .conversation_zcode import conversation_zcode_resume_script

CONVERSATION_APPROVAL_HOOK_WATCHDOG = 2147483
CONVERSATION_APPROVAL_RETRY_SECONDS = "120"
CONVERSATION_APPROVAL_LIMIT_SECONDS = "570"
OPEN_CODE_APPROVAL_VERSION_ENV = "AGENTFLOW_OPENCODE_APPROVAL_VERSION"
OPEN_CODE_PLUGIN_NODE_MODULES = ".config/opencode/node_modules"


def _shell_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _go_json(value: Any) -> bytes:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    text = (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return text.encode("utf-8")


CONVERSATION_APPROVAL_PYTHON = (
    r'''import json,os,sys,time,uuid,urllib.request,urllib.error
allowed=False
reason="原生工具审批服务不可用，操作未执行"
limit=time.monotonic()+'''
    + CONVERSATION_APPROVAL_LIMIT_SECONDS
    + r'''
deadline=min(limit,time.monotonic()+'''
    + CONVERSATION_APPROVAL_RETRY_SECONDS
    + r''')
def wait():
    time.sleep(max(0,min(1,deadline-time.monotonic())))
try:
    event=json.load(sys.stdin)
    name=event.get("tool_name") or event.get("toolName") or event.get("tool",{}).get("name") or event.get("toolCall",{}).get("name") or event.get("hook_event_name","")
    arguments=event.get("tool_input",event.get("toolInput",event.get("input",event.get("arguments",event.get("toolCall",{}).get("args",{})))))
    params={"id":uuid.uuid4().hex,"name":name,"input":arguments}
    if len(sys.argv)>1 and sys.argv[1]=="codex":
        params["subagent"]=bool(event.get("agent_id") or event.get("agent_type"))
    elif len(sys.argv)>1 and sys.argv[1]=="kimi" and name=="Agent":
        params["toolCallId"]=event.get("tool_call_id") or event.get("toolCallId","")
    payload={"jsonrpc":"2.0","id":1,"method":"agentflow/nativeApproval","params":params}
    url=os.environ["AGENTFLOW_NATIVE_APPROVAL_URL"]
    while True:
        remaining=deadline-time.monotonic()
        if remaining<=0:
            reason="平台网关长时间不可用，操作未执行"
            break
        try:
            request=urllib.request.Request(url,json.dumps(payload).encode(),{"Content-Type":"application/json"})
            with urllib.request.urlopen(request,timeout=min(20,remaining)) as response: rpc=json.load(response)
        except urllib.error.HTTPError as error:
            if error.code not in (408,429,502,503,504): break
            wait()
            continue
        except (urllib.error.URLError,TimeoutError,OSError):
            wait()
            continue
        result=rpc.get("result",{})
        if rpc.get("error"):
            reason="本阶段已结束，审批已失效"
            break
        if result.get("pending") is True:
            # Waiting for the user: the gateway is reachable, so restart the
            # unreachable-gateway timer; the platform bounds the wait itself.
            deadline=min(limit,time.monotonic()+'''
    + CONVERSATION_APPROVAL_RETRY_SECONDS
    + r''')
            wait()
            continue
        allowed=result.get("allow") is True
        reason=result.get("reason",reason)
        break
except Exception:
    pass
if len(sys.argv)>1 and sys.argv[1]=="agy":
    print(json.dumps({"decision":"allow" if allowed else "deny","reason":reason}))
elif len(sys.argv)>1 and sys.argv[1]=="cursor":
    print(json.dumps({"permission":"allow" if allowed else "deny","user_message":reason,"agent_message":reason}))
else:
    print(json.dumps({"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow" if allowed else "deny","permissionDecisionReason":reason}}))
if not allowed:
    print(reason,file=sys.stderr)
    sys.exit(2)
'''
)

CONVERSATION_APPROVAL_JS = (
    r'''import {randomUUID} from "node:crypto";
async function approve(name,input,signal) {
  const payload=JSON.stringify({jsonrpc:"2.0",id:1,method:"agentflow/nativeApproval",params:{id:randomUUID(),name,input}});
  const limit=Date.now()+'''
    + CONVERSATION_APPROVAL_LIMIT_SECONDS
    + r'''*1000;
  let deadline=Math.min(limit,Date.now()+'''
    + CONVERSATION_APPROVAL_RETRY_SECONDS
    + r'''*1000);
  for(;;) {
    if(signal?.aborted) throw new Error("本轮已停止");
    const remaining=deadline-Date.now();
    if(remaining<=0) throw new Error("平台网关长时间不可用，操作未执行");
    let rpc;
    try {
      const timeout=AbortSignal.timeout(Math.min(20000,remaining));
      const response=await fetch(process.env.AGENTFLOW_NATIVE_APPROVAL_URL,{method:"POST",headers:{"content-type":"application/json"},body:payload,signal:signal?AbortSignal.any([signal,timeout]):timeout});
      if(!response.ok) {
        if(![408,429,502,503,504].includes(response.status)) throw Object.assign(new Error("本阶段已结束，审批已失效"),{terminal:true});
      } else { rpc=await response.json(); }
    } catch(error) {
      if(error.terminal) throw error;
      if(signal?.aborted) throw new Error("本轮已停止");
    }
    if(rpc) {
      if(rpc.error) throw new Error("本阶段已结束，审批已失效");
      if(rpc.result?.pending!==true) {
        if(rpc.result?.allow!==true) throw new Error(rpc.result?.reason||"操作未批准");
        return;
      }
      deadline=Math.min(limit,Date.now()+'''
    + CONVERSATION_APPROVAL_RETRY_SECONDS
    + r'''*1000);
    }
    await new Promise(resolve=>setTimeout(resolve,Math.max(0,Math.min(1000,deadline-Date.now()))));
  }
}
'''
)

CONVERSATION_PI_APPROVAL = (
    CONVERSATION_APPROVAL_JS
    + r'''
export default function(pi) {
  // Codemode runs in QuickJS without filesystem/network access. Its nested
  // calls enter this same tool_call pipeline, where each concrete tool is
  // checked separately. Checking the wrapper would block platform MCP reads.
  pi.on("tool_call",async(event,ctx)=>{if(event.toolName==="codemode")return;try{await approve(event.toolName,event.input,ctx.signal)}catch(error){return {block:true,reason:String(error.message)}}});
}
'''
)

CONVERSATION_OPEN_CODE_APPROVAL = (
    CONVERSATION_APPROVAL_JS
    + r'''
// The run command prints a task part only when execution ends. Publish the
// native call ID when the approved task actually enters execution.
function reportTaskStart(tool, id, sessionID, input) {
  if(tool!=="task" || !id)return;
  process.stdout.write(JSON.stringify({type:"tool_use",sessionID,part:{
    tool,callID:id,state:{status:"running",input},
  }})+"\n");
}
// Early V1 releases require a function, while V2 loads a setup object.
const v1=async()=>{
  // The headless V1 subscriber can miss events in a conversation workspace.
  // Read the same native bus from inside the workspace instance.
  const observeWorkspace=process.env.AGENTFLOW_OPENCODE_WORKSPACE_EVENTS==="1";
  let sessionID="";
  const sessions=new Set();
  const deltaTypes=new Map();
  function emit(type, payload={}) {
    process.stdout.write(JSON.stringify({type,sessionID,hhcortex_native:true,...payload})+"\n");
  }
  return {
    "tool.execute.before":async(input,output)=>{
      await approve(input.tool,output.args);
      if(!sessionID) reportTaskStart(input.tool,input.callID,input.sessionID,output.args);
    },
    event:async({event})=>{
      const {type,properties={}}=event;
      if(!sessionID && type==="message.updated" && properties.info?.role==="user") {
        sessionID=properties.info.sessionID||properties.sessionID||"";
        if(sessionID) {
          sessions.add(sessionID);
          if(observeWorkspace) emit("hhcortex_opencode_observer");
        }
      }
      if(!sessionID) return;
      if(type==="session.created" && sessions.has(properties.info?.parentID)) {
        sessions.add(properties.info.id);
      }
      if(type==="message.part.updated") {
        const part=properties.part;
        if(!sessions.has(part?.sessionID)) return;
        if(!observeWorkspace && part.sessionID===sessionID && part.tool!=="task") return;
        const origin={part,sessionID:part.sessionID};
        switch(part.type) {
          case "tool":
            if(part.tool==="task" && part.state.metadata?.sessionId) sessions.add(part.state.metadata.sessionId);
            if(part.state.status!=="pending") emit("tool_use",origin);
            break;
          case "text":
          case "reasoning":
            if(part.time?.end) {
              deltaTypes.delete(part.id);
              emit(part.type,origin);
            } else {
              deltaTypes.set(part.id,part.type);
            }
            break;
          case "step-finish":
            if(part.sessionID===sessionID) emit("step_finish",origin);
            break;
        }
      } else if(type==="message.part.delta" && properties.field==="text" && sessions.has(properties.sessionID)) {
        const kind=deltaTypes.get(properties.partID);
        if(kind) emit(kind+"_delta",{sessionID:properties.sessionID,part:{id:properties.partID,text:properties.delta}});
      } else if(observeWorkspace && properties.sessionID===sessionID) {
        if(type==="session.error" && properties.error) {
          emit("error",{error:properties.error});
        } else if(type==="session.status" && properties.status?.type==="idle") {
          emit("result");
        }
      }
    },
  };
};
const v2={
  id:"hhcortex.approval",
  async setup(ctx) {
    await ctx.tool.hook("execute.before",async(event)=>{
      await approve(event.tool,event.input);
      reportTaskStart(event.tool,event.id,event.sessionID,event.input);
    });
  },
};
export default process.env.'''
    + OPEN_CODE_APPROVAL_VERSION_ENV
    + r'''==="2"?v2:v1;
'''
)

CONVERSATION_DSH_SUBAGENT_EVENTS = r'''
  const children=new Set();
  function emit(taskId,event) {
    process.stdout.write(JSON.stringify({type:"hhcortex_subagent_activity",taskId,event})+"\n");
  }
  ctx.on("subagent/start",info=>{
    if(info.local) children.add(info.id);
  });
  ctx.on("agent/assistant-stream",({agent,frame})=>{
    if(!children.has(agent.id) || frame.type!=="chunk")return;
    const {chunk}=frame;
    const block=frame.attemptId+":"+chunk.index;
    if(chunk.type==="text-delta" || chunk.type==="reasoning-delta") {
      emit(agent.id,{type:chunk.type==="text-delta"?"text_delta":"thinking_delta",block,text:chunk.text});
    }
  });
  ctx.on("session/event",(session,event)=>{
    if(!children.has(session.id))return;
    const {data}=event;
    switch(event.type) {
      case "assistant/message":
        for(const block of data.message.content) {
          if(block.type==="text" || block.type==="reasoning") {
            emit(session.id,{type:block.type==="text"?"text":"thinking",text:block.text});
          }
        }
        break;
      case "tool/call": {
        let input=data.arguments;
        try { input=JSON.parse(input); } catch {}
        emit(session.id,{type:"tool_call",callId:data.callId,tool:data.name,input});
        break;
      }
      case "tool/result":
        if(event.surfaceOp==="append") {
          emit(session.id,{type:"tool_result",callId:data.message.toolCallId,failed:data.message.isError===true});
        }
        break;
    }
  });
  ctx.on("subagent/end",info=>{
    children.delete(info.id);
    const summary=(info.lastAssistantMessage??[]).filter(block=>block.type==="text").map(block=>block.text).join("\n");
    process.stdout.write(JSON.stringify({type:"hhcortex_subagent_end",taskId:info.id,reason:info.stopReason,summary})+"\n");
  });
'''

CONVERSATION_DSH_OBSERVER = "export function apply(ctx) {\n" + CONVERSATION_DSH_SUBAGENT_EVENTS + "}\n"

CONVERSATION_DSH_APPROVAL = (
    CONVERSATION_APPROVAL_JS
    + r'''
export const inject=["tools"];
export function apply(ctx) {
'''
    + CONVERSATION_DSH_SUBAGENT_EVENTS
    + r'''
  ctx.on("tools/pre-execute",async(exec,next)=>{
    try { await approve(exec.name,exec.arguments,exec.signal); return next(); }
    catch(error) { return {kind:"deny",reason:String(error.message)}; }
  });
}
'''
)


def conversation_replace_flag(argv: list[str], name: str, value: str) -> list[str]:
    for i in range(1, len(argv) - 1):
        if argv[i] == name:
            argv[i + 1] = value
            return argv
    return list(argv[:1]) + [name, value] + list(argv[1:])


def _read_root_file(root: Any, rel: str) -> bytes:
    return root.read_file(rel)


def seed_open_code_plugin_dependencies(home: AgentCLIHome) -> None:
    root = open_agent_cli_home(home)
    try:
        for rel in (
            OPEN_CODE_PLUGIN_NODE_MODULES,
            ".config/opencode/package.json",
            ".config/opencode/package-lock.json",
        ):
            try:
                root.lstat(rel)
                return
            except FileNotFoundError:
                continue
        for rel, data in (
            (".config/opencode/package.json", '{"dependencies":{"@opencode-ai/plugin":"*"}}'),
            (
                ".config/opencode/package-lock.json",
                '{"lockfileVersion":3,"requires":true,"packages":{"":{"dependencies":{"@opencode-ai/plugin":"*"}}}}',
            ),
        ):
            try:
                root.write_file(rel, data.encode("utf-8"), 0o600)
            except FileExistsError:
                return
        root.mkdir_all(OPEN_CODE_PLUGIN_NODE_MODULES, 0o700)
    finally:
        root.close()


def install_conversation_dsh_plugin(root: str, command: Any, source: str) -> Any:
    if len(command.argv) < 3:
        raise ValueError("invalid DeepSeek Harness invocation")
    module = "dsh-approval.mjs"
    patch_file = "dsh-approval.json"
    with open(os.path.join(root, module), "wb") as handle:
        handle.write(source.encode("utf-8"))
    patch = _go_json(
        [
            {
                "insert": [
                    {
                        "id": "hhcortex-conversation-hooks",
                        "name": os.path.join(root, module),
                    }
                ]
            }
        ]
    )
    with open(os.path.join(root, patch_file), "wb") as handle:
        handle.write(patch)
    command.argv = (
        list(command.argv[:3])
        + ["--patch", os.path.join(root, patch_file)]
        + list(command.argv[3:])
    )
    return command


def install_conversation_approval(root: str, provider: str, command: Any) -> Any:
    command = copy.deepcopy(command)
    hook = os.path.join(root, "native-approval.py")
    with open(hook, "wb") as handle:
        handle.write(CONVERSATION_APPROVAL_PYTHON.encode("utf-8"))
    launch = "python3 " + _shell_single_quote(hook)
    hooks = {
        "PreToolUse": [
            {
                "matcher": ".*",
                "hooks": [
                    {
                        "type": "command",
                        "command": launch,
                        "timeout": CONVERSATION_APPROVAL_HOOK_WATCHDOG,
                        "onFailure": "block",
                    }
                ],
            }
        ]
    }
    home = AgentCLIHome(root, "home")
    if provider in ("codebuddy", "claude-code"):
        settings = {"hooks": hooks}
        path = os.path.join(root, "native-settings.json")
        with open(path, "wb") as handle:
            handle.write(_go_json(settings))
        command.argv = conversation_replace_flag(command.argv, "--settings", path)
    elif provider == "zcode":
        with open(os.path.join(root, "zcode-resume-model.py"), "wb") as handle:
            handle.write(conversation_zcode_resume_script())
        root_handle = open_agent_cli_home(home)
        try:
            try:
                data = _read_root_file(root_handle, ZCODE_CONFIG_PATH)
            except FileNotFoundError:
                data = None
        finally:
            root_handle.close()
        document: dict[str, Any] = {}
        if data is not None:
            parsed = json.loads(data.decode("utf-8"))
            if isinstance(parsed, dict):
                document = parsed
        configured = document.get("hooks")
        if not isinstance(configured, dict):
            configured = {}
        events = configured.get("events")
        if not isinstance(events, dict):
            events = {}
        events["PreToolUse"] = [
            {
                "matcher": ".*",
                "hooks": [
                    {
                        "type": "command",
                        "command": launch,
                        "timeout": CONVERSATION_APPROVAL_HOOK_WATCHDOG,
                        "onError": "deny",
                    }
                ],
            }
        ]
        configured["enabled"] = True
        configured["events"] = events
        document["hooks"] = configured
        write_agent_cli_file(home, ZCODE_CONFIG_PATH, _go_json(document))
    elif provider == "codex":
        entry = (
            'hooks.PreToolUse=[{hooks=[{type="command",command='
            + go_quote(launch + " codex")
            + ",timeout="
            + str(CONVERSATION_APPROVAL_HOOK_WATCHDOG)
            + "}]}]"
        )
        command.argv = (
            list(command.argv[:-1])
            + ["-c", "features.hooks=true", "-c", entry, command.argv[-1]]
        )
    elif provider == "kimi":
        agent_cli = getattr(command, "agent_cli", None)
        if agent_cli is None:
            agent_cli = type("AgentCLIOptions", (), {})()
            command.agent_cli = agent_cli
        agent_cli.approval_command = launch + " kimi || exit 2"
        try:
            agent_cli.ApprovalCommand = launch + " kimi || exit 2"
        except Exception:
            pass
    elif provider == "pi":
        write_agent_cli_file(home, ".pi/agent/extensions/hhcortex-approval.ts", CONVERSATION_PI_APPROVAL.encode("utf-8"))
    elif provider == "opencode":
        write_agent_cli_file(home, ".config/opencode/plugins/hhcortex-approval.js", CONVERSATION_OPEN_CODE_APPROVAL.encode("utf-8"))
        seed_open_code_plugin_dependencies(home)
        env = dict(getattr(command, "environment", None) or {})
        env[OPEN_CODE_APPROVAL_VERSION_ENV] = "1"
        agent_cli = getattr(command, "agent_cli", None)
        if not getattr(agent_cli, "read_only", getattr(agent_cli, "ReadOnly", False)):
            env["AGENTFLOW_OPENCODE_WORKSPACE_EVENTS"] = "1"
        command.environment = env
    elif provider == "cursor":
        data = _go_json(
            {
                "version": 1,
                "hooks": {
                    "preToolUse": [
                        {
                            "command": launch + " cursor",
                            "timeout": CONVERSATION_APPROVAL_HOOK_WATCHDOG,
                            "failClosed": True,
                        }
                    ]
                },
            }
        )
        write_agent_cli_file(home, ".cursor/hooks.json", data)
    elif provider == "agy":
        agy_hooks = {
            "hhcortex-approval": {
                "PreToolUse": [
                    {
                        "matcher": ".*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": launch + " agy",
                                "timeout": CONVERSATION_APPROVAL_HOOK_WATCHDOG,
                            }
                        ],
                    }
                ]
            }
        }
        write_agent_cli_file(home, ".gemini/config/hooks.json", _go_json(agy_hooks))
    elif provider == "dsh":
        return install_conversation_dsh_plugin(root, command, CONVERSATION_DSH_APPROVAL)
    else:
        raise ValueError(f"CLI {provider} 缺少原生审批适配")
    return command