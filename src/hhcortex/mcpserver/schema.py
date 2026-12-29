"""MCP tool schema and validation derived from docs/api/openapi.yaml."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

from ..application import Operation

# Repo root is two levels above src/hhcortex/mcpserver/.
_REPO_ROOT = Path(__file__).resolve().parents[3]


@lru_cache(maxsize=1)
def openapi_bytes() -> bytes:
    """Read the public OpenAPI contract shipped with the repository."""
    path = _REPO_ROOT / "docs" / "api" / "openapi.yaml"
    try:
        return path.read_bytes()
    except OSError:
        return b""


@lru_cache(maxsize=1)
def contract() -> dict[str, Any]:
    raw = openapi_bytes()
    if not raw:
        return {}
    try:
        data = yaml.safe_load(raw.decode("utf-8"))
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def contract_object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def resolve_contract(value: Any, depth: int = 0) -> Any:
    if depth > 12:
        return {}
    if isinstance(value, dict):
        ref = value.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/"):
            target: Any = contract()
            for key in ref[2:].split("/"):
                target = contract_object(target).get(key)
            return resolve_contract(target, depth + 1)
        return {key: resolve_contract(item, depth) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_contract(item, depth) for item in value]
    return value


def path_parameter_names(path: str) -> list[str]:
    names: list[str] = []
    rest = path
    while True:
        start = rest.find("{")
        if start < 0:
            break
        end = rest.find("}", start + 1)
        if end < 0:
            break
        name = rest[start + 1 : end]
        if name:
            names.append(name)
        rest = rest[end + 1 :]
    return names


def normalize_contract_path(path: str) -> str:
    return "/".join("{}" if part.startswith("{") else part for part in path.split("/"))


def contract_operation(op: Operation) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Find the OpenAPI route and method objects for op."""
    paths = contract_object(contract().get("paths"))
    target = normalize_contract_path(op.path)
    for path, value in paths.items():
        if normalize_contract_path(str(path)) == target:
            route = contract_object(value)
            method = route.get(op.method.lower())
            return route, method if isinstance(method, dict) else None
    return None, None


def _resolved_parameters(route: dict[str, Any] | None, method: dict[str, Any] | None) -> list[Any]:
    route_params = contract_object(route).get("parameters")
    method_params = contract_object(method).get("parameters")
    combined: list[Any] = []
    if isinstance(route_params, list):
        combined.extend(route_params)
    if isinstance(method_params, list):
        combined.extend(method_params)
    return combined


def query_parameter_schema(
    route: dict[str, Any] | None, method: dict[str, Any] | None
) -> tuple[dict[str, Any], list[str]]:
    fields: dict[str, Any] = {}
    required: list[str] = []
    for raw in _resolved_parameters(route, method):
        param = contract_object(resolve_contract(raw, 0))
        if param.get("in") != "query":
            continue
        name = param.get("name")
        if not isinstance(name, str) or name == "":
            continue
        field: dict[str, Any] = {"type": "string"}
        description = param.get("description")
        if isinstance(description, str):
            field["description"] = description
        fields[name] = field
        if param.get("required") is True:
            required.append(name)
    return fields, required


@lru_cache(maxsize=1024)
def _schema_for(method: str, path: str) -> dict[str, Any]:
    op = Operation(name="", description="", method=method, path=path, read_only=False)
    return _build_input_schema(op)


def tool_input_schema(op: Operation) -> dict[str, Any]:
    """Use the HTTP contract for both public and session MCP tools."""
    return _schema_for(op.method, op.path)


def _build_input_schema(op: Operation) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "additionalProperties": False}
    properties: dict[str, Any] = {}
    required: list[str] = []
    names = path_parameter_names(op.path)
    if names:
        fields = {name: {"type": "string", "minLength": 1} for name in names}
        properties["path"] = {
            "type": "object",
            "properties": fields,
            "required": names,
            "additionalProperties": False,
        }
        required.append("path")
    properties["query"] = {"type": "object", "additionalProperties": {"type": "string"}}
    route, method = contract_operation(op)
    query_fields, query_required = query_parameter_schema(route, method)
    if query_fields:
        properties["query"]["properties"] = query_fields
        if query_required:
            properties["query"]["required"] = query_required
            required.append("query")
    if op.method in ("POST", "PUT"):
        body = contract_object(resolve_contract(contract_object(method).get("requestBody"), 0))
        content = contract_object(body.get("content"))
        json_body = contract_object(content.get("application/json"))
        definition = contract_object(json_body.get("schema"))
        if definition:
            properties["body"] = definition
        else:
            properties["body"] = {
                "description": "JSON request body; read openapi_get for the endpoint contract"
            }
        if body.get("required") is True:
            required.append("body")
    schema["properties"] = properties
    if required:
        schema["required"] = required
    return schema


