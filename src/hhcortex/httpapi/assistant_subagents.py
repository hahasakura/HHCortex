"""Conversation role subagents and staged role assets."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import posixpath
import re
import shutil
from dataclasses import dataclass, field
from typing import Any

from . import gin_helpers as gh

SUBMIT_ASSISTANT_REPLY_TOOL = "submit_assistant_reply"
ASSISTANT_MEMORY_TOOL = "workbench_memory_save"
SUBAGENT_PLATFORM_MODE_TOOL = "mcp__agentflow_session__workbench_platform_mode"
SUBAGENT_BLOCKED_TOOLS = (
    "mcp__agentflow_session__" + SUBMIT_ASSISTANT_REPLY_TOOL,
    "mcp__agentflow_session__workbench_workspace_open",
    SUBAGENT_PLATFORM_MODE_TOOL,
    "mcp__agentflow_session__" + ASSISTANT_MEMORY_TOOL,
)

SUBAGENT_CHAT_NOTES = (
    "## 在对话里工作\n\n"
    "- 这是对话里的派发，不是 LOOP 节点：以 Main Bot 交给你的任务为准。角色定义里要求的交付物文件照常写到工作区根目录下对应的路径"
    "（如 archive.md），你结束后平台会自动收集并展示给用户，不用再附加；只有 Main Bot 的任务明确说不要写文件时才不写。"
    "产物校验脚本、门禁命令和 {{…}} 输入输出是 LOOP 节点才有的，对话里不适用。\n"
    "- 当前是平台模式，CLI 在会话绑定机器的缓存目录内运行，不能在这里搜索或修改项目代码。需要读写代码或跑命令时请向 Main Bot 汇报，"
    "让它先打开工作区并交接模式，再派发编程任务。你不能打开或切换工作区（workbench_workspace_open 对你不可用），也不能切换运行模式。"
    "LOOP 执行中的文件只能由 Main Bot 查看。\n"
    "- 写操作被拒绝、提示需要用户确认或放入 drafts 时，不要自己提交回复或草稿：在汇报里写明要做的操作和完整参数，由 Main Bot 交给用户确认。\n\n"
)
SUBAGENT_WORKSPACE_NOTES = (
    "你和 Main Bot 在同一工作区，沙箱内的文件和命令直接执行。平台写入以及 git push、gh pr create 等外部写入遵守当前审批模式。"
    "由 Main Bot 回复用户、提交草稿和打开或切换工作区。需要这些操作时向 Main Bot 汇报。\n\n"
)

_ROLE_UNSAFE_RE = re.compile(r"[^a-z0-9]+")
_ROLE_PLACEHOLDER_RE = re.compile(r"\{\{[^{}]+\}\}")

_AGENT_CLI_CURSOR = "cursor"
_AGENT_CLI_DEEPSEEK = "dsh"
_AGENT_CLI_PI = "pi"
_AGENT_CLI_ANTIGRAVITY = "agy"


@dataclass
class RoleSubagent:
    role: Any = None
    rules: list[Any] = field(default_factory=list)
    skills: list[Any] = field(default_factory=list)
    skill_files: dict[str, dict[str, bytes]] = field(default_factory=dict)


role_subagent = RoleSubagent


def _attr(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    if hasattr(obj, name):
        return getattr(obj, name)
    if camel and hasattr(obj, camel):
        return getattr(obj, camel)
    return default


def _req_get(req: Any, name: str, camel: str, default: Any = None) -> Any:
    return _attr(req, name, camel, default)


def _role_of(item: Any) -> Any:
    return _attr(item, "role", "Role", default=item)


def _item_rules(item: Any) -> list[Any]:
    return list(_attr(item, "rules", "Rules", default=None) or [])


def _item_skills(item: Any) -> list[Any]:
    return list(_attr(item, "skills", "Skills", default=None) or [])


def _item_skill_files(item: Any) -> dict[str, dict[str, bytes]]:
    value = _attr(item, "skill_files", "SkillFiles", default=None)
    return value if isinstance(value, dict) else {}


def _go_json_quote(value: str) -> str:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _go_json(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _skill_name(skill_id: str) -> str:
    try:
        from hhcortex.runtime.skill_tree import skill_name

        return skill_name(skill_id)
    except Exception:
        out = "".join(ch for ch in (skill_id or "").lower() if ("a" <= ch <= "z") or ("0" <= ch <= "9") or ch == "-")
        return out[:48]


def _inert_cli_text(text: str) -> str:
    try:
        from hhcortex.runtime.inert_text import inert_cli_text

        return inert_cli_text(text)
    except Exception:
        return text


def _is_en(lang: Any) -> bool:
    if isinstance(lang, str):
        return lang.lower().startswith("en")
    if lang is None:
        return False
    for name in ("code", "Code", "name", "Name", "value", "Value"):
        val = getattr(lang, name, None)
        if isinstance(val, str) and val:
            return val.lower().startswith("en")
    return False


def _is_agent_cli(kind: str) -> bool:
    try:
        from hhcortex.domain import user as user_domain

        fn = getattr(user_domain, "is_agent_cli_kind", None)
        if callable(fn):
            return bool(fn(kind))
    except Exception:
        pass
    return kind in ("opencode", "cursor", "agy", "kimi", "pi", "dsh", "zcode")


def _assistant_model_engine(model: str) -> tuple[str, str]:
    try:
        from .feature_model import assistant_model_engine

        return assistant_model_engine(model)
    except Exception:
        engine = "codebuddy"
        value = (model or "").strip()
        for prefix in (
            "codebuddy",
            "codex",
            "claude-code",
            "opencode",
            "cursor",
            "agy",
            "kimi",
            "pi",
            "dsh",
            "zcode",
        ):
            if value.startswith(prefix + ":"):
                return prefix, value[len(prefix) + 1 :].strip()
        return engine, value


def _assistant_engine_config_dir(engine: str) -> str:
    if engine == "codex":
        return ".codex"
    if engine == "claude-code":
        return ".claude"
    return ".codebuddy"


def _role_assets(handler: Any, role: Any, project_id: str, user_id: int) -> Any:
    engine = getattr(handler, "engine", None)
    if engine is None:
        return None
    for name in ("role_assets", "RoleAssets"):
        fn = getattr(engine, name, None)
        if callable(fn):
            return fn(role, project_id, user_id)
    return None


async def resolve_role_subagent(handler: Any, role: Any, project_id: str, user_id: int) -> RoleSubagent:
    out = RoleSubagent(role=role)
    engine = getattr(handler, "engine", None)
    if engine is None:
        return out
    assets = None
    for name in ("role_assets", "RoleAssets"):
        fn = getattr(engine, name, None)
        if callable(fn):
            assets = await gh.await_maybe(fn(role, project_id, user_id))
            break
    if assets is None:
        return out
    bound = {str(item) for item in (_attr(role, "rules", "Rules", default=None) or [])}
    for rule in _attr(assets, "rules", "Rules", default=None) or []:
        if str(_attr(rule, "id", "ID", default="")) in bound:
            out.rules.append(rule)
    out.skills = list(_attr(assets, "skills", "Skills", default=None) or [])
    skill_files = _attr(assets, "skill_files", "SkillFiles", default=None)
    out.skill_files = skill_files if isinstance(skill_files, dict) else {}
    return out


def role_subagent_name(ident: str) -> str:
    value = ident or ""
    name = _ROLE_UNSAFE_RE.sub("-", value.lower()).strip("-")
    if name == "" or any(ord(ch) >= 128 for ch in value):
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        if name == "":
            return "role-" + digest
        return "role-" + name + "-" + digest
    return "role-" + name


roleSubagentName = role_subagent_name


def role_agent_description(role: Any) -> str:
    description = str(_attr(role, "description", "Description", default="") or "").strip()
    if description == "":
        description = str(_attr(role, "name", "Name", default="") or "")
    name = str(_attr(role, "name", "Name", default="") or "")
    return "角色「" + name + "」：" + description


def role_skill_instructions(skills: list[Any], lang: Any = "") -> str:
    if not skills:
        return ""
    names = [_skill_name(str(_attr(skill, "id", "ID", default="") or "")) for skill in skills]
    if _is_en(lang):
        return "\nLoad the role's bound skills when needed. " + ", ".join(names) + "\n"
    return "\n按任务需要，用原生技能机制加载角色绑定的技能：" + "、".join(names) + "。\n"


def role_agent_instructions(item: Any, workspace: bool) -> str:
    role = _role_of(item)
    notes = SUBAGENT_WORKSPACE_NOTES if workspace else SUBAGENT_CHAT_NOTES
    name = str(_attr(role, "name", "Name", default="") or "")
    prompt = str(_attr(role, "prompt", "Prompt", default="") or "")
    return (
        "你是「"
        + name
        + "」，由 Main Bot 派发来完成一项任务。按以下角色定义工作，完成后简要汇报做了什么、改了哪些文件、结果如何；做不到时如实说明原因。\n\n"
        + notes
        + subagent_role_prompt(prompt)
        + subagent_rules(_item_rules(item))
        + "\n"
    )


def render_conversation_role_markdown(item: Any, workspace: bool = False, provider: str = "") -> str:
    role = _role_of(item)
    ident = str(_attr(role, "id", "ID", default="") or "")
    parts: list[str] = []
    parts.append("---\nname: " + role_subagent_name(ident) + "\n")
    parts.append("description: " + _go_json_quote(role_agent_description(role)) + "\n")
    if provider == _AGENT_CLI_ANTIGRAVITY:
        parts.append("subagent: true\nmainAgent: false\n")
    if provider == "opencode":
        parts.append("mode: subagent\npermission:\n")
    else:
        parts.append("disallowedTools:\n")
    for tool in SUBAGENT_BLOCKED_TOOLS:
        if not workspace and tool == SUBAGENT_PLATFORM_MODE_TOOL:
            continue
        if provider == "opencode":
            suffix = tool.removeprefix("mcp__agentflow_session__")
            parts.append("  '*" + suffix + "': deny\n")
        else:
            parts.append("  - " + tool + "\n")
    skills = _item_skills(item)
    if provider == "" and skills:
        parts.append("skills:\n")
        for skill in skills:
            parts.append("  - " + _skill_name(str(_attr(skill, "id", "ID", default="") or "")) + "\n")
    parts.append("---\n")
    parts.append(role_agent_instructions(item, workspace))
    if provider != "":
        parts.append(role_skill_instructions(skills, ""))
    body = "".join(parts)
    if workspace:
        return body
    return _inert_cli_text(body)


def role_agent_file(item: Any) -> str:
    return render_conversation_role_markdown(item, False, "")


def conversation_role_agent_file(item: Any, workspace: bool) -> str:
    return render_conversation_role_markdown(item, workspace, "")


def _toml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def codex_role_agent_file(item: Any, workspace: bool) -> bytes:
    role = _role_of(item)
    instructions = role_agent_instructions(item, workspace) + role_skill_instructions(
        _item_skills(item), ""
    )
    text = (
        "name = " + _toml_quote(role_subagent_name(str(_attr(role, "id", "ID", default="") or ""))) + "\n"
        + "description = " + _toml_quote(role_agent_description(role)) + "\n"
        + "developer_instructions = " + _toml_quote(instructions) + "\n"
    )
    return text.encode("utf-8")


def subagent_rules(rules: list[Any]) -> str:
    if not rules:
        return ""
    ordered = sorted(
        rules,
        key=lambda rule: int(_attr(rule, "priority", "Priority", default=0) or 0),
        reverse=True,
    )
    out = ["\n\n## Rules"]
    for rule in ordered:
        name = str(_attr(rule, "name", "Name", default="") or "")
        content = str(_attr(rule, "content", "Content", default="") or "")
        out.append("\n\n### " + name + "\n" + content)
    return "".join(out)


def subagent_role_prompt(prompt: str) -> str:
    return _ROLE_PLACEHOLDER_RE.sub("（运行时提供）", (prompt or "").strip())


def label_role_subagent(event: Any, roles: list[Any]) -> Any:
    subagent = str(_attr(event, "subagent", "Subagent", default="") or "")
    if subagent == "":
        return event
    for item in roles:
        role = _role_of(item)
        if role_subagent_name(str(_attr(role, "id", "ID", default="") or "")) == subagent:
            name = str(_attr(role, "name", "Name", default="") or "")
            if isinstance(event, dict):
                event["role"] = name
            else:
                event.role = name
            break
    return event


def role_agent_ids(messages: list[Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for message in messages or []:
        types: dict[str, str] = {}
        for event in _attr(message, "activity", "Activity", default=None) or []:
            kind = str(_attr(event, "kind", "Kind", default="") or "")
            event_id = str(_attr(event, "id", "ID", default="") or "")
            subagent = str(_attr(event, "subagent", "Subagent", default="") or "")
            if kind == "tool" and subagent != "" and event_id != "":
                types[event_id] = subagent
            if kind == "toolDone":
                agent_id = str(_attr(event, "agent_id", "AgentID", default="") or "")
                failed = bool(_attr(event, "failed", "Failed", default=False))
                if agent_id != "" and not failed:
                    kind_name = types.get(event_id, "")
                    if kind_name != "":
                        out[kind_name] = agent_id
    return out


roleAgentIDs = role_agent_ids


def write_deepseek_conversation_role_patch(root: str, roles: list[Any], workspace: bool) -> None:
    try:
        from hhcortex.runtime.conversation_assets import CONVERSATION_DEEPSEEK_ROLE_PATCH
    except Exception:
        CONVERSATION_DEEPSEEK_ROLE_PATCH = "home/.dsh/hhcortex-roles/patch.json"
    target = os.path.join(root, CONVERSATION_DEEPSEEK_ROLE_PATCH)
    if not roles:
        try:
            os.remove(target)
        except FileNotFoundError:
            pass
        return
    default_preset = "hhcortex-default"
    allowed = [default_preset]
    presets: list[dict[str, Any]] = [
        {
            "id": "agent-preset-registry",
            "name": "@deepseek-ai/dsh-agent-preset-registry",
            "config": {"default": default_preset},
        },
        {
            "id": "hhcortex-default-preset",
            "name": "@deepseek-ai/dsh-agent-preset",
            "config": {"id": default_preset, "plugins": []},
        },
    ]
    for item in roles:
        role = _role_of(item)
        name = role_subagent_name(str(_attr(role, "id", "ID", default="") or ""))
        allowed.append(name)
        instructions = subagent_role_prompt(
            role_agent_instructions(item, workspace) + role_skill_instructions(_item_skills(item), "")
        )
        if not workspace:
            instructions = _inert_cli_text(instructions)
        persona = {
            "name": "@deepseek-ai/dsh-persona",
            "config": {"prefix": instructions},
        }
        presets.append(
            {
                "id": "preset-" + name,
                "name": "@deepseek-ai/dsh-agent-preset",
                "config": {
                    "id": name,
                    "name": str(_attr(role, "name", "Name", default="") or ""),
                    "description": role_agent_description(role),
                    "plugins": [persona],
                },
            }
        )
    patch = _go_json(
        [
            {"insert": presets},
            {
                "id": "tool-subagent",
                "config": {
                    "provider": "spawn",
                    "toolName": "subagent",
                    "agentPreset": default_preset,
                    "allowedAgentPresets": allowed,
                },
            },
        ]
    )
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(patch)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass


def _handler_repo(handler: Any) -> Any:
    return getattr(handler, "repo", None) or getattr(handler, "store", None)


async def _repo_call(handler: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    repo = _handler_repo(handler)
    if repo is None:
        return default
    targets = [repo]
    for attr in ("catalog", "assistant"):
        sub = getattr(repo, attr, None)
        if sub is not None:
            targets.append(sub)
    for target in targets:
        for name in names:
            fn = getattr(target, name, None)
            if callable(fn):
                value = await gh.await_maybe(fn(*args))
                if value is not None:
                    return value
    return default


def _skill_id(skill: Any) -> str:
    return str(_attr(skill, "id", "ID", default="") or "")


def _skill_shared(skill: Any) -> bool:
    return bool(_attr(skill, "shared", "Shared", default=False))


def _skill_project_id(skill: Any) -> str:
    return str(_attr(skill, "project_id", "ProjectID", default="") or "")


def _skill_file_refs(skill: Any) -> list[Any]:
    return list(_attr(skill, "file_refs", "FileRefs", default=None) or [])


def _trim_skill_files(skill: Any) -> Any:
    try:
        cloned = copy.deepcopy(skill)
    except Exception:
        cloned = copy.copy(skill)
    if isinstance(cloned, dict):
        cloned["files"] = None
        cloned["fileRefs"] = None
    else:
        if hasattr(cloned, "files"):
            cloned.files = {}
        if hasattr(cloned, "file_refs"):
            cloned.file_refs = []
    return cloned


async def write_conversation_assets(
    handler: Any, root: str, req: Any, report_skill_links: Any = None
) -> None:
    try:
        from hhcortex.runtime.conversation_assets import (
            CONVERSATION_CURSOR_ROLE_PLUGIN,
            agent_cli_conversation_role_directory,
            remove_conversation_skill_links,
        )
    except Exception:
        CONVERSATION_CURSOR_ROLE_PLUGIN = "home/.cursor/hhcortex-roles"

        def remove_conversation_skill_links(_root: str) -> list[str]:
            return []

        def agent_cli_conversation_role_directory(_kind: str) -> str:
            return ""
    try:
        from hhcortex.runtime.skill_tree import write_inert_skill_tree, write_skill_tree
    except Exception:
        def write_inert_skill_tree(_path: str, _skills: list[Any], _files: dict[str, Any]) -> list[str]:
            return []

        write_skill_tree = write_inert_skill_tree

    removed = remove_conversation_skill_links(root)
    if removed and callable(report_skill_links):
        report_skill_links(removed)
    try:
        from .assistant_conversation_attachments import (
            write_conversation_attachments,
            write_conversation_issue_attachments,
        )
    except Exception:
        write_conversation_attachments = None  # type: ignore[assignment]
        write_conversation_issue_attachments = None  # type: ignore[assignment]
    if write_conversation_attachments is not None:
        await write_conversation_attachments(root, req)
    if write_conversation_issue_attachments is not None:
        await write_conversation_issue_attachments(root, _handler_repo(handler), req)

    skills: list[Any] = []
    files: dict[str, dict[str, bytes]] = {}
    seen: set[str] = set()

    def add(skill: Any, contents: Any) -> None:
        ident = _skill_id(skill)
        if ident in seen:
            return
        seen.add(ident)
        skills.append(skill)
        if contents:
            files[ident] = contents

    project = str(_req_get(req, "project_id", "ProjectID", default="") or "").strip()

    async def load(skill: Any) -> None:
        contents = None
        if _skill_file_refs(skill):
            contents = await _repo_call(
                handler, ("skill_file_contents", "SkillFileContents"), _skill_id(skill), default=None
            )
            if not isinstance(contents, dict):
                contents = None
        add(skill, contents)

    shared: list[Any] = []
    repo_skills = await _repo_call(handler, ("skills", "Skills"), default=None)
    for skill in repo_skills or []:
        if project != "" and _skill_project_id(skill) == project:
            await load(skill)
        elif _skill_shared(skill):
            shared.append(skill)
    for item in _req_get(req, "roles", "Roles", default=None) or []:
        skill_files = _item_skill_files(item)
        for skill in _item_skills(item):
            add(skill, skill_files.get(_skill_id(skill)))
    for skill in _req_get(req, "skills", "Skills", default=None) or []:
        await load(skill)
    shared.sort(key=_skill_id)
    for skill in shared:
        if _skill_id(skill) in seen:
            continue
        contents = None
        data = await _repo_call(
            handler,
            ("skill_file_content", "SkillFileContent"),
            _skill_id(skill),
            "SKILL.md",
            default=None,
        )
        if data is not None:
            if isinstance(data, str):
                data = data.encode("utf-8")
            contents = {"SKILL.md": bytes(data)}
        add(_trim_skill_files(skill), contents)

    model = str(_req_get(req, "model", "Model", default="") or "")
    engine, _ident = _assistant_model_engine(model)
    home = os.path.join(root, "home", _assistant_engine_config_dir(engine))
    if _is_agent_cli(engine):
        home = os.path.join(root, "home", ".agents")
    if engine == _AGENT_CLI_PI:
        home = os.path.join(root, "home", ".pi", "agent")
    if engine == _AGENT_CLI_ANTIGRAVITY:
        home = os.path.join(root, "home", ".gemini", "config")
    workspace_mode = bool(_req_get(req, "workspace_mode", "workspaceMode", default=False))
    writer = write_skill_tree if workspace_mode else write_inert_skill_tree
    writer(os.path.join(home, "skills"), skills, files)
    agents = os.path.join(home, "agents")
    role_provider = ""
    rel = agent_cli_conversation_role_directory(engine)
    if rel:
        agents = os.path.join(root, rel)
        role_provider = engine
    role_root = agents
    if engine == _AGENT_CLI_CURSOR:
        role_root = os.path.join(root, CONVERSATION_CURSOR_ROLE_PLUGIN)
    if os.path.lexists(role_root):
        if os.path.isdir(role_root) and not os.path.islink(role_root):
            shutil.rmtree(role_root)
        else:
            os.remove(role_root)
    roles = list(_req_get(req, "roles", "Roles", default=None) or [])
    if engine == _AGENT_CLI_DEEPSEEK:
        write_deepseek_conversation_role_patch(root, roles, workspace_mode)
        return
    if not roles:
        return
    os.makedirs(agents, mode=0o755, exist_ok=True)
    if engine == _AGENT_CLI_CURSOR:
        manifest = os.path.join(role_root, ".cursor-plugin", "plugin.json")
        os.makedirs(os.path.dirname(manifest), mode=0o755, exist_ok=True)
        with open(manifest, "wb") as handle:
            handle.write(b'{"name":"hhcortex-roles","description":"Conversation roles from HHCortex"}')
        try:
            os.chmod(manifest, 0o644)
        except OSError:
            pass
    for item in roles:
        role = _role_of(item)
        name = role_subagent_name(str(_attr(role, "id", "ID", default="") or ""))
        filename = name + ".md"
        if engine == "codex":
            filename = name + ".toml"
            body = codex_role_agent_file(item, workspace_mode)
        else:
            body = render_conversation_role_markdown(item, workspace_mode, role_provider).encode("utf-8")
        target = os.path.join(agents, filename)
        os.makedirs(os.path.dirname(target), mode=0o755, exist_ok=True)
        with open(target, "wb") as handle:
            handle.write(body)
        try:
            os.chmod(target, 0o644)
        except OSError:
            pass


async def collect_role_deliverables(
    handler: Any,
    ctx: Any,
    session: Any,
    dispatch_id: str,
    subagent: str,
    roles: list[Any],
) -> list[Any]:
    if session is None or dispatch_id == "" or subagent == "":
        return []
    run_id = ""
    getter = getattr(session, "workspace_run", None) or getattr(session, "workspaceRun", None)
    if callable(getter):
        run_id = str(getter() or "")
    elif hasattr(session, "workspace_run_id"):
        run_id = str(getattr(session, "workspace_run_id", "") or "")
    if run_id == "":
        return []
    role = None
    for item in roles or []:
        candidate = _role_of(item)
        if role_subagent_name(str(_attr(candidate, "id", "ID", default="") or "")) == subagent:
            role = candidate
            break
    if role is None:
        return []
    contracts = list(_attr(role, "artifact_outputs", "ArtifactOutputs", default=None) or [])
    if not contracts:
        return []
    try:
        from hhcortex.domain.models import AssistantActivityEvent
    except Exception:
        class AssistantActivityEvent:  # type: ignore[no-redef]
            def __init__(self, **kwargs: Any) -> None:
                for key, value in kwargs.items():
                    setattr(self, key, value)

    try:
        from .assistant_workspace import WORKSPACE_ATTACH_INTERNAL
    except Exception:
        WORKSPACE_ATTACH_INTERNAL = "workbench_workspace_attach"
    caller = getattr(handler, "call_main_bot_workspace", None) or getattr(
        handler, "callMainBotWorkspace", None
    )
    deliver_ctx = ctx
    if isinstance(deliver_ctx, dict):
        deliver_ctx = dict(deliver_ctx)
        deliver_ctx["roleDeliverable"] = True
    else:
        try:
            deliver_ctx.roleDeliverable = True
        except Exception:
            pass
    out: list[Any] = []
    for index, contract in enumerate(contracts):
        raw = str(_attr(contract, "path", "Path", default="") or "").strip().replace("\\", "/")
        raw = raw.removeprefix("./")
        rel = posixpath.normpath(raw) if raw else "."
        if rel in (".", "") or posixpath.isabs(rel) or rel.startswith(".."):
            continue
        required = bool(_attr(contract, "required", "Required", default=False))
        ident = f"deliverable-{dispatch_id}-{index}"
        err: Exception | None = None
        if callable(caller):
            try:
                await gh.await_maybe(caller(deliver_ctx, session, WORKSPACE_ATTACH_INTERNAL, {"path": rel}))
            except Exception as exc:
                err = exc
        else:
            err = RuntimeError("workspace gateway unavailable")
        if err is not None and not required:
            continue
        step = AssistantActivityEvent(
            kind="tool",
            id=ident,
            parent=dispatch_id,
            tool="交付物",
            detail=posixpath.basename(rel),
            text="已收集交付物 · " + rel,
        )
        done = AssistantActivityEvent(kind="toolDone", id=ident, parent=dispatch_id)
        if err is not None:
            step.text = "缺少必需交付物 · " + rel
            done.failed = True
        out.append(step)
        out.append(done)
    return out


class AssistantSubagentsMixin:
    """Conversation role subagent helpers attached to AssistantHandlers."""

    async def resolve_role_subagent(self, role: Any, project_id: str, user_id: int) -> RoleSubagent:
        return await resolve_role_subagent(self, role, project_id, user_id)

    async def write_conversation_assets(
        self, root: str, req: Any, report_skill_links: Any = None
    ) -> None:
        await write_conversation_assets(self, root, req, report_skill_links)

    async def collect_role_deliverables(
        self, ctx: Any, session: Any, dispatch_id: str, subagent: str, roles: list[Any]
    ) -> list[Any]:
        return await collect_role_deliverables(self, ctx, session, dispatch_id, subagent, roles)


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""


__all__ = [
    "ASSISTANT_MEMORY_TOOL",
    "SUBAGENT_BLOCKED_TOOLS",
    "SUBAGENT_CHAT_NOTES",
    "SUBAGENT_PLATFORM_MODE_TOOL",
    "SUBAGENT_WORKSPACE_NOTES",
    "SUBMIT_ASSISTANT_REPLY_TOOL",
    "AssistantSubagentsMixin",
    "RoleSubagent",
    "codex_role_agent_file",
    "collect_role_deliverables",
    "conversation_role_agent_file",
    "label_role_subagent",
    "register_routes",
    "render_conversation_role_markdown",
    "resolve_role_subagent",
    "roleAgentIDs",
    "roleSubagentName",
    "role_agent_description",
    "role_agent_file",
    "role_agent_ids",
    "role_agent_instructions",
    "role_skill_instructions",
    "role_subagent",
    "role_subagent_name",
    "subagent_role_prompt",
    "subagent_rules",
    "write_conversation_assets",
    "write_deepseek_conversation_role_patch",
]