"""Git credential relay and redaction registry."""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, quote_plus

from hhcortex.gitwork.https_host import git_credential_scope
from hhcortex.httpapi import gin_helpers as gh

logger = logging.getLogger(__name__)

AGENT_GIT_CREDENTIAL_METHOD = "agentflow/gitCredential"
agentGitCredentialMethod = AGENT_GIT_CREDENTIAL_METHOD

GIT_SECRET_RETENTION = 24 * 60 * 60
GIT_SECRET_LIMIT = 4096
gitSecretRetention = GIT_SECRET_RETENTION
gitSecretLimit = GIT_SECRET_LIMIT


@dataclass
class GitCredentialResult:
    username: str = ""
    password: str = ""
    password_expiry_utc: int = 0
    platform: str = ""

    @property
    def Username(self) -> str:
        return self.username

    @property
    def Password(self) -> str:
        return self.password

    @property
    def PasswordExpiryUTC(self) -> int:
        return self.password_expiry_utc

    @property
    def Platform(self) -> str:
        return self.platform

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.username:
            out["username"] = self.username
        if self.password:
            out["password"] = self.password
        if self.password_expiry_utc:
            out["password_expiry_utc"] = self.password_expiry_utc
        if self.platform:
            out["platform"] = self.platform
        return out

    def __bool__(self) -> bool:
        return bool(self.username or self.password or self.password_expiry_utc or self.platform)


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _session_lock(session: Any) -> Any:
    lock = _get(session, "_lock", "mu", "lock", default=None)
    if lock is None:
        lock = threading.RLock()
        try:
            session._lock = lock
        except Exception:
            pass
    return lock


def _go_path_escape(value: str) -> str:
    # Path escaping keeps unreserved characters and "$&+:=@".
    return quote(value, safe="$&+:=@")


def git_secret_forms(username: str, token: str) -> list[str]:
    token = (token or "").strip()
    if len(token.encode("utf-8")) < 8:
        return []
    seen: set[str] = set()
    out: list[str] = []

    def add(form: str) -> None:
        if len(form.encode("utf-8")) >= 8 and form not in seen:
            seen.add(form)
            out.append(form)

    add(token)
    add(quote_plus(token, safe=""))
    add(_go_path_escape(token))
    from hhcortex.domain.constants import GitTokenHTTPUser

    for user in (username, GitTokenHTTPUser, "oauth2"):
        if user:
            encoded = base64.b64encode((user + ":" + token).encode("utf-8")).decode("ascii")
            add(encoded.rstrip("="))
    return out


