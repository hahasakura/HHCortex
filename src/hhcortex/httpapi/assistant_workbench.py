"""Workbench references, attachments and context assembly.

Only the standard library, Starlette and sibling ``hhcortex.httpapi`` modules
are imported at module import time. Domain/repo helpers are imported lazily
inside functions so a partially migrated tree still imports.
"""

from __future__ import annotations

import io
import json
import logging
import os
import posixpath
import re
import stat as stat_module
import tempfile
import zipfile
from datetime import UTC, datetime, timedelta
from typing import Any

from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .assistant_activity import truncate_runes
from .assistant_attachment_sweep import (
    assistant_session_root as _session_root,
)
from .assistant_attachment_sweep import (
    remove_workbench_attachment_local,
)
from .assistant_attachment_sweep import (
    valid_workbench_attachment_id as _valid_workbench_id,
)
from .assistant_attachment_thumbnail import (
    attachment_etag_matches,
    make_attachment_thumbnail,
    thumbnail_image_type,
)
from .assistant_conversation_attachments import assistant_image_mime, detect_content_type
from .assistant_page_element import PAGE_ELEMENT_REFERENCE, page_element_context
from .assistant_time import beijing_timestamps
from .space_artifacts import (
    _safe_attachment_path,
    format_media_type,
    load_workbench_attachment,
    open_workbench_attachment,
    workbench_attachment_dir,
)

_LOGGER = logging.getLogger("hhcortex.httpapi.assistant_workbench")

WORKBENCH_ATTACHMENT_LIMIT = 10 << 20
WORKBENCH_ATTACHMENT_COUNT = 8
WORKBENCH_REFERENCE_PAGE_SIZE = 30
WORKBENCH_ATTACHMENT_MAX_NAME = 240
WORKBENCH_REFERENCE_DATA_LIMIT = 18000

ERR_WORKBENCH_REFERENCE_UNAVAILABLE = "引用对象不存在或不属于当前项目"
ERR_FOREIGN_REFERENCE = (
    "只能引用当前项目的需求、角色、技能、LOOP、仓库和运行；其他项目的对象请到对应项目的对话里引用"
)
ERR_NOT_PROJECT_MEMBER = (
    "你还不是这个项目的成员，不能在项目里对话。可以把项目切换为「个人对话」直接聊，或请项目 Owner 把你加入项目"
)
DISPATCH_CLARIFICATION_GUIDE = (
    "issues_dispatch 只冻结需求标题、描述和需求上已保存的澄清结论，不会带上本对话的内容；在本对话里和用户澄清过问题时，"
    "派发必须把确认的结论和用户的逐条答复写进 body.clarification（问题与答复成对写，原样保留用户给的数值、范围和取舍），"
    "没有写入就不要对用户说澄清结果已下发或已在输入中。"
)
ERR_DISPATCH_CLARIFICATION_GUIDE_EN = (
    "issues_dispatch stores the requirement title, description, and saved clarification. "
    "It does not copy this conversation. When dispatching after clarification here, include the "
    "confirmed conclusions and the user's question/answer pairs in body.clarification. Preserve "
    "their exact numbers, scope, and decisions. Only say the clarification was included after verifying it. "
)


class WorkbenchReferenceUnavailableError(Exception):
    """Wrap ``errWorkbenchReferenceUnavailable`` while keeping the cause reachable."""