# --- argument normalisation -------------------------------------------------

_INT_RE = re.compile(r"[+-]?[0-9]+")
_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1


class JSONNumber:
    """Preserves the literal text of a JSON number so 20.0 / 2e1 stay distinct."""

    __slots__ = ("literal",)

    def __init__(self, literal: str | int) -> None:
        self.literal = str(literal)

    def __repr__(self) -> str:
        return f"JSONNumber({self.literal!r})"

    def __str__(self) -> str:
        return self.literal


def _decimal_digits(text: str) -> bool:
    return all("0" <= ch <= "9" for ch in text)


def integer_number_string(literal: str) -> str:
    """Render an integral JSON number like 20.0 or 2e1 as a plain integer."""
    if _INT_RE.fullmatch(literal):
        try:
            if _INT64_MIN <= int(literal) <= _INT64_MAX:
                return literal
        except ValueError:
            pass
    sign, body = "", literal
    if body.startswith("-"):
        sign, body = "-", body[1:]
    mantissa, exponent = body, 0
    match = re.search(r"[eE]", body)
    if match:
        try:
            exponent = int(body[match.start() + 1 :])
        except ValueError:
            return literal
        if exponent > (1 << 20) or exponent < -(1 << 20):
            return literal
        mantissa = body[: match.start()]
    int_part, _, frac_part = mantissa.partition(".")
    if int_part == "" or not _decimal_digits(int_part) or not _decimal_digits(frac_part):
        return literal
    # The value is digits x 10^scale; trailing zeros only raise the scale.
    digits = int_part + frac_part
    scale = exponent - len(frac_part)
    trimmed = digits.rstrip("0")
    scale += len(digits) - len(trimmed)
    trimmed = trimmed.lstrip("0")
    if trimmed == "":
        return "0"
    if scale < 0 or len(trimmed) + scale > 19:
        return literal
    value = sign + trimmed + ("0" * scale)
    try:
        if not (_INT64_MIN <= int(value) <= _INT64_MAX):
            return literal
    except ValueError:
        return literal
    return value


def query_argument_string(value: Any) -> tuple[str, bool]:
    """Render a scalar or list of scalars as an HTTP query-string value."""
    if isinstance(value, str):
        return value, True
    if isinstance(value, bool):
        return ("true" if value else "false"), True
    if isinstance(value, JSONNumber):
        return integer_number_string(value.literal), True
    if isinstance(value, int):
        return str(value), True
    if isinstance(value, float):
        return repr(value), True
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            text, ok = query_argument_string(item)
            if not ok:
                return "", False
            parts.append(text)
        return ",".join(parts), True
    return "", False


def _copy_argument_object(value: Any) -> tuple[dict[str, Any], bool]:
    if value is None:
        return {}, True
    if not isinstance(value, dict):
        return {}, False
    return dict(value), True


def _argument_blank(value: Any) -> bool:
    if value is None:
        return True
    return isinstance(value, str) and value.strip() == ""


def normalize_tool_arguments(op: Operation, args: dict[str, Any]) -> dict[str, Any]:
    """Fold top-level path/query parameters into their wrappers.

    Tools without a request body treat every other top-level scalar as a
    query parameter; tools with a body move only documented query parameters,
    so misplaced body fields still fail validation.
    """
    out = dict(args)
    path, path_ok = _copy_argument_object(out.get("path"))
    query, query_ok = _copy_argument_object(out.get("query"))
    path_names = path_parameter_names(op.path)
    route, method = contract_operation(op)
    query_fields, _ = query_parameter_schema(route, method)
    has_body = op.method in ("POST", "PUT")
    for key, value in args.items():
        if key in ("path", "query", "body"):
            continue
        if path_ok and key in path_names:
            if _argument_blank(path.get(key)):
                path[key] = value
            out.pop(key, None)
            continue
        documented = key in query_fields
        if not query_ok or (has_body and not documented):
            continue
        rendered, ok = query_argument_string(value)
        if ok:
            if _argument_blank(query.get(key)):
                query[key] = rendered
            out.pop(key, None)
    for key, value in list(query.items()):
        rendered, ok = query_argument_string(value)
        if ok:
            query[key] = rendered
    if path_ok and path:
        out["path"] = path
    if query_ok and query:
        out["query"] = query
    return out


