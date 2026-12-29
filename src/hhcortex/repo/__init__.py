"""MySQL access for the Python backend.

MySQL is the only
production datasource (``AGENTFLOW_MYSQL_DSN``), the pool is bounded, and only
incremental DDL runs at connect time —baseline schema, data migrations and
seed rows are plain SQL scripts under ``migrations/`` applied by the operator.

The ``user:pass@tcp(host:port)/db?params`` DSN form is accepted and translated to a SQLAlchemy URL. Domain repos take the shared engine (``UsersRepo(store.engine)``) and the store exposes them as cached properties.
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from . import (
    analytics,
    assistant,
    assistant_activity,
    assistant_meta,
    assistant_runtime,
    assistant_shared,
    bot_chat,
    bot_interactions,
    bot_native_sessions,
    bot_pending_drafts,
    bot_retention,
    business_domains,
    catalog,
    catalog_files,
    conversation_sandbox,
    delivery,
    engine_instances,
    evolution,
    git_credentials,
    issue_sidebar,
    issues,
    knowledge_legacy,
    mcp_batch,
    notifications,
    platform_settings,
    project_credentials,
    projects,
    projects_sop_detection,
    requirement,
    runners,
    schedule_trigger_config,
    shared_schedules,
    tasks,
    tokens,
    users,
    users_aux,
)
from .analytics import AnalyticsRepo
from .assistant import (
    AssistantCoreMixin,
    AssistantExecutionLockedError,
    AssistantPersonalWorkspaceProjectError,
    AssistantProjectCredentialUnavailableError,
    AssistantRepo,
    AssistantSessionNotFoundError,
    AssistantSessionProjectChangedError,
    AssistantSessionTitleLockedError,
    assistant_json_argument,
    assistant_message_wire_for_compare,
    assistant_record_id,
    assistant_task_completion,
    assistant_title_from_messages,
    decode_assistant_session_payload,
    derive_assistant_participants,
    encode_assistant_session,
    inferred_assistant_session_source,
    merge_assistant_credential_observations,
    stamp_assistant_task,
    unix_milli,
)
from .assistant_activity import (
    ASSISTANT_ACTIVITY_CHUNK_BYTES,
    AssistantActivityMixin,
    assistant_activity_refs,
    split_assistant_activity,
)
from .assistant_meta import (
    ASSISTANT_DEFAULT_TITLE,
    ASSISTANT_MESSAGE_COUNT_CHUNK,
    ASSISTANT_SEARCH_CHUNK,
    ASSISTANT_SESSION_ID_CHUNK,
    ASSISTANT_TITLE_BACKFILL_CHUNK,
    AssistantMetaMixin,
    assistant_messages_contain,
    cli_failure_matches,
    rewrite_cli_failure_messages,
    session_uses_engine,
)
from .assistant_runtime import (
    ASSISTANT_HEARTBEAT_TIMEOUT,
    AssistantGenerationEndedError,
    AssistantGenerationLease,
    AssistantGenerationState,
    AssistantPreferencesKeep,
    AssistantReplyNotFoundError,
    AssistantRuntimeMixin,
    initial_generation_diagnostics,
)
from .assistant_shared import (
    ASSISTANT_SHARED_BRANCH_PREFIX,
    ASSISTANT_SHARED_ID_LIKE,
    ASSISTANT_SHARED_PREFIX,
    AssistantSharedMixin,
    AssistantSharedSessionNotFoundError,
    project_shared_assistant_session,
    run_assistant_session_id,
    valid_shared_assistant_session,
)
from .bot_chat import (
    BotChatMixin,
    BotClarifyActiveError,
    BotClarifyUnchangedError,
    bot_issue_origin_id,
)
from .bot_credentials import (
    FORMAT_ENCRYPTED,
    FORMAT_PLAINTEXT,
    BotCredentialsMixin,
    CredentialReport,
    bot_credential_aad,
    bot_route_aad,
)
from .bot_interactions import (
    BotConnectionNotFoundError,
    BotConversationNotFoundError,
    BotDeleted,
    BotFenceConfig,
    BotInteractionNotFoundError,
    BotInteractionsRepo,
    BotLease,
    BotLeaseLost,
    BotLeaseLow,
    BotPushTargetUnverified,
    BotRetentionPolicy,
    BotRetentionResult,
    BotRouteExpired,
    BotSendOutcome,
    BotSendPolicy,
    BotStateConflict,
    batched_retention,
    bot_backoff_us,
    bot_conversation_id,
    bot_message_id,
    cleared_route,
    connection_from_row,
    db_clock_override_us,
    db_now_us,
    db_now_us_sql,
    interaction_from_row,
    is_zero_time,
    new_bot_session_id,
    random_hex,
    set_db_clock_override,
    truncate_bot_detail,
)
from .bot_native_sessions import BotNativeSession, BotNativeSessionsMixin
from .bot_pending_drafts import (
    BOT_DRAFT_CANCELLED,
    BOT_DRAFT_EXECUTED,
    BOT_DRAFT_EXECUTING,
    BOT_DRAFT_EXECUTING_STALE,
    BOT_DRAFT_EXPIRED,
    BOT_DRAFT_FAILED,
    BOT_DRAFT_NEEDS_REVIEW,
    BOT_DRAFT_PENDING,
    BOT_DRAFT_TTL,
    BotDraftNotPendingError,
    BotDraftTamperedError,
    BotPendingDraftsMixin,
    bot_draft_hash,
    cancel_bot_drafts_where,
)
from .bot_retention import (
    BOT_NATIVE_CLEANUP_ERROR,
    BOT_NATIVE_CLEANUP_MISSING,
    BOT_NATIVE_CLEANUP_REMOVED,
    BOT_NATIVE_CLEANUP_UNSUPPORTED,
    BotNativeCleanup,
    BotNativeCleanupResult,
    BotRetentionMixin,
)
from .business_domains import BusinessDomainsRepo
from .catalog import (
    ERR_SCHEDULE_JOB_CHANGED,
    MAX_SCHEDULE_JOB_EXECUTIONS_PER_JOB,
    SCHEDULE_EXECUTION_STATS_RETENTION,
    CatalogRepo,
    baseline_align_resolver_agent,
    bind_default_workflow,
    built_in_executor,
    built_in_executor_for_kind,
    built_in_executors,
    default_workflow_id,
    generic_docker_sandbox,
    project_issue_workflow_id,
)
from .catalog_files import SkillChangedError, SkillExistsError, SkillFileInput
from .conversation_sandbox import (
    ConversationSandboxMixin,
    validate_conversation_sandbox,
)
from .delivery import DeliveryError, DeliveryRepo
from .engine_instances import EngineInstance, EngineInstancesRepo
from .errors import (
    BusinessAssignmentConflictError,
    BusinessAssignmentForbiddenError,
    BusinessDomainConflictError,
    BusinessDomainNotFoundError,
    RunDecisionStaleError,
    RunLeaseHeldError,
    RunLeaseLostError,
    RunWorkspaceBoundError,
    WorkspaceCheckpointBackoffError,
    WorkspaceInUseError,
    _mysql_error_number,
)
from .evolution import EvoBusyError, EvolutionRepo, EvoParallelError, EvoStaleError
from .git_credentials import (
    GitCredentialMixin,
    GitHTTPCredentialExistsError,
    GitHTTPCredentialManagedError,
    GitHTTPHostChangedError,
    GitHTTPHostTrustRepo,
    GitHTTPHostUnauthorizedError,
    GitHTTPSHostChangedError,
    GitHTTPSHostChoice,
    GitHTTPTokenRequiredError,
    GitSSHKeyExistsError,
    HTTPSHostTrustRepo,
    PlatformGitHTTPHost,
    PlatformGitHTTPSHost,
    PlatformGitSSHHost,
    PlatformGitSSHHostChangedError,
    RecordNotFoundError,
    SSHHostTrustRepo,
    format_managed_git_credential,
    managed_git_host,
    managed_git_http_credential,
    normalize_ssh_host_public_keys,
    rand_text,
)
from .helpers import (
    issue_bound_to_tracker,
    parse_stored_gongfeng_issue_id,
    restore_tracker_binding,
    storage_info,
)
from .insights import (
    ERR_INSIGHT_CONFLICT,
    InsightConflictError,
    InsightExecutionRow,
    InsightsRepo,
)
from .issue_sidebar import (
    SIDEBAR_BATCH_SIZE,
    IssueSidebarMixin,
    SidebarIssue,
    issue_sidebar_identities,
)
from .issues import (
    ISSUE_ATTACHMENT_KIND_HTML,
    ISSUE_ATTACHMENT_KIND_IMAGE,
    ISSUE_ATTACHMENT_KIND_MARKDOWN,
    IssueAttachment,
    IssueAttachmentCountLimitError,
    IssueAttachmentTotalLimitError,
    IssueBusyError,
    IssueCloseBusyError,
    IssueDeletionMode,
    IssueForceRequiredError,
    IssueImage,
    IssueNotFoundError,
    IssuesRepo,
    IssueSucceededError,
)
from .knowledge import (
    KnowledgeRepo,
    connector_config_equal,
    knowledge_connector_from_row,
    normalize_connector_config,
    reset_prune_clock,
    should_prune_knowledge_usage_events,
    usage_caller_from_row,
)
from .knowledge_legacy import KNOWLEDGE_SETTINGS_ID, KnowledgeLegacyMixin
from .mcp_batch import (
    ERR_MCP_IMPORT_DUPLICATE_ID,
    ERR_MCP_SERVER_CHANGED,
    MCPImportDuplicateIDError,
    MCPServerChange,
    MCPServerChangedError,
    MCPServersBatchMixin,
)
from .notifications import (
    NOTIFICATION_TERMINAL,
    BotConfigChanged,
    BotImmutableField,
    BotTenantCandidateMismatch,
    InteractiveBotAlreadyExists,
    NotificationBotNotFoundError,
    NotificationDeliveryNotFoundError,
    NotificationPushResult,
    NotificationsRepo,
    NotificationTargetUnverified,
    approval_reminder_time,
    bot_from_row,
    bot_payload_json,
    bot_row_values,
    bot_run_origin,
    bot_start_origin,
    delivery_from_row,
    delivery_values,
    notification_event_selected,
    notification_run_project,
    notification_status,
    notification_trigger,
    run_has_node_failure_event,
    run_notification_bindings,
)
from .platform_settings import PLATFORM_SETTINGS_ID, PlatformSettingsRepo
from .previews import (
    PreviewNotFoundError,
    PreviewsRepo,
    new_preview_id,
    preview_from_row,
    preview_not_found,
    preview_row_values,
    session_from_row,
)
from .project_credentials import (
    ProjectCredentialDataError,
    ProjectCredentialDecryptError,
    ProjectCredentialKeyError,
    ProjectCredentialMetadataError,
    ProjectCredentialNameError,
    ProjectCredentialsRepo,
    ProjectCredentialUnavailableError,
    project_credential_cipher,
)
from .projects import ProjectConflictError, ProjectsRepo, project_members_version
from .projects_sop_detection import (
    ProjectsSOPDetectionMixin,
    SOPDetectionProject,
)
from .rooms import RoomSignal, RoomsRepo
from .run_admission import (
    PROJECT_AUTO_BUCKET_PREFIX,
    RUNNER_BUCKET_PREFIX,
    AdmissionLockRequired,
    AdmissionScope,
    PlatformAdmissionBucketKey,
    ProjectRunLimit,
    RunAdmissionMixin,
    RunnerAdmissionInfo,
    admission_bucket_key,
    admission_buckets,
    admission_transaction,
    append_admission_run_event,
    canonical_admission_bucket_key,
    lock_admission_gate,
    mark_run_queued,
    queued_message,
    release_run_admission,
    run_admission_bucket_key,
    runner_admission_bucket_key,
    unbound_project_auto_run,
)
from .run_auto_admission import (
    AUTO_QUEUE_PAGE_SIZE,
    AutoAssignEvaluator,
    AutoAssignPlan,
    RunAutoAdmissionMixin,
    valid_project_auto_run,
)
from .runners import (
    RunnerDefaults,
    RunnerNotFoundError,
    RunnerProjectDeniedError,
    RunnerProjectView,
    RunnerRenameForbiddenError,
    RunnerShareForbiddenError,
    RunnersRepo,
    RunnerTaskLeaseLostError,
    RunnerTaskNotClaimableError,
    scrub_runner_task_credentials,
)
from .runs import (
    DEFAULT_LOG_PAGE_SIZE,
    MAX_LOG_DUMP,
    MAX_LOG_PAGE_SIZE,
    LogPage,
    RunsRepo,
    TelemetryPage,
    artifact_from_row,
    clamp_page_limit,
    clip_utf8_column,
    is_top_level_sop,
    keep_conversation_run_fields,
    normalize_artifact_id,
    repositories_json_value,
    run_active_duration,
    run_artifact_count,
    run_duration,
    run_ended_at,
    run_execution_duration,
    run_from_row,
    run_row_values,
    run_wait_duration,
    summarize_node,
)
from .runs_extra import (
    MAX_RUN_EVALS_PER_RUN,
    SOP_DETECTION_ID_PREFIX,
    WORKSPACE_EDIT_TTL,
    RunIssueAsset,
    RunsExtrasMixin,
    SidebarRunMeta,
    read_artifact_blob,
    save_artifact_blob,
    workspace_paused,
)
from .schedule_jobs import (
    ScheduleJobExecutionPageQuery,
    ScheduleJobExecutionQuery,
    ScheduleJobsMixin,
    payload_verbatim_parts,
)
from .schedule_trigger_config import (
    ERR_PROJECT_TRIGGER_CONFIG_EXISTS,
    ProjectTriggerConfigExistsError,
    ProjectTriggerConfigMixin,
)
from .shared_schedules import (
    ERR_SHARED_SCHEDULE_REFERENCES,
    ERR_SHARED_SCHEDULE_VERSION_CONFLICT,
    SharedScheduleReferencesError,
    SharedSchedulesMixin,
    SharedScheduleVersionConflictError,
)
from .spaces import ArtifactConflictError, SpacesRepo
from .tasks import TasksRepo
from .tokens import (
    APITokenDecryptError,
    APITokenNotFoundError,
    APITokenNotRetrievableError,
    TokensRepo,
    api_token_aad,
    api_token_fallback_aead,
)
from .users import (
    BUILTIN_PLATFORM_ADMINS,
    LOGIN_TAKEN_MESSAGE,
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    PLATFORM_ADMINS_ENV,
    PLATFORM_ROLE_ADMIN,
    BotBindingChallengeError,
    BotBindingCodeError,
    BotBindingPendingError,
    BotBindingRateLimitedError,
    LoginTakenError,
    PasswordLengthError,
    PlatformAdminRecord,
    User,
    UserNotFoundError,
    UsersRepo,
    bot_identity_id,
    env_platform_admins,
    is_allowlisted_platform_admin,
    is_builtin_platform_admin,
    is_domain_platform_admin,
    mask_bot_sender,
)
from .users_aux import (
    CODEBUDDY_SPONSOR_LOGIN_ENV,
    MAX_SHARED_CODEBUDDY_MODELS,
    PLATFORM_CODEBUDDY_KEY_ID,
    SPONSORED_CODEBUDDY_MODEL,
    AuthIntegrationMixin,
    CodeBuddySponsorMixin,
    PlatformCodeBuddyKeyStatus,
    PlatformCodeBuddyKeyUpdate,
    SharedCodeBuddyKey,
    SharedCodeBuddyKeyRequiredError,
    SharedCodeBuddyModelsRequiredError,
    decode_shared_models,
)
from .workspace_checkpoints import (
    WORKSPACE_CHECKPOINT_ARCHIVE_BYTES,
    WORKSPACE_CHECKPOINT_CHUNK_BYTES,
    WORKSPACE_CHECKPOINT_INLINE_BYTES,
    WORKSPACE_RESTORE_INTERRUPTED,
    WORKSPACE_USE_TERM,
    WorkspaceCheckpoint,
    WorkspaceCheckpointMixin,
    checkpoint_from_row,
    has_active_sop_tree,
    read_workspace_checkpoint,
    read_workspace_checkpoint_archive,
    sop_workspace_idle_at,
)

ENV_DSN = "AGENTFLOW_MYSQL_DSN"
MAX_OPEN_CONNS = 32
MAX_IDLE_CONNS = 8
CONN_MAX_LIFETIME_SECONDS = 30 * 60

_GO_DSN_RE = re.compile(r"^(?P<userinfo>.*)@tcp\((?P<host>[^)]*)\)/(?P<database>[^?]*)(?:\?(?P<params>.*))?$")


class StoreConfigError(RuntimeError):
    """Configuration problem that prevents opening the store."""


def _parse_go_dsn(dsn: str) -> str | None:
    """Translate a MySQL driver DSN to an asyncmy SQLAlchemy URL."""
    match = _GO_DSN_RE.match(dsn)
    if not match:
        return None
    userinfo = match.group("userinfo")
    if ":" in userinfo:
        user, _, password = userinfo.partition(":")
    else:
        user, password = userinfo, ""
    host, port = match.group("host"), "3306"
    if ":" in host:
        host, _, port = host.rpartition(":")
    database = match.group("database")
    user_q = quote(user, safe="")
    pass_q = quote(password, safe="")
    auth = f"{user_q}:{pass_q}@" if userinfo else ""
    return f"mysql+asyncmy://{auth}{host}:{port}/{database}"


def normalize_dsn(dsn: str) -> str:
    """Normalize a MySQL DSN to a SQLAlchemy async URL."""
    dsn = dsn.strip()
    go_url = _parse_go_dsn(dsn)
    if go_url is not None:
        return go_url
    if dsn.startswith("mysql://"):
        return "mysql+asyncmy://" + dsn[len("mysql://") :]
    if dsn.startswith("mysql+pymysql://"):
        return "mysql+asyncmy://" + dsn[len("mysql+pymysql://") :]
    if dsn.startswith("mysql+asyncmy://"):
        return dsn
    raise StoreConfigError("unsupported AGENTFLOW_MYSQL_DSN format")


@dataclass
class EnginePool:
    """Pool bounds that mirror database/sql's SetMaxOpen/SetMaxIdle/SetConnMaxLifetime."""

    max_open: int = MAX_OPEN_CONNS
    max_idle: int = MAX_IDLE_CONNS
    max_lifetime: int = CONN_MAX_LIFETIME_SECONDS


