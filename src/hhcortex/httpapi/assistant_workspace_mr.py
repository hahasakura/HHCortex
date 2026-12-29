"""Conversation workspace delivery MR discovery."""

from __future__ import annotations

import datetime as dt
import json
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from . import gin_helpers as gh

GITHUB_API_BASE = "https://api.github.com"
TURN_DELIVERY_TIMEOUT = 20.0
TURN_DELIVERY_REPO_MAX = 10
TURN_DELIVERY_PULLS_MAX = 30

github_api_base = GITHUB_API_BASE


def _get(obj: Any, *names: str, default: Any = "") -> Any:
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _truncate_runes(value: str, limit: int) -> str:
    try:
        from hhcortex.domain._util import truncate_runes

        return truncate_runes(value, limit)
    except Exception:
        return value[:limit]


@dataclass
class WorkspacePull:
    number: int = 0
    url: str = ""
    title: str = ""
    body: str = ""
    state: str = ""
    merged_at: Any = None
    created_at: Any = None
    user_login: str = ""
    head_sha: str = ""
    base_ref: str = ""
    merge_request: bool = False

    def link(self) -> str:
        if self.merge_request:
            return f"[MR !{self.number}]({self.url})"
        return f"[PR #{self.number}]({self.url})"

    @classmethod
    def from_github(cls, raw: dict[str, Any]) -> WorkspacePull:
        user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
        head = raw.get("head") if isinstance(raw.get("head"), dict) else {}
        base = raw.get("base") if isinstance(raw.get("base"), dict) else {}
        return cls(
            number=int(raw.get("number") or 0),
            url=str(raw.get("html_url") or ""),
            title=str(raw.get("title") or ""),
            body=str(raw.get("body") or ""),
            state=str(raw.get("state") or ""),
            merged_at=raw.get("merged_at"),
            created_at=raw.get("created_at"),
            user_login=str(user.get("login") or ""),
            head_sha=str(head.get("sha") or ""),
            base_ref=str(base.get("ref") or ""),
            merge_request=False,
        )

    def to_github_json(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "html_url": self.url,
            "title": self.title,
            "body": self.body,
            "state": self.state,
            "merged_at": self.merged_at,
            "created_at": self.created_at,
            "user": {"login": self.user_login},
            "head": {"sha": self.head_sha},
            "base": {"ref": self.base_ref},
        }


@dataclass
class DeliveredMR:
    repository: str = ""
    url: str = ""
    target_branch: str = ""
    registered_by: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


DeliveredMR_WIRE = DeliveredMR


def _parse_datetime(value: Any) -> dt.datetime | None:
    if isinstance(value, dt.datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = dt.datetime.fromisoformat(text)
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.UTC)
        except ValueError:
            return None
    return None


def project_repositories(all_repositories: list[Any], project_id: str) -> list[Any]:
    return [
        repo
        for repo in (all_repositories or [])
        if str(_get(repo, "project_id", "ProjectID", default="")) == project_id
    ]


def sorted_keys(mapping: dict[str, Any]) -> list[str]:
    return sorted(mapping.keys())


def without_url_userinfo(raw: str) -> str:
    try:
        parsed = urllib.parse.urlsplit((raw or "").strip())
    except ValueError:
        return raw
    if parsed.username is None and parsed.password is None:
        return raw
    host = parsed.hostname or ""
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = host if port is None else f"{host}:{port}"
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def remote_repository(remote: str) -> tuple[str, str, bool]:
    remote = without_url_userinfo(remote)
    host = ""
    path = ""
    try:
        from hhcortex.gitwork import https_host_scope, https_remote_host, parse_ssh_remote

        parsed_host, ok = https_remote_host(remote)
        if ok:
            parsed = urllib.parse.urlsplit(remote)
            host = str(parsed_host or parsed.hostname or "").lower()
            path = parsed.path
        else:
            try:
                parsed_ssh = parse_ssh_remote(remote)
            except Exception:
                return "", "", False
            host = https_host_scope("https://" + str(getattr(parsed_ssh, "host", "") or ""))
            path = str(getattr(parsed_ssh, "path", "") or "")
    except Exception:
        return "", "", False
    path = path.strip("/")
    path = path.removesuffix(".git")
    if path.count("/") < 1 or ".." in path:
        return "", "", False
    return host, path, True


