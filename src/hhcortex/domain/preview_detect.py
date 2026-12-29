"""Frontend project detection for the preview finalizer."""

from __future__ import annotations

import json
import os
import unicodedata

max_preview_detect_depth = 6
max_preview_detect_files = 8000

_SKIP_DIRS = frozenset(
    {
        "node_modules",
        ".git",
        ".svn",
        ".hg",
        "vendor",
        ".agentflow",
        ".next",
        ".nuxt",
        ".output",
        ".cache",
        ".turbo",
        "coverage",
        "tmp",
        "temp",
    }
)

_FRONTEND_CONFIG_FILES = frozenset(
    {
        "vite.config.js",
        "vite.config.ts",
        "vite.config.mjs",
        "vite.config.cjs",
        "webpack.config.js",
        "webpack.config.ts",
        "webpack.config.mjs",
        "rspack.config.js",
        "rspack.config.ts",
        "next.config.js",
        "next.config.mjs",
        "next.config.ts",
        "nuxt.config.js",
        "nuxt.config.ts",
        "angular.json",
        "svelte.config.js",
        "astro.config.mjs",
        "astro.config.ts",
        "vue.config.js",
        "remix.config.js",
    }
)

_FRONTEND_INDEX_NAMES = frozenset({"index.html", "index.htm"})

_FRONTEND_DEP_NAMES = frozenset(
    {
        "react",
        "react-dom",
        "react-scripts",
        "preact",
        "vue",
        "nuxt",
        "next",
        "svelte",
        "@sveltejs/kit",
        "vite",
        "webpack",
        "rspack",
        "@rspack/core",
        "@angular/core",
        "@angular/cli",
        "solid-js",
        "lit",
        "astro",
        "gatsby",
        "@remix-run/react",
        "parcel",
        "umi",
        "@vitejs/plugin-react",
        "@vitejs/plugin-vue",
    }
)

_FRONTEND_SCRIPT_TOKENS = (
    "vite",
    "webpack",
    "rspack",
    "next build",
    "next start",
    "next dev",
    "nuxt",
    "react-scripts",
    "vue-cli-service",
    "ng build",
    "ng serve",
    "svelte-kit",
    "astro build",
    "astro dev",
    "parcel",
)


def _to_slash(path: str) -> str:
    return path.replace("\\", "/")


def preview_detect_skip_dir(name: str, rel: str) -> bool:
    if name.lower() in _SKIP_DIRS:
        return True
    return _to_slash(rel).count("/") >= max_preview_detect_depth


def _script_words(command: str) -> list[str]:
    words: list[str] = []
    current: list[str] = []
    for ch in command.lower():
        category = unicodedata.category(ch)
        allowed = category.startswith("L") or category == "Nd" or ch in "_-."
        if allowed:
            current.append(ch)
        elif current:
            words.append("".join(current))
            current = []
    if current:
        words.append("".join(current))
    return words


def _read_package_json(path: str) -> dict[str, dict[str, str]] | None:
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return None
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    out: dict[str, dict[str, str]] = {}
    for key in ("dependencies", "devDependencies", "peerDependencies", "scripts"):
        group = data.get(key)
        if group is None:
            out[key] = {}
            continue
        if not isinstance(group, dict) or any(not isinstance(value, str) for value in group.values()):
            return None
        out[key] = group
    return out


def package_json_frontend(path: str) -> tuple[bool, str]:
    pkg = _read_package_json(path)
    if pkg is None:
        return False, ""
    for key in ("dependencies", "devDependencies", "peerDependencies"):
        for name in pkg[key]:
            if name.lower() in _FRONTEND_DEP_NAMES:
                return True, name
    for command in pkg["scripts"].values():
        script = " " + " ".join(_script_words(command)) + " "
        for token in _FRONTEND_SCRIPT_TOKENS:
            if f" {token} " in script:
                return True, "scripts:" + token
    return False, ""


def frontend_file_evidence(path: str, rel: str, name: str) -> tuple[bool, str]:
    lower = name.lower()
    if lower in _FRONTEND_INDEX_NAMES or lower in _FRONTEND_CONFIG_FILES:
        return True, _to_slash(rel)
    if lower != "package.json":
        return False, ""
    hit, why = package_json_frontend(path)
    if hit:
        return True, _to_slash(rel) + " (" + why + ")"
    return False, ""


def detect_frontend_project(root: str, excluded_dirs: tuple[str, ...] | list[str] = ()) -> tuple[bool, str]:
    value = (root or "").strip()
    if value == "":
        return False, "工作区为空"
    if not os.path.isdir(value):
        return False, "工作区不可读"
    excluded = list(excluded_dirs)
    state = {"found": False, "evidence": "", "files": 0}

    def walk(path: str, rel: str) -> bool:
        """Return True to skip the rest of the walk."""
        if state["found"]:
            return True
        try:
            entries = sorted(os.scandir(path), key=lambda entry: entry.name)
        except OSError:
            return False
        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False
            entry_path = os.path.join(path, entry.name)
            entry_rel = os.path.join(rel, entry.name) if rel else entry.name
            if is_dir:
                if preview_detect_skip_dir(entry.name, entry_rel) or entry_path in excluded:
                    continue
                if walk(entry_path, entry_rel):
                    return True
                continue
            state["files"] += 1
            if state["files"] > max_preview_detect_files:
                return True
            try:
                is_regular = entry.is_file(follow_symlinks=False)
            except OSError:
                is_regular = False
            if not is_regular:
                continue
            hit, why = frontend_file_evidence(entry_path, entry_rel, entry.name)
            if hit:
                state["found"] = True
                state["evidence"] = why
                return True
        return False

    walk(value, "")
    if state["found"]:
        return True, state["evidence"]
    return False, "未发现 Vite/webpack/Next 配置、前端依赖或 index.html"


__all__ = [
    "detect_frontend_project",
    "frontend_file_evidence",
    "max_preview_detect_depth",
    "max_preview_detect_files",
    "package_json_frontend",
    "preview_detect_skip_dir",
]