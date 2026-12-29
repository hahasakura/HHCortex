"""Gongfeng merge request helpers and merge orchestration."""

from __future__ import annotations

import datetime as dt
import inspect
import json
import re
from dataclasses import dataclass

from hhcortex.domain import models as domain_models
from hhcortex.domain import mr as domain_mr

from .catalog import bind_project_user_tracker_mcp
from .mcp_client import new_mcp_client


class TrackerError(RuntimeError):
    """Error raised by tracker sync and MR operations."""


class DecodeError(ValueError):
    """JSON payload does not match the expected decode target."""


ERR_NO_OPEN_MR = "no open MR for source branch"
ErrNoOpenMR = ERR_NO_OPEN_MR


def utcnow() -> dt.datetime:
    """Current naive UTC timestamp."""
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def maybe_await(value):
    """Await *value* when it is awaitable, else return it unchanged."""
    if inspect.isawaitable(value):
        return await value
    return value


def strict_json_loads(raw):
    """Parse JSON while rejecting NaN and Infinity."""

    def reject(value: str):
        raise ValueError(f"unexpected JSON constant {value}")

    return json.loads(raw, parse_constant=reject)


def lookup_json_key(obj: dict, tag: str, field_name: str = ""):
    """Look up a field by exact tag, then by case-folded name."""
    if not isinstance(obj, dict):
        return False, None
    if tag in obj:
        return True, obj[tag]
    lowered = tag.lower()
    for key, value in obj.items():
        if key.lower() == lowered:
            return True, value
    if field_name:
        lowered_name = field_name.lower()
        for key, value in obj.items():
            if key.lower() == lowered_name:
                return True, value
    return False, None


def decode_go_int(value) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise DecodeError("cannot unmarshal value into Go int")
    return value


def decode_go_str(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise DecodeError("cannot unmarshal value into Go string")
    return value


def decode_go_bool(value) -> bool:
    if value is None:
        return False
    if not isinstance(value, bool):
        raise DecodeError("cannot unmarshal value into Go bool")
    return value


_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
_RFC3339_COMPACT_OFFSET_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?[+-]\d{4}$"
)


def parse_rfc3339_nano(raw: str) -> dt.datetime:
    """Parse a timestamp string to naive UTC."""
    if not isinstance(raw, str) or not _RFC3339_RE.match(raw):
        raise DecodeError("cannot parse time as RFC3339")
    value = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError as exc:
        raise DecodeError("cannot parse time as RFC3339") from exc
    if parsed.tzinfo is None:
        raise DecodeError("cannot parse time as RFC3339")
    return parsed.astimezone(dt.UTC).replace(tzinfo=None)


def decode_go_time(value) -> dt.datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise DecodeError("cannot unmarshal value into Go time.Time")
    return parse_rfc3339_nano(value)


def decode_go_time_ptr(value) -> dt.datetime | None:
    if value is None:
        return None
    return decode_go_time(value)


@dataclass
class GongfengListedMR:
    id: int = 0
    iid: int = 0
    state: str = ""
    target_branch: str = ""
    source_branch: str = ""
    merged_at: str = ""
    resolved_at: str = ""
    updated_at: str = ""
    web_url: str = ""
    sha: str = ""


def decode_gongfeng_listed_mr(value) -> GongfengListedMR:
    if value is None:
        return GongfengListedMR()
    if not isinstance(value, dict):
        raise DecodeError("cannot unmarshal value into gongfengListedMR")

    def field(tag: str, field_name: str = "") -> object:
        present, got = lookup_json_key(value, tag, field_name)
        return got if present else None

    return GongfengListedMR(
        id=decode_go_int(field("id", "ID")),
        iid=decode_go_int(field("iid", "IID")),
        state=decode_go_str(field("state", "State")),
        target_branch=decode_go_str(field("target_branch", "TargetBranch")),
        source_branch=decode_go_str(field("source_branch", "SourceBranch")),
        merged_at=decode_go_str(field("merged_at", "MergedAt")),
        resolved_at=decode_go_str(field("resolved_at", "ResolvedAt")),
        updated_at=decode_go_str(field("updated_at", "UpdatedAt")),
        web_url=decode_go_str(field("web_url", "WebURL")),
        sha=decode_go_str(field("sha", "SHA")),
    )


