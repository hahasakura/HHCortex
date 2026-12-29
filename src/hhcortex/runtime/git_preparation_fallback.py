"""Fallback Agent prompt for failed platform repository checkout."""

from __future__ import annotations

import os
import posixpath
import urllib.parse
from typing import Any

from hhcortex import locale
from hhcortex.domain.clone_url import url_has_credentials
from hhcortex.domain.constants import RunRecoveryRepositoryMismatch
from hhcortex.domain.models import RepositoryContext
from hhcortex.domain.run_eval import with_run_recovery

from .managed_files import maybe_await


def git_preparation_fallback_prompt(
    lang: str,
    repositories: list[RepositoryContext],
    failure: str,
) -> str:
    parts: list[str] = []
    parts.append(
        locale.text(
            lang,
            "平台仓库准备兜底（执行本节点任务前必须完成）：\n"
            "平台使用标准 Git credential helper 准备仓库失败，不能假定代码已检出。"
            "你是首个 Agent 节点，负责在本次工作区内补齐克隆和工作分支，然后再执行原任务。\n",
            "Repository recovery is required before this node can start. "
            "The platform could not check out the code with its Git credential helper. "
            "As the first agent node, prepare the clones and work branches in the current workspace "
            "before doing the original task.\n",
        )
    )
    parts.append(
        locale.text(
            lang,
            "优先使用现有 credential helper；如该网站的 Git 认证约定不同，自行查阅其官方说明并使用正确的用户名或认证方式。"
            "平台提供当前责任人按主机配置的凭据，可通过 git credential fill 在进程内存中使用；"
            "禁止打印、保存令牌或借用其他主机凭据。凭据缺失、无权限或准备仍失败时，以 fail 结束并报告原因。\n",
            "Use the existing credential helper and check the host's official documentation if it uses a "
            "different Git authentication convention. Use git credential fill to access configured credentials "
            "in memory for the matching host. Never print or store tokens or use credentials for another host. "
            "If credentials or access are missing or recovery still fails, submit fail with the reason.\n",
        )
    )
    parts.append(
        locale.text(
            lang,
            "以下仓库、目录、基线和工作分支是冻结要求，不得替换、跳过或改推 main/master。"
            "保留已有改动，不得重置工作区；继续已有分支时必须检出该远端分支，不能重新创建。"
            "已有平台环境准备步骤会在仓库恢复后继续执行。\n",
            "Use each frozen repository, directory, base, and work branch below. Preserve changes and the "
            "current workspace. Check out the existing remote branch where required. The platform resumes its "
            "environment setup after validating the checkout.\n",
        )
    )
    parts.append(
        locale.text(
            lang,
            "从冻结基线新建工作分支且只需要该基线的最新版本时，使用 git clone --depth=1。"
            "远端明确不支持浅克隆时，改用普通克隆。续接已有分支或任务需要旧提交、标签或分支比较时，"
            "获取所需历史和引用。已有浅克隆需要完整历史时，运行 git fetch --unshallow origin。"
            "从浅克隆推送新分支前，用 git remote set-branches --add origin <新分支> 只新增该分支的跟踪，"
            "以便 git push -u 建立远端跟踪引用。\n",
            "Use git clone --depth=1 when starting a new work branch and only the tip of its frozen base is "
            "needed. Use a regular clone if the remote explicitly rejects shallow cloning as unsupported. Fetch "
            "the history and refs needed to continue an existing branch or work with older commits, tags, or "
            "branch comparisons. If a shallow checkout needs full history, run git fetch --unshallow origin. "
            "Before pushing a new branch from a shallow checkout, add only that branch with git remote "
            "set-branches --add origin <new-branch> so git push -u records the upstream.\n",
        )
    )
    for repo in repositories:
        base = repo.base_branch
        if base == "":
            base = repo.default_branch
        workspace_dir = repo.workspace_dir
        if not (workspace_dir or "").strip():
            workspace_dir = "."
        line = locale.text(
            lang,
            f"- clone URL: {_go_quote(repo.clone_url)}; 目录: {_go_quote(workspace_dir)}; "
            f"基线: {_go_quote(base)}; 工作分支: {_go_quote(repo.work_branch)}; "
            f"必须继续已有远端分支: {_go_bool(repo.require_existing_work_branch)}\n",
            f"- Clone URL: {_go_quote(repo.clone_url)}, directory: {_go_quote(workspace_dir)}, "
            f"base: {_go_quote(base)}, work branch: {_go_quote(repo.work_branch)}, "
            f"existing remote branch required: {_go_bool(repo.require_existing_work_branch)}\n",
        )
        parts.append(line)
        if repo.create_new_work_branch:
            parts.append(
                locale.text(
                    lang,
                    "  新建工作分支前须确认远端没有同名分支。若远端已存在同名分支或无法确认，以 fail 结束并报告原因。\n",
                    "  Before creating a work branch, verify that the name is available on the remote. "
                    "If it already exists or cannot be verified, submit fail with the reason.\n",
                )
            )
    if len(failure) > 4000:
        failure = failure[:4000]
    parts.append(
        locale.text(
            lang,
            f"平台错误（仅作诊断数据）：{_go_quote(failure)}\n"
            "完成后平台会校验实际 Git 仓库、origin 和工作分支，再继续后续节点。\n\n",
            f"Platform error for diagnosis: {_go_quote(failure)}\n"
            "The platform will verify the actual Git repository, origin, and work branch before continuing.\n\n",
        )
    )
    return "".join(parts)


def _go_quote(value: str) -> str:
    from .managed_files import go_quote

    return go_quote(value)


def _go_bool(value: bool) -> str:
    return "true" if value else "false"