class GitSecretRegistry:
    """Holds every Git token handed to a workspace turn for redaction."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.values: dict[str, float] = {}
        self.sorted: list[str] = []
        self.pruned: float = 0.0

    def reset(self) -> None:
        with self._lock:
            self.values.clear()
            self.sorted = []
            self.pruned = 0.0

    def add(self, username: str, token: str) -> None:
        now = time.time()
        with self._lock:
            for form in git_secret_forms(username, token):
                self.values[form] = now
            self._refresh_locked(now, True)

    def redact(self, text: str, mask: str) -> str:
        if not text:
            return text
        with self._lock:
            self._refresh_locked(time.time(), False)
            secrets = list(self.sorted)
        for secret in secrets:
            if secret in text:
                text = text.replace(secret, mask)
        return text

    def _refresh_locked(self, now: float, changed: bool) -> None:
        if not changed and self.pruned and now - self.pruned < 60:
            return
        self.pruned = now
        forms: list[str] = []
        for form, issued in list(self.values.items()):
            if now - issued > GIT_SECRET_RETENTION:
                del self.values[form]
                continue
            forms.append(form)
        if len(forms) > GIT_SECRET_LIMIT:
            forms.sort(key=lambda form: self.values.get(form, 0.0), reverse=True)
            for form in forms[GIT_SECRET_LIMIT:]:
                self.values.pop(form, None)
            forms = forms[:GIT_SECRET_LIMIT]
        forms.sort(key=lambda form: len(form), reverse=True)
        self.sorted = forms


git_secret_redactions = GitSecretRegistry()
gitSecretRedactions = git_secret_redactions
gitSecretRegistry = GitSecretRegistry


def remember_git_credential(session: Any, host: str, platform: str, username: str, token: str) -> None:
    git_secret_redactions.add(username, token)
    if session is None:
        return
    lock = _session_lock(session)
    lock.acquire()
    try:
        hosts = _get(session, "git_hosts", "gitHosts", default=None)
        if hosts is None:
            hosts = {}
            try:
                session.git_hosts = hosts
            except Exception:
                pass
        hosts[host] = platform
    finally:
        lock.release()


def note_git_scrubbed(session: Any, items: list[str]) -> None:
    if session is None or not items:
        return
    logger.info(
        "git credentials scrubbed: session=%s speaker=%d items=%s",
        _get(session, "chat_session_id", "ChatSessionID", default=""),
        int(_get(session, "user_id", "UserID", default=0) or 0),
        ", ".join(items),
    )
    lock = _session_lock(session)
    lock.acquire()
    try:
        scrubbed = _get(session, "git_scrubbed", "gitScrubbed", default=None)
        if scrubbed is None:
            scrubbed = []
            try:
                session.git_scrubbed = scrubbed
            except Exception:
                pass
        for item in items:
            if item not in scrubbed:
                scrubbed.append(item)
    finally:
        lock.release()


def git_scrub_note(session: Any) -> str:
    if session is None:
        return ""
    lock = _session_lock(session)
    lock.acquire()
    try:
        scrubbed = _get(session, "git_scrubbed", "gitScrubbed", default=None) or []
        if not scrubbed:
            return ""
        items = list(scrubbed)
        if len(items) > 5:
            items = items[:5] + [f"等 {len(scrubbed)} 处"]
    finally:
        lock.release()
    return (
        "已清理 Agent 写入工作区的 Git 凭据（"
        + "、".join(items)
        + "）。令牌由平台按需提供，不要写入文件或 remote URL。"
    )


def requested_git_hosts(session: Any) -> dict[str, str] | None:
    if session is None:
        return None
    lock = _session_lock(session)
    lock.acquire()
    try:
        hosts = _get(session, "git_hosts", "gitHosts", default=None) or {}
        return {host: platform for host, platform in hosts.items()}
    finally:
        lock.release()


async def _repo_credential(handler: Any, user_id: int, host: str) -> Any:
    repo = _get(handler, "repo", default=None)
    if repo is None:
        deps = _get(handler, "deps", default=None)
        if deps is not None:
            repo = _get(deps, "repo", "store", default=None)
    if repo is None:
        return None
    candidates: list[Any] = [repo]
    users = getattr(repo, "users", None)
    if users is not None:
        candidates.append(users)
    for target in candidates:
        method = getattr(target, "git_http_credential_for_host", None)
        if callable(method):
            value = await gh.await_maybe(method(user_id, host))
            if isinstance(value, tuple) and len(value) == 2:
                cred, ok = value
                return cred if ok else None
            return value
    return None


async def _turn_active(handler: Any, ctx: Any, session: Any) -> bool:
    try:
        from hhcortex.httpapi.assistant_native_approval import native_tool_turn_active

        return bool(await native_tool_turn_active(handler, ctx, session))
    except Exception:
        pass
    if _get(session, "closed", "native_phase_closed", default=False):
        return False
    requested = _get(session, "requested_mode", "requestedMode", default="")
    if callable(requested):
        try:
            requested = requested()
        except Exception:
            requested = ""
    return not bool(requested)


def _credential_username(credential: Any) -> str:
    method = getattr(credential, "git_username", None)
    if callable(method):
        return str(method() or "")
    try:
        from hhcortex.domain.user import git_username

        return str(git_username(credential) or "")
    except Exception:
        username = str(_get(credential, "username", "Username", default="") or "")
        return username.strip() or "x-access-token"


def _expiry_unix(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, dt.datetime):
        if value.year <= 1 and value.month == 1:
            return 0
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.UTC)
        return int(value.timestamp())
    return 0


async def git_credential(handler: Any, ctx: Any, session: Any, raw: Any) -> GitCredentialResult:
    if isinstance(raw, (bytes, bytearray)):
        raw_bytes = bytes(raw)
        raw_text = raw_bytes.decode("utf-8", errors="replace")
    elif isinstance(raw, str):
        raw_text = raw
        raw_bytes = raw.encode("utf-8")
    elif raw is None:
        raw_text = ""
        raw_bytes = b""
    else:
        try:
            raw_text = json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            raw_text = ""
        raw_bytes = raw_text.encode("utf-8")
    if len(raw_bytes) > 4 << 10:
        return GitCredentialResult()
    try:
        decoded = json.loads(raw_text) if raw_text.strip() else {}
    except (TypeError, ValueError):
        return GitCredentialResult()
    if decoded is None:
        decoded = {}
    if not isinstance(decoded, dict):
        return GitCredentialResult()

    def field(name: str) -> str:
        if name in decoded:
            value = decoded[name]
        else:
            match = next((key for key in decoded if str(key).lower() == name), None)
            value = decoded.get(match) if match is not None else None
        if value is None:
            return ""
        return value if isinstance(value, str) else str(value)

    caller = field("caller").strip().lower()
    if caller not in ("git", "gh", "glab"):
        caller = "manual"
    outcome = "granted"
    host, valid = git_credential_scope(field("protocol"), field("host"))
    chat_session_id = _get(session, "chat_session_id", "ChatSessionID", default="")
    user_id = int(_get(session, "user_id", "UserID", default=0) or 0)
    runtime_mode = str(_get(session, "runtime_mode", "RuntimeMode", default="") or "")
    repo = _get(handler, "repo", default=None)
    if repo is None:
        deps = _get(handler, "deps", default=None)
        if deps is not None:
            repo = _get(deps, "repo", "store", default=None)
    try:
        if runtime_mode != "workspace" or repo is None:
            outcome = "refused (not a workspace turn)"
            return GitCredentialResult()
        if not await _turn_active(handler, ctx, session):
            outcome = "refused (turn not active)"
            return GitCredentialResult()
        if not valid:
            outcome = "refused (not an HTTP(S) endpoint)"
            return GitCredentialResult()
        if host.startswith("http://") and caller != "git":
            outcome = "refused (HTTP credentials are for Git)"
            return GitCredentialResult()
        credential = await _repo_credential(handler, user_id, host)
        token = str(_get(credential, "token", "Token", default="") or "") if credential is not None else ""
        if credential is None or not token:
            outcome = "not configured"
            return GitCredentialResult()
        username = _credential_username(credential)
        platform = str(_get(credential, "platform", "Platform", default="") or "")
        result = GitCredentialResult(username=username, password=token, platform=platform)
        remember_git_credential(session, host, platform, username, token)
        expiry = _get(credential, "expires_at", "ExpiresAt", default=None)
        if expiry is not None:
            result.password_expiry_utc = _expiry_unix(expiry)
        return result
    finally:
        logger.info(
            "git credential %s: session=%s speaker=%d host=%r caller=%s",
            outcome,
            chat_session_id,
            user_id,
            field("host"),
            caller,
        )


# Attach the helpers to the session-compatible API and expose compatibility
# aliases.
rememberGitCredential = remember_git_credential
noteGitScrubbed = note_git_scrubbed
gitScrubNote = git_scrub_note
requestedGitHosts = requested_git_hosts
gitSecretForms = git_secret_forms
gitCredential = git_credential


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "AGENT_GIT_CREDENTIAL_METHOD",
    "GIT_SECRET_LIMIT",
    "GIT_SECRET_RETENTION",
    "GitCredentialResult",
    "GitSecretRegistry",
    "agentGitCredentialMethod",
    "gitCredential",
    "gitScrubNote",
    "gitSecretForms",
    "gitSecretLimit",
    "gitSecretRedactions",
    "gitSecretRegistry",
    "gitSecretRetention",
    "git_credential",
    "git_scrub_note",
    "git_secret_forms",
    "git_secret_redactions",
    "noteGitScrubbed",
    "note_git_scrubbed",
    "register_routes",
    "rememberGitCredential",
    "remember_git_credential",
    "requestedGitHosts",
    "requested_git_hosts",
]