def _patch_asyncmy_ping(engine: AsyncEngine) -> None:
    """Make pool_pre_ping call ping(False) on the asyncmy adapter.

    SQLAlchemy's MySQLDialect_asyncmy inherits MySQLDialect_pymysql.do_ping,
    which decides the ping call style from PyMySQL's ping() signature. With
    PyMySQL >= 1.2 (ping(reconnect=False)) it calls ping() without arguments,
    but the asyncmy adapter's ping(self, reconnect) requires the argument.
    """
    dialect = engine.sync_engine.dialect
    if dialect.driver != "asyncmy":
        return

    def _do_ping(dbapi_connection):
        dbapi_connection.ping(False)
        return True

    dialect.do_ping = _do_ping  # type: ignore[method-assign]


def create_engine(dsn: str, pool: EnginePool | None = None) -> AsyncEngine:
    """Create the MySQL engine for a MySQL or SQLAlchemy DSN."""
    url = normalize_dsn(dsn)
    bounds = pool or EnginePool()
    engine = create_async_engine(
        url,
        pool_size=bounds.max_idle,
        max_overflow=max(0, bounds.max_open - bounds.max_idle),
        pool_recycle=bounds.max_lifetime,
        pool_pre_ping=True,
        connect_args={"charset": "utf8mb4"},
    )
    _patch_asyncmy_ping(engine)
    return engine