def _parse_delivery_url(link: str) -> tuple[str, str, str, bool]:
    try:
        from hhcortex.domain.mr import parse_delivery_mr_url

        result = parse_delivery_mr_url(link)
        if isinstance(result, tuple) and len(result) >= 4:
            return str(result[0]), str(result[1]), str(result[2]), bool(result[3])
    except Exception:
        pass
    return "", "", "", False


def same_delivery_host(link: str, host: str) -> bool:
    _, _, _, ok = _parse_delivery_url(link)
    if not ok:
        return False
    try:
        parsed = urllib.parse.urlsplit(link)
    except ValueError:
        return False
    try:
        from hhcortex.gitwork import https_host_scope

        scope = https_host_scope("https://" + str(parsed.netloc or ""))
    except Exception:
        return False
    return bool(scope) and scope == host


def _cred_field(cred: Any, *names: str, default: Any = "") -> Any:
    return _get(cred, *names, default=default)


def _git_host_api_base(cred: Any) -> str:
    host = str(_cred_field(cred, "host", "Host", default="") or "")
    if host == "github.com":
        return github_api_base
    base_fn = getattr(cred, "api_base", None) or getattr(cred, "APIBase", None)
    if callable(base_fn):
        return str(base_fn() or "")
    return ""


async def git_host_get(client: Any, cred: Any, path: str, out_type: Any = None) -> Any:
    base = _git_host_api_base(cred)
    host = str(_cred_field(cred, "host", "Host", default="") or "")
    if not base:
        raise RuntimeError(f"{host} has no API the platform can call")
    url = base + path
    headers: dict[str, str] = {}
    auth_header = getattr(cred, "api_auth_header", None) or getattr(cred, "APIAuthHeader", None)
    if callable(auth_header):
        header = str(auth_header() or "")
    else:
        token = str(_cred_field(cred, "token", "Token", default="") or "")
        platform = str(_cred_field(cred, "platform", "Platform", default="") or "")
        if platform == "gitlab":
            header = f"PRIVATE-TOKEN: {token}"
        else:
            header = f"Authorization: Bearer {token}"
    if header:
        key, _, value = header.partition(":")
        headers[key.strip()] = value.strip()
    platform = str(_cred_field(cred, "platform", "Platform", default="") or "")
    if platform == "github":
        headers["Accept"] = "application/vnd.github+json"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    import httpx

    try:
        async with httpx.AsyncClient(timeout=TURN_DELIVERY_TIMEOUT) as session:
            response = await session.get(url, headers=headers)
    except Exception as exc:
        raise RuntimeError(f"{host} request failed: {exc}") from exc
    if response.status_code < 200 or response.status_code >= 300:
        raise RuntimeError(f"{host} returned HTTP {response.status_code}")
    body = response.content[: 8 << 20]
    data = json.loads(body.decode("utf-8"))
    if out_type is not None:
        return out_type(data)
    return data


