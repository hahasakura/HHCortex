"""Multi-repository preview build inspection and index publication."""

from __future__ import annotations

import os
import stat as statmod
from dataclasses import dataclass, field
from urllib.parse import quote

from .. import locale
from ..domain import constants, runner
from ..domain.preview_detect import detect_frontend_project
from ..domain.repository_preview import repository_preview_site_dir
from ..gofmt import go_quote
from ..previewui import write_index
from .path import ErrNoFrontendRepositories, sanitize_rel_path


@dataclass
class RepositorySite:
    name: str = ""
    workspace_dir: str = ""
    output_dir: str = ""
    href: str = ""

    @property
    def Name(self) -> str:
        return self.name

    @property
    def WorkspaceDir(self) -> str:
        return self.workspace_dir

    @property
    def OutputDir(self) -> str:
        return self.output_dir

    @property
    def Href(self) -> str:
        return self.href


@dataclass
class RepositoryBuild:
    workspace: str = ""
    source: str = ""
    index_file: str = ""
    sites: list[RepositorySite] = field(default_factory=list)

    def publish_index(self) -> None:
        os.makedirs(self.workspace, exist_ok=True)
        missing: list[str] = []
        for site in self.sites:
            entry = _join_rel(site.output_dir, self.index_file)
            full = os.path.join(self.workspace, *entry.split("/"))
            try:
                st = os.lstat(full)
                ok = statmod.S_ISREG(st.st_mode) and st.st_size != 0
            except OSError:
                ok = False
            if not ok:
                missing.append(f"{site.name}（{entry}）")
        if missing:
            raise ValueError("以下仓库缺少有效的预览入口：" + "、".join(missing))
        import io

        buf = io.StringIO()
        write_index(buf, self.sites)
        entry = _join_rel(self.source, self.index_file)
        full = os.path.join(self.workspace, *entry.split("/"))
        parent = os.path.dirname(full)
        os.makedirs(parent, mode=0o755, exist_ok=True)
        tmp = os.path.join(parent, ".preview-index-" + _random_text())
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(tmp, flags, 0o644)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(buf.getvalue().encode("utf-8"))
            os.replace(tmp, full)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise


def _random_text() -> str:
    import base64
    import secrets

    return base64.b32encode(secrets.token_bytes(16)).decode("ascii").rstrip("=")


def _join_rel(a: str, b: str) -> str:
    import posixpath

    return posixpath.join(a, b)


def _get(obj, name: str, default=None):
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        snake = _snake(name)
        return obj.get(snake, default)
    if hasattr(obj, name):
        return getattr(obj, name)
    snake = _snake(name)
    return getattr(obj, snake, default)


def _snake(name: str) -> str:
    out = []
    for index, ch in enumerate(name):
        if ch.isupper() and index:
            out.append("_")
        out.append(ch.lower())
    return "".join(out)


def inspect_repository_build(workspace: str, plan) -> RepositoryBuild:
    source_raw = _get(plan, "SourcePath", "") or ""
    index_raw = _get(plan, "IndexFile", "") or ""
    source = sanitize_rel_path(source_raw)
    index = sanitize_rel_path(index_raw)
    if source != source_raw or index != index_raw or index.split("/", 1)[0] == constants.RepositoryPreviewSitesDir:
        raise ValueError(f"多仓库预览路径无效：{go_quote(source_raw)} / {go_quote(index_raw)}")
    if not os.path.isdir(workspace):
        raise FileNotFoundError(workspace)
    repositories = list(_get(plan, "Repositories", []) or [])
    dirs: list[str] = []
    for repo in repositories:
        dir_value = _get(repo, "WorkspaceDir", "") or ""
        if dir_value == "":
            dir_value = "."
        if dir_value != "." and not runner.safe_workspace_rel_path(dir_value):
            raise ValueError(f"仓库 {go_quote(_get(repo, 'Name', '') or '')} 的检出路径无效：{go_quote(dir_value)}")
        full = os.path.join(workspace, *dir_value.split("/")) if dir_value != "." else workspace
        try:
            st = os.lstat(full)
            ok = statmod.S_ISDIR(st.st_mode)
        except OSError:
            ok = False
        if not ok:
            raise ValueError(
                f"无法读取仓库 {go_quote(_get(repo, 'Name', '') or '')} 的检出目录 {go_quote(dir_value)}"
            )
        dirs.append(full)
    if not os.path.isdir(workspace):
        raise FileNotFoundError(workspace)
    build = RepositoryBuild(workspace=workspace, source=source, index_file=index)
    depth = index.count("/")
    for i, repo in enumerate(repositories):
        found, _ = detect_frontend_project(dirs[i], dirs)
        if not found:
            continue
        site_dir = repository_preview_site_dir(i)
        href_path = "../" * depth + _join_rel(site_dir, index)
        href = quote(href_path, safe="/:@!$&'()*+,;=-._~")
        build.sites.append(
            RepositorySite(
                name=str(_get(repo, "Name", "") or ""),
                workspace_dir=str(_get(repo, "WorkspaceDir", "") or ""),
                output_dir=_join_rel(source, site_dir),
                href=href,
            )
        )
    if not build.sites:
        raise ErrNoFrontendRepositories()
    return build


