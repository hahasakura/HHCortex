"""OTLP trace ingestion (JSON and protobuf) into telemetry events."""

from __future__ import annotations

import datetime as dt
import json
import math
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from hhcortex.domain import models

from .hooks import AdapterOTEL, clip

_EPOCH = dt.datetime(1970, 1, 1)


@dataclass
class OTLPAnyValue:
    string_value: str = ""
    int_value: Any = None
    double_value: float = 0.0
    bool_value: bool = False


@dataclass
class OTLPKV:
    key: str = ""
    value: OTLPAnyValue = field(default_factory=OTLPAnyValue)


@dataclass
class OTLPResource:
    attributes: list[OTLPKV] = field(default_factory=list)


@dataclass
class OTLPStatus:
    code: int = 0
    message: str = ""


@dataclass
class OTLPSpan:
    trace_id: str = ""
    span_id: str = ""
    parent_span_id: str = ""
    name: str = ""
    kind: int = 0
    start_time_unix_nano: Any = None
    end_time_unix_nano: Any = None
    attributes: list[OTLPKV] = field(default_factory=list)
    status: OTLPStatus = field(default_factory=OTLPStatus)


@dataclass
class OTLPScopeSpan:
    spans: list[OTLPSpan] = field(default_factory=list)


@dataclass
class OTLPResourceSpans:
    resource: OTLPResource = field(default_factory=OTLPResource)
    scope_spans: list[OTLPScopeSpan] = field(default_factory=list)


@dataclass
class OTLPExport:
    resource_spans: list[OTLPResourceSpans] = field(default_factory=list)


otlpExport = OTLPExport
otlpResourceSpans = OTLPResourceSpans
otlpResource = OTLPResource
otlpScopeSpan = OTLPScopeSpan
otlpSpan = OTLPSpan
otlpKV = OTLPKV
otlpAnyVal = OTLPAnyValue

# --- JSON decoding ---------------------------------------------------------


def _field(obj: dict[str, Any], name: str) -> Any:
    if name in obj:
        return obj[name]
    folded = name.lower()
    for key, value in obj.items():
        if isinstance(key, str) and key.lower() == folded:
            return value
    return None


def _as_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    raise ValueError("expected JSON object")


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    raise ValueError("expected JSON array")


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raise ValueError("expected JSON string")