def decode_gongfeng_listed_mr_list(value) -> list[GongfengListedMR]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise DecodeError("cannot unmarshal value into []gongfengListedMR")
    return [decode_gongfeng_listed_mr(item) for item in value]


def visit_gongfeng_mr_payload(raw: str, visit) -> None:
    """Hand candidate MR lists of a search_merge_request payload to *visit*."""
    try:
        doc = strict_json_loads(raw)
    except (ValueError, TypeError):
        return
    wrapped_ok = False
    data_present = False
    data_value = None
    items: list[GongfengListedMR] = []
    if doc is None:
        wrapped_ok = True
    elif isinstance(doc, dict):
        wrapped_ok = True
        data_present, data_value = lookup_json_key(doc, "data", "Data")
        present, raw_items = lookup_json_key(doc, "items", "Items")
        if present and raw_items is not None:
            try:
                items = decode_gongfeng_listed_mr_list(raw_items)
            except ValueError:
                wrapped_ok = False
        if not wrapped_ok:
            items = []
    if wrapped_ok:
        if data_present:
            try:
                listed = decode_gongfeng_listed_mr_list(data_value)
            except ValueError:
                listed = None
            if listed is not None and visit(listed):
                return
            try:
                one = decode_gongfeng_listed_mr(data_value)
            except ValueError:
                one = None
            if one is not None and visit([one]):
                return
        if visit(items):
            return
    try:
        bare = decode_gongfeng_listed_mr_list(doc)
    except ValueError:
        bare = None
    if bare is not None and visit(bare):
        return
    try:
        one = decode_gongfeng_listed_mr(doc)
    except ValueError:
        one = None
    if one is not None:
        visit([one])


def normalize_mr_state(state: str) -> str:
    lowered = (state or "").strip().lower()
    if lowered in ("merged", "opened", "reopened", "closed"):
        return lowered
    return ""


def parse_gongfeng_mr_records(raw: str) -> list[GongfengListedMR]:
    out: list[GongfengListedMR] = []
    seen: set[int] = set()

    def add(items) -> bool:
        for item in items:
            if item.iid <= 0 or item.iid in seen:
                continue
            seen.add(item.iid)
            out.append(item)
        return False

    visit_gongfeng_mr_payload(raw, add)
    return out


_RFC3339_LAYOUTS = (
    re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"),
)


def parse_gongfeng_time(raw: str) -> dt.datetime | None:
    raw = (raw or "").strip()
    if raw == "":
        return None
    if _RFC3339_RE.match(raw):
        try:
            return parse_rfc3339_nano(raw)
        except ValueError:
            pass
    if _RFC3339_COMPACT_OFFSET_RE.match(raw):
        try:
            value = raw[:-2] + ":" + raw[-2:]
            parsed = dt.datetime.fromisoformat(value)
            return parsed.astimezone(dt.UTC).replace(tzinfo=None)
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S",):
        try:
            return dt.datetime.strptime(raw, fmt)
        except ValueError:
            pass
    return None


def gongfeng_mr_merged_at(mr: GongfengListedMR) -> dt.datetime | None:
    if normalize_mr_state(mr.state) == "merged":
        for raw in (mr.merged_at, mr.resolved_at):
            parsed = parse_gongfeng_time(raw)
            if parsed is not None:
                return parsed
    return None


def parse_gongfeng_open_mr(raw: str, want_target: str) -> tuple[int, int, bool]:
    want = (want_target or "").strip()

    def first(items: list[GongfengListedMR]) -> tuple[int, int, bool]:
        for item in items:
            if normalize_mr_state(item.state) in ("opened", "reopened"):
                target = (item.target_branch or "").strip()
                if want != "" and target != "" and target.casefold() != want.casefold():
                    continue
                return item.id, item.iid, item.id != 0 or item.iid != 0
        return 0, 0, False

    result = [0, 0, False]

    def visit(items: list[GongfengListedMR]) -> bool:
        global_id, iid, ok = first(items)
        result[0], result[1], result[2] = global_id, iid, ok
        return ok

    visit_gongfeng_mr_payload(raw, visit)
    return result[0], result[1], result[2]


def parse_gongfeng_mr_open_id(raw: str) -> tuple[int, int, bool]:
    return parse_gongfeng_open_mr(raw, "")


