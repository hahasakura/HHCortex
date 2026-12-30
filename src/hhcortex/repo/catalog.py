"""Catalog persistence: agents, rules, skills, MCP servers, executors, sandboxes.

Every writer keeps the same validation copy so API errors stay identical.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import posixpath
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import assets, bot_mentions, constants, knowledge_ref, models, project
from hhcortex.domain import preview as preview_domain
from hhcortex.domain import workflow as workflow_domain
from hhcortex.gofmt import go_quote

from ._db import (
    json_text,
    payload_list,
    payload_one,
    payload_value,
    time_ptr,
    upsert,
    utc_now,
)
from .catalog_files import CatalogFilesMixin
from .conversation_sandbox import ConversationSandboxMixin
from .mcp_batch import MCPServersBatchMixin
from .schedule_jobs import (
    ERR_SCHEDULE_JOB_CHANGED,
    MAX_SCHEDULE_JOB_EXECUTIONS_PER_JOB,
    SCHEDULE_EXECUTION_STATS_RETENTION,
    ScheduleJobsMixin,
)
from .schedule_trigger_config import ProjectTriggerConfigMixin
from .shared_schedules import SharedSchedulesMixin

DEFAULT_SANDBOX_PROFILE_ID = "generic-docker"
GENERIC_DOCKER_SANDBOX_ID = "generic-docker"
SYNC_CONFIG_ID = "default"
MAX_REVISIONS_PER_ENTITY = 20

GENERIC_BACKEND_DELIVERY_WORKFLOW_ID = "generic-backend-delivery"
GENERIC_PRODUCT_DELIVERY_WORKFLOW_ID = "generic-product-delivery"
GENERIC_FRONTEND_DELIVERY_WORKFLOW_ID = "generic-frontend-delivery"
ISSUE_FIX_WORKFLOW_ID = "issue-fix-production"
REQUIREMENT_WORKFLOW_ID = "requirement-development-production"

# Role identifiers used by the stored HHCortex backend template.
GENERIC_AGENT_REQUIREMENT = "hhcortex-requirement"
GENERIC_AGENT_DESIGN = "hhcortex-design"
GENERIC_AGENT_IMPLEMENT = "hhcortex-implement"
GENERIC_AGENT_REVIEW = "hhcortex-review"
GENERIC_AGENT_TEST = "hhcortex-test"
GENERIC_AGENT_MR = "hhcortex-mr"
GENERIC_AGENT_SUMMARY = "hhcortex-summary"

# Requirement keys a generic template may declare.
REQUIREMENT_GONGFENG_GIT_TOKEN = "gongfeng-git-token"
REQUIREMENT_GONGFENG_MCP = "gongfeng-mcp"
REQUIREMENT_TAPD_MCP = "tapd-mcp"

GENERIC_AGENT_PRODUCT_PRD = "product-prd"
GENERIC_AGENT_PRODUCT_DEMO = "product-demo"
GENERIC_AGENT_PRODUCT_HANDOFF = "product-handoff"
GENERIC_AGENT_PRODUCT_ACCEPTANCE = "product-acceptance"
GENERIC_AGENT_PRODUCT_TAPD = "product-tapd"
GENERIC_AGENT_PRODUCT_SUMMARY = "product-summary"

GENERIC_AGENT_FRONTEND_SHAPE = "frontend-shape"
GENERIC_AGENT_FRONTEND_DESIGN = "frontend-design"
GENERIC_AGENT_FRONTEND_BUILD = "frontend-build"
GENERIC_AGENT_FRONTEND_REVIEW = "frontend-review"
GENERIC_AGENT_FRONTEND_VERIFY = "frontend-verify"
GENERIC_AGENT_FRONTEND_MR = "frontend-mr"
GENERIC_AGENT_FRONTEND_ARCHIVE = "frontend-archive"

# Template-owned rule and skill ids.
GENERIC_RULE_CORE = "hhcortex-core"
GENERIC_RULE_BACKEND_PROFILE = "hhcortex-backend-profile"

GENERIC_SKILL_CLARIFY_REQUIREMENTS = "hhcortex-clarify-requirements"
GENERIC_SKILL_BRAINSTORMING = "hhcortex-brainstorming"
GENERIC_SKILL_TECH_DESIGN = "hhcortex-tech-design"
GENERIC_SKILL_WRITING_PLANS = "hhcortex-writing-plans"
GENERIC_SKILL_KNOWLEDGE_DISTILL = "hhcortex-knowledge-distillation"

GENERIC_BACKEND_DOCKERFILE_CONTENT = """FROM node:22-bookworm-slim

ARG CLAUDE_CODE_PACKAGE=@anthropic-ai/claude-code
ARG CODEX_PACKAGE=@openai/codex
ARG CODEBUDDY_PACKAGE=@tencent-ai/codebuddy-code

RUN apt-get update \
    && apt-get install -y --no-install-recommends bash ca-certificates curl gh git jq openssh-client python3 ripgrep \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g "${CLAUDE_CODE_PACKAGE}" "${CODEX_PACKAGE}" \
    && if [ -n "${CODEBUDDY_PACKAGE}" ]; then npm install -g "${CODEBUDDY_PACKAGE}"; fi

RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/* \
    && gcc --version

ARG GO_VERSION=1.22.12
RUN set -eu; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
      amd64) goarch=amd64 ;; \
      arm64) goarch=arm64 ;; \
      *) echo "unsupported arch: $arch" >&2; exit 1 ;; \
    esac; \
    tmp="/tmp/go${GO_VERSION}.linux-${goarch}.tar.gz"; \
    ok=0; \
    for url in \
      "https://mirrors.cloud.tencent.com/go/go${GO_VERSION}.linux-${goarch}.tar.gz" \
      "https://dl.google.com/go/go${GO_VERSION}.linux-${goarch}.tar.gz" \
      "https://go.dev/dl/go${GO_VERSION}.linux-${goarch}.tar.gz?download"; do \
      echo "download $url"; \
      if curl -fL --retry 3 --retry-delay 2 --connect-timeout 20 -o "$tmp" "$url" && gzip -t "$tmp"; then \
        ok=1; \
        break; \
      fi; \
      echo "not a gzip archive, try next: $url" >&2; \
      rm -f "$tmp"; \
    done; \
    if [ "$ok" != 1 ]; then echo "failed to download Go ${GO_VERSION}" >&2; exit 1; fi; \
    tar -C /usr/local -xzf "$tmp"; \
    rm -f "$tmp"; \
    ln -sfn /usr/local/go/bin/go /usr/local/bin/go; \
    ln -sfn /usr/local/go/bin/gofmt /usr/local/bin/gofmt; \
    /usr/local/go/bin/go version

ENV PATH="/usr/local/go/bin:${PATH}" \
    GOROOT=/usr/local/go \
    GOPATH=/go \
    GOCACHE=/go/cache \
    GOMODCACHE=/go/pkg/mod \
    GOPROXY="https://goproxy.cn,direct" \
    GOSUMDB=sum.golang.google.cn \
    GO111MODULE=on \
    GOTOOLCHAIN=auto \
    CGO_ENABLED=1

RUN mkdir -p /workspace /go/pkg/mod /go/cache /go/bin

WORKDIR /workspace

CMD ["sh", "-lc", "trap : TERM INT; sleep infinity & wait"]
"""


def normalize_refs(values: list[str], prefix: str) -> list[str]:
    """Strip the catalog prefix and ``.md`` suffix from referenced asset IDs."""
    out: list[str] = []
    for value in values:
        value = value.removeprefix(prefix)
        value = value.removesuffix(".md")
        out.append(value)
    return out


def built_in_executors() -> list[models.ExecutorDefinition]:
    """The complete user-selectable CLI catalog."""
    return [
        models.ExecutorDefinition(
            id="codebuddy",
            name="CodeBuddy",
            kind="codebuddy",
            binary="codebuddy",
            args=[
                "-p",
                "--output-format",
                "stream-json",
                "--include-partial-messages",
                "-y",
                "--setting-sources",
                "none",
            ],
            protocol="stream-json",
        ),
        models.ExecutorDefinition(
            id="codex",
            name="Codex",
            kind="codex",
            binary="codex",
            args=["exec", "--json", "--sandbox", "workspace-write", "--skip-git-repo-check"],
            protocol="jsonl",
        ),
        models.ExecutorDefinition(
            id="claude",
            name="Claude Code",
            kind="claude-code",
            binary="claude",
            args=["-p", "--output-format", "stream-json", "--permission-mode", "dontAsk"],
            protocol="stream-json",
        ),
        models.ExecutorDefinition(
            id="opencode",
            name="OpenCode",
            kind="opencode",
            binary="opencode",
            protocol="stream-json",
        ),
        models.ExecutorDefinition(
            id="cursor",
            name="Cursor CLI",
            kind="cursor",
            binary="cursor-agent",
            protocol="stream-json",
        ),
        models.ExecutorDefinition(
            id="agy",
            name="Antigravity",
            kind="agy",
            binary="agy",
            protocol="stream-json",
        ),
        models.ExecutorDefinition(
            id="kimi",
            name="Kimi Code",
            kind="kimi",
            binary="kimi",
            protocol="stream-json",
        ),
        models.ExecutorDefinition(id="pi", name="Pi", kind="pi", binary="pi", protocol="stream-json"),
        models.ExecutorDefinition(
            id="dsh",
            name="DeepSeek Harness",
            kind="dsh",
            binary="dsh",
            protocol="stream-json",
        ),
        models.ExecutorDefinition(
            id="zcode",
            name="ZCode",
            kind="zcode",
            binary="zcode",
            protocol="stream-json",
        ),
    ]


def built_in_executor(executor_id: str) -> models.ExecutorDefinition | None:
    wanted = (executor_id or "").strip()
    for executor in built_in_executors():
        if executor.id == wanted:
            return executor
    return None


def built_in_executor_for_kind(kind: str) -> models.ExecutorDefinition | None:
    wanted = (kind or "").strip()
    for executor in built_in_executors():
        if executor.kind == wanted:
            return executor
    return None


def baseline_align_resolver_agent() -> models.AgentDefinition:
    """Shared platform role for scheduled baseline alignment."""
    return models.AgentDefinition(
        id=constants.BaselineAlignAgentID,
        name="基线对齐执行员",
        version=1,
        project_id="platform",
        shared=True,
        description="全平台共享，按默认分支与集成分支差异解决客户分支冲突后写回修改并生成 MR。",
        prompt=(
            "你只解决基线对齐冲突：\n"
            "1. 在当前工作分支执行 git fetch 与 merge 默认分支\n"
            "2. 若遇冲突，理解双方有效实现，让步标准确性优先，选择业务影响较小的一方并提交说明改写\n"
            "3. git add 冲突文件，完成合并提交，提交说明列出冲突文件与取舍\n"
            "4. 需要 push，但不要推默认分支，不要触发项目的 E2E，不要写 fix-plan.md / fix-report.md / review-report.md\n"
            "5. 结束后用几句话说明每个冲突文件的取舍即可"
        ),
        updated_at=utc_now(),
    )


def generic_docker_sandbox() -> models.SandboxProfile:
    """The shared docker profile bound by the generic LOOP."""
    return models.SandboxProfile(
        id=GENERIC_DOCKER_SANDBOX_ID,
        name="通用后端容器沙箱",
        toolchain="Node.js 22、npm、Go 1.22、Python 3、Git、GitHub CLI、GCC",
        project_id="platform",
        shared=True,
        driver=constants.SandboxDriverDocker,
        dockerfile=models.SandboxDockerfile(content=GENERIC_BACKEND_DOCKERFILE_CONTENT),
    )


def is_default_sandbox_id(sandbox_id: str) -> bool:
    return (sandbox_id or "").strip().casefold() == DEFAULT_SANDBOX_PROFILE_ID


def platform_sandbox_owner(project_id: str) -> bool:
    """Stored platform defaults are projectless, including operator overrides."""
    return project_id == ""


def normalize_sandbox_profile(profile: models.SandboxProfile) -> models.SandboxProfile:
    """Keep only what a driver uses; the removed local driver becomes native."""
    profile.driver = (profile.driver or "").strip()
    profile.dockerfile_id = ""
    if profile.driver != constants.SandboxDriverDocker:
        profile.dockerfile = None
        profile.privileged = False
        profile.dependency_cache = False
    if profile.driver in (
        constants.SandboxDriverLocal,
        constants.SandboxDriverNative,
        constants.SandboxDriverSeatbelt,
        constants.SandboxDriverBwrap,
    ):
        profile.driver = constants.SandboxDriverNative
        profile.read_only_root_fs = False
    return profile


def platform_sandbox_profile(profile: models.SandboxProfile) -> models.SandboxProfile:
    """Keep the built-in generic Docker sandbox shared and never expose ``local``."""
    if is_default_sandbox_id(profile.id) and platform_sandbox_owner(profile.project_id):
        profile.id = DEFAULT_SANDBOX_PROFILE_ID
        profile.project_id = "platform"
        profile.shared = True
    if (profile.driver or "").strip() == constants.SandboxDriverLocal:
        profile = normalize_sandbox_profile(profile)
    return profile


def normalize_workflow_definition(
    workflow: models.WorkflowDefinition,
) -> models.WorkflowDefinition:
    """Normalize sandbox selection and legacy command nodes."""
    if workflow.auto_select_sandbox:
        workflow.sandbox_profile_id = ""
    elif not (workflow.sandbox_profile_id or "").strip():
        workflow.sandbox_profile_id = DEFAULT_SANDBOX_PROFILE_ID
    for node in workflow.nodes:
        node.approvers = project.normalize_node_approvers(node.approvers)
        if node.type == "command":
            node.type = "script"
            if not (node.script or "").strip():
                node.script = node.command
        if node.type == "script":
            if not (node.script_language or "").strip():
                node.script_language = "shell"
            node.command = ""
    return workflow


def _clean_path(value: str) -> str:
    """Clean a server-side POSIX path."""
    return posixpath.normpath(value) if value else "."


@dataclass
class GenericTemplate:
    """A project-independent LOOP bundled with the roles it needs."""

    workflow: models.WorkflowDefinition = field(default_factory=models.WorkflowDefinition)
    agents: list[models.AgentDefinition] = field(default_factory=list)
    rules: list[models.RuleDefinition] = field(default_factory=list)
    skills: list[models.SkillDefinition] = field(default_factory=list)


def workflow_content(workflow: models.WorkflowDefinition) -> str:
    """The definition's content without the bookkeeping numbers."""
    value = copy.deepcopy(workflow)
    value.revision, value.published_revision = 0, 0
    value.created_at, value.updated_at = None, None
    return json_text(value)


def workflow_published_revision(workflow: models.WorkflowDefinition) -> int:
    if workflow.published_revision == 0 and workflow.status == "published":
        # Legacy published definitions predate this marker.
        return workflow.revision
    return workflow.published_revision


def workflow_needs_publish(workflow: models.WorkflowDefinition) -> bool:
    return (
        workflow.status != "published"
        or workflow_published_revision(workflow) != workflow.revision
    )


def next_workflow_version(workflow: models.WorkflowDefinition) -> int:
    # Older evaluation copies can carry the source version before publication.
    if workflow.version < 1 or workflow_published_revision(workflow) == 0:
        return 1
    return workflow.version + 1


# --- default LOOP binding ------------------------------------------------


def default_workflow_id(source: str, kind: str) -> str:
    """The production LOOP to bind when an issue has none."""
    if source == "gongfeng" or kind == "issue":
        return ISSUE_FIX_WORKFLOW_ID
    return REQUIREMENT_WORKFLOW_ID


def is_requirement(source: str, kind: str) -> bool:
    """A requirement (delivery) rather than a defect/repair item."""
    return source != "gongfeng" and kind != "issue"


def is_generic_workflow_id(workflow_id: str) -> bool:
    return (workflow_id or "").strip() in (
        GENERIC_BACKEND_DELIVERY_WORKFLOW_ID,
        GENERIC_PRODUCT_DELIVERY_WORKFLOW_ID,
        GENERIC_FRONTEND_DELIVERY_WORKFLOW_ID,
    )


def project_issue_workflow_id(project_id: str) -> str:
    """The conventional per-project defect LOOP id."""
    project_id = (project_id or "").strip()
    if not project_id:
        return ""
    return f"{project_id}-issue-fix"


def bind_default_workflow(
    issue: models.Issue, project_workflow_id: str, project_issue_workflow_id: str
) -> None:
    """Assign the LOOP an issue should run when it has none yet."""
    if issue.source == "gongfeng" and issue.kind == "":
        issue.kind = "issue"
    if issue.workflow_id:
        return
    if is_requirement(issue.source, issue.kind):
        workflow = (project_workflow_id or "").strip()
        if workflow:
            issue.workflow_id = workflow
            return
    elif workflow := (project_issue_workflow_id or "").strip():
        issue.workflow_id = workflow
        return
    elif (workflow := (project_workflow_id or "").strip()) and is_generic_workflow_id(workflow):
        # Projects defaulting to a built-in generic template run their synced
        # Gongfeng issues on it too; production-bound LOOPs keep the default.
        issue.workflow_id = workflow
        return
    issue.workflow_id = default_workflow_id(issue.source, issue.kind)


class CatalogRepo(
    CatalogFilesMixin,
    ScheduleJobsMixin,
    ConversationSandboxMixin,
    SharedSchedulesMixin,
    MCPServersBatchMixin,
    ProjectTriggerConfigMixin,
):
    """CatalogRepo owns agents, rules, skills, MCP servers, sandboxes and executors."""

    def __init__(self, engine: AsyncEngine, *, notifications: object | None = None) -> None:
        self.engine = engine
        self._notifications = notifications
        # The test store pins SQLite to a single connection, so concurrent writers
        # serialize on the engine. SQLite allows one writer anyway; serialize
        # catalog multi-statement transactions in-process to match.
        self._write_lock = asyncio.Lock()

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    @asynccontextmanager
    async def _write_tx(self):
        if self._is_mysql():
            async with self.engine.begin() as conn:
                yield conn
            return
        async with self._write_lock, self.engine.begin() as conn:
            yield conn

    # --- agents -------------------------------------------------------------

    async def agents(self) -> list[models.AgentDefinition]:
        async with self.engine.connect() as conn:
            out = await payload_list(conn, "agents", models.AgentDefinition.from_wire)
        return sorted(out, key=lambda agent: agent.name)

    async def agent(self, agent_id: str) -> models.AgentDefinition | None:
        async with self.engine.connect() as conn:
            return await payload_one(conn, "agents", agent_id, models.AgentDefinition.from_wire)

    async def put_agent(self, value: models.AgentDefinition) -> None:
        async with self._write_tx() as conn:
            await self._put_agent_in_conn(conn, value)

    async def _put_agent_in_conn(self, conn, value: models.AgentDefinition) -> None:
        # Normalization works on a copy and never leaks back to the caller's copy.
        value = copy.deepcopy(value)
        if not (value.id or "").strip() or not (value.name or "").strip():
            raise ValueError("agent id and name are required")
        if value.loop.enabled:
            if value.loop.max_iterations < 1 or value.loop.max_iterations > 12:
                raise ValueError("agent loop maxIterations must be between 1 and 12")
            if value.loop.exit_condition == "":
                value.loop.exit_condition = "all_gates_pass"
        for output in value.artifact_outputs:
            clean = _clean_path((output.path or "").strip())
            if (
                output.name == "" or clean == "." or clean.startswith(("/", "../")) or clean == ".."
            ):
                raise ValueError(f"invalid agent artifact contract {go_quote(output.name)}")
        valid_stages = {"before_execution", "after_execution", "before_publish", "on_failure"}
        for point in value.interventions:
            if point.id == "" or point.name == "" or point.stage not in valid_stages:
                raise ValueError(f"invalid agent intervention point {go_quote(point.id)}")
        valid_hook_events = {
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "Stop",
        }
        hook_ids: set[str] = set()
        for hook in value.hooks:
            hook.id = (hook.id or "").strip()
            hook.name = (hook.name or "").strip()
            hook.event = (hook.event or "").strip()
            hook.language = (hook.language or "").strip().lower()
            hook.script = (hook.script or "").strip()
            if (
                hook.id == ""
                or hook.id == "."
                or hook.id == ".."
                or posixpath.basename(hook.id) != hook.id
                or any(ch in hook.id for ch in (" ", "\\", "/"))
            ):
                raise ValueError(f"invalid agent hook id {go_quote(hook.id)}")
            if hook.id in hook_ids:
                raise ValueError(f"duplicate agent hook {go_quote(hook.id)}")
            hook_ids.add(hook.id)
            if hook.name == "" or hook.event not in valid_hook_events:
                raise ValueError(f"invalid agent hook {go_quote(hook.id)}")
            if hook.language not in ("shell", "python"):
                raise ValueError(f"agent hook {go_quote(hook.id)} has invalid language {go_quote(hook.language)}")
            if hook.script == "":
                raise ValueError(f"agent hook {go_quote(hook.id)} script is required")
            if hook.timeout_sec == 0:
                hook.timeout_sec = 10
            if hook.timeout_sec < 1 or hook.timeout_sec > 600:
                raise ValueError(f"agent hook {go_quote(hook.id)} timeoutSec must be between 1 and 600")
        value.updated_at = utc_now()
        value.rules = normalize_refs(value.rules, "rules/")
        value.skills = normalize_refs(value.skills, "skills/")
        old = await payload_one(conn, "agents", value.id, models.AgentDefinition.from_wire)
        if old is not None:
            value.project_id = project.keep_catalog_project_id(
                value.project_id, old.project_id
            )
            await self._snapshot_revision(
                conn, "agent", old.id, old.name, old.version, 0, old
            )
        await upsert(
            conn,
            "agents",
            {
                "id": value.id,
                "name": value.name,
                "payload": json_text(value),
                "updated_at": time_ptr(value.updated_at),
            },
            is_mysql=self._is_mysql(),
        )

    async def delete_agent(self, agent_id: str) -> None:
        if await self.agent(agent_id) is None:
            raise ValueError("agent not found")
        async with self.engine.begin() as conn:
            await conn.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})

    # --- rules / skills / MCP servers ---------------------------------------

    async def rules(self) -> list[models.RuleDefinition]:
        async with self.engine.connect() as conn:
            out = await payload_list(conn, "rules", models.RuleDefinition.from_wire)
        return sorted(out, key=lambda rule: rule.priority, reverse=True)

    async def rule(self, rule_id: str) -> models.RuleDefinition | None:
        async with self.engine.connect() as conn:
            return await payload_one(conn, "rules", rule_id, models.RuleDefinition.from_wire)

    async def put_rule(self, value: models.RuleDefinition) -> None:
        async with self._write_tx() as conn:
            await self._put_rule_in_conn(conn, value)

    async def _put_rule_in_conn(self, conn, value: models.RuleDefinition) -> None:
        value = copy.deepcopy(value)
        value.updated_at = utc_now()
        await upsert(
            conn,
            "rules",
            {
                "id": value.id,
                "name": value.name,
                "payload": json_text(value),
                "updated_at": time_ptr(value.updated_at),
            },
            is_mysql=self._is_mysql(),
        )

    async def delete_rule(self, rule_id: str) -> None:
        if await self.rule(rule_id) is None:
            raise ValueError("rule not found")
        async with self.engine.begin() as conn:
            await conn.execute(text("DELETE FROM rules WHERE id = :id"), {"id": rule_id})

    async def skills(self) -> list[models.SkillDefinition]:
        async with self.engine.connect() as conn:
            return await payload_list(conn, "skills", models.SkillDefinition.from_wire)

    async def skill(self, skill_id: str) -> models.SkillDefinition | None:
        async with self.engine.connect() as conn:
            return await payload_one(conn, "skills", skill_id, models.SkillDefinition.from_wire)

    async def put_skill(self, value: models.SkillDefinition) -> None:
        async with self._write_tx() as conn:
            await self._put_skill_in_conn(conn, value)

    async def _put_skill_in_conn(self, conn, value: models.SkillDefinition) -> None:
        value = copy.deepcopy(value)
        value.updated_at = utc_now()
        await upsert(
            conn,
            "skills",
            {
                "id": value.id,
                "name": value.name,
                "payload": json_text(value),
                "updated_at": time_ptr(value.updated_at),
            },
            is_mysql=self._is_mysql(),
        )

    async def delete_skill(self, skill_id: str) -> None:
        if await self.skill(skill_id) is None:
            raise ValueError("skill not found")
        async with self.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM skill_files WHERE skill_id = :id"), {"id": skill_id}
            )
            await conn.execute(text("DELETE FROM skills WHERE id = :id"), {"id": skill_id})

    async def mcp_servers(self) -> list[models.MCPServerDefinition]:
        async with self.engine.connect() as conn:
            servers = await payload_list(
                conn, "mcp_servers", models.MCPServerDefinition.from_wire
            )
        for server in servers:
            server.scope = (server.scope or "").strip()
        return servers

    async def mcp_server(self, server_id: str) -> models.MCPServerDefinition | None:
        async with self.engine.connect() as conn:
            server = await payload_one(
                conn, "mcp_servers", server_id, models.MCPServerDefinition.from_wire
            )
        if server is not None:
            server.scope = (server.scope or "").strip()
        return server

    async def put_mcp_server(self, value: models.MCPServerDefinition) -> None:
        value = copy.deepcopy(value)
        value.scope = (value.scope or "").strip()
        if value.file_refs is None:
            existing = await self.mcp_server(value.id)
            if existing is not None:
                value.file_refs = existing.file_refs
        assets.validate_mcp_server(value)
        value.updated_at = utc_now()
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "mcp_servers",
                {
                    "id": value.id,
                    "name": value.name,
                    "payload": json_text(value),
                    "updated_at": time_ptr(value.updated_at),
                },
                is_mysql=self._is_mysql(),
            )

    async def delete_mcp_server(self, server_id: str) -> None:
        if await self.mcp_server(server_id) is None:
            raise ValueError("MCP not found")
        async with self.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM mcp_files WHERE mcp_id = :id"), {"id": server_id}
            )
            await conn.execute(text("DELETE FROM mcp_servers WHERE id = :id"), {"id": server_id})

    # --- executors ----------------------------------------------------------

    async def executors(self) -> list[models.ExecutorDefinition]:
        async with self.engine.connect() as conn:
            return await payload_list(conn, "executors", models.ExecutorDefinition.from_wire)

    async def executor(self, executor_id: str) -> models.ExecutorDefinition | None:
        async with self.engine.connect() as conn:
            return await payload_one(
                conn, "executors", executor_id, models.ExecutorDefinition.from_wire
            )

    async def put_executor(self, value: models.ExecutorDefinition) -> None:
        value = copy.deepcopy(value)
        if (
            not (value.id or "").strip()
            or not (value.name or "").strip()
            or not (value.kind or "").strip()
        ):
            raise ValueError("executor id, name and kind are required")
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "executors",
                {
                    "id": value.id,
                    "name": value.name,
                    "kind": value.kind,
                    "payload": json_text(value),
                },
                is_mysql=self._is_mysql(),
            )

    # --- sandboxes ----------------------------------------------------------

    async def sandbox_dockerfiles(self) -> list[models.DockerfileDefinition] | None:
        """Build recipe images that image reclamation must keep."""
        from sqlalchemy.exc import SQLAlchemyError

        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(text("SELECT id, payload FROM sandboxes"))
                ).mappings().all()
        except SQLAlchemyError:
            return None
        dockerfiles: list[models.DockerfileDefinition] = []
        for row in rows:
            try:
                payload = payload_value(row["payload"])
                raw = payload.get("dockerfile") if isinstance(payload, dict) else None
                if raw is None:
                    dockerfile = None
                else:
                    dockerfile = models.SandboxDockerfile.from_wire(raw)
            except (TypeError, ValueError, KeyError) as err:
                raise ValueError(
                    f"decode sandbox {go_quote(str(row['id']))} Dockerfile: {err}"
                ) from err
            if dockerfile is not None and (dockerfile.content or "").strip() != "":
                dockerfiles.append(
                    models.DockerfileDefinition(
                        content=dockerfile.content, files=dockerfile.files
                    )
                )
        fallback = assets.runner_sandbox(generic_docker_sandbox()).dockerfile
        if fallback is not None:
            dockerfiles.append(fallback)
        return dockerfiles

    async def sandboxes(self) -> list[models.SandboxProfile]:
        from sqlalchemy.exc import SQLAlchemyError

        try:
            async with self.engine.connect() as conn:
                profiles = await payload_list(
                    conn, "sandboxes", models.SandboxProfile.from_wire
                )
        except SQLAlchemyError:
            # A database failure must not report the built-in default as usable.
            return []
        profiles = [
            profile
            for profile in profiles
            if not (is_default_sandbox_id(profile.id) and not platform_sandbox_owner(profile.project_id))
        ]
        profiles = [platform_sandbox_profile(profile) for profile in profiles]
        if any(profile.id == DEFAULT_SANDBOX_PROFILE_ID for profile in profiles):
            return profiles
        fallback = await self.sandbox(DEFAULT_SANDBOX_PROFILE_ID)
        if fallback is not None:
            profiles.append(fallback)
        return profiles

    async def sandbox(self, sandbox_id: str) -> models.SandboxProfile | None:
        from sqlalchemy.exc import SQLAlchemyError

        try:
            async with self.engine.connect() as conn:
                return await self._sandbox_in_tx(conn, sandbox_id)
        except SQLAlchemyError:
            # Database failures must not silently switch a run's execution policy.
            return None

    async def workflow_sandbox(self, sandbox_id: str) -> models.SandboxProfile | None:
        """Resolve a workflow sandbox, tolerating the removed built-in ``local``."""
        sandbox_id = (sandbox_id or "").strip()
        profile = await self.sandbox(sandbox_id)
        if profile is not None:
            return profile
        if sandbox_id.casefold() != constants.SandboxDriverLocal:
            return None
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT id FROM sandboxes WHERE id = :id"), {"id": sandbox_id}
                )
            ).first()
        if row is not None:
            return None
        return await self.sandbox(DEFAULT_SANDBOX_PROFILE_ID)

    async def is_reserved_sandbox_id(self, sandbox_id: str) -> bool:
        """Recognize the default ID and its MySQL collation equivalents."""
        if is_default_sandbox_id(sandbox_id):
            return True
        if not sandbox_id or not self._is_mysql():
            return False
        async with self.engine.connect() as conn:
            return await self._is_reserved_sandbox_id_in_conn(conn, sandbox_id)

    async def _is_reserved_sandbox_id_in_conn(self, conn, sandbox_id: str) -> bool:
        if is_default_sandbox_id(sandbox_id):
            return True
        if not sandbox_id or not self._is_mysql():
            return False
        value = (
            await conn.execute(
                text(
                    "SELECT CONVERT(:id USING utf8mb4) COLLATE utf8mb4_unicode_ci = :default_id"
                ),
                {"id": sandbox_id, "default_id": DEFAULT_SANDBOX_PROFILE_ID},
            )
        ).scalar()
        return bool(value)

    async def put_sandbox(self, value: models.SandboxProfile) -> None:
        value = copy.deepcopy(value)
        if not (value.id or "").strip() or not (value.name or "").strip():
            raise ValueError("sandbox id and name are required")
        if await self.is_reserved_sandbox_id(value.id):
            if value.project_id not in ("", "platform"):
                raise ValueError(f"沙箱标识 {DEFAULT_SANDBOX_PROFILE_ID} 保留给平台默认沙箱")
            value.id = DEFAULT_SANDBOX_PROFILE_ID
            value.project_id = ""
        assets.validate_environment_variables(value.environment)
        if (value.driver or "").strip() == constants.SandboxDriverLocal:
            raise ValueError("local 沙箱已移除，请改用 native 沙箱")
        stored = normalize_sandbox_profile(value)
        assets.validate_sandbox_assets(stored)
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "sandboxes",
                {"id": stored.id, "name": stored.name, "payload": json_text(stored)},
                is_mysql=self._is_mysql(),
            )

    async def delete_sandbox(self, sandbox_id: str) -> None:
        sandbox_id = (sandbox_id or "").strip()
        if await self.is_reserved_sandbox_id(sandbox_id):
            raise ValueError("默认运行沙箱不能删除；可编辑配置或新建其他沙箱")
        profile = await self.sandbox(sandbox_id)
        if profile is None:
            raise ValueError("sandbox not found")
        if profile.id:
            sandbox_id = profile.id
        async with self.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM sandboxes WHERE id = :id"), {"id": sandbox_id}
            )

    # --- repositories / sync config ----------------------------------------

    async def repositories(self, project_id: str = "") -> list[models.Repository]:
        async with self.engine.connect() as conn:
            if project_id:
                return await payload_list(
                    conn,
                    "repositories",
                    models.Repository.from_wire,
                    "project_id = :project_id",
                    {"project_id": project_id},
                )
            return await payload_list(conn, "repositories", models.Repository.from_wire)

    async def repository(self, repository_id: str) -> models.Repository | None:
        async with self.engine.connect() as conn:
            return await payload_one(
                conn, "repositories", repository_id, models.Repository.from_wire
            )

    async def put_repository(self, value: models.Repository) -> None:
        value = copy.deepcopy(value)
        async with self.engine.connect() as conn:
            project = (
                await conn.execute(
                    text("SELECT 1 FROM projects WHERE id = :id"), {"id": value.project_id}
                )
            ).first()
        if project is None:
            raise ValueError("project not found")
        now = utc_now()
        old = await self.repository(value.id)
        value.created_at = old.created_at if old is not None else now
        value.updated_at = now
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "repositories",
                {
                    "id": value.id,
                    "project_id": value.project_id,
                    "name": value.name,
                    "payload": json_text(value),
                    "created_at": time_ptr(value.created_at),
                    "updated_at": time_ptr(value.updated_at),
                },
                is_mysql=self._is_mysql(),
            )

    async def delete_repository(self, repository_id: str) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM repositories WHERE id = :id"), {"id": repository_id}
            )

    async def sync_config(self) -> models.SyncConfig:
        async with self.engine.connect() as conn:
            cfg = await payload_one(
                conn, "sync_config", SYNC_CONFIG_ID, models.SyncConfig.from_wire
            )
        return cfg if cfg is not None else models.SyncConfig()

    async def put_sync_config(self, cfg: models.SyncConfig) -> None:
        cfg = copy.deepcopy(cfg)
        current = await self.sync_config()
        cfg.playbook_seed_rev = current.playbook_seed_rev
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "sync_config",
                {
                    "id": SYNC_CONFIG_ID,
                    "payload": json_text(cfg),
                    "updated_at": time_ptr(utc_now()),
                },
                is_mysql=self._is_mysql(),
            )

    # --- workflows ----------------------------------------------------------

    async def workflows(self) -> list[models.WorkflowDefinition]:
        """Project LOOPs plus stored generic templates, in master's order."""
        generic = await self.generic_workflows()
        reserved = {template.id for template in generic}
        async with self.engine.connect() as conn:
            stored = await payload_list(
                conn, "workflows", models.WorkflowDefinition.from_wire
            )
        out = [
            normalize_workflow_definition(workflow)
            for workflow in stored
            if workflow.id not in reserved
        ]
        out.sort(key=lambda workflow: workflow.updated_at or dt.datetime.min, reverse=True)
        return [*out, *generic]

    async def workflow(self, workflow_id: str) -> models.WorkflowDefinition | None:
        """Resolve a custom LOOP or a generic_templates row."""
        generic = await self.generic_workflow_by_id(workflow_id)
        if generic is not None:
            return generic
        stored = await self.stored_workflow(workflow_id)
        return normalize_workflow_definition(stored) if stored is not None else None

    async def stored_workflow(self, workflow_id: str) -> models.WorkflowDefinition | None:
        """Read only the physical workflows table, ignoring templates."""
        async with self.engine.connect() as conn:
            return await payload_one(
                conn, "workflows", workflow_id, models.WorkflowDefinition.from_wire
            )

    async def put_workflow(self, value: models.WorkflowDefinition) -> None:
        async with self._write_tx() as conn:
            await self._put_workflow(conn, copy.deepcopy(value), publishing=False)

    async def publish_workflow(self, workflow_id: str) -> models.WorkflowDefinition:
        """Idempotent until the saved definition changes."""
        async with self._write_tx() as conn:
            row = (
                await conn.execute(
                    text(f"SELECT id FROM workflows WHERE id = :id{self._lock_clause()}"),
                    {"id": workflow_id},
                )
            ).first()
            if row is None:
                raise ValueError("workflow not found")
            return await self._publish_stored_workflow(conn, workflow_id)

    async def _publish_stored_workflow(
        self, conn, workflow_id: str
    ) -> models.WorkflowDefinition:
        stored = await self._stored_workflow_in_tx(conn, workflow_id)
        if stored is None:
            raise ValueError("workflow not found")
        if not workflow_needs_publish(stored):
            workflow_domain.validate_workflow_dag(stored)
            return stored
        stored.version = next_workflow_version(stored)
        stored.status = "published"
        await self._put_workflow(conn, stored, publishing=True)
        finished = await self._stored_workflow_in_tx(conn, workflow_id)
        return finished if finished is not None else stored

    async def _stored_workflow_in_tx(self, conn, workflow_id: str):
        value = await payload_one(
            conn, "workflows", workflow_id, models.WorkflowDefinition.from_wire
        )
        return normalize_workflow_definition(value) if value is not None else None

    async def _put_workflow(
        self, conn, value: models.WorkflowDefinition, *, publishing: bool
    ) -> None:
        if not (value.id or "").strip() or not (value.name or "").strip():
            raise ValueError("workflow id and name are required")
        workflow_domain.validate_workflow_preparation(value)
        knowledge_ref.validate_workflow_knowledge(value)
        workflow_domain.validate_workflow_metric_stages(value)
        project.validate_workflow_approvers(value)
        value = normalize_workflow_definition(value)
        if publishing or value.status == "published":
            workflow_domain.validate_workflow_dag(value)
        if not value.auto_select_sandbox:
            sandbox = await self._sandbox_in_tx(conn, value.sandbox_profile_id)
            if sandbox is None:
                raise ValueError(f"sandbox profile {go_quote(value.sandbox_profile_id)} not found")
        now = utc_now()
        old = await self._stored_workflow_in_tx(conn, value.id)
        if not value.shared or value.generic:
            value.sharing = None
        elif old is not None and old.shared:
            value.sharing = old.sharing
        else:
            by = value.sharing.by if value.sharing is not None else ""
            value.sharing = models.WorkflowSharing(by=by, at=now)
        if old is not None:
            value.project_id = project.keep_catalog_project_id(
                value.project_id, old.project_id
            )
            value.source_template_version = old.source_template_version
            if value.revision != old.revision:
                raise ValueError(
                    f"workflow revision conflict: current revision is {old.revision}"
                )
        if value.shared and not value.generic:
            for agent_id in await self._private_workflow_agents(value, conn=conn):
                try:
                    await self._share_agent_in_conn(conn, agent_id)
                except ValueError as err:
                    raise ValueError(
                        f"share LOOP role {go_quote(agent_id)}: {err}"
                    ) from err
        if old is not None:
            if not publishing and workflow_content(value) == workflow_content(old):
                return
            value.published_revision = workflow_published_revision(old)
            value.revision = old.revision + 1
            value.created_at = old.created_at
            if value.version == 0:
                value.version = old.version
        else:
            value.published_revision = 0
            value.revision = 1
            value.created_at = now
            if value.version == 0:
                value.version = 1
        await self._validate_workflow_notifications(value, conn=conn)
        if value.status == "":
            value.status = "draft"
        if publishing:
            value.published_revision = value.revision
        value.updated_at = now
        if old is not None:
            await self._snapshot_revision(
                conn, "workflow", old.id, old.name, old.version, old.revision, old
            )
        await upsert(
            conn,
            "workflows",
            {
                "id": value.id,
                "name": value.name,
                "version": value.version,
                "revision": value.revision,
                "status": value.status,
                "payload": json_text(value),
                "created_at": time_ptr(value.created_at),
                "updated_at": time_ptr(value.updated_at),
            },
            is_mysql=self._is_mysql(),
        )

    async def delete_workflow(self, workflow_id: str) -> None:
        """Remove a LOOP definition; historical runs keep their own snapshot."""
        async with self.engine.begin() as conn:
            if await self._stored_workflow_in_tx(conn, workflow_id) is None:
                raise ValueError("workflow not found")
            await conn.execute(text("DELETE FROM workflows WHERE id = :id"), {"id": workflow_id})

    async def restore_workflow_revision(
        self, revision_id: str
    ) -> models.WorkflowDefinition:
        revision = await self.revision(revision_id)
        if revision is None or revision.kind != "workflow":
            raise ValueError("revision not found")
        workflow = models.WorkflowDefinition.from_wire(payload_value(revision.payload))
        current = await self.workflow(workflow.id)
        if current is None:
            raise ValueError(f"workflow {workflow.id} not found")
        workflow.revision = current.revision
        workflow.sharing = None
        # The restored content is a new draft on top of the latest release.
        workflow.version = max(workflow.version, current.version)
        await self.put_workflow(workflow)
        return workflow

    # --- generic templates --------------------------------------------------

    async def _load_generic_template(self, template_id: str) -> Any:
        template_id = (template_id or "").strip()
        if not template_id:
            return None
        async with self.engine.connect() as conn:
            return await self._generic_template_in_tx(conn, template_id)

    async def _generic_template_in_tx(self, conn, template_id: str) -> Any:
        row = (
            await conn.execute(
                text("SELECT payload FROM generic_templates WHERE id = :id"),
                {"id": template_id},
            )
        ).first()
        if row is None:
            return None
        raw = payload_value(row._mapping["payload"])
        return self._decode_generic_template(raw)

    @staticmethod
    def _decode_generic_template(raw: Any) -> GenericTemplate | None:
        """Decode a stored template; its fields serialize under their exported names."""
        if not isinstance(raw, dict):
            return None
        workflow_raw = raw.get("Workflow") or raw.get("workflow")
        if not isinstance(workflow_raw, dict):
            return None
        try:
            workflow = models.WorkflowDefinition.from_wire(workflow_raw)
        except (ValueError, TypeError):
            return None
        if not (workflow.id or "").strip():
            return None
        workflow.generic, workflow.project_id, workflow.shared = True, "", False
        template = GenericTemplate(workflow=workflow)
        for field_name, model in (
            ("Agents", models.AgentDefinition),
            ("Rules", models.RuleDefinition),
            ("Skills", models.SkillDefinition),
        ):
            items = raw.get(field_name) or raw.get(field_name.lower()) or []
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        try:
                            getattr(template, field_name.lower()).append(
                                model.from_wire(item)
                            )
                        except (ValueError, TypeError):
                            continue
        return template

    def _generic_template_payload(self, template: GenericTemplate) -> str:
        workflow = template.workflow
        workflow.id = (workflow.id or "").strip()
        workflow.generic, workflow.project_id, workflow.shared = True, "", False
        payload = {
            "Workflow": workflow.to_wire(),
            "Agents": [agent.to_wire() for agent in template.agents],
            "Rules": [rule.to_wire() for rule in template.rules],
            "Skills": [skill.to_wire() for skill in template.skills],
            "VerdictGateSeedVersion": 0,
            "PlaybookSeedVersion": 0,
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    async def put_generic_template(self, template: GenericTemplate) -> None:
        async with self.engine.begin() as conn:
            await self._put_generic_template(conn, copy.deepcopy(template))

    async def _put_generic_template(self, conn, template: GenericTemplate) -> None:
        template_id = (template.workflow.id or "").strip()
        if not template_id:
            raise ValueError("generic template workflow id is required")
        template.workflow.id = template_id
        template.workflow.generic = True
        template.workflow.project_id = ""
        template.workflow.shared = False
        if template.workflow.status == "published":
            workflow_domain.validate_workflow_dag(template.workflow)
        await self._validate_workflow_notifications(template.workflow, conn=conn)
        now = utc_now()
        if template.workflow.updated_at is None:
            template.workflow.updated_at = now
        name = (template.workflow.name or "").strip() or template_id
        await upsert(
            conn,
            "generic_templates",
            {
                "id": template_id,
                "name": name,
                "payload": self._generic_template_payload(template),
                "updated_at": time_ptr(template.workflow.updated_at),
            },
            is_mysql=self._is_mysql(),
        )

    async def update_generic_workflow(
        self, workflow: models.WorkflowDefinition
    ) -> models.WorkflowDefinition:
        """Write the workflow half of a stored template, leaving roles intact."""
        workflow = copy.deepcopy(workflow)
        workflow_domain.validate_workflow_preparation(workflow)
        knowledge_ref.validate_workflow_knowledge(workflow)
        workflow_domain.validate_workflow_metric_stages(workflow)
        project.validate_workflow_approvers(workflow)
        async with self.engine.begin() as conn:
            await self._lock_generic_template(conn, workflow.id)
            return await self._update_generic_workflow(conn, workflow)

    async def _update_generic_workflow(
        self, conn, workflow: models.WorkflowDefinition
    ) -> models.WorkflowDefinition:
        template = await self._generic_template_in_tx(conn, workflow.id)
        if template is None:
            raise ValueError("generic template not found")
        old = template.workflow
        if workflow.revision != old.revision:
            raise ValueError(
                f"workflow revision conflict: current revision is {old.revision}"
            )
        workflow.revision = old.revision + 1
        now = utc_now()
        workflow.generic, workflow.project_id, workflow.shared = True, "", False
        if workflow.version == 0:
            workflow.version = old.version or 1
        if workflow.status == "":
            workflow.status = old.status
        if workflow.created_at is None:
            workflow.created_at = old.created_at
        if not workflow.requirements:
            workflow.requirements = copy.deepcopy(old.requirements)
        if workflow.auto_select_sandbox:
            workflow.sandbox_profile_id = ""
        elif not (workflow.sandbox_profile_id or "").strip():
            workflow.sandbox_profile_id = old.sandbox_profile_id
        workflow.updated_at = now
        if workflow_content(workflow) == workflow_content(old):
            return old
        workflow.published_revision = workflow_published_revision(old)
        template.workflow = workflow
        await self._snapshot_revision(
            conn, "workflow", old.id, old.name, old.version, old.revision, old
        )
        await self._put_generic_template(conn, template)
        return workflow

    async def update_generic_agent(
        self, workflow_id: str, agent: models.AgentDefinition
    ) -> models.AgentDefinition:
        """Replace one bundled role on a stored template."""
        agent = copy.deepcopy(agent)
        async with self.engine.begin() as conn:
            await self._lock_generic_template(conn, workflow_id)
            template = await self._generic_template_in_tx(conn, workflow_id)
            if template is None:
                raise ValueError("generic template not found")
            agent_id = (agent.id or "").strip()
            if not agent_id:
                raise ValueError("agent id is required")
            index = next(
                (i for i, existing in enumerate(template.agents) if existing.id == agent_id),
                -1,
            )
            if index < 0:
                raise ValueError(f"角色 {go_quote(agent_id)} 不属于该通用模板")
            existing = template.agents[index]
            agent.id, agent.project_id, agent.shared = agent_id, "", False
            if agent.version != 0 and agent.version != existing.version:
                raise ValueError(
                    f"角色 {go_quote(agent_id)} 版本冲突：当前版本已是 {existing.version}，请刷新后重改"
                )
            agent.version = existing.version + 1
            if agent.updated_at is None:
                agent.updated_at = utc_now()
            template.agents[index] = agent
            await self._put_generic_template(conn, template)
            return agent

    async def publish_generic_workflow(
        self, workflow_id: str
    ) -> models.WorkflowDefinition:
        async with self.engine.begin() as conn:
            await self._lock_generic_template(conn, workflow_id)
            template = await self._generic_template_in_tx(conn, workflow_id)
            if template is None:
                raise ValueError("generic template not found")
            if not workflow_needs_publish(template.workflow):
                workflow_domain.validate_workflow_dag(template.workflow)
                return template.workflow
            template.workflow.version = next_workflow_version(template.workflow)
            template.workflow.status = "published"
            template.workflow.revision += 1
            template.workflow.published_revision = template.workflow.revision
            template.workflow.updated_at = utc_now()
            await self._put_generic_template(conn, template)
            return template.workflow

    async def _lock_generic_template(self, conn, template_id: str) -> None:
        row = (
            await conn.execute(
                text(
                    "SELECT id FROM generic_templates WHERE id = :id"
                    f"{self._lock_clause()}"
                ),
                {"id": (template_id or "").strip()},
            )
        ).first()
        if row is None:
            raise ValueError("generic template not found")

    async def generic_templates(self) -> list[GenericTemplate]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT id, payload FROM generic_templates ORDER BY id ASC")
                )
            ).fetchall()
        out: list[GenericTemplate] = []
        for row in rows:
            template = self._decode_generic_template(payload_value(row._mapping["payload"]))
            if template is not None:
                out.append(template)
        return out

    async def generic_template_by_workflow(self, workflow_id: str) -> GenericTemplate | None:
        return await self._load_generic_template(workflow_id)

    async def generic_workflow_by_id(self, workflow_id: str) -> models.WorkflowDefinition | None:
        template = await self.generic_template_by_workflow(workflow_id)
        return template.workflow if template is not None else None

    async def generic_templates_snapshot(self) -> list[GenericTemplate]:
        return await self.generic_templates()

    async def generic_agent_by_id(self, agent_id: str) -> models.AgentDefinition | None:
        agent_id = (agent_id or "").strip()
        if not agent_id:
            return None
        for template in await self.generic_templates():
            for agent in template.agents:
                if agent.id == agent_id:
                    return agent
        return None

    async def generic_rule_by_id(self, rule_id: str) -> models.RuleDefinition | None:
        rule_id = (rule_id or "").strip()
        if not rule_id:
            return None
        for template in await self.generic_templates():
            for rule in template.rules:
                if rule.id == rule_id:
                    return rule
        return None

    async def generic_skill_by_id(self, skill_id: str) -> models.SkillDefinition | None:
        skill_id = (skill_id or "").strip()
        if not skill_id:
            return None
        for template in await self.generic_templates():
            for skill in template.skills:
                if skill.id == skill_id:
                    return skill
        return None

    async def generic_workflows(self) -> list[models.WorkflowDefinition]:
        return [template.workflow for template in await self.generic_templates()]

    async def agent_shadows_template_outside(
        self, agent: models.AgentDefinition, workflow_project_id: str
    ) -> bool:
        """A stored role reusing a template id only binds inside its project."""
        if not (agent.project_id or "").strip() or agent.shared:
            return False
        if agent.project_id == workflow_project_id:
            return False
        return await self.generic_agent_by_id(agent.id) is not None

    async def workflow_names_using_agent(self, agent: models.AgentDefinition) -> list[str]:
        names: list[str] = []
        for workflow in await self.workflows():
            if await self.agent_shadows_template_outside(agent, workflow.project_id):
                continue
            for node in workflow.nodes:
                if (node.agent_id or "").strip() == agent.id:
                    names.append(workflow.name)
                    break
        return names

    # --- sharing ------------------------------------------------------------

    async def put_agent_with_sharing(self, agent: models.AgentDefinition) -> None:
        async with self._write_tx() as conn:
            if agent.shared:
                await self._share_agent_assets_in_conn(conn, agent)
            await self._put_agent_in_conn(conn, agent)

    async def share_agent(self, agent_id: str) -> None:
        """Share a stored agent; already-shared agents are reused as-is."""
        async with self._write_tx() as conn:
            await self._share_agent_in_conn(conn, agent_id)

    async def _share_agent_in_conn(self, conn, agent_id: str) -> None:
        stored = await payload_one(conn, "agents", agent_id, models.AgentDefinition.from_wire)
        if stored is None:
            raise ValueError(f"agent {go_quote(agent_id)} not found")
        if stored.shared:
            return
        stored.shared = True
        await self._share_agent_assets_in_conn(conn, stored)
        await self._put_agent_in_conn(conn, stored)

    async def share_agent_assets(self, agent: models.AgentDefinition) -> None:
        async with self._write_tx() as conn:
            await self._share_agent_assets_in_conn(conn, agent)

    async def _share_agent_assets_in_conn(
        self, conn, agent: models.AgentDefinition
    ) -> None:
        for rule_id in agent.rules:
            item = await payload_one(conn, "rules", rule_id, models.RuleDefinition.from_wire)
            if item is None or item.shared:
                continue
            if item.project_id != "" and item.project_id != agent.project_id:
                continue
            item.shared = True
            try:
                await self._put_rule_in_conn(conn, item)
            except ValueError as err:
                raise ValueError(f"share rule {go_quote(rule_id)}: {err}") from err
        for skill_id in agent.skills:
            item = await payload_one(
                conn, "skills", skill_id, models.SkillDefinition.from_wire
            )
            if item is None or item.shared:
                continue
            if item.project_id != "" and item.project_id != agent.project_id:
                continue
            item.shared = True
            try:
                await self._put_skill_in_conn(conn, item)
            except ValueError as err:
                raise ValueError(f"share skill {go_quote(skill_id)}: {err}") from err

    async def _share_skill_in_conn(self, conn, skill_id: str) -> None:
        stored = await payload_one(conn, "skills", skill_id, models.SkillDefinition.from_wire)
        if stored is None:
            raise ValueError(f"skill {go_quote(skill_id)} not found")
        if stored.shared:
            return
        stored.shared = True
        await self._put_skill_in_conn(conn, stored)

    async def share_skill(self, skill_id: str) -> None:
        async with self._write_tx() as conn:
            await self._share_skill_in_conn(conn, skill_id)

    async def validate_workflow_agent_scopes(
        self, workflow: models.WorkflowDefinition
    ) -> None:
        await self._private_workflow_agents(workflow)

    async def _private_workflow_agents(
        self, workflow: models.WorkflowDefinition, conn=None
    ) -> list[str]:
        """Validate direct role bindings and return roles still needing share."""
        if conn is not None:
            return await self._private_workflow_agents_in_conn(conn, workflow)
        async with self.engine.connect() as own:
            return await self._private_workflow_agents_in_conn(own, workflow)

    async def _private_workflow_agents_in_conn(
        self, conn, workflow: models.WorkflowDefinition
    ) -> list[str]:
        project_id = (workflow.project_id or "").strip()
        if not project_id:
            return []
        seen: set[str] = set()
        private: list[str] = []
        for node in workflow.nodes:
            if node.type != "agent":
                continue
            agent_id = (node.agent_id or "").strip()
            if not agent_id or preview_domain.is_preview_build_agent(agent_id):
                continue
            agent = await payload_one(conn, "agents", agent_id, models.AgentDefinition.from_wire)
            if agent is None:
                raise ValueError(f"角色 {go_quote(agent_id)} 不存在")
            owner = (agent.project_id or "").strip()
            if owner in ("", "platform"):
                # Platform-level generic role: usable by every project and never
                # "shared" on behalf of a single project.
                continue
            if owner != project_id and not agent.shared:
                raise ValueError(f"角色 {go_quote(agent.name)} 不属于当前项目且尚未共享")
            if not agent.shared and agent_id not in seen:
                seen.add(agent_id)
                private.append(agent_id)
        return private

    async def _validate_workflow_sharing_in_conn(
        self, conn, workflow: models.WorkflowDefinition
    ) -> None:
        if workflow.auto_select_sandbox:
            return
        if not (workflow.sandbox_profile_id or "").strip():
            raise ValueError("workflow sandboxProfileId is required")
        profile = await self._sandbox_in_tx(conn, workflow.sandbox_profile_id)
        if profile is None:
            raise ValueError("sandbox profile not found")
        if (
            workflow.project_id != ""
            and profile.project_id != ""
            and profile.project_id != workflow.project_id
            and not profile.shared
        ):
            raise ValueError("沙箱不属于当前项目且尚未共享")
        if workflow.shared and not profile.shared:
            raise ValueError("共享 LOOP 只能使用已共享的沙箱")

    async def validate_workflow_sharing(self, workflow: models.WorkflowDefinition) -> None:
        """Check the sandbox bound to a fixed LOOP."""
        async with self.engine.connect() as conn:
            await self._validate_workflow_sharing_in_conn(conn, workflow)

    async def _share_workflow_in_conn(self, conn, workflow_id: str) -> None:
        # ShareWorkflow resolves generic templates first, skips already shared
        # LOOPs' sandbox checks and then saves through PutWorkflow.
        template = await self._generic_template_in_tx(conn, workflow_id)
        if template is not None:
            return
        raw = (
            await conn.execute(
                text("SELECT payload FROM workflows WHERE id = :id" + self._lock_clause()),
                {"id": workflow_id},
            )
        ).first()
        if raw is None:
            raise ValueError(f"workflow {go_quote(workflow_id)} not found")
        value = payload_value(raw._mapping["payload"])
        if not isinstance(value, dict):
            raise ValueError(f"workflow {go_quote(workflow_id)} not found")
        workflow = normalize_workflow_definition(
            models.WorkflowDefinition.from_wire(value)
        )
        if workflow.generic:
            return
        if not workflow.shared:
            workflow.shared = True
            await self._validate_workflow_sharing_in_conn(conn, workflow)
        await self._put_workflow(conn, workflow, publishing=False)

    async def share_workflow(self, workflow_id: str) -> None:
        """Share a stored LOOP, also sharing still-private direct roles."""
        async with self._write_tx() as conn:
            await self._share_workflow_in_conn(conn, workflow_id)

    async def _validate_workflow_notifications(
        self, workflow: models.WorkflowDefinition, conn=None
    ) -> None:
        """Notification bindings may only live on a project's own LOOP."""
        run_bots: set[str] = set()
        if len(workflow.notifications) > 1:
            raise ValueError("每个 LOOP 只配置一个通知 Bot")
        if workflow.notifications:
            if workflow.project_id == "" or workflow.shared or workflow.generic:
                raise ValueError("通知绑定只能保存在本项目流程中，请先复制共享模板")
            if self._notifications is not None:
                if conn is not None:
                    await self._notifications.validate_notification_bindings_in_tx(
                        conn, workflow.project_id, workflow.notifications, False
                    )
                else:
                    await self._notifications.validate_notification_bindings(
                        workflow.project_id, workflow.notifications, False
                    )
            for binding in workflow.notifications:
                if binding.scope != "run" or len(binding.events) != 1 or binding.events[0] != "succeeded":
                    raise ValueError("LOOP 通知只支持整个 LOOP 完成")
                run_bots.add(binding.bot_id)
        for node in workflow.nodes:
            if node.notification_mentions is not None:
                try:
                    bot_mentions.normalize_bot_mentions(node.notification_mentions)
                except ValueError as err:
                    name = node.name or node.id
                    raise ValueError(f"节点「{name}」的提醒成员：{err}") from err
            if not node.notifications:
                continue
            if node.type != "agent":
                raise ValueError("只有 Agent 节点可以配置通知")
            if workflow.project_id == "" or workflow.shared or workflow.generic:
                raise ValueError("通知绑定只能保存在本项目流程中，请先复制共享模板")
            if self._notifications is not None:
                if conn is not None:
                    await self._notifications.validate_notification_bindings_in_tx(
                        conn, workflow.project_id, node.notifications, False
                    )
                else:
                    await self._notifications.validate_notification_bindings(
                        workflow.project_id, node.notifications, False
                    )
            for binding in node.notifications:
                if binding.scope == "run":
                    if binding.bot_id in run_bots:
                        raise ValueError("同一 Bot 的流程范围通知只能配置一次")
                    run_bots.add(binding.bot_id)

    async def _sandbox_in_tx(self, conn, sandbox_id: str) -> models.SandboxProfile | None:
        sandbox_id = (sandbox_id or "").strip()
        if sandbox_id == "":
            return None
        is_default = is_default_sandbox_id(sandbox_id)
        if is_default:
            sandbox_id = DEFAULT_SANDBOX_PROFILE_ID
        from sqlalchemy.exc import SQLAlchemyError

        try:
            row = (
                await conn.execute(
                    text(
                        "SELECT payload, CASE WHEN id = :default_id THEN 1 ELSE 0 END AS platform_default "
                        "FROM sandboxes WHERE id = :id"
                    ),
                    {"id": sandbox_id, "default_id": DEFAULT_SANDBOX_PROFILE_ID},
                )
            ).first()
        except SQLAlchemyError:
            # Database failures must not silently switch a run's execution policy.
            return None
        if row is None:
            try:
                reserved = await self._is_reserved_sandbox_id_in_conn(conn, sandbox_id)
            except Exception:
                reserved = False
            if reserved:
                return generic_docker_sandbox()
            return None
        try:
            profile = models.SandboxProfile.from_wire(
                payload_value(row._mapping["payload"])
            )
        except (ValueError, TypeError):
            return None
        if is_default or row._mapping["platform_default"]:
            if not platform_sandbox_owner(profile.project_id):
                # A project profile awaiting migration cannot replace the default.
                return generic_docker_sandbox()
            profile.id = DEFAULT_SANDBOX_PROFILE_ID
        return platform_sandbox_profile(profile)

    def _lock_clause(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    # --- definition revisions ----------------------------------------------

    async def revisions(self, kind: str, entity_id: str) -> list[models.DefinitionRevision]:
        async with self.engine.connect() as conn:
            out = await payload_list(
                conn,
                "definition_revisions",
                models.DefinitionRevision.from_wire,
                "kind = :kind AND entity_id = :entity_id",
                {"kind": kind, "entity_id": entity_id},
            )
        return sorted(out, key=lambda revision: revision.created_at, reverse=True)

    async def revision(self, revision_id: str) -> models.DefinitionRevision | None:
        async with self.engine.connect() as conn:
            return await payload_one(
                conn, "definition_revisions", revision_id, models.DefinitionRevision.from_wire
            )

    async def restore_agent_revision(self, revision_id: str) -> models.AgentDefinition:
        revision = await self.revision(revision_id)
        if revision is None or revision.kind != "agent":
            raise ValueError("revision not found")
        agent = models.AgentDefinition.from_wire(payload_value(revision.payload))
        current = await self.agent(agent.id)
        if current is not None:
            agent.version = current.version + 1
        await self.put_agent(agent)
        return agent

    async def _snapshot_revision(
        self,
        conn,
        kind: str,
        entity_id: str,
        name: str,
        version: int,
        revision: int,
        payload,
    ) -> None:
        """Archive the previous version of a definition before it is overwritten."""
        now = utc_now()
        item = models.DefinitionRevision(
            id=f"{kind}-{entity_id}-{version}-{revision}-{int(time.time() * 1_000_000_000)}",
            kind=kind,
            entity_id=entity_id,
            version=version,
            revision=revision,
            name=name,
            summary=f"{name} v{version} #{revision}",
            payload=json_text(payload).encode("utf-8"),
            created_at=now,
        )
        await upsert(
            conn,
            "definition_revisions",
            {
                "id": item.id,
                "kind": item.kind,
                "entity_id": item.entity_id,
                "version": item.version,
                "revision": item.revision,
                "name": item.name,
                "payload": json_text(item),
                "created_at": time_ptr(item.created_at),
            },
            is_mysql=self._is_mysql(),
        )
        if self._is_mysql():
            rows = (
                await conn.execute(
                    text(
                        "SELECT id FROM definition_revisions WHERE kind = :kind AND entity_id = :entity_id "
                        "ORDER BY created_at DESC LIMIT 18446744073709551615 OFFSET :offset"
                    ),
                    {"kind": kind, "entity_id": entity_id, "offset": MAX_REVISIONS_PER_ENTITY},
                )
            ).fetchall()
        else:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id FROM definition_revisions WHERE kind = :kind AND entity_id = :entity_id "
                        "ORDER BY created_at DESC LIMIT -1 OFFSET :offset"
                    ),
                    {"kind": kind, "entity_id": entity_id, "offset": MAX_REVISIONS_PER_ENTITY},
                )
            ).fetchall()
        for row in rows:
            await conn.execute(
                text("DELETE FROM definition_revisions WHERE id = :id"),
                {"id": row._mapping["id"]},
            )


__all__ = [
    "DEFAULT_SANDBOX_PROFILE_ID",
    "ERR_SCHEDULE_JOB_CHANGED",
    "GENERIC_BACKEND_DOCKERFILE_CONTENT",
    "GENERIC_DOCKER_SANDBOX_ID",
    "MAX_REVISIONS_PER_ENTITY",
    "MAX_SCHEDULE_JOB_EXECUTIONS_PER_JOB",
    "SCHEDULE_EXECUTION_STATS_RETENTION",
    "SYNC_CONFIG_ID",
    "CatalogRepo",
    "baseline_align_resolver_agent",
    "built_in_executor",
    "built_in_executor_for_kind",
    "built_in_executors",
    "generic_docker_sandbox",
    "is_default_sandbox_id",
    "normalize_refs",
    "normalize_sandbox_profile",
    "normalize_workflow_definition",
    "platform_sandbox_owner",
    "platform_sandbox_profile",
]