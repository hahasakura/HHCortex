"""Tool-call summarization and token usage parsing."""

from __future__ import annotations

import json
from typing import Any

from hhcortex.domain.models import TokenUsage


def _string_value(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _int64_value(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value, 10)
        except ValueError:
            return 0
    return 0


def _float64_value(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0


def _json_marshal(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def clip_on_rune_boundary(s: str, n: int) -> str:
    """Cut s to at most n UTF-8 bytes without splitting a code point."""
    data = s.encode("utf-8", errors="surrogatepass")
    if len(data) <= n:
        return s
    end = n
    steps = 0
    while steps < 3 and end > 0 and (data[end] & 0xC0) == 0x80:
        end -= 1
        steps += 1
    if (data[end] & 0xC0) == 0x80:
        end = n
    return data[:end].decode("utf-8", errors="replace")


def first_non_empty(*values: str) -> str:
    for value in values:
        stripped = value.strip()
        if stripped != "":
            return stripped
    return ""


def safe_native_attributes(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("type", "status", "subtype", "duration_ms", "num_turns", "exit_code", "finish_reason"):
        if key in raw:
            out[key] = raw[key]
    return out


def parse_token_usage(value: Any) -> TokenUsage:
    return token_usage(value)


def token_usage(value: Any) -> TokenUsage:
    v = value if isinstance(value, dict) else {}

    def first(*keys: str) -> int:
        for key in keys:
            n = _int64_value(v.get(key))
            if n != 0:
                return n
        return 0

    usage = TokenUsage(
        input_tokens=first("input_tokens", "prompt_tokens", "inputTokens"),
        output_tokens=first("output_tokens", "completion_tokens", "outputTokens"),
        cache_read_tokens=first("cache_read_input_tokens", "cached_input_tokens", "cache_read_tokens"),
        cache_write_tokens=first("cache_creation_input_tokens", "cache_write_tokens"),
        reasoning_tokens=first("reasoning_tokens"),
        context_window=first("context_window", "contextWindow"),
    )
    if "total_cost_usd" in v:
        usage.cost_usd = _float64_value(v.get("total_cost_usd"))
        usage.cost_status = "reported"
    usage.total_tokens = first("total_tokens", "totalTokens")
    if usage.total_tokens == 0:
        usage.total_tokens = usage.input_tokens + usage.output_tokens
    return usage


def tool_input_ready(input_value: Any) -> bool:
    if isinstance(input_value, dict):
        return len(input_value) > 0
    if isinstance(input_value, str):
        return input_value.strip() != ""
    return input_value is not None


def clip_tool_msg(s: str) -> str:
    s = " ".join(s.split())
    n = 180
    if len(s.encode("utf-8", errors="surrogatepass")) <= n:
        return s
    return clip_on_rune_boundary(s, n) + "…"


def tool_result_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            s = tool_result_text(item)
            if s != "":
                parts.append(s)
        return "\n".join(parts)
    if isinstance(value, dict):
        return first_non_empty(
            _string_value(value.get("text")),
            _string_value(value.get("content")),
            _string_value(value.get("stdout")),
            _string_value(value.get("output")),
        )
    try:
        return _json_marshal(value).strip()
    except (TypeError, ValueError):
        return ""


def first_log_line(s: str) -> str:
    s = s.strip().replace("\r\n", "\n")
    if s == "":
        return ""
    line, _, _ = s.partition("\n")
    return line.strip()


def looks_like_source(s: str) -> bool:
    if s.count("\n") > 2:
        return True
    return any(
        token in s
        for token in ("t.Fatalf", "func ", "package ", " := ", "import (")
    )


def summarize_tool_result(name: str, failed: bool, content: Any) -> str:
    label = name.strip()
    if label == "":
        label = "工具"
    text = tool_result_text(content).strip()
    line = first_log_line(text)
    if failed:
        if line == "":
            return label + " 失败"
        return clip_tool_msg(label + " 失败: " + line)
    lower = label.lower()
    dump = any(part in lower for part in ("read", "write", "edit", "grep", "glob", "notebook"))
    if dump or looks_like_source(text) or line == "":
        return label + " 完成"
    if "bash" in lower or "shell" in lower or "\n" not in text:
        return clip_tool_msg(label + " 完成: " + line)
    return label + " 完成"


def slim_tool_input(input_value: Any) -> dict[str, Any] | None:
    fields: dict[str, str] = {}
    if isinstance(input_value, dict):
        for key in (
            "command",
            "cmd",
            "path",
            "file_path",
            "filePath",
            "pattern",
            "glob",
            "query",
            "url",
            "target",
            "skill",
            "skill_name",
            "name",
        ):
            s = _string_value(input_value.get(key)).strip()
            if s != "":
                fields[key] = clip_tool_msg(s)
    if len(fields) == 0:
        s = clip_tool_msg(tool_result_text(input_value))
        if s != "":
            return {"input": s}
        return None
    return {"input": fields}


def summarize_tool_call(name: str, input_value: Any) -> str:
    name = name.strip()
    if name == "":
        name = "tool"
    fields: dict[str, str] = {}
    if isinstance(input_value, dict):
        for key in (
            "command",
            "cmd",
            "path",
            "file_path",
            "filePath",
            "pattern",
            "glob",
            "query",
            "url",
            "target",
            "skill",
            "skill_name",
            "name",
        ):
            s = _string_value(input_value.get(key)).strip()
            if s != "":
                fields[key] = s
    elif isinstance(input_value, str) and input_value.strip() != "":
        return clip_tool_msg(name + " " + " ".join(input_value.split()))
    lower = name.lower()
    if "bash" in lower or "shell" in lower:
        detail = first_non_empty(fields.get("command", ""), fields.get("cmd", ""))
    elif "write" in lower or "edit" in lower or "read" in lower:
        detail = first_non_empty(
            fields.get("path", ""), fields.get("file_path", ""), fields.get("filePath", "")
        )
    elif "grep" in lower or "glob" in lower:
        detail = first_non_empty(
            fields.get("pattern", ""), fields.get("glob", ""), fields.get("path", "")
        )
    elif "skill" in lower:
        detail = first_non_empty(
            fields.get("skill", ""), fields.get("skill_name", ""), fields.get("name", "")
        )
    else:
        detail = first_non_empty(
            fields.get("command", ""),
            fields.get("cmd", ""),
            fields.get("path", ""),
            fields.get("file_path", ""),
            fields.get("filePath", ""),
            fields.get("query", ""),
            fields.get("url", ""),
            fields.get("pattern", ""),
            fields.get("glob", ""),
            fields.get("skill", ""),
            fields.get("name", ""),
        )
    if detail == "":
        return name
    return clip_tool_msg(name + " " + " ".join(detail.split()))


__all__ = [
    "clip_on_rune_boundary",
    "clip_tool_msg",
    "first_log_line",
    "first_non_empty",
    "looks_like_source",
    "parse_token_usage",
    "safe_native_attributes",
    "slim_tool_input",
    "summarize_tool_call",
    "summarize_tool_result",
    "token_usage",
    "tool_input_ready",
    "tool_result_text",
]