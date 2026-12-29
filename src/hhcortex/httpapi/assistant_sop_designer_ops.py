"""LOOP designer operation expansion and script restoration."""

from __future__ import annotations

import json
from typing import Any

SOP_DESIGNER_OPERATION_LIMIT = 200

_FORBIDDEN_UPDATE_FIELDS = (
    "id",
    "projectId",
    "nodes",
    "edges",
    "revision",
    "version",
    "status",
    "shared",
)


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    if isinstance(value, str):
        return value
    return str(value)


def _dumps(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _loads(raw: Any) -> tuple[bool, Any]:
    if raw is None:
        return False, None
    if isinstance(raw, (dict, list)):
        return True, raw
    text = _to_text(raw).strip()
    if not text:
        return False, None
    try:
        return True, json.loads(text)
    except Exception:
        return False, None


def _parse_value(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, str)):
        ok, parsed = _loads(value)
        if ok:
            return parsed
        return _to_text(value)
    return value


def _as_string(value: Any) -> str:
    parsed = _parse_value(value)
    if isinstance(parsed, str):
        return parsed
    if parsed is None:
        return ""
    return str(parsed)


def _dumps_like(value: Any, original: Any) -> Any:
    data = _dumps(value)
    if isinstance(original, str):
        return data.decode("utf-8")
    return data


def _op_get(op: Any, name: str, default: Any = None) -> Any:
    if isinstance(op, dict):
        return op.get(name, default)
    return getattr(op, name, default)


