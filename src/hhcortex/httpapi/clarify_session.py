"""Clarification session storage, workspace materialization and command helpers."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .clarify_source import AGENT_TOOL_CLARIFY

_AGENT_TOOL_SESSION_MCP_STARTUP_WAIT_MS = 30000


def clarify_session_base() -> str:
    override = (os.environ.get("AGENTFLOW_CLARIFY_SESSION_DIR", "") or "").strip()
    if override != "":
        return override
    home = ""
    try:
        home = str(Path.home())
    except Exception:
        home = ""
    if home.strip() == "":
        home = tempfile.gettempdir()
    return os.path.join(home, ".agentflow", "clarify-sessions")


def clarify_cli_home(user_id: int) -> str:
    return os.path.join(clarify_session_base(), str(int(user_id or 0)), "home")


def can_resume_clarify_session(home_dir: str, session_id: str, session_user_id: int, user_id: int) -> bool:
    if int(session_user_id or 0) != 0 and int(session_user_id or 0) != int(user_id or 0):
        return False
    if session_id == "" or any(ch in session_id for ch in "/\\*?[]") or session_id in (".", ".."):
        return False
    pattern_dir = os.path.join(home_dir, ".codebuddy", "projects")
    try:
        entries = list(Path(pattern_dir).glob(f"*/{session_id}.jsonl"))
    except Exception:
        return False
    for entry in entries:
        try:
            info = entry.stat()
            if entry.is_file() and info.st_size > 0:
                return True
        except OSError:
            continue
    return False


def clarify_session_output_error(output: str) -> Exception | None:
    for line in (output or "").split("\n"):
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        is_error = event.get("is_error")
        if event_type != "error" and not (event_type == "result" and is_error):
            continue
        lower = line.lower()
        if "sessionnotfounderror" in lower or "no conversation found with session id" in lower:
            return RuntimeError("澄清会话不存在，无法续接")
    return None


def clarify_workspace_dir(user_id: int, key: str) -> str:
    raw = (key or "").strip()
    base = os.path.basename(raw) if raw else ""
    if base == "" or base in (".", ".."):
        base = "draft"
    return os.path.join(clarify_session_base(), str(int(user_id or 0)), "ws", base)


def ensure_clarify_session_dirs(user_id: int) -> None:
    path = os.path.join(clarify_cli_home(user_id), "tmp")
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def ensure_clarify_workspace(user_id: int, key: str) -> tuple[str, Exception | None]:
    directory = clarify_workspace_dir(user_id, key)
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    except OSError as exc:
        return "", exc
    return directory, None


def reset_clarify_workspace_links(directory: str) -> None:
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_symlink():
                try:
                    os.remove(entry.path)
                except OSError:
                    pass
        except OSError:
            continue


def materialize_clarify_repo(src: str, dest: str, refresh: bool) -> tuple[Exception | None]:
    src_clean = os.path.normpath((src or "").strip()) if (src or "").strip() else ""
    dest_clean = os.path.normpath((dest or "").strip()) if (dest or "").strip() else ""
    if src_clean in ("", ".") and (src or "").strip() == "":
        return (RuntimeError("empty clarify repo path"),)
    if dest_clean in ("", ".") and (dest or "").strip() == "":
        return (RuntimeError("empty clarify repo path"),)
    if src_clean == dest_clean:
        return (RuntimeError("clarify repo source and destination are the same"),)
    try:
        info = os.lstat(dest_clean)
    except FileNotFoundError:
        info = None
    except OSError as exc:
        return (exc,)
    if info is not None:
        is_link = os.path.islink(dest_clean)
        if not is_link and os.path.isdir(dest_clean) and not refresh:
            return (None,)
        try:
            if is_link or os.path.isfile(dest_clean):
                os.remove(dest_clean)
            else:
                shutil.rmtree(dest_clean)
        except OSError as exc:
            return (exc,)
    return (clone_clarify_tree(src_clean, dest_clean),)


def clone_clarify_tree(src: str, dest: str) -> Exception | None:
    try:
        src_info = os.stat(src)
    except OSError as exc:
        return exc
    if not os.path.isdir(src):
        return RuntimeError("clarify repo source is not a directory: " + src)
    del src_info

    def _walk(directory: str) -> Exception | None:
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            return exc
        for entry in entries:
            rel = os.path.relpath(entry.path, src)
            target = dest if rel == "." else os.path.join(dest, rel)
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name == ".git":
                        continue
                    os.makedirs(target, mode=0o700, exist_ok=True)
                    err = _walk(entry.path)
                    if err is not None:
                        return err
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
                try:
                    os.link(entry.path, target)
                    continue
                except OSError:
                    pass
                err = copy_clarify_file(entry.path, target)
                if err is not None:
                    return err
            except OSError as exc:
                return exc
        return None

    try:
        os.makedirs(dest, mode=0o700, exist_ok=True)
    except OSError as exc:
        return exc
    return _walk(src)


def copy_clarify_file(src: str, dest: str) -> Exception | None:
    try:
        info = os.stat(src)
        mode = info.st_mode & 0o777
        if mode == 0:
            mode = 0o600
        with open(src, "rb") as source, open(dest, "wb") as target:
            shutil.copyfileobj(source, target)
        try:
            os.chmod(dest, mode)
        except OSError:
            pass
    except OSError as exc:
        return exc
    return None


class ClarifyCommandOpts:
    def __init__(
        self,
        bin: str = "",
        model: str = "",
        prompt: str = "",
        run_id: str = "",
        session_id: str = "",
        resume: bool = False,
        native: bool = False,
        mcp_config: str = "",
        settings: str = "",
        submit_only: bool = False,
    ) -> None:
        self.bin = bin
        self.model = model
        self.prompt = prompt
        self.run_id = run_id
        self.session_id = session_id
        self.resume = resume
        self.native = native
        self.mcp_config = mcp_config
        self.settings = settings
        self.submit_only = submit_only


def append_disallowed_tools(argv: list[str], extra: str) -> list[str]:
    extra = (extra or "").strip()
    out = list(argv)
    if extra == "":
        return out
    for index, arg in enumerate(out):
        if arg == "--disallowedTools" and index + 1 < len(out):
            current = (out[index + 1] or "").strip()
            out[index + 1] = extra if current == "" else current + "," + extra
            return out
    return out + ["--disallowedTools", extra]


def prepare_clarify_command_with(opts: ClarifyCommandOpts) -> Any:
    args = [
        "-p",
        "--max-turns",
        "500",
        "--output-format",
        "stream-json",
        "--include-partial-messages",
    ]
    mcp_config = (opts.mcp_config or "").strip()
    if mcp_config != "":
        args.extend(["--mcp-config", opts.mcp_config, "--strict-mcp-config"])
        if (opts.settings or "").strip() != "":
            args.extend(["--settings", opts.settings])
    try:
        from hhcortex.domain.models import ExecutorDefinition
        from hhcortex.runtime.core import InvocationOptions
        from hhcortex.runtime.provider import prepare_provider_command, prompt_on_stdin
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    session_id = (opts.session_id or "").strip()
    invocation = InvocationOptions(run_id=opts.run_id, node_id="clarify")
    if opts.resume and session_id != "":
        invocation.resume_session_id = opts.session_id
    elif session_id != "":
        args.extend(["--session-id", opts.session_id])
    try:
        executor = ExecutorDefinition(kind="codebuddy", binary=opts.bin, model=opts.model, args=args)
    except Exception:
        from types import SimpleNamespace

        executor = SimpleNamespace(kind="codebuddy", binary=opts.bin, model=opts.model, args=args)
    command = prepare_provider_command(executor, opts.prompt, "local", invocation)
    try:
        from .agent_tool_native import apply_native_tool_safety

        command.argv = apply_native_tool_safety(command.argv, AGENT_TOOL_CLARIFY)
    except Exception:
        pass
    if opts.submit_only:
        command.argv = append_disallowed_tools(command.argv, "Read,Grep,Glob")
    if mcp_config != "":
        wait_ms = _AGENT_TOOL_SESSION_MCP_STARTUP_WAIT_MS
        try:
            from .agent_tool_native import AGENT_TOOL_SESSION_MCP_STARTUP_WAIT

            wait_ms = int(float(AGENT_TOOL_SESSION_MCP_STARTUP_WAIT) * 1000)
        except Exception:
            pass
        with_wait = getattr(command, "with_mcp_startup_wait", None) or getattr(command, "WithMCPStartupWait", None)
        if callable(with_wait):
            command = with_wait(wait_ms)
    return prompt_on_stdin(command, opts.prompt)


def prepare_clarify_command(
    bin_name: str,
    model: str,
    prompt: str,
    run_id: str,
    session_id: str,
    resume: bool,
) -> Any:
    return prepare_clarify_command_with(
        ClarifyCommandOpts(
            bin=bin_name,
            model=model,
            prompt=prompt,
            run_id=run_id,
            session_id=session_id,
            resume=resume,
            native=True,
        )
    )


def capture_clarify_session_id(line: str) -> str:
    try:
        event = json.loads(line)
    except (ValueError, TypeError):
        return ""
    if not isinstance(event, dict):
        return ""
    value = event.get("session_id")
    if not isinstance(value, str):
        return ""
    return value.strip()


def _lang(lang: Any) -> str:
    return "en" if str(lang).lower().startswith("en") else "zh"


def _text(lang: Any, zh: str, en: str) -> str:
    return en if _lang(lang) == "en" else zh


def clarify_message_text(lang: Any, message: str) -> str:
    message = (message or "").strip()
    kickoff = "请先检查这张工作项的描述和相关代码，告诉我还缺哪些关键信息。"
    if message == kickoff:
        return _text(
            lang,
            kickoff,
            "Review the work item's description and relevant code, then identify the key information still missing.",
        )
    if message == "请基于已有澄清结论继续检查，还有哪些重要信息需要补充？":
        return _text(
            lang,
            message,
            "Review the existing clarification and identify any important information still missing.",
        )
    return message


def clarify_resume_turn_prompt(lang: Any, title: str, message: str, assistant_rounds: int) -> str:
    msg = (message or "").strip()
    if msg == "":
        msg = _text(
            lang,
            "请基于会话里已有信息继续澄清。",
            "Continue clarifying with the information already in this conversation.",
        )
    parts: list[str] = [
        _text(
            lang,
            "这是用户对本轮澄清的回复。结合会话中已读过的代码、原单、评论和对话继续，不要重复已问过的问题，不要再读已经成功读过的同一原单/评论/文档。",
            "This is the user's answer to the last clarification round. Continue from the code, source work item, "
            "comments, and conversation already reviewed. Do not repeat questions or refetch an item, comments, or "
            "document you already read. Write all progress updates, questions, options, and the summary in English.",
        )
    ]
    title = (title or "").strip()
    if title != "":
        parts.append(
            _text(
                lang,
                f"\n范围锚点：本次只澄清「{title}」本身，遵守首轮约定的范围规则；用户回答若带出这条需求以外的新诉求，不要沿着追问，写进 summary 的「不在本次范围」并建议另建需求。",
                f"\nScope: clarify only \u201c{title}\u201d and follow the original scope rules. If the reply brings up a "
                "separate request, list it under Out of scope in the summary and suggest opening a separate work item.",
            )
        )
    parts.append(clarify_round_budget_hint(lang, assistant_rounds))
    parts.append(
        _text(
            lang,
            "\n完成后调用 submit_clarification。\n用户：",
            "\nCall submit_clarification when done.\nUser: ",
        )
    )
    parts.append(msg)
    return "".join(parts)


def clarify_round_budget_hint(lang: Any, assistant_rounds: int) -> str:
    if assistant_rounds < 3:
        return ""
    return _text(
        lang,
        f"\n已经澄清了 {assistant_rounds} 轮：除非还有不回答就无法开工的缺口，本轮直接给出结论（ready=true），剩余不确定点按现有代码惯例做合理假设并写进 summary。",
        f"\nThere have been {assistant_rounds} clarification rounds. Unless a missing answer blocks implementation, "
        "set ready=true and record reasonable assumptions based on the existing code in summary.",
    )


def clarify_native_retry_prompt(lang: Any) -> str:
    return _text(
        lang,
        "刚才未成功提交有效的澄清结果，本轮尚未结束。请根据工具校验错误修正并重新调用 submit_clarification。ready=false 必须提供具体 questions，不能只有 summary；选择题 options 至少包含两个不同选项，开放填写题设 freeText=true、options=[]。如果其实已经没有阻塞开工的缺口，就提交 ready=true 并给出 summary。",
        "The last submission was invalid and this round is still open. Correct the arguments using the tool validation "
        "feedback and call submit_clarification again. Write all questions, options, and summary text in English. With "
        "ready=false, supply specific questions. Choice questions require at least two distinct options. For open "
        "answers use freeText=true and options=[]. If nothing blocks implementation, submit ready=true with a summary.",
    )


def is_clarify_protocol_object(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    return any(key in value for key in ("summary", "questions", "ready", "mcpCalls"))


def classify_clarify_protocol_error(err: Exception | None) -> str:
    if err is None:
        return "ok"
    msg = str(err)
    if "未返回 JSON" in msg:
        return "invalid_json"
    if "缺少 summary" in msg:
        return "ready_missing_summary"
    if "既没有 questions" in msg:
        return "empty_questions"
    if "问题文本为空" in msg:
        return "empty_question_text"
    return "invalid_schema"


def clarify_system_prompt(lang: Any, intro: str, mcp_step: str, focus: str) -> str:
    if _lang(lang) == "en":
        return (
            f"{intro}\n"
            "1. Use Read/Grep/Glob to examine the code in the current workspace and identify the existing behavior "
            "and where the change belongs.\n"
            f"{mcp_step}\n"
            f"3. Focus on {focus}. Use the code, source work item, comments, and conversation to identify missing "
            "information that blocks implementation.\n"
            "4. Call submit_clarification to finish the round.\n\n"
            "Scope rules:\n"
            "- The title and description under Work item define the scope. Clarify only the information needed to "
            "complete that work item.\n"
            "- Read the code to identify where the requested change belongs and verify existing behavior. Leave "
            "neighboring features, unrelated defects, improvements, and future extensions out of your questions and "
            "options.\n"
            "- Record relevant requests outside the scope under Out of scope in the summary and suggest a separate "
            "work item.\n"
            "- Use reasonable assumptions based on existing conventions and record them in the summary. Set ready=true "
            "when nothing blocks implementation.\n\n"
            "Questions and result:\n"
            "- Ask concrete questions about things named in the work item, using the code where available. Ask only "
            "the one to three most important new questions per round.\n"
            "- With ready=false, include questions. Supply at least two distinct, actionable, in-scope options for "
            "choice questions. For open answers use freeText=true, options=[], and multiSelect=false.\n"
            "- With ready=true, organize summary into In scope, Out of scope, Acceptance criteria, and Assumptions.\n"
            "- Correct invalid tool arguments and submit again. Use strings for TAPD id, workspace_id, and entry_id.\n"
            "- Use English for every user-facing progress update, question, option, and summary, regardless of the "
            "language of the source material. Preserve identifiers and source quotations when needed.\n"
        )
    return (
        f"{intro}\n"
        "1. 用 Read/Grep/Glob 读取当前工作目录代码，定位这条工作项要改的位置和现有实现\n"
        f"{mcp_step}\n"
        f"3. 围绕{focus}，基于代码、原单/评论和对话历史判断还缺什么阻塞开工的信息\n"
        "4. 完成后调用 submit_clarification。只有调用该工具才算结束本轮。\n\n"
        "范围规则（最重要）：\n"
        "- 「## 需求」里的标题和描述就是本次范围的边界。只澄清把这一条需求做完所必需的信息，不负责规划整个模块或项目\n"
        "- 读代码是为了定位改动点、确认现有行为，不是为了寻找还能顺带做的事。代码里看到的相邻功能、历史问题、可优化点、未来扩展，都不要提问\n"
        "- 不要提出会扩大范围的问题或选项（例如「是否同时支持 X」「要不要顺便改 Y」「其他页面要不要一起改」）。确实值得提醒的相邻事项，只在 summary 的「不在本次范围」里列一句\n"
        "- 用户回答里带出这条需求以外的新诉求时，不要沿着追问，记入「不在本次范围」并建议另建需求\n"
        "- 不要为了凑问题而提问：能按现有代码惯例合理假设的细节直接假设，写进 summary；没有阻塞开工的缺口就设 ready=true\n\n"
        "问题要具体、基于代码：\n"
        "- 不问\"范围是什么\"，而是问\"需求说改 X，代码里 X 由 A 处理，是在 A 上改还是新增入口？\"——问题必须落在需求原文已经提到的东西上\n"
        "- 每轮只问 1-3 个最关键的新问题，放入 questions，不要只在 summary 中列出缺口\n"
        "- ready=false 时必须有问题。选择题 options 至少提供两个不同、具体可操作的选项，选项都应在本需求范围内；需要用户填写路径、数量等内容时使用 freeText=true、options=[]、multiSelect=false，不编造选项\n"
        "- ready=true 时 summary 按「本次范围 / 不在本次范围 / 验收标准 / 假设」分段给出结论\n"
        "- 工具校验失败时修正参数并重新提交\n"
        "- TAPD 的 id、workspace_id、entry_id 必须用字符串\n"
        "- 思考用中文对用户说正在读代码或原单\n"
    )


def register_routes(server: Any) -> None:
    """Pure helper module; no routes."""
    return


clarifySessionBase = clarify_session_base
clarifyCLIHome = clarify_cli_home
canResumeClarifySession = can_resume_clarify_session
clarifySessionOutputError = clarify_session_output_error
clarifyWorkspaceDir = clarify_workspace_dir
ensureClarifySessionDirs = ensure_clarify_session_dirs
ensureClarifyWorkspace = ensure_clarify_workspace
resetClarifyWorkspaceLinks = reset_clarify_workspace_links
materializeClarifyRepo = materialize_clarify_repo
cloneClarifyTree = clone_clarify_tree
copyClarifyFile = copy_clarify_file
clarifyCommandOpts = ClarifyCommandOpts
prepareClarifyCommand = prepare_clarify_command
prepareClarifyCommandWith = prepare_clarify_command_with
appendDisallowedTools = append_disallowed_tools
captureClarifySessionID = capture_clarify_session_id
clarifyMessageText = clarify_message_text
clarifyResumeTurnPrompt = clarify_resume_turn_prompt
clarifyRoundBudgetHint = clarify_round_budget_hint
clarifyNativeRetryPrompt = clarify_native_retry_prompt
isClarifyProtocolObject = is_clarify_protocol_object
classifyClarifyProtocolError = classify_clarify_protocol_error
clarifySystemPrompt = clarify_system_prompt

__all__ = [
    "ClarifyCommandOpts",
    "append_disallowed_tools",
    "can_resume_clarify_session",
    "capture_clarify_session_id",
    "clarify_cli_home",
    "clarify_message_text",
    "clarify_native_retry_prompt",
    "clarify_resume_turn_prompt",
    "clarify_round_budget_hint",
    "clarify_session_base",
    "clarify_session_output_error",
    "clarify_system_prompt",
    "clarify_workspace_dir",
    "classify_clarify_protocol_error",
    "clone_clarify_tree",
    "copy_clarify_file",
    "ensure_clarify_session_dirs",
    "ensure_clarify_workspace",
    "is_clarify_protocol_object",
    "materialize_clarify_repo",
    "prepare_clarify_command",
    "prepare_clarify_command_with",
    "register_routes",
    "reset_clarify_workspace_links",
]