def _as_int(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("expected JSON integer")
    return value


def _as_float(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("expected JSON number")
    return float(value)


def _as_bool(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    raise ValueError("expected JSON boolean")


def _decode_any_value(value: Any) -> OTLPAnyValue:
    obj = _as_dict(value)
    return OTLPAnyValue(
        string_value=_as_str(_field(obj, "stringValue")),
        int_value=_field(obj, "intValue"),
        double_value=_as_float(_field(obj, "doubleValue")),
        bool_value=_as_bool(_field(obj, "boolValue")),
    )


def _decode_kv(value: Any) -> OTLPKV:
    obj = _as_dict(value)
    return OTLPKV(
        key=_as_str(_field(obj, "key")),
        value=_decode_any_value(_field(obj, "value")),
    )


def _decode_kv_list(value: Any) -> list[OTLPKV]:
    return [_decode_kv(item) for item in _as_list(value)]


def _decode_status(value: Any) -> OTLPStatus:
    obj = _as_dict(value)
    return OTLPStatus(
        code=_as_int(_field(obj, "code")),
        message=_as_str(_field(obj, "message")),
    )


def _decode_span(value: Any) -> OTLPSpan:
    obj = _as_dict(value)
    return OTLPSpan(
        trace_id=_as_str(_field(obj, "traceId")),
        span_id=_as_str(_field(obj, "spanId")),
        parent_span_id=_as_str(_field(obj, "parentSpanId")),
        name=_as_str(_field(obj, "name")),
        kind=_as_int(_field(obj, "kind")),
        start_time_unix_nano=_field(obj, "startTimeUnixNano"),
        end_time_unix_nano=_field(obj, "endTimeUnixNano"),
        attributes=_decode_kv_list(_field(obj, "attributes")),
        status=_decode_status(_field(obj, "status")),
    )


def _decode_scope_span(value: Any) -> OTLPScopeSpan:
    obj = _as_dict(value)
    return OTLPScopeSpan(
        spans=[_decode_span(item) for item in _as_list(_field(obj, "spans"))]
    )


def _decode_resource_spans(value: Any) -> OTLPResourceSpans:
    obj = _as_dict(value)
    resource_obj = _as_dict(_field(obj, "resource"))
    return OTLPResourceSpans(
        resource=OTLPResource(
            attributes=_decode_kv_list(_field(resource_obj, "attributes"))
        ),
        scope_spans=[
            _decode_scope_span(item)
            for item in _as_list(_field(obj, "scopeSpans"))
        ],
    )


def _decode_export_json(value: Any) -> OTLPExport:
    obj = _as_dict(value)
    spans_raw = _field(obj, "resourceSpans")
    if spans_raw is None:
        return OTLPExport()
    if not isinstance(spans_raw, list):
        raise TypeError("resourceSpans must be an array")
    return OTLPExport(
        resource_spans=[_decode_resource_spans(item) for item in spans_raw]
    )


# --- shared helpers --------------------------------------------------------


def _format_float(value: float) -> str:
    if value == 0:
        return "0"
    try:
        text = format(Decimal(str(value)), "f")
    except (InvalidOperation, ValueError):
        return repr(value)
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _go_sprint_any(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value == int(value):
            return str(int(value))
        return repr(value)
    return str(value)


def kv_map(kvs: list[OTLPKV] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for kv in kvs or []:
        if kv.key == "":
            continue
        if kv.value.string_value != "":
            out[kv.key] = kv.value.string_value
            continue
        if kv.value.bool_value:
            out[kv.key] = "true"
            continue
        if kv.value.double_value != 0:
            out[kv.key] = _format_float(kv.value.double_value)
            continue
        if kv.value.int_value is not None:
            out[kv.key] = _go_sprint_any(kv.value.int_value)
    return out


def _unix_nano_ns(value: Any) -> int:
    """Parse an OTLP Unix-nanosecond value.

    Returns 0 when the input is absent, invalid or non-positive.
    """
    if isinstance(value, str):
        if value == "":
            return 0
        sign = 1
        digits = value
        if digits[0] in "+-":
            if digits[0] == "-":
                sign = -1
            digits = digits[1:]
        if not digits or not digits.isdigit():
            return 0
        try:
            number = sign * int(digits)
        except ValueError:
            return 0
        # Parsed integer values outside int64 are rejected.
        if number < -(1 << 63) or number > (1 << 63) - 1:
            return 0
        return max(0, number)
    if isinstance(value, bool):
        return 0
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return 0
        if (1 << 63) <= value or value < -(1 << 63):
            return 0
        number = int(value)
        return max(0, number)
    if isinstance(value, int):
        if value < -(1 << 63) or value > (1 << 63) - 1:
            return 0
        return max(0, value)
    return 0


def _unix_nano_from_int(n: int) -> dt.datetime | None:
    if n <= 0:
        return None
    seconds, nanos = divmod(n, 1_000_000_000)
    try:
        return _EPOCH + dt.timedelta(seconds=seconds, microseconds=nanos // 1000)
    except (OverflowError, ValueError):
        return None


def unix_nano(value: Any) -> dt.datetime | None:
    return _unix_nano_from_int(_unix_nano_ns(value))


def first_non_empty(*values: str) -> str:
    for value in values:
        if value is not None and value.strip() != "":
            return value.strip()
    return ""


def _elapsed_ms(start: dt.datetime, end: dt.datetime) -> int:
    delta = end - start
    return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000


def otlp_provider(attrs: dict[str, str]) -> str:
    provider = first_non_empty(
        attrs.get("agentflow.executor_kind", ""),
        attrs.get("gen_ai.provider.name", ""),
        attrs.get("gen_ai.system", ""),
    )
    if provider != "":
        return provider
    service = attrs.get("service.name", "")
    if service.startswith("agentflow-"):
        return service[len("agentflow-") :]
    if attrs.get("codebuddy.span_type", "") != "":
        return "codebuddy"
    return ""


def span_event(span: OTLPSpan, attrs: dict[str, str]) -> models.TelemetryEvent:
    span_type = first_non_empty(
        attrs.get("span.type", ""),
        attrs.get("gen_ai.span.kind", ""),
        attrs.get("codebuddy.span_type", ""),
    )
    name = (span.name or "").strip()
    if name == "":
        name = "span"
    category, event_name, phase = "lifecycle", name, "finish"
    msg = name
    lowered = span_type.lower()
    if lowered in ("tool", "mcp_call"):
        category, event_name, phase = "tool", "tool.call", "finish"
        tool = first_non_empty(
            attrs.get("tool.name", ""),
            attrs.get("gen_ai.mcp.tool_name", ""),
            name,
        )
        detail = first_non_empty(
            attrs.get("command", ""),
            attrs.get("file.path", ""),
            attrs.get("tool_input", ""),
            attrs.get("tool.parameters", ""),
        )
        if detail != "":
            msg = clip(tool + " " + " ".join(detail.split()), 180)
        else:
            msg = tool
    elif lowered in ("model_stream", "model_request", "llm"):
        category, event_name, phase = "model", "model.request", "finish"
        msg = first_non_empty(
            attrs.get("gen_ai.model_name", ""),
            attrs.get("model", ""),
            name,
        )
    elif lowered in ("interaction", "subagent", "agent"):
        category, event_name = "lifecycle", "agent.span"
    if span.status.code == 2:
        phase = "finish"
        if span.status.message != "":
            msg = clip(name + " 失败: " + span.status.message, 180)
    start_ns = _unix_nano_ns(span.start_time_unix_nano)
    end_ns = _unix_nano_ns(span.end_time_unix_nano)
    start = _unix_nano_from_int(start_ns)
    end = _unix_nano_from_int(end_ns)
    if start is not None and end_ns > start_ns:
        attrs["durationMs"] = str((end_ns - start_ns) // 1_000_000)
    attr_any: dict[str, Any] = dict(attrs)
    if span.trace_id != "":
        attr_any["otel.traceId"] = span.trace_id
    if span.span_id != "":
        attr_any["otel.spanId"] = span.span_id
    level = "error" if span.status.code == 2 else "info"
    provider = otlp_provider(attrs)
    return models.TelemetryEvent(
        category=category,
        name=event_name,
        phase=phase,
        level=level,
        message=msg,
        timestamp=end,
        parent_id=span.parent_span_id,
        provider=provider,
        source=models.TelemetrySource(
            layer="executor",
            adapter=AdapterOTEL,
            provider=provider,
            protocol="otlp",
        ),
        attributes=attr_any,
    )


def events_from_export(export: OTLPExport) -> list[models.TelemetryEvent]:
    out: list[models.TelemetryEvent] = []
    for resource_spans in export.resource_spans or []:
        resource_attrs = kv_map(resource_spans.resource.attributes)
        run_id = first_non_empty(
            resource_attrs.get("agentflow.run_id", ""),
            resource_attrs.get("agentflow.runId", ""),
        )
        node_id = first_non_empty(
            resource_attrs.get("agentflow.node_id", ""),
            resource_attrs.get("agentflow.nodeId", ""),
        )
        for scope_spans in resource_spans.scope_spans or []:
            for span in scope_spans.spans or []:
                attrs = kv_map(span.attributes)
                for key, value in resource_attrs.items():
                    if key not in attrs:
                        attrs[key] = value
                event = span_event(span, attrs)
                if run_id != "":
                    event.run_id = run_id
                    event.context.run_id = run_id
                if node_id != "":
                    event.node_id = node_id
                    event.context.node_id = node_id
                out.append(event)
    return out


# --- protobuf decoding -----------------------------------------------------


def _uvarint(b: bytes) -> tuple[int, int]:
    value = 0
    shift = 0
    for index, byte in enumerate(b):
        if index == 10:
            return 0, -(index + 1)
        if byte < 0x80:
            if index == 9 and byte > 1:
                return 0, -(index + 1)
            return value | (byte << shift), index + 1
        value |= (byte & 0x7F) << shift
        shift += 7
    return 0, 0


def read_proto_field(
    b: bytes,
) -> tuple[int, int, bytes | None, bytes | None, bool]:
    if len(b) == 0:
        return 0, 0, None, None, False
    tag, n = _uvarint(b)
    if n <= 0:
        return 0, 0, None, None, False
    num = tag >> 3
    wire = tag & 7
    b = b[n:]
    if wire == 0:
        _, n2 = _uvarint(b)
        if n2 <= 0:
            return 0, 0, None, None, False
        return num, wire, b[:n2], b[n2:], True
    if wire == 1:
        if len(b) < 8:
            return 0, 0, None, None, False
        return num, wire, b[:8], b[8:], True
    if wire == 2:
        length, n2 = _uvarint(b)
        if n2 <= 0 or length > len(b) - n2:
            return 0, 0, None, None, False
        value = b[n2 : n2 + length]
        return num, wire, value, b[n2 + length :], True
    if wire == 5:
        if len(b) < 4:
            return 0, 0, None, None, False
        return num, wire, b[:4], b[4:], True
    return 0, 0, None, None, False


def for_each_proto_field(msg: bytes, fn: Any) -> None:
    rest = msg
    while len(rest) > 0:
        num, wire, value, nxt, ok = read_proto_field(rest)
        if not ok:
            return
        rest = nxt or b""
        fn(num, wire, value or b"")


def _decode_text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def walk_resource_spans(body: bytes) -> list[OTLPResourceSpans]:
    out: list[OTLPResourceSpans] = []

    def visit(num: int, wire: int, value: bytes) -> None:
        if num == 1 and wire == 2:
            out.append(parse_resource_spans(value))

    for_each_proto_field(body, visit)
    return out


def parse_resource_spans(msg: bytes) -> OTLPResourceSpans:
    result = OTLPResourceSpans()

    def visit(num: int, wire: int, value: bytes) -> None:
        if num == 1 and wire == 2:
            result.resource.attributes = parse_attributes(value, 1)
        elif num == 2 and wire == 2:
            result.scope_spans.append(parse_scope_spans(value))

    for_each_proto_field(msg, visit)
    return result


def parse_scope_spans(msg: bytes) -> OTLPScopeSpan:
    result = OTLPScopeSpan()

    def visit(num: int, wire: int, value: bytes) -> None:
        if num == 2 and wire == 2:
            result.spans.append(parse_span(value))

    for_each_proto_field(msg, visit)
    return result


def parse_span(msg: bytes) -> OTLPSpan:
    result = OTLPSpan()

    def visit(num: int, wire: int, value: bytes) -> None:
        if num == 1 and wire == 2:
            result.trace_id = value.hex()
        elif num == 2 and wire == 2:
            result.span_id = value.hex()
        elif num == 3 and wire == 2:
            result.parent_span_id = value.hex()
        elif num == 5 and wire == 2:
            result.name = _decode_text(value)
        elif num == 7 and wire == 1 and len(value) == 8:
            result.start_time_unix_nano = str(int.from_bytes(value, "little"))
        elif num == 8 and wire == 1 and len(value) == 8:
            result.end_time_unix_nano = str(int.from_bytes(value, "little"))
        elif num == 9 and wire == 2:
            result.attributes.extend(parse_kv(value))
        elif num == 15 and wire == 2:
            result.status = parse_status(value)

    for_each_proto_field(msg, visit)
    return result


def parse_status(msg: bytes) -> OTLPStatus:
    result = OTLPStatus()

    def visit(num: int, wire: int, value: bytes) -> None:
        if num == 2 and wire == 2:
            result.message = _decode_text(value)
        if num == 3 and wire == 0:
            number, _ = _uvarint(value)
            result.code = int(number)

    for_each_proto_field(msg, visit)
    return result


def parse_attributes(msg: bytes, field_num: int) -> list[OTLPKV]:
    out: list[OTLPKV] = []

    def visit(num: int, wire: int, value: bytes) -> None:
        if num == field_num and wire == 2:
            out.extend(parse_kv(value))

    for_each_proto_field(msg, visit)
    return out


def parse_kv(msg: bytes) -> list[OTLPKV]:
    kv = OTLPKV()

    def visit(num: int, wire: int, value: bytes) -> None:
        if num == 1 and wire == 2:
            kv.key = _decode_text(value)
        if num == 2 and wire == 2:
            kv.value.string_value = any_string(value)

    for_each_proto_field(msg, visit)
    if kv.key == "":
        return []
    return [kv]


def any_string(msg: bytes) -> str:
    rest = msg
    while len(rest) > 0:
        num, wire, value, nxt, ok = read_proto_field(rest)
        if not ok:
            return _decode_text(msg)
        rest = nxt or b""
        if num == 1 and wire == 2:
            return _decode_text(value or b"")
    return ""


def decode_otlp_protobuf(body: bytes) -> tuple[OTLPExport, bool]:
    spans = walk_resource_spans(body)
    if len(spans) == 0:
        return OTLPExport(), False
    return OTLPExport(resource_spans=spans), True


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant {value}")


def parse_otlp_traces(body: bytes | bytearray | str) -> list[models.TelemetryEvent]:
    if isinstance(body, str):
        raw = body.encode("utf-8")
    else:
        raw = bytes(body or b"")
    if len(raw) == 0:
        return []
    try:
        parsed_json = json.loads(
            raw.decode("utf-8", errors="replace"),
            parse_constant=_reject_json_constant,
        )
        export = _decode_export_json(parsed_json)
        if len(export.resource_spans) > 0:
            return events_from_export(export)
    except (ValueError, TypeError, UnicodeDecodeError):
        pass
    decoded, ok = decode_otlp_protobuf(raw)
    if ok:
        return events_from_export(decoded)
    return []


ParseOTLPTraces = parse_otlp_traces
parseOTLPTraces = parse_otlp_traces
eventsFromExport = events_from_export
spanEvent = span_event
otlpProvider = otlp_provider
kvMap = kv_map
unixNano = unix_nano
firstNonEmpty = first_non_empty
decodeOTLPProtobuf = decode_otlp_protobuf
forEachProtoField = for_each_proto_field
walkResourceSpans = walk_resource_spans
parseResourceSpans = parse_resource_spans
parseScopeSpans = parse_scope_spans
parseSpan = parse_span
parseStatus = parse_status
parseAttributes = parse_attributes
parseKV = parse_kv
anyString = any_string
readProtoField = read_proto_field