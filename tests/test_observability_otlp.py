"""Observability OTLP ingestion and protobuf walker tests."""

from __future__ import annotations

from hhcortex.observability import (
    OTLPKV,
    AdapterOTEL,
    OTLPAnyValue,
    OTLPSpan,
    any_string,
    for_each_proto_field,
    kv_map,
    parse_otlp_traces,
    span_event,
    unix_nano,
)
from hhcortex.observability.otlp import parse_span


def _uvarint(value: int) -> bytes:
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def proto_varint(field: int, value: int) -> bytes:
    return bytes([(field << 3) & 0xFF]) + _uvarint(value)


def proto_bytes(field: int, value: bytes) -> bytes:
    return _uvarint(field << 3 | 2) + _uvarint(len(value)) + value


def proto_fixed64(field: int, value: int) -> bytes:
    return _uvarint(field << 3 | 1) + value.to_bytes(8, "little")


def test_otlp_protobuf_and_malformed_fields():
    any_val = proto_bytes(1, b"run-pb")
    kv = proto_bytes(1, b"agentflow.run_id") + proto_bytes(2, any_val)
    resource = proto_bytes(1, kv)
    status = proto_bytes(2, b"bad") + proto_varint(3, 2)
    span = proto_bytes(1, bytes([1, 2]))
    span += proto_bytes(2, bytes([3, 4]))
    span += proto_bytes(3, bytes([5]))
    span += proto_bytes(5, b"operation")
    span += proto_fixed64(7, 1_000_000_000)
    span += proto_fixed64(8, 2_000_000_000)
    span += proto_bytes(9, proto_bytes(1, b"empty-value"))
    span += proto_bytes(15, status)
    scope = proto_bytes(2, span)
    rs = proto_bytes(1, resource) + proto_bytes(2, scope)
    body = proto_bytes(1, rs)
    events = parse_otlp_traces(body)
    assert len(events) == 1
    assert events[0].run_id == "run-pb"
    assert events[0].level == "error"
    for malformed in (
        bytes([0x80]),
        bytes([0x09, 1]),
        bytes([0x12, 5, 1]),
        bytes([0x1B]),
        bytes([0x2D, 1]),
    ):
        assert parse_otlp_traces(malformed) == []
    assert any_string(b"plain") == "plain"


def test_otlp_values_and_span_kinds():
    values = kv_map(
        [
            OTLPKV(key="bool", value=OTLPAnyValue(bool_value=True)),
            OTLPKV(key="double", value=OTLPAnyValue(double_value=2.5)),
            OTLPKV(key="int", value=OTLPAnyValue(int_value=3)),
            OTLPKV(),
        ]
    )
    assert values["bool"] == "true"
    assert values["double"] == "2.5"
    assert values["int"] == "3"
    cases = [
        ("1", False),
        (2.0, False),
        (3, False),
        ("bad", True),
        (None, True),
    ]
    for value, zero in cases:
        assert (unix_nano(value) is None) == zero
    for span_type in ("tool", "llm", "agent", ""):
        event = span_event(
            OTLPSpan(
                name="",
                start_time_unix_nano=1,
                end_time_unix_nano=2,
            ),
            {"span.type": span_type},
        )
        assert event.name != ""
        assert event.message != ""


def test_parse_otlp_traces_json():
    body = (
        b'{\n'
        b'  "resourceSpans":[{\n'
        b'    "resource":{"attributes":[\n'
        b'      {"key":"agentflow.run_id","value":{"stringValue":"run-9"}},\n'
        b'      {"key":"agentflow.node_id","value":{"stringValue":"fix"}}\n'
        b'    ]},\n'
        b'    "scopeSpans":[{\n'
        b'      "spans":[{\n'
        b'        "traceId":"aaa",\n'
        b'        "spanId":"bbb",\n'
        b'        "name":"Bash git status",\n'
        b'        "attributes":[\n'
        b'          {"key":"span.type","value":{"stringValue":"tool"}},\n'
        b'          {"key":"tool.name","value":{"stringValue":"Bash"}},\n'
        b'          {"key":"command","value":{"stringValue":"git status"}}\n'
        b'        ],\n'
        b'        "status":{"code":1}\n'
        b'      }]\n'
        b'    }]\n'
        b'  }]\n'
        b'}'
    )
    events = parse_otlp_traces(body)
    assert len(events) == 1
    event = events[0]
    assert event.run_id == "run-9"
    assert event.node_id == "fix"
    assert event.source.adapter == AdapterOTEL
    assert event.category == "tool"
    assert "Bash" in event.message


def test_for_each_proto_field_visits_fields_in_order():
    msg = proto_bytes(1, b"a")
    msg += proto_varint(3, 7)
    msg += proto_fixed64(7, 1)
    msg += proto_bytes(9, b"bc")
    got: list[tuple[int, int, bytes]] = []

    def visit(num: int, wire: int, value: bytes) -> None:
        got.append((num, wire, value))

    for_each_proto_field(msg, visit)
    assert got == [
        (1, 2, b"a"),
        (3, 0, b"\x07"),
        (7, 1, (1).to_bytes(8, "little")),
        (9, 2, b"bc"),
    ]


def test_for_each_proto_field_stops_at_malformed_field_keeping_prefix():
    msg = proto_bytes(1, b"ok") + bytes([0x12, 5, 1])
    got: list[tuple[int, int, bytes]] = []

    def visit(num: int, wire: int, value: bytes) -> None:
        got.append((num, wire, value))

    for_each_proto_field(msg, visit)
    assert got == [(1, 2, b"ok")]
    calls = 0

    def count(num: int, wire: int, value: bytes) -> None:
        nonlocal calls
        calls += 1

    for empty in (b"", b""):
        for_each_proto_field(empty, count)
    assert calls == 0


def test_parse_span_keeps_fields_before_truncation():
    span = proto_bytes(5, b"op")
    span += proto_bytes(
        9,
        proto_bytes(1, b"k") + proto_bytes(2, proto_bytes(1, b"v")),
    )
    span += bytes([0x7A, 9])
    got = parse_span(span)
    assert got.name == "op"
    assert len(got.attributes) == 1
    assert got.attributes[0].key == "k"
    assert got.attributes[0].value.string_value == "v"
    assert got.status.code == 0