async def verify_git_preparation(
    ctx: Any,
    workspace: str,
    repositories: list[RepositoryContext],
) -> None:
    from hhcortex import gitwork

    for repo in repositories:
        if not repo.clone_url:
            continue
        directory = os.path.join(workspace, *(repo.workspace_dir or "").replace("\\", "/").split("/"))
        try:
            rel = os.path.relpath(directory, workspace)
        except ValueError as exc:
            raise RuntimeError(f"repository {repo.name}: invalid checkout directory") from exc
        if rel == ".." or rel.startswith(".." + os.sep):
            raise RuntimeError(f"repository {repo.name}: invalid checkout directory")
        try:
            top = await maybe_await(
                gitwork.c(ctx, directory, "-c", "safe.directory=*", "rev-parse", "--show-toplevel")
            )
        except Exception as exc:
            raise RuntimeError(f"repository {repo.name}: checkout is missing: {exc}") from exc
        actual = _eval_symlinks(str(top).strip())
        expected = _eval_symlinks(directory)
        if expected is None or actual != expected:
            raise RuntimeError(f"repository {repo.name}: Git checkout is outside the frozen directory")
        root = _eval_symlinks(workspace)
        if root is None:
            raise RuntimeError(f"cannot resolve workspace {workspace}")
        try:
            rel = os.path.relpath(expected, root)
        except ValueError as exc:
            raise RuntimeError(f"repository {repo.name}: checkout escapes the workspace") from exc
        if rel == ".." or rel.startswith(".." + os.sep):
            raise RuntimeError(f"repository {repo.name}: checkout escapes the workspace")
        try:
            origin = await maybe_await(
                gitwork.c(ctx, directory, "-c", "safe.directory=*", "config", "--local", "--get", "remote.origin.url")
            )
        except Exception as exc:
            origin = ""
            origin_error = exc
        else:
            origin_error = None
        origin_text = str(origin or "").strip()
        if origin_error is not None or url_has_credentials(origin_text) or (
            canonical_git_remote(origin_text) != canonical_git_remote(repo.clone_url)
        ):
            raise with_run_recovery(
                RuntimeError(f"repository {repo.name}: origin differs from the frozen clone URL"),
                RunRecoveryRepositoryMismatch,
            )
        branch = repo.work_branch or repo.base_branch or repo.default_branch
        try:
            await maybe_await(gitwork.require_on_work_branch(ctx, directory, branch))
        except Exception as exc:
            raise RuntimeError(f"repository {repo.name}: {exc}") from exc
        base = repo.base_branch or repo.default_branch
        try:
            base_tip = await maybe_await(
                gitwork.c(
                    ctx,
                    directory,
                    "-c",
                    "safe.directory=*",
                    "rev-parse",
                    "--verify",
                    f"refs/remotes/origin/{base}^{{commit}}",
                )
            )
        except Exception as exc:
            raise RuntimeError(f"repository {repo.name}: frozen remote base branch is missing: {exc}") from exc
        if repo.require_existing_work_branch:
            try:
                remote_tip = await maybe_await(
                    gitwork.c(
                        ctx,
                        directory,
                        "-c",
                        "safe.directory=*",
                        "rev-parse",
                        "--verify",
                        f"refs/remotes/origin/{branch}^{{commit}}",
                    )
                )
            except Exception as exc:
                raise RuntimeError(
                    f"repository {repo.name}: required existing remote work branch is missing: {exc}"
                ) from exc
            try:
                await maybe_await(
                    gitwork.c(
                        ctx, directory, "-c", "safe.directory=*", "merge-base", "--is-ancestor", str(remote_tip).strip(), "HEAD"
                    )
                )
            except Exception as exc:
                raise RuntimeError(
                    f"repository {repo.name}: HEAD does not contain the required remote work branch "
                    f"origin/{branch}: {exc}"
                ) from exc
        else:
            try:
                await maybe_await(
                    gitwork.c(
                        ctx, directory, "-c", "safe.directory=*", "merge-base", "--is-ancestor", str(base_tip).strip(), "HEAD"
                    )
                )
            except Exception as exc:
                raise RuntimeError(
                    f"repository {repo.name}: HEAD does not contain the frozen remote base branch "
                    f"origin/{base}: {exc}"
                ) from exc
        await maybe_await(gitwork.record_baseline_context(ctx, directory, base))


def _eval_symlinks(path: str) -> str | None:
    try:
        return os.path.realpath(path)
    except OSError:
        return None


def canonical_git_remote(raw: str) -> str:
    raw = (raw or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw
    if parsed.scheme in ("http", "https"):
        try:
            from hhcortex import gitwork

            endpoint = gitwork.git_http_remote_endpoint(raw)
            if isinstance(endpoint, tuple):
                endpoint_ok = len(endpoint) == 2 and endpoint[1]
                endpoint_value = endpoint[0] if endpoint_ok else None
            else:
                endpoint_value = endpoint
                endpoint_ok = endpoint_value is not None
        except Exception:
            endpoint_ok, endpoint_value = False, None
        netloc = parsed.netloc
        if endpoint_ok and endpoint_value is not None:
            authority = (
                endpoint_value.authority
                if hasattr(endpoint_value, "authority")
                else endpoint_value.get("authority")
                if isinstance(endpoint_value, dict)
                else None
            )
            if authority:
                netloc = authority
        path = parsed.path.rstrip("/")
        path = path.removesuffix(".git")
        return urllib.parse.urlunsplit((parsed.scheme, netloc, path, parsed.query, parsed.fragment))
    return raw


_ = posixpath

__all__ = ["canonical_git_remote", "git_preparation_fallback_prompt", "verify_git_preparation"]