def pick_branch_mr(items: list[GongfengListedMR], source_branch: str):
    best = GongfengListedMR()
    found = False
    best_closed = False
    for item in items:
        source = (item.source_branch or "").strip()
        if source != "" and not domain_mr.same_git_branch(source, source_branch):
            continue
        closed = normalize_mr_state(item.state) == "closed"
        if found:
            if best_closed and not closed or best_closed == closed and item.iid > best.iid:
                pass
            else:
                continue
        best, found, best_closed = item, True, closed
    return best, found


def _mr_url(project: str, iid: int, web_url: str) -> str:
    url = (web_url or "").strip()
    _, _, parsed, ok = domain_mr.parse_gongfeng_mr(url)
    if ok:
        return parsed
    return domain_mr.gongfeng_mr_url(project, iid)


def gongfeng_mrs_into(
    items: list[GongfengListedMR],
    project: str,
    source_branch: str,
    target_branch: str,
) -> list[domain_models.DeliveryMR]:
    out: list[domain_models.DeliveryMR] = []
    for item in items:
        source = (item.source_branch or "").strip()
        if source != "" and not domain_mr.same_git_branch(source, source_branch):
            continue
        if not domain_mr.same_git_branch(item.target_branch, target_branch):
            continue
        out.append(
            domain_models.DeliveryMR(
                project=project,
                iid=item.iid,
                url=_mr_url(project, item.iid, item.web_url),
                target_branch=item.target_branch,
                gongfeng_state=normalize_mr_state(item.state),
                head_sha=(item.sha or "").strip(),
            )
        )
    return out


async def auth_repositories(project_auth) -> list:
    if project_auth is None:
        return []
    method = getattr(project_auth, "repositories", None)
    if callable(method):
        result = await maybe_await(method())
    else:
        catalog = getattr(project_auth, "catalog", None)
        result = await maybe_await(catalog.repositories()) if catalog is not None else []
    return list(result or [])


async def auth_project(project_auth, project_id: str):
    if project_auth is None:
        return None, False
    method = getattr(project_auth, "project", None)
    if callable(method):
        result = await maybe_await(method(project_id))
    else:
        projects = getattr(project_auth, "projects", None)
        if projects is None:
            return None, False
        result = await maybe_await(projects.project(project_id))
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], bool):
        return result[0], result[1]
    return result, result is not None


async def auth_user(project_auth, user_id: int):
    if project_auth is None:
        return None, False
    method = getattr(project_auth, "user", None)
    if callable(method):
        result = await maybe_await(method(user_id))
    else:
        users = getattr(project_auth, "users", None)
        if users is None:
            return None, False
        result = await maybe_await(users.user(user_id))
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], bool):
        return result[0], result[1]
    return result, result is not None


async def auth_mcp_servers(project_auth) -> list:
    if project_auth is None:
        return []
    for name in ("mcp_servers", "MCPServers"):
        method = getattr(project_auth, name, None)
        if callable(method):
            return list(await maybe_await(method()) or [])
    catalog = getattr(project_auth, "catalog", None)
    if catalog is not None:
        method = getattr(catalog, "mcp_servers", None)
        if callable(method):
            return list(await maybe_await(method()) or [])
    return []


_STORE_REPO_ROUTES = {
    "issues": "issues",
    "issue": "issues",
    "put_issue": "issues",
    "put_issue_with_copied_images": "issues",
    "put_synced_issue": "issues",
    "delete_issue": "issues",
    "repositories": "catalog",
    "repository": "catalog",
    "put_sync_config": "catalog",
    "sync_config": "catalog",
    "mcp_servers": "catalog",
    "projects": "projects",
    "project": "projects",
    "users": "users",
    "user": "users",
    "user_by_login_name": "users",
    "git_http_credential_for_host": "users",
    "update_mr_delivery_state": "delivery",
    "ensure_mr_delivery_state": "delivery",
    "set_mr_delivery_registered_by": "delivery",
    "mr_delivery_state": "delivery",
    "mr_delivery_states_map": "delivery",
    "mr_delivery_states_needing_refresh": "delivery",
    "merged_work_mrs": "delivery",
    "apply_default_branch_landing": "delivery",
    "discover_mr_delivery_states_from_artifacts": "delivery",
    "reconcile_merged_mr_deliveries": "delivery",
    "reconcile_completed_deliveries": "delivery",
    "reconcile_unlinked_delivery_mrs": "delivery",
    "reconcile_delivery_mr_states": "delivery",
    "list_mr_delivery_states": "delivery",
}


