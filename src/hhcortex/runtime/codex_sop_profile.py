"""Codex SOP profile and environment helpers."""

from __future__ import annotations

import datetime
import math
import os
import re
import secrets
import shutil
import stat
import tomllib
from collections.abc import Callable
from typing import Any

from hhcortex.gofmt import go_quote

from .managed_files import (
    from_slash,
    open_workspace_path,
    reject_workspace_symlinks,
)

CODEX_SHELL_ENVIRONMENT_POLICY = "shell_environment_policy"


class CodexSOPError(RuntimeError):
    """Error returned by the Codex SOP helpers."""


def valid_codex_profile_name(name: str) -> bool:
    if name == "":
        return False
    for ch in name:
        if not (
            "a" <= ch <= "z"
            or "A" <= ch <= "Z"
            or "0" <= ch <= "9"
            or ch == "_"
            or ch == "-"
        ):
            return False
    return True


def lookup_env_slice(env: Any, key: str) -> str:
    """Look up an environment key in a []string or dict environment."""
    if env is None:
        return ""
    if isinstance(env, dict):
        value = env.get(key)
        return value if isinstance(value, str) else ""
    prefix = key + "="
    for entry in env:
        if isinstance(entry, str) and entry.startswith(prefix):
            return entry[len(prefix) :]
    return ""


def upsert_env_slice(env: Any, key: str, value: str) -> Any:
    """Return a copy of env with key set to value."""
    if isinstance(env, dict):
        out = dict(env)
        out[key] = value
        return out
    prefix = key + "="
    items = list(env or [])
    out: list[str] = []
    found = False
    for entry in items:
        if isinstance(entry, str) and entry.startswith(prefix):
            if not found:
                out.append(prefix + value)
                found = True
            continue
        out.append(entry)
    if not found:
        out.append(prefix + value)
    return out


def _cmd_env(cmd: Any) -> Any:
    if isinstance(cmd, dict):
        env = cmd.get("env")
        if env is None:
            env = cmd.get("environment")
        return env
    env = getattr(cmd, "environment", None)
    if env is not None:
        return env
    return getattr(cmd, "env", None)


def _set_cmd_env(cmd: Any, key: str, value: str) -> None:
    env = _cmd_env(cmd)
    updated = upsert_env_slice(env, key, value)
    if isinstance(cmd, dict):
        if "env" in cmd or "environment" not in cmd:
            cmd["env"] = updated
        else:
            cmd["environment"] = updated
        return
    if hasattr(cmd, "environment"):
        cmd.environment = updated
    else:
        cmd.env = updated


def _cmd_dir(cmd: Any) -> str:
    if isinstance(cmd, dict):
        value = cmd.get("cwd")
        if value is None:
            value = cmd.get("dir", "")
        return value or ""
    value = getattr(cmd, "working_dir", None)
    if value:
        return value
    value = getattr(cmd, "cwd", None)
    if value:
        return value
    return getattr(cmd, "dir", "") or ""


def _set_cmd_dir(cmd: Any, value: str) -> None:
    if isinstance(cmd, dict):
        if "cwd" in cmd or "dir" not in cmd:
            cmd["cwd"] = value
        else:
            cmd["dir"] = value
        return
    if hasattr(cmd, "working_dir"):
        cmd.working_dir = value
    elif hasattr(cmd, "cwd"):
        cmd.cwd = value
    else:
        cmd.dir = value


def _toml_escape(value: str) -> str:
    out = ['"']
    for ch in value:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\r":
            out.append("\\r")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


_BARE_TOML_KEY = re.compile(r"\A[A-Za-z0-9_-]+\Z")


def _toml_key(key: str) -> str:
    if _BARE_TOML_KEY.match(key):
        return key
    return _toml_escape(key)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "nan"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        return repr(value)
    if isinstance(value, str):
        return _toml_escape(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        if not value:
            return "{}"
        parts = []
        for key in sorted(value.keys(), key=str):
            item = value[key]
            if item is None:
                continue
            parts.append(f"{_toml_key(str(key))} = {_toml_value(item)}")
        return "{ " + ", ".join(parts) + " }"
    raise CodexSOPError(f"unsupported TOML value type {type(value).__name__}")


def marshal_codex_toml(data: dict[str, Any]) -> bytes:
    """Encode a decoded TOML table back to bytes."""
    lines: list[str] = []

    def emit_table(prefix: list[str], table: dict[str, Any]) -> None:
        scalars = [
            (k, v)
            for k, v in table.items()
            if not isinstance(v, dict) and v is not None
        ]
        subtables = [(k, v) for k, v in table.items() if isinstance(v, dict)]
        scalars.sort(key=lambda kv: str(kv[0]))
        subtables.sort(key=lambda kv: str(kv[0]))
        if prefix and (scalars or not subtables):
            lines.append("[" + ".".join(_toml_key(str(p)) for p in prefix) + "]")
        for key, value in scalars:
            lines.append(f"{_toml_key(str(key))} = {_toml_value(value)}")
        for key, value in subtables:
            emit_table([*prefix, str(key)], value)

    emit_table([], data)
    if not lines:
        return b""
    return ("\n".join(lines) + "\n").encode("utf-8")


def read_codex_profile_toml(home_dir: str, name: str) -> dict[str, Any] | None:
    path = os.path.join(home_dir, name)
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CodexSOPError(f"read Codex {name}: {exc}") from exc
    try:
        text = raw.decode("utf-8")
        parsed = tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError) as exc:
        raise CodexSOPError(f"parse Codex {name}: {exc}") from exc
    return parsed


