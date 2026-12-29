"""Public capability manifest shared by HTTP and MCP planes.

Keep this list aligned with docs/api/openapi.yaml.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Operation:
    name: str
    description: str
    method: str
    path: str
    read_only: bool

    def to_wire(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "method": self.method,
            "path": self.path,
            "readOnly": self.read_only,
        }


def _op(name: str, description: str, method: str, path: str, read_only: bool = False) -> Operation:
    return Operation(name, description, method, path, read_only)


_OPERATIONS: tuple[Operation, ...] = (
    _op("health_get", "Check HHCortex service health", "GET", "/api/health", True),
    _op("capabilities_get", "List public API and MCP operations", "GET", "/api/capabilities", True),
    _op("openapi_get", "Read the HHCortex OpenAPI 3.1 contract", "GET", "/api/openapi.yaml", True),
    _op("bootstrap_get", "Get the Studio bootstrap catalog", "GET", "/api/bootstrap", True),
    _op("business_domains_list", "List managed business domains with the caller's permissions", "GET", "/api/business-domains", True),
    _op(
        "business_domains_save",
        "Manage a business domain. Platform admins control lifecycle and managers; domain managers control information and viewers.",
        "PUT",
        "/api/business-domains",
    ),
    _op(
        "business_domain_report",
        'Get authorized aggregate reporting by current project attribution. Query object fields (pass as {"query":{...}}): '
        "businessDomainId (all/unclassified/domain ID), from, to (RFC3339), grain (day/week/month).",
        "GET",
        "/api/business-domain-report",
        True,
    ),
    _op(
        "project_business_domain_assign",
        "Set a project's main business domain with expectedDomainId and reason. Owners assign unclassified projects; "
        "admins may transfer or clear attribution.",
        "PUT",
        "/api/projects/{id}/business-domain",
    ),
    _op(
        "project_business_domain_history",
        "Read the last 100 project attribution changes (project owner or platform admin)",
        "GET",
        "/api/projects/{id}/business-domain/history",
        True,
    ),
    _op("projects_list", "List projects with secrets redacted", "GET", "/api/projects", True),
    _op(
        "projects_save",
        "Create or update a project. Replacing members of an existing project requires membersVersion from the last read; "
        "stale or missing tokens return 409. Omit members to preserve the roster. A new project saved without workflowId is "
        "bound to generic-backend-delivery (the generic backend delivery LOOP); pass workflowId to choose "
        "generic-product-delivery, generic-frontend-delivery or another LOOP.",
        "PUT",
        "/api/projects",
    ),
    _op("projects_get", "Get one project with secrets redacted", "GET", "/api/projects/{id}", True),
    _op(
        "projects_delete",
        "Delete a project (owner or platform admin). It is archived: hidden from lists, requirements/runs/settings kept, "
        "id stays taken, restorable with projects_restore. Fails while it has unfinished runs or enabled schedule jobs.",
        "DELETE",
        "/api/projects/{id}",
    ),
    _op("projects_restore", "Restore a deleted project (owner or platform admin)", "POST", "/api/projects/{id}/restore"),
    _op(
        "project_join_requests_list",
        'List project join requests: the caller\'s own plus all requests of projects the caller owns or maintains. '
        'Query object fields (pass as {"query":{...}}): projectId, status (pending/approved/rejected/withdrawn).',
        "GET",
        "/api/project-join-requests",
        True,
    ),
    _op(
        "project_join_request_create",
        "Ask to join a project as member or viewer, with an optional reason. One pending request per user and project.",
        "POST",
        "/api/projects/{id}/join-requests",
    ),
    _op(
        "project_join_request_approve",
        "Approve a pending join request (project owner, maintainer or platform admin) and add the applicant. "
        "Optional body.role overrides the requested role; only owners and admins grant maintainer.",
        "POST",
        "/api/project-join-requests/{id}/approve",
    ),
    _op(
        "project_join_request_reject",
        "Reject a pending join request (project owner, maintainer or platform admin)",
        "POST",
        "/api/project-join-requests/{id}/reject",
    ),
    _op("project_join_request_withdraw", "Withdraw the caller's own pending join request", "POST", "/api/project-join-requests/{id}/withdraw"),
    _op("repositories_list", "List repositories with secrets redacted", "GET", "/api/repositories", True),
    _op(
        "repositories_save",
        "Create or update a GitHub repository. Pass projectId and a GitHub web/SSH/clone repoUrl; name and repository "
        "identity are derived automatically. integrateBranch is optional; empty skips LOOP merge-conflict checks.",
        "PUT",
        "/api/repositories",
    ),
    _op("repositories_delete", "Delete a repository", "DELETE", "/api/repositories"),
    _op("repositories_get", "Get one repository with secrets redacted", "GET", "/api/repositories/{id}", True),
    _op(
        "issues_list",
        'List issues and requirements. Query object fields (pass as {"query":{...}}): projectId, status, source, q, limit, '
        "offset. Omit limit to get Issue[]; with limit returns {items,total,offset,limit,hasMore} (max 200).",
        "GET",
        "/api/issues",
        True,
    ),
    _op("issues_save", "Create or update an issue or requirement", "PUT", "/api/issues"),
    _op("issues_get", "Get one issue and its comments", "GET", "/api/issues/{id}", True),
    _op(
        "issues_delete",
        'Delete a local issue. Query {"query":{"force":"true"}} also deletes settled execution history, including '
        "successful runs, and is required for issues with history or a completed status. Active work blocks deletion.",
        "DELETE",
        "/api/issues/{id}",
    ),
    _op("issues_comments_add", "Add a comment to an issue", "POST", "/api/issues/{id}/comments"),
    _op("issues_runs_list", "List runs belonging to an issue", "GET", "/api/issues/{id}/runs", True),
    _op(
        "issues_chat_clarify",
        "Run AI clarification for an existing issue. The job keeps running after the client disconnects; "
        "GET the same path with Accept: text/event-stream to resume SSE.",
        "POST",
        "/api/issues/{id}/chat-clarify",
    ),
    _op(
        "issues_chat_clarify_stream",
        "Attach to an in-flight issue clarification SSE stream",
        "GET",
        "/api/issues/{id}/chat-clarify",
        True,
    ),
    _op("issues_chat_clarify_cancel", "Cancel one issue's in-flight AI clarification", "POST", "/api/issues/{id}/chat-clarify/cancel"),
    _op("issues_clarification_save", "Save an existing work-item clarification and write it back to its external source", "POST", "/api/issues/{id}/clarification"),
    _op("issues_reopen", "Reopen a delivered issue", "POST", "/api/issues/{id}/reopen"),
    _op("issues_dispatch", "Dispatch or rerun the issue's LOOP", "POST", "/api/issues/{id}/dispatch"),
    _op(
        "issues_import_tapd",
        "Import one TAPD story, bug or task from a URL or shared title and link. Requires repositoryIds; optional "
        "workflowId binds LOOP; repositoryBranches maps bound repository IDs to existing work branches to continue directly; "
        "single-repository clients may use baseBranch. Empty or unlisted branches create new work branches from each "
        "configured main branch; continuing branches always target that repository's configured main branch for MRs.",
        "POST",
        "/api/issues/import-tapd",
    ),
    _op("clarification_chat", "Run AI clarification before an issue exists", "POST", "/api/chat-clarify"),
    _op("clarification_cancel", "Cancel an active AI clarification", "POST", "/api/chat-clarify/cancel"),
    _op("tasks_list", "List execution tasks", "GET", "/api/tasks", True),
    _op("tasks_get", "Get one execution task", "GET", "/api/tasks/{id}", True),
    _op("agents_list", "List Agent definitions", "GET", "/api/agents", True),
    _op("agents_save", "Create or update an Agent definition", "PUT", "/api/agents"),
    _op("agents_get", "Get one Agent definition", "GET", "/api/agents/{id}", True),
    _op("agents_revisions_list", "List Agent definition revisions", "GET", "/api/agents/{id}/revisions", True),
    _op("agents_revision_get", "Get one Agent definition revision", "GET", "/api/agents/{id}/revisions/{revisionId}", True),
    _op("agents_revision_restore", "Restore an Agent definition revision", "POST", "/api/agents/{id}/revisions/{revisionId}/restore"),
    _op("agents_delete", "Delete an Agent definition that is not shared and not referenced by any workflow", "DELETE", "/api/agents/{id}"),
    _op("rules_list", "List Rule assets", "GET", "/api/rules", True),
    _op("rules_save", "Create or update a Rule asset", "PUT", "/api/rules"),
    _op("rules_delete", "Delete a Rule that is not shared and not referenced by any agent", "DELETE", "/api/rules"),
    _op(
        "skills_list",
        'List Skill assets. Query object fields (pass as {"query":{...}}): projectId (owned skills), includeShared=true (also include shared skills).',
        "GET",
        "/api/skills",
        True,
    ),
    _op("skills_save", "Create or update a Skill asset", "PUT", "/api/skills"),
    _op("skills_delete", "Delete a Skill that is not shared and not referenced by any agent", "DELETE", "/api/skills"),
    _op("mcp_servers_list", "List managed external MCP server assets", "GET", "/api/mcp-servers", True),
    _op(
        "knowledge_connectors_list",
        "List the current user's personal knowledge connectors (Obsidian, Notion, SiYuan, Feishu, WeKnora, MCP) with secrets redacted",
        "GET",
        "/api/knowledge/connectors",
        True,
    ),
    _op("mcp_servers_save", "Create or update an external MCP server asset", "PUT", "/api/mcp-servers"),
    _op("mcp_servers_import", "Import external MCP server definitions from JSON", "POST", "/api/mcp-servers/import"),
    _op("executors_list", "List executor definitions", "GET", "/api/executors", True),
    _op(
        "executor_models_list",
        "List the selectable model IDs, default model and reasoning-effort levels of each built-in CLI. Use a listed id as an Agent's model.",
        "GET",
        "/api/executor-models",
        True,
    ),
    _op(
        "sandboxes_list",
        "List sandbox profiles with their Dockerfile (docker) or environment variables (native)",
        "GET",
        "/api/sandboxes",
        True,
    ),
    _op(
        "sandboxes_save",
        "Create or update a sandbox profile. A docker sandbox carries dockerfile {content, files}; a native sandbox carries only environment variables",
        "PUT",
        "/api/sandboxes",
    ),
    _op("sandboxes_delete", "Delete a sandbox profile that is not shared and not referenced by any workflow", "DELETE", "/api/sandboxes"),
    _op(
        "workflows_list",
        'List LOOP workflow definitions. Query object fields (pass as {"query":{...}}): projectId (owned LOOPs plus generic '
        "templates), includeShared=true (also include shared LOOPs), q (match id/name/description). Always pass projectId when a project is known.",
        "GET",
        "/api/workflows",
        True,
    ),
    _op("workflows_save", "Create or update a LOOP workflow", "PUT", "/api/workflows"),
    _op("workflows_get", "Get one LOOP workflow", "GET", "/api/workflows/{id}", True),
    _op("workflows_delete", "Delete an unused LOOP workflow", "DELETE", "/api/workflows/{id}"),
    _op("workflows_revisions_list", "List LOOP workflow revisions", "GET", "/api/workflows/{id}/revisions", True),
    _op("workflows_revision_get", "Get one LOOP workflow revision", "GET", "/api/workflows/{id}/revisions/{revisionId}", True),
    _op("workflows_revision_restore", "Restore a LOOP workflow revision", "POST", "/api/workflows/{id}/revisions/{revisionId}/restore"),
    _op("workflows_publish", "Publish a LOOP workflow version", "POST", "/api/workflows/{id}/publish"),
    _op("workflows_clone", "Clone a LOOP workflow", "POST", "/api/workflows/{id}/clone"),
    _op("workflow_metrics_get", "Get LOOP workflow operating metrics", "GET", "/api/workflow-metrics", True),
    _op("analytics_get", "Get usage and delivery analytics", "GET", "/api/analytics", True),
    _op("observability_spec_get", "Get the HHCortex observability contract", "GET", "/api/observability/spec", True),
    _op("runs_list", "List lightweight Run summaries", "GET", "/api/runs", True),
    _op(
        "runs_control_get",
        "Read the run mode (sop or workspace), waiting reason, allowed control actions and delivery acceptance. Node "
        "execution progress is separate from test results and user acceptance. Read this before changing a run's state.",
        "GET",
        "/api/runs/{id}/control",
        True,
    ),
    _op("runs_start", "Start a LOOP Run", "POST", "/api/runs"),
    _op("runs_get", "Get one Run", "GET", "/api/runs/{id}", True),
    _op(
        "runs_wait",
        "Wait for the LOOP with path.id to succeed, fail, be cancelled, or need human action (waiting/paused). One call "
        "waits up to 25 seconds. If timedOut is true, the LOOP is still active or queued; keep waiting on the same run ID if needed.",
        "GET",
        "/api/runs/{id}/wait",
        True,
    ),
    _op("runs_delete", "Delete a finished Run", "DELETE", "/api/runs/{id}"),
    _op(
        "runs_eval_start",
        "Manually start an LLM quality evaluation of a finished LOOP run. Body: {model}. Uses the current user's "
        "credentials for the selected CLI. Use a CLI-prefixed model ID, or omit model to use a configured CLI default.",
        "POST",
        "/api/runs/{id}/eval",
    ),
    _op("runs_eval_get", "Get the latest LOOP run evaluation", "GET", "/api/runs/{id}/eval", True),
    _op(
        "runs_eval_apply",
        "Apply selected evaluation recommendations to the current LOOP or agent after user confirmation. Body: {evalId, recommendationIds}",
        "POST",
        "/api/runs/{id}/eval/apply",
    ),
    _op("runs_telemetry_list", "Page through Run telemetry", "GET", "/api/runs/{id}/telemetry", True),
    _op("runs_logs_list", "Page through Run worker logs", "GET", "/api/runs/{id}/logs", True),
    _op("runs_logs_download", "Download complete Run worker logs", "GET", "/api/runs/{id}/logs.txt", True),
    _op("runs_artifact_get", "Read an immutable Run artifact", "GET", "/api/runs/{id}/artifacts/{artifactId}", True),
    _op("runs_approve", "Approve a waiting Run", "POST", "/api/runs/{id}/approve"),
    _op("runs_pass", "Manually pass a failed script node and continue downstream", "POST", "/api/runs/{id}/pass"),
    _op("runs_reject", "Reject a waiting Run back to a node", "POST", "/api/runs/{id}/reject"),
    _op("runs_retry", "Retry a failed or cancelled Run", "POST", "/api/runs/{id}/retry"),
    _op("runs_decline_retry", "Decline a requested Run retry", "POST", "/api/runs/{id}/decline-retry"),
    _op("runs_cancel", "Cancel an active Run", "POST", "/api/runs/{id}/cancel"),
    _op("runs_pause", "Pause an active Run at its current node", "POST", "/api/runs/{id}/pause"),
    _op("runs_resume", "Resume a paused Run with optional human context", "POST", "/api/runs/{id}/resume"),
    _op("runs_refresh_sop", "Update a stopped Run to the latest LOOP definition", "POST", "/api/runs/{id}/refresh-sop"),
    _op("sync_config_get", "Get external tracker sync configuration", "GET", "/api/sync/config", True),
    _op("sync_config_save", "Save external tracker sync configuration", "PUT", "/api/sync/config"),
    _op("sync_start", "Start an asynchronous external tracker sync", "POST", "/api/sync/now"),
    _op("sync_logs_list", "List external tracker sync logs", "GET", "/api/sync/logs", True),
    _op("sync_status_get", "Get external tracker sync status", "GET", "/api/sync/status", True),
    _op("sync_issue_create", "Create an issue through a configured external tracker connector", "POST", "/api/sync/create"),
    _op(
        "notification_bots_list",
        "List configured project notification Bots and bound chat names/types. Requires projectId. Bot ID here is a platform reference; credentials are never returned.",
        "GET",
        "/api/notification-bots",
        True,
    ),
    _op("shared_schedule_tasks_list", "List latest immutable shared AI task definitions", "GET", "/api/shared-schedule-tasks", True),
    _op("shared_schedule_versions_list", "List published versions for a shared AI task", "GET", "/api/shared-schedule-tasks/{id}/versions", True),
    _op(
        "schedule_jobs_publish",
        "Publish a credential-free shared AI task version from an independent task. baseVersion is required for optimistic concurrency.",
        "POST",
        "/api/schedule-jobs/{id}/publish",
    ),
    _op("schedule_jobs_list", "List scheduled LOOP jobs", "GET", "/api/schedule-jobs", True),
    _op(
        "schedule_job_executions_list",
        "List schedule job executions newest first: status, error, durationMs, AI reply summary and the runs[] (issueId, runId) each execution "
        "dispatched. Look up a Trace ID copied from the schedule execution panel or a scheduler log line (trace=...) with query.traceId; filter "
        "by jobId or status (running/success/failed/waiting). Follow runs[].runId with runs_get.",
        "GET",
        "/api/schedule-job-executions",
        True,
    ),
    _op(
        "schedule_jobs_save",
        "Create or update a scheduled job. Two exclusive kinds: trigger jobs (skipDispatch=false, require workflowId) scan issues in issueStatuses "
        "(backlog/todo/in_progress/in_review/blocked; default backlog+todo), run baseline guard, and dispatch LOOP with optional maxDispatch "
        "(1-10 successful issue dispatches per execution; omitted or 0 defaults to 10). AI jobs (skipDispatch=true, require assistantPrompt or "
        "sharedTaskId+sharedTaskVersion+parameterValues) run a prompt using the executor and model selected by assistantModel (for example "
        "codex:<model>). Omit assistantModel to use the execution account's default. Set timeoutMinutes (1-240; omitted or 0 defaults to 30). "
        "Timing is intervalSec or 5-field cron (Asia/Shanghai). Optional notifications bind up to 3 configured project Bots (botId, events "
        "succeeded/failed, template, contentMode template/ai, aiInstruction). Use notification_bots_list to select an existing Bot. AI content "
        "reuses this task output; {{task.name}}, {{result}} and {{ai.summary}} are supported.",
        "PUT",
        "/api/schedule-jobs",
    ),
    _op("schedule_jobs_delete", "Delete a scheduled LOOP job", "DELETE", "/api/schedule-jobs/{id}"),
    _op(
        "schedule_jobs_run",
        "Start a scheduled job on the server and return immediately (lastStatus=running). Closing the client does not cancel it; poll schedule_jobs_list until lastStatus leaves running.",
        "POST",
        "/api/schedule-jobs/{id}/run",
    ),
    _op(
        "assistant_sessions_list",
        "List the assistant conversations the caller may read: their own sessions, LOOP shared sessions of authorized runs, and conversations "
        "of projects they belong to. Use it to resolve a chat session link before reading it.",
        "GET",
        "/api/assistant/sessions",
        True,
    ),
    _op(
        "assistant_sessions_get",
        "Read one assistant conversation transcript by session id (the chatSession value in a Studio conversation link), including messages, "
        "title, model, issueId, runId and projectId.",
        "GET",
        "/api/assistant/sessions/{id}",
        True,
    ),
    _op("assistant_tasks_list", "List Studio AI assistant scheduled prompts for the current user", "GET", "/api/assistant/tasks", True),
    _op(
        "assistant_tasks_save",
        "Legacy API to create or update an assistant scheduled prompt, optionally with project Bot notifications using the same notifications "
        "schema as schedule_jobs_save. Studio no longer starts a ticker; prefer a skipDispatch schedule_jobs AI task.",
        "PUT",
        "/api/assistant/tasks",
    ),
    _op("assistant_tasks_delete", "Delete a Studio AI assistant scheduled prompt", "DELETE", "/api/assistant/tasks/{id}"),
    _op("assistant_tasks_run", "Run a Studio AI assistant scheduled prompt immediately", "POST", "/api/assistant/tasks/{id}/run"),
)


def public_operations() -> list[Operation]:
    """The canonical MCP capability manifest (internal worker signals excluded)."""
    return list(_OPERATIONS)