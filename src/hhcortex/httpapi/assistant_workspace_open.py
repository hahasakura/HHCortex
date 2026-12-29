"""Conversation workspace binding and open schema."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from . import gin_helpers as gh
from .assistant_workspace_preview_service import AgentToolDescriptor

WORKSPACE_OPEN_TOOL_NAME = "workbench_workspace_open"
WORKSPACE_OPEN_SCHEMA = (
    '{"type":"object","properties":{"sandboxProfileId":{"type":"string","maxLength":128,"description":"运行环境'
    '（沙箱配置）id；用于新开或切回本对话在该环境自己的工作区，不填沿用当前工作区的环境（没有工作区时用会话设置、'
    'AI 助手设置里倾向的环境或 generic-docker）。传入 workspaceRunId 接入已有工作区/LOOP 时沿用原运行冻结的沙箱'
    '环境，不要传不同的 sandboxProfileId"},"workspaceRunId":{"type":"string","maxLength":128,"description":"可选：'
    '要直接接入的同项目 LOOP 运行 id（或本对话之前开过的工作区 id）。要求与当前对话在同一执行机器上：会直接绑定'
    '并操作该原工作区现场（包括未推送改动与中间产物，改完后也可回 LOOP 从后续节点重跑或继续；已回收工作区会自动'
    '恢复快照；传子 LOOP 时自动定位到父工作区）。日常继续当前工作区或只切换对话自身环境时不要传"}},'
    '"additionalProperties":false}'
)
WORKSPACE_OPEN_DESCRIPTION = (
    "进入工作区模式：在指定的运行环境（沙箱配置）里打开本对话的工作区，或直接接入某次同项目 LOOP 运行的原工作区，"
    "之后用 CLI 原生的文件、补丁和命令工具工作。需要看代码、改代码、跑命令、构建、访问 GitHub 或 GitLab"
    "（查 PR/MR、开 PR/MR、合并、评论等）时调用。新开的普通工作区是空白可写目录，可以直接创建文件、运行命令和预览。"
    "涉及已有仓库时，自行 git clone、建分支、提交、推送并开 PR/MR。若要在普通新对话里接着某次历史/暂停 LOOP 的原工作区"
    "现场干活（保留未推送改动与产物，且支持之后回原 LOOP 重跑节点或继续），传 workspaceRunId 直接接入（需与当前对话在"
    "同一执行机器，已回收的快照会自动恢复；删除本对话不会删除借用的 LOOP 工作区）。平台已按本轮发言人的个人凭证配置好 "
    "Git（已配置主机的 HTTPS 自动认证，SSH 用个人 SSH 密钥），gh 和 glab 会按仓库所在主机拿到令牌，环境里没有时可以自己安装；"
    "其他 API 需要令牌时用 git credential fill 按主机获取。不要打印、回显或写入任何令牌。一个对话同一时间只有一个活动工作区："
    "不传参数或传相同环境时继续用当前工作区，传不同的 sandboxProfileId 就切换过去；切走的工作区解绑，空闲时保存快照后回收。"
    "返回 handoff=true 时只回复一句「好的。」结束本阶段，平台会在工作区里续接同一原生会话。项目对话中开好的 GitHub PR 或 "
    "GitLab MR 由平台在本轮结束时自动登记到需求并跟踪合入。子 Agent 不能调用本工具。"
)
ASSISTANT_WORKSPACE_FALLBACK_PROMPT = (
    "工作区启动失败。本轮请用平台工具继续处理用户请求，如实说明仍需工作区的步骤。后续轮次有需要时可重新打开工作区。"
)
WORKSPACE_REPOSITORY_INLINE_BYTES = 32 << 10
SANDBOX_DRIVER_DOCKER = "docker"
SANDBOX_DRIVER_NATIVE = "native"


def _truncate_runes(value: str, limit: int) -> str:
    try:
        from hhcortex.domain._util import truncate_runes

        return truncate_runes(value, limit)
    except Exception:
        return value[:limit]


def _get(obj: Any, *names: str, default: Any = "") -> Any:
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _lang_text(lang: Any, zh: str, en: str) -> str:
    if isinstance(lang, str):
        return en if lang == "en" else zh
    if lang is None:
        return zh
    fn = getattr(lang, "text", None) or getattr(lang, "Text", None)
    if callable(fn):
        try:
            return fn(zh, en)
        except Exception:
            return zh
    return zh


def _go_json(value: Any) -> str:
    import json

    out = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return out.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def workspace_open_descriptor() -> AgentToolDescriptor:
    return AgentToolDescriptor(
        name=WORKSPACE_OPEN_TOOL_NAME,
        description=WORKSPACE_OPEN_DESCRIPTION,
        input_schema=WORKSPACE_OPEN_SCHEMA,
        kind="workspace",
    )


def _run_is_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_workspace

        return bool(run_is_workspace(run))
    except Exception:
        kind = str(_get(run, "kind", "Kind", default=""))
        return kind in {"workspace", "conversation_workspace"}


def _run_is_personal_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_personal_workspace

        return bool(run_is_personal_workspace(run))
    except Exception:
        return bool(_get(run, "personal_workspace", "PersonalWorkspace", default=False))


def _terminal_run_status(status: str) -> bool:
    try:
        from hhcortex.domain.run_eval import terminal_run_status

        return bool(terminal_run_status(status))
    except Exception:
        return (status or "").strip() in {
            "completed",
            "failed",
            "cancelled",
            "canceled",
            "skipped",
            "timed_out",
            "timeout",
            "rejected",
        }


def _run_historical_group(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_historical_group

        return bool(run_historical_group(run))
    except Exception:
        return bool(_get(run, "historical_group", "HistoricalGroup", default=False))


def _execution(run: Any) -> Any:
    return _get(run, "execution_context", "ExecutionContext", default=None)


def own_workspace_run_ids(conv: Any) -> list[str]:
    ids = list(_get(conv, "own_workspace_run_ids", "OwnWorkspaceRunIDs", default=[]) or [])
    bound = str(_get(conv, "workspace_run_id", "WorkspaceRunID", default="") or "")
    if bound and bound not in ids:
        ids.append(bound)
    return [str(item) for item in ids]


def borrowable_sop_run(run: Any, project_id: str) -> bool:
    if not project_id or not _get(run, "id", "ID", default=""):
        return False
    if _run_is_workspace(run) or _run_historical_group(run):
        return False
    execution = _execution(run)
    if _get(execution, "parent_run_id", "ParentRunID", default=""):
        return False
    return str(_get(execution, "project_id", "ProjectID", default="")) == project_id


def conversation_may_bind(conv: Any, run: Any, project_id: str) -> bool:
    execution = _execution(run)
    if _run_is_personal_workspace(run):
        conv_project = str(_get(conv, "project_id", "ProjectID", default="") or "")
        conv_shared = bool(_get(conv, "shared", "Shared", default=False))
        conv_run = str(_get(conv, "run_id", "RunID", default="") or "")
        conv_user = int(_get(conv, "user_id", "UserID", default=0) or 0)
        responsible = int(_get(execution, "responsible_user_id", "ResponsibleUserID", default=0) or 0)
        if conv_project or conv_shared or conv_run or conv_user <= 0 or conv_user != responsible:
            return False
    if _run_is_workspace(run):
        status = str(_get(run, "status", "Status", default=""))
        return (
            str(_get(execution, "project_id", "ProjectID", default="")) == project_id
            and not _terminal_run_status(status)
            and str(_get(run, "id", "ID", default="")) in own_workspace_run_ids(conv)
        )
    return borrowable_sop_run(run, project_id)


def conversation_sandbox_kind(profile: Any) -> str:
    driver = str(_get(profile, "driver", "Driver", default="") or "").strip()
    if driver in {"", SANDBOX_DRIVER_DOCKER}:
        return SANDBOX_DRIVER_DOCKER
    return SANDBOX_DRIVER_NATIVE


async def _repo_call(store: Any, names: tuple[str, ...], *args: Any) -> Any:
    if store is None:
        return None
    for name in names:
        fn = getattr(store, name, None)
        if callable(fn):
            return await gh.await_maybe(fn(*args))
    return None


async def conversation_sandbox_choices(handlers: Any, session: Any) -> tuple[list[Any], str]:
    store = getattr(handlers, "repo", None) or getattr(handlers, "store", None)
    project_id = str(_get(session, "project_id", "ProjectID", default="") or "")
    choices = list(await _repo_call(store, ("conversation_sandboxes", "ConversationSandboxes"), project_id) or [])
    native_available = None
    try:
        from hhcortex import runtime

        native_available = getattr(runtime, "NativeSandboxAvailable", None)
    except Exception:
        native_available = None
    runner_id = str(_get(session, "execution_runner_id", "ExecutionRunnerID", default="") or "")
    if runner_id:
        runner = await _repo_call(store, ("runner", "Runner"), runner_id)
        if runner is not None:
            attr = _get(runner, "supports_native_sandbox", "SupportsNativeSandbox", default=None)
            if callable(attr):
                native_available = attr
            elif attr is not None:
                native_available = (lambda _driver, _value=bool(attr): _value)
    filtered: list[Any] = []
    for profile in choices:
        if conversation_sandbox_kind(profile) == SANDBOX_DRIVER_NATIVE and native_available is not None:
            try:
                available = bool(native_available(_get(profile, "driver", "Driver", default="")))
            except Exception:
                available = False
            if not available:
                continue
        filtered.append(profile)
    choices = filtered
    prefs = await _repo_call(
        store,
        ("assistant_preferences", "AssistantPreferences"),
        int(_get(session, "user_id", "UserID", default=0) or 0),
    )
    prefer = str(_get(prefs, "workspace_driver", "WorkspaceDriver", default="") or "")
    if not prefer:
        return choices, ""

    def _rank(profile: Any) -> int:
        if conversation_sandbox_kind(profile) != prefer:
            return 2
        if str(_get(profile, "id", "ID", default="")) == "generic-docker":
            return 0
        return 1

    ranked = sorted(enumerate(choices), key=lambda item: (_rank(item[1]), item[0]))
    choices = [item[1] for item in ranked]
    if not choices or _rank(choices[0]) == 2:
        return choices, ""
    return choices, str(_get(choices[0], "id", "ID", default="") or "")


def workspace_sandbox_guide(choices: list[Any], preferred: str) -> str:
    for profile in choices:
        if str(_get(profile, "id", "ID", default="")) != preferred:
            continue
        if conversation_sandbox_kind(profile) == SANDBOX_DRIVER_NATIVE:
            return (
                "用户在 AI 助手设置里倾向 native 沙箱（执行机器上的系统轻量隔离，使用执行机器已装的工具链）："
                f"新开工作区且没有特殊要求时用 {preferred}，任务需要的语言或工具链只有其他环境具备时再换"
            )
        return (
            f"用户在 AI 助手设置里倾向 Docker 沙箱：新开工作区且没有特殊要求时用 {preferred}，"
            "任务需要的语言或工具链只有其他环境具备时再换"
        )
    return "按要做的事需要的语言、工具链选择，拿不准用 generic-docker"


def project_repositories(all_repositories: list[Any], project_id: str) -> list[Any]:
    return [
        repo
        for repo in (all_repositories or [])
        if str(_get(repo, "project_id", "ProjectID", default="")) == project_id
    ]


def workspace_repository_url(raw: str) -> str:
    base = (raw or "").strip()
    separator = base.find("://")
    if separator < 0:
        return base
    try:
        prefix = urlsplit(base[: separator + 3])
    except ValueError:
        return base
    if not prefix.scheme:
        return base
    if prefix.scheme != "file":
        cut = len(base)
        for ch in ("?", "#"):
            index = base.find(ch)
            if index >= 0 and index < cut:
                cut = index
        base = base[:cut]
    try:
        urlsplit(base)
    except ValueError:
        return ""
    try:
        from hhcortex.domain.project import strip_url_credentials

        return strip_url_credentials(base)
    except Exception:
        parsed = urlsplit(base)
        if parsed.username is None and parsed.password is None:
            return base
        host = parsed.hostname or ""
        netloc = host + (f":{parsed.port}" if parsed.port else "")
        return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def project_repository_hints(all_repositories: list[Any], project_id: str, default_repository_id: str) -> list[Any]:
    repositories = project_repositories(all_repositories, project_id)
    hints: list[Any] = []
    for repo in repositories:
        repo_id = str(_get(repo, "id", "ID", default="") or "")
        name = str(_get(repo, "name", "Name", default="") or "")
        clone_url = workspace_repository_url(str(_get(repo, "clone_url", "CloneURL", default="") or ""))
        hint = {
            "id": repo_id,
            "name": name,
        }
        if clone_url:
            hint["cloneUrl"] = clone_url
        elif str(_get(repo, "web_url", "WebURL", default="") or ""):
            hint["webUrl"] = workspace_repository_url(str(_get(repo, "web_url", "WebURL", default="") or ""))
        default_branch = str(_get(repo, "default_branch", "DefaultBranch", default="") or "").strip()
        if default_branch:
            hint["defaultBranch"] = default_branch
        if default_repository_id and repo_id == default_repository_id:
            hint["projectDefault"] = True
        hints.append(hint)
    hints.sort(key=lambda item: (item["name"], item["id"]))
    return hints


async def workspace_repository_hints(store: Any, project_id: str) -> list[Any]:
    project = await _repo_call(store, ("project", "Project"), project_id)
    if project is None:
        projects = getattr(store, "projects", None)
        if projects is not None:
            project = await _repo_call(projects, ("project", "Project"), project_id)
    default_id = str(_get(project, "default_repository_id", "DefaultRepositoryID", default="") or "").strip()
    all_repositories = None
    repositories_fn = getattr(store, "repositories", None) or getattr(store, "Repositories", None)
    if callable(repositories_fn):
        result = repositories_fn()
        if hasattr(result, "__await__"):
            result = await result
        all_repositories = result
    if all_repositories is None:
        repos = getattr(store, "catalog", None)
        if repos is not None:
            fn = getattr(repos, "repositories", None)
            if callable(fn):
                all_repositories = await gh.await_maybe(fn())
    return project_repository_hints(list(all_repositories or []), project_id, default_id)


@dataclass
class WorkspaceOpenChoice:
    sandbox_id: str = ""
    workspace_run_id: str = ""

    @property
    def SandboxID(self) -> str:
        return self.sandbox_id

    @property
    def WorkspaceRunID(self) -> str:
        return self.workspace_run_id


def parse_workspace_open_choice(args: Any) -> WorkspaceOpenChoice:
    args = args or {}
    for key in args.keys():
        if key not in {"sandboxProfileId", "workspaceRunId"}:
            raise ValueError(
                "workbench_workspace_open 只接收 sandboxProfileId 和可选的 workspaceRunId："
                "普通工作区不再预先检出仓库或分支，进入工作区后自己 git clone / checkout"
                f"（收到多余参数 {key}）"
            )

    def _read_string(key: str) -> str:
        if key not in args or args[key] is None:
            return ""
        value = args[key]
        if not isinstance(value, str):
            raise ValueError(f"{key} 必须是字符串")
        return value.strip()

    return WorkspaceOpenChoice(
        sandbox_id=_read_string("sandboxProfileId"),
        workspace_run_id=_read_string("workspaceRunId"),
    )


def truncate_json_for_tool(raw: str, limit: int) -> str:
    if len(raw.encode("utf-8")) <= limit:
        return raw
    return _go_json({"truncated": True, "preview": _truncate_runes(raw, limit)})


def repository_run_context(repository: Any) -> Any:
    try:
        from hhcortex.domain.models import RepositoryContext

        return RepositoryContext(
            repository_id=str(_get(repository, "id", "ID", default="") or ""),
            provider=str(_get(repository, "provider", "Provider", default="") or ""),
            name=str(_get(repository, "name", "Name", default="") or ""),
            gongfeng_project_id=str(_get(repository, "gongfeng_project_id", "GongfengProjectID", default="") or ""),
            web_url=str(_get(repository, "web_url", "WebURL", default="") or ""),
            clone_url=str(_get(repository, "clone_url", "CloneURL", default="") or ""),
            base_branch=str(_get(repository, "default_branch", "DefaultBranch", default="") or ""),
            default_branch=str(_get(repository, "default_branch", "DefaultBranch", default="") or ""),
            local_path=str(_get(repository, "local_path", "LocalPath", default="") or ""),
            pipeline_project_id=str(_get(repository, "pipeline_project_id", "PipelineProjectID", default="") or ""),
            pipeline_def_id=str(_get(repository, "pipeline_def_id", "PipelineDefID", default="") or ""),
            pipeline_url_pattern=str(
                _get(repository, "pipeline_url_pattern", "PipelineURLPattern", default="") or ""
            ),
        )
    except Exception:
        return {
            "repositoryId": _get(repository, "id", "ID", default=""),
            "provider": _get(repository, "provider", "Provider", default=""),
            "name": _get(repository, "name", "Name", default=""),
            "gongfengProjectId": _get(repository, "gongfeng_project_id", "GongfengProjectID", default=""),
            "webUrl": _get(repository, "web_url", "WebURL", default=""),
            "cloneUrl": _get(repository, "clone_url", "CloneURL", default=""),
            "baseBranch": _get(repository, "default_branch", "DefaultBranch", default=""),
            "defaultBranch": _get(repository, "default_branch", "DefaultBranch", default=""),
            "localPath": _get(repository, "local_path", "LocalPath", default=""),
            "pipelineProjectId": _get(repository, "pipeline_project_id", "PipelineProjectID", default=""),
            "pipelineDefId": _get(repository, "pipeline_def_id", "PipelineDefID", default=""),
            "pipelineUrlPattern": _get(repository, "pipeline_url_pattern", "PipelineURLPattern", default=""),
        }


@dataclass
class ConversationWorkspaceBinding:
    run: Any = None
    reused: bool = False
    created: bool = False
    previous: str = ""
    checkpoint_error: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class WorkspaceRunTarget:
    run: Any

    @property
    def Run(self) -> Any:
        return self.run


def _run_state(store: Any, run_id: str) -> Any:
    if store is None or not run_id:
        return None
    runs = getattr(store, "runs", None)
    if runs is None:
        runs = store
    for name in ("run_state", "RunState", "run", "get_run"):
        fn = getattr(runs, name, None)
        if callable(fn):
            return fn(run_id)
    return None


async def _async_run_state(store: Any, run_id: str) -> Any:
    return await gh.await_maybe(_run_state(store, run_id))


class AssistantWorkspaceOpenMixin:
    """Conversation workspace opening helpers attached to AssistantHandlers."""

    async def workspace_open_descriptor_for(self, session: Any) -> AgentToolDescriptor:
        descriptor = workspace_open_descriptor()
        parts: list[str] = [descriptor.description]
        fixed = str(_get(session, "sandbox_profile_id", "SandboxProfileID", default="") or "").strip()
        if fixed:
            parts.append(f"\n\n用户已在高级设置中指定运行环境 {fixed}，不要填 sandboxProfileId。")
        else:
            choices, preferred = await conversation_sandbox_choices(self, session)
            parts.append(f"\n\n可选运行环境（sandboxProfileId，{workspace_sandbox_guide(choices, preferred)}）：")
            for profile in choices:
                name = str(_get(profile, "name", "Name", default="") or "")
                driver = str(_get(profile, "driver", "Driver", default="") or "")
                if driver and driver != SANDBOX_DRIVER_DOCKER:
                    name += f"，{driver} 沙箱"
                toolchain = str(_get(profile, "toolchain", "Toolchain", default="") or "").strip()
                if toolchain:
                    name += " · " + toolchain
                parts.append(f"\n- {_get(profile, 'id', 'ID', default='')}：{_truncate_runes(name, 80)}")
        project_id = str(_get(session, "project_id", "ProjectID", default="") or "")
        if not project_id:
            parts.append("\n\n个人对话可直接打开可写工作区，使用共享运行环境。workspaceRunId 只可切回本对话开过的工作区。")
        else:
            store = getattr(self, "repo", None) or getattr(self, "store", None)
            repos = await workspace_repository_hints(store, project_id)
            if repos:
                catalog = _go_json(repos)
                if len(catalog) <= WORKSPACE_REPOSITORY_INLINE_BYTES:
                    parts.append("\n\n当前项目登记的仓库（JSON 数据，供 git clone 参考）\n" + catalog)
                else:
                    parts.append("\n\n进入工作区后可以读取完整的项目仓库清单。")
        return AgentToolDescriptor(
            name=descriptor.name,
            description="".join(parts),
            input_schema=descriptor.input_schema,
            kind=descriptor.kind,
        )

    async def resolve_workspace_run_target(self, conv: Any, project_id: str, target_id: str) -> Any:
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        run = await _async_run_state(store, target_id)
        if not project_id:
            if run is None or not _run_is_personal_workspace(run) or not conversation_may_bind(conv, run, project_id):
                raise RuntimeError(f"工作区 {target_id} 不存在或不属于当前个人对话")
            return run
        execution = _execution(run) if run is not None else None
        if run is None or str(_get(execution, "project_id", "ProjectID", default="")) != project_id:
            raise RuntimeError(f"工作区或运行 {target_id} 不存在或不属于当前项目")
        if not _run_is_workspace(run):
            canonical_id = ""
            try:
                from hhcortex.engine import workspace_run_id

                canonical_id = str(workspace_run_id(run) or "")
            except Exception:
                canonical_id = str(_get(run, "workspace_run_id", "WorkspaceRunID", default="") or "")
            run_id = str(_get(run, "id", "ID", default=""))
            if canonical_id and canonical_id != run_id:
                parent = await _async_run_state(store, canonical_id)
                if parent is not None and _run_is_workspace(parent) and conversation_may_bind(conv, parent, project_id):
                    return parent
                if parent is None or not borrowable_sop_run(parent, project_id):
                    raise RuntimeError(f"子 LOOP {run_id} 所属父工作区 {canonical_id} 不属于当前项目或不可接入")
                run = parent
            if _run_historical_group(run):
                raise RuntimeError(f"运行 {run_id} 是历史团队协作记录，不支持直接接入工作区")
            if not borrowable_sop_run(run, project_id):
                raise RuntimeError(f"运行 {run_id} 不能作为当前对话的工作区")
            return run
        status = str(_get(run, "status", "Status", default="") or "")
        if _terminal_run_status(status):
            raise RuntimeError(f"工作区 {_get(run, 'id', 'ID', default='')} 已结束（{status}），无法再打开")
        run_id = str(_get(run, "id", "ID", default=""))
        if run_id not in own_workspace_run_ids(conv):
            raise RuntimeError(
                f"工作区 {run_id} 属于其他对话的私有工作区，不能直接共用；如需基于其中的代码继续开发，"
                "请进入本对话工作区后自行 git clone 并 checkout 对应分支"
            )
        return run

    async def workspace_execution_runner(self, run: Any) -> str:
        execution = _execution(run)
        mode = str(_get(execution, "execution_mode", "ExecutionMode", default="") or "").strip()
        if not mode:
            engine = getattr(self, "engine", None)
            if engine is not None:
                for name in ("run_execution_runner", "RunExecutionRunner"):
                    fn = getattr(engine, name, None)
                    if callable(fn):
                        return str(await gh.await_maybe(fn(run)) or "")
        return str(_get(execution, "execution_runner_id", "ExecutionRunnerID", default="") or "").strip()

    async def execution_machine_label(self, runner_id: str) -> str:
        runner_id = (runner_id or "").strip()
        if not runner_id:
            return "平台内置环境（cloud）"
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        runner = await _repo_call(store, ("runner", "Runner"), runner_id)
        if runner is not None:
            name = str(_get(runner, "name", "Name", default="") or "").strip()
            if name and name != runner_id:
                return f"执行机器 {name}（{runner_id}）"
        return f"执行机器 {runner_id}"

    async def workspace_sandbox_ids_match(self, a: str, b: str) -> bool:
        if a == b:
            return True
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        for ident in (a, b):
            reserved = await _repo_call(store, ("is_reserved_sandbox_id", "IsReservedSandboxID"), ident)
            if not reserved:
                return False
        return True

    async def bind_conversation_workspace(self, ctx: Any, session: Any, choice: WorkspaceOpenChoice) -> ConversationWorkspaceBinding:
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        project_id = str(_get(session, "project_id", "ProjectID", default="") or "")
        chat_owner = int(_get(session, "chat_owner_id", "ChatOwnerID", default=0) or 0)
        chat_session = str(_get(session, "chat_session_id", "ChatSessionID", default="") or "")
        conv = None
        assistant = getattr(store, "assistant", None)
        if assistant is not None:
            conv = await gh.await_maybe(assistant.assistant_session(chat_owner, chat_session))
        user = _get(session, "user", "User", default=None)
        user_id = int(_get(session, "user_id", "UserID", default=0) or 0)
        from .assistant_workspace import can_open_conversation_workspace

        if not project_id:
            if (
                not can_open_conversation_workspace(session)
                or int(_get(user, "id", "ID", default=0) or 0) != user_id
                or conv is None
                or str(_get(conv, "project_id", "ProjectID", default="") or "") != ""
                or bool(_get(conv, "shared", "Shared", default=False))
                or str(_get(conv, "run_id", "RunID", default="") or "") != ""
            ):
                raise RuntimeError("该工具不在当前场景的允许列表中")
        elif await _repo_call(store, ("project", "Project"), project_id) is None:
            raise RuntimeError("项目不存在")
        binding = ConversationWorkspaceBinding()
        current_workspace_run = str(_get(session, "workspace_run_id", "workspaceRunID", default="") or "")
        if choice.workspace_run_id:
            target = await self.resolve_workspace_run_target(conv, project_id, choice.workspace_run_id)
            target_sandbox = str(
                _get(_get(target, "workflow_snapshot", "WorkflowSnapshot", default=None), "sandbox_profile_id", "SandboxProfileID", default="")
                or ""
            )
            if (
                choice.sandbox_id
                and target_sandbox
                and not await self.workspace_sandbox_ids_match(choice.sandbox_id, target_sandbox)
            ):
                raise RuntimeError(
                    f"接入已有工作区 {_get(target, 'id', 'ID', default='')} 时沿用其原本冻结的沙箱环境 {target_sandbox}，"
                    f"不能同时切换到 {choice.sandbox_id}"
                )
            binding.run = target
        else:
            wanted = str(_get(session, "sandbox_profile_id", "SandboxProfileID", default="") or "").strip()
            if not wanted:
                wanted = choice.sandbox_id
            reuse = False
            if current_workspace_run:
                run = await _async_run_state(store, current_workspace_run)
                run_sandbox = str(
                    _get(_get(run, "workflow_snapshot", "WorkflowSnapshot", default=None), "sandbox_profile_id", "SandboxProfileID", default="")
                    or ""
                )
                if (
                    run is not None
                    and conversation_may_bind(conv, run, project_id)
                    and (
                        not wanted
                        or await self.workspace_sandbox_ids_match(wanted, run_sandbox)
                        or (not _run_is_workspace(run) and choice.sandbox_id == "")
                    )
                ):
                    binding.run, reuse = run, True
            if not reuse and not wanted:
                _, wanted = await conversation_sandbox_choices(self, session)
            if not reuse and wanted:
                own = own_workspace_run_ids(conv)
                for run_id in reversed(own):
                    run = await _async_run_state(store, run_id)
                    run_sandbox = str(
                        _get(_get(run, "workflow_snapshot", "WorkflowSnapshot", default=None), "sandbox_profile_id", "SandboxProfileID", default="")
                        or ""
                    )
                    if (
                        run is not None
                        and conversation_may_bind(conv, run, project_id)
                        and await self.workspace_sandbox_ids_match(wanted, run_sandbox)
                    ):
                        binding.run, reuse = run, True
                        break
            if not reuse:
                binding.run = await self.start_conversation_workspace(session, conv, wanted)
                binding.created = True
        if not _run_is_workspace(binding.run):
            writer = getattr(self, "speaker_project_writer", None) or getattr(self, "speakerProjectWriter", None)
            if callable(writer):
                allowed = bool(await gh.await_maybe(writer(project_id, user, user_id)))
            else:
                from . import project_access as pa

                allowed = await pa.speaker_project_writer(store, project_id, user, user_id)
            if not allowed:
                raise RuntimeError(
                    f"只读成员不能接入或进入 LOOP 运行 {_get(binding.run, 'id', 'ID', default='')} 的工作区："
                    "工作区写入需要项目成员、项目 Owner 或平台管理员权限"
                )
        run_runner = await self.workspace_execution_runner(binding.run)
        conv_execution = _get(conv, "execution", "Execution", default=None)
        if callable(conv_execution):
            conv_execution = conv_execution()
        conv_runner = str(_get(conv_execution, "runner_id", "RunnerID", default="") or "")
        if run_runner != conv_runner:
            src_machine = await self.execution_machine_label(run_runner)
            conv_machine = await self.execution_machine_label(conv_runner)
            raise RuntimeError(
                f"工作区 {_get(binding.run, 'id', 'ID', default='')} 位于{src_machine}，与当前对话绑定的{conv_machine}不在同一执行机器上；"
                f"如需直接操作该工作区，请在「{src_machine}」下新建对话后再接入"
            )
        snapshot = _get(
            _get(binding.run, "workflow_snapshot", "WorkflowSnapshot", default=None),
            "sandbox_snapshot",
            "SandboxSnapshot",
            default=None,
        )
        if snapshot is not None:
            profile = _get(snapshot, "profile", "Profile", default=None)
            driver = str(_get(profile, "driver", "Driver", default="") or "")
            if driver not in {"", "docker", "native"}:
                raise RuntimeError(
                    f"对话工作区只支持 Docker 或 native 沙箱（工作区 {_get(binding.run, 'id', 'ID', default='')} "
                    f"使用的是 {driver}）"
                )
        if str(_get(binding.run, "id", "ID", default="")) == current_workspace_run:
            binding.reused = True
            return binding
        turn = _get(session, "workspace_turn", "workspaceTurn", default=None)
        if turn is not None:
            err = await gh.await_maybe(turn.checkpoint(ctx))
            if err is not None:
                if "本轮对话已结束" in str(err):
                    if binding.created:
                        await self.cancel_unprepared_conversation_workspace(str(_get(binding.run, "id", "ID", default="")))
                    raise RuntimeError(str(err)) from err
                binding.checkpoint_error = str(err)
        binding.previous = current_workspace_run
        run_id = str(_get(binding.run, "id", "ID", default=""))
        setter = getattr(assistant, "set_assistant_session_workspace_run", None) if assistant is not None else None
        if callable(setter):
            try:
                await gh.await_maybe(
                    setter(chat_owner, chat_session, project_id, run_id, _run_is_workspace(binding.run))
                )
            except Exception as exc:
                if binding.created:
                    await self.cancel_unprepared_conversation_workspace(run_id)
                raise RuntimeError(f"保存对话工作区绑定失败：{exc}") from exc
        try:
            session.workspace_run_id = run_id
        except Exception:
            session.workspaceRunID = run_id
        engine = getattr(self, "engine", None)
        if binding.previous and engine is not None:
            releaser = getattr(engine, "release_conversation_workspace", None) or getattr(
                engine, "ReleaseConversationWorkspace", None
            )
            if callable(releaser):
                try:
                    await gh.await_maybe(releaser(binding.previous))
                except Exception:
                    pass
        return binding

    async def cancel_unprepared_conversation_workspace(self, run_id: str) -> None:
        engine = getattr(self, "engine", None)
        if engine is None:
            return
        for names in (("cancel", "Cancel"), ("release_conversation_workspace", "ReleaseConversationWorkspace")):
            for name in names:
                fn = getattr(engine, name, None)
                if callable(fn):
                    try:
                        await gh.await_maybe(fn(run_id))
                    except Exception:
                        pass
                    break

    async def start_conversation_workspace(self, session: Any, conv: Any, sandbox_id: str) -> Any:
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        project_id = str(_get(session, "project_id", "ProjectID", default="") or "")
        sandbox = await _repo_call(store, ("resolve_conversation_sandbox", "ResolveConversationSandbox"), project_id, sandbox_id)
        if sandbox is None:
            raise RuntimeError("运行环境不存在")
        engine = getattr(self, "engine", None)
        if engine is None:
            raise RuntimeError("执行引擎不可用")
        title = "对话工作区：" + _truncate_runes(str(_get(sandbox, "name", "Name", default="") or ""), 80)
        conv_execution = _get(conv, "execution", "Execution", default=None)
        if callable(conv_execution):
            conv_execution = conv_execution()
        pool = str(_get(conv_execution, "pool", "Pool", default="") or "")
        runner_id = str(_get(conv_execution, "runner_id", "RunnerID", default="") or "")
        telemetry = {
            "projectId": project_id,
            "responsibleUserId": int(_get(session, "user_id", "UserID", default=0) or 0),
            "executionPinned": True,
            "executionMode": pool,
            "executionRunnerId": runner_id,
        }
        for name in ("start_conversation_workspace", "StartConversationWorkspace"):
            fn = getattr(engine, name, None)
            if callable(fn):
                return await gh.await_maybe(fn(title, telemetry, _get(sandbox, "id", "ID", default="")))
        raise TypeError("StartConversationWorkspace unavailable")

    async def rollback_conversation_workspace_binding(
        self, ctx: Any, session: Any, bound: Any
    ) -> tuple[str, BaseException | None]:
        from .assistant_workspace import _lock_operation

        release_ops = _lock_operation(session)
        try:
            ws_lock = getattr(session, "_workspace_lock", None)
            if ws_lock is not None:
                ws_lock.acquire()
            try:
                run = _get(bound, "run", "Run", default=None)
                run_id = str(_get(run, "id", "ID", default="") or "")
                if bool(_get(bound, "created", "Created", default=False)):
                    await self.cancel_unprepared_conversation_workspace(run_id)
                store = getattr(self, "repo", None) or getattr(self, "store", None)
                assistant = getattr(store, "assistant", None) if store is not None else None
                rollback = getattr(assistant, "rollback_assistant_session_workspace_run", None)
                if not callable(rollback):
                    rollback = getattr(assistant, "RollbackAssistantSessionWorkspaceRun", None)
                if not callable(rollback):
                    return "", RuntimeError("回滚对话工作区绑定不可用")
                try:
                    active = await gh.await_maybe(
                        rollback(
                            int(_get(session, "chat_owner_id", "ChatOwnerID", default=0) or 0),
                            str(_get(session, "chat_session_id", "ChatSessionID", default="") or ""),
                            str(_get(session, "project_id", "ProjectID", default="") or ""),
                            run_id,
                            str(_get(bound, "previous", "Previous", default="") or ""),
                            bool(_get(bound, "created", "Created", default=False)),
                        )
                    )
                except Exception as exc:
                    return "", exc
                turn = _get(session, "workspace_turn", "workspaceTurn", default=None)
                if turn is not None and str(
                    _get(session, "workspace_run_id", "workspaceRunID", default="") or ""
                ) == run_id:
                    try:
                        err = await gh.await_maybe(turn.checkpoint(ctx))
                        if err is not None and "本轮对话已结束" not in str(err):
                            import logging

                            logging.getLogger(__name__).warning(
                                "release failed workspace lease session=%s run=%s: %s",
                                _get(session, "chat_session_id", "ChatSessionID", default=""),
                                run_id,
                                err,
                            )
                    except Exception as exc:
                        if "本轮对话已结束" not in str(exc):
                            import logging

                            logging.getLogger(__name__).warning(
                                "release failed workspace lease session=%s run=%s: %s",
                                _get(session, "chat_session_id", "ChatSessionID", default=""),
                                run_id,
                                exc,
                            )
                try:
                    session.workspace_run_id = str(active or "")
                except Exception:
                    session.workspaceRunID = str(active or "")
                return str(active or ""), None
            finally:
                if ws_lock is not None:
                    ws_lock.release()
        finally:
            if callable(release_ops):
                release_ops()

    async def open_task_workspace(self, session: Any) -> str:
        try:
            from .agent_tool_catalog import ERR_AGENT_TOOL_FORBIDDEN
        except Exception:
            ERR_AGENT_TOOL_FORBIDDEN = "该工具不在当前场景的允许列表中"
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        run_id = str(_get(session, "run_id", "RunID", default="") or "")
        run = await _async_run_state(store, run_id)
        project_id = str(_get(session, "project_id", "ProjectID", default="") or "")
        if (
            run is None
            or _run_is_personal_workspace(run)
            or str(_get(_execution(run), "project_id", "ProjectID", default="")) != project_id
        ):
            raise RuntimeError(ERR_AGENT_TOOL_FORBIDDEN)
        from .assistant_workspace_sop_notice import sop_stopped

        if not _run_is_workspace(run) and not sop_stopped(run):
            raise RuntimeError(
                f"LOOP 运行 {_get(run, 'id', 'ID', default='')}（{_get(run, 'status', 'Status', default='')}）执行中，"
                "工作区只读：先暂停（runs_pause）或取消（runs_cancel）后再进入工作区"
            )
        _request_mode(session, "workspace")
        return _go_json({"runId": run_id, "handoff": True, "notice": "进入任务工作区。" + _handoff_notice()})

    async def open_conversation_workspace(self, ctx: Any, session: Any, args: dict[str, Any]) -> str:
        if bool(_get(session, "workspace_start_failed", "workspaceStartFailed", default=False)):
            raise RuntimeError(ASSISTANT_WORKSPACE_FALLBACK_PROMPT)
        choice = parse_workspace_open_choice(args)
        run_id = str(_get(session, "run_id", "RunID", default="") or "")
        if run_id:
            if choice.workspace_run_id and choice.workspace_run_id != run_id:
                raise RuntimeError(f"任务对话固定使用自身工作区，不能切换到其他运行 {choice.workspace_run_id}")
            return await self.open_task_workspace(session)
        from .assistant_workspace import can_open_conversation_workspace

        if not can_open_conversation_workspace(session):
            raise RuntimeError("该工具不在当前场景的允许列表中")
        binding = await self.bind_conversation_workspace(ctx, session, choice)
        run = binding.run
        snapshot = _get(run, "workflow_snapshot", "WorkflowSnapshot", default=None)
        sandbox_id = str(_get(snapshot, "sandbox_profile_id", "SandboxProfileID", default="") or "")
        out: dict[str, Any] = {
            "runId": _get(run, "id", "ID", default=""),
            "reused": binding.reused,
            "created": binding.created,
            "sandboxProfileId": sandbox_id,
        }
        try:
            from hhcortex import locale as locale_module

            lang = locale_module.from_context()
        except Exception:
            lang = "zh"
        notice_parts: list[str] = []
        execution = _execution(run)
        if not _run_is_workspace(run):
            out["sopRunId"] = _get(run, "id", "ID", default="")
            out["sopStatus"] = _get(run, "status", "Status", default="")
            out["issueId"] = _get(execution, "issue_id", "IssueID", default="")
            issue_id = _get(execution, "issue_id", "IssueID", default="")
            if binding.reused:
                notice_parts.append(
                    _lang_text(
                        lang,
                        f"继续使用本对话当前绑定的需求 {issue_id} 的 LOOP 运行 {_get(run, 'id', 'ID', default='')} 的工作区。",
                        f"Continuing in the workspace for requirement {issue_id}, LOOP run {_get(run, 'id', 'ID', default='')}. ",
                    )
                )
            else:
                notice_parts.append(
                    _lang_text(
                        lang,
                        f"已将本对话绑定到需求 {issue_id} 的 LOOP 运行 {_get(run, 'id', 'ID', default='')} 的工作区。",
                        f"This conversation is now bound to the workspace for requirement {issue_id}, LOOP run {_get(run, 'id', 'ID', default='')}. ",
                    )
                )
            try:
                from .assistant_workspace_sop_notice import borrowed_sop_notice

                notice_parts.append(borrowed_sop_notice(run, lang))
            except Exception:
                notice_parts.append("")
        elif binding.created:
            notice_parts.append(
                _lang_text(
                    lang,
                    f"已在运行环境 {sandbox_id} 中为本对话新开工作区。",
                    f"A new workspace for this conversation is ready in environment {sandbox_id}. ",
                )
            )
        elif binding.reused:
            notice_parts.append(
                _lang_text(lang, "继续使用本对话当前的工作区。", "Continuing in the workspace already bound to this conversation. ")
            )
            if choice.sandbox_id and not await self.workspace_sandbox_ids_match(choice.sandbox_id, sandbox_id):
                notice_parts.append(_lang_text(lang, "本次选择的环境没有生效。", "The selected environment did not take effect. "))
        else:
            notice_parts.append(
                _lang_text(
                    lang,
                    f"已切回运行环境 {sandbox_id} 中本对话之前开过的工作区 {_get(run, 'id', 'ID', default='')}。",
                    f"Resumed the previous workspace in environment {sandbox_id}, workspace {_get(run, 'id', 'ID', default='')}. ",
                )
            )
        contexts = _get(run, "repository_contexts", "RepositoryContexts", default=None)
        if callable(contexts):
            contexts = contexts()
        if _run_is_workspace(run) and binding.created and not contexts:
            notice_parts.append(
                _lang_text(
                    lang,
                    "工作区已提供空白可写目录，可创建文件、运行命令和预览。有仓库相关任务时，用 git clone 拉取所需仓库。",
                    "The workspace is writable. Create files, run commands, or start a preview here. "
                    "Use git clone when the task needs an existing repository. ",
                )
            )
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        previous = await _async_run_state(store, binding.previous) if binding.previous else None
        if previous is not None:
            out["previousRunId"] = _get(previous, "id", "ID", default="")
            if _run_is_workspace(previous):
                notice_parts.append(
                    _lang_text(
                        lang,
                        f"之前的工作区 {out['previousRunId']} 已解绑，空闲时保存快照并回收。",
                        f"The previous workspace {out['previousRunId']} is unbound and can be snapshotted when idle. ",
                    )
                )
            else:
                notice_parts.append(
                    _lang_text(
                        lang,
                        f"之前接入的 LOOP 工作区 {out['previousRunId']} 已解绑，本对话修改保留在原工作区中。",
                        f"The previous LOOP workspace {out['previousRunId']} is unbound. It still has this conversation’s edits. ",
                    )
                )
            if binding.checkpoint_error:
                out["previousCheckpointError"] = binding.checkpoint_error
                notice_parts.append(
                    _lang_text(
                        lang,
                        "切换前保存它的快照没有成功，它的文件仍原样保留，回收前会再次保存，保存成功之前不会回收。",
                        "The previous workspace snapshot failed. Its files are still present, and the platform will save them "
                        "before reclaiming it. ",
                    )
                )
        try:
            tree = await self.call_main_bot_workspace(_with_workspace_run(ctx, str(out["runId"])), session, "workbench_workspace_tree", {})
        except Exception as exc:
            if binding.reused:
                raise RuntimeError(f"工作区已绑定（{out['runId']}），但准备时失败：{exc}") from exc
            rollback = getattr(self, "rollback_conversation_workspace_binding", None)
            rollback_err = None
            active = ""
            if callable(rollback):
                active, rollback_err = await gh.await_maybe(rollback(ctx, session, binding))
            if rollback_err is not None:
                raise RuntimeError(
                    f"工作区 {out['runId']} 准备失败：{exc}。恢复绑定失败：{rollback_err}"
                ) from exc
            if binding.created:
                raise RuntimeError(f"工作区准备失败（已放弃这个工作区）：{exc}") from exc
            if active == binding.previous:
                raise RuntimeError(f"打开工作区 {out['runId']} 失败（已恢复原绑定）：{exc}") from exc
            raise RuntimeError(f"打开工作区 {out['runId']} 失败：{exc}") from exc
        out["files"] = _try_json_value(truncate_json_for_tool(str(tree), 6000))
        from .assistant_workspace_sop_notice import sop_stopped

        if _run_is_workspace(run) or sop_stopped(run):
            _request_mode(session, "workspace")
            out["handoff"] = True
            notice_parts.append(
                _lang_text(lang, "工作区已准备。", "The workspace is ready. ") + _handoff_notice(lang)
            )
        else:
            out["handoff"] = False
            runtime_mode = str(_get(session, "runtime_mode", "RuntimeMode", default="") or "")
            _request_mode(session, "platform" if runtime_mode == "workspace" else "")
        out["notice"] = "".join(notice_parts)
        return _go_json(out)


def _request_mode(session: Any, mode: str) -> None:
    fn = getattr(session, "request_mode", None) or getattr(session, "requestMode", None)
    if callable(fn):
        fn(mode)
    else:
        session.pending_mode = mode


def _handoff_notice(lang: Any = None) -> str:
    try:
        from .assistant_workspace_mode import handoff_notice

        return handoff_notice(lang)
    except Exception:
        from .assistant_workspace_mode import ASSISTANT_HANDOFF_NOTICE

        return ASSISTANT_HANDOFF_NOTICE


def _with_workspace_run(ctx: Any, run_id: str) -> Any:
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["mainBotWorkspaceRun"] = run_id
        return out
    try:
        ctx.main_bot_workspace_run = run_id
    except Exception:
        return ctx
    return ctx


def _try_json_value(text: str) -> Any:
    import json

    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""


__all__ = [
    "ASSISTANT_WORKSPACE_FALLBACK_PROMPT",
    "WORKSPACE_OPEN_DESCRIPTION",
    "WORKSPACE_OPEN_SCHEMA",
    "WORKSPACE_OPEN_TOOL_NAME",
    "WORKSPACE_REPOSITORY_INLINE_BYTES",
    "AssistantWorkspaceOpenMixin",
    "ConversationWorkspaceBinding",
    "WorkspaceOpenChoice",
    "WorkspaceRunTarget",
    "borrowable_sop_run",
    "conversation_may_bind",
    "conversation_sandbox_choices",
    "conversation_sandbox_kind",
    "own_workspace_run_ids",
    "parse_workspace_open_choice",
    "project_repositories",
    "project_repository_hints",
    "register_routes",
    "repository_run_context",
    "truncate_json_for_tool",
    "workspace_open_descriptor",
    "workspace_repository_hints",
    "workspace_repository_url",
    "workspace_sandbox_guide",
]