def resolve_dsn(dsn: str = "") -> str:
    """Pick the explicit DSN or AGENTFLOW_MYSQL_DSN; an empty DSN is an error."""
    value = (dsn or "").strip() or os.environ.get(ENV_DSN, "").strip()
    if not value:
        raise StoreConfigError(
            "AGENTFLOW_MYSQL_DSN 未配置：MySQL 是唯一数据源，缺少 DSN 时拒绝启动"
        )
    return value


@dataclass
class MysqlStore:
    """Thin owner of an async engine shared by every domain repo."""

    engine: AsyncEngine
    credential_keyring: object | None = None
    _repos: dict[str, object] = field(default_factory=dict, repr=False)

    async def ping(self) -> None:
        async with self.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def close(self) -> None:
        await self.engine.dispose()

    def dialect(self) -> str:
        return self.engine.dialect.name

    def is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    def set_credential_keyring(self, keyring: object | None) -> None:
        self.credential_keyring = keyring

    def _repo(self, key: str, factory):
        repo = self._repos.get(key)
        if repo is None:
            repo = factory(self.engine)
            self._repos[key] = repo
        return repo

    @property
    def users(self) -> UsersRepo:
        return self._repo(
            "users",
            lambda engine: UsersRepo(
                engine,
                git_http_hosts=self.git_http_hosts,
                credential_keyring=lambda: self.credential_keyring,
            ),
        )  # type: ignore[return-value]

    @property
    def catalog(self) -> CatalogRepo:
        return self._repo(
            "catalog",
            lambda engine: CatalogRepo(engine, notifications=self.notifications),
        )  # type: ignore[return-value]

    @property
    def bot_interactions(self) -> BotInteractionsRepo:
        return self._repo("bot_interactions", BotInteractionsRepo)  # type: ignore[return-value]

    @property
    def notifications(self) -> NotificationsRepo:
        return self._repo(
            "notifications",
            lambda engine: NotificationsRepo(
                engine,
                users=self.users,
                projects=self.projects,
                issues=self.issues,
                interactions=self.bot_interactions,
            ),
        )  # type: ignore[return-value]

    @property
    def projects(self) -> ProjectsRepo:
        return self._repo("projects", ProjectsRepo)  # type: ignore[return-value]

    @property
    def project_credentials(self) -> ProjectCredentialsRepo:
        return self._repo(
            "project_credentials",
            lambda engine: ProjectCredentialsRepo(engine, projects=self.projects),
        )  # type: ignore[return-value]

    @property
    def tokens(self) -> TokensRepo:
        return self._repo(
            "tokens", lambda engine: TokensRepo(engine, lambda: self.credential_keyring)
        )  # type: ignore[return-value]

    @property
    def tasks(self) -> TasksRepo:
        return self._repo("tasks", TasksRepo)  # type: ignore[return-value]

    @property
    def platform_settings(self) -> PlatformSettingsRepo:
        return self._repo("platform_settings", PlatformSettingsRepo)  # type: ignore[return-value]

    @property
    def issues(self) -> IssuesRepo:
        return self._repo(
            "issues",
            lambda engine: IssuesRepo(
                engine, projects=self.projects, users=self.users, tasks=self.tasks
            ),
        )  # type: ignore[return-value]

    @property
    def business_domains(self) -> BusinessDomainsRepo:
        return self._repo("business_domains", BusinessDomainsRepo)  # type: ignore[return-value]

    @property
    def engine_instances(self) -> EngineInstancesRepo:
        return self._repo("engine_instances", EngineInstancesRepo)  # type: ignore[return-value]

    @property
    def assistant(self) -> AssistantRepo:
        return self._repo(
            "assistant",
            lambda engine: AssistantRepo(
                engine, users=self.users, notifications=self.notifications
            ),
        )  # type: ignore[return-value]

    @property
    def runners(self) -> RunnersRepo:
        return self._repo(
            "runners",
            lambda engine: RunnersRepo(
                engine, projects=self.projects, assistant=self.assistant
            ),
        )  # type: ignore[return-value]

    @property
    def runs(self) -> RunsRepo:
        return self._repo(
            "runs",
            lambda engine: RunsRepo(
                engine,
                projects=self.projects,
                issues=self.issues,
                catalog=self.catalog,
                runners=self.runners,
                notifications=self.notifications,
                assistant=self.assistant,
            ),
        )  # type: ignore[return-value]

    @property
    def knowledge(self) -> KnowledgeRepo:
        return self._repo("knowledge", KnowledgeRepo)  # type: ignore[return-value]

    @property
    def insights(self) -> InsightsRepo:
        return self._repo("insights", InsightsRepo)  # type: ignore[return-value]

    @property
    def analytics(self) -> AnalyticsRepo:
        return self._repo(
            "analytics",
            lambda engine: AnalyticsRepo(
                engine,
                runs=self.runs,
                catalog=self.catalog,
                delivery=self.delivery,
                issues=self.issues,
                tasks=self.tasks,
                projects=self.projects,
                insights=self.insights,
            ),
        )  # type: ignore[return-value]

    @property
    def delivery(self) -> DeliveryRepo:
        return self._repo(
            "delivery",
            lambda engine: DeliveryRepo(
                engine,
                issues=self.issues,
                tasks=self.tasks,
                catalog=self.catalog,
                runs=self.runs,
                projects=self.projects,
            ),
        )  # type: ignore[return-value]

    @property
    def evolution(self) -> EvolutionRepo:
        return self._repo(
            "evolution",
            lambda engine: EvolutionRepo(engine, catalog=self.catalog),
        )  # type: ignore[return-value]

    @property
    def rooms(self) -> RoomsRepo:
        return self._repo("rooms", RoomsRepo)  # type: ignore[return-value]

    @property
    def spaces(self) -> SpacesRepo:
        return self._repo("spaces", SpacesRepo)  # type: ignore[return-value]

    @property
    def previews(self) -> PreviewsRepo:
        return self._repo("previews", PreviewsRepo)  # type: ignore[return-value]

    @property
    def git_http_hosts(self) -> GitHTTPHostTrustRepo:
        return self._repo("git_http_hosts", GitHTTPHostTrustRepo)  # type: ignore[return-value]

    @property
    def https_hosts(self) -> HTTPSHostTrustRepo:
        return self._repo("https_hosts", HTTPSHostTrustRepo)  # type: ignore[return-value]

    @property
    def ssh_hosts(self) -> SSHHostTrustRepo:
        return self._repo("ssh_hosts", SSHHostTrustRepo)  # type: ignore[return-value]


