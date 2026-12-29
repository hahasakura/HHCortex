"""GitHub pull request and issue synchronization."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from hhcortex.domain import models as domain_models
from hhcortex.domain import mr as domain_mr
from hhcortex.domain.project import parse_repository_url

from .merge_mr import (
    ERR_NO_OPEN_MR,
    DecodeError,
    TrackerError,
    auth_project,
    auth_repositories,
    decode_go_bool,
    decode_go_int,
    decode_go_str,
    decode_go_time,
    lookup_json_key,
    store_call,
    store_call_optional,
    store_found,
    strict_json_loads,
    unpack_found,
    utcnow,
)


@dataclass
class GitHubPull:
    number: int = 0
    url: str = ""
    state: str = ""
    merged: bool = False
    merged_at: object = None
    head_ref: str = ""
    head_sha: str = ""
    base_ref: str = ""

    def merged_(self) -> bool:
        return self.merged or self.merged_at is not None

    def ref(self) -> str:
        return f"#{self.number}"

    def delivery(self, project: str) -> domain_models.DeliveryMR:
        state = "opened"
        if self.merged_():
            state = "merged"
        elif self.state == "closed":
            state = "closed"
        return domain_models.DeliveryMR(
            project=project,
            iid=self.number,
            url=domain_mr.gongfeng_mr_url(project, self.number),
            state=state,
            gongfeng_state=state,
            target_branch=self.base_ref,
        )

    def merged_at_utc(self):
        return self.merged_at


def decode_github_pull(value, base: GitHubPull | None = None) -> GitHubPull:
    """Decode a GitHub pull request by merging into existing values."""
    if base is None:
        out = GitHubPull()
    else:
        out = dataclasses.replace(base)
    if value is None:
        return out
    if not isinstance(value, dict):
        raise DecodeError("cannot unmarshal value into githubPull")
    present, raw = lookup_json_key(value, "number", "Number")
    if present and raw is not None:
        out.number = decode_go_int(raw)
    present, raw = lookup_json_key(value, "html_url", "URL")
    if present and raw is not None:
        out.url = decode_go_str(raw)
    present, raw = lookup_json_key(value, "state", "State")
    if present and raw is not None:
        out.state = decode_go_str(raw)
    present, raw = lookup_json_key(value, "merged", "Merged")
    if present and raw is not None:
        out.merged = decode_go_bool(raw)
    present, raw = lookup_json_key(value, "merged_at", "MergedAt")
    if present:
        if raw is None:
            out.merged_at = None
        else:
            out.merged_at = decode_go_time(raw)
    present, raw = lookup_json_key(value, "head", "Head")
    if present and raw is not None:
        if not isinstance(raw, dict):
            raise DecodeError("cannot unmarshal value into githubPull.head")
        found, ref = lookup_json_key(raw, "ref", "Ref")
        if found and ref is not None:
            out.head_ref = decode_go_str(ref)
        found, sha = lookup_json_key(raw, "sha", "SHA")
        if found and sha is not None:
            out.head_sha = decode_go_str(sha)
    present, raw = lookup_json_key(value, "base", "Base")
    if present and raw is not None:
        if not isinstance(raw, dict):
            raise DecodeError("cannot unmarshal value into githubPull.base")
        found, ref = lookup_json_key(raw, "ref", "Ref")
        if found and ref is not None:
            out.base_ref = decode_go_str(ref)
    return out


def decode_github_pull_list(value) -> list[GitHubPull]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise DecodeError("cannot unmarshal value into []githubPull")
    return [decode_github_pull(item) for item in value]


@dataclass
class _GitHubIssueItem:
    id: int = 0
    number: int = 0
    title: str = ""
    body: str = ""
    state: str = ""
    url: str = ""
    created_at: object = None
    has_pull_request: bool = False


def decode_github_issue_item(value) -> _GitHubIssueItem:
    if value is None:
        return _GitHubIssueItem()
    if not isinstance(value, dict):
        raise DecodeError("cannot unmarshal value into githubIssue")
    present, raw = lookup_json_key(value, "id", "ID")
    item_id = decode_go_int(raw) if present else 0
    present, raw = lookup_json_key(value, "number", "Number")
    number = decode_go_int(raw) if present else 0
    present, raw = lookup_json_key(value, "title", "Title")
    title = decode_go_str(raw) if present else ""
    present, raw = lookup_json_key(value, "body", "Body")
    body = decode_go_str(raw) if present else ""
    present, raw = lookup_json_key(value, "state", "State")
    state = decode_go_str(raw) if present else ""
    present, raw = lookup_json_key(value, "html_url", "URL")
    url = decode_go_str(raw) if present else ""
    present, raw = lookup_json_key(value, "created_at", "CreatedAt")
    created_at = decode_go_time(raw) if present else None
    present, _raw = lookup_json_key(value, "pull_request", "PullRequest")
    return _GitHubIssueItem(
        id=item_id,
        number=number,
        title=title,
        body=body,
        state=state,
        url=url,
        created_at=created_at,
        has_pull_request=present,
    )


def decode_github_issue_list(value) -> list[_GitHubIssueItem]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise DecodeError("cannot unmarshal value into []githubIssue")
    return [decode_github_issue_item(item) for item in value]


def _decode_merge_result(value) -> bool:
    if value is None:
        return False
    if not isinstance(value, dict):
        raise DecodeError("cannot unmarshal value into merge result")
    present, raw = lookup_json_key(value, "merged", "Merged")
    if present and raw is not None:
        return decode_go_bool(raw)
    return False


def decode_github_pulls_into(pulls, project: str, branch: str, target: str):
    out: list[domain_models.DeliveryMR] = []
    for pull in pulls:
        if pull.head_ref != branch or pull.base_ref != target:
            continue
        item = pull.delivery(project)
        item.head_sha = (pull.head_sha or "").strip()
        out.append(item)
    return out


def github_pulls_into(pulls, project: str, branch: str, target: str):
    return decode_github_pulls_into(pulls, project, branch, target)


def github_body_hash(body: str) -> str:
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


class GitHubClient:
    """Small GitHub REST client."""

    def __init__(
        self,
        base: str,
        path: str,
        token: str = "",
        *,
        http: httpx.AsyncClient | None = None,
        http_factory=None,
    ) -> None:
        self.base = base
        self.path = path
        self.token = token
        self.http = http
        self.http_factory = http_factory

    async def request(self, method: str, suffix: str, input_data=None, decode=None):
        body = None
        if input_data is not None:
            body = json.dumps(
                input_data, separators=(",", ":"), sort_keys=True, ensure_ascii=False
            ).encode("utf-8")
        url = self.base + "/repos/" + self.path + suffix
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        }
        if self.token != "":
            headers["Authorization"] = "Bearer " + self.token
        client = self.http
        ephemeral = False
        if client is None and self.http_factory is not None:
            client = self.http_factory()
            ephemeral = True
        if client is None:
            client = httpx.AsyncClient(timeout=30.0, follow_redirects=False, trust_env=False)
            ephemeral = True
        try:
            try:
                response = await client.request(method, url, headers=headers, content=body)
            except Exception as exc:
                raise TrackerError("GitHub request failed") from exc
            if response.status_code < 200 or response.status_code >= 300:
                raise TrackerError(
                    f"GitHub returned HTTP {response.status_code}; "
                    "check the project owner's Git token and repository permissions"
                )
            content = response.content
            if decode is None:
                return None
            limited = content[: 8 << 20]
            try:
                doc = strict_json_loads(limited.decode("utf-8"))
            except Exception as exc:
                raise TrackerError(str(exc)) from exc
            return decode(doc)
        finally:
            if ephemeral and client is not None:
                aclose = getattr(client, "aclose", None)
                if callable(aclose):
                    await aclose()

    async def list_pulls(self, branch: str, target: str) -> list[GitHubPull]:
        owner = self.path.split("/")[0]
        params = {
            "direction": "desc",
            "head": owner + ":" + branch,
            "per_page": "100",
            "sort": "updated",
            "state": "all",
        }
        if target != "":
            params["base"] = target
        query = urlencode(sorted(params.items()))
        return await self.request(
            "GET", "/pulls?" + query, None, decode_github_pull_list
        )

    async def find_pull(self, branch: str, target: str) -> tuple[GitHubPull, bool]:
        pulls = await self.list_pulls(branch, target)
        for pull in pulls:
            if pull.head_ref == branch and (target == "" or pull.base_ref == target):
                return pull, True
        return GitHubPull(), False

    async def get_pull(self, number: int) -> GitHubPull:
        return await self.request(
            "GET", f"/pulls/{number}", None, decode_github_pull
        )


class GitHubMixin:
    """GitHub methods mixed into Service."""

    async def github_client(self, project: str) -> GitHubClient:
        path = (project or "").removeprefix("github:")
        info, ok = parse_repository_url("https://github.com/" + path)
        if not ok or info.project != project:
            raise TrackerError("invalid GitHub repository")
        token = ""
        if self.project_auth is not None:
            for repo in await auth_repositories(self.project_auth):
                if repo.provider != "github" or repo.gongfeng_project_id != project:
                    continue
                owner, found = await auth_project(self.project_auth, repo.project_id)
                if found and owner is not None:
                    token = await self.github_token_for_user(owner.owner_id)
                break
        base = self.github_api_base or "https://api.github.com"
        factory = getattr(self, "github_http_factory", None)
        if factory is None:
            factory = getattr(self, "_github_http_factory", None)
        return GitHubClient(
            base,
            path,
            token,
            http=getattr(self, "github_http", None),
            http_factory=factory,
        )

    async def github_token_for_user(self, user_id: int) -> str:
        found, result = await store_call_optional(
            self.project_auth,
            "git_http_credential_for_host",
            user_id,
            "github.com",
        )
        if not found:
            return ""
        credential, ok = unpack_found(result)
        if ok and credential is not None:
            return credential.token or ""
        return ""

    async def github_client_for_run(
        self, project: str, local_project_id: str, git_token: str
    ) -> tuple[GitHubClient, str]:
        client = await self.github_client(project)
        token = (git_token or "").strip()
        if token != "":
            client.token = token
            return client, "本轮责任人的 Git Token"
        local = (local_project_id or "").strip()
        if self.project_auth is None or local == "":
            return client, "首个绑定该仓库的项目 Owner 的 Git Token"
        for repo in await auth_repositories(self.project_auth):
            if (
                repo.provider != "github"
                or repo.gongfeng_project_id != project
                or repo.project_id != local
            ):
                continue
            client.token = ""
            project_row, found = await auth_project(self.project_auth, local)
            if found and project_row is not None:
                client.token = await self.github_token_for_user(project_row.owner_id)
            return client, f"项目 {local} Owner 的 Git Token"
        return client, "首个绑定该仓库的项目 Owner 的 Git Token"

    async def github_find_branch(self, project: str, branch: str):
        client = await self.github_client(project)
        pull, found = await client.find_pull(branch, "")
        if not found:
            return domain_models.DeliveryMR(), False
        return pull.delivery(project), True

    async def github_merge_branch(
        self,
        project: str,
        branch: str,
        target: str,
        title: str,
        description: str,
    ) -> str:
        if branch == "":
            raise TrackerError("source branch is required")
        if branch == target:
            return ""
        client = await self.github_client(project)
        pull, found = await client.find_pull(branch, target)
        if found and pull.merged_():
            return pull.ref()
        if not found or pull.state == "closed":
            if target == "":
                raise TrackerError(ERR_NO_OPEN_MR)
            if title == "":
                title = f"HHCortex: {branch} → {target}"
            pull = await client.request(
                "POST",
                "/pulls",
                {
                    "head": branch,
                    "base": target,
                    "title": title,
                    "body": description,
                },
                lambda doc: decode_github_pull(doc, pull),
            )
        merged = await client.request(
            "PUT",
            f"/pulls/{pull.number}/merge",
            {"merge_method": "merge", "sha": pull.head_sha},
            _decode_merge_result,
        )
        if not merged:
            raise TrackerError(f"GitHub did not merge pull request #{pull.number}")
        return pull.ref()

    async def pull_github_issues(self, store, repo) -> int:
        from .service import apply_existing_issue, gongfeng_state_to_status

        client, _ = await self.github_client_for_run(
            repo.gongfeng_project_id, repo.project_id, ""
        )
        count = 0
        try:
            for page in range(1, 101):
                items = await client.request(
                    "GET",
                    f"/issues?state=all&per_page=100&page={page}",
                    None,
                    decode_github_issue_list,
                )
                for item in items:
                    if item.has_pull_request:
                        continue
                    issue_id = f"gh-{repo.id}-{item.number}"
                    now = utcnow()
                    status = gongfeng_state_to_status(item.state)
                    issue = domain_models.Issue(
                        id=issue_id,
                        number=item.number,
                        project_id=repo.project_id,
                        repository_id=repo.id,
                        base_branch=repo.default_branch,
                        kind="issue",
                        title=item.title,
                        description=item.body,
                        priority="medium",
                        source="github",
                        status=status,
                        created_at=item.created_at,
                        updated_at=now,
                        external_ref=domain_models.ExternalRef(
                            source="github",
                            external_id=str(item.id),
                            external_iid=item.number,
                            external_url=item.url,
                            external_state=item.state,
                            external_type="issue",
                            synced_at=now,
                            source_content_hash=github_body_hash(item.body),
                        ),
                    )
                    if item.state == "open":
                        issue.status = "todo"
                    if item.state == "closed":
                        issue.close_source = "external"
                    old, found = await store_found(store, "issue", issue_id)
                    if found and old is not None:
                        apply_existing_issue(issue, old)
                        if old.clarification.status != "" or (
                            old.external_ref is not None
                            and github_body_hash(old.description)
                            != old.external_ref.source_content_hash
                        ):
                            issue.description = old.description
                    await store_call(store, "put_issue", issue)
                    count += 1
                if len(items) < 100:
                    return count
            error = TrackerError(
                "GitHub import exceeded 100 pages; narrow the repository scope"
            )
            error.count = count  # type: ignore[attr-defined]
            raise error
        except TrackerError as exc:
            if not hasattr(exc, "count"):
                exc.count = count  # type: ignore[attr-defined]
            raise

    async def refresh_github_delivery(self, store, project: str, number: int) -> None:
        client = await self.github_client(project)
        pull = await client.get_pull(number)
        delivery = pull.delivery(project)
        await store_call(
            store,
            "update_mr_delivery_state",
            project,
            number,
            delivery.gongfeng_state,
            delivery.target_branch,
            pull.merged_at_utc(),
            utcnow(),
        )


__all__ = [
    "GitHubClient",
    "GitHubMixin",
    "GitHubPull",
    "decode_github_issue_item",
    "decode_github_issue_list",
    "decode_github_pull",
    "decode_github_pull_list",
    "decode_github_pulls_into",
    "github_body_hash",
    "github_pulls_into",
]