# --- validation -------------------------------------------------------------

_ALL_OF_ANY_OF_ONE_OF = ("allOf", "anyOf", "oneOf")


def validate_tool_input(op: Operation, input_args: dict[str, Any]) -> None:
    """Reject missing contract fields before a draft is accepted."""
    _validate_input_value(tool_input_schema(op), input_args, "arguments")


def _validate_input_value(schema: dict[str, Any], value: Any, path: str) -> None:
    if schema.get("type") is None and (
        schema.get("required") is not None or schema.get("properties") is not None
    ):
        schema = {**schema, "type": "object"}
    for kind in _ALL_OF_ANY_OF_ONE_OF:
        choices = schema.get(kind)
        if not isinstance(choices, list) or not choices:
            continue
        matches = 0
        for choice in choices:
            try:
                _validate_input_value(contract_object(choice), value, path)
            except ValueError as exc:
                if kind == "allOf":
                    raise
                _ = exc
            else:
                matches += 1
        if (kind != "allOf" and matches == 0) or (kind == "oneOf" and matches != 1):
            raise ValueError(f"{path} must satisfy one of the documented input shapes")
    schema_type = schema.get("type")
    if schema_type == "object":
        if not isinstance(value, dict):
            raise ValueError(f"{path} must be an object")
        required = schema.get("required")
        if isinstance(required, list):
            for name in required:
                if not isinstance(name, str):
                    continue
                if name not in value:
                    raise ValueError(f"{path}.{name} is required")
                item = value[name]
                if item is None or (isinstance(item, str) and item.strip() == ""):
                    raise ValueError(f"{path}.{name} is required")
        for name, definition in contract_object(schema.get("properties")).items():
            if name in value and value[name] is not None:
                _validate_input_value(contract_object(definition), value[name], f"{path}.{name}")
    elif schema_type == "array":
        if not isinstance(value, list):
            raise ValueError(f"{path} must be an array")
        items_schema = contract_object(schema.get("items"))
        for index, item in enumerate(value):
            _validate_input_value(items_schema, item, f"{path}[{index}]")
    elif schema_type == "string":
        if not isinstance(value, str):
            raise ValueError(f"{path} must be a string")
    elif schema_type in ("integer", "number"):
        if isinstance(value, JSONNumber):
            try:
                number = float(value.literal)
            except ValueError:
                raise ValueError(f"{path} must be numeric") from None
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            number = float(value)
        else:
            raise ValueError(f"{path} must be numeric")
        if schema_type == "integer" and number != int(number):
            raise ValueError(f"{path} must be an integer")
    elif schema_type == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"{path} must be a boolean")
    enum = schema.get("enum")
    if isinstance(enum, list):
        matched = False
        for allowed in enum:
            if json.dumps(allowed, sort_keys=True) == json.dumps(value, sort_keys=True):
                matched = True
                break
        if not matched:
            raise ValueError(f"{path} has an undocumented value")
    if schema.get("additionalProperties") is False:
        fields = value if isinstance(value, dict) else {}
        props = contract_object(schema.get("properties"))
        for key in fields:
            if key not in props:
                raise ValueError(
                    f"{path}.{key} is not a documented parameter; put HTTP payload fields in body"
                )


def build_path(path_template: str, *, path_params: dict[str, str] | None = None,
               query: dict[str, str] | None = None) -> str:
    """Substitute path parameters and append query values."""
    path = path_template
    params = path_params or {}
    for name in path_parameter_names(path_template):
        value = (params.get(name) or "").strip()
        if value == "":
            raise ValueError(f"path.{name} is required")
        path = path.replace("{" + name + "}", quote(value, safe=""))
    if query:
        keys: list[str] = []
        seen: set[str] = set()
        for key in query:
            if key not in seen:
                seen.add(key)
                keys.append(key)
        keys.sort()
        pairs = [f"{quote(str(key), safe='')}={quote(str(query[key]), safe='')}" for key in keys]
        path += "?" + "&".join(pairs)
    return path


_PLACEHOLDER_RE = re.compile(r"\{[^}/]+\}")


def normalize_path(path: str) -> str:
    """Path parameters erased, matching the API schema."""
    return _PLACEHOLDER_RE.sub("{}", path)