async def open_store(dsn: str = "", *, pool: EnginePool | None = None) -> MysqlStore:
    """Connect to MySQL and verify the connection, mirroring repo.Open."""
    raw = resolve_dsn(dsn)
    try:
        engine = create_engine(raw, pool)
    except StoreConfigError:
        raise
    except Exception as err:
        raise StoreConfigError(f"mysql open: {err}") from err
    store = MysqlStore(engine)
    try:
        await store.ping()
    except Exception as err:
        await store.close()
        raise StoreConfigError(f"mysql ping: {err}") from err
    return store


async def retry_deadlock(
    transaction, *, attempts: int = 6, base_delay: float = 0.005, max_delay: float = 0.08
):
    """Rerun a write MySQL rolled back as a deadlock victim (error 1213).

    RetryDeadlock sleeps 1<<attempt * 5ms for its six attempts (5-80ms). Callers
    that expect heavy contention may raise ``attempts``; the delay stays capped
    so a burst of victims never stalls for minutes.
    """
    for attempt in range(attempts):
        try:
            return await transaction()
        except Exception as err:
            if _mysql_error_number(err) == 1213 and attempt < attempts - 1:
                await asyncio.sleep(min((1 << min(attempt, 5)) * base_delay, max_delay))
                continue
            raise
    raise AssertionError("unreachable")


