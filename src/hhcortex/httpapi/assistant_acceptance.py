"""Disposable acceptance-database helpers."""

from __future__ import annotations

import dataclasses
from typing import Any

ASSISTANT_ACCEPTANCE_LOGIN = "example-maintainer"
ASSISTANT_ACCEPTANCE_PROJECT_ID = "assistant-test"
ASSISTANT_ACCEPTANCE_SANDBOX_ID = "assistant-native"


@dataclasses.dataclass
class AssistantAcceptanceIdentity:
    login_name: str = ""
    staff_id: int = 0
    chinese_name: str = ""
    dept_id: int = 0
    dept_name: str = ""
    code_buddy_api_key: str = ""
    code_buddy_internet_environment: str = ""
    git_token: str = ""


def mysql_read_dsn(dsn: str) -> str:
    dsn = (dsn or "").strip()
    if "charset=" not in dsn:
        if "?" in dsn:
            dsn += "&charset=utf8mb4&collation=utf8mb4_unicode_ci"
        else:
            dsn += "?charset=utf8mb4&collation=utf8mb4_unicode_ci"
    if "parseTime=" not in dsn:
        dsn += "&parseTime=true&loc=UTC"
    return dsn


mysqlReadDSN = mysql_read_dsn


def loopback_mysql_dsn(dsn: str) -> bool:
    return "tcp(127.0.0.1:" in (dsn or "") or "tcp(localhost:" in (dsn or "")


loopbackMySQLDSN = loopback_mysql_dsn


def _connect(dsn: str) -> Any:
    try:
        import pymysql  # type: ignore[import-not-found]

        parsed = dsn
        kwargs: dict[str, Any] = {"connect_timeout": 10, "read_timeout": 10, "write_timeout": 10}
        if parsed.startswith("mysql://"):
            from urllib.parse import urlsplit

            parts = urlsplit(parsed)
            kwargs.update(
                host=parts.hostname or "127.0.0.1",
                port=parts.port or 3306,
                user=parts.username or "",
                password=parts.password or "",
                database=(parts.path or "").lstrip("/"),
            )
            return pymysql.connect(**kwargs)
        return pymysql.connect(host="127.0.0.1", port=3306, **kwargs)
    except Exception as exc:
        raise RuntimeError(f"production MySQL open: {exc}") from exc


def lookup_code_buddy_credential_read_only(dsn: str, login: str) -> AssistantAcceptanceIdentity:
    login = (login or "").strip()
    dsn = (dsn or "").strip()
    if login == "" or dsn == "":
        raise ValueError("missing production DSN or login")
    conn = _connect(dsn)
    try:
        cur = conn.cursor()
        try:
            cur.execute(
                """
SELECT COALESCE(u.staff_id, 0), COALESCE(u.chinese_name, ''), COALESCE(u.dept_id, 0), COALESCE(u.dept_name, ''),
       COALESCE(c.codebuddy_api_key, ''),
       COALESCE(c.codebuddy_internet_environment, ''),
       COALESCE((SELECT token FROM user_git_http_credentials h WHERE h.user_id=u.id AND h.host='github.com'), '')
  FROM users u
  LEFT JOIN user_configs c ON c.user_id = u.id
 WHERE u.login_name = %s
 LIMIT 1
""",
                (login,),
            )
            row = cur.fetchone()
        finally:
            cur.close()
    finally:
        conn.close()
    if row is None:
        raise RuntimeError(f"user {login} not found")
    ident = AssistantAcceptanceIdentity(
        login_name=login,
        staff_id=int(row[0] or 0),
        chinese_name=str(row[1] or ""),
        dept_id=int(row[2] or 0),
        dept_name=str(row[3] or ""),
        code_buddy_api_key=str(row[4] or ""),
        code_buddy_internet_environment=str(row[5] or ""),
        git_token=str(row[6] or "").strip(),
    )
    if ident.code_buddy_api_key.strip() == "":
        raise RuntimeError(f"user {login} has no CodeBuddy API Key")
    if ident.code_buddy_internet_environment == "":
        ident.code_buddy_internet_environment = "ioa"
    return ident


LookupCodeBuddyCredentialReadOnly = lookup_code_buddy_credential_read_only


def _maybe_await_value(value: Any) -> Any:
    if hasattr(value, "__await__"):
        import asyncio

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(value)
        return value
    return value


