"""Shared fixtures for tracker tests."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable

import httpx

from hhcortex.domain import models
from hhcortex.tracker import MCPClient


class MemIssueStore:
    """In-memory store with issue-store semantics."""

    def __init__(
        self,
        *,
        issues: dict[str, models.Issue] | None = None,
        repositories: dict[str, models.Repository] | None = None,
        projects: dict[str, models.Project] | None = None,
        users: list[models.User] | None = None,
    ) -> None:
        self._issues = issues or {}
        self._repositories = repositories or {}
        self._projects = projects or {}
        self._users = users or []

    def issues(self) -> list[models.Issue]:
        return list(self._issues.values())

    def issue(self, issue_id: str) -> models.Issue | None:
        return self._issues.get(issue_id)

    def repositories(self) -> list[models.Repository]:
        return list(self._repositories.values())

    def repository(self, repository_id: str) -> models.Repository | None:
        return self._repositories.get(repository_id)

    def projects(self) -> list[models.Project]:
        return list(self._projects.values())

    def project(self, project_id: str) -> models.Project | None:
        return self._projects.get(project_id)

    def users(self) -> list[models.User]:
        return list(self._users)

    def user_by_login_name(self, login_name: str) -> models.User | None:
        login_name = (login_name or "").strip()
        if login_name == "":
            return None
        for user in self._users:
            if user.login_name.casefold() == login_name.casefold():
                return user
        return None

    def put_issue(self, value: models.Issue) -> None:
        self._issues[value.id] = copy.deepcopy(value)

    def put_issue_with_copied_images(self, value: models.Issue, previous_id: str) -> None:
        self.put_issue(value)

    def put_synced_issue(self, value: models.Issue) -> None:
        value = copy.deepcopy(value)
        old = self._issues.get(value.id)
        if old is not None:
            value.status = old.status
            value.close_source = old.close_source
            value.automation_state = old.automation_state
        self._issues[value.id] = value

    def delete_issue(self, issue_id: str) -> None:
        self._issues.pop(issue_id, None)

    def put_sync_config(self, cfg) -> None:
        self._sync_config = copy.deepcopy(cfg)

    def sync_config(self):
        return getattr(self, "_sync_config", models.SyncConfig())


class ProjectAuthFixture:
    """In-memory project-auth fixture."""

    def __init__(
        self,
        *,
        credentials: dict[int, dict[str, models.GitHTTPCredentialSecret]] | None = None,
        projects: dict[str, models.Project] | None = None,
        users: dict[int, models.User] | None = None,
        servers: list[models.MCPServerDefinition] | None = None,
        repos: list[models.Repository] | None = None,
    ) -> None:
        self.credentials = credentials or {}
        self._projects = projects or {}
        self._users = users or {}
        self._servers = servers or []
        self.repos = repos or []

    def projects(self) -> list[models.Project]:
        return list(self._projects.values())

    def project(self, project_id: str) -> models.Project | None:
        return self._projects.get(project_id)

    def repositories(self) -> list[models.Repository]:
        return list(self.repos)

    def user(self, user_id: int) -> models.User | None:
        return self._users.get(user_id)

    def users(self) -> list[models.User]:
        return list(self._users.values())

    def user_by_login_name(self, name: str) -> models.User | None:
        for user in self._users.values():
            if user.login_name.casefold() == (name or "").casefold():
                return user
        return None

    def mcp_servers(self) -> list[models.MCPServerDefinition]:
        return list(self._servers)

    def git_http_credential_for_host(
        self, user_id: int, host: str
    ) -> models.GitHTTPCredentialSecret | None:
        return (self.credentials.get(user_id) or {}).get(host)


class FakeMRDeliveryStore:
    """In-memory store with MR delivery semantics."""

    def __init__(self) -> None:
        self.discover_err: Exception | None = None
        self.repos: list[models.Repository] = []
        self.ensured: list[tuple[str, int, str]] = []
        self.pending: list[models.MRDeliveryState] = []
        self.updates: list[tuple[str, int, str, str, object, object]] = []

    def platform_git_https_addresses(self, target: str):
        return None

    def discover_mr_delivery_states_from_artifacts(self) -> None:
        if self.discover_err is not None:
            raise self.discover_err

    def mr_delivery_states_needing_refresh(self, _stale_before):
        return list(self.pending)

    def update_mr_delivery_state(
        self,
        project: str,
        iid: int,
        state: str,
        target_branch: str,
        merged_at,
        checked_at,
    ) -> None:
        self.updates.append(
            (project, iid, state, target_branch, merged_at, checked_at)
        )

    def reconcile_merged_mr_deliveries(self) -> None:
        return None

    def reconcile_completed_deliveries(self) -> None:
        return None

    def reconcile_unlinked_delivery_mrs(self) -> None:
        return None

    def reconcile_delivery_mr_states(self) -> None:
        return None

    def repositories(self) -> list[models.Repository]:
        return list(self.repos)

    def merged_work_mrs(self, project: str):
        return None

    def apply_default_branch_landing(
        self, issue_id: str, mr_url: str, landed: bool
    ) -> None:
        return None

    def ensure_mr_delivery_state(
        self, project: str, iid: int, _url: str, issue_id: str
    ) -> None:
        self.ensured.append((project, iid, issue_id))


class LandingStore(FakeMRDeliveryStore):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[models.MRDeliveryState] = []
        self.landings: list[bool] = []
        self.rows_err: Exception | None = None

    def merged_work_mrs(self, project: str):
        if self.rows_err is not None:
            raise self.rows_err
        return list(self.rows)

    def apply_default_branch_landing(
        self, issue_id: str, mr_url: str, landed: bool
    ) -> None:
        self.landings.append(landed)


class MCPGateway:
    """Mock Streamable HTTP MCP gateway built on httpx.MockTransport."""

    def __init__(self, respond: Callable[[str, dict], str]) -> None:
        self.respond = respond
        self.calls: list[tuple[str, dict]] = []
        self.methods: list[str] = []

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(405)
            payload = json.loads(request.content.decode("utf-8"))
            method = payload.get("method", "")
            self.methods.append(method)
            request_id = payload.get("id", 0)
            if method == "initialize":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json={
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {},
                            "serverInfo": {"name": "mock", "version": "1"},
                        },
                    },
                )
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/call":
                params = payload.get("params") or {}
                name = params.get("name", "")
                args = params.get("arguments") or {}
                self.calls.append((name, args))
                text = self.respond(name, args)
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json={
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "content": [{"type": "text", "text": text}]
                        },
                    },
                )
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": f"unexpected method {method}"},
                },
            )

        return httpx.MockTransport(handler)

    def client(self, headers: dict[str, str] | None = None) -> MCPClient:
        return MCPClient("http://mcp.test/rpc", headers).with_transport(self.transport())