def sop_designer_objects(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def sop_designer_edge_id(edges: list[dict[str, Any]], source: str, target: str) -> str:
    base = f"edge-{source}-{target}"
    ident = base
    number = 2
    while True:
        if not any(edge.get("id") == ident for edge in edges):
            return ident
        ident = f"{base}-{number}"
        number += 1


def fill_sop_designer_identity(body: dict[str, Any], canvas: Any) -> tuple[bytes | None, bool]:
    ok, base = _loads(canvas)
    if not ok or not isinstance(base, dict):
        return None, False
    changed = False
    if "autoSelectSandbox" not in body and base.get("autoSelectSandbox") is not None:
        body["autoSelectSandbox"] = base["autoSelectSandbox"]
        changed = True
    for key in ("id", "projectId", "sandboxProfileId"):
        if key in body and _as_string(body[key]).strip() != "":
            continue
        base_value = base.get(key)
        if _as_string(base_value).strip() != "":
            body[key] = base_value
            changed = True
    if not changed:
        return None, False
    return _dumps(body), True


def sop_designer_canvas_empty(canvas: Any) -> bool:
    ok, wf = _loads(canvas)
    if canvas is None:
        return True
    if isinstance(canvas, (bytes, bytearray, str)) and _to_text(canvas).strip() == "":
        return True
    if not ok or not isinstance(wf, dict):
        return True
    nodes = wf.get("nodes")
    return not isinstance(nodes, list) or len(nodes) == 0


def sop_designer_omitted_script(script: str) -> bool:
    return script.startswith("（脚本共 ") and "已省略" in script


def restore_sop_designer_scripts(body: Any, canvas: Any) -> tuple[bytes | None, bool]:
    ok, wf = _loads(body)
    if not ok or not isinstance(wf, dict):
        return None, False
    _, base = _loads(canvas)
    scripts: dict[str, str] = {}
    if isinstance(base, dict):
        for node in base.get("nodes") or []:
            if isinstance(node, dict):
                ident = node.get("id")
                script = node.get("script")
                if isinstance(ident, str):
                    scripts[ident] = script if isinstance(script, str) else ""
    changed = False
    for node in sop_designer_objects(wf.get("nodes")):
        script = node.get("script")
        if not isinstance(script, str) or not sop_designer_omitted_script(script):
            continue
        ident = node.get("id")
        original = scripts.get(ident, "") if isinstance(ident, str) else ""
        if original:
            node["script"] = original
        else:
            node.pop("script", None)
        changed = True
    if not changed:
        return None, False
    return _dumps(wf), True


def _apply_operations_core(
    canvas: Any,
    body: dict[str, Any],
    ops_raw: Any,
) -> dict[str, Any]:
    if canvas is None or (isinstance(canvas, (bytes, bytearray, str)) and _to_text(canvas).strip() == ""):
        raise ValueError(
            "画布是空的，没有可修改的流程：请在 body 里提交完整的 name、description、nodes、edges，不要使用 operations"
        )
    if isinstance(ops_raw, (bytes, bytearray, str)):
        ok, parsed_ops = _loads(ops_raw)
        if not ok:
            raise ValueError("operations 必须是操作对象数组：invalid JSON")
        ops_raw = parsed_ops
    if not isinstance(ops_raw, list):
        raise ValueError("operations 必须是操作对象数组：invalid JSON")
    ops = ops_raw
    if len(ops) == 0:
        raise ValueError("operations 为空：没有要改的地方时直接用自然语言回答，不要提交草稿")
    if len(ops) > SOP_DESIGNER_OPERATION_LIMIT:
        raise ValueError(f"一次最多 {SOP_DESIGNER_OPERATION_LIMIT} 个操作")
    ok, wf = _loads(canvas)
    if not ok or not isinstance(wf, dict):
        raise ValueError("画布数据无效")
    nodes = sop_designer_objects(wf.get("nodes"))
    edges = sop_designer_objects(wf.get("edges"))

    def index_of(ident: str) -> int:
        for i, node in enumerate(nodes):
            if node.get("id") == ident:
                return i
        return -1

    def edge_index(op: Any) -> int:
        op_id = str(_op_get(op, "id", "") or "").strip()
        op_source = str(_op_get(op, "source", "") or "").strip()
        op_target = str(_op_get(op, "target", "") or "").strip()
        for i, edge in enumerate(edges):
            edge_id = edge.get("id") if isinstance(edge.get("id"), str) else ""
            source = edge.get("source") if isinstance(edge.get("source"), str) else ""
            target = edge.get("target") if isinstance(edge.get("target"), str) else ""
            if (op_id != "" and edge_id == op_id) or (
                op_id == "" and source == op_source and target == op_target
            ):
                return i
        return -1

    for n, raw_op in enumerate(ops):
        op_name = str(_op_get(raw_op, "op", "") or "")
        op_id = str(_op_get(raw_op, "id", "") or "").strip()
        op_source = str(_op_get(raw_op, "source", "") or "").strip()
        op_target = str(_op_get(raw_op, "target", "") or "").strip()
        op_node = _op_get(raw_op, "node")
        op_set = _op_get(raw_op, "set")
        op_when = str(_op_get(raw_op, "when", "") or "")

        def fail(message: str, n: int = n, op_name: str = op_name) -> ValueError:
            return ValueError(f"第 {n + 1} 个操作（{op_name}）：{message}")

        kind = op_name.strip()
        if kind == "add_node":
            if op_node is None or not isinstance(op_node, dict):
                raise fail("缺少 node")
            ident = str(op_node.get("id") or "").strip()
            if ident == "":
                raise fail("node.id 不能为空")
            if index_of(ident) >= 0:
                raise fail(f"节点 {ident} 已存在，修改已有节点用 update_node")
            node: dict[str, Any] = {}
            for key, value in op_node.items():
                if key != "position":
                    node[key] = value
            node["id"] = ident
            node_type = node.get("type")
            if not isinstance(node_type, str) or node_type.strip() == "":
                node["type"] = "agent"
            nodes.append(node)
        elif kind == "update_node":
            at = index_of(op_id)
            if at < 0:
                raise fail(f"节点 {op_id} 不存在")
            if not isinstance(op_set, dict) or len(op_set) == 0:
                raise fail("set 为空")
            for key, value in op_set.items():
                if key == "id":
                    raise fail("不能修改节点 id；需要换 id 时先 remove_node 再 add_node")
                if key == "position":
                    continue
                if value is None:
                    nodes[at].pop(key, None)
                else:
                    nodes[at][key] = value
        elif kind == "remove_node":
            at = index_of(op_id)
            if at < 0:
                raise fail(f"节点 {op_id} 不存在")
            for node in nodes:
                reject = node.get("rejectTo")
                if isinstance(reject, str) and reject == op_id and node.get("id") != op_id:
                    raise fail(
                        f"节点 {node.get('id')} 的打回目标是 {op_id}，先用 update_node 修改它的 rejectTo"
                    )
            del nodes[at]
            edges = [
                edge
                for edge in edges
                if edge.get("source") != op_id and edge.get("target") != op_id
            ]
        elif kind == "add_edge":
            if index_of(op_source) < 0 or index_of(op_target) < 0:
                raise fail(f"连线 {op_source} → {op_target} 指向不存在的节点")
            if op_source == op_target:
                raise fail("节点不能连向自己")
            if edge_index({"source": op_source, "target": op_target}) >= 0:
                raise fail(f"连线 {op_source} → {op_target} 已存在")
            when = op_when.strip() or "success"
            edges.append(
                {
                    "id": sop_designer_edge_id(edges, op_source, op_target),
                    "source": op_source,
                    "target": op_target,
                    "when": when,
                }
            )
        elif kind == "remove_edge":
            at = edge_index(raw_op)
            if at < 0:
                raise fail(f"连线 {op_source} → {op_target} 不存在")
            del edges[at]
        elif kind == "update_workflow":
            if not isinstance(op_set, dict) or len(op_set) == 0:
                raise fail("set 为空")
            for key, value in op_set.items():
                if key in _FORBIDDEN_UPDATE_FIELDS:
                    raise fail(f"不能用 update_workflow 修改 {key}")
                if value is None:
                    wf.pop(key, None)
                else:
                    wf[key] = value
        else:
            raise fail(
                "未知操作，可用 add_node、update_node、remove_node、add_edge、remove_edge、update_workflow"
            )
    wf["nodes"] = nodes
    wf["edges"] = edges
    for key in ("name", "description"):
        if key in body:
            value = _as_string(body[key])
            if value.strip() != "":
                wf[key] = value
    return wf


def apply_sop_designer_operations(canvas: Any, body: Any, raw_ops: Any) -> bytes:
    if not isinstance(body, dict):
        body = {}
    wf = _apply_operations_core(canvas, body, raw_ops)
    return _dumps(wf)


def expand_sop_designer_reply(raw: Any, canvas: Any) -> Any:
    ok, reply = _loads(raw)
    if not ok or not isinstance(reply, dict):
        return raw
    drafts = reply.get("drafts")
    if not isinstance(drafts, list) or len(drafts) == 0:
        return raw
    changed = False
    for i, draft in enumerate(drafts):
        if not isinstance(draft, dict):
            continue
        tool = _as_string(draft.get("tool")).strip()
        if tool != "workflows_save":
            continue
        body_value = draft.get("body")
        if isinstance(body_value, str):
            ok_body, parsed_body = _loads(body_value.strip())
            if not ok_body:
                continue
            obj = parsed_body
            original_body = body_value.strip()
        elif isinstance(body_value, dict):
            obj = body_value
            original_body = _to_text(_dumps(body_value))
        else:
            continue
        if not isinstance(obj, dict):
            continue
        if "operations" not in obj:
            filled_raw, filled_changed = fill_sop_designer_identity(obj, canvas)
            filled: Any = obj
            if filled_changed and filled_raw is not None:
                filled_ok, filled_parsed = _loads(filled_raw)
                if filled_ok:
                    filled = filled_parsed
            restored_raw, restored = restore_sop_designer_scripts(filled, canvas)
            if restored and restored_raw is not None:
                restored_ok, restored_parsed = _loads(restored_raw)
                if restored_ok:
                    filled = restored_parsed
            filled_text = _to_text(_dumps(filled))
            if filled_changed or restored or filled_text != original_body:
                drafts[i]["body"] = filled
                changed = True
            continue
        next_wf = _apply_operations_core(canvas, obj, obj.get("operations"))
        restored_raw, restored = restore_sop_designer_scripts(next_wf, canvas)
        if restored and restored_raw is not None:
            restored_ok, restored_parsed = _loads(restored_raw)
            if restored_ok:
                next_wf = restored_parsed
        drafts[i]["body"] = next_wf
        changed = True
    if not changed:
        return raw
    reply["drafts"] = drafts
    return _dumps_like(reply, raw)


class AssistantSopDesignerOpsMixin:
    """LOOP designer operation helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes in this helper module."""


__all__ = [
    "SOP_DESIGNER_OPERATION_LIMIT",
    "AssistantSopDesignerOpsMixin",
    "apply_sop_designer_operations",
    "expand_sop_designer_reply",
    "fill_sop_designer_identity",
    "register_routes",
    "restore_sop_designer_scripts",
    "sop_designer_canvas_empty",
    "sop_designer_edge_id",
    "sop_designer_objects",
    "sop_designer_omitted_script",
]