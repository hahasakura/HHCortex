"""Shared schedule version validation and rendering."""

from __future__ import annotations

import math
import re

from .models import ScheduleParameter, SharedScheduleVersion
from .user import DomainError

_scheduleParameterName = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,31}$")
_scheduleParameterToken = re.compile(r"\{\{\s*params\.([^{}]+?)\s*\}\}")
_INT_RE = re.compile(r"^[+-]?[0-9]+$")


def _byte_len(value: str) -> int:
    return len(value.encode("utf-8"))


def shared_schedule_version_has_asset(
    version: SharedScheduleVersion, asset_type: str, asset_id: str
) -> bool:
    return any(asset.type == asset_type and asset.id == asset_id for asset in version.assets)


def validate_shared_schedule_version(version: SharedScheduleVersion) -> None:
    if (
        (version.name or "").strip() == ""
        or _byte_len(version.name) > 255
        or (version.prompt or "").strip() == ""
    ):
        raise DomainError("共享名称和提示词必填，名称最多 255 字节")
    if (
        _byte_len(version.description) > 2000
        or _byte_len(version.change_note) > 1000
        or len(version.parameters) > 20
    ):
        raise DomainError("描述、版本说明或参数数量超出限制")
    known: set[str] = set()
    for param in version.parameters:
        if not _scheduleParameterName.match(param.name) or param.name in known:
            raise DomainError(f"参数名必须唯一，以字母开头，使用字母、数字或下划线：{param.name}")
        if param.label == "" or _byte_len(param.label) > 120:
            raise DomainError(f"请填写参数 {param.name} 的显示名称")
        normalize_schedule_parameter(param, param.default, False)
        known.add(param.name)
    for match in _scheduleParameterToken.finditer(version.prompt):
        referenced = match.group(1).strip()
        if referenced not in known:
            raise DomainError(f"提示词引用了未定义参数：{referenced}")


def _valid_integer(value: str) -> bool:
    if not _INT_RE.match(value):
        return False
    number = int(value, 10)
    return -(1 << 63) <= number <= (1 << 63) - 1


def _valid_number(value: str) -> bool:
    if "_" in value:
        return False
    try:
        number = float(value)
    except ValueError:
        return False
    return not math.isnan(number) and not math.isinf(number)


def normalize_schedule_parameter(
    param: ScheduleParameter, value: str, enforce_required: bool
) -> str:
    value = (value or "").strip()
    if _byte_len(value) > 2000:
        raise DomainError(f"参数 {param.name} 过长")
    if param.type not in ("string", "integer", "number", "boolean"):
        raise DomainError(f"参数 {param.name} 类型无效")
    if value == "":
        if enforce_required and param.required:
            raise DomainError(f"请填写参数：{param.label}")
        return ""
    valid = True
    if param.type == "integer":
        valid = _valid_integer(value)
    elif param.type == "number":
        valid = _valid_number(value)
    elif param.type == "boolean":
        valid = value in ("true", "false")
    if not valid:
        raise DomainError(f"参数 {param.label} 需要有效的 {param.type} 值")
    return value


def render_shared_schedule_version(
    version: SharedScheduleVersion, input_values: dict[str, str] | None
) -> tuple[str, dict[str, str]]:
    validate_shared_schedule_version(version)
    values: dict[str, str] = {}
    given = input_values or {}
    for param in version.parameters:
        if param.name in given:
            value = given[param.name]
        else:
            value = param.default
        values[param.name] = normalize_schedule_parameter(param, value, True)
    for key in given:
        if key not in values:
            raise DomainError(f"未知参数：{key}")

    def substitute(token: re.Match[str]) -> str:
        match = _scheduleParameterToken.search(token.group(0))
        assert match is not None
        return values[match.group(1).strip()]

    prompt = _scheduleParameterToken.sub(substitute, version.prompt)
    return prompt, values


def render(version: SharedScheduleVersion, input_values: dict[str, str] | None) -> tuple[str, dict[str, str]]:
    """Compatibility alias for ``SharedScheduleVersion.Render``."""
    return render_shared_schedule_version(version, input_values)