def unpack_found(result):
    """Normalize an optional value or a nullable Python value."""
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], bool):
        return result[0], result[1]
    return result, result is not None


async def store_call(store, name: str, *args):
    """Call a store adapter method, supporting fakes and the async MysqlStore."""
    if store is None:
        raise AttributeError(name)
    method = getattr(store, name, None)
    if callable(method):
        return await maybe_await(method(*args))
    if isinstance(method, (dict, list, set)):
        return method
    repo_name = _STORE_REPO_ROUTES.get(name)
    if repo_name:
        repo = getattr(store, repo_name, None)
        if repo is not None:
            repo_method = getattr(repo, name, None)
            if callable(repo_method):
                return await maybe_await(repo_method(*args))
            if repo_method is not None:
                return repo_method
    method = getattr(store, name, None)
    if method is not None:
        return method
    raise AttributeError(name)


async def store_call_optional(store, name: str, *args):
    """Return (True, result) when *store* implements *name*, else (False, None)."""
    try:
        result = await store_call(store, name, *args)
    except AttributeError:
        return False, None
    return True, result


async def store_found(store, name: str, *args):
    """Call a lookup like store.issue(id) returning (value, found)."""
    try:
        result = await store_call(store, name, *args)
    except (AttributeError, KeyError):
        return None, False
    return unpack_found(result)


def _clone(client, timeout: float):
    if client is None:
        return None
    cloned = client.clone(timeout)
    return cloned if cloned is not None else client


