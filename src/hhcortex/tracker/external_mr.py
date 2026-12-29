"""External Git host delivery refresh (GitHub Enterprise PRs, GitLab MRs)."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

import httpx

from hhcortex.domain import constants
from hhcortex.domain import mr as domain_mr
from hhcortex.domain.project import parse_repository_url
from hhcortex.domain.user import api_auth_header, api_base
from hhcortex.gofmt import go_quote

from .github import decode_github_pull
from .merge_mr import (
    DecodeError,
    TrackerError,
    decode_go_str,
    decode_go_time,
    lookup_json_key,
    normalize_mr_state,
    store_call,
    store_call_optional,
    strict_json_loads,
    unpack_found,
    utcnow,
)


@dataclass
class _GitLabMR:
    state: str = ""
    target_branch: str = ""
    merged_at: object = None


def _decode_gitlab_mr(value) -> _GitLabMR:
    if value is None:
        return _GitLabMR()
    if not isinstance(value, dict):
        raise DecodeError("cannot unmarshal value into GitLab MR")
    present, raw = lookup_json_key(value, "state", "State")
    state = decode_go_str(raw) if present else ""
    present, raw = lookup_json_key(value, "target_branch", "TargetBranch")
    target_branch = decode_go_str(raw) if present else ""
    present, raw = lookup_json_key(value, "merged_at", "MergedAt")
    merged_at = decode_go_time(raw) if present else None
    return _GitLabMR(state=state, target_branch=target_branch, merged_at=merged_at)


class ExternalMRMixin:
    async def refresh_external_delivery(self, store, row):
        platform, host, path, valid = domain_mr.external_mr_project(row.mr_project)
        if (row.mr_project or "").startswith("github:"):
            prefix = row.mr_project.removeprefix("github:")
            info, ok = parse_repository_url("https://github.com/" + prefix)
            if ok and info.project == row.mr_project:
                platform = constants.GitPlatformGitHub
                host = "github.com"
                path = prefix
                valid = True
        if not valid or row.mriid <= 0:
            return False, TrackerError(f"invalid MR project {go_quote(row.mr_project)}")
        if row.registered_by <= 0:
            return False, None
        found_store, result = await store_call_optional(
            self.project_auth,
            "git_http_credential_for_host",
            row.registered_by,
            host,
        )
        if not found_store:
            return False, None
        credential, found = unpack_found(result)
        if not found or credential is None or (credential.token or "") == "":
            return False, None
        if credential.platform != platform:
            return False, None

        async def lookup(target: str):
            try:
                return await store_call(store, "platform_git_https_addresses", target)
            except AttributeError:
                return None

        state = ""
        target = ""
        merged_at = None
        try:
            if platform == constants.GitPlatformGitLab:
                suffix = (
                    "/projects/"
                    + quote(path, safe="")
                    + "/merge_requests/"
                    + str(row.mriid)
                )
                mr_row = await self.git_host_get(lookup, credential, suffix, _decode_gitlab_mr)
                mr_state = mr_row.state
                if mr_state == "locked":
                    mr_state = "opened"
                state = normalize_mr_state(mr_state)
                target = mr_row.target_branch
                if mr_row.merged_at is not None and state == "merged":
                    merged_at = mr_row.merged_at
            else:
                suffix = "/repos/" + path + "/pulls/" + str(row.mriid)
                pull = await self.git_host_get(lookup, credential, suffix, decode_github_pull)
                delivery = pull.delivery(row.mr_project)
                state = delivery.gongfeng_state
                target = delivery.target_branch
                merged_at = pull.merged_at_utc()
        except Exception as exc:
            return False, exc
        if state == "":
            return False, TrackerError(
                f"{host} returned no state for {row.mr_project}!{row.mriid}"
            )
        try:
            await store_call(
                store,
                "update_mr_delivery_state",
                row.mr_project,
                row.mriid,
                state,
                target,
                merged_at,
                utcnow(),
            )
        except Exception as exc:
            return True, exc
        return True, None

    async def git_host_get(self, lookup, cred, path: str, decode):
        base = api_base(cred)
        client = None
        ephemeral = False
        git_host_factory = getattr(self, "git_host_http_factory", None)
        if git_host_factory is None:
            git_host_factory = getattr(self, "_git_host_http_factory", None)
        github_factory = getattr(self, "github_http_factory", None)
        if github_factory is None:
            github_factory = getattr(self, "_github_http_factory", None)
        github_override = (
            cred.host == "github.com" and getattr(self, "github_api_base", "") != ""
        )
        use_override = False
        if github_override:
            base = self.github_api_base
            use_override = True
        if getattr(self, "git_host_api_base", "") != "":
            base = self.git_host_api_base
            use_override = True
        if base == "":
            raise TrackerError(f"{cred.host} has no API the platform can call")
        if use_override:
            factory = github_factory if github_override else git_host_factory
            prebuilt = getattr(self, "github_http", None) if github_override else None
            if prebuilt is not None:
                client = prebuilt
            elif factory is not None:
                client = factory()
                ephemeral = True
            else:
                client = httpx.AsyncClient(
                    timeout=30.0, follow_redirects=False, trust_env=False
                )
                ephemeral = True
        else:
            try:
                from hhcortex.gitegress import Client as egress_client
            except ImportError:
                egress_client = None
            if egress_client is not None:
                client = egress_client(lookup)
                ephemeral = True
            else:
                client = httpx.AsyncClient(
                    timeout=30.0, follow_redirects=False, trust_env=False
                )
                ephemeral = True
        headers: dict[str, str] = {}
        header_name, header_value = api_auth_header(cred)
        if header_name:
            headers[header_name] = header_value
        if cred.platform == constants.GitPlatformGitHub:
            headers["Accept"] = "application/vnd.github+json"
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        try:
            try:
                response = await client.get(base + path, headers=headers)
            except Exception as exc:
                raise TrackerError(f"{cred.host} request failed: {exc}") from exc
            if response.status_code < 200 or response.status_code >= 300:
                raise TrackerError(
                    f"{cred.host} returned HTTP {response.status_code}; "
                    "check the registering user's Git access token for this host"
                )
            content = response.content[: 4 << 20]
            try:
                doc = strict_json_loads(content.decode("utf-8"))
            except Exception as exc:
                raise TrackerError(str(exc)) from exc
            try:
                return decode(doc)
            except TrackerError:
                raise
            except Exception as exc:
                raise TrackerError(str(exc)) from exc
        finally:
            if ephemeral and client is not None:
                aclose = getattr(client, "aclose", None)
                if callable(aclose):
                    await aclose()


__all__ = ["ExternalMRMixin"]