def seed_assistant_acceptance(store: Any, ident: AssistantAcceptanceIdentity) -> Any:
    from hhcortex.domain.models import GitHTTPCredentialSecret, Project, ProjectMember, SandboxProfile, User

    if (ident.login_name or "").strip() == "" or (ident.code_buddy_api_key or "").strip() == "":
        raise ValueError("acceptance identity is incomplete")
    chinese_name = ident.chinese_name or ident.login_name
    user = User(
        login_name=ident.login_name,
        staff_id=ident.staff_id,
        chinese_name=chinese_name,
        dept_id=ident.dept_id,
        dept_name=ident.dept_name,
        code_buddy_api_key=ident.code_buddy_api_key,
        code_buddy_internet_environment=ident.code_buddy_internet_environment,
    )
    put_user = getattr(store, "put_user", None) or getattr(store, "PutUser", None)
    _maybe_await_value(put_user(user))
    find_user = getattr(store, "user_by_login_name", None) or getattr(store, "UserByLoginName", None)
    stored = _maybe_await_value(find_user(ident.login_name))
    if stored is None:
        raise RuntimeError("acceptance user missing after insert")
    environment = ident.code_buddy_internet_environment
    update_creds = getattr(store, "update_user_credentials", None) or getattr(store, "UpdateUserCredentials", None)
    if callable(update_creds):
        _maybe_await_value(
            update_creds(
                stored.id,
                {"code_buddy_api_key": ident.code_buddy_api_key, "code_buddy_internet_environment": environment},
            ),
        )
    if ident.git_token:
        list_creds = getattr(store, "git_http_credentials", None) or getattr(store, "GitHTTPCredentials", None)
        listed = _maybe_await_value(list_creds(stored.id)) if callable(list_creds) else []
        existing_id = ""
        for credential in listed or []:
            if str(getattr(credential, "host", "") or "") == "github.com":
                existing_id = str(getattr(credential, "id", "") or "")
        save = getattr(store, "save_git_http_credential", None) or getattr(store, "SaveGitHTTPCredential", None)
        if callable(save):
            _maybe_await_value(
                save(
                    stored.id,
                    existing_id,
                    GitHTTPCredentialSecret(
                        name="GitHub",
                        host="github.com",
                        platform="github",
                        token=ident.git_token,
                    ),
                ),
            )
    stored = _maybe_await_value(find_user(ident.login_name))
    if stored is None or str(getattr(stored, "code_buddy_api_key", "") or "").strip() == "":
        raise RuntimeError("acceptance credential was not stored")
    put_project = getattr(store, "put_project", None) or getattr(store, "PutProject", None)
    if callable(put_project):
        _maybe_await_value(
            put_project(
                Project(
                    id=ASSISTANT_ACCEPTANCE_PROJECT_ID,
                    key="AST",
                    name="AI 助手验收",
                    description="Disposable project for assistant acceptance tests",
                    color="#526cdb",
                    owner_id=stored.id,
                    members=[ProjectMember(user_id=stored.id, role="maintainer")],
                ),
            ),
        )
    put_sandbox = getattr(store, "put_sandbox", None) or getattr(store, "PutSandbox", None)
    if callable(put_sandbox):
        _maybe_await_value(
            put_sandbox(
                SandboxProfile(
                    id=ASSISTANT_ACCEPTANCE_SANDBOX_ID,
                    name="助手验收沙箱",
                    project_id=ASSISTANT_ACCEPTANCE_PROJECT_ID,
                    driver="native",
                ),
            ),
        )
    return stored


SeedAssistantAcceptance = seed_assistant_acceptance


class AssistantAcceptanceMixin:
    """Acceptance helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """Acceptance module owns no HTTP routes."""


__all__ = [
    "ASSISTANT_ACCEPTANCE_LOGIN",
    "ASSISTANT_ACCEPTANCE_PROJECT_ID",
    "ASSISTANT_ACCEPTANCE_SANDBOX_ID",
    "AssistantAcceptanceIdentity",
    "AssistantAcceptanceMixin",
    "LookupCodeBuddyCredentialReadOnly",
    "SeedAssistantAcceptance",
    "lookup_code_buddy_credential_read_only",
    "loopback_mysql_dsn",
    "mysql_read_dsn",
    "register_routes",
    "seed_assistant_acceptance",
]