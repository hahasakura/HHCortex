"""Gongfeng MR state lookup and response decoders."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from .merge_mr import (
    DecodeError,
    decode_go_int,
    decode_go_str,
    gongfeng_mr_merged_at,
    lookup_json_key,
    normalize_mr_state,
    strict_json_loads,
    utcnow,
    visit_gongfeng_mr_payload,
)

MR_STATE_TTL = dt.timedelta(minutes=2)


def parse_gongfeng_mr_details(
    raw: str, want_iid: int
) -> tuple[str, str, dt.datetime | None]:
    state = ""
    target_branch = ""
    merged_at = None

    def try_items(items):
        for item in items:
            if want_iid > 0 and item.iid != 0 and item.iid != want_iid:
                continue
            parsed = normalize_mr_state(item.state)
            if parsed != "":
                return parsed, (item.target_branch or "").strip(), gongfeng_mr_merged_at(item)
        return "", "", None

    def visit(items) -> bool:
        nonlocal state, target_branch, merged_at
        state, target_branch, merged_at = try_items(items)
        return state != ""

    visit_gongfeng_mr_payload(raw, visit)
    return state, target_branch, merged_at


def parse_gongfeng_mr_state(raw: str, want_iid: int) -> str:
    state, _ = parse_gongfeng_mr_status(raw, want_iid)
    return state


def parse_gongfeng_mr_status(raw: str, want_iid: int) -> tuple[str, str]:
    state, target_branch, _ = parse_gongfeng_mr_details(raw, want_iid)
    return state, target_branch


@dataclass
class _SourceCommitMR:
    iid: int = 0
    source_commit: str = ""


def _decode_source_commit_mr(value) -> _SourceCommitMR:
    if value is None:
        return _SourceCommitMR()
    if not isinstance(value, dict):
        raise DecodeError("cannot unmarshal value into source commit MR")
    present, raw_iid = lookup_json_key(value, "iid", "IID")
    iid = decode_go_int(raw_iid if present else None)
    present, raw_source = lookup_json_key(value, "source_commit", "SourceCommit")
    source_commit = decode_go_str(raw_source if present else None)
    return _SourceCommitMR(iid=iid, source_commit=source_commit)


def _decode_source_commit_list(value) -> list[_SourceCommitMR]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise DecodeError("cannot unmarshal value into []source commit MR")
    return [_decode_source_commit_mr(item) for item in value]


def parse_gongfeng_source_commit(raw: str, want_iid: int) -> str:
    found = ""

    def try_items(items: list[_SourceCommitMR]) -> None:
        nonlocal found
        for item in items:
            if want_iid > 0 and item.iid != 0 and item.iid != want_iid:
                continue
            sha = (item.source_commit or "").strip()
            if sha != "":
                found = sha
                return

    try:
        doc = strict_json_loads(raw)
    except (ValueError, TypeError):
        doc = None
        parsed_doc = False
    else:
        parsed_doc = True
    if parsed_doc and (doc is None or isinstance(doc, dict)):
        if isinstance(doc, dict):
            present, data = lookup_json_key(doc, "data", "Data")
        else:
            present, data = False, None
        if present:
            try:
                listed = _decode_source_commit_list(data)
            except ValueError:
                listed = None
            if listed is not None:
                try_items(listed)
            if found == "":
                try:
                    one = _decode_source_commit_mr(data)
                except ValueError:
                    one = None
                if one is not None:
                    try_items([one])
    if found == "" and parsed_doc:
        try:
            bare = _decode_source_commit_list(doc)
        except ValueError:
            bare = None
        if bare is not None:
            try_items(bare)
    return found


@dataclass
class _Ref:
    type: str = ""
    name: str = ""


def _decode_ref(value) -> _Ref:
    if value is None:
        return _Ref()
    if not isinstance(value, dict):
        raise DecodeError("cannot unmarshal value into ref")
    present, raw_type = lookup_json_key(value, "type", "Type")
    ref_type = decode_go_str(raw_type if present else None)
    present, raw_name = lookup_json_key(value, "name", "Name")
    name = decode_go_str(raw_name if present else None)
    return _Ref(type=ref_type, name=name)


def _decode_ref_list(value) -> list[_Ref]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise DecodeError("cannot unmarshal value into []ref")
    return [_decode_ref(item) for item in value]


def _collect_ref_names(items: list[_Ref]) -> list[str]:
    names: list[str] = []
    for item in items:
        name = (item.name or "").strip()
        if name == "":
            continue
        if item.type != "" and item.type.casefold() != "branch":
            continue
        names.append(name)
    return names


def parse_gongfeng_ref_names(raw: str) -> tuple[list[str] | None, bool]:
    try:
        doc = strict_json_loads(raw)
    except (ValueError, TypeError):
        doc = None
        parsed_doc = False
    else:
        parsed_doc = True
    if parsed_doc and (doc is None or isinstance(doc, dict)):
        if isinstance(doc, dict):
            present, data = lookup_json_key(doc, "data", "Data")
        else:
            present, data = False, None
        if present:
            try:
                listed = _decode_ref_list(data)
            except ValueError:
                listed = None
            if listed is not None:
                return _collect_ref_names(listed), True
    if parsed_doc:
        try:
            bare = _decode_ref_list(doc)
        except ValueError:
            bare = None
        if bare is not None:
            return _collect_ref_names(bare), True
    return None, False


def _cache_entry(entry) -> tuple[str, str, dt.datetime | None, dt.datetime | None]:
    if isinstance(entry, dict):
        return (
            entry.get("state", ""),
            entry.get("target_branch", entry.get("targetBranch", "")),
            entry.get("merged_at", entry.get("mergedAt")),
            entry.get("at"),
        )
    if isinstance(entry, (tuple, list)):
        values = list(entry) + [None] * (4 - len(entry))
        return values[0] or "", values[1] or "", values[2], values[3]
    return (
        getattr(entry, "state", ""),
        getattr(entry, "target_branch", getattr(entry, "targetBranch", "")),
        getattr(entry, "merged_at", getattr(entry, "mergedAt", None)),
        getattr(entry, "at", None),
    )


class MRStateLookupMixin:
    async def lookup_mr_state(self, client, project: str, iid: int):
        cache_key = f"{project}#{iid}"
        entry = self.mr_cache.get(cache_key)
        if entry is not None:
            state, target_branch, merged_at, at = _cache_entry(entry)
            if isinstance(at, dt.datetime):
                if at.tzinfo is not None:
                    at = at.astimezone(dt.UTC).replace(tzinfo=None)
                if utcnow() - at < MR_STATE_TTL:
                    return state, target_branch, merged_at
        state = "unknown"
        target_branch = ""
        merged_at = None
        if client is None:
            client = self.gongfeng
        if client is not None:
            try:
                raw = await client.call_tool(
                    "search_merge_request",
                    {
                        "project_id": project,
                        "iid": iid,
                        "per_page": 1,
                    },
                )
            except Exception:
                pass
            else:
                parsed, target, at = parse_gongfeng_mr_details(raw, iid)
                if parsed != "":
                    state = parsed
                    target_branch = target
                    merged_at = at
        self.mr_cache[cache_key] = {
            "state": state,
            "target_branch": target_branch,
            "merged_at": merged_at,
            "at": utcnow(),
        }
        return state, target_branch, merged_at


__all__ = [
    "MR_STATE_TTL",
    "MRStateLookupMixin",
    "parse_gongfeng_mr_details",
    "parse_gongfeng_mr_state",
    "parse_gongfeng_mr_status",
    "parse_gongfeng_ref_names",
    "parse_gongfeng_source_commit",
]