class MergeMRMixin:
    """MR lookup/merge methods mixed into Service."""

    async def merge_source_branch_mr(self, project: str, source_branch: str) -> str:
        return await self.ensure_and_merge_branch_mr(project, source_branch, "", "", "")

    async def ensure_and_merge_branch_mr(
        self,
        project: str,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
    ) -> str:
        if (project or "").startswith("github:"):
            return await self.github_merge_branch(project, source_branch, target_branch, title, description)
        project = (project or "").strip()
        src = (source_branch or "").strip()
        tgt = (target_branch or "").strip()
        if src == "":
            raise TrackerError("source branch is required")
        if tgt != "" and src == tgt:
            return ""
        if tgt != "" and project == "":
            raise TrackerError("project, source branch and target branch are required")
        client, _ = await self.gongfeng_client_for_remote_project(project)
        global_id, iid, found = await self.find_open_branch_mr(client, project, src, tgt)
        if not found:
            if tgt == "":
                raise TrackerError(ERR_NO_OPEN_MR)
            create_title = (title or "").strip()
            if create_title == "":
                create_title = f"HHCortex: {src} → {tgt}"
            create_desc = (description or "").strip()
            if create_desc == "":
                create_desc = f"定时 LOOP 将 `{src}` 合入 `{tgt}`。"
            create_error = None
            try:
                await _clone(client, 30).call_tool(
                    "create_merge_request",
                    {
                        "project_id": project,
                        "source_branch": src,
                        "target_branch": tgt,
                        "title": create_title,
                        "description": create_desc,
                    },
                )
            except Exception as exc:
                create_error = exc
            global_id, iid, found = await self.find_open_branch_mr(client, project, src, tgt)
            if not found:
                if create_error is not None:
                    raise TrackerError(f"create MR {src} → {tgt}: {create_error}") from create_error
                raise TrackerError("create_merge_request did not return an id")
        merge_args = {
            "project_id": project,
            "merge_request_id": global_id,
            "merge_type": "merge",
        }
        msg = (title or "").strip()
        if msg != "":
            merge_args["merge_commit_message"] = msg
        try:
            await _clone(client, 60).call_tool("merge_merge_request", merge_args)
        except Exception as exc:
            raise TrackerError(f"merge MR !{iid}: {exc}") from exc
        return f"!{iid}"

    async def find_open_branch_mr(self, client, project: str, source_branch: str, target_branch: str):
        args = {
            "project_id": project,
            "source_branch": source_branch,
            "state": "opened",
            "per_page": 5,
        }
        if target_branch != "":
            args["target_branch"] = target_branch
        try:
            raw = await _clone(client, 30).call_tool("search_merge_request", args)
        except Exception as exc:
            raise TrackerError(f"search MR for {source_branch}: {exc}") from exc
        return parse_gongfeng_open_mr(raw, target_branch)

    async def find_branch_mr(self, project: str, source_branch: str):
        if (project or "").startswith("github:"):
            return await self.github_find_branch(project, source_branch)
        project = (project or "").strip()
        src = (source_branch or "").strip()
        if project == "" or src == "":
            return domain_models.DeliveryMR(), False
        client, _ = await self.gongfeng_client_for_remote_project(project)
        try:
            raw = await _clone(client, 15).call_tool(
                "search_merge_request",
                {
                    "project_id": project,
                    "source_branch": src,
                    "per_page": 20,
                },
            )
        except Exception as exc:
            raise TrackerError(f"search MR for {src}: {exc}") from exc
        item, ok = pick_branch_mr(parse_gongfeng_mr_records(raw), src)
        if not ok:
            return domain_models.DeliveryMR(), False
        return (
            domain_models.DeliveryMR(
                project=project,
                iid=item.iid,
                url=_mr_url(project, item.iid, item.web_url),
                target_branch=item.target_branch,
                gongfeng_state=normalize_mr_state(item.state),
            ),
            True,
        )

    async def find_branch_mrs_into(self, query) -> list[domain_models.DeliveryMR]:
        project = (query.remote_project or "").strip()
        src = (query.source_branch or "").strip()
        target = (query.target_branch or "").strip()
        if project == "" or src == "" or target == "":
            return []
        if project.startswith("github:"):
            g, identity = await self.github_client_for_run(project, query.project_id, query.git_token)
            try:
                pulls = await g.list_pulls(src, target)
            except Exception as exc:
                raise TrackerError(f"以{identity}查询 GitHub 失败：{exc}") from exc
            return self.github_pulls_into(pulls, project, src, target)
        client, source = await self.gongfeng_client_for_run(project, query)
        try:
            raw = await _clone(client, 15).call_tool(
                "search_merge_request",
                {
                    "project_id": project,
                    "source_branch": src,
                    "target_branch": target,
                    "per_page": 20,
                },
            )
        except Exception as exc:
            raise TrackerError(f"以 {source} 查询工蜂 MR {src} 失败：{exc}") from exc
        return gongfeng_mrs_into(parse_gongfeng_mr_records(raw), project, src, target)

    async def gongfeng_client_for_run(self, project: str, query):
        local = (query.project_id or "").strip()
        if local == "" or self.project_auth is None:
            return await self.gongfeng_client_for_remote_project(project)
        if query.responsible_user_id <= 0:
            return await self.tracker_client_for_project("gongfeng", local)
        user, found = await auth_user(self.project_auth, query.responsible_user_id)
        if not found:
            raise TrackerError(f"本轮责任人 {query.responsible_user_id} 不存在")
        servers = await auth_mcp_servers(self.project_auth)
        try:
            binding = bind_project_user_tracker_mcp(
                "gongfeng", self.cfg.get(), servers, local, user, "责任人"
            )
        except ValueError as exc:
            raise TrackerError(str(exc)) from exc
        return new_mcp_client(binding.url, binding.headers), binding.source

    @staticmethod
    def github_pulls_into(pulls, project: str, branch: str, target: str):
        out: list[domain_models.DeliveryMR] = []
        for pull in pulls:
            if pull.head_ref != branch or pull.base_ref != target:
                continue
            item = pull.delivery(project)
            item.head_sha = (pull.head_sha or "").strip()
            out.append(item)
        return out


__all__ = [
    "ERR_NO_OPEN_MR",
    "DecodeError",
    "ErrNoOpenMR",
    "GongfengListedMR",
    "MergeMRMixin",
    "TrackerError",
    "decode_go_bool",
    "decode_go_int",
    "decode_go_str",
    "decode_go_time",
    "decode_go_time_ptr",
    "decode_gongfeng_listed_mr",
    "decode_gongfeng_listed_mr_list",
    "gongfeng_mr_merged_at",
    "gongfeng_mrs_into",
    "lookup_json_key",
    "maybe_await",
    "normalize_mr_state",
    "parse_gongfeng_mr_open_id",
    "parse_gongfeng_mr_records",
    "parse_gongfeng_open_mr",
    "parse_gongfeng_time",
    "parse_rfc3339_nano",
    "pick_branch_mr",
    "strict_json_loads",
    "utcnow",
    "visit_gongfeng_mr_payload",
]