def _open_home(workspace: str, home_path: str) -> tuple[str, str, str]:
    base, rel = open_workspace_path(workspace, home_path)
    home_dir = os.path.join(base, from_slash(rel))
    if not os.path.isdir(home_dir):
        raise CodexSOPError(f"open {home_path}: not a directory")
    return base, rel, home_dir


def prepare_codex_sop_profile(
    cmd: Any, workspace: str, profile: str, trust: bool
) -> Callable[[], None]:
    """Combine config.toml and <profile>.config.toml for app-server."""
    if profile == "":
        return lambda: None
    env = _cmd_env(cmd)
    home_path = lookup_env_slice(env, "CODEX_HOME")
    if home_path == "":
        raise CodexSOPError("Codex profile requires a private CODEX_HOME")
    try:
        base, home_rel, home_dir = _open_home(workspace, home_path)
    except CodexSOPError:
        raise
    except (ValueError, OSError) as exc:
        raise CodexSOPError(str(exc)) from exc
    base_cfg = read_codex_profile_toml(home_dir, "config.toml")
    legacy = None
    if isinstance(base_cfg, dict):
        candidate = base_cfg.get("profiles")
        if isinstance(candidate, dict):
            legacy = candidate
    if (
        isinstance(base_cfg, dict) and base_cfg.get("profile") == profile
    ) or (legacy is not None and legacy.get(profile) is not None):
        raise CodexSOPError(
            f"Codex profile {go_quote(profile)} is also defined as a legacy profile in config.toml"
        )
    overlay = read_codex_profile_toml(home_dir, profile + ".config.toml")
    if overlay is None and not trust:
        return lambda: None  # A missing profile file is an empty user layer in Codex.
    if base_cfg is None:
        base_cfg = {}
    try:
        merge_codex_profile_toml(base_cfg, overlay)
    except CodexSOPError as exc:
        raise CodexSOPError(f"merge Codex profile {go_quote(profile)}: {exc}") from exc
    try:
        content = marshal_codex_toml(base_cfg)
    except CodexSOPError as exc:
        raise CodexSOPError(f"encode Codex profile: {exc}") from exc

    # Share session files and the default state database with the original
    # private home, including when this command resumes a pre-existing thread.
    for dir_name in ("sessions", "archived_sessions"):
        try:
            os.makedirs(os.path.join(home_dir, dir_name), 0o700, exist_ok=True)
        except OSError as exc:
            raise CodexSOPError(str(exc)) from exc
    try:
        entries = sorted(os.listdir(home_dir))
    except OSError as exc:
        raise CodexSOPError(str(exc)) from exc
    parent_rel = os.path.dirname(home_rel)
    parent_dir = os.path.join(base, parent_rel) if parent_rel else base
    staging = ".codex-profile-" + secrets.token_hex(13)
    staging_dir = os.path.join(parent_dir, staging)
    try:
        os.mkdir(staging_dir, 0o700)
    except OSError as exc:
        raise CodexSOPError(str(exc)) from exc

    def cleanup() -> None:
        shutil.rmtree(staging_dir, ignore_errors=True)

    try:
        config_path = os.path.join(staging_dir, "config.toml")
        with open(config_path, "wb") as handle:
            handle.write(content)
        os.chmod(config_path, 0o600)
        for entry in entries:
            if entry == "config.toml":
                continue
            link_target = os.path.join("..", os.path.basename(home_rel), entry)
            os.symlink(link_target, os.path.join(staging_dir, entry))
    except OSError as exc:
        cleanup()
        raise CodexSOPError(str(exc)) from exc

    try:
        staged_home = os.path.join(os.path.dirname(home_path), staging)
        _set_cmd_env(cmd, "CODEX_HOME", staged_home)
        if lookup_env_slice(_cmd_env(cmd), "CODEX_SQLITE_HOME") == "":
            _set_cmd_env(cmd, "CODEX_SQLITE_HOME", home_path)
    except Exception:
        cleanup()
        raise
    return cleanup


