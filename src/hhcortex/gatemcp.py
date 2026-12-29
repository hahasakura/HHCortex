"""Minimal JSON-RPC MCP server for gate nodes."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from typing import Any, BinaryIO, TextIO

VERSION = "1.0.0"

MAX_TEXT_LEN = 4000
MAX_TITLE_LEN = 500
MAX_SEVERITY_LEN = 64
MAX_FINDINGS = 50
MAX_ROUTE_LABELS = 50
MAX_ROUTE_LABEL_LEN = 128

_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["decision", "reason"],
    "properties": {
        "decision": {"type": "string", "enum": ["pass", "rework", "fail", "human"]},
        "reason": {"type": "string", "minLength": 1, "maxLength": MAX_TEXT_LEN},
        "actionRequired": {"type": "string", "maxLength": MAX_TEXT_LEN},
        "summary": {"type": "string", "maxLength": MAX_TEXT_LEN},
        "route": {
            "oneOf": [
                {"type": "string", "minLength": 1, "maxLength": MAX_ROUTE_LABEL_LEN},
                {
                    "type": "array",
                    "maxItems": MAX_ROUTE_LABELS,
                    "items": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MAX_ROUTE_LABEL_LEN,
                    },
                },
            ]
        },
        "findings": {
            "type": "array",
            "maxItems": MAX_FINDINGS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title"],
                "properties": {
                    "severity": {"type": "string", "maxLength": MAX_SEVERITY_LEN},
                    "title": {"type": "string", "minLength": 1, "maxLength": MAX_TITLE_LEN},
                    "evidence": {"type": "string", "maxLength": MAX_TEXT_LEN},
                },
            },
        },
    },
}

_TOOL_DESCRIPTION = (
    "Submit exactly one terminal node decision. reason explains why. route may accompany pass or human; "
    "with human it is held until approval. human also requires actionRequired to state exactly what a "
    "person must confirm."
)

_ALLOWED_FIELDS = {"decision", "reason", "actionRequired", "summary", "findings", "route"}
_ALLOWED_FINDING_FIELDS = {"severity", "title", "evidence"}
_DECISIONS = ("pass", "rework", "fail", "human")


@dataclass
class Finding:
    severity: str = ""
    title: str = ""
    evidence: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.severity:
            out["severity"] = self.severity
        out["title"] = self.title
        if self.evidence:
            out["evidence"] = self.evidence
        return out


@dataclass
class GateResult:
    decision: str = ""
    reason: str = ""
    action_required: str = ""
    summary: str = ""
    findings: list[Finding] = field(default_factory=list)
    route: Any = None
    has_route: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "decision": self.decision,
            "reason": self.reason,
            "actionRequired": self.action_required,
            "summary": self.summary,
            "findings": [item.to_wire() for item in self.findings],
        }
        if self.has_route and self.route is not None:
            out["route"] = self.route
        return out


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def is_submit_gate_tool_name(name: str) -> bool:
    name = name.strip()
    if name == "submit_gate_result":
        return True
    for sep in ("__", ":", "/", ".", "_"):
        suffix = sep + "submit_gate_result"
        if name.endswith(suffix):
            prefix = name[: -len(suffix)].rstrip("_:/. ")
            if prefix:
                return True
    return False


def _string_field(value: Any) -> tuple[str, bool]:
    """Decode JSON into a string: null leaves it empty; other types fail."""
    if value is None:
        return "", True
    if isinstance(value, str):
        return value, True
    return "", False


def decode_result(raw: Any) -> tuple[GateResult | None, str]:
    """Decode and validate submit_gate_result arguments. Returns (result, problem)."""
    if not isinstance(raw, dict):
        return None, "arguments must be an object"
    unknown = sorted(key for key in raw if key not in _ALLOWED_FIELDS)
    if unknown:
        return None, "unknown fields: " + ", ".join(unknown)
    if "findings" in raw:
        raw_findings = raw["findings"]
        if not isinstance(raw_findings, list):
            return None, "findings must be an array with at most 50 items"
        for item in raw_findings:
            if not isinstance(item, dict):
                return None, "findings must be an array with at most 50 items"
            for key in item:
                if key not in _ALLOWED_FINDING_FIELDS:
                    return None, "finding contains unknown fields"
    result = GateResult()
    for attr, key in (
        ("decision", "decision"),
        ("reason", "reason"),
        ("action_required", "actionRequired"),
        ("summary", "summary"),
    ):
        value, ok = _string_field(raw.get(key))
        if not ok:
            return None, "arguments must match the submit_gate_result schema"
        setattr(result, attr, value)
    findings: list[Finding] = []
    if "findings" in raw:
        for item in raw["findings"]:
            finding = Finding()
            for attr, key in (
                ("severity", "severity"),
                ("title", "title"),
                ("evidence", "evidence"),
            ):
                value, ok = _string_field(item.get(key))
                if not ok:
                    return None, "arguments must match the submit_gate_result schema"
                setattr(finding, attr, value)
            findings.append(finding)
    result.findings = findings
    if "route" in raw:
        result.has_route = True
        result.route = raw["route"]
    problem = normalize_result(result)
    if problem:
        return None, problem
    return result, ""


def _normalize_route(raw_route: Any) -> tuple[Any, str]:
    labels: list[str]
    if raw_route is None:
        labels = [""]
    elif isinstance(raw_route, str):
        labels = [raw_route]
    elif isinstance(raw_route, list):
        if any(not isinstance(item, str) for item in raw_route):
            return None, "route must be a string or an array of strings"
        labels = list(raw_route)
    else:
        return None, "route must be a string or an array of strings"
    if len(labels) > MAX_ROUTE_LABELS:
        return None, "route has too many labels"
    for label in labels:
        if not label.strip() or len(label) > MAX_ROUTE_LABEL_LEN:
            return None, "route labels must be non-empty strings of at most 128 characters"
    if raw_route is None:
        return None, "route labels must be non-empty strings of at most 128 characters"
    return (labels[0] if isinstance(raw_route, str) else labels), ""


def normalize_result(result: GateResult) -> str:
    if result.has_route:
        normalized, problem = _normalize_route(result.route)
        if problem:
            return problem
        result.route = normalized
    if result.findings is None:
        result.findings = []
    if result.decision not in _DECISIONS:
        return "decision must be pass, rework, fail, or human"
    if result.has_route and result.decision not in ("pass", "human"):
        return "route is only valid with pass or human decisions"
    result.reason = result.reason.strip()
    if not result.reason:
        return "reason is required"
    if len(result.reason.encode("utf-8")) > MAX_TEXT_LEN:
        return "reason is too long"
    result.action_required = result.action_required.strip()
    if len(result.action_required.encode("utf-8")) > MAX_TEXT_LEN:
        return "actionRequired must be a string with at most 4000 characters"
    if result.decision == "human" and not result.action_required:
        return "actionRequired is required when decision is human"
    result.summary = result.summary.strip()
    if len(result.summary.encode("utf-8")) > MAX_TEXT_LEN:
        return "summary must be a string with at most 4000 characters"
    if len(result.findings) > MAX_FINDINGS:
        return "findings must be an array with at most 50 items"
    for finding in result.findings:
        finding.title = finding.title.strip()
        if not finding.title:
            return "each finding requires a title"
        if len(finding.title.encode("utf-8")) > MAX_TITLE_LEN:
            return "finding title is too long"
        if len(finding.severity.encode("utf-8")) > MAX_SEVERITY_LEN:
            return "finding severity is invalid"
        if len(finding.evidence.encode("utf-8")) > MAX_TEXT_LEN:
            return "finding evidence is invalid"
    return ""


def write_result_exclusive(path: str, result: GateResult) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    ok = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            fd = -1
            handle.write(_dumps(result.to_wire()) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        ok = True
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if not ok:
            try:
                os.unlink(path)
            except OSError:
                pass


def _write(encoder: Any, obj: dict) -> None:
    encoder.write(_dumps(obj) + "\n")


def _write_response(encoder: Any, req_id: Any, result: Any, problem: str) -> None:
    response: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id if req_id is not None else None}
    if problem:
        response["error"] = {"code": -32602, "message": problem}
    else:
        response["result"] = result
    _write(encoder, response)


def _handle_request(encoder: Any, req: dict, result_path: str) -> None:
    method = req.get("method") or ""
    req_id = req.get("id")
    params = req.get("params")
    if method == "initialize":
        protocol_version = ""
        if isinstance(params, dict):
            pv = params.get("protocolVersion")
            if isinstance(pv, str):
                protocol_version = pv
        if not protocol_version:
            protocol_version = "2025-06-18"
        _write_response(
            encoder,
            req_id,
            {
                "protocolVersion": protocol_version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "agentflow-gate", "version": VERSION},
                "instructions": "Call submit_gate_result exactly once to finish this node.",
            },
            "",
        )
        return
    if method == "ping":
        _write_response(encoder, req_id, {}, "")
        return
    if method == "tools/list":
        _write_response(
            encoder,
            req_id,
            {
                "tools": [
                    {
                        "name": "submit_gate_result",
                        "description": _TOOL_DESCRIPTION,
                        "inputSchema": _INPUT_SCHEMA,
                    }
                ]
            },
            "",
        )
        return
    if method == "tools/call":
        if not isinstance(params, dict):
            _write_response(encoder, req_id, None, "invalid tool parameters")
            return
        if "name" in params and not isinstance(params["name"], str):
            _write_response(encoder, req_id, None, "invalid tool parameters")
            return
        name = params.get("name") or ""
        if not is_submit_gate_tool_name(name):
            _write_response(encoder, req_id, None, "unknown tool")
            return
        result, problem = decode_result(params.get("arguments"))
        if problem:
            _write_response(encoder, req_id, None, problem)
            return
        try:
            write_result_exclusive(result_path, result)
        except FileExistsError:
            _write_response(encoder, req_id, None, "gate result already submitted")
            return
        except OSError as err:
            _write_response(encoder, req_id, None, str(err))
            return
        _write_response(
            encoder,
            req_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": "Gate result submitted. Stop now; this node has reached its terminal decision.",
                    }
                ],
                "isError": False,
            },
            "",
        )
        return
    _write_response(encoder, req_id, None, "method not found")


def run(stdin: TextIO | BinaryIO, stdout: TextIO | BinaryIO, result_path: str) -> None:
    """Serve the small JSON-RPC MCP protocol over stdin/stdout."""
    result_path = (result_path or "").strip()
    if not result_path:
        raise ValueError("AGENTFLOW_GATE_RESULT_PATH is required")
    encoder = stdout

    def emit(line: str) -> None:
        encoder.write(line)
        encoder.flush()

    while True:
        raw = stdin.readline()
        if raw == b"" or raw == "":
            break
        if isinstance(raw, bytes):
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as err:
                emit(_dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32602, "message": str(err)}}) + "\n")
                continue
        else:
            text = raw
        try:
            req = json.loads(text)
        except ValueError as err:
            emit(_dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32602, "message": str(err)}}) + "\n")
            continue
        if not isinstance(req, dict):
            emit(
                _dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32602, "message": "json: cannot unmarshal into Go value of type gatemcp.request"},
                    }
                )
                + "\n"
            )
            continue
        method = req.get("method")
        if isinstance(method, str) and method.startswith("notifications/"):
            continue
        _serve_one(encoder, emit, req, result_path)


def _serve_one(encoder: Any, emit: Any, req: dict, result_path: str) -> None:
    class _Writer:
        def write(self, line: str) -> None:
            emit(line)

    _handle_request(_Writer(), req, result_path)


def run_cli() -> int:
    """Entry point for the agentflow-gate-mcp executable."""
    try:
        run(sys.stdin, sys.stdout, os.environ.get("AGENTFLOW_GATE_RESULT_PATH", ""))
    except Exception as err:
        print(str(err), file=sys.stderr)
        return 1
    return 0