"""Project, repository and membership domain helpers."""

from __future__ import annotations

import re
from dataclasses import replace
from urllib.parse import urlparse

from hhcortex import config as _config

from .clone_url import strip_url_credentials
from .models import (
    GongfengRepoInfo,
    NodeApprovers,
    NodeRun,
    Project,
    ProjectCredentialInput,
    ProjectJoinRequest,  # noqa: F401  (re-exported type)
    Repository,
    RepositoryContext,
    WorkflowDefinition,
)
from .user import DomainError

ProjectRoleMaintainer = "maintainer"
ProjectRoleMember = "member"
ProjectRoleViewer = "viewer"

RepositoryProviderSSH = "ssh"
RepositoryProviderHTTPS = "https"
RepositoryProviderHTTP = "http"
GongfengRepoHost = "git.example.com"

JoinRequestPending = "pending"
JoinRequestApproved = "approved"
JoinRequestRejected = "rejected"
JoinRequestWithdrawn = "withdrawn"
ProjectJoinReasonMaxRunes = 500

ProjectCredentialEnvLimit = 64 * 1024
ProjectCredentialPassword = "username-password"
ProjectCredentialToken = "token"
ProjectCredentialAKSK = "aksk"
ProjectCredentialCustom = "custom"

ApproverRoleOwner = "owner"
ApproverRoleMaintainer = "maintainer"
ApproverRoleMember = "member"
ApproverRoleResponsible = "responsible"

ApproverRoles: list[str] = [
    ApproverRoleOwner,
    ApproverRoleMaintainer,
    ApproverRoleMember,
    ApproverRoleResponsible,
]

_CREDENTIAL_VARIABLE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_CREDENTIAL_RESERVED_NAMES = frozenset(
    {
        "HOME",
        "USERPROFILE",
        "PATH",
        "PWD",
        "OLDPWD",
        "SHELL",
        "TMPDIR",
        "TMP",
        "TEMP",
        "IFS",
        "ENV",
        "BASH_ENV",
        "ZDOTDIR",
        "PYTHONPATH",
        "PYTHONHOME",
        "NODE_OPTIONS",
        "RUBYOPT",
        "PERL5OPT",
        "JAVA_TOOL_OPTIONS",
        "GITHUB_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "GITLAB_TOKEN",
        "GLAB_TOKEN",
        "TEA_TOKEN",
        "CNB_TOKEN",
        "GIT_ASKPASS",
        "GIT_EXEC_PATH",
        "GIT_PROXY_COMMAND",
        "SSH_ASKPASS",
        "SSH_AUTH_SOCK",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "GOOGLE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GEMINI_BASE_URL",
        "MOONSHOT_API_KEY",
        "DSH_HOME",
        "PI_CODING_AGENT_DIR",
    }
)
_CREDENTIAL_RESERVED_PREFIXES = (
    "AGENTFLOW_",
    "HHCORTEX_",
    "LD_",
    "DYLD_",
    "GIT_CONFIG",
    "GIT_SSH",
    "GH_",
    "OTEL_",
    "AGY_",
    "ANTHROPIC_",
    "CLAUDE_",
    "CODEBUDDY_",
    "CODEX_",
    "CURSOR_",
    "DEEPSEEK_",
    "GEMINI_",
    "KIMI_",
    "OPENAI_",
    "OPENCODE_",
    "ZCODE_",
)

_GONGFENG_REPO_SUBPAGES = (
    "/-/",
    "/tree/",
    "/blob/",
    "/commit/",
    "/commits/",
    "/merge_requests/",
    "/issues/",
    "/snippets/",
    "/wikis/",
    "/releases/",
    "/tags/",
)
_GITHUB_REPOSITORY_PATH = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


# ---------------------------------------------------------------------------
# Project visibility / membership


def public_project(project: Project) -> Project:
    out = replace(project)
    out.git_token = ""
    out.git_hub_credential_configured = False
    out.code_buddy_api_key = ""
    out.code_buddy_api_key_configured = False
    out.sop_detection = None
    out.restricted = False
    return out


def public_project_summary(project: Project) -> Project:
    return Project(
        id=project.id,
        key=project.key,
        name=project.name,
        color=project.color,
        owner_id=project.owner_id,
        restricted=True,
    )


def public_projects(items: list[Project]) -> list[Project]:
    return [public_project(p) for p in items]


def normalize_project_member_role(role: str) -> tuple[str, bool]:
    r = role.strip().lower()
    if r == "":
        return ProjectRoleMember, True
    if r in (ProjectRoleMaintainer, ProjectRoleMember, ProjectRoleViewer):
        return r, True
    return r, False