async def workspace_pulls(
    client: Any,
    cred: Any,
    repos: list[str],
    heads: set[str],
    since: dt.datetime,
) -> list[WorkspacePull]:
    user = await git_host_get(client, cred, "/user", dict)
    login = str(_get(user, "login", default="") or "")
    if not login:
        raise RuntimeError("GitHub did not return the token's user")
    out: list[WorkspacePull] = []
    host = str(_cred_field(cred, "host", "Host", default="") or "")
    since_dt = _parse_datetime(since)
    for repo in repos:
        path = f"/repos/{repo}/pulls?state=all&sort=created&direction=desc&per_page={TURN_DELIVERY_PULLS_MAX}"
        try:
            raw_list = await git_host_get(client, cred, path, list)
        except Exception:
            continue
        for raw in raw_list or []:
            pull = WorkspacePull.from_github(raw) if isinstance(raw, dict) else WorkspacePull()
            created = _parse_datetime(pull.created_at)
            if created is not None and since_dt is not None and created < since_dt:
                break
            if (
                pull.user_login.lower() != login.lower()
                or pull.head_sha not in heads
                or (pull.state == "closed" and pull.merged_at is None)
                or not same_delivery_host(pull.url, host)
            ):
                continue
            out.append(pull)
    return out


async def workspace_merge_requests(
    handlers: Any,
    client: Any,
    cred: Any,
    repos: list[str],
    heads: set[str],
    since: dt.datetime,
) -> list[WorkspacePull]:
    store = getattr(handlers, "repo", None) or getattr(handlers, "store", None)
    host = str(_cred_field(cred, "host", "Host", default="") or "")
    approved_addresses: list[str] = []
    if store is not None:
        fn = getattr(store, "platform_git_https_addresses", None) or getattr(
            store, "PlatformGitHTTPSAddresses", None
        )
        if callable(fn):
            approved_addresses = list(await gh.await_maybe(fn(host)) or [])
    user = await git_host_get(client, cred, "/user", dict)
    user_id = int(_get(user, "id", default=0) or 0)
    if user_id <= 0:
        raise RuntimeError("GitLab did not return the token's user")
    ipv6_host = host.startswith("[")
    since_dt = _parse_datetime(since) or dt.datetime.now(dt.UTC)
    out: list[WorkspacePull] = []
    for repo in repos:
        query = urllib.parse.urlencode(
            {
                "author_id": str(user_id),
                "created_after": since_dt.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "state": "all",
                "order_by": "created_at",
                "sort": "desc",
                "per_page": str(TURN_DELIVERY_PULLS_MAX),
            }
        )
        escaped = urllib.parse.quote(repo, safe="")
        try:
            raw_list = await git_host_get(client, cred, f"/projects/{escaped}/merge_requests?{query}", list)
        except Exception:
            continue
        for mr in raw_list or []:
            if not isinstance(mr, dict):
                continue
            created = _parse_datetime(mr.get("created_at"))
            if created is not None and created < since_dt:
                continue
            sha = str(mr.get("sha") or "")
            state = str(mr.get("state") or "")
            if sha not in heads or state in {"closed", "locked"}:
                continue
            link = str(mr.get("web_url") or "")
            matches_host = same_delivery_host(link, host)
            if ipv6_host or (approved_addresses and not matches_host):
                try:
                    from hhcortex.domain.mr import gongfeng_mr_url

                    link = gongfeng_mr_url("gitlab:" + host + "/" + repo, int(mr.get("iid") or 0))
                except Exception:
                    link = f"https://{host}/{repo}/-/merge_requests/{mr.get('iid')}"
                matches_host = same_delivery_host(link, host)
            if not matches_host:
                continue
            out.append(
                WorkspacePull(
                    number=int(mr.get("iid") or 0),
                    url=link,
                    title=str(mr.get("title") or ""),
                    body=str(mr.get("description") or ""),
                    state=state,
                    merged_at=mr.get("merged_at"),
                    created_at=mr.get("created_at"),
                    head_sha=sha,
                    base_ref=str(mr.get("target_branch") or ""),
                    merge_request=True,
                )
            )
    return out