def merge_codex_profile_toml(base: dict[str, Any], overlay: dict[str, Any] | None) -> None:
    policy = CODEX_SHELL_ENVIRONMENT_POLICY
    inherited_raw = base.get(policy)
    inherited = inherited_raw if isinstance(inherited_raw, dict) else None
    selected_raw = overlay.get(policy) if isinstance(overlay, dict) else None
    selected = selected_raw if isinstance(selected_raw, dict) else None
    try:
        lower = codex_profile_shell_filters(inherited)
    except CodexSOPError as exc:
        raise CodexSOPError(
            f"invalid shell environment policy in config.toml: {exc}"
        ) from exc
    try:
        upper = codex_profile_shell_filters(selected)
    except CodexSOPError as exc:
        raise CodexSOPError(
            f"invalid shell environment policy in the profile: {exc}"
        ) from exc
    exclude = selected is not None and "exclude" in selected
    include_only = selected is not None and "include_only" in selected
    # The higher layer selects the filter representation even when it is empty.
    if upper is not None:
        if inherited is not None:
            inherited.pop("exclude", None)
            inherited.pop("include_only", None)
        if lower is not None and selected is not None:
            if inherited is not None:
                inherited["filters"] = lower
            selected["filters"] = upper
    elif exclude or include_only:
        if inherited is not None:
            inherited.pop("filters", None)
    merge_codex_toml_tables(base, overlay or {})


def codex_profile_shell_filters(policy: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate each file's filters before an override can discard invalid fields."""
    if policy is None:
        policy = {}
    has_filters = "filters" in policy
    raw = policy.get("filters")
    for field in ("exclude", "include_only"):
        if field not in policy:
            continue
        if has_filters:
            raise CodexSOPError("cannot mix filters with legacy exclude or include_only")
        value = policy[field]
        if not isinstance(value, list):
            raise CodexSOPError(f"{field} must be an array of strings")
        for pattern in value:
            if not isinstance(pattern, str):
                raise CodexSOPError(f"{field} must be an array of strings")
    if not has_filters:
        return None
    if not isinstance(raw, dict):
        raise CodexSOPError("filters must be a table")
    normalized: dict[str, Any] = {}
    for pattern, action in raw.items():
        if action != "include" and action != "exclude":
            raise CodexSOPError(
                f"shell environment filter {go_quote(str(pattern))} must be include or exclude"
            )
        key = str(pattern).lower()
        if key in normalized:
            raise CodexSOPError(
                f"duplicate shell environment filter {go_quote(str(pattern))} ignoring case"
            )
        normalized[key] = action
    return normalized


def merge_codex_toml_tables(base: dict[str, Any], overlay: dict[str, Any]) -> None:
    for key, value in overlay.items():
        dst = base.get(key)
        if isinstance(dst, dict) and isinstance(value, dict):
            merge_codex_toml_tables(dst, value)
        else:
            base[key] = value


# The app-server's state database can retain the temporary home path used to
# start a thread. Resume the durable rollout when it exists in this workspace.
def codex_sop_rollout_path(workspace: str, home_path: str, session: str) -> str:
    if len(session) != 36 or not valid_codex_profile_name(session) or home_path == "":
        return ""
    try:
        base, rel, home_dir = _open_home(workspace, home_path)
    except (CodexSOPError, ValueError, OSError):
        return ""
    base_glob = os.path.join(home_dir, "sessions", "*", "*", "*")
    pattern = f"rollout-*-{session}.jsonl"
    import glob as glob_module

    matches = sorted(glob_module.glob(os.path.join(base_glob, pattern)))
    if len(matches) == 0:
        matches = sorted(glob_module.glob(os.path.join(base_glob, pattern + ".zst")))
    if len(matches) != 1:
        return ""
    match = matches[0]
    try:
        rel_from_base = os.path.relpath(match, base)
    except ValueError:
        return ""
    try:
        reject_workspace_symlinks(base, rel_from_base)
    except (ValueError, RuntimeError):
        return ""
    try:
        info = os.stat(match)
    except OSError:
        return ""
    if not stat.S_ISREG(info.st_mode):
        return ""
    _ = rel
    return os.path.join(home_path, rel_from_base)


__all__ = [
    "CODEX_SHELL_ENVIRONMENT_POLICY",
    "CodexSOPError",
    "codex_profile_shell_filters",
    "codex_sop_rollout_path",
    "lookup_env_slice",
    "marshal_codex_toml",
    "merge_codex_profile_toml",
    "merge_codex_toml_tables",
    "prepare_codex_sop_profile",
    "read_codex_profile_toml",
    "upsert_env_slice",
    "valid_codex_profile_name",
]