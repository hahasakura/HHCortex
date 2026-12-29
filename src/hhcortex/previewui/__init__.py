"""Platform site picker rendering for preview links and ZIP exports.

Static assets are loaded package-relative.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, TextIO

_PACKAGE_DIR = Path(__file__).resolve().parent
SITE_STYLES = (_PACKAGE_DIR / "sites.css").read_text(encoding="utf-8")
SITE_THEME_SCRIPT = (_PACKAGE_DIR / "theme.js").read_text(encoding="utf-8")

PRESENTATION_START = "<!-- HHCortex site picker -->"
PRESENTATION_END = "<!-- /HHCortex site picker -->"

SITE_SEARCH_MINIMUM = 5

PRESENTATION = (
    PRESENTATION_START
    + "\n<style>\n"
    + SITE_STYLES
    + "</style>\n<script>\n"
    + SITE_THEME_SCRIPT
    + "</script>\n"
    + PRESENTATION_END
)
presentation = PRESENTATION


def _escape(value: Any) -> str:
    text = "" if value is None else str(value)
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&#34;")
        .replace("'", "&#39;")
    )


def _field(site: Any, name: str, default: str = "") -> str:
    if isinstance(site, dict):
        value = site.get(name, default)
        if value is None:
            value = site.get(name[:1].lower() + name[1:], default)
    else:
        value = getattr(site, name, default)
        if value is None:
            value = getattr(site, name[:1].lower() + name[1:], default)
    return "" if value is None else str(value)


_HEAD = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  <title>选择预览站点 · HHCortex / 慧核</title>
"""
_HEAD_AFTER = """</head>
<body>
  <main class="site-picker">
    <div class="site-picker-inner">
      <div class="site-picker-topbar">
        <div class="site-picker-brand">
          <svg class="site-picker-logo" viewBox="0 0 64 64" width="20" height="20" aria-hidden="true">
            <defs><linearGradient id="lfPreviewBrandGrad" x1="0" y1="8" x2="0" y2="58" gradientUnits="userSpaceOnUse"><stop offset="0" stop-color="#3b8eea"/><stop offset="1" stop-color="#8b5cf6"/></linearGradient></defs>
            <g fill="none" stroke="url(#lfPreviewBrandGrad)" stroke-width="7" stroke-linecap="round" stroke-linejoin="round"><path d="M10.5 27 A11.5 11.5 0 0 1 33.5 27 V45"/><circle cx="43.5" cy="45" r="10"/></g>
          </svg>
          <span>HHCortex / 慧核</span>
          <em>多仓库前端预览</em>
        </div>
        <button type="button" class="site-theme-btn" data-site-theme-toggle aria-label="切换明暗主题" title="切换明暗主题">
          <svg class="icon-sun" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
          <svg class="icon-moon" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>
        </button>
      </div>
      <header class="site-picker-head">
        <div class="site-picker-title-row">
          <h1 data-i18n-key="title">选择预览站点</h1>
          <span class="site-picker-count" data-site-count="{count}">{count} 个站点</span>
        </div>
        <p class="site-picker-desc" data-i18n-key="desc">本次运行已构建多个前端仓库，选择任意站点即可进入对应预览。</p>
      </header>
"""
_SEARCH = """      <label class="site-picker-search">
        <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/></svg>
        <input type="search" data-site-search placeholder="搜索仓库名称或目录…" aria-label="搜索预览站点">
      </label>
"""
_GRID_HEAD = """      <ul class="site-grid">
"""
_CARD_TEMPLATE = """        <li class="site-item">
          <a class="site-card" href="{href}" data-site-href="{href}" data-site-name="{name}"{dir_attr}>
            <div class="site-card-top">
              <span class="site-card-icon" aria-hidden="true">
                <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M3 9h18"/><circle cx="6.5" cy="6.5" r=".75" fill="currentColor" stroke="none"/><circle cx="9.2" cy="6.5" r=".75" fill="currentColor" stroke="none"/></svg>
              </span>
              <span class="site-card-index" aria-hidden="true">{num}</span>
            </div>
            <div class="site-card-body">
              <strong class="site-card-name">{name}</strong>
              {dir_block}
            </div>
            <div class="site-card-foot">
              <span class="site-card-action" data-i18n-key="open">打开预览</span>
              <svg class="site-card-arrow" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12h14"/><path d="m13 6 6 6-6 6"/></svg>
            </div>
          </a>
        </li>
"""
_TAIL = """      </ul>
      <p class="site-picker-empty" data-site-empty hidden>没有匹配的预览站点</p>
    </div>
  </main>
</body>
</html>"""


def _sites_list(sites: Any) -> list[Any]:
    if sites is None:
        return []
    return list(sites)


def render_index(sites: Any) -> str:
    items = _sites_list(sites)
    out = [_HEAD, PRESENTATION, _HEAD_AFTER.format(count=len(items))]
    if len(items) >= SITE_SEARCH_MINIMUM:
        out.append(_SEARCH)
    out.append(_GRID_HEAD)
    for index, site in enumerate(items):
        name = _field(site, "Name")
        workspace_dir = _field(site, "WorkspaceDir")
        href = _field(site, "Href")
        distinct = bool(workspace_dir) and name.casefold() != workspace_dir.casefold()
        dir_attr = f' data-site-dir="{_escape(workspace_dir)}"' if distinct else ""
        if distinct:
            dir_block = (
                f'<span class="site-card-dir" title="{_escape(workspace_dir)}">'
                '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" '
                'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
                '<path d="M3 17V7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8"/>'
                '<path d="M3 10h18v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>'
                f"<code>{_escape(workspace_dir)}</code></span>"
            )
        else:
            dir_block = ""
        out.append(
            _CARD_TEMPLATE.format(
                href=_escape(href),
                name=_escape(name),
                dir_attr=dir_attr,
                num=f"{index + 1:02d}",
                dir_block=dir_block,
            )
        )
    out.append(_TAIL)
    return "".join(out)


def write_index(writer: TextIO, sites: Any) -> None:
    writer.write(render_index(sites))


_LEGACY_SITE_LINK = re.compile(r'(<a href="[^"]*">)([^<]+)<small>([^<]+)</small>')


def style_index(doc: str) -> str:
    start = doc.find(PRESENTATION_START)
    if start >= 0:
        end = doc.find(PRESENTATION_END, start)
        if end >= 0:
            return doc[:start] + PRESENTATION + doc[end + len(PRESENTATION_END) :]

    def replace_link(match: re.Match[str]) -> str:
        if match.group(2).strip().casefold() == match.group(3).strip().casefold():
            return match.group(1) + match.group(2)
        return match.group(0)

    doc = _LEGACY_SITE_LINK.sub(replace_link, doc)
    end = doc.find("</head>")
    if end >= 0:
        return doc[:end] + PRESENTATION + doc[end:]
    return doc


WriteIndex = write_index
StyleIndex = style_index
SiteSearchMinimum = SITE_SEARCH_MINIMUM

__all__ = [
    "PRESENTATION",
    "PRESENTATION_END",
    "PRESENTATION_START",
    "SITE_SEARCH_MINIMUM",
    "SITE_STYLES",
    "SITE_THEME_SCRIPT",
    "SiteSearchMinimum",
    "StyleIndex",
    "WriteIndex",
    "presentation",
    "render_index",
    "style_index",
    "write_index",
]