class AssistantWorkspaceMrMixin:
    """Workspace delivery MR helpers attached to AssistantHandlers."""

    async def workspace_checkouts(self, ctx: Any, run: Any) -> list[Any]:
        engine = getattr(self, "engine", None)
        if engine is None:
            return []
        runner_id = ""
        for name in ("run_execution_runner", "RunExecutionRunner"):
            fn = getattr(engine, name, None)
            if callable(fn):
                runner_id = str(await gh.await_maybe(fn(run)) or "")
                break
        if runner_id:
            controls = getattr(self, "runner_controls", None)
            if controls is None:
                raise RuntimeError("remote workspace channel is not configured")
            requester = getattr(controls, "request_workspace", None) or getattr(
                controls, "requestWorkspace", None
            )
            if not callable(requester):
                raise RuntimeError("remote workspace channel is not configured")
            execution = _get(run, "execution_context", "ExecutionContext", default=None)
            request = {
                "runId": _get(run, "workspace_run_id", "WorkspaceRunID", default="") or _get(run, "id", "ID", default=""),
                "runStatus": _get(run, "status", "Status", default=""),
                "workspaceLayout": _get(execution, "runner_workspace_layout", "RunnerWorkspaceLayout", default=""),
                "operation": "checkouts",
            }
            response = await gh.await_maybe(requester(ctx, runner_id, request))
            err = str(_get(response, "error", "Error", default="") or "")
            if err:
                raise RuntimeError(err)
            payload = _get(response, "payload", "Payload", default=b"")
            if isinstance(payload, (bytes, bytearray)):
                payload = bytes(payload).decode("utf-8", errors="replace")
            elif not isinstance(payload, str):
                payload = json.dumps(payload, ensure_ascii=False)
            data = json.loads(payload or "{}")
            return list(data.get("checkouts") or [])
        root = ""
        reason = ""
        local_fn = getattr(engine, "local_run_workspace", None) or getattr(engine, "LocalRunWorkspace", None)
        if callable(local_fn):
            result = await gh.await_maybe(local_fn(run))
            if isinstance(result, tuple) and len(result) == 2:
                root, reason = str(result[0] or ""), str(result[1] or "")
        if reason:
            raise RuntimeError(reason)
        try:
            from hhcortex.gitwork import checkouts

            return list(await gh.await_maybe(checkouts(ctx, root)) or [])
        except Exception as exc:
            raise RuntimeError(str(exc)) from exc

    async def register_turn_deliveries(self, ctx: Any, session: Any) -> str:
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        project_id = str(_get(session, "project_id", "ProjectID", default="") or "")
        run_id = str(_get(session, "run_id", "RunID", default="") or "")
        if not project_id or run_id or getattr(self, "engine", None) is None:
            return ""
        hosts_fn = getattr(session, "requested_git_hosts", None) or getattr(session, "requestedGitHosts", None)
        hosts = hosts_fn() if callable(hosts_fn) else {}
        if not hosts:
            return ""
        workspace_run = str(_get(session, "workspace_run_id", "workspaceRunID", default="") or "")
        runs = getattr(store, "runs", None)
        run = None
        if runs is not None and workspace_run:
            for name in ("run_state", "RunState", "run"):
                fn = getattr(runs, name, None)
                if callable(fn):
                    run = await gh.await_maybe(fn(workspace_run))
                    break
        execution = _get(run, "execution_context", "ExecutionContext", default=None) if run is not None else None
        if (
            run is None
            or str(_get(execution, "project_id", "ProjectID", default="")) != project_id
            or (
                not _is_workspace(run)
                and not str(_get(execution, "issue_id", "IssueID", default="") or "")
            )
        ):
            return ""
        try:
            checkouts = await self.workspace_checkouts(ctx, run)
        except Exception:
            return ""
        heads: set[str] = set()
        repos: dict[str, list[str]] = {}
        count = 0
        for checkout in checkouts:
            for head in list(_get(checkout, "heads", "Heads", default=[]) or []):
                heads.add(str(head))
            for remote in list(_get(checkout, "remotes", "Remotes", default=[]) or []):
                host, path, ok = remote_repository(str(remote))
                if not ok or count >= TURN_DELIVERY_REPO_MAX or path in repos.get(host, []):
                    continue
                platform = hosts.get(host) if isinstance(hosts, dict) else ""
                if platform in {"github", "gitlab"}:
                    repos.setdefault(host, []).append(path)
                    count += 1
        if not heads or not repos:
            return ""
        pulls: list[WorkspacePull] = []
        created_at = _get(run, "created_at", "CreatedAt", default=None)
        since = _parse_datetime(created_at) or dt.datetime.now(dt.UTC)
        for host in sorted_keys(repos):
            cred = None
            cred_fn = getattr(store, "git_http_credential_for_host", None) or getattr(
                store, "GitHTTPCredentialForHost", None
            )
            if callable(cred_fn):
                cred = await gh.await_maybe(cred_fn(ctx, int(_get(session, "user_id", "UserID", default=0) or 0), host))
            if cred is None or not str(_cred_field(cred, "token", "Token", default="") or ""):
                continue
            platform = str(_cred_field(cred, "platform", "Platform", default="") or "")
            try:
                if platform == "gitlab":
                    found = await workspace_merge_requests(self, None, cred, repos[host], heads, since)
                else:
                    found = await workspace_pulls(None, cred, repos[host], heads, since)
            except Exception:
                continue
            pulls.extend(found)
        if not pulls:
            return ""
        gateway = self
        try:
            fresh: list[WorkspacePull] = []
            states_fn = getattr(store, "mr_delivery_states_map", None) or getattr(store, "MRDeliveryStatesMap", None)
            for pull in pulls:
                if not _parse_delivery_url(pull.url)[3]:
                    continue
                if callable(states_fn):
                    states = await gh.await_maybe(states_fn([]))
                    if states:
                        continue
                fresh.append(pull)
            if not fresh:
                return ""
            linker = getattr(gateway, "link_conversation_requirement", None) or getattr(
                gateway, "linkConversationRequirement", None
            )
            issue = None
            created = False
            if callable(linker):
                requirement = {
                    "title": str(fresh[0].title or "").strip(),
                    "description": str(fresh[0].body or "").strip(),
                }
                result = await gh.await_maybe(linker(session, run, requirement, True))
                if isinstance(result, tuple) and len(result) >= 3:
                    issue, created = result[0], bool(result[1])
            if issue is None or not _get(issue, "id", "ID", default=""):
                return ""
            mrs = [
                DeliveredMR(
                    url=pull.url,
                    target_branch=pull.base_ref,
                    registered_by=int(_get(session, "user_id", "UserID", default=0) or 0),
                )
                for pull in fresh
            ]
            recorder = getattr(gateway, "record_conversation_mrs", None) or getattr(
                gateway, "recordConversationMRs", None
            )
            if callable(recorder):
                await gh.await_maybe(recorder(_get(issue, "id", "ID", default=""), mrs, []))
            links = "、".join(pull.link() for pull in fresh)
            issue_id = _get(issue, "id", "ID", default="")
            title = _truncate_runes(str(_get(issue, "title", "Title", default="") or ""), 60)
            if created:
                return f"已新建需求 {issue_id}「{title}」并登记 {links}，合入后需求自动完成。"
            return f"已把 {links} 登记到需求 {issue_id}「{title}」，合入后需求自动完成。"
        except Exception:
            return ""


def _is_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_workspace

        return bool(run_is_workspace(run))
    except Exception:
        return str(_get(run, "kind", "Kind", default="")) in {"workspace", "conversation_workspace"}


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""


__all__ = [
    "GITHUB_API_BASE",
    "TURN_DELIVERY_PULLS_MAX",
    "TURN_DELIVERY_REPO_MAX",
    "TURN_DELIVERY_TIMEOUT",
    "AssistantWorkspaceMrMixin",
    "DeliveredMR",
    "WorkspacePull",
    "git_host_get",
    "github_api_base",
    "project_repositories",
    "register_routes",
    "remote_repository",
    "same_delivery_host",
    "sorted_keys",
    "without_url_userinfo",
    "workspace_merge_requests",
    "workspace_pulls",
]