"""Assistant tool-result projection and budget helpers."""

from __future__ import annotations

import json
from typing import Any

ASSISTANT_TOOL_RESULT_BUDGET = 48 << 10
ASSISTANT_RESULT_FIELDS_PARAM = "fields"
ASSISTANT_RESULT_IDS_PARAM = "ids"


def _json_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _encode_json(v: Any) -> tuple[str, bool]:
    try:
        # Compact JSON encoding sorts map keys and emits no trailing newline.
        out = json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return "", False
    return out, True


def assistant_result_fields(raw: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for field in (raw or "").split(","):
        field = field.strip()
        if field and field not in seen:
            seen.add(field)
            out.append(field)
    return out


def decode_assistant_json(text: str) -> tuple[Any, bool]:
    try:
        decoder = json.JSONDecoder()
        stripped = (text or "").lstrip()
        value, end = decoder.raw_decode(stripped)
        if stripped[end:].strip() != "":
            return None, False
    except (ValueError, TypeError):
        return None, False
    if isinstance(value, (dict, list)):
        return value, True
    return None, False


def encode_assistant_json(v: Any) -> tuple[str, bool]:
    return _encode_json(v)


def _object_list(items: Any) -> bool:
    if not isinstance(items, list) or not items:
        return False
    return all(isinstance(item, dict) for item in items)


def _project_object(value: Any, keep: set[str]) -> Any:
    if not isinstance(value, dict):
        return value
    return {key: val for key, val in value.items() if key in keep}


def _project_value(value: Any, keep: set[str]) -> Any:
    if isinstance(value, list):
        return [_project_object(item, keep) for item in value]
    if isinstance(value, dict):
        for key in keep:
            if key in value:
                return _project_object(value, keep)
        out: dict[str, Any] = {}
        for key, val in value.items():
            if isinstance(val, list) and _object_list(val):
                out[key] = _project_value(val, keep)
            else:
                out[key] = val
        return out
    return value


def project_assistant_result(text: str, fields: list[str]) -> str:
    if not fields:
        return text
    value, ok = decode_assistant_json(text)
    if not ok:
        return text
    out, ok = encode_assistant_json(_project_value(value, set(fields)))
    if not ok:
        return text
    return out


def project_assistant_value(v: Any, keep: set[str]) -> Any:
    return _project_value(v, keep)


def project_assistant_object(v: Any, keep: set[str]) -> Any:
    return _project_object(v, keep)


def _keep_items(items: list[Any], keep: set[str]) -> list[Any]:
    out: list[Any] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ident = item.get("id")
        matched = False
        if isinstance(ident, str):
            matched = ident in keep
        elif isinstance(ident, bool):
            matched = False
        elif isinstance(ident, (int, float)):
            matched = str(ident) in keep
        if matched:
            out.append(item)
    return out


def filter_assistant_result_ids(text: str, ids: list[str]) -> str:
    if not ids:
        return text
    value, ok = decode_assistant_json(text)
    if not ok:
        return text
    keep = set(ids)
    if isinstance(value, list):
        filtered: Any = _keep_items(value, keep)
    elif isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, val in value.items():
            if isinstance(val, list) and _object_list(val):
                out[key] = _keep_items(val, keep)
            else:
                out[key] = val
        filtered = out
    else:
        return text
    encoded, ok = encode_assistant_json(filtered)
    if not ok:
        return text
    return encoded


def keep_assistant_items(list_value: list[Any], keep: set[str]) -> list[Any]:
    return _keep_items(list_value, keep)


def assistant_object_list(list_value: list[Any]) -> bool:
    return _object_list(list_value)


def wrap_fitted_assistant_result(original: int, v: Any, kept: int, total: int) -> tuple[str, bool]:
    notice = (
        f"结果原长 {original} 字节，超过单次返回上限 {ASSISTANT_TOOL_RESULT_BUDGET} 字节，"
        f"平台只返回了前 {kept} 条（共 {total} 条），每条内容完整。未列出的条目不代表不存在："
        "判断是否存在、检查引用或需要全部条目时，在 query 里传 fields（逗号分隔，如 fields=id,name,model）"
        "只取需要的字段后重新查询；需要某几条的完整定义时，在 query 里传 ids（逗号分隔的 id）只取这几条，"
        "有 *_get 工具的也可以按 id 读取。"
    )
    out, ok = encode_assistant_json({"notice": notice, "result": v})
    if not ok or _json_len(out) > ASSISTANT_TOOL_RESULT_BUDGET:
        return "", False
    return out, True


def keep_leading_assistant_items(original: int, v: Any) -> tuple[str, bool]:
    list_value: list[Any] | None = None
    rebuild: Any = None
    if isinstance(v, list):
        list_value = v
        rebuild = lambda items: items
    elif isinstance(v, dict):
        largest = ""
        for key, val in v.items():
            if isinstance(val, list) and (largest == "" or len(val) > len(list_value or [])):
                largest = key
                list_value = val
        if largest == "" or list_value is None:
            return "", False

        def _rebuild(items: list[Any], _source: dict[str, Any] = v, _key: str = largest) -> Any:
            out = dict(_source)
            out[_key] = items
            return out

        rebuild = _rebuild
    else:
        return "", False
    lo, hi, best = 0, len(list_value), ""
    while lo <= hi:
        mid = (lo + hi) // 2
        out, ok = wrap_fitted_assistant_result(original, rebuild(list_value[:mid]), mid, len(list_value))
        if ok:
            best, lo = out, mid + 1
        else:
            hi = mid - 1
    return best, best != ""


def fit_assistant_tool_result(tool: str, text: str) -> str:
    if _json_len(text) <= ASSISTANT_TOOL_RESULT_BUDGET or not (tool or "").endswith("_list"):
        return text
    value, ok = decode_assistant_json(text)
    if not ok:
        return text
    compact, ok = encode_assistant_json(value)
    if ok and _json_len(compact) <= ASSISTANT_TOOL_RESULT_BUDGET:
        return compact
    out, ok = keep_leading_assistant_items(len(text), value)
    if ok:
        return out
    return text


class AssistantToolResultMixin:
    """Tool result helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "ASSISTANT_RESULT_FIELDS_PARAM",
    "ASSISTANT_RESULT_IDS_PARAM",
    "ASSISTANT_TOOL_RESULT_BUDGET",
    "AssistantToolResultMixin",
    "assistant_object_list",
    "assistant_result_fields",
    "decode_assistant_json",
    "encode_assistant_json",
    "filter_assistant_result_ids",
    "fit_assistant_tool_result",
    "keep_assistant_items",
    "keep_leading_assistant_items",
    "project_assistant_object",
    "project_assistant_result",
    "project_assistant_value",
    "register_routes",
    "wrap_fitted_assistant_result",
]