def project_has_member(project: Project, user_id: int) -> bool:
    if user_id <= 0:
        return False
    if project.owner_id == user_id:
        return True
    return any(member.user_id == user_id for member in (project.members or []))


def project_has_writable_member(project: Project, user_id: int) -> bool:
    if user_id <= 0:
        return False
    if project.owner_id == user_id:
        return True
    return any(
        member.user_id == user_id and member.role.strip().lower() != ProjectRoleViewer
        for member in (project.members or [])
    )


def project_member_role(project: Project, user_id: int) -> str:
    for member in (project.members or []):
        if member.user_id == user_id:
            role, _ = normalize_project_member_role(member.role)
            return role
    return ""


def can_review_project_join(project: Project, user_id: int) -> bool:
    if user_id <= 0:
        return False
    return project.owner_id == user_id or project_member_role(project, user_id) == ProjectRoleMaintainer


# ---------------------------------------------------------------------------
# Repositories


def git_only_repository_provider(provider: str) -> bool:
    return provider in (RepositoryProviderSSH, RepositoryProviderHTTPS, RepositoryProviderHTTP)


def public_repository(repo: Repository) -> Repository:
    out = replace(repo)
    out.git_hub_credential_configured = False
    out.git_token = ""
    out.clone_url = strip_url_credentials(out.clone_url)
    out.web_url = strip_url_credentials(out.web_url)
    return out


def public_repository_context(rc: RepositoryContext) -> RepositoryContext:
    out = replace(rc)
    out.clone_url = strip_url_credentials(out.clone_url)
    out.web_url = strip_url_credentials(out.web_url)
    return out


def public_repositories(items: list[Repository]) -> list[Repository]:
    return [public_repository(r) for r in items]


def gongfeng_repository_host() -> str:
    host = _config.gongfeng_host()
    if host != "":
        return host
    return GongfengRepoHost


def is_gongfeng_host(host: str) -> bool:
    return host.casefold() == gongfeng_repository_host().casefold() or host.casefold() == GongfengRepoHost.casefold()


def _is_all_digits(value: str) -> bool:
    return value != "" and all("0" <= ch <= "9" for ch in value)


def normalize_gongfeng_project_path(path: str) -> str:
    p = path.strip()
    if p.startswith("/") or ".." in p:
        return ""
    if p.lower().endswith(".git"):
        p = p[:-4]
    for marker in _GONGFENG_REPO_SUBPAGES:
        i = p.find(marker)
        if i >= 0:
            p = p[:i]
    p = p.strip("/")
    if p == "" or "/" not in p:
        return ""
    for seg in p.split("/"):
        if seg == "" or any(ch in seg for ch in " \t\\?#"):
            return ""
    return p


def parse_gongfeng_repo_url(raw: str) -> tuple[GongfengRepoInfo, bool]:
    s = raw.strip().strip("\"'")
    if len(s) >= 10 and s[:10].lower() == "git clone ":
        s = s[10:].strip().strip("\"'")
        i = next((idx for idx, ch in enumerate(s) if ch in " \t"), -1)
        if i >= 0:
            s = s[:i]
    if s == "":
        return GongfengRepoInfo(), False
    if any(ch in s for ch in " \t\"'<>()"):
        return GongfengRepoInfo(), False
    ssh_clone = s.lower().startswith("git@") or s.lower().startswith("ssh://")
    s = s.removesuffix("/")
    path_source = s
    i = path_source.find("://")
    if i >= 0:
        path_source = path_source[i + 3 :]
    i = path_source.rfind("@")
    if i >= 0:
        path_source = path_source[i + 1 :]
    path = ""
    for host in (gongfeng_repository_host(), GongfengRepoHost):
        if len(path_source) <= len(host) or path_source[: len(host)].lower() != host.lower():
            continue
        tail = path_source[len(host) :]
        if tail[0] == "/":
            path = tail[1:]
        elif tail[0] == ":":
            path = tail[1:]
            j = path.find("/")
            if j >= 0 and _is_all_digits(path[:j]):
                path = path[j + 1 :]
        if path != "":
            break
    if path == "" and not any(ch in s for ch in ":@"):
        path = path_source
    if path == "":
        return GongfengRepoInfo(), False
    project = normalize_gongfeng_project_path(path)
    if project == "":
        return GongfengRepoInfo(), False
    name = project[project.rfind("/") + 1 :]
    host = gongfeng_repository_host()
    web_url = "https://" + host + "/" + project
    clone_url = web_url + ".git"
    if ssh_clone and ":" not in host:
        clone_url = "git@" + host + ":" + project + ".git"
    return (
        GongfengRepoInfo(project=project, name=name, web_url=web_url, clone_url=clone_url),
        True,
    )


