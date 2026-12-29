"""HTTP(S) Git clone URL validation."""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

from ..domain.https_host import parse_git_http_endpoint


class GitRepositoryURLError(ValueError):
    """Invalid Git HTTP(S) repository URL."""


def git_http_repository_url(raw: str) -> tuple[str, str]:
    value = (raw or "").strip()
    if value.startswith("git clone "):
        value = value.removeprefix("git clone ").strip()
    try:
        parts = urlsplit(value)
    except ValueError:
        raise GitRepositoryURLError("请提供不含凭据、查询参数或片段的 HTTP(S) Git 克隆地址") from None
    if (
        parts.scheme not in ("http", "https")
        or parts.username is not None
        or parts.password is not None
        or parts.query != ""
        or parts.fragment != ""
        or any(ch in value for ch in "\\\t\r\n ")
    ):
        raise GitRepositoryURLError("请提供不含凭据、查询参数或片段的 HTTP(S) Git 克隆地址")
    try:
        endpoint = parse_git_http_endpoint(f"{parts.scheme}://{parts.netloc}")
    except Exception as exc:
        raise GitRepositoryURLError(str(exc)) from None
    path = parts.path.strip("/")
    if path == "":
        raise GitRepositoryURLError("Git 地址缺少仓库路径")
    for part in path.split("/"):
        if part in ("", ".", "..") or any(ord(ch) < 0x20 or ord(ch) == 0x7F or ord(ch) == 0x85 for ch in part):
            raise GitRepositoryURLError("Git 仓库路径无效")
    new_path = "/" + path
    netloc = endpoint.authority
    result = urlunsplit((parts.scheme, netloc, new_path, "", ""))
    name = path.rsplit("/", 1)[-1].removesuffix(".git")
    if name == "":
        raise GitRepositoryURLError("Git 仓库名称不能为空")
    return result, name


GitHTTPRepositoryURL = git_http_repository_url