# --- incremental DDL ---------------------------------------------------------

# Only missing tables/columns are added; existing column definitions are never
# altered and no data is touched. Tables are created idempotently and columns
# are checked against information_schema first because MySQL 8 does not
# support `ADD COLUMN IF NOT EXISTS`.
INCREMENTAL_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS local_accounts (
        user_id BIGINT NOT NULL PRIMARY KEY,
        password_hash VARCHAR(128) NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
)

INCREMENTAL_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("users", "disabled_at", "ALTER TABLE users ADD COLUMN disabled_at DATETIME(3) NULL"),
    (
        "users",
        "disabled_by",
        "ALTER TABLE users ADD COLUMN disabled_by VARCHAR(64) NOT NULL DEFAULT ''",
    ),
)

_COLUMN_EXISTS_SQL = (
    "SELECT COUNT(*) FROM information_schema.COLUMNS "
    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table AND COLUMN_NAME = :column"
)


async def auto_migrate_incremental(store: MysqlStore) -> None:
    """Apply the incremental DDL the Python entry points own."""
    if not store.is_mysql():
        return
    async with store.engine.begin() as conn:
        for statement in INCREMENTAL_DDL:
            await conn.execute(text(statement))
        for table, column, ddl in INCREMENTAL_COLUMNS:
            count = (
                await conn.execute(
                    text(_COLUMN_EXISTS_SQL), {"table": table, "column": column}
                )
            ).scalar()
            if not count:
                await conn.execute(text(ddl))