# ---------------------------------------------------------------------------
# Generic duck-typed accessors


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    """Read the first present attribute / dict key among ``names``."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        lowered = {str(key).lower(): key for key in obj}
        for name in names:
            key = lowered.get(name.lower())
            if key is not None:
                return obj[key]
        return default
    for name in names:
        if hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
    return default


def _set(obj: Any, value: Any, *names: str) -> None:
    if isinstance(obj, dict):
        if names:
            obj[names[0]] = value
        return
    for name in names:
        if hasattr(obj, name) or not hasattr(type(obj), "__slots__"):
            try:
                setattr(obj, name, value)
                return
            except Exception:
                continue


def _trim(value: Any) -> str:
    return str(value or "").strip()


def _wire(value: Any) -> Any:
    if value is None:
        return None
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        return _wire(to_wire())
    if isinstance(value, dict):
        return {str(key): _wire(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_wire(item) for item in value]
    return value


def _go_json(value: Any) -> str:
    return gh.go_json_marshal(value)


def _as_utc(value: Any) -> datetime:
    if value is None:
        return datetime(1, 1, 1, tzinfo=UTC)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return datetime(1, 1, 1, tzinfo=UTC)
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return datetime(1, 1, 1, tzinfo=UTC)
        value = parsed
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    return datetime(1, 1, 1, tzinfo=UTC)


def _is_zero_time(value: Any) -> bool:
    stamp = _as_utc(value)
    return stamp.year <= 1 and stamp.month == 1 and stamp.day == 1


def _file_completeness_seconds(stamp: float) -> datetime:
    return datetime.fromtimestamp(stamp, tz=UTC)


def _lang(request_or_lang: Any) -> str:
    if isinstance(request_or_lang, str):
        return request_or_lang or "zh"
    if request_or_lang is None:
        return "zh"
    fn = getattr(request_or_lang, "text", None) or getattr(request_or_lang, "Text", None)
    if callable(fn):
        return "zh"
    try:
        from .language import request_language

        return request_language(request_or_lang) or "zh"
    except Exception:
        return "zh"


def _lang_text(lang: Any, zh: str, en: str) -> str:
    if isinstance(lang, str):
        return en if lang.lower().startswith("en") else zh
    if lang is None:
        return zh
    fn = getattr(lang, "text", None) or getattr(lang, "Text", None)
    if callable(fn):
        try:
            return str(fn(zh, en))
        except Exception:
            return zh
    return zh


# ---------------------------------------------------------------------------
# Repo calls


def _repo_of(handler: Any) -> Any:
    return getattr(handler, "repo", None) or getattr(handler, "store", None)


def _sub_targets(repo: Any, sub_names: tuple[str, ...]) -> list[Any]:
    targets: list[Any] = []
    if repo is None:
        return targets
    for sub_name in sub_names:
        sub = getattr(repo, sub_name, None)
        if sub is not None and sub not in targets:
            targets.append(sub)
    if repo not in targets:
        targets.append(repo)
    return targets


async def _repo_call(
    handler: Any, sub_names: tuple[str, ...], names: tuple[str, ...], *args: Any, default: Any = None
) -> Any:
    repo = _repo_of(handler)
    for target in _sub_targets(repo, sub_names):
        if target is None:
            continue
        for name in names:
            fn = getattr(target, name, None)
            if callable(fn):
                value = await gh.await_maybe(fn(*args))
                if value is not None:
                    return value
    return default


async def _repo_sync_call(handler: Any, sub_names: tuple[str, ...], names: tuple[str, ...], *args: Any) -> Any:
    """Await a repository call synchronously for sync helpers."""
    try:
        return await _repo_call(handler, sub_names, names, *args, default=None)
    except Exception:
        return None


def _sync_repo_call(handler: Any, sub_names: tuple[str, ...], names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    """Call a repo method that may be sync or async from sync context."""
    repo = _repo_of(handler)
    for target in _sub_targets(repo, sub_names):
        if target is None:
            continue
        for name in names:
            fn = getattr(target, name, None)
            if not callable(fn):
                continue
            try:
                value = fn(*args)
            except TypeError:
                continue
            if hasattr(value, "__await__"):
                continue
            if value is not None:
                return value
    return default


def _wait(coro_or_value: Any) -> Any:
    """Resolve coroutine when an event loop is running but cannot be awaited here."""
    if not hasattr(coro_or_value, "__await__"):
        return coro_or_value
    try:
        import asyncio

        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro_or_value)
        finally:
            loop.close()
    except Exception:
        try:
            coro_or_value.close()  # type: ignore[union-attr]
        except Exception:
            pass
        return None


# --- Domain helpers ---


def _issue_without_sop(issue: Any) -> bool:
    try:
        from hhcortex.domain.issue import issue_without_sop

        return issue_without_sop(issue)
    except Exception:
        return _trim(_get(issue, "sop_mode", "SOPMode", default="")).lower() == "none"


def _effective_sop_bindings(issue: Any) -> list[Any]:
    fn = getattr(issue, "effective_sop_bindings", None) or getattr(issue, "EffectiveSOPBindings", None)
    if callable(fn):
        try:
            return list(fn() or [])
        except Exception:
            pass
    bindings = list(_get(issue, "sop_bindings", "SOPBindings", default=None) or [])
    workflow_id = _trim(_get(issue, "workflow_id", "WorkflowID", default=""))
    if workflow_id and not any(_trim(_get(b, "workflow_id", "WorkflowID", default="")) == workflow_id for b in bindings):
        bindings.insert(0, {"workflow_id": workflow_id})
    return bindings


def _binding_workflow_id(binding: Any) -> str:
    return _trim(_get(binding, "workflow_id", "WorkflowID", default=""))


def _localized_workflow(wf: Any, lang: Any) -> Any:
    fn = getattr(wf, "localized_template", None) or getattr(wf, "LocalizedTemplate", None)
    if callable(fn):
        try:
            return fn(lang)
        except Exception:
            pass
    try:
        from hhcortex.domain.workflow import localized_template

        return localized_template(wf, _lang(lang))
    except Exception:
        return wf


def _run_is_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_workspace

        return run_is_workspace(run)
    except Exception:
        return _trim(_get(run, "kind", default="")) == "workspace"


def _run_is_personal_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_personal_workspace

        return run_is_personal_workspace(run)
    except Exception:
        return _run_is_workspace(run) and _trim(_get(_get(run, "execution_context", "ExecutionContext"), "project_id", "ProjectID", default="")) == ""


def _run_repository_contexts(run: Any) -> list[Any]:
    try:
        from hhcortex.domain.run import run_repository_contexts

        return list(run_repository_contexts(run) or [])
    except Exception:
        repos = list(_get(run, "repositories", "Repositories", default=None) or [])
        if repos:
            return repos
        single = _get(run, "repository", "Repository", default=None)
        if single is not None and _trim(_get(single, "repository_id", "RepositoryID", default="")) != "":
            return [single]
        return []


def _run_project_id(run: Any, issue_project_id: str = "") -> str:
    try:
        from hhcortex.domain.project import run_project_id

        return run_project_id(run, issue_project_id)
    except Exception:
        value = _trim(_get(_get(run, "execution_context", "ExecutionContext"), "project_id", "ProjectID", default=""))
        return value or _trim(issue_project_id)


def _run_execution_project(run: Any) -> str:
    return _trim(_get(_get(run, "execution_context", "ExecutionContext"), "project_id", "ProjectID", default=""))


def _run_execution_issue(run: Any) -> str:
    return _trim(_get(_get(run, "execution_context", "ExecutionContext"), "issue_id", "IssueID", default=""))


def _run_snapshot(run: Any) -> Any:
    return _get(run, "workflow_snapshot", "WorkflowSnapshot", default=None)


def _workflow_nodes(wf: Any) -> list[Any]:
    nodes = _get(wf, "nodes", "Nodes", default=None)
    if isinstance(nodes, dict):
        return list(nodes.values())
    return list(nodes or [])


def _skill_name(skill_id: str) -> str:
    try:
        from hhcortex.runtime.skill_tree import skill_name

        return skill_name(skill_id)
    except Exception:
        out = "".join(ch for ch in (skill_id or "").lower() if ("a" <= ch <= "z") or ("0" <= ch <= "9") or ch == "-")
        return out[:48]


def _normalize_approval_mode(mode: Any) -> str:
    try:
        from .assistant_approval import normalize_assistant_approval_mode

        return normalize_assistant_approval_mode(mode)
    except Exception:
        value = str(mode or "").strip().lower()
        return value if value in ("assisted", "auto") else "confirm"


def _is_sop_designer_request(req: Any) -> bool:
    try:
        from .assistant_sop_designer import is_sop_designer_request

        return bool(is_sop_designer_request(req))
    except Exception:
        return _trim(_get(req, "surface", "Surface", default="")) == "sop-designer"


def _assistant_model_engine(model_id: str) -> tuple[str, str]:
    try:
        from .assistant_engines import assistant_model_engine

        return assistant_model_engine(model_id or "")
    except Exception:
        value = (model_id or "").strip()
        if ":" in value:
            engine, rest = value.split(":", 1)
            return engine.strip(), rest.strip()
        return "codebuddy", value


# --- Module-level workbench helpers ---


def workbench_project_allows_user(project: Any, user_id: int, platform_admin: bool) -> bool:
    if platform_admin:
        return True
    owner_id = int(_get(project, "owner_id", "OwnerID", default=0) or 0)
    members = list(_get(project, "members", "Members", default=None) or [])
    if owner_id == user_id or (owner_id == 0 and len(members) == 0):
        return True
    for member in members:
        if int(_get(member, "user_id", "UserID", default=0) or 0) == user_id:
            return True
    return False


def workflow_visible_to_project(wf: Any, project: str) -> bool:
    project = _trim(project)
    if project == "":
        return False
    return bool(_get(wf, "generic", "Generic", default=False)) or _trim(
        _get(wf, "project_id", "ProjectID", default="")
    ) == project or bool(_get(wf, "shared", "Shared", default=False))


def run_node_agent_id(run: Any, node_id: str) -> str:
    for node in _workflow_nodes(_run_snapshot(run)):
        if _trim(_get(node, "id", "ID", default="")) == node_id:
            return _trim(_get(node, "agent_id", "AgentID", default=""))
    return ""


def task_workbench_reference_allowed(run: Any, kind: str, asset_id: str) -> bool:
    nodes = _workflow_nodes(_run_snapshot(run))
    if kind == "agent":
        return asset_id != "" and any(
            _trim(_get(node, "agent_id", "AgentID", default="")) == asset_id for node in nodes
        )
    if kind == "run":
        return asset_id == _trim(_get(run, "id", "ID", default=""))
    if kind == "sop":
        return asset_id == _trim(_get(run, "workflow_id", "WorkflowID", default=""))
    if kind == "issue":
        issue_id = _run_execution_issue(run)
        return asset_id != "" and asset_id == issue_id
    if kind == "repository":
        if asset_id == "":
            return False
        return any(
            _trim(_get(rc, "repository_id", "RepositoryID", default="")) == asset_id
            for rc in _run_repository_contexts(run)
        )
    return False


def transcript_attachment_owner(session: Any, attachment_id: str) -> tuple[int, bool]:
    owner = 0
    found = False
    session_user = int(_get(session, "user_id", "UserID", default=0) or 0)
    for message in list(_get(session, "messages", "Messages", default=None) or []):
        for attachment in list(_get(message, "attachments", "Attachments", default=None) or []):
            if _trim(_get(attachment, "id", "ID", default="")) == attachment_id:
                owner = int(_get(message, "author_id", "AuthorID", default=0) or 0)
                if owner == 0:
                    owner = session_user
                found = True
    return owner, found


def equal_knowledge_ref_slice(left: list[Any], right: list[Any]) -> bool:
    a = list(left or [])
    b = list(right or [])
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        if _trim(_get(x, "connector_id", "ConnectorID", default="")) != _trim(
            _get(y, "connector_id", "ConnectorID", default="")
        ):
            return False
        if _trim(_get(x, "mode", "Mode", default="")) != _trim(_get(y, "mode", "Mode", default="")):
            return False
        xs = list(_get(x, "sources", "Sources", default=None) or [])
        ys = list(_get(y, "sources", "Sources", default=None) or [])
        if len(xs) != len(ys):
            return False
        for sx, sy in zip(xs, ys):
            if sx != sy:
                return False
    return True


def workflow_kind_query(q: str) -> bool:
    return (q or "").strip().lower() in ("sop", "sops", "loop", "loops", "流程", "工作流程")


def sort_assistant_references(refs: list[Any]) -> None:
    refs.sort(
        key=lambda r: (
            str(_get(r, "name", "Name", default="") or ""),
            str(_get(r, "type", "Type", default="") or ""),
            str(_get(r, "id", "ID", default="") or ""),
        )
    )


def page_assistant_references(
    refs: list[Any], offset: int, size: int
) -> tuple[list[Any], int]:
    items = list(refs or [])
    offset = max(0, min(int(offset or 0), len(items)))
    end = min(offset + size, len(items))
    nxt = end if end < len(items) else 0
    return items[offset:end], nxt


def clarification_dispatch_prompt(lang: Any) -> str:
    return _lang_text(lang, DISPATCH_CLARIFICATION_GUIDE, ERR_DISPATCH_CLARIFICATION_GUIDE_EN)


def sop_work_branches(run: Any) -> str:
    out: list[str] = []
    for rc in _run_repository_contexts(run):
        branch = _trim(_get(rc, "work_branch", "WorkBranch", default=""))
        if branch:
            out.append(_trim(_get(rc, "name", "Name", default="")) + ":" + branch)
    return "、".join(out)


def describe_conversation_workspace(run: Any, lang: Any = "zh") -> str:
    lang_value = _lang(lang) if isinstance(lang, str) else lang
    if not _run_is_workspace(run):
        return _lang_text(
            lang_value,
            "需求 %s 的 LOOP 运行 %s（%s）",
            "Requirement %s, LOOP run %s (%s)",
        ) % (
            _run_execution_issue(run),
            _trim(_get(run, "id", "ID", default="")),
            _trim(_get(run, "status", "Status", default="")),
        )
    state = _lang_text(lang_value, "在线", "online")
    if not _is_zero_time(_get(run, "workspace_cleaned_at", "WorkspaceCleanedAt", default=None)):
        state = _lang_text(lang_value, "已回收，切回时恢复快照", "reclaimed; restore its snapshot on resume")
    extra = ""
    repos = _run_repository_contexts(run)
    if repos:
        names = [_trim(_get(rc, "name", "Name", default="")) for rc in repos]
        extra = _lang_text(lang_value, "，预检出仓库 ", ", checked-out repositories ") + "、".join(names)
    snapshot = _run_snapshot(run)
    return _lang_text(
        lang_value,
        "对话工作区 %s（运行环境 %s%s，%s）",
        "Conversation workspace %s (environment %s%s, %s)",
    ) % (
        _trim(_get(run, "id", "ID", default="")),
        _trim(_get(snapshot, "sandbox_profile_id", "SandboxProfileID", default="")),
        extra,
        state,
    )


# ---------------------------------------------------------------------------
# Local media path scrubbing, slides and workspace deck helpers

_LOCAL_MEDIA_MD_RE = re.compile(r"!\[[^\]]*\]\((?:/|file://)[^)]*\)")
_LOCAL_MEDIA_PATH_RE = re.compile(r"(?:^|[\s`（(:：])(/[^\s`）)]+\.(?:png|jpe?g|gif|webp))")
_WORKBUDDY_LINK_RE = re.compile(
    r"\[[^\]\n]*\]\(https?://[^)\s]*workbuddy\.cn[^)\s]*\)|https?://[^\s)]*workbuddy\.cn[^\s)]*"
)
_PPTX_TEXT_RUN_RE = re.compile(r"<a:t[^>]*>([^<]*)</a:t>")
_PPTX_PARAGRAPH_RE = re.compile(r"<a:p(?:\s[^>]*)?>.*?</a:p>", re.DOTALL)
_SLIDE_XML_NAME_RE = re.compile(r"(?:^|/)slide(\d+)\.xml$")
_DECK_EXT_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
_PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_PATH_LABELS = ("文件位置", "图片位置", "路径", "文件路径")
_WORKBUDDY_LABELS = ("已上传到你的资料库", "点击打开")


def strip_local_media_paths(message: str) -> str:
    cleaned = _LOCAL_MEDIA_MD_RE.sub("", message or "")
    cleaned = _LOCAL_MEDIA_PATH_RE.sub("", cleaned)
    lines: list[str] = []
    for line in cleaned.split("\n"):
        plain = line.strip().strip("`：: \t*")
        if plain in _PATH_LABELS:
            continue
        lines.append(line.rstrip(" \t"))
    return "\n".join(lines).strip()


def strip_workbuddy_links(message: str) -> str:
    cleaned = _WORKBUDDY_LINK_RE.sub("", message or "")
    lines: list[str] = []
    for line in cleaned.split("\n"):
        plain = line.strip().strip("`：:* \t-")
        if plain in _WORKBUDDY_LABELS:
            continue
        lines.append(line.rstrip(" \t"))
    return "\n".join(lines).strip()


def preview_slides_message(message: str, slides: str) -> str:
    message = strip_workbuddy_links(message)
    slides = (slides or "").strip()
    if slides == "" or "```slides" in message or "```ppt" in message:
        return message.strip()
    return message.strip() + "\n\n```slides\n" + slides + "\n```"


def pptx_slide_text(xml: str) -> str:
    lines: list[str] = []
    for paragraph in _PPTX_PARAGRAPH_RE.findall(xml or ""):
        text = "".join(_PPTX_TEXT_RUN_RE.findall(paragraph))
        line = text.strip()
        if line:
            lines.append(line)
    if not lines:
        return ""
    return "\n".join(lines)


def pptx_slides(data: bytes) -> str:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        return ""
    slides: list[tuple[int, str]] = []
    with archive:
        for info in archive.infolist():
            name = info.filename
            match = _SLIDE_XML_NAME_RE.search(name)
            if match is None or "/_rels/" in name:
                continue
            try:
                number = int(match.group(1))
            except ValueError:
                number = 0
            try:
                with archive.open(info) as handle:
                    body = handle.read(1 << 20)
            except Exception:
                continue
            text = pptx_slide_text(body.decode("utf-8", errors="replace"))
            if text == "":
                continue
            slides.append((number, text))
    slides.sort(key=lambda item: item[0])
    slides = slides[:12]
    return "\n---\n".join(text for _n, text in slides)


def _deck_path_stat(path: str) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:
        return None


def _is_regular_file(info: os.stat_result | None) -> bool:
    if info is None:
        return False
    import stat as stat_mod

    return stat_mod.S_ISREG(info.st_mode)


def _is_symlink(info: os.stat_result | None) -> bool:
    if info is None:
        return False
    import stat as stat_mod

    return stat_mod.S_ISLNK(info.st_mode)


def filter_recent_regular_files(paths: list[str], since: Any, until: Any) -> list[str]:
    since_dt = _as_utc(since) if not _is_zero_time(since) else None
    until_dt = _as_utc(until) if not _is_zero_time(until) else None
    fresh: list[str] = []
    for path in paths:
        info = _deck_path_stat(path)
        if not _is_regular_file(info):
            continue
        modified = datetime.fromtimestamp(info.st_mtime, tz=UTC)
        if since_dt is not None and modified < since_dt - timedelta(seconds=30):
            continue
        if until_dt is not None and modified > until_dt:
            continue
        fresh.append(path)
    return fresh


def deck_files_under(root: str, depth: int = 0) -> list[str]:
    if depth > 4:
        return []
    try:
        names = os.listdir(root)
    except OSError:
        return []
    names.sort()
    out: list[str] = []
    for name in names:
        if len(out) >= 8:
            break
        if name == "" or name.startswith("."):
            continue
        path = os.path.join(root, name)
        info = _deck_path_stat(path)
        if info is None or _is_symlink(info):
            continue
        if os.path.isdir(path) and not _is_symlink(info):
            out.extend(deck_files_under(path, depth + 1))
            continue
        if os.path.splitext(name)[1].lower() == ".pptx":
            out.append(path)
    return out


def unique_paths(paths: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for path in paths:
        if path == "" or path in seen:
            continue
        seen.add(path)
        out.append(path)
    return out


def temp_dir_deck_files(temp_dir: str | None = None) -> list[str]:
    base = temp_dir if temp_dir is not None else tempfile.gettempdir()
    try:
        names = os.listdir(base)
    except OSError as exc:
        raise FileNotFoundError(str(exc)) from exc
    names.sort()
    out: list[str] = []
    for name in names:
        path = os.path.join(base, name)
        if not os.path.isdir(path):
            if os.path.splitext(name)[1].lower() == ".pptx":
                out.append(path)
            continue
        lower = name.lower()
        if "ppt" not in lower and "slide" not in lower and "hhcortex" not in lower:
            continue
        out.extend(deck_files_under(path, 0))
    return out


def recent_deck_paths_in(root: str, since: Any, until: Any) -> list[str]:
    out: list[str] = []
    out.extend(deck_files_under(os.path.join(root, "ws"), 0))
    out.extend(deck_files_under(os.path.join(root, "home", "tmp"), 0))
    try:
        out.extend(temp_dir_deck_files())
    except OSError:
        return unique_paths(out)
    return filter_recent_regular_files(unique_paths(out), since, until)


def _attachment_record(
    ident: str, name: str, mime: str, data: bytes, project_id: str = ""
) -> Any:
    from hhcortex.domain import models

    record = models.AssistantAttachment(id=ident, name=name[:WORKBENCH_ATTACHMENT_MAX_NAME], mime_type=mime, size=len(data))
    return record, project_id


def _new_attachment_id() -> str:
    return os.urandom(16).hex()


def save_workbench_image(
    user_id: int, name: str, mime: str, data: bytes, project_id: str = ""
) -> Any:
    from hhcortex.domain import models

    ident = _new_attachment_id()
    if len(name) > WORKBENCH_ATTACHMENT_MAX_NAME:
        name = name[:WORKBENCH_ATTACHMENT_MAX_NAME]
    attachment = models.AssistantAttachment(id=ident, name=name, mime_type=mime, size=len(data))
    record = {"id": ident, "name": name, "mimeType": mime, "size": len(data), "projectId": project_id}
    directory = workbench_attachment_dir(int(user_id or 0))
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        bin_path = _safe_attachment_path(directory, ident + ".bin")
        meta_path = _safe_attachment_path(directory, ident + ".json")
        if bin_path is None or meta_path is None:
            raise OSError("attachment path escapes directory")
        with open(bin_path, "wb") as handle:
            handle.write(data)
        with open(meta_path, "w", encoding="utf-8") as handle:
            handle.write(_go_json(record))
    except OSError:
        cleanup_bin = os.path.join(directory, ident + ".bin")
        try:
            if os.path.exists(cleanup_bin):
                os.remove(cleanup_bin)
        except OSError:
            pass
        raise
    return attachment


def save_agent_reply_files(owner: int, files: list[Any], project_id: str = "") -> list[Any]:
    out: list[Any] = []
    for item in files or []:
        name = _trim(_get(item, "name", "Name", default=""))
        mime = _trim(_get(item, "mime_type", "MimeType", default=""))
        data = _get(item, "data", "Data", default=b"") or b""
        try:
            out.append(save_workbench_image(owner, name, mime, bytes(data), project_id))
        except Exception as exc:
            _LOGGER.warning("assistant reply file %s: %s", name, exc)
    return out


def workspace_images_in(
    workspace: str, owner: int, since: Any, until: Any, project_id: str = ""
) -> list[Any]:
    directory = os.path.join(workspace, "generated-images")
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    names.sort()
    since_dt = None if _is_zero_time(since) else _as_utc(since) - timedelta(seconds=3)
    until_dt = None if _is_zero_time(until) else _as_utc(until)
    out: list[Any] = []
    for name in names:
        if len(out) >= 4:
            break
        if name != posixpath.basename(name) or ".." in name:
            continue
        ext = os.path.splitext(name)[1].lower()
        mime = _DECK_EXT_MIME.get(ext)
        if not mime:
            continue
        path = os.path.join(directory, name)
        if os.path.isdir(path):
            continue
        try:
            info = os.stat(path)
        except OSError:
            continue
        if info.st_size == 0 or info.st_size > (8 << 20):
            continue
        modified = datetime.fromtimestamp(info.st_mtime, tz=UTC)
        if since_dt is not None and modified < since_dt:
            continue
        if until_dt is not None and modified > until_dt:
            continue
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError:
            continue
        if not detect_content_type(data).startswith("image/"):
            continue
        try:
            out.append(save_workbench_image(owner, name, mime, data, project_id))
        except Exception:
            continue
    return out


def workspace_images(user_id: int, since: Any, until: Any, project_id: str = "") -> list[Any]:
    try:
        from .assistant_session import assistant_cli_workspace_for_user

        workspace = assistant_cli_workspace_for_user(user_id)
    except Exception:
        workspace = os.path.join(_session_root(user_id), "ws")
    return workspace_images_in(workspace, user_id, since, until, project_id)


def workspace_decks_in(root: str, owner: int, since: Any, until: Any) -> dict[str, Any]:
    deck: dict[str, Any] = {"files": [], "slides": ""}
    paths = recent_deck_paths_in(root, since, until)
    if not paths:
        return deck
    stats: list[tuple[float, str]] = []
    for path in paths:
        try:
            info = os.stat(path)
            stats.append((info.st_mtime, path))
        except OSError:
            stats.append((-1.0, path))
    stats.sort(key=lambda item: item[0], reverse=True)
    for _mtime, path in stats:
        if len(deck["files"]) >= 2:
            break
        info = _deck_path_stat(path)
        if not _is_regular_file(info):
            continue
        if info is None or info.st_size == 0 or info.st_size > (8 << 20):
            continue
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError:
            continue
        name = posixpath.basename(path)
        try:
            item = save_workbench_image(owner, name, _PPTX_MIME, data)
        except Exception:
            continue
        deck["files"].append(item)
        if deck["slides"] == "":
            deck["slides"] = pptx_slides(data)
    return deck


def workspace_decks(user_id: int, since: Any, until: Any) -> dict[str, Any]:
    return workspace_decks_in(_session_root(user_id), user_id, since, until)


def strip_media_paths_in_content(content: str) -> str:
    try:
        payload = json.loads(content)
    except Exception:
        return content
    if not isinstance(payload, dict) or "message" not in payload:
        return content
    message = payload.get("message")
    if not isinstance(message, str):
        return content
    cleaned = strip_local_media_paths(message)
    if cleaned == message:
        return content
    payload["message"] = cleaned
    try:
        return _go_json(payload)
    except Exception:
        return content


def attach_workspace_deck(
    owner_id: int, message: Any, seen: dict[str, bool], idle: Any
) -> bool:
    if message is None:
        return False
    content = str(_get(message, "content", "Content", default="") or "")
    if "```slides" in content or "```ppt" in content:
        return False
    plain = content
    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads(content)
        if isinstance(parsed, dict):
            payload = parsed
            if "message" in parsed:
                text = parsed.get("message")
                if isinstance(text, str):
                    plain = text
    except Exception:
        payload = None
    lower = plain.lower()
    if "ppt" not in lower and "幻灯" not in plain and "workbuddy" not in lower and "slides" not in lower:
        return False
    created = _as_utc(_get(message, "created_at", "CreatedAt", default=None))
    since = created - timedelta(minutes=3)
    started = _get(message, "started_at", "StartedAt", default=None)
    if started is not None and not _is_zero_time(started):
        since = _as_utc(started) - timedelta(seconds=3)
    if not idle():
        return False
    deck = workspace_decks(owner_id, since, created + timedelta(minutes=2))
    slides = str(deck.get("slides") or "")
    files = list(deck.get("files") or [])
    if slides == "" and not files:
        return False
    nxt = preview_slides_message(plain, slides)
    changed = nxt != plain
    if changed:
        if payload is not None:
            payload["message"] = nxt
            _set(message, _go_json(payload), "content", "Content")
        else:
            _set(message, nxt, "content", "Content")
            content = str(_get(message, "content", "Content", default="") or nxt)
    entries = list(_get(message, "attachments", "Attachments", default=None) or [])
    for item in files:
        name = _trim(_get(item, "name", "Name", default=""))
        if name in seen:
            continue
        seen[name] = True
        entries.append(item)
        changed = True
    _set(message, entries, "attachments", "Attachments")
    return changed


def materialize_workspace_images(owner_id: int, conv: Any, can_import: Any) -> bool:
    if conv is None:
        return False
    idle_state = {"done": False, "value": False}

    def idle() -> bool:
        if not idle_state["done"]:
            idle_state["done"] = True
            try:
                idle_state["value"] = bool(can_import())
            except Exception:
                idle_state["value"] = False
        return idle_state["value"]

    seen: dict[str, bool] = {}
    changed = False
    messages = list(_get(conv, "messages", "Messages", default=None) or [])
    project_id = _trim(_get(conv, "project_id", "ProjectID", default=""))
    for message in messages:
        attachments = list(_get(message, "attachments", "Attachments", default=None) or [])
        has_image = False
        for item in attachments:
            seen[_trim(_get(item, "name", "Name", default=""))] = True
            if _trim(_get(item, "mime_type", "MimeType", default="")).startswith("image/"):
                has_image = True
        if _trim(_get(message, "role", "Role", default="")) != "assistant":
            continue
        content = str(_get(message, "content", "Content", default="") or "")
        if has_image:
            cleaned = strip_media_paths_in_content(content)
            if cleaned != content and idle():
                _set(message, cleaned, "content", "Content")
                changed = True
            continue
        if attach_workspace_deck(owner_id, message, seen, idle):
            changed = True
        content = str(_get(message, "content", "Content", default="") or "")
        if (
            "generated-images" not in content
            and ".png" not in content
            and ".jpg" not in content
            and ".webp" not in content
        ):
            continue
        if not idle():
            return False
        created = _as_utc(_get(message, "created_at", "CreatedAt", default=None))
        since = created - timedelta(minutes=3)
        started = _get(message, "started_at", "StartedAt", default=None)
        if started is not None and not _is_zero_time(started):
            since = _as_utc(started) - timedelta(seconds=3)
        until = created + timedelta(minutes=2)
        fresh: list[Any] = []
        for item in workspace_images(owner_id, since, until, project_id):
            name = _trim(_get(item, "name", "Name", default=""))
            if seen.get(name):
                continue
            seen[name] = True
            fresh.append(item)
        if not fresh:
            continue
        attachments = list(_get(message, "attachments", "Attachments", default=None) or [])
        attachments.extend(fresh)
        _set(message, attachments, "attachments", "Attachments")
        _set(message, strip_media_paths_in_content(content), "content", "Content")
        changed = True
    return changed


# ---------------------------------------------------------------------------
# Attachment storage


def valid_workbench_attachment_id(ident: str) -> bool:
    return _valid_workbench_id(ident)


def remove_workbench_attachment(user_id: int, ident: str) -> bool:
    return remove_workbench_attachment_local(user_id, ident)


def _record_project_id(record: Any) -> str:
    return _trim(_get(record, "project_id", "ProjectID", default=""))


def _record_attachment(record: Any) -> Any:
    from hhcortex.domain import models

    return models.AssistantAttachment(
        id=str(_get(record, "id", "ID", default="") or ""),
        name=str(_get(record, "name", "Name", default="") or ""),
        mime_type=str(_get(record, "mime_type", "MimeType", default="") or ""),
        size=int(_get(record, "size", "Size", default=0) or 0),
    )


def _load_record(user_id: int, ident: str) -> tuple[Any, str, Exception | None]:
    return load_workbench_attachment(user_id, ident)


def _open_record(user_id: int, ident: str) -> tuple[Any, Any, Exception | None]:
    return open_workbench_attachment(user_id, ident)


def _session_owner(handler: Any, session_id: str, user_id: int) -> int:
    """Resolve the storage owner for a session id (shared -> original owner)."""
    if not session_id:
        return user_id
    try:
        shared = _sync_repo_call(
            handler, ("assistant",), ("shared_assistant_session", "SharedAssistantSession"), session_id, default=None
        )
    except Exception:
        shared = None
    if isinstance(shared, tuple):
        shared = shared[0] if shared else None
    if shared is not None:
        owner = int(_get(shared, "user_id", "UserID", default=0) or 0)
        if owner > 0:
            return owner
    try:
        project_chat = _sync_repo_call(
            handler, ("assistant",), ("project_assistant_session", "ProjectAssistantSession"), session_id, default=None
        )
    except Exception:
        project_chat = None
    if project_chat is not None:
        owner = int(_get(project_chat, "user_id", "UserID", default=0) or 0)
        if owner > 0:
            return owner
    return user_id


async def _storage_owner_async(handler: Any, session_id: str, user_id: int) -> int:
    if not session_id:
        return user_id
    for names in (("shared_assistant_session", "SharedAssistantSession"), ("project_assistant_session", "ProjectAssistantSession")):
        value = await _repo_call(handler, ("assistant",), names, session_id, default=None)
        if isinstance(value, tuple):
            value = value[0] if value else None
        if value is not None:
            owner = int(_get(value, "user_id", "UserID", default=0) or 0)
            if owner > 0:
                return owner
    return user_id


def _session_messages(session: Any) -> list[Any]:
    return list(_get(session, "messages", "Messages", default=None) or [])


def _message_refs(message: Any) -> list[Any]:
    return list(_get(message, "references", "References", default=None) or [])


def _message_attachments(message: Any) -> list[Any]:
    return list(_get(message, "attachments", "Attachments", default=None) or [])


def _build_issue_wire(issue: Any) -> dict[str, Any]:
    issue_data: dict[str, Any] = {
        "id": _trim(_get(issue, "id", "ID", default="")),
        "title": _trim(_get(issue, "title", "Title", default="")),
        "description": str(_get(issue, "description", "Description", default="") or ""),
        "status": _trim(_get(issue, "status", "Status", default="")),
        "projectId": _trim(_get(issue, "project_id", "ProjectID", default="")),
        "repositoryId": _trim(_get(issue, "repository_id", "RepositoryID", default="")),
        "repositoryIds": list(_get(issue, "repository_ids", "RepositoryIDs", default=None) or []),
    }
    return issue_data


class AssistantWorkbenchMixin:
    """Workbench references, attachments and context assembly attached to AssistantHandlers."""

    # -- access checks -----------------------------------------------------

    async def workbench_project_allowed(self, request: Any, project_id: str, user_id: int) -> bool:
        if project_id == "":
            return True
        project = await _repo_call(self, ("projects",), ("project", "Project"), project_id, default=None)
        if project is None:
            return False
        try:
            is_admin = await ac.is_platform_admin(request, getattr(self, "server", None))
        except Exception:
            is_admin = False
        return workbench_project_allows_user(project, int(user_id or 0), bool(is_admin))

    # -- workbench references ----------------------------------------------

    async def workbenchReference(
        self, ref: Any, project_id: str, lang: Any = "zh"
    ) -> tuple[Any, str]:
        """Camel-case alias expected by sibling mixins; returns (canonical, data)."""
        return await AssistantWorkbenchMixin.workbench_reference(self, ref, project_id, lang)

    async def workbench_reference(
        self, ref: Any, project: str, lang: Any = "zh"
    ) -> tuple[Any, str]:
        """Resolve and serialize one reference; raises WorkbenchReferenceUnavailableError when absent."""
        ref_type = _trim(_get(ref, "type", "Type", default=""))
        ref_id = _trim(_get(ref, "id", "ID", default=""))

        def allowed(item_project: str, shared: bool) -> bool:
            return project != "" and (item_project == project or shared)

        data: Any = None
        if ref_type == "issue":
            issue = await _repo_call(self, ("issues",), ("issue", "Issue"), ref_id, default=None)
            if issue is None or _trim(_get(issue, "project_id", "ProjectID", default="")) != project:
                issue = None
            if issue is not None:
                _set(ref, _trim(_get(issue, "title", "Title", default="")), "name", "Name")
                issue_data = _build_issue_wire(issue)
                branch = _trim(_get(issue, "base_branch", "BaseBranch", default=""))
                if branch:
                    issue_data["baseBranch"] = branch
                if _issue_without_sop(issue):
                    issue_data["sopMode"] = "none"
                else:
                    wf_id = _trim(_get(issue, "workflow_id", "WorkflowID", default=""))
                    if wf_id:
                        wf = await _repo_call(self, ("catalog",), ("workflow", "Workflow"), wf_id, default=None)
                        if wf is not None and workflow_visible_to_project(wf, project):
                            localized = _localized_workflow(wf, lang)
                            issue_data["workflowId"] = _trim(_get(localized, "id", "ID", default="")) or wf_id
                            issue_data["workflowName"] = str(
                                _get(localized, "name", "Name", default="") or ""
                            )
                    bound = await self.issue_bound_sops(issue, lang)
                    if bound:
                        issue_data["boundSops"] = bound
                atts = await _repo_call(
                    self, ("issues",), ("issue_attachments", "IssueAttachments"), _trim(_get(issue, "id", "ID", default="")), default=[]
                )
                if atts:
                    issue_data["attachments"] = list(atts)
                imgs = await _repo_call(
                    self, ("issues",), ("issue_images", "IssueImages"), _trim(_get(issue, "id", "ID", default="")), default=[]
                )
                if imgs:
                    issue_data["images"] = list(imgs)
                data = issue_data
        elif ref_type == "sop":
            wf = await _repo_call(self, ("catalog",), ("workflow", "Workflow"), ref_id, default=None)
            wf_project = _trim(_get(wf, "project_id", "ProjectID", default="")) if wf is not None else ""
            wf_shared = bool(_get(wf, "shared", "Shared", default=False)) if wf is not None else False
            wf_generic = bool(_get(wf, "generic", "Generic", default=False)) if wf is not None else False
            if wf is not None and ((wf_generic and project != "") or allowed(wf_project, wf_shared)):
                wf = _localized_workflow(wf, lang)
                _set(ref, str(_get(wf, "name", "Name", default="") or ""), "name", "Name")
                role_kb: dict[str, bool] = {}
                for node in _workflow_nodes(wf):
                    if _trim(_get(node, "type", "Type", default="")) == "agent":
                        agent_id = _trim(_get(node, "agent_id", "AgentID", default=""))
                        if agent_id:
                            agent = await _repo_call(self, ("catalog",), ("agent", "Agent"), agent_id, default=None)
                            if agent is not None and bool(_get(agent, "knowledge_base", "KnowledgeBase", default=False)):
                                role_kb[agent_id] = True
                sop_data: dict[str, Any] = {
                    "id": _trim(_get(wf, "id", "ID", default="")),
                    "name": str(_get(wf, "name", "Name", default="") or ""),
                    "status": _trim(_get(wf, "status", "Status", default="")),
                    "nodes": _workflow_nodes(wf),
                    "edges": list(_get(wf, "edges", "Edges", default=None) or []),
                }
                if role_kb:
                    sop_data["roleKnowledgeBase"] = role_kb
                data = sop_data
        elif ref_type == "agent":
            agent = await _repo_call(self, ("catalog",), ("agent", "Agent"), ref_id, default=None)
            if agent is not None and allowed(
                _trim(_get(agent, "project_id", "ProjectID", default="")),
                bool(_get(agent, "shared", "Shared", default=False)),
            ):
                _set(ref, str(_get(agent, "name", "Name", default="") or ""), "name", "Name")
                data = {
                    "id": _trim(_get(agent, "id", "ID", default="")),
                    "name": str(_get(agent, "name", "Name", default="") or ""),
                    "description": str(_get(agent, "description", "Description", default="") or ""),
                    "prompt": str(_get(agent, "prompt", "Prompt", default="") or ""),
                    "knowledgeBase": bool(_get(agent, "knowledge_base", "KnowledgeBase", default=False)),
                }
        elif ref_type == "skill":
            skill = await _repo_call(self, ("catalog",), ("skill", "Skill"), ref_id, default=None)
            if skill is not None and allowed(
                _trim(_get(skill, "project_id", "ProjectID", default="")),
                bool(_get(skill, "shared", "Shared", default=False)),
            ):
                _set(ref, str(_get(skill, "name", "Name", default="") or ""), "name", "Name")
                data = {
                    "id": _trim(_get(skill, "id", "ID", default="")),
                    "name": str(_get(skill, "name", "Name", default="") or ""),
                    "description": str(_get(skill, "description", "Description", default="") or ""),
                    "skill": _skill_name(_trim(_get(skill, "id", "ID", default=""))),
                }
        elif ref_type == "repository":
            repo_obj = await _repo_call(self, ("catalog",), ("repository", "Repository"), ref_id, default=None)
            if repo_obj is not None and project != "" and _trim(_get(repo_obj, "project_id", "ProjectID", default="")) == project:
                _set(ref, str(_get(repo_obj, "name", "Name", default="") or ""), "name", "Name")
                data = {
                    "id": _trim(_get(repo_obj, "id", "ID", default="")),
                    "name": str(_get(repo_obj, "name", "Name", default="") or ""),
                    "projectId": _trim(_get(repo_obj, "project_id", "ProjectID", default="")),
                }
        elif ref_type == "run":
            run = await _repo_call(self, ("runs",), ("run_state", "RunState"), ref_id, default=None)
            if run is not None and project != "" and _run_execution_project(run) == project:
                snapshot = _run_snapshot(run)
                localized_snapshot = _localized_workflow(snapshot, lang) if snapshot is not None else None
                run_name = str(_get(localized_snapshot, "name", "Name", default="") or "") + " · " + _trim(
                    _get(run, "id", "ID", default="")
                )
                _set(ref, run_name, "name", "Name")
                nodes_wire: list[dict[str, Any]] = []
                raw_nodes = _get(run, "nodes", "Nodes", default=None)
                node_items = raw_nodes.items() if isinstance(raw_nodes, dict) else []
                for node_key, node in node_items:
                    if node is None:
                        continue
                    node_id = _trim(node_key)
                    nodes_wire.append(
                        {
                            "id": node_id,
                            "agentId": run_node_agent_id(run, node_id),
                            "status": _trim(_get(node, "status", "Status", default="")),
                            "attempt": int(_get(node, "attempt", "Attempt", default=0) or 0),
                            "reworkCount": int(_get(node, "rework_count", "ReworkCount", default=0) or 0),
                            "output": truncate_runes(str(_get(node, "output", "Output", default="") or ""), 4000),
                            "error": truncate_runes(str(_get(node, "error", "Error", default="") or ""), 2000),
                        }
                    )
                data = {
                    "id": _trim(_get(run, "id", "ID", default="")),
                    "status": _trim(_get(run, "status", "Status", default="")),
                    "input": _get(run, "input", "Input", default="") or "",
                    "nodes": nodes_wire,
                    "pauseRequested": bool(_get(run, "pause_requested", "PauseRequested", default=False)),
                    "cancelRequested": bool(_get(run, "cancel_requested", "CancelRequested", default=False)),
                }
        if data is None:
            raise WorkbenchReferenceUnavailableError(
                f"{ERR_WORKBENCH_REFERENCE_UNAVAILABLE}：{ref_type}/{ref_id}"
            )
        raw = _go_json(data)
        return ref, truncate_runes(raw, WORKBENCH_REFERENCE_DATA_LIMIT)

    async def accessible_workbench_reference(
        self, request: Any, user_id: int, ref: Any, current_project: str
    ) -> tuple[Any, str]:
        project = current_project
        shared = False
        ref_id = _trim(_get(ref, "id", "ID", default=""))
        ref_type = _trim(_get(ref, "type", "Type", default=""))
        if ref_type == "issue":
            issue = await _repo_call(self, ("issues",), ("issue", "Issue"), ref_id, default=None)
            if issue is not None:
                project = _trim(_get(issue, "project_id", "ProjectID", default=""))
        elif ref_type == "run":
            run = await _repo_call(self, ("runs",), ("run_state", "RunState"), ref_id, default=None)
            if run is not None:
                project = _run_execution_project(run)
        elif ref_type == "repository":
            repo_obj = await _repo_call(self, ("catalog",), ("repository", "Repository"), ref_id, default=None)
            if repo_obj is not None:
                project = _trim(_get(repo_obj, "project_id", "ProjectID", default=""))
        elif ref_type == "agent":
            agent = await _repo_call(self, ("catalog",), ("agent", "Agent"), ref_id, default=None)
            if agent is not None:
                project = _trim(_get(agent, "project_id", "ProjectID", default=""))
                shared = bool(_get(agent, "shared", "Shared", default=False))
        elif ref_type == "skill":
            skill = await _repo_call(self, ("catalog",), ("skill", "Skill"), ref_id, default=None)
            if skill is not None:
                project = _trim(_get(skill, "project_id", "ProjectID", default=""))
                shared = bool(_get(skill, "shared", "Shared", default=False))
        elif ref_type == "sop":
            wf = await _repo_call(self, ("catalog",), ("workflow", "Workflow"), ref_id, default=None)
            if wf is not None:
                project = _trim(_get(wf, "project_id", "ProjectID", default=""))
                shared = bool(_get(wf, "shared", "Shared", default=False)) or bool(
                    _get(wf, "generic", "Generic", default=False)
                )
        if not shared and not await self.workbench_project_allowed(request, project, user_id):
            raise PermissionError("无权访问引用对象")
        if current_project != "" and not shared and project != current_project:
            raise PermissionError(ERR_FOREIGN_REFERENCE)
        resolve_project = project
        if shared:
            resolve_project = current_project or project or "shared"
        lang = _lang(request)
        canonical, data = await AssistantWorkbenchMixin.workbench_reference(
            self, ref, resolve_project, lang
        )
        _set(canonical, project, "project_id", "ProjectID")
        _set(canonical, "", "project_name", "ProjectName")
        project_obj = await _repo_call(self, ("projects",), ("project", "Project"), project, default=None) if project else None
        if project_obj is not None:
            _set(canonical, str(_get(project_obj, "name", "Name", default="") or ""), "project_name", "ProjectName")
        return canonical, data

    async def authorize_workbench_turn(self, request: Any, req: Any, user_id: int) -> None:
        project_id = _trim(_get(req, "project_id", "ProjectID", "projectId", default=""))
        if not await self.workbench_project_allowed(request, project_id, user_id):
            raise PermissionError(ERR_NOT_PROJECT_MEMBER)
        session_id = _trim(_get(req, "session_id", "SessionID", "sessionId", default=""))
        if session_id != "":
            owner = await _storage_owner_async(self, session_id, int(user_id or 0))
            old = await _repo_call(self, ("assistant",), ("assistant_session", "AssistantSession"), owner, session_id, default=None)
            if old is not None and _trim(_get(old, "project_id", "ProjectID", default="")) != project_id:
                raise PermissionError("会话属于其他项目，请新建会话")

    async def prepare_workbench_context(self, request: Any, req: Any, user: Any) -> None:
        user_id = int(_get(user, "id", "ID", default=0) or 0)
        await self.authorize_workbench_turn(request, req, user_id)
        await self.build_workbench_context(request, req, user)

    async def _context_session(self, req: Any, user_id: int) -> Any:
        session_id = _trim(_get(req, "session_id", "SessionID", "sessionId", default=""))
        if session_id == "":
            return None
        owner = await _storage_owner_async(self, session_id, user_id)
        return await _repo_call(self, ("assistant",), ("assistant_session", "AssistantSession"), owner, session_id, default=None)

    async def build_workbench_context(self, request: Any, req: Any, user: Any) -> None:
        user_id = int(_get(user, "id", "ID", default=0) or 0)
        if _is_sop_designer_request(req):
            from .assistant_sop_designer import AssistantSopDesignerMixin

            await AssistantSopDesignerMixin.prepare_sop_designer_context(self, request, req, user)
            return
        from .assistant_schedule_assets import AssistantScheduleAssetsMixin

        def _assets_ctx_of(value: Any) -> Any:
            if value is None:
                return None
            if isinstance(value, dict):
                if value.get("scheduled_assets") is not None:
                    return value
                if hasattr(value, "version"):
                    return {"scheduled_assets": value}
                return None
            if hasattr(value, "version") or hasattr(value, "project_id"):
                return {"scheduled_assets": value}
            return None

        assets_ctx: Any = None
        for container in (getattr(request, "state", None), getattr(request, "scope", None), req):
            if container is None:
                continue
            found = _assets_ctx_of(getattr(container, "_hhcortex_scheduled_assets", None))
            if found is None and isinstance(container, dict):
                found = _assets_ctx_of(container.get("scheduled_assets"))
            if found is None:
                found = _assets_ctx_of(getattr(container, "scheduled_assets", None))
            if found is not None:
                assets_ctx = found
                break
        await AssistantScheduleAssetsMixin.validate_scheduled_assets(
            self, assets_ctx, _trim(_get(req, "project_id", "ProjectID", "projectId", default=""))
        )
        project_id = _trim(_get(req, "project_id", "ProjectID", "projectId", default=""))
        run_id = _trim(_get(req, "run_id", "RunID", "runId", default=""))
        lang = _get(req, "language", "Language", default="zh")
        messages = list(_get(req, "messages", "Messages", default=None) or [])
        model = _trim(_get(req, "model", "Model", default=""))
        approval_mode = _trim(_get(req, "approval_mode", "ApprovalMode", "approvalMode", default=""))
        session = await self._context_session(req, user_id)
        historical: set[str] = set()
        if (
            session is not None
            and not bool(_get(session, "shared", "Shared", default=False))
            and _trim(_get(session, "project_id", "ProjectID", default="")) == project_id
        ):
            for message in _session_messages(session):
                for attachment in _message_attachments(message):
                    ident = _trim(_get(attachment, "id", "ID", default=""))
                    if ident:
                        historical.add(ident)
        attachment_ids: dict[str, bool] = {}
        attachment_owners: dict[str, int] = {}
        _set(req, attachment_ids, "attachment_ids", "AttachmentIDs", "attachmentIds")
        _set(req, attachment_owners, "attachment_owners", "AttachmentOwners", "attachmentOwners")
        _set(req, False, "issue_unavailable", "IssueUnavailable")
        engine, _rest = _assistant_model_engine(model)
        is_pi = engine == "pi"
        ctx: list[str] = []
        issue_id = ""
        if session is not None:
            issue_id = _trim(_get(session, "issue_id", "IssueID", default=""))
        if (
            session is not None
            and issue_id != ""
            and not bool(_get(session, "shared", "Shared", default=False))
            and run_id == ""
        ):
            try:
                _canonical, data = await AssistantWorkbenchMixin.workbench_reference(
                    self, {"type": "issue", "id": issue_id}, project_id, lang
                )
            except WorkbenchReferenceUnavailableError:
                _set(req, True, "issue_unavailable", "IssueUnavailable")
                ctx.append(
                    _lang_text(
                        lang,
                        "原关联主需求当前不可用。可根据会话历史继续对话；用户要求操作原需求时，先说明其不可用，由用户指定有效目标。\n",
                        "The linked primary requirement is unavailable. Continue using the conversation history. If the user requests work on that requirement, explain that it is unavailable and ask for a valid target.\n",
                    )
                )
            else:
                referenced = list(_get(req, "referenced_issue_ids", "ReferencedIssueIDs", default=None) or [])
                if issue_id not in referenced:
                    referenced.append(issue_id)
                _set(req, referenced, "referenced_issue_ids", "ReferencedIssueIDs")
                ctx.append(
                    _lang_text(lang, "当前会话关联的主需求（每轮从平台读取的最新数据）：", "Primary requirement linked to this conversation (fresh platform data): ")
                    + str(data)
                    + _lang_text(
                        lang,
                        "\n这是持续的需求上下文；其他 @需求只供本条消息参考。关联不会自动创建或派发运行，也不会改变会话可见范围。\n",
                        "\nThis is ongoing context. Other mentioned requirements are references for the current message. Linking does not start or dispatch a run or change who can see the conversation.\n",
                    )
                )
        if is_pi:
            ctx.append(
                _lang_text(
                    lang,
                    "当前任务以 runId 为准。普通会话引用提供上下文。@角色表示由你在本会话按角色要求直接完成任务。\n",
                    "Use runId to identify the current task. Ordinary conversation references provide context. A role mention asks you to apply that role and do the work directly in this session.\n",
                )
            )
        else:
            ctx.append(
                _lang_text(
                    lang,
                    "当前任务以 runId 为准；普通会话引用只提供上下文。@角色表示让该角色作为子 Agent 来做这件事。\n",
                    "Use runId to identify the current task. Ordinary conversation references only provide context. A role mention means the user wants that role to work on the request as a subagent.\n",
                )
            )
        ctx.append(
            _lang_text(
                lang,
                "交付链接只用真实可访问且已核对的地址。保留示例域名（如 git.example.com）只作示例说明，不作为结果或交付入口。执行机文件用 workbench_publish_artifact 发布后再指向对话产物；已授权工作区中可预览的页面可用浏览器里核实过的工作区地址。\n",
                "Share only verified, accessible delivery links. Example hosts such as git.example.com are for illustrations. Publish files from the execution machine with workbench_publish_artifact before linking to them. For a page in an authorized workspace, use its verified browser URL.\n",
            )
        )
        ctx.append(
            _lang_text(
                lang,
                "会话范围：未绑定项目的个人会话只对本人可见。普通项目会话及已发送附件对有项目访问权的用户可见；不含个人知识库引用的普通项目会话，其他登录用户持链接也可只读查看。LOOP 运行会话另需运行项目的访问权。区分界面的可见范围和本轮获得的上下文，不要声称已读取未提供的其他会话。\n",
                "Unassigned personal conversations are private to their owner. Project members can see project conversations and their sent attachments. For project conversations without private knowledge references, other signed-in users with the link have read-only access. A LOOP run conversation requires access to the run's project. Distinguish who can view a conversation from the context you received. Do not claim to have read other conversations.\n",
            )
        )
        if session is not None and _trim(_get(session, "parent_session_id", "ParentSessionID", default="")) != "":
            ctx.append(
                _lang_text(
                    lang,
                    "这是编辑消息后的讨论分支。原会话后续执行过的文件修改和平台变更不会回退，可能已经存在；写入前先读取真实状态，避免重复导入、创建或派发。历史 inherited 草稿仅供参考，不可认为它们在当前分支重新执行。\n",
                    "The edited message created a conversation branch. Later changes from the original conversation may still exist. Read the actual state before writing to avoid duplicate imports, creation, or dispatch. Inherited drafts are historical references and did not run again in this branch.\n",
                )
            )
        if run_id != "":
            _canonical, text = await AssistantWorkbenchMixin.workbench_reference(
                self, {"type": "run", "id": run_id}, project_id, lang
            )
            run = await _repo_call(self, ("runs",), ("run_state", "RunState"), run_id, default=None)
            try:
                from .project_access import project_writer_allowed

                writer_ok = await project_writer_allowed(
                    request, getattr(self, "server", None), _run_project_id(run, "") if run is not None else "", user_id
                )
            except Exception:
                writer_ok = True
            if not writer_ok:
                raise PermissionError("只读成员不能在任务会话中执行 Agent 或修改工作区")
            ctx.append(
                _lang_text(lang, "当前 LOOP 运行：", "Current LOOP run: ")
                + str(text)
                + _lang_text(
                    lang,
                    "\nLOOP 推进沿用既有暂停、审批、拒绝和重试接口。工作区工具用于停止后的修改与验证。\n",
                    "\nUse the existing pause, approval, rejection, and retry APIs to advance the LOOP. Use workspace tools for changes and verification once it stops.\n",
                )
            )
        roles: list[Any] = list(_get(req, "roles", "Roles", default=None) or [])
        skills: list[Any] = list(_get(req, "skills", "Skills", default=None) or [])
        mentioned: list[Any] = []
        mentioned_skills: list[Any] = []
        mentioned_sops: list[Any] = []
        issue_sops: list[Any] = []
        referenced_issues = list(_get(req, "referenced_issue_ids", "ReferencedIssueIDs", default=None) or [])

        def add_skill(skill: Any) -> None:
            skill_id = _trim(_get(skill, "id", "ID", default=""))
            for known in skills:
                if _trim(_get(known, "id", "ID", default="")) == skill_id:
                    return
            skills.append(skill)

        async def add_role(role: Any) -> Any:
            role_id = _trim(_get(role, "id", "ID", default=""))
            for known in roles:
                known_role = _get(known, "role", "Role", default=None)
                if known_role is not None and _trim(_get(known_role, "id", "ID", default="")) == role_id:
                    return known
            from .assistant_subagents import RoleSubagent, resolve_role_subagent

            resolved = await resolve_role_subagent(self, role, project_id, user_id)
            if not isinstance(resolved, RoleSubagent) or resolved.role is None:
                resolved = RoleSubagent(role=role)
            roles.append(resolved)
            return resolved

        if project_id != "":
            for role in await _repo_call(self, ("catalog",), ("agents", "Agents"), default=[]) or []:
                if _trim(_get(role, "project_id", "ProjectID", default="")) == project_id:
                    await add_role(role)
        for index, message in enumerate(messages):
            refs = _message_refs(message)
            attachments = _message_attachments(message)
            if len(refs) > 12 or len(attachments) > WORKBENCH_ATTACHMENT_COUNT:
                raise ValueError("单条消息最多引用 12 个对象、附加 8 个文件")
            is_last = index == len(messages) - 1
            new_refs = list(refs)
            for j, ref in enumerate(refs):
                ref_type = _trim(_get(ref, "type", "Type", default=""))
                ref_id = _trim(_get(ref, "id", "ID", default=""))
                if not is_last:
                    if ref_type == "agent":
                        agent = await _repo_call(self, ("catalog",), ("agent", "Agent"), ref_id, default=None)
                        if (
                            agent is not None
                            and project_id != ""
                            and (
                                _trim(_get(agent, "project_id", "ProjectID", default="")) == project_id
                                or bool(_get(agent, "shared", "Shared", default=False))
                            )
                        ):
                            await add_role(agent)
                    if ref_type == "skill":
                        skill = await _repo_call(self, ("catalog",), ("skill", "Skill"), ref_id, default=None)
                        if skill is not None and (
                            project_id == ""
                            or _trim(_get(skill, "project_id", "ProjectID", default="")) == project_id
                            or bool(_get(skill, "shared", "Shared", default=False))
                        ):
                            add_skill(skill)
                    continue
                if ref_type == PAGE_ELEMENT_REFERENCE:
                    try:
                        canonical, page_text = page_element_context(ref)
                    except Exception as exc:
                        raise ValueError(str(exc)) from exc
                    new_refs[j] = canonical
                    ctx.append(_lang_text(lang, "引用（数据）：", "Reference (data): ") + page_text + "\n")
                    continue
                if run_id != "":
                    run_obj = await _repo_call(self, ("runs",), ("run_state", "RunState"), run_id, default=None)
                    if run_obj is None or not await self.task_reference_allowed(run_obj, ref_type, ref_id):
                        raise ValueError("只能引用当前任务的角色、需求、LOOP 和仓库")
                try:
                    canonical, text = await self.accessible_workbench_reference(request, user_id, ref, project_id)
                except WorkbenchReferenceUnavailableError:
                    if ref_type == "issue":
                        raise ValueError(
                            "本条消息中的需求引用已不可用。移除引用后可继续发送，也可以选择其他需求。"
                        ) from None
                    raise
                new_refs[j] = canonical
                if not is_pi or ref_type != "agent":
                    ctx.append(_lang_text(lang, "引用（数据）：", "Reference (data): ") + str(text) + "\n")
                if ref_type == "agent":
                    agent = await _repo_call(self, ("catalog",), ("agent", "Agent"), ref_id, default=None)
                    if agent is not None:
                        mentioned.append(await add_role(agent))
                if ref_type == "skill":
                    skill = await _repo_call(self, ("catalog",), ("skill", "Skill"), ref_id, default=None)
                    if skill is not None:
                        add_skill(skill)
                        mentioned_skills.append(skill)
                if ref_type == "sop":
                    wf = await _repo_call(self, ("catalog",), ("workflow", "Workflow"), ref_id, default=None)
                    if wf is not None:
                        mentioned_sops.append(_localized_workflow(wf, lang))
                if ref_type == "issue":
                    if ref_id and ref_id not in referenced_issues:
                        referenced_issues.append(ref_id)
                    if project_id != "":
                        issue = await _repo_call(self, ("issues",), ("issue", "Issue"), ref_id, default=None)
                        issue_wf = _trim(_get(issue, "workflow_id", "WorkflowID", default="")) if issue is not None else ""
                        if (
                            issue is not None
                            and _trim(_get(issue, "project_id", "ProjectID", default="")) == project_id
                            and issue_wf != ""
                        ):
                            wf = await _repo_call(self, ("catalog",), ("workflow", "Workflow"), issue_wf, default=None)
                            if wf is not None and (
                                bool(_get(wf, "generic", "Generic", default=False))
                                or _trim(_get(wf, "project_id", "ProjectID", default="")) == project_id
                                or bool(_get(wf, "shared", "Shared", default=False))
                            ):
                                issue_sops.append(_localized_workflow(wf, lang))
            _set(message, new_refs, "references", "References")
            new_attachments: list[Any] = []
            stored_messages = _session_messages(session) if session is not None else []
            for j, attachment in enumerate(attachments):
                ident = _trim(_get(attachment, "id", "ID", default=""))
                attachment_owner = user_id
                if session is not None and index < len(stored_messages):
                    stored_message = stored_messages[index]
                    attachment_owner = int(_get(stored_message, "author_id", "AuthorID", default=0) or 0)
                    if attachment_owner == 0:
                        attachment_owner = int(_get(session, "user_id", "UserID", default=0) or 0)
                record, _path, load_err = _load_record(attachment_owner, ident)
                record_project = _record_project_id(record) if load_err is None else ""
                if load_err is not None or (
                    record_project != project_id and not (record_project == "" and ident in historical)
                ):
                    raise ValueError("附件不存在或不属于当前用户和项目")
                new_attachments.append(_record_attachment(record))
                attachment_ids[ident] = True
                attachment_owners[ident] = attachment_owner
            _set(message, new_attachments, "attachments", "Attachments")
        _set(req, referenced_issues, "referenced_issue_ids", "ReferencedIssueIDs")
        _set(req, roles, "roles", "Roles")
        _set(req, skills, "skills", "Skills")
        _set(req, attachment_ids, "attachment_ids", "AttachmentIDs", "attachmentIds")
        _set(req, attachment_owners, "attachment_owners", "AttachmentOwners", "attachmentOwners")
        prefs = await _repo_call(self, ("assistant",), ("assistant_preferences", "AssistantPreferences"), user_id, default=None)
        direct_role_turn = is_pi and len(mentioned) > 0
        if direct_role_turn and prefs is not None:
            _set(prefs, False, "proactive_roles", "ProactiveRoles")
        if roles and not direct_role_turn:
            ctx.append(
                _lang_text(
                    lang,
                    "派发角色时使用当前 CLI 的原生子 Agent 工具。具名子 Agent 可按角色标识选择；只有通用子 Agent 时，把角色说明和绑定技能随任务交给它。写清任务背景、相关仓库或文件和期望产物，等子 Agent 返回后核对结果。\n",
                    "Use the current CLI's native subagent tools to delegate role work. Select the role identifier when named agents are available. With a general-purpose agent, include the role instructions and bound skills in the task. Give the agent the background, relevant repository or files, and expected deliverables. Wait for its result and verify it.\n",
                )
            )
            if not bool(_get(prefs, "proactive_roles", "ProactiveRoles", default=False) if prefs is not None else False):
                ctx.append(
                    _lang_text(
                        lang,
                        "用户明确要求某个角色时才派发对应的平台角色。只提及技能时，按技能要求处理。\n",
                        "Delegate to a platform role only when the user explicitly asks for that role. A skill request calls for using the skill.\n",
                    )
                )
            ctx.append(
                _lang_text(
                    lang,
                    "继续同一角色的工作时，优先用当前 CLI 支持的方式复用已有子 Agent 的上下文。任务无关、需要并行、用户要求新开或复用失败时，派发新的子 Agent。\n",
                    "For follow-up work by the same role, reuse the existing subagent's context when the CLI supports it. Start a new subagent for unrelated or parallel work, when requested, or when reuse fails.\n",
                )
            )
        has_sop = False
        for wf in await _repo_call(self, ("catalog",), ("workflows", "Workflows"), default=[]) or []:
            if project_id != "" and _trim(_get(wf, "project_id", "ProjectID", default="")) == project_id:
                has_sop = True
                break
        try:
            from .assistant_proposals import (
                assistant_bound_skills_context,
                assistant_instructions_context,
                assistant_memory_context,
                delegation_context,
            )

            ctx.append(delegation_context(req, prefs, _normalize_approval_mode(approval_mode), has_sop))
            ctx.append(assistant_instructions_context(prefs, lang))
        except Exception:
            pass
        bound_skills: list[Any] = []
        for skill_ref in list(_get(prefs, "skills", "Skills", default=None) or []) if prefs is not None else []:
            skill_id = _trim(_get(skill_ref, "id", "ID", default="") if not isinstance(skill_ref, str) else skill_ref)
            skill = await _repo_call(self, ("catalog",), ("skill", "Skill"), skill_id, default=None)
            if skill is not None and (
                bool(_get(skill, "shared", "Shared", default=False))
                or (project_id != "" and _trim(_get(skill, "project_id", "ProjectID", default="")) == project_id)
            ):
                add_skill(skill)
                bound_skills.append(skill)
        try:
            ctx.append(assistant_bound_skills_context(bound_skills, lang))
            ctx.append(assistant_memory_context(prefs, lang))
        except Exception:
            pass
        if roles and not direct_role_turn and session is not None:
            from .assistant_subagents import role_agent_ids, role_subagent_name

            ids = role_agent_ids(_session_messages(session))
            reuse: list[str] = []
            for role in roles:
                role_obj = _get(role, "role", "Role", default=None)
                role_id = _trim(_get(role_obj, "id", "ID", default="")) if role_obj is not None else ""
                name = role_subagent_name(role_id)
                agent_id = ids.get(name, "")
                if agent_id:
                    reuse.append(
                        _lang_text(lang, "「", "\"")
                        + str(_get(role_obj, "name", "Name", default="") or "")
                        + _lang_text(lang, "」", "\" ")
                        + name
                        + " → agent ID "
                        + agent_id
                        + _lang_text(lang, "；", "; ")
                    )
            if reuse:
                ctx.append(
                    _lang_text(lang, "这些角色在本对话里已有子 Agent：", "These roles already have subagents in this conversation: ")
                    + "".join(reuse).strip()
                    + "\n"
                )
        from .assistant_subagents import (
            role_skill_instructions,
            role_subagent_name,
            subagent_role_prompt,
            subagent_rules,
        )

        if direct_role_turn:
            ctx.append(
                _lang_text(
                    lang,
                    "\n## 本轮角色任务\n按以下角色说明和规则，由你在本会话执行本轮任务并向用户交付结果。\n",
                    "\n## Roles for this turn\nFollow the role instructions and rules below. Do the work in this session and deliver the result to the user yourself.\n",
                )
            )
            included: set[str] = set()
            for role in mentioned:
                role_obj = _get(role, "role", "Role", default=None)
                role_id = _trim(_get(role_obj, "id", "ID", default="")) if role_obj is not None else ""
                if role_id in included:
                    continue
                included.add(role_id)
                ctx.append("\n### " + str(_get(role_obj, "name", "Name", default="") or "") + "\n")
                brief = subagent_role_prompt(str(_get(role_obj, "prompt", "Prompt", default="") or ""))
                description = _trim(_get(role_obj, "description", "Description", default=""))
                if description and description != brief:
                    ctx.append(description + "\n")
                ctx.append(
                    brief
                    + subagent_rules(list(_get(role, "rules", "Rules", default=None) or []))
                    + role_skill_instructions(list(_get(role, "skills", "Skills", default=None) or []), lang)
                    + "\n"
                )
        elif mentioned:
            dispatch = "".join(
                _lang_text(lang, "「", "\"")
                + str(_get(_get(role, "role", "Role"), "name", "Name", default="") or "")
                + _lang_text(lang, "」→ ", "\" → ")
                + role_subagent_name(_trim(_get(_get(role, "role", "Role"), "id", "ID", default="")))
                + _lang_text(lang, "；", "; ")
                for role in mentioned
            )
            ctx.append(
                _lang_text(lang, "用户本轮 @ 了角色：", "The user mentioned these roles: ")
                + dispatch
                + _lang_text(
                    lang,
                    "用当前 CLI 的原生工具派发给对应子 Agent。多个角色的任务互不依赖时可并行。当前 CLI 无法派发时，如实说明，并按角色说明处理可完成的部分。\n",
                    "Delegate to those subagents using the current CLI's native tools. Independent roles can run in parallel. If the CLI cannot delegate, explain that and use the role instructions for work you can complete.\n",
                )
            )
        if mentioned_skills:
            use = "".join(
                _lang_text(lang, "「", "\"")
                + str(_get(skill, "name", "Name", default="") or "")
                + _lang_text(lang, "」→ skill=", "\" → skill=")
                + _skill_name(_trim(_get(skill, "id", "ID", default="")))
                + _lang_text(lang, "；", "; ")
                for skill in mentioned_skills
            )
            ctx.append(
                _lang_text(lang, "用户本轮 @ 了技能：", "The user mentioned these skills: ")
                + use
                + _lang_text(
                    lang,
                    "按当前 CLI 支持的方式加载这些技能并遵循说明。如果委派任务，把技能名称写入子 Agent 的任务说明。\n",
                    "Load these skills using the current CLI's skill mechanism and follow their instructions. When delegating, name the skills in the subagent task.\n",
                )
            )
        if run_id == "" and mentioned_sops:
            sops = "".join(
                _lang_text(lang, "「", "\"")
                + str(_get(wf, "name", "Name", default="") or "")
                + _lang_text(lang, "」(id=", "\" (id=")
                + _trim(_get(wf, "id", "ID", default=""))
                + _lang_text(lang, ")；", "); ")
                for wf in mentioned_sops
            )
            ctx.append(
                _lang_text(lang, "用户本轮 @ 了 SOP：", "The user mentioned these LOOPs: ")
                + sops
                + _lang_text(
                    lang,
                    "若用户要求执行或触发该 SOP，必须通过 runs_start（或对已有需求调用 issues_dispatch；非完全权限模式先用 workbench_tool_schema 查参数后放入 submit_assistant_reply 的 drafts）发起真实 SOP 运行，严禁在当前对话内直接代跑 SOP（门禁与产物契约仅在 SOP 运行时装配与强制校验）。若用户只是询问、修改该 SOP 定义，或希望结合该 SOP / 角色关联的知识库做内容概述、方案评估与判断，当前用户名下已匹配的个人知识库工具已自动挂载到本对话，可先调用知识库检索/读取工具查阅真实文档后再给出判断。\n",
                    "To execute the LOOP, start an actual run with runs_start or issues_dispatch for an existing requirement. In confirmation mode, read the schema with workbench_tool_schema and submit a draft via submit_assistant_reply. Only a platform run enforces gates and deliverable contracts. For questions about a definition or related knowledge, search and read the attached knowledge tools before answering.\n",
                )
            )
        if run_id == "" and issue_sops:
            seen_sop = {_trim(_get(wf, "id", "ID", default="")) for wf in mentioned_sops}
            sops = ""
            for wf in issue_sops:
                wf_id = _trim(_get(wf, "id", "ID", default=""))
                if wf_id in seen_sop:
                    continue
                seen_sop.add(wf_id)
                sops += (
                    _lang_text(lang, "「", "\"")
                    + str(_get(wf, "name", "Name", default="") or "")
                    + _lang_text(lang, "」(id=", "\" (id=")
                    + wf_id
                    + _lang_text(lang, ")；", "); ")
                )
            if sops:
                ctx.append(
                    _lang_text(lang, "用户本轮 @ 的需求已绑定 SOP：", "The mentioned requirements already have these LOOPs: ")
                    + sops
                    + _lang_text(
                        lang,
                        "若用户要求执行、派发或推进该需求，必须通过 issues_dispatch（非完全权限模式先用 workbench_tool_schema 查参数后放入 submit_assistant_reply 的 drafts）发起真实 SOP 运行，严禁在当前对话内直接代跑 SOP（门禁与产物契约仅在 SOP 运行时装配与强制校验）。",
                        "To execute or advance the requirement, start a real run with issues_dispatch. In confirmation mode, read the schema and use submit_assistant_reply. Only the platform run enforces gates and deliverable contracts. ",
                    )
                    + clarification_dispatch_prompt(lang)
                    + _lang_text(
                        lang,
                        "若用户只是围绕该需求提问、讨论，或希望结合关联知识库做概述与判断，该 SOP 节点/角色关联的个人知识库工具已自动挂载到本对话，先调用知识库检索/读取工具查阅真实文档后再回答。\n",
                        "To discuss the requirement or evaluate its linked knowledge, use the attached knowledge search and read tools first.\n",
                    )
                )
        if run_id == "":
            ctx.append(
                _lang_text(
                    lang,
                    "用户要求交付 SOP 时，先说明将交付可预览的文件还是平台 LOOP 草稿。明确要求存为 LOOP 草稿时，只使用用户指定的附件、已确认的对话内容或在已授权工作区中核实过的文件。保留步骤、人工门禁和交付产物，并核对项目、角色和依赖。文件不可读或有多份来源时先请用户提供或选择，不猜路径；按当前项目提交待确认的 workflows_save 草稿，不直接发布或运行。\n",
                    "When delivering a SOP, clarify the intended deliverable format if needed: a previewable file or a LOOP draft. When asked for a LOOP draft, use only the user's specified attachments, confirmed conversation content, or a verified file in an authorized workspace. Preserve steps, human gates, and artifacts. Check the project, roles, and prerequisites. Ask for the file or choice when there is no accessible source or several candidates. Submit a confirmation-required workflows_save draft for the current project.\n",
                )
            )
            note = await self.link_mentioned_issue(req, user)
            if note:
                ctx.append(note + "\n")
            note = await self.workspace_turn_context(req, user)
            if note:
                ctx.append(note + "\n")
        if run_id != "":
            ctx.append(
                _lang_text(
                    lang,
                    "你是 Main Bot。先核对当前任务运行状态；LOOP 执行中只读查看，停止后才能接管工作区。需要编程时先调用 workbench_workspace_open；handoff=true 时只回复一句「好的。」并结束本阶段，不向用户解释交接等内部机制，让平台自动续接 CLI，handoff=false 时先用 runs_pause 或 runs_cancel 停下 LOOP，之后使用原生文件、补丁和命令工具修改并验证。工作区不可用时如实说明，不要假装修改成功。\n",
                    "Read the run status first. An active LOOP is read-only. For coding, call workbench_workspace_open. If handoff=true, reply only “Okay.” and stop this phase so the platform can resume it. If handoff=false, pause or cancel the run before using native tools to change and verify files. Report when the workspace is unavailable.\n",
                )
            )
            ctx.append(
                _lang_text(
                    lang,
                    "当前任务有一个真实 Chromium（Agent 浏览器），用户在任务面板实时看到并可接管，阶段 Agent 也用同一个浏览器：workbench_browser_navigate 打开网页，workbench_browser_snapshot 读取页面文本和带 ref 的可交互元素，workbench_browser_click/type/press 操作，workbench_browser_screenshot 查看画面，workbench_browser_tabs 管理标签页。用户让你打开或操作网页时直接使用它们，不要声称没有浏览器，也不要用 curl 抓取代替；页面被用户改动时以最新快照为准。\n",
                    "This run shares a live Chromium browser with the user and node agents. Use workbench_browser_navigate, workbench_browser_snapshot, workbench_browser_click/type/press, workbench_browser_screenshot, and workbench_browser_tabs. Use the browser for page requests and take a new snapshot after the user changes the page.\n",
                )
            )
        _set(req, beijing_timestamps("".join(ctx)), "context_text", "ContextText")

    # -- issue-bound SOP helpers ------------------------------------------

    async def issue_bound_sops(self, issue: Any, lang: Any = "zh") -> list[dict[str, Any]]:
        if _issue_without_sop(issue):
            return []
        bindings = _effective_sop_bindings(issue)
        if not bindings:
            return []
        issue_project = _trim(_get(issue, "project_id", "ProjectID", default=""))
        out: list[dict[str, Any]] = []
        for binding in bindings:
            workflow_id = _binding_workflow_id(binding)
            wf = await _repo_call(self, ("catalog",), ("workflow", "Workflow"), workflow_id, default=None)
            if wf is not None and not workflow_visible_to_project(wf, issue_project):
                continue
            item: dict[str, Any] = {}
            if wf is not None and _trim(_get(wf, "name", "Name", default="")) != "":
                localized = _localized_workflow(wf, lang)
                item["name"] = _trim(_get(localized, "name", "Name", default=""))
            item["workflowId"] = workflow_id
            out.append(item)
        return out

    async def issue_bound_sop_labels(self, issue: Any, lang: Any = "zh") -> list[str]:
        if _issue_without_sop(issue):
            return []
        bindings = _effective_sop_bindings(issue)
        if not bindings:
            return []
        issue_project = _trim(_get(issue, "project_id", "ProjectID", default=""))
        out: list[str] = []
        for binding in bindings:
            workflow_id = _binding_workflow_id(binding)
            wf = await _repo_call(self, ("catalog",), ("workflow", "Workflow"), workflow_id, default=None)
            if wf is not None and not workflow_visible_to_project(wf, issue_project):
                continue
            if wf is not None and _trim(_get(wf, "name", "Name", default="")) != "":
                localized = _localized_workflow(wf, lang)
                name = _trim(_get(localized, "name", "Name", default=""))
                out.append(_lang_text(lang, "%s（%s）", "%s (%s)") % (name, workflow_id))
            else:
                out.append(workflow_id)
        return out

    # -- mentioned knowledge references -----------------------------------

    async def resolve_mentioned_knowledge_refs(
        self, user_id: int, project_id: str, saved: Any, messages: list[Any]
    ) -> tuple[list[Any], bool]:
        saved_refs = list(_get(saved, "knowledge_refs", "KnowledgeRefs", default=None) or [])
        if (
            _trim(_get(saved, "run_id", "RunID", default="")) != ""
            or bool(_get(saved, "shared", "Shared", default=False))
            or int(user_id or 0) <= 0
            or (
                int(_get(saved, "user_id", "UserID", default=0) or 0) > 0
                and int(_get(saved, "user_id", "UserID", default=0) or 0) != int(user_id or 0)
            )
            or not messages
        ):
            return saved_refs, False
        last_refs: list[Any] = []
        for message in reversed(messages):
            role = _trim(_get(message, "role", "Role", default=""))
            if role == "" or role == "user":
                last_refs = list(_get(message, "references", "References", default=None) or [])
                break
        if not last_refs:
            return saved_refs, False
        service = _knowledge_service_of(self)
        if service is None:
            return saved_refs, False
        try:
            user_connectors = await gh.await_maybe(
                _knowledge_list_connectors(service, user_id)
            )
        except Exception:
            return saved_refs, False
        user_connectors = list(user_connectors or [])
        enabled_by_id: dict[str, Any] = {}
        for conn in user_connectors:
            if bool(_get(conn, "enabled", "Enabled", default=False)):
                cid = _trim(_get(conn, "id", "ID", default=""))
                if cid:
                    enabled_by_id[cid] = conn
        if not enabled_by_id:
            return saved_refs, False

        sop_node_order: list[str] = []
        sop_node_by_conn: dict[str, Any] = {}

        def add_sop_node_ref(ref: Any) -> None:
            cid = _trim(_get(ref, "connector_id", "connectorId", "ConnectorID", default=""))
            if cid == "" or cid not in enabled_by_id:
                return
            mode = _trim(_get(ref, "mode", "Mode", default=""))
            if mode == "":
                mode = "all"
            existing = sop_node_by_conn.get(cid)
            if existing is None:
                sop_node_order.append(cid)
                sources = list(_get(ref, "sources", "Sources", default=None) or []) if mode == "allowlist" else []
                sop_node_by_conn[cid] = _make_knowledge_ref(cid, mode, sources)
                return
            existing_mode = _trim(_get(existing, "mode", "Mode", default=""))
            if existing_mode == "all" or mode == "all":
                sop_node_by_conn[cid] = _make_knowledge_ref(cid, "all", [])
                return
            seen_src = set()
            merged_src = list(_get(existing, "sources", "Sources", default=None) or [])
            for src in merged_src:
                seen_src.add(src)
            for src in list(_get(ref, "sources", "Sources", default=None) or []):
                if src not in seen_src:
                    seen_src.add(src)
                    merged_src.append(src)
            sop_node_by_conn[cid] = _make_knowledge_ref(
                cid, existing_mode or mode, merged_src
            )

        def allowed(item_project: str, shared: bool) -> bool:
            if project_id == "":
                return item_project == "" or shared
            return item_project == project_id or shared

        role_toggle = False

        async def add_sop_knowledge(wf: Any) -> None:
            nonlocal role_toggle
            for node in _workflow_nodes(wf):
                if _trim(_get(node, "type", "Type", default="")) != "agent":
                    continue
                for nref in list(_get(node, "knowledge_refs", "KnowledgeRefs", default=None) or []):
                    add_sop_node_ref(nref)
                agent_id = _trim(_get(node, "agent_id", "AgentID", default=""))
                if agent_id:
                    agent = await _repo_call(self, ("catalog",), ("agent", "Agent"), agent_id, default=None)
                    if agent is not None and bool(_get(agent, "knowledge_base", "KnowledgeBase", default=False)):
                        role_toggle = True

        for ref in last_refs:
            ref_type = _trim(_get(ref, "type", "Type", default=""))
            ref_id = _trim(_get(ref, "id", "ID", default=""))
            if ref_type == "agent":
                agent = await _repo_call(self, ("catalog",), ("agent", "Agent"), ref_id, default=None)
                if agent is None or not allowed(
                    _trim(_get(agent, "project_id", "ProjectID", default="")),
                    bool(_get(agent, "shared", "Shared", default=False)),
                ):
                    continue
                if bool(_get(agent, "knowledge_base", "KnowledgeBase", default=False)):
                    role_toggle = True
            elif ref_type == "sop":
                wf = await _repo_call(self, ("catalog",), ("workflow", "Workflow"), ref_id, default=None)
                if wf is None or not (
                    bool(_get(wf, "generic", "Generic", default=False))
                    or allowed(
                        _trim(_get(wf, "project_id", "ProjectID", default="")),
                        bool(_get(wf, "shared", "Shared", default=False)),
                    )
                ):
                    continue
                await add_sop_knowledge(wf)
            elif ref_type == "issue":
                issue = await _repo_call(self, ("issues",), ("issue", "Issue"), ref_id, default=None)
                if (
                    issue is None
                    or project_id == ""
                    or _trim(_get(issue, "project_id", "ProjectID", default="")) != project_id
                    or _trim(_get(issue, "workflow_id", "WorkflowID", default="")) == ""
                ):
                    continue
                wf = await _repo_call(
                    self,
                    ("catalog",),
                    ("workflow", "Workflow"),
                    _trim(_get(issue, "workflow_id", "WorkflowID", default="")),
                    default=None,
                )
                if wf is None or not (
                    bool(_get(wf, "generic", "Generic", default=False))
                    or allowed(
                        _trim(_get(wf, "project_id", "ProjectID", default="")),
                        bool(_get(wf, "shared", "Shared", default=False)),
                    )
                ):
                    continue
                await add_sop_knowledge(wf)
        if not sop_node_order and not role_toggle:
            return saved_refs, False

        seen: set[str] = set()
        merged: list[Any] = []
        for ref in saved_refs:
            cid = _trim(_get(ref, "connector_id", "connectorId", "ConnectorID", default=""))
            if cid == "" or cid in seen:
                continue
            seen.add(cid)
            merged.append(ref)
        for cid in sop_node_order:
            if cid in seen:
                continue
            seen.add(cid)
            merged.append(sop_node_by_conn[cid])
        if role_toggle:
            for conn in user_connectors:
                if not bool(_get(conn, "enabled", "Enabled", default=False)):
                    continue
                cid = _trim(_get(conn, "id", "ID", default=""))
                if not cid or cid in seen:
                    continue
                seen.add(cid)
                merged.append(_make_knowledge_ref(cid, "all", []))
        changed = not equal_knowledge_ref_slice(merged, saved_refs) or (
            len(merged) > 0 and not bool(_get(saved, "knowledge_restricted", "KnowledgeRestricted", default=False))
        )
        return merged, changed

    # -- references picker -------------------------------------------------

    async def workbench_references(self, request: Any) -> Any:
        user = await _current_user_safe(self, request)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        user_id = int(_get(user, "id", "ID", default=0) or 0)
        project = _trim(_query_param(request, "projectId"))
        if not await self.workbench_project_allowed(request, project, user_id):
            return gh.json_response({"error": "无权访问该项目"}, 403)
        out: list[Any] = []
        task: Any = None
        run_id = _trim(_query_param(request, "runId"))
        if run_id != "":
            run = await _repo_call(self, ("runs",), ("run_state", "RunState"), run_id, default=None)
            if (
                run is None
                or _run_is_personal_workspace(run)
                or _run_execution_project(run) != project
                or not await self.workbench_project_allowed(request, _run_execution_project(run), user_id)
            ):
                return gh.json_response({"error": "无权访问任务"}, 403)
            task = run
        global_scope = _query_param(request, "scope") == "all"
        q = _trim(_query_param(request, "q")).lower()
        list_workflows = workflow_kind_query(q)
        kind_filter = _query_param(request, "type")
        allowed_projects: dict[str, bool] = {}
        project_names: dict[str, str] = {}
        for p in list(
            await _repo_call(self, ("projects",), ("projects", "Projects"), default=[]) or []
        ):
            pid = _trim(_get(p, "id", "ID", default=""))
            allowed_projects[pid] = await self.workbench_project_allowed(request, pid, user_id)
            project_names[pid] = str(_get(p, "name", "Name", default="") or "")

        async def add(kind: str, ident: str, name: str, object_project: str, shared: bool) -> None:
            if task is not None and not await self.task_reference_allowed(task, kind, ident):
                return
            if kind_filter != "" and kind != kind_filter:
                return
            if global_scope:
                if not shared and not allowed_projects.get(object_project, False):
                    return
            elif project == "" or (object_project != project and not shared):
                return
            if (
                q != ""
                and not (kind == "sop" and list_workflows)
                and q not in (name + " " + ident + " " + project_names.get(object_project, "")).lower()
            ):
                return
            out.append(
                _make_assistant_reference(
                    kind,
                    ident,
                    name,
                    object_project,
                    project_names.get(object_project, ""),
                )
            )

        def wants(kind: str) -> bool:
            return kind_filter == "" or kind_filter == kind

        if wants("agent"):
            for v in list(
                await _repo_call(self, ("catalog",), ("agents", "Agents"), default=[]) or []
            ):
                await add(
                    "agent",
                    _trim(_get(v, "id", "ID", default="")),
                    str(_get(v, "name", "Name", default="") or ""),
                    _trim(_get(v, "project_id", "ProjectID", default="")),
                    bool(_get(v, "shared", "Shared", default=False)),
                )
        if wants("sop"):
            for v in list(
                await _repo_call(self, ("catalog",), ("workflows", "Workflows"), default=[]) or []
            ):
                await add(
                    "sop",
                    _trim(_get(v, "id", "ID", default="")),
                    str(_get(v, "name", "Name", default="") or ""),
                    _trim(_get(v, "project_id", "ProjectID", default="")),
                    bool(_get(v, "shared", "Shared", default=False))
                    or bool(_get(v, "generic", "Generic", default=False)),
                )
        if wants("skill"):
            for v in list(
                await _repo_call(self, ("catalog",), ("skills", "Skills"), default=[]) or []
            ):
                await add(
                    "skill",
                    _trim(_get(v, "id", "ID", default="")),
                    str(_get(v, "name", "Name", default="") or ""),
                    _trim(_get(v, "project_id", "ProjectID", default="")),
                    bool(_get(v, "shared", "Shared", default=False)),
                )
        if wants("issue"):
            for v in list(
                await _repo_call(self, ("issues",), ("issues", "Issues"), default=[]) or []
            ):
                await add(
                    "issue",
                    _trim(_get(v, "id", "ID", default="")),
                    str(_get(v, "title", "Title", default="") or ""),
                    _trim(_get(v, "project_id", "ProjectID", default="")),
                    False,
                )
        if wants("run"):
            analytics_filter = _analytics_filter(project if not global_scope else "")
            try:
                runs = await _repo_call(
                    self,
                    ("runs",),
                    ("run_summaries_for", "RunSummariesFor"),
                    analytics_filter,
                    "",
                    default=None,
                )
            except Exception:
                return gh.json_response({"error": "读取运行失败"}, 500)
            if runs is None:
                try:
                    # Distinguish repository errors from a genuinely empty list.
                    runs = await _repo_call(
                        self,
                        ("runs",),
                        ("run_summaries_for", "RunSummariesFor"),
                        analytics_filter,
                        "",
                        default=[],
                    )
                except Exception:
                    return gh.json_response({"error": "读取运行失败"}, 500)
            for v in list(runs or []):
                snap = _run_snapshot(v)
                run_name = str(_get(snap, "name", "Name", default="") or "") + " · " + _trim(
                    _get(v, "id", "ID", default="")
                )
                await add(
                    "run",
                    _trim(_get(v, "id", "ID", default="")),
                    run_name,
                    _run_execution_project(v),
                    False,
                )
        if wants("repository"):
            for v in list(
                await _repo_call(self, ("catalog",), ("repositories", "Repositories"), default=[]) or []
            ):
                await add(
                    "repository",
                    _trim(_get(v, "id", "ID", default="")),
                    str(_get(v, "name", "Name", default="") or ""),
                    _trim(_get(v, "project_id", "ProjectID", default="")),
                    False,
                )
        sort_assistant_references(out)
        if global_scope:
            offset = _atoi_or_zero(_query_param(request, "offset"))
            items, next_offset = page_assistant_references(
                out, offset, WORKBENCH_REFERENCE_PAGE_SIZE
            )
            return gh.json_response({"items": items, "nextOffset": next_offset})
        return gh.json_response(out)

    # -- attachments HTTP endpoints ---------------------------------------

    async def upload_attachment(self, request: Any) -> Any:
        user = await _current_user_safe(self, request)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        user_id = int(_get(user, "id", "ID", default=0) or 0)
        body_limit = WORKBENCH_ATTACHMENT_LIMIT + (1 << 20)
        content_length = _header_value(request, "content-length")
        if content_length:
            try:
                if int(content_length) > body_limit:
                    return gh.json_response({"error": "附件不能超过 10 MB"}, 413)
            except ValueError:
                pass
        body = await _read_body_limited(request, body_limit)
        if body is None:
            return gh.json_response({"error": "附件不能超过 10 MB"}, 413)
        try:
            form = await request.form(max_part_size=body_limit)
        except Exception:
            return gh.json_response({"error": "附件不能超过 10 MB"}, 413)
        try:
            raw_project = form.get("projectId") if hasattr(form, "get") else None
            project = _trim(raw_project if isinstance(raw_project, str) else "")
            if not await self.workbench_project_allowed(request, project, user_id):
                return gh.json_response({"error": "无权访问该项目"}, 403)
            file = form.get("file") if hasattr(form, "get") else None
            filename = _get(file, "filename", default=None) if file is not None else None
            if file is None or filename is None:
                return gh.json_response({"error": "请选择文件"}, 400)
            name = _base_name(str(filename or "").replace("\\", "/"))
            trimmed = name.strip()
            ext = posixpath.splitext(trimmed)[1].lower()
            if ext in (".crdownload", ".part", ".partial", ".download"):
                return gh.json_response(
                    {"error": "文件尚未下载完成，请等待下载结束后再上传。"}, 400
                )
            try:
                data = await gh.await_maybe(file.read(WORKBENCH_ATTACHMENT_LIMIT + 1))
            except Exception:
                return gh.json_response({"error": "附件不能超过 10 MB"}, 413)
            if data is None:
                data = b""
            if not isinstance(data, (bytes, bytearray)):
                data = bytes(data)
            data = bytes(data)
            if len(data) > WORKBENCH_ATTACHMENT_LIMIT:
                return gh.json_response({"error": "附件不能超过 10 MB"}, 413)
            if len(data) == 0:
                return gh.json_response({"error": "不能上传空文件"}, 400)
            try:
                token = os.urandom(16)
            except Exception:
                return gh.json_response({"error": "创建附件失败"}, 500)
            ident = token.hex()
            if len(name) > WORKBENCH_ATTACHMENT_MAX_NAME:
                name = name[:WORKBENCH_ATTACHMENT_MAX_NAME]
            mime = _detect_content_type(data)
            directory = workbench_attachment_dir(user_id)
            bin_path = os.path.join(directory, ident + ".bin")
            json_path = os.path.join(directory, ident + ".json")
            payload = gh.go_json_marshal(
                {
                    "id": ident,
                    "name": name,
                    "mimeType": mime,
                    "size": len(data),
                    "projectId": project,
                }
            ).encode("utf-8")
            try:
                os.makedirs(directory, mode=0o700, exist_ok=True)
                _write_file_private(bin_path, data)
                _write_file_private(json_path, payload)
            except OSError:
                try:
                    if os.path.exists(bin_path):
                        os.remove(bin_path)
                except OSError:
                    pass
                try:
                    if os.path.exists(json_path):
                        os.remove(json_path)
                except OSError:
                    pass
                return gh.json_response({"error": "保存附件失败"}, 500)
            return gh.json_response(
                {"id": ident, "name": name, "mimeType": mime, "size": len(data)}, 201
            )
        finally:
            close = getattr(form, "close", None)
            if callable(close):
                try:
                    result = close()
                    if hasattr(result, "__await__"):
                        await result
                except Exception:
                    pass

    async def download_attachment(self, request: Any) -> Any:
        user = await _current_user_safe(self, request)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        user_id = int(_get(user, "id", "ID", default=0) or 0)
        ident = _path_param(request, "id")
        owner_id = user_id
        read_only = False
        session_project = ""
        session_id = _query_param(request, "sessionId")
        if session_id != "":
            scope_fn = getattr(self, "conversation_read_scope", None)
            if not callable(scope_fn):
                try:
                    from .assistant_session_runs import AssistantSessionRunsMixin

                    def scope_fn(req: Any, sid: str, uid: int) -> Any:
                        return AssistantSessionRunsMixin.conversation_read_scope(
                            self, req, sid, uid
                        )

                except Exception:
                    scope_fn = None
            if callable(scope_fn):
                try:
                    owner, shared, view_only, err = await gh.await_maybe(
                        scope_fn(request, session_id, user_id)
                    )
                except Exception as exc:
                    return gh.json_response({"error": str(exc)}, 403)
                if err is not None:
                    return gh.json_response({"error": str(err)}, 403)
                if shared:
                    owner_id = int(owner or user_id)
                    read_only = bool(view_only)
                    session = await _repo_call(
                        self,
                        ("assistant",),
                        ("assistant_session", "AssistantSession"),
                        owner_id,
                        session_id,
                        default=None,
                    )
                    session_project = (
                        _trim(_get(session, "project_id", "ProjectID", default=""))
                        if session is not None
                        else ""
                    )
                    transcript_owner, found = transcript_attachment_owner(session, ident)
                    if found:
                        owner_id = transcript_owner
                    else:
                        record, _path, load_err = load_workbench_attachment(user_id, ident)
                        if load_err is not None or (
                            session_project != ""
                            and _record_project_id(record) != ""
                            and _record_project_id(record) != session_project
                        ):
                            return gh.json_response({"error": "附件不在此共享会话中"}, 404)
                        owner_id = user_id
        record, file_handle, err = open_workbench_attachment(owner_id, ident)
        if err is not None or file_handle is None:
            return gh.json_response({"error": "附件不存在"}, 404)
        try:
            record_project = _record_project_id(record)
            if (
                read_only
                and record_project != ""
                and record_project != session_project
            ) or (
                not read_only
                and not await self.workbench_project_allowed(request, record_project, user_id)
            ):
                return gh.json_response({"error": "无权访问该项目"}, 403)
            try:
                info = os.fstat(file_handle.fileno())
                regular = stat_module.S_ISREG(info.st_mode)
            except (OSError, ValueError, AttributeError):
                info = None
                regular = False
            if info is None or not regular:
                return gh.json_response({"error": "附件不存在"}, 404)
            modtime = float(info.st_mtime)
            size = int(info.st_size)
            headers: dict[str, str] = {"X-Content-Type-Options": "nosniff"}
            mime = str(_get(record, "mime_type", "MimeType", default="") or "")
            if assistant_image_mime(mime):
                headers["Cache-Control"] = "private, no-cache"
                headers["ETag"] = _quote_etag(ident)
                if _query_param(request, "view") == "thumbnail" and thumbnail_image_type(mime):
                    thumb_tag = _quote_etag(ident + "-thumbnail-v1")
                    if attachment_etag_matches(
                        _header_values(request, "If-None-Match"), thumb_tag
                    ):
                        headers["ETag"] = thumb_tag
                        return _serve_content(
                            request, b"", modtime, headers, if_none_match=thumb_tag
                        )
                    thumb: bytes | None = None
                    thumb_fn = getattr(self, "attachment_thumbnail", None)
                    if callable(thumb_fn):
                        try:
                            thumb = thumb_fn(owner_id, ident, file_handle, size)
                        except Exception:
                            thumb = None
                    if thumb is None:
                        thumb = make_attachment_thumbnail(file_handle, size)
                    if thumb:
                        headers["ETag"] = thumb_tag
                        headers["Content-Type"] = _detect_content_type(bytes(thumb))
                        headers["Content-Disposition"] = "inline"
                        return _serve_content(request, bytes(thumb), modtime, headers)
            else:
                headers["Cache-Control"] = "private, no-store"
            if mime:
                headers["Content-Type"] = mime
            headers["Content-Disposition"] = format_media_type(
                "attachment", {"filename": str(_get(record, "name", "Name", default="") or "")}
            )
            try:
                file_handle.seek(0)
                content = file_handle.read()
            except OSError:
                return gh.json_response({"error": "附件不存在"}, 404)
            return _serve_content(request, bytes(content), modtime, headers)
        finally:
            try:
                file_handle.close()
            except Exception:
                pass

    # -- task reference / context helpers ---------------------------------

    async def task_reference_allowed(self, run: Any, kind: str, ident: str) -> bool:
        if kind != "skill":
            return task_workbench_reference_allowed(run, kind, ident)
        for node in _workflow_nodes(_run_snapshot(run)):
            agent_id = _trim(_get(node, "agent_id", "AgentID", default=""))
            if agent_id == "":
                continue
            agent = await _repo_call(self, ("catalog",), ("agent", "Agent"), agent_id, default=None)
            if agent is None:
                continue
            skills = list(_get(agent, "skills", "Skills", default=None) or [])
            if ident in skills:
                return True
        return False

    async def workspace_turn_context(self, req: Any, user: Any) -> str:
        from .assistant_workspace_open import (
            conversation_may_bind,
            own_workspace_run_ids,
        )
        from .assistant_workspace_sop_notice import borrowed_sop_notice

        user_id = int(_get(user, "id", "ID", default=0) or 0)
        lang = _get(req, "language", "Language", default="zh")
        project_id = _trim(_get(req, "project_id", "ProjectID", "projectId", default=""))
        session_id = _trim(_get(req, "session_id", "SessionID", "sessionId", default=""))
        session: Any = None
        if session_id:
            owner = await _storage_owner_async(self, session_id, user_id)
            session = await _repo_call(
                self,
                ("assistant",),
                ("assistant_session", "AssistantSession"),
                owner,
                session_id,
                default=None,
            )
        if session is not None and (
            bool(_get(session, "shared", "Shared", default=False))
            or _trim(_get(session, "run_id", "RunID", default="")) != ""
        ):
            return ""
        parts: list[str] = []
        if session is not None:
            workspace_run_id = _trim(
                _get(session, "workspace_run_id", "WorkspaceRunID", default="")
            )
            current = None
            if workspace_run_id:
                current = await _repo_call(
                    self, ("runs",), ("run_state", "RunState"), workspace_run_id, default=None
                )
            bound = current is not None and conversation_may_bind(session, current, project_id)
            if bound:
                parts.append(
                    _lang_text(
                        lang,
                        "本对话当前绑定的工作区：%s。",
                        "Workspace bound to this conversation: %s. ",
                    )
                    % describe_conversation_workspace(current, lang)
                )
                if not _run_is_workspace(current):
                    parts.append(borrowed_sop_notice(current, lang))
                elif project_id != "":
                    parts.append(
                        _lang_text(
                            lang,
                            "从这里派发 LOOP 会复用该工作区。如果本轮仍在使用它，派发后先结束回复，LOOP 会在工作区释放后开始。",
                            "Dispatching a LOOP here reuses this workspace. If the current turn still uses it, finish the turn after dispatch so the LOOP can start when it is released.",
                        )
                    )
                parts.append("\n")
            others: list[str] = []
            for run_id in own_workspace_run_ids(session):
                if run_id == workspace_run_id or not run_id:
                    continue
                run = await _repo_call(self, ("runs",), ("run_state", "RunState"), run_id, default=None)
                if (
                    run is not None
                    and _run_is_workspace(run)
                    and conversation_may_bind(session, run, project_id)
                ):
                    others.append("- " + describe_conversation_workspace(run, lang))
            if others:
                parts.append(
                    _lang_text(
                        lang,
                        "本对话之前在其他运行环境开过的工作区（传它的 sandboxProfileId 或 workspaceRunId 切回，文件和已克隆的仓库都在）：\n",
                        "Other workspaces from this conversation (pass sandboxProfileId or workspaceRunId to resume with the same files and clones):\n",
                    )
                    + "\n".join(others)
                    + "\n"
                )
        issues: list[str] = []
        linked_issue_id = (
            _trim(_get(session, "issue_id", "IssueID", default="")) if session is not None else ""
        )
        messages = list(_get(req, "messages", "Messages", default=None) or [])
        refs = _last_message_references(messages)
        for issue in await _turn_issues(self, project_id, linked_issue_id, refs):
            issue_id = _trim(_get(issue, "id", "ID", default=""))
            title = truncate_runes(str(_get(issue, "title", "Title", default="") or ""), 60)
            if _is_en_lang(lang):
                line = "- Requirement %s: %s" % (issue_id, gh.go_quote(title))
            else:
                line = "- 需求 %s「%s」" % (issue_id, title)
            run = await _issue_sop_run(self, project_id, issue_id)
            if run is not None:
                line += _lang_text(
                    lang,
                    "：跑过 LOOP，最近一次运行 %s（%s）",
                    ". Latest LOOP run %s (%s)",
                ) % (
                    _trim(_get(run, "id", "ID", default="")),
                    _trim(_get(run, "status", "Status", default="")),
                )
                branches = sop_work_branches(run)
                if branches:
                    line += _lang_text(lang, "，工作分支 ", ", work branches ") + branches
            else:
                line += _lang_text(lang, "：没跑过 LOOP", ". No prior LOOP run")
            if _issue_without_sop(issue):
                line += _lang_text(
                    lang,
                    "；交付方式：不使用 LOOP（在对话里澄清并直接改代码）",
                    "; delivery method: implement directly in the conversation workspace",
                )
            else:
                labels = await self.issue_bound_sop_labels(issue, lang)
                if labels:
                    line += _lang_text(lang, "；已绑定 LOOP：", "; bound LOOPs: ") + " → ".join(
                        labels
                    )
            issues.append(line)
        if issues:
            parts.append(
                _lang_text(
                    lang,
                    "本条消息 @ 的需求和本会话关联的主需求：\n",
                    "Requirements mentioned in this turn and the primary linked requirement:\n",
                )
                + "\n".join(issues)
                + "\n"
            )
            parts.append(
                _lang_text(
                    lang,
                    "如果需求已绑定 LOOP，说明用户已选定按该 LOOP 交付，不要再反问用户「直接改代码还是走 LOOP」或要求重新选择交付方式；用户只 @ 需求或要求澄清/分析需求时，直接结合需求描述（需要核对代码现状时可先打开工作区查看）指出模糊点、边界条件或验收标准来澄清，若需求已足够清晰则直接给出评估，并说明可先更新需求（issues_save）或准备就绪后按已绑定的 LOOP 派发（issues_dispatch）。",
                    "A bound LOOP is the selected delivery method. For questions or clarification, read the requirement and use the workspace to check code when needed. Clarify ambiguity, boundaries, and acceptance criteria, or give an assessment if the requirement is clear. After clarification, offer to update the requirement (issues_save) or dispatch the bound LOOP (issues_dispatch) when ready. ",
                )
                + clarification_dispatch_prompt(lang)
                + _lang_text(
                    lang,
                    "如果需求标记为不使用 LOOP，默认围绕澄清和在对话工作区直接实现协作，不要主动建议改走 LOOP。\n",
                    "For a requirement set to direct delivery, focus on clarification and implementation in the conversation workspace.\n",
                )
            )
        if not parts:
            return ""
        parts.append(
            _lang_text(
                lang,
                "按用户这条消息实际要处理的事决定（@ 只是线索）：只在要看或改代码、跑命令时才进入工作区；工作区按运行环境区分，当前环境合适就直接用，需要别的语言或工具链再传 sandboxProfileId 切换。创建文件和运行命令可直接在工作区完成。需要已有仓库时在工作区内自行 git clone 和切换分支。要直接恢复并接着某次 LOOP 运行的现场继续干活（保留未推送修改和产物，或改完后回 LOOP 重跑测试节点/继续执行），打开工作区时传入该 LOOP 的 workspaceRunId（与当前对话在同一执行机器时直接复用原工作区，已回收时自动恢复快照；不在同一执行机器时如实告知用户需要在哪台执行机器下新建对话）。",
                "Follow the current request. Mentions supply context. Open the workspace when you need to read or edit code or run commands. Keep a suitable current environment or pass sandboxProfileId if a different toolchain is needed. Create files and run commands in the workspace. Clone and check out existing repositories there as needed. To continue an existing LOOP with its unpushed work and artifacts, open workspaceRunId on the same execution machine. A reclaimed workspace is restored from its snapshot. If the execution machine differs, tell the user where to start the conversation.",
            )
        )
        return "".join(parts)

    async def link_mentioned_issue(self, req: Any, user: Any) -> str:
        messages = list(_get(req, "messages", "Messages", default=None) or [])
        if not messages:
            return ""
        user_id = int(_get(user, "id", "ID", default=0) or 0)
        session_id = _trim(_get(req, "session_id", "SessionID", "sessionId", default=""))
        if session_id == "":
            return ""
        project_id = _trim(_get(req, "project_id", "ProjectID", "projectId", default=""))
        owner_id = await _storage_owner_async(self, session_id, user_id)
        session = await _repo_call(
            self,
            ("assistant",),
            ("assistant_session", "AssistantSession"),
            owner_id,
            session_id,
            default=None,
        )
        if (
            session is None
            or bool(_get(session, "shared", "Shared", default=False))
            or _trim(_get(session, "source", "Source", default="")) == "scheduled"
            or _trim(_get(session, "run_id", "RunID", default="")) != ""
            or _trim(_get(session, "issue_id", "IssueID", default="")) != ""
        ):
            return ""
        issue_id = ""
        newest: Any = None
        newest_at = None
        refs = _last_message_references(messages)
        for issue in await _turn_issues(self, project_id, "", refs):
            candidate_id = _trim(_get(issue, "id", "ID", default=""))
            if issue_id == "":
                issue_id = candidate_id
            run = await _issue_sop_run(self, project_id, candidate_id)
            if run is not None:
                created = _as_utc(_get(run, "created_at", "CreatedAt", default=None))
                if newest is None or newest_at is None or created > newest_at:
                    newest = run
                    newest_at = created
                    issue_id = candidate_id
        if issue_id == "":
            return ""
        try:
            linked = await _repo_call(
                self,
                ("assistant",),
                ("link_assistant_session_issue", "LinkAssistantSessionIssue"),
                owner_id,
                session_id,
                issue_id,
                default=False,
            )
        except Exception as exc:
            _LOGGER.warning("link conversation %s to issue %s: %s", session_id, issue_id, exc)
            linked = False
        if not linked:
            return ""
        _set(req, issue_id, "linked_issue_id", "LinkedIssueID")
        lang = _get(req, "language", "Language", default="zh")
        return _lang_text(
            lang,
            "需求 " + issue_id + " 已设为本会话的关联主需求。",
            "The primary requirement for this conversation is now " + issue_id + ".",
        )


# ---------------------------------------------------------------------------
# Module-level helpers for the mixin helpers above


def _knowledge_service_of(handler: Any) -> Any:
    deps = getattr(handler, "deps", None)
    candidates: list[Any] = []
    if deps is not None:
        if isinstance(deps, dict):
            for key in ("knowledgeSvc", "knowledge_svc", "knowledge_service", "KnowledgeService"):
                if deps.get(key) is not None:
                    candidates.append(deps[key])
        else:
            for name in ("knowledgeSvc", "knowledge_svc", "knowledge_service", "KnowledgeService"):
                value = getattr(deps, name, None)
                if value is not None:
                    candidates.append(value)
    for name in ("knowledgeSvc", "knowledge_svc", "knowledge_service", "KnowledgeService"):
        value = getattr(handler, name, None)
        if value is not None:
            candidates.append(value)
    server = getattr(handler, "server", None)
    if server is not None:
        for name in ("knowledge_svc", "knowledge_service", "knowledge"):
            value = getattr(server, name, None)
            if value is not None:
                candidates.append(value)
    for candidate in candidates:
        if callable(candidate) and not (
            hasattr(candidate, "list_connectors") or hasattr(candidate, "listConnectors")
        ):
            try:
                candidate = candidate()
            except Exception:
                continue
        if candidate is not None and (
            callable(getattr(candidate, "list_connectors", None))
            or callable(getattr(candidate, "listConnectors", None))
        ):
            return candidate
    return None


def _knowledge_list_connectors(service: Any, user_id: int) -> Any:
    fn = getattr(service, "list_connectors", None) or getattr(service, "listConnectors", None)
    if not callable(fn):
        return []
    return fn(user_id)


def _make_knowledge_ref(connector_id: str, mode: str, sources: list[Any]) -> Any:
    try:
        from hhcortex.domain.models import KnowledgeRef

        return KnowledgeRef(
            connector_id=connector_id, mode=mode, sources=[str(src) for src in sources]
        )
    except Exception:
        return {
            "connectorId": connector_id,
            "mode": mode,
            "sources": [str(src) for src in sources] if sources else [],
        }


def _make_assistant_reference(
    kind: str, ident: str, name: str, project_id: str, project_name: str
) -> Any:
    try:
        from hhcortex.domain.models import AssistantReference

        return AssistantReference(
            type=kind,
            id=ident,
            name=name,
            project_id=project_id,
            project_name=project_name,
        )
    except Exception:
        item: dict[str, Any] = {"type": kind, "id": ident}
        if name != "":
            item["name"] = name
        if project_id != "":
            item["projectId"] = project_id
        if project_name != "":
            item["projectName"] = project_name
        return item


async def _current_user_safe(handler: Any, request: Any) -> Any:
    resolver = getattr(handler, "request_user", None)
    if callable(resolver):
        value: Any = None
        try:
            value = resolver(request, True)
        except TypeError:
            try:
                value = resolver(request)
            except Exception:
                value = None
        except Exception:
            value = None
        if value is not None:
            try:
                value = await gh.await_maybe(value)
            except Exception:
                value = None
            if isinstance(value, tuple):
                value = value[0] if value else None
            if value is not None:
                return value
    try:
        user = await ac.request_user(request, True, getattr(handler, "server", None))
    except Exception:
        return None
    if isinstance(user, tuple):
        user = user[0] if user else None
    return user


def _query_param(request: Any, name: str, default: str = "") -> str:
    query_params = getattr(request, "query_params", None)
    if query_params is not None:
        getlist = getattr(query_params, "getlist", None)
        if callable(getlist):
            try:
                values = getlist(name)
                if values:
                    return str(values[0])
                return default
            except Exception:
                pass
        if isinstance(query_params, dict):
            value = query_params.get(name)
            return default if value is None else str(value)
        try:
            value = query_params.get(name)
            return default if value is None else str(value)
        except Exception:
            pass
    query = getattr(request, "query", None)
    if isinstance(query, dict):
        value = query.get(name)
        return default if value is None else str(value)
    try:
        return gh.query(request, name, default)
    except Exception:
        return default


def _header_value(request: Any, name: str, default: str = "") -> str:
    headers = getattr(request, "headers", None)
    if headers is None:
        return default
    try:
        if isinstance(headers, dict):
            value = headers.get(name)
            if value is None:
                lowered = {str(key).lower(): val for key, val in headers.items()}
                value = lowered.get(name.lower())
            return default if value is None else str(value)
        value = headers.get(name)
        return default if value is None else str(value)
    except Exception:
        return default


def _header_values(request: Any, name: str) -> list[str]:
    headers = getattr(request, "headers", None)
    if headers is None:
        return []
    if isinstance(headers, dict):
        lowered = {str(key).lower(): value for key, value in headers.items()}
        value = lowered.get(name.lower())
        if value is None:
            return []
        if isinstance(value, (list, tuple)):
            return [str(item) for item in value]
        return [str(value)]
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        try:
            return [str(item) for item in getlist(name)]
        except Exception:
            pass
    try:
        value = headers.get(name)
    except Exception:
        return []
    return [] if value is None else [str(value)]


def _path_param(request: Any, name: str, default: str = "") -> str:
    params = getattr(request, "path_params", None)
    if isinstance(params, dict) and name in params:
        return str(params.get(name) or "")
    state = getattr(request, "state", None)
    state_params = getattr(state, "path_params", None) if state is not None else None
    if isinstance(state_params, dict) and name in state_params:
        return str(state_params.get(name) or "")
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict):
        raw = scope.get("path_params")
        if isinstance(raw, dict) and name in raw:
            return str(raw.get(name) or "")
    return default


async def _read_body_limited(request: Any, limit: int) -> bytes | None:
    cached = getattr(request, "_body", None)
    if cached is not None:
        data = bytes(cached)
        return data if len(data) <= limit else None
    stream = getattr(request, "stream", None)
    if callable(stream):
        chunks: list[bytes] = []
        total = 0
        try:
            async for chunk in stream():
                if not chunk:
                    continue
                total += len(chunk)
                if total > limit:
                    return None
                chunks.append(bytes(chunk))
        except Exception:
            return None
        data = b"".join(chunks)
        try:
            request._body = data
        except Exception:
            pass
        return data
    body_fn = getattr(request, "body", None)
    if callable(body_fn):
        try:
            data = await gh.await_maybe(body_fn())
        except Exception:
            return None
        if not isinstance(data, (bytes, bytearray)):
            data = bytes(data)
        data = bytes(data)
        if len(data) > limit:
            return None
        try:
            request._body = data
        except Exception:
            pass
        return data
    return b""


def _base_name(name: str) -> str:
    stripped = name.rstrip("/")
    if stripped == "":
        return "/" if name.startswith("/") else ""
    return posixpath.basename(stripped)


def _detect_content_type(data: bytes) -> str:
    mime = detect_content_type(data)
    if mime and mime != "application/octet-stream":
        return mime
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "application/zip"
    if data.startswith(b"\x1f\x8b\x08"):
        return "application/x-gzip"
    sample = data[:512]
    if sample:
        try:
            text = sample.decode("utf-8")
        except UnicodeDecodeError:
            text = ""
        if text and all(ch.isprintable() or ch in "\t\n\r\f" for ch in text):
            return "text/plain; charset=utf-8"
    return mime or "application/octet-stream"


def _write_file_private(path: str, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    mode = 0o600
    fd = os.open(path, flags, mode)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write")
            view = view[written:]
    finally:
        os.close(fd)


def _quote_etag(tag: str) -> str:
    return '"' + tag.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _not_modified(headers: dict[str, str]) -> Any:
    return Response(status_code=304, headers=headers)


def _etag_matches_list(values: list[str], etag: str, *, weak: bool) -> bool:
    if not etag:
        return False
    for raw_value in values:
        for candidate in raw_value.split(","):
            candidate = candidate.strip()
            if candidate == "*":
                return True
            if weak:
                if candidate.removeprefix("W/") == etag.removeprefix("W/"):
                    return True
            else:
                if candidate.startswith("W/") or etag.startswith("W/"):
                    continue
                if candidate == etag:
                    return True
    return False


def _parse_http_time(value: str) -> float | None:
    from email.utils import parsedate_to_datetime

    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    try:
        return float(parsed.timestamp())
    except (OverflowError, OSError, ValueError):
        return None


def _serve_content(
    request: Any,
    data: bytes,
    modtime: float,
    headers: dict[str, str],
    *,
    if_none_match: str | None = None,
) -> Any:
    from email.utils import formatdate

    total = len(data)
    headers = dict(headers)
    headers.setdefault("Accept-Ranges", "bytes")
    if modtime > 0:
        headers["Last-Modified"] = formatdate(int(modtime), usegmt=True)
    method = str(getattr(request, "method", "GET") or "GET").upper()
    etag = headers.get("ETag", "")

    if_match = _header_values(request, "If-Match")
    if if_match:
        if not _etag_matches_list(if_match, etag, weak=False):
            return Response(status_code=412, headers=headers)
    else:
        ius = _parse_http_time(_header_value(request, "If-Unmodified-Since"))
        if ius is not None and modtime > ius:
            return Response(status_code=412, headers=headers)

    if if_none_match is not None:
        inm_values = [if_none_match]
    else:
        inm_values = _header_values(request, "If-None-Match")
    if inm_values:
        if _etag_matches_list(inm_values, etag, weak=True):
            headers.pop("Content-Type", None)
            headers.pop("Content-Length", None)
            headers.pop("Content-Encoding", None)
            if method not in ("GET", "HEAD"):
                return Response(status_code=412, headers=headers)
            return Response(status_code=304, headers=headers)
    elif method in ("GET", "HEAD"):
        ims = _parse_http_time(_header_value(request, "If-Modified-Since"))
        if ims is not None and modtime <= ims:
            headers.pop("Content-Type", None)
            headers.pop("Content-Length", None)
            headers.pop("Content-Encoding", None)
            return Response(status_code=304, headers=headers)

    status_code = 200
    body = data
    range_header = _header_value(request, "Range")
    if range_header and range_header.startswith("bytes="):
        spec = range_header[len("bytes=") :].strip()
        if "," not in spec and spec:
            start_text, _, end_text = spec.partition("-")
            try:
                if start_text == "":
                    suffix = int(end_text)
                    if suffix > 0:
                        start = max(0, total - suffix)
                        end = total - 1
                    else:
                        start = 0
                        end = -1
                else:
                    start = int(start_text)
                    end = int(end_text) if end_text != "" else total - 1
                if start < 0 or end >= total or start > end or total == 0:
                    raise ValueError("invalid range")
                body = data[start : end + 1]
                headers["Content-Range"] = f"bytes {start}-{end}/{total}"
                status_code = 206
            except ValueError:
                headers["Content-Range"] = f"bytes */{total}"
                return Response(status_code=416, headers=headers)
    headers["Content-Length"] = str(len(body))
    if method == "HEAD":
        return Response(content=b"", status_code=status_code, headers=headers)
    return Response(content=body, status_code=status_code, headers=headers)


def _is_en_lang(lang: Any) -> bool:
    return _lang_text(lang, "zh", "en") == "en"


def _last_message_references(messages: list[Any]) -> list[Any]:
    if not messages:
        return []
    return list(_get(messages[-1], "references", "References", default=None) or [])


async def _turn_issues(
    handler: Any, project_id: str, linked_issue_id: str, refs: list[Any]
) -> list[Any]:
    ids: list[str] = []
    for ref in refs or []:
        if _trim(_get(ref, "type", "Type", default="")) == "issue":
            ids.append(_trim(_get(ref, "id", "ID", default="")))
    if linked_issue_id:
        ids.append(linked_issue_id)
    issues: list[Any] = []
    seen: set[str] = set()
    for issue_id in ids:
        if issue_id in seen:
            continue
        issue = await _repo_call(handler, ("issues",), ("issue", "Issue"), issue_id, default=None)
        if issue is not None and _trim(_get(issue, "project_id", "ProjectID", default="")) == project_id:
            seen.add(issue_id)
            issues.append(issue)
    return issues


async def _issue_sop_run(handler: Any, project_id: str, issue_id: str) -> Any:
    if not issue_id:
        return None
    run = await _repo_call(
        handler, ("runs",), ("latest_issue_sop_run", "LatestIssueSOPRun"), issue_id, default=None
    )
    if run is None:
        return None
    try:
        from .conversation_sop import borrowable_sop_run

        if borrowable_sop_run(run, project_id):
            return run
        return None
    except Exception:
        try:
            from .assistant_workspace_open import borrowable_sop_run as _borrow

            if _borrow(run, project_id):
                return run
        except Exception:
            pass
        return None


def _analytics_filter(project_id: str) -> Any:
    try:
        from hhcortex.domain.models import AnalyticsFilter

        return AnalyticsFilter(project_id=project_id)
    except Exception:
        return {"projectId": project_id}


def _atoi_or_zero(value: Any) -> int:
    text = str(value or "").strip()
    if text == "":
        return 0
    try:
        return int(text)
    except ValueError:
        return 0


class _RouteProxy:
    def __init__(self, server: Any, method: str) -> None:
        self.server = server
        self.method = method

    def _handler(self) -> Any:
        handlers = getattr(self.server, "handlers", None)
        if not isinstance(handlers, dict):
            handlers = {}
            try:
                self.server.handlers = handlers
            except Exception:
                pass
        handler = handlers.get("assistant")
        if handler is None:
            handler = getattr(self.server, "assistant", None)
        if handler is None:
            try:
                from .assistant import AssistantHandlers

                handler = AssistantHandlers(self.server)
            except Exception:
                handler = _StandaloneAssistantHandlers(self.server)
            handlers["assistant"] = handler
            try:
                self.server.assistant = handler
            except Exception:
                pass
        return handler

    async def __call__(self, request: Any) -> Any:
        return await getattr(self._handler(), self.method)(request)


class _StandaloneAssistantHandlers(AssistantWorkbenchMixin):
    def __init__(self, server: Any) -> None:
        self.server = server
        self.repo = getattr(server, "store", None) or getattr(server, "repo", None)
        self.store = self.repo
        self.engine = getattr(server, "engine", None)
        self.notifications = getattr(server, "notifications", None)
        self.deps = getattr(server, "deps", None)


def register_routes(server: Any) -> None:
    server.add_route(
        "POST", "/api/assistant/attachments", _RouteProxy(server, "upload_attachment")
    )
    server.add_route(
        "GET", "/api/assistant/attachments/:id", _RouteProxy(server, "download_attachment")
    )
    server.add_route(
        "GET", "/api/assistant/references", _RouteProxy(server, "workbench_references")
    )


__all__ = [
    "DISPATCH_CLARIFICATION_GUIDE",
    "ERR_DISPATCH_CLARIFICATION_GUIDE_EN",
    "ERR_FOREIGN_REFERENCE",
    "ERR_NOT_PROJECT_MEMBER",
    "ERR_WORKBENCH_REFERENCE_UNAVAILABLE",
    "WORKBENCH_ATTACHMENT_COUNT",
    "WORKBENCH_ATTACHMENT_LIMIT",
    "WORKBENCH_ATTACHMENT_MAX_NAME",
    "WORKBENCH_REFERENCE_DATA_LIMIT",
    "WORKBENCH_REFERENCE_PAGE_SIZE",
    "AssistantWorkbenchMixin",
    "WorkbenchReferenceUnavailableError",
    "attach_workspace_deck",
    "clarification_dispatch_prompt",
    "deck_files_under",
    "describe_conversation_workspace",
    "equal_knowledge_ref_slice",
    "filter_recent_regular_files",
    "materialize_workspace_images",
    "page_assistant_references",
    "preview_slides_message",
    "recent_deck_paths_in",
    "register_routes",
    "remove_workbench_attachment",
    "run_node_agent_id",
    "save_agent_reply_files",
    "save_workbench_image",
    "sop_work_branches",
    "sort_assistant_references",
    "strip_local_media_paths",
    "strip_media_paths_in_content",
    "strip_workbuddy_links",
    "task_workbench_reference_allowed",
    "temp_dir_deck_files",
    "transcript_attachment_owner",
    "unique_paths",
    "valid_workbench_attachment_id",
    "workbench_project_allows_user",
    "workflow_kind_query",
    "workflow_visible_to_project",
    "workspace_decks",
    "workspace_decks_in",
    "workspace_images",
    "workspace_images_in",
]