def _lang_text(lang, zh: str, en: str) -> str:
    if lang is None:
        return zh
    if isinstance(lang, str):
        return locale.text(lang, zh, en)
    if hasattr(lang, "Text"):
        return lang.Text(zh, en)
    if hasattr(lang, "text"):
        try:
            return lang.text(zh, en)
        except TypeError:
            return lang.text(zh) if locale.from_context() != locale.ENGLISH else lang.text(en)
    return locale.text(locale.from_context(), zh, en)


def repository_build_prompt(lang, plan) -> str:
    repositories = list(_get(plan, "Repositories", []) or [])
    source_path = _get(plan, "SourcePath", "") or ""
    index_file = _get(plan, "IndexFile", "") or ""
    parts: list[str] = []
    parts.append(
        _lang_text(
            lang,
            "## 多仓库前端预览\n\n逐一检查下列仓库。对每个有前端工程的仓库，安装依赖并执行生产构建或静态导出。每个仓库的静态文件写入对应目录。\n\n",
            "## Frontend previews for multiple repositories\n\n"
            "Check each repository. If it has a frontend, install dependencies, run a production build or static export, "
            "and write the static files to the listed directory.\n\n",
        )
    )
    for i, repo in enumerate(repositories):
        dir_value = _get(repo, "WorkspaceDir", "") or ""
        if dir_value == "":
            dir_value = "."
        out = _join_rel(source_path, repository_preview_site_dir(i))
        line = _lang_text(
            lang,
            "- 仓库 %s（检出目录 %s）：静态产物目录 %s，入口 %s。\n",
            "- Repository %s (checkout %s), static output %s, entry %s.\n",
        )
        # Format the repository prompt line with the repository name, directory,
        # output path and plan index path.
        name_q = go_quote(str(_get(repo, "Name", "") or ""))
        dir_q = go_quote(dir_value)
        out_q = go_quote(out)
        entry_q = go_quote(_join_rel(out, index_file))
        # Quote placeholders inside translated strings require manual replacement
        rendered = _format_go_quotes(line, name_q, dir_q, out_q, entry_q)
        parts.append(rendered)
    parts.append(
        _lang_text(
            lang,
            "\n生产构建使用相对资源根，例如 Vite `base: './'`、webpack/rspack `publicPath: 'auto'`。保留入口引用的 JS、CSS 和资源。预览打开时网关拦截 fetch/XHR 并使用用户配置的后端地址。\n\n",
            "\nUse a relative asset base, such as Vite `base: './'` or webpack/rspack `publicPath: 'auto'`. "
            "Keep the JS, CSS, and assets referenced by each entry. The preview gateway sends fetch/XHR requests to "
            "the configured backend.\n\n",
        )
    )
    parts.append(
        _lang_text(
            lang,
            "跳过无前端工程的仓库。使用现有代码，不要编造页面、启动开发服务器、修改 git remote 或复制源码、node_modules、.git。逐仓库汇报构建或跳过的结果，构建失败时注明仓库和错误。站点列表由平台生成。\n",
            "Skip repositories without a frontend. Use existing code. Do not invent pages, start development servers, "
            "edit Git remotes, or copy source code, node_modules, or .git into the output. "
            "Report each build, skip, or error in English. The platform generates the site list.\n",
        )
    )
    return "".join(parts)


def _format_go_quotes(template: str, *args: str) -> str:
    out: list[str] = []
    arg_index = 0
    i = 0
    while i < len(template):
        if template[i] == "%" and i + 1 < len(template):
            code = template[i + 1]
            if code == "%":
                out.append("%")
                i += 2
                continue
            if code == "q" and arg_index < len(args):
                out.append(args[arg_index])
                arg_index += 1
                i += 2
                continue
            if code == "s" and arg_index < len(args):
                out.append(args[arg_index])
                arg_index += 1
                i += 2
                continue
        out.append(template[i])
        i += 1
    return "".join(out)


InspectRepositoryBuild = inspect_repository_build
RepositoryBuildPrompt = repository_build_prompt

__all__ = [
    "InspectRepositoryBuild",
    "RepositoryBuild",
    "RepositoryBuildPrompt",
    "RepositorySite",
    "inspect_repository_build",
    "repository_build_prompt",
]