# --- Test store construction ---

_test_seq = 0
_test_seq_lock = threading.Lock()


async def open_test(path: str | os.PathLike[str] | None = None) -> MysqlStore:
    """Ephemeral sqlite-backed store for tests only (production uses open_store).

    Without *path* every call gets its own isolated in-memory database; a file
    path keeps the data across engines/event loops, like a scratch MySQL.
    """
    global _test_seq
    if path is not None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{Path(path).as_posix()}")
    else:
        with _test_seq_lock:
            _test_seq += 1
            seq = _test_seq
        engine = create_async_engine(
            f"sqlite+aiosqlite:///file:agentflow_test_{seq}?mode=memory&cache=shared&uri=true"
        )
    store = MysqlStore(engine)
    from . import opentest

    await opentest.prepare(store)
    return store


__all__ = [
    "ASSISTANT_ACTIVITY_CHUNK_BYTES",
    "ASSISTANT_DEFAULT_TITLE",
    "ASSISTANT_HEARTBEAT_TIMEOUT",
    "ASSISTANT_MESSAGE_COUNT_CHUNK",
    "ASSISTANT_SEARCH_CHUNK",
    "ASSISTANT_SESSION_ID_CHUNK",
    "ASSISTANT_SHARED_BRANCH_PREFIX",
    "ASSISTANT_SHARED_ID_LIKE",
    "ASSISTANT_SHARED_PREFIX",
    "ASSISTANT_TITLE_BACKFILL_CHUNK",
    "AUTO_QUEUE_PAGE_SIZE",
    "BOT_DRAFT_CANCELLED",
    "BOT_DRAFT_EXECUTED",
    "BOT_DRAFT_EXECUTING",
    "BOT_DRAFT_EXECUTING_STALE",
    "BOT_DRAFT_EXPIRED",
    "BOT_DRAFT_FAILED",
    "BOT_DRAFT_NEEDS_REVIEW",
    "BOT_DRAFT_PENDING",
    "BOT_DRAFT_TTL",
    "BOT_NATIVE_CLEANUP_ERROR",
    "BOT_NATIVE_CLEANUP_MISSING",
    "BOT_NATIVE_CLEANUP_REMOVED",
    "BOT_NATIVE_CLEANUP_UNSUPPORTED",
    "BUILTIN_PLATFORM_ADMINS",
    "CODEBUDDY_SPONSOR_LOGIN_ENV",
    "DEFAULT_LOG_PAGE_SIZE",
    "ENV_DSN",
    "ERR_INSIGHT_CONFLICT",
    "ERR_MCP_IMPORT_DUPLICATE_ID",
    "ERR_MCP_SERVER_CHANGED",
    "ERR_PROJECT_TRIGGER_CONFIG_EXISTS",
    "ERR_SCHEDULE_JOB_CHANGED",
    "ERR_SHARED_SCHEDULE_REFERENCES",
    "ERR_SHARED_SCHEDULE_VERSION_CONFLICT",
    "FORMAT_ENCRYPTED",
    "FORMAT_PLAINTEXT",
    "INCREMENTAL_COLUMNS",
    "INCREMENTAL_DDL",
    "ISSUE_ATTACHMENT_KIND_HTML",
    "ISSUE_ATTACHMENT_KIND_IMAGE",
    "ISSUE_ATTACHMENT_KIND_MARKDOWN",
    "KNOWLEDGE_SETTINGS_ID",
    "LOGIN_TAKEN_MESSAGE",
    "MAX_LOG_DUMP",
    "MAX_LOG_PAGE_SIZE",
    "MAX_PASSWORD_LENGTH",
    "MAX_RUN_EVALS_PER_RUN",
    "MAX_SCHEDULE_JOB_EXECUTIONS_PER_JOB",
    "MAX_SHARED_CODEBUDDY_MODELS",
    "MIN_PASSWORD_LENGTH",
    "NOTIFICATION_TERMINAL",
    "PLATFORM_ADMINS_ENV",
    "PLATFORM_CODEBUDDY_KEY_ID",
    "PLATFORM_ROLE_ADMIN",
    "PLATFORM_SETTINGS_ID",
    "PROJECT_AUTO_BUCKET_PREFIX",
    "RUNNER_BUCKET_PREFIX",
    "SCHEDULE_EXECUTION_STATS_RETENTION",
    "SIDEBAR_BATCH_SIZE",
    "SOP_DETECTION_ID_PREFIX",
    "SPONSORED_CODEBUDDY_MODEL",
    "WORKSPACE_CHECKPOINT_ARCHIVE_BYTES",
    "WORKSPACE_CHECKPOINT_CHUNK_BYTES",
    "WORKSPACE_CHECKPOINT_INLINE_BYTES",
    "WORKSPACE_EDIT_TTL",
    "WORKSPACE_RESTORE_INTERRUPTED",
    "WORKSPACE_USE_TERM",
    "APITokenDecryptError",
    "APITokenNotFoundError",
    "APITokenNotRetrievableError",
    "AdmissionLockRequired",
    "AdmissionScope",
    "AnalyticsRepo",
    "ArtifactConflictError",
    "AssistantActivityMixin",
    "AssistantCoreMixin",
    "AssistantExecutionLockedError",
    "AssistantGenerationEndedError",
    "AssistantGenerationLease",
    "AssistantGenerationState",
    "AssistantMetaMixin",
    "AssistantPersonalWorkspaceProjectError",
    "AssistantPreferencesKeep",
    "AssistantProjectCredentialUnavailableError",
    "AssistantReplyNotFoundError",
    "AssistantRepo",
    "AssistantRuntimeMixin",
    "AssistantSessionNotFoundError",
    "AssistantSessionProjectChangedError",
    "AssistantSessionTitleLockedError",
    "AssistantSharedMixin",
    "AssistantSharedSessionNotFoundError",
    "AuthIntegrationMixin",
    "AutoAssignEvaluator",
    "AutoAssignPlan",
    "BotBindingChallengeError",
    "BotBindingCodeError",
    "BotBindingPendingError",
    "BotBindingRateLimitedError",
    "BotChatMixin",
    "BotClarifyActiveError",
    "BotClarifyUnchangedError",
    "BotConfigChanged",
    "BotConnectionNotFoundError",
    "BotConversationNotFoundError",
    "BotCredentialsMixin",
    "BotDeleted",
    "BotDraftNotPendingError",
    "BotDraftTamperedError",
    "BotFenceConfig",
    "BotImmutableField",
    "BotInteractionNotFoundError",
    "BotInteractionsRepo",
    "BotLease",
    "BotLeaseLost",
    "BotLeaseLow",
    "BotNativeCleanup",
    "BotNativeCleanupResult",
    "BotNativeSession",
    "BotNativeSessionsMixin",
    "BotPendingDraftsMixin",
    "BotPushTargetUnverified",
    "BotRetentionMixin",
    "BotRetentionPolicy",
    "BotRetentionResult",
    "BotRouteExpired",
    "BotSendOutcome",
    "BotSendPolicy",
    "BotStateConflict",
    "BotTenantCandidateMismatch",
    "BusinessAssignmentConflictError",
    "BusinessAssignmentForbiddenError",
    "BusinessDomainConflictError",
    "BusinessDomainNotFoundError",
    "BusinessDomainsRepo",
    "CatalogRepo",
    "CodeBuddySponsorMixin",
    "ConversationSandboxMixin",
    "CredentialReport",
    "DeliveryError",
    "DeliveryRepo",
    "EngineInstance",
    "EngineInstancesRepo",
    "EnginePool",
    "EvoBusyError",
    "EvoParallelError",
    "EvoStaleError",
    "EvolutionRepo",
    "GitCredentialMixin",
    "GitHTTPCredentialExistsError",
    "GitHTTPCredentialManagedError",
    "GitHTTPHostChangedError",
    "GitHTTPHostTrustRepo",
    "GitHTTPHostUnauthorizedError",
    "GitHTTPSHostChangedError",
    "GitHTTPSHostChoice",
    "GitHTTPTokenRequiredError",
    "GitSSHKeyExistsError",
    "HTTPSHostTrustRepo",
    "InsightConflictError",
    "InsightExecutionRow",
    "InsightsRepo",
    "InteractiveBotAlreadyExists",
    "IssueAttachment",
    "IssueAttachmentCountLimitError",
    "IssueAttachmentTotalLimitError",
    "IssueBusyError",
    "IssueCloseBusyError",
    "IssueDeletionMode",
    "IssueForceRequiredError",
    "IssueImage",
    "IssueNotFoundError",
    "IssueSidebarMixin",
    "IssueSucceededError",
    "IssuesRepo",
    "KnowledgeLegacyMixin",
    "KnowledgeRepo",
    "LogPage",
    "LoginTakenError",
    "MCPImportDuplicateIDError",
    "MCPServerChange",
    "MCPServerChangedError",
    "MCPServersBatchMixin",
    "MysqlStore",
    "NotificationBotNotFoundError",
    "NotificationDeliveryNotFoundError",
    "NotificationPushResult",
    "NotificationTargetUnverified",
    "NotificationsRepo",
    "PasswordLengthError",
    "PlatformAdminRecord",
    "PlatformAdmissionBucketKey",
    "PlatformCodeBuddyKeyStatus",
    "PlatformCodeBuddyKeyUpdate",
    "PlatformGitHTTPHost",
    "PlatformGitHTTPSHost",
    "PlatformGitSSHHost",
    "PlatformGitSSHHostChangedError",
    "PlatformSettingsRepo",
    "PreviewNotFoundError",
    "PreviewsRepo",
    "ProjectConflictError",
    "ProjectCredentialDataError",
    "ProjectCredentialDecryptError",
    "ProjectCredentialKeyError",
    "ProjectCredentialMetadataError",
    "ProjectCredentialNameError",
    "ProjectCredentialUnavailableError",
    "ProjectCredentialsRepo",
    "ProjectRunLimit",
    "ProjectTriggerConfigExistsError",
    "ProjectTriggerConfigMixin",
    "ProjectsRepo",
    "ProjectsSOPDetectionMixin",
    "RecordNotFoundError",
    "RoomSignal",
    "RoomsRepo",
    "RunAdmissionMixin",
    "RunAutoAdmissionMixin",
    "RunDecisionStaleError",
    "RunIssueAsset",
    "RunLeaseHeldError",
    "RunLeaseLostError",
    "RunWorkspaceBoundError",
    "RunnerAdmissionInfo",
    "RunnerDefaults",
    "RunnerNotFoundError",
    "RunnerProjectDeniedError",
    "RunnerProjectView",
    "RunnerRenameForbiddenError",
    "RunnerShareForbiddenError",
    "RunnerTaskLeaseLostError",
    "RunnerTaskNotClaimableError",
    "RunnersRepo",
    "RunsExtrasMixin",
    "RunsRepo",
    "SOPDetectionProject",
    "SSHHostTrustRepo",
    "ScheduleJobExecutionPageQuery",
    "ScheduleJobExecutionQuery",
    "ScheduleJobsMixin",
    "SharedCodeBuddyKey",
    "SharedCodeBuddyKeyRequiredError",
    "SharedCodeBuddyModelsRequiredError",
    "SharedScheduleReferencesError",
    "SharedScheduleVersionConflictError",
    "SharedSchedulesMixin",
    "SidebarIssue",
    "SidebarRunMeta",
    "SkillChangedError",
    "SkillExistsError",
    "SkillFileInput",
    "SpacesRepo",
    "StoreConfigError",
    "TasksRepo",
    "TelemetryPage",
    "TokensRepo",
    "User",
    "UserNotFoundError",
    "UsersRepo",
    "WorkspaceCheckpoint",
    "WorkspaceCheckpointBackoffError",
    "WorkspaceCheckpointMixin",
    "WorkspaceInUseError",
    "admission_bucket_key",
    "admission_buckets",
    "admission_transaction",
    "analytics",
    "api_token_aad",
    "api_token_fallback_aead",
    "append_admission_run_event",
    "approval_reminder_time",
    "artifact_from_row",
    "assistant",
    "assistant_activity",
    "assistant_activity_refs",
    "assistant_json_argument",
    "assistant_message_wire_for_compare",
    "assistant_messages_contain",
    "assistant_meta",
    "assistant_record_id",
    "assistant_runtime",
    "assistant_shared",
    "assistant_task_completion",
    "assistant_title_from_messages",
    "auto_migrate_incremental",
    "baseline_align_resolver_agent",
    "batched_retention",
    "bind_default_workflow",
    "bot_backoff_us",
    "bot_chat",
    "bot_conversation_id",
    "bot_credential_aad",
    "bot_draft_hash",
    "bot_from_row",
    "bot_identity_id",
    "bot_interactions",
    "bot_issue_origin_id",
    "bot_message_id",
    "bot_native_sessions",
    "bot_payload_json",
    "bot_pending_drafts",
    "bot_retention",
    "bot_route_aad",
    "bot_row_values",
    "bot_run_origin",
    "bot_start_origin",
    "built_in_executor",
    "built_in_executor_for_kind",
    "built_in_executors",
    "business_domains",
    "cancel_bot_drafts_where",
    "canonical_admission_bucket_key",
    "catalog",
    "catalog_files",
    "checkpoint_from_row",
    "clamp_page_limit",
    "cleared_route",
    "cli_failure_matches",
    "clip_utf8_column",
    "connection_from_row",
    "connector_config_equal",
    "conversation_sandbox",
    "create_engine",
    "db_clock_override_us",
    "db_now_us",
    "db_now_us_sql",
    "decode_assistant_session_payload",
    "decode_shared_models",
    "default_workflow_id",
    "delivery",
    "delivery_from_row",
    "delivery_values",
    "derive_assistant_participants",
    "encode_assistant_session",
    "engine_instances",
    "env_platform_admins",
    "evolution",
    "format_managed_git_credential",
    "generic_docker_sandbox",
    "git_credentials",
    "has_active_sop_tree",
    "inferred_assistant_session_source",
    "initial_generation_diagnostics",
    "interaction_from_row",
    "is_allowlisted_platform_admin",
    "is_builtin_platform_admin",
    "is_domain_platform_admin",
    "is_top_level_sop",
    "is_zero_time",
    "issue_bound_to_tracker",
    "issue_sidebar",
    "issue_sidebar_identities",
    "issues",
    "keep_conversation_run_fields",
    "knowledge",
    "knowledge_connector_from_row",
    "knowledge_legacy",
    "lock_admission_gate",
    "managed_git_host",
    "managed_git_http_credential",
    "mark_run_queued",
    "mask_bot_sender",
    "mcp_batch",
    "merge_assistant_credential_observations",
    "new_bot_session_id",
    "new_preview_id",
    "normalize_artifact_id",
    "normalize_connector_config",
    "normalize_dsn",
    "normalize_ssh_host_public_keys",
    "notification_event_selected",
    "notification_run_project",
    "notification_status",
    "notification_trigger",
    "notifications",
    "open_store",
    "open_test",
    "parse_stored_gongfeng_issue_id",
    "payload_verbatim_parts",
    "platform_settings",
    "preview_from_row",
    "preview_not_found",
    "preview_row_values",
    "previews",
    "project_credential_cipher",
    "project_credentials",
    "project_issue_workflow_id",
    "project_members_version",
    "project_shared_assistant_session",
    "projects",
    "projects_sop_detection",
    "queued_message",
    "rand_text",
    "random_hex",
    "read_artifact_blob",
    "read_workspace_checkpoint",
    "read_workspace_checkpoint_archive",
    "release_run_admission",
    "repositories_json_value",
    "requirement",
    "reset_prune_clock",
    "resolve_dsn",
    "restore_tracker_binding",
    "retry_deadlock",
    "rewrite_cli_failure_messages",
    "run_active_duration",
    "run_admission_bucket_key",
    "run_artifact_count",
    "run_assistant_session_id",
    "run_duration",
    "run_ended_at",
    "run_execution_duration",
    "run_from_row",
    "run_has_node_failure_event",
    "run_notification_bindings",
    "run_row_values",
    "run_wait_duration",
    "runner_admission_bucket_key",
    "runners",
    "save_artifact_blob",
    "schedule_trigger_config",
    "scrub_runner_task_credentials",
    "session_from_row",
    "session_uses_engine",
    "set_db_clock_override",
    "shared_schedules",
    "should_prune_knowledge_usage_events",
    "sop_workspace_idle_at",
    "split_assistant_activity",
    "stamp_assistant_task",
    "storage_info",
    "summarize_node",
    "tasks",
    "tokens",
    "truncate_bot_detail",
    "unbound_project_auto_run",
    "unix_milli",
    "usage_caller_from_row",
    "users",
    "users_aux",
    "valid_project_auto_run",
    "valid_shared_assistant_session",
    "validate_conversation_sandbox",
    "workspace_paused",
]