def is_safe_gongfeng_project_id(value: str) -> bool:
    s = value.strip()
    if s == "" or s == "." or s == ".." or ".." in s:
        return False
    for ch in s:
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch in "-_.":
            continue
        return False
    return True


def parse_repository_url(raw: str) -> tuple[GongfengRepoInfo, bool]:
    s = raw.strip()
    s = s.removeprefix("git clone ")
    s = s.strip("\"'")
    if s.startswith("github:"):
        s = "https://github.com/" + s.removeprefix("github:")
    for prefix in ("git@github.com:", "ssh://git@github.com/", "ssh://git@github.com:22/"):
        if s.startswith(prefix):
            s = "https://github.com/" + s.removeprefix(prefix)
            break
    if s.startswith("github.com/"):
        s = "https://" + s
    try:
        u = urlparse(s)
    except ValueError:
        u = None
    if (
        u is not None
        and u.hostname == "github.com"
        and u.username is None
        and u.password is None
        and "@" not in u.netloc
        and u.scheme in ("https", "http")
    ):
        parts = u.path.strip("/").split("/")
        if len(parts) < 2:
            return GongfengRepoInfo(), False
        repo_name = parts[1].removesuffix(".git")
        path = parts[0] + "/" + repo_name
        if (
            not _GITHUB_REPOSITORY_PATH.match(path)
            or parts[0] in (".", "..")
            or parts[1] in (".", "..")
        ):
            return GongfengRepoInfo(), False
        base = "https://github.com/" + path
        return (
            GongfengRepoInfo(
                project="github:" + path,
                name=repo_name,
                web_url=base,
                clone_url=base + ".git",
            ),
            True,
        )
    if not any(ch in s for ch in ":@") and "://" not in s:
        host = s.split("/", 1)[0]
        if not is_gongfeng_host(host):
            return GongfengRepoInfo(), False
    return parse_gongfeng_repo_url(raw)


def repository_context_is_zero(rc: RepositoryContext) -> bool:
    return (
        rc.repository_id.strip() == ""
        and rc.clone_url.strip() == ""
        and rc.gongfeng_project_id.strip() == ""
        and rc.local_path.strip() == ""
    )


def normalize_repository_dir_name(rc: RepositoryContext) -> str:
    name = rc.name.strip()
    chars: list[str] = []
    for ch in name:
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch in "-_":
            chars.append(ch)
        else:
            chars.append("-")
    out = "".join(chars).strip("-")
    if out == "":
        out = rc.repository_id.strip()
    if out == "":
        out = "repo"
    return out


def assign_repository_dirs(repositories: list[RepositoryContext]) -> None:
    used: set[str] = set()
    for rc in repositories:
        base = normalize_repository_dir_name(rc)
        directory = base
        n = 2
        while directory in used:
            directory = f"{base}-{n}"
            n += 1
        used.add(directory)
        rc.workspace_dir = directory


# ---------------------------------------------------------------------------
# Project credentials


def validate_project_credential_variable(name: str) -> None:
    if not _CREDENTIAL_VARIABLE_NAME.match(name):
        raise DomainError("环境变量名无效")
    key = name.upper()
    if key in _CREDENTIAL_RESERVED_NAMES or key.startswith(_CREDENTIAL_RESERVED_PREFIXES):
        raise DomainError(f"环境变量名 {name} 由沙箱保留")


def validate_project_credential_input(value: ProjectCredentialInput) -> None:
    name = (value.name or "").strip()
    if len(name) < 1 or len(name) > 80:
        raise DomainError("请输入 1 到 80 个字符的凭据名称")
    count = len(value.fields)
    if value.kind == ProjectCredentialPassword:
        if count != 2:
            raise DomainError("账号密码需要填写账号和密码")
    elif value.kind == ProjectCredentialToken:
        if count != 1:
            raise DomainError("API Token / API Key 需要填写一个变量")
    elif value.kind == ProjectCredentialAKSK:
        if count not in (2, 3):
            raise DomainError("AK/SK 需要填写访问密钥和密钥值，可添加 Session Token")
    elif value.kind == ProjectCredentialCustom:
        if count < 1 or count > 16:
            raise DomainError("自定义凭据需要 1 到 16 个变量")
    else:
        raise DomainError("请选择有效的凭据类型")
    names: set[str] = set()
    for field in value.fields:
        validate_project_credential_variable(field.name)
        key = field.name.upper()
        if key in names:
            raise DomainError(f"环境变量 {field.name} 重复")
        names.add(key)


