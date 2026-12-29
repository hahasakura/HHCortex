"""TAPD work item URL parsing."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from hhcortex import config

TAPD_DEFAULT_HOST = "www.tapd.cn"
_TAPD_ALLOWED_HOSTS = {"tapd.example.com", "www.tapd.cn", "tapd.cn"}
_TAPD_TRAILING_PUNCTUATION = ".,;:!?"
_BARE_HOST_PREFIX_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.@/")

_TAPD_WORKSPACE_PATH_RE = re.compile(r"^/(?:tapd_fe/)?(\d{2,12})(?:/|$)")
_TAPD_DETAIL_PATH_RE = re.compile(
    r"/(story/detail|stories/view|bug/detail|bugs/view|task/detail|tasks/view)/(\d+)/?$"
)
_TAPD_PREVIEW_ID_RE = re.compile(r"^(story|bug|task)_(\d+)$")


@dataclass(frozen=True)
class TAPDStoryRef:
    """TAPD record identified from a pasted web URL."""

    workspace_id: str = ""
    story_id: str = ""
    kind: str = "story"


def tapd_url_pattern(host: str) -> re.Pattern[str]:
    """Compile the pasted-URL matcher for a configured TAPD web host."""
    return re.compile(
        r"(?:[a-z][a-z0-9+.-]*://|//|(?:tapd\.example\.com|(?:www\.)?tapd\.cn|"
        + re.escape(host)
        + r")/)[^\s<>\[\](){}\"'`，。；：！？、（）【】《》「」『』]+",
        re.IGNORECASE,
    )


_TAPD_PASTED_URL_RE = tapd_url_pattern(TAPD_DEFAULT_HOST)


def tapd_work_item_url(workspace: str, kind: str, item_id: str) -> str:
    return f"https://{config.tapd_web_host()}/tapd_fe/{workspace}/{kind}/detail/{item_id}"


def _configured_host() -> str:
    host = config.tapd_web_host()
    return host if host else TAPD_DEFAULT_HOST


def parse_tapd_story_url(raw: str) -> TAPDStoryRef:
    """Extract one TAPD record from a URL or pasted title and link."""
    raw = raw.strip()
    if raw == "":
        raise ValueError("请粘贴 TAPD 需求链接")
    found: TAPDStoryRef | None = None
    first_err: Exception | None = None
    configured = _configured_host()
    pattern = _TAPD_PASTED_URL_RE
    if configured != TAPD_DEFAULT_HOST:
        pattern = tapd_url_pattern(configured)
    for match in pattern.finditer(raw):
        candidate = raw[match.start() : match.end()]
        if (
            "://" not in candidate
            and not candidate.startswith("//")
            and match.start() > 0
            and raw[match.start() - 1] in _BARE_HOST_PREFIX_CHARS
        ):
            continue
        candidate = candidate.rstrip(_TAPD_TRAILING_PUNCTUATION)
        try:
            ref = parse_tapd_story_link(candidate)
        except ValueError as exc:
            if first_err is None:
                first_err = exc
            continue
        if found is not None and found.story_id != "" and ref != found:
            raise ValueError("检测到多个不同的 TAPD 需求、缺陷或任务链接，请每次只导入一个")
        found = ref
    if found is not None and found.story_id != "":
        return found
    if first_err is not None:
        raise first_err
    raise ValueError("无法识别 TAPD 链接，请粘贴需求详情链接（可包含标题）")


def parse_tapd_story_link(raw: str) -> TAPDStoryRef:
    if raw.startswith("//"):
        raw = "https:" + raw
    elif "://" not in raw:
        raw = "https://" + raw
    try:
        parsed = urlparse(raw)
        hostname = parsed.hostname
    except ValueError as exc:
        raise ValueError("无法识别 TAPD 链接") from exc
    if not parsed.netloc or not hostname:
        raise ValueError("无法识别 TAPD 链接")
    host = hostname.lower()
    configured_host = _configured_host()
    host_port = parsed.netloc.rsplit("@", 1)[-1]
    scheme = parsed.scheme
    if (
        scheme not in ("https", "http")
        or parsed.username is not None
        or "@" in parsed.netloc
        or (
            host not in _TAPD_ALLOWED_HOSTS
            and host_port.casefold() != configured_host.casefold()
        )
    ):
        raise ValueError(f"请粘贴 {configured_host} 的 TAPD 工作项详情链接")
    path = parsed.path
    ref = TAPDStoryRef(kind="story")
    workspace_match = _TAPD_WORKSPACE_PATH_RE.search(path)
    if workspace_match:
        ref = TAPDStoryRef(workspace_id=workspace_match.group(1), story_id="", kind="story")
    preview = ""
    if parsed.query:
        preview = parse_qs(parsed.query, keep_blank_values=True).get("dialog_preview_id", [""])[0]
    preview_match = _TAPD_PREVIEW_ID_RE.match(preview)
    if preview_match:
        ref = TAPDStoryRef(
            workspace_id=ref.workspace_id,
            story_id=preview_match.group(2),
            kind=preview_match.group(1),
        )
    if ref.story_id == "":
        detail_match = _TAPD_DETAIL_PATH_RE.search(path)
        if detail_match:
            kind = "story"
            prefix = detail_match.group(1)
            if prefix.startswith("bug"):
                kind = "bug"
            elif prefix.startswith("task"):
                kind = "task"
            ref = TAPDStoryRef(
                workspace_id=ref.workspace_id,
                story_id=detail_match.group(2),
                kind=kind,
            )
    if ref.workspace_id == "" or ref.story_id == "" or ref.workspace_id == ref.story_id:
        raise ValueError("链接里找不到 TAPD 项目和需求 ID，请使用需求详情页地址")
    return ref


def tapd_workspace_from_url(raw: str) -> str:
    try:
        return parse_tapd_story_url(raw).workspace_id
    except ValueError:
        return ""


def tapd_external_type(issue) -> str:
    """Return the TAPD work item kind (story/bug/task) for an issue."""
    ext = getattr(issue, "external_ref", None)
    if ext is not None:
        kind = (ext.external_type or "").strip()
        if kind in ("story", "bug", "task"):
            return kind
        try:
            return parse_tapd_story_url(ext.external_url or "").kind
        except ValueError:
            pass
    issue_id = getattr(issue, "id", "") or ""
    if issue_id.startswith("tapd-task-"):
        return "task"
    if getattr(issue, "kind", "") == "bug":
        return "bug"
    return "story"


def tapd_issue_is_task(issue) -> bool:
    return tapd_external_type(issue) == "task"


__all__ = [
    "TAPDStoryRef",
    "parse_tapd_story_link",
    "parse_tapd_story_url",
    "tapd_external_type",
    "tapd_issue_is_task",
    "tapd_url_pattern",
    "tapd_work_item_url",
    "tapd_workspace_from_url",
]