def project_credential_access(project: Project, user_id: int, platform_admin: bool) -> tuple[bool, bool]:
    if user_id <= 0 or project.id == "" or project.archived_at is not None:
        return False, False
    if platform_admin or project.owner_id == user_id:
        return True, True
    for member in (project.members or []):
        if member.user_id == user_id:
            role = member.role.strip().lower()
            return role in ("member", "maintainer"), role == "maintainer"
    return False, False


# ---------------------------------------------------------------------------
# Catalog visibility


def catalog_owned(item_project_id: str, current_project_id: str) -> bool:
    item = item_project_id.strip()
    current = current_project_id.strip()
    return current != "" and item == current


def catalog_shared_with(item_project_id: str, shared: bool, current_project_id: str) -> bool:
    item = item_project_id.strip()
    current = current_project_id.strip()
    if item == "":
        return True
    if current != "" and item == current:
        return False
    return shared


def catalog_visible(item_project_id: str, shared: bool, current_project_id: str) -> bool:
    return catalog_owned(item_project_id, current_project_id) or catalog_shared_with(
        item_project_id, shared, current_project_id
    )


def keep_catalog_project_id(incoming: str, existing: str) -> str:
    if (incoming or "").strip() != "":
        return incoming.strip()
    return (existing or "").strip()


def asset_visible(item_project_id: str, current_project_id: str) -> bool:
    item = item_project_id.strip()
    current = current_project_id.strip()
    return item == "" or current == "" or item == current


def run_project_id(run, issue_project_id: str) -> str:
    project_id = (run.execution_context.project_id or "").strip()
    if project_id != "":
        return project_id
    return (issue_project_id or "").strip()


# ---------------------------------------------------------------------------
# Node approvers


def approvers_empty(approvers: NodeApprovers | None) -> bool:
    return approvers is None or (len(approvers.user_ids) == 0 and len(approvers.roles) == 0)


def approvers_allow(
    approvers: NodeApprovers | None,
    user_id: int,
    project: Project,
    responsible_user_id: int,
) -> bool:
    if approvers is None or user_id <= 0:
        return False
    if user_id in approvers.user_ids:
        return True
    for role in approvers.roles:
        if role == ApproverRoleOwner:
            if project.owner_id == user_id:
                return True
        elif role in (ApproverRoleMaintainer, ApproverRoleMember):
            if project_member_role(project, user_id) == role:
                return True
        elif role == ApproverRoleResponsible and responsible_user_id == user_id:
            return True
    return False


def normalize_node_approvers(approvers: NodeApprovers | None) -> NodeApprovers | None:
    if approvers is None:
        return None
    ids: list[int] = []
    for uid in approvers.user_ids:
        if uid not in ids:
            ids.append(uid)
    roles: list[str] = []
    for role in approvers.roles:
        role = role.strip().lower()
        if role != "" and role not in roles:
            roles.append(role)
    out = NodeApprovers(user_ids=ids, roles=roles)
    if approvers_empty(out):
        return None
    return out


def validate_workflow_approvers(workflow: WorkflowDefinition) -> None:
    for node in workflow.nodes:
        if node.approvers is None:
            continue
        if node.type != "approval":
            raise DomainError(f"workflow node {_quote(node.id)}: only approval nodes can designate approvers")
        for uid in node.approvers.user_ids:
            if uid <= 0:
                raise DomainError(f"workflow node {_quote(node.id)} has invalid approver user id {uid}")
        for role in node.approvers.roles:
            if role not in ApproverRoles:
                raise DomainError(f"workflow node {_quote(node.id)} has unknown approver role {_quote(role)}")


def approval_node_approvers(workflow: WorkflowDefinition, node_id: str) -> NodeApprovers | None:
    for node in workflow.nodes:
        if node.id == node_id and node.type == "approval" and not approvers_empty(node.approvers):
            return node.approvers
    return None


def attach_waiting_approvers(nodes: dict[str, NodeRun], workflow: WorkflowDefinition) -> None:
    for node_id, node in nodes.items():
        if node is None or node.status != "waiting_approval":
            continue
        approvers = approval_node_approvers(workflow, node_id)
        if approvers is not None:
            node.approvers = approvers


def _quote(value: str) -> str:
    from hhcortex.gofmt import go_quote

    return go_quote(value)