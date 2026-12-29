"""Host-side runner OAuth login manager."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import inspect
import json
import os
import stat
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .conversation_runner_login import (
    _replace_runner_login_file,
    read_runner_login_file,
)
from .core import BIND_CLAUDE_CODE

CLAUDE_RUNNER_OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
claudeRunnerOAuthClientID = CLAUDE_RUNNER_OAUTH_CLIENT_ID
CODEX_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_OAUTH_ENDPOINT = "https://auth.openai.com/oauth/token"
CLAUDE_OAUTH_ENDPOINT = "https://platform.claude.com/v1/oauth/token"
RUNNER_AUTH_DIR_ENV = "AGENTFLOW_RUNNER_AUTH_DIR"


class RunnerRefreshRejected(RuntimeError):
    """The issuer definitively rejected the refresh request."""


runnerRefreshRejected = RunnerRefreshRejected


@dataclass
class runner_login_source:
    provider: str
    path: str
    origin: str = ""
    identity: Callable[[bytes], str] | None = None


RunnerLoginSource = runner_login_source


@dataclass
class runner_login_snapshot:
    raw: bytes = b""
    identity: str = ""
    access: str = ""
    refresh: str = ""
    expiry: datetime | None = None


RunnerLoginSnapshot = runner_login_snapshot


@dataclass
class runner_login_pending:
    expected: str = ""
    identity: str = ""
    login: bytes | None = None


RunnerLoginPending = runner_login_pending


@dataclass
class runner_login_receipt:
    digest: str = ""
    identity: str = ""


RunnerLoginReceipt = runner_login_receipt


@dataclass
class RunnerLoginEntry:
    gate: threading.Lock = field(default_factory=threading.Lock)
    managed_digest: str = ""


runnerLoginEntry = RunnerLoginEntry


class RunnerLoginContext:
    """Detached context passed to trusted refresh callbacks."""

    def __init__(self, timeout: float = 30.0) -> None:
        self.timeout = timeout
        self.deadline = time.monotonic() + timeout
        self.cancelled = False

    def err(self) -> None:
        return None

    def Err(self) -> None:
        return None

    def done(self) -> bool:
        return False

    def Done(self) -> bool:
        return False


def _go_json_marshal(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    for char, escape in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        text = text.replace(char, escape)
    return text


def login_digest(raw: bytes) -> str:
    return hashlib.sha256(bytes(raw)).hexdigest()


loginDigest = login_digest


def _decode_jwt_claims(token: str) -> dict[str, Any] | None:
    parts = (token or "").split(".")
    if len(parts) != 3:
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError):
        return None
    try:
        claims = json.loads(decoded.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(claims, dict):
        return None
    return claims


def jwt_runner_principal(token: str) -> str:
    claims = _decode_jwt_claims(token)
    if claims is None:
        return ""
    subject = claims.get("sub")
    auth = claims.get("https://api.openai.com/auth")
    user = auth.get("chatgpt_user_id") if isinstance(auth, dict) else ""
    if subject is None:
        subject = ""
    if user is None:
        user = ""
    if not isinstance(subject, str) or not isinstance(user, str):
        return ""
    if subject == "":
        return user
    return subject + "\x00" + user


jwtRunnerPrincipal = jwt_runner_principal


def _codex_identity(raw: bytes) -> str:
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(doc, dict):
        return ""
    tokens = doc.get("tokens")
    if not isinstance(tokens, dict):
        return ""
    id_token = tokens.get("id_token")
    access = tokens.get("access_token")
    account = tokens.get("account_id")
    if not isinstance(id_token, str) or not isinstance(access, str) or not isinstance(account, str):
        return ""
    identity = jwt_runner_principal(id_token)
    if identity == "":
        identity = jwt_runner_principal(access)
    if identity == "" or account == "":
        return ""
    return identity + "\x00" + account


def _claude_identity(config_dir: str) -> str:
    for profile in (
        os.path.join(config_dir, ".claude.json"),
        os.path.join(os.path.dirname(config_dir), ".claude.json"),
    ):
        try:
            info = os.stat(profile)
            if info.st_size > (1 << 20):
                continue
            with open(profile, "rb") as handle:
                data = handle.read((1 << 20) + 1)
            if len(data) > (1 << 20):
                continue
            doc = json.loads(data.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if not isinstance(doc, dict):
            continue
        account = doc.get("oauthAccount")
        if not isinstance(account, dict):
            continue
        user = account.get("accountUuid")
        org = account.get("organizationUuid")
        if isinstance(user, str) and user != "":
            if not isinstance(org, str):
                org = ""
            return user + "\x00" + org
    return ""


def file_runner_login_source(login: Any, config_dir: str) -> runner_login_source:
    path = os.path.join(config_dir, str(getattr(login, "file", "") or ""))
    absolute = os.path.abspath(path)
    path = absolute
    origin = absolute
    parent = os.path.dirname(path)
    try:
        if os.path.exists(parent):
            parent_resolved = os.path.realpath(parent)
            path = os.path.join(parent_resolved, os.path.basename(path))
    except OSError:
        pass
    try:
        if os.path.exists(path):
            path = os.path.realpath(path)
    except OSError:
        pass
    provider = "codex"
    if getattr(login, "binding", "") == BIND_CLAUDE_CODE:
        provider = "claude-code"
    if provider == "codex":
        identity: Callable[[bytes], str] = _codex_identity
    else:

        def identity(raw: bytes) -> str:
            return _claude_identity(config_dir)

    return runner_login_source(provider=provider, path=path, origin=origin, identity=identity)


fileRunnerLoginSource = file_runner_login_source


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_runner_oauth(provider: str, raw: bytes) -> runner_login_snapshot:
    raw = bytes(raw)
    snapshot = runner_login_snapshot(raw=raw)
    if len(raw) > (1 << 20):
        raise ValueError("invalid Runner login")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("invalid Runner login") from exc
    if not isinstance(doc, dict):
        raise ValueError("invalid Runner login")
    tokens = doc.get("tokens")
    claude = doc.get("claudeAiOauth")
    if tokens is not None and not isinstance(tokens, dict):
        raise ValueError("invalid Runner login")
    if claude is not None and not isinstance(claude, dict):
        raise ValueError("invalid Runner login")
    tokens = tokens if isinstance(tokens, dict) else {}
    claude = claude if isinstance(claude, dict) else {}
    codex_access = tokens.get("access_token", "")
    codex_refresh = tokens.get("refresh_token", "")
    if not isinstance(codex_access, str) or not isinstance(codex_refresh, str):
        raise ValueError("invalid Runner login")
    claude_access = claude.get("accessToken", "")
    claude_refresh = claude.get("refreshToken", "")
    claude_expiry = claude.get("expiresAt", 0)
    if not isinstance(claude_access, str) or not isinstance(claude_refresh, str):
        raise ValueError("invalid Runner login")
    if claude_expiry is None:
        claude_expiry = 0
    if not _is_int(claude_expiry):
        raise ValueError("invalid Runner login")
    if provider == "codex":
        snapshot.access, snapshot.refresh = codex_access, codex_refresh
        parts = snapshot.access.split(".")
        if len(parts) == 3:
            claims = _decode_jwt_claims(snapshot.access)
            if claims is not None:
                expiry = claims.get("exp")
                if _is_int(expiry) and expiry > 0:
                    try:
                        snapshot.expiry = datetime.fromtimestamp(expiry, tz=UTC)
                    except (OverflowError, OSError, ValueError):
                        snapshot.expiry = None
    elif provider == "claude-code":
        snapshot.access, snapshot.refresh = claude_access, claude_refresh
        if claude_expiry > 0:
            try:
                snapshot.expiry = datetime.fromtimestamp(claude_expiry / 1000.0, tz=UTC)
            except (OverflowError, OSError, ValueError):
                snapshot.expiry = None
    else:
        raise ValueError("unsupported managed Runner login")
    if snapshot.access == "" or snapshot.refresh == "":
        raise ValueError("Runner OAuth login has no token pair")
    return snapshot


parseRunnerOAuth = parse_runner_oauth


def _read_source(source: runner_login_source) -> runner_login_snapshot:
    if source.origin != "":
        resolved = os.path.realpath(source.origin)
        if not os.path.exists(source.origin):
            raise FileNotFoundError(source.origin)
        if resolved != source.path:
            raise ValueError("Runner login source changed; restart this task")
    raw = read_runner_login_file(
        os.path.dirname(source.path), os.path.basename(source.path)
    )
    snapshot = parse_runner_oauth(source.provider, raw)
    if source.identity is not None:
        snapshot.identity = source.identity(raw)
    return snapshot


def _go_pending_bytes(pending: runner_login_pending) -> bytes:
    head = '{"expected":' + json.dumps(pending.expected, ensure_ascii=False)
    head += ',"identity":' + json.dumps(pending.identity, ensure_ascii=False)
    if pending.login:
        head += ',"login":' + pending.login.decode("utf-8")
    head += "}"
    return head.encode("utf-8")


def _go_receipt_bytes(receipt: runner_login_receipt) -> bytes:
    return (
        '{"digest":'
        + json.dumps(receipt.digest, ensure_ascii=False)
        + ',"identity":'
        + json.dumps(receipt.identity, ensure_ascii=False)
        + "}"
    ).encode("utf-8")


def write_runner_login_state(path: str, value: Any) -> None:
    if isinstance(value, runner_login_pending):
        raw = _go_pending_bytes(value)
    elif isinstance(value, runner_login_receipt):
        raw = _go_receipt_bytes(value)
    else:
        raw = _go_json_marshal(value).encode("utf-8")
    directory = os.path.dirname(path)
    fd, tmp_path = tempfile.mkstemp(prefix=".runner-auth-", dir=directory)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


WriteRunnerLoginState = write_runner_login_state


def write_runner_login_pending(path: str, pending: runner_login_pending) -> None:
    write_runner_login_state(path, pending)


writeRunnerLoginPending = write_runner_login_pending


def runner_login_receipt_path(pending_path: str) -> str:
    suffix = ".pending"
    base = pending_path.removesuffix(suffix)
    return base + ".receipt"


runnerLoginReceiptPath = runner_login_receipt_path


def _record_runner_login(e: RunnerLoginEntry, pending_path: str, snapshot: runner_login_snapshot) -> None:
    receipt = runner_login_receipt(
        digest=login_digest(snapshot.raw), identity=snapshot.identity
    )
    try:
        write_runner_login_state(runner_login_receipt_path(pending_path), receipt)
    except Exception as exc:
        raise ValueError("cannot record canonical Runner refresh") from exc
    e.managed_digest = receipt.digest
    try:
        os.unlink(pending_path)
    except FileNotFoundError:
        pass


recordRunnerLogin = _record_runner_login


def _json_member_raw(text: str, key: str) -> bytes | None:
    decoder = json.JSONDecoder()
    index = 0
    length = len(text)

    def skip(pos: int) -> int:
        while pos < length and text[pos] in " \t\r\n":
            pos += 1
        return pos

    index = skip(index)
    if index >= length or text[index] != "{":
        return None
    index = skip(index + 1)
    if index < length and text[index] == "}":
        return None
    while index < length:
        try:
            name, end = decoder.raw_decode(text, index)
        except ValueError:
            return None
        if not isinstance(name, str):
            return None
        index = skip(end)
        if index >= length or text[index] != ":":
            return None
        index = skip(index + 1)
        value_start = index
        try:
            _, end = decoder.raw_decode(text, value_start)
        except ValueError:
            return None
        value_end = end
        if name == key:
            return text[value_start:value_end].encode("utf-8")
        index = skip(end)
        if index < length and text[index] == ",":
            index = skip(index + 1)
            continue
        return None
    return None


def _parse_pending(data: bytes) -> runner_login_pending:
    try:
        text = data.decode("utf-8")
        parsed = json.loads(text)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("invalid pending Runner refresh") from exc
    if not isinstance(parsed, dict):
        raise ValueError("invalid pending Runner refresh")
    expected = parsed.get("expected", "")
    identity = parsed.get("identity", "")
    if not isinstance(expected, str) or not isinstance(identity, str):
        raise ValueError("invalid pending Runner refresh")
    raw_login = _json_member_raw(text, "login") if "login" in parsed else None
    return runner_login_pending(expected=expected, identity=identity, login=raw_login)


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    if isinstance(ctx, asyncio.CancelledError):
        return True
    if isinstance(ctx, BaseException):
        return True
    cancelled = getattr(ctx, "cancelled", False)
    if callable(cancelled):
        try:
            if cancelled():
                return True
        except Exception:
            return True
    elif bool(cancelled):
        return True
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            if is_set():
                return True
        except Exception:
            return True
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            if done() is True:
                return True
        except Exception:
            pass
    err = getattr(ctx, "err", None)
    if callable(err):
        try:
            value = err()
        except Exception as exc:
            return bool(exc)
        if value not in (None, False):
            return True
    elif isinstance(err, BaseException) or err not in (None, False):
        return True
    return False


def _ctx_error(ctx: Any) -> BaseException:
    if isinstance(ctx, BaseException):
        return ctx
    err = getattr(ctx, "err", None)
    if callable(err):
        try:
            value = err()
            if isinstance(value, BaseException):
                return value
        except Exception as exc:
            return exc
    elif isinstance(err, BaseException):
        return err
    return RuntimeError("context canceled")


def _user_cache_dir() -> str:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or ""
        if base == "":
            raise ValueError("neither LocalAppData nor AppData is defined")
        return base
    if os.sys.platform == "darwin":
        base = os.environ.get("HOME") or ""
        if base == "":
            raise ValueError("neither $XDG_CACHE_HOME nor $HOME are defined")
        return os.path.join(base, "Library", "Caches")
    base = os.environ.get("XDG_CACHE_HOME") or ""
    if base == "":
        home = os.environ.get("HOME") or ""
        if home == "":
            raise ValueError("neither $XDG_CACHE_HOME nor $HOME are defined")
        base = os.path.join(home, ".cache")
    return base


def _lock_file(fd: int, unlocked: bool) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        mode = msvcrt.LK_UNLCK if unlocked else msvcrt.LK_NBLCK
        msvcrt.locking(fd, mode, 1)
    else:
        import fcntl

        operation = fcntl.LOCK_UN if unlocked else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, operation)


async def _acquire_context_lock(lock: threading.Lock, ctx: Any) -> None:
    while True:
        if lock.acquire(blocking=False):
            return
        if _ctx_cancelled(ctx):
            raise _ctx_error(ctx)
        await asyncio.sleep(0.005)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class runner_login_manager:
    def __init__(
        self,
        state_dir: str = "",
        client: Any = None,
        refresh: Callable[..., Any] | None = None,
    ) -> None:
        self.state_dir = state_dir
        self.client = client
        self.refresh = refresh
        self.mu = threading.Lock()
        self.entries: dict[str, RunnerLoginEntry] = {}

    def entry(self, source: runner_login_source) -> tuple[RunnerLoginEntry, str, None]:
        with self.mu:
            root = self.state_dir
            if root == "":
                root = (os.environ.get(RUNNER_AUTH_DIR_ENV) or "").strip()
                if root == "":
                    root = os.path.join(_user_cache_dir(), "HHCortex", "runner-auth")
            try:
                os.makedirs(root, mode=0o700, exist_ok=True)
                info = os.lstat(root)
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError("Runner auth state must be a private directory")
                os.chmod(root, 0o700)
            except ValueError:
                raise
            except OSError as exc:
                if str(exc) == "Runner auth state must be a private directory":
                    raise ValueError(str(exc)) from exc
                raise
            key = login_digest((source.provider + "\x00" + source.path).encode("utf-8"))
            entry = self.entries.get(key)
            if entry is None:
                entry = RunnerLoginEntry()
                self.entries[key] = entry
            return entry, os.path.join(root, key), None

    Entry = entry

    async def locked(self, ctx: Any, source: runner_login_source, fn: Callable[..., Any]) -> Any:
        entry, state_path, _ = self.entry(source)
        await _acquire_context_lock(entry.gate, ctx)
        try:
            lock_path = state_path + ".lock"
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                if os.name == "nt":
                    try:
                        if os.fstat(fd).st_size == 0:
                            os.write(fd, b"\x00")
                    except OSError:
                        pass
                while True:
                    try:
                        _lock_file(fd, False)
                        break
                    except OSError as exc:
                        if os.name == "nt":
                            if getattr(exc, "errno", None) not in (13, 36):
                                raise
                        else:
                            import errno as errno_module

                            if getattr(exc, "errno", None) not in (
                                errno_module.EWOULDBLOCK,
                                errno_module.EAGAIN,
                                errno_module.EACCES,
                            ):
                                raise
                        if _ctx_cancelled(ctx):
                            raise _ctx_error(ctx)
                        await asyncio.sleep(0.025)
                try:
                    result = fn(entry, state_path + ".pending")
                    return await _maybe_await(result)
                finally:
                    try:
                        _lock_file(fd, True)
                    except OSError:
                        pass
            finally:
                os.close(fd)
        finally:
            entry.gate.release()

    Locked = locked

    async def current(self, ctx: Any, source: runner_login_source) -> runner_login_snapshot:
        async def run(entry: RunnerLoginEntry, pending_path: str) -> runner_login_snapshot:
            current, _uncertain = self.recover_sync(source, entry, pending_path)
            return current

        return await self.locked(ctx, source, run)

    Current = current

    def recover_sync(
        self, source: runner_login_source, entry: RunnerLoginEntry, pending_path: str
    ) -> tuple[runner_login_snapshot, bool]:
        try:
            current = _read_source(source)
        except FileNotFoundError:
            for path in (pending_path, runner_login_receipt_path(pending_path)):
                try:
                    os.unlink(path)
                except OSError:
                    pass
            entry.managed_digest = ""
            raise
        except Exception:
            raise
        receipt_path = runner_login_receipt_path(pending_path)
        try:
            with open(receipt_path, "rb") as handle:
                raw = handle.read((16 << 10) + 1)
        except FileNotFoundError:
            raw = None
        except OSError as exc:
            raise ValueError("cannot read Runner refresh receipt") from exc
        if raw is not None:
            if len(raw) > (16 << 10):
                raise ValueError("invalid Runner refresh receipt")
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise ValueError("invalid Runner refresh receipt") from exc
            if not isinstance(parsed, dict):
                raise ValueError("invalid Runner refresh receipt")
            digest = parsed.get("digest", "")
            identity = parsed.get("identity", "")
            if not isinstance(digest, str) or not isinstance(identity, str):
                raise ValueError("invalid Runner refresh receipt")
            if digest == login_digest(current.raw) and identity == current.identity:
                entry.managed_digest = digest
        try:
            with open(pending_path, "rb") as handle:
                data = handle.read((2 << 20) + 1)
        except FileNotFoundError:
            return current, False
        except OSError as exc:
            raise ValueError("cannot read pending Runner refresh") from exc
        if len(data) > (2 << 20):
            raise ValueError("cannot read pending Runner refresh")
        pending = _parse_pending(data)
        if pending.login is not None and pending.login == current.raw:
            _record_runner_login(entry, pending_path, current)
            return current, False
        if pending.expected != login_digest(current.raw) or pending.identity != current.identity:
            return current, False
        if not pending.login:
            return current, True
        parse_runner_oauth(source.provider, pending.login)
        if pending.identity != "":
            identity_fn = source.identity
            pending_identity = identity_fn(pending.login) if callable(identity_fn) else ""
            if pending_identity != pending.identity:
                raise ValueError("pending Runner refresh belongs to another account")
        _replace_runner_login_file(
            os.path.dirname(source.path), os.path.basename(source.path), current.raw, pending.login
        )
        updated = _read_source(source)
        if updated.raw == pending.login:
            _record_runner_login(entry, pending_path, updated)
        return updated, False

    Recover = recover_sync
    recover = recover_sync

    async def renew(
        self, ctx: Any, source: runner_login_source, stale: runner_login_snapshot
    ) -> runner_login_snapshot:
        async def run(entry: RunnerLoginEntry, pending_path: str) -> runner_login_snapshot:
            current, uncertain = self.recover_sync(source, entry, pending_path)
            if current.identity != stale.identity:
                raise ValueError("Runner account changed; restart this task")
            if current.raw != stale.raw:
                if current.identity == "" and entry.managed_digest != login_digest(current.raw):
                    raise ValueError("Runner login changed without an account anchor; restart this task")
                return current
            if uncertain:
                raise ValueError("Runner refresh outcome is unknown; update the host login before retrying")
            if _ctx_cancelled(ctx):
                raise _ctx_error(ctx)
            try:
                write_runner_login_pending(
                    pending_path,
                    runner_login_pending(
                        expected=login_digest(current.raw), identity=current.identity
                    ),
                )
            except Exception as exc:
                raise ValueError("cannot journal Runner refresh") from exc
            refresh = self.refresh if self.refresh is not None else self.refresh_oauth
            refresh_ctx = RunnerLoginContext(30.0)
            try:
                canonical = await _refresh_without_cancelling(refresh, refresh_ctx, source.provider, current.raw)
            except TimeoutError as exc:
                raise ValueError("Runner login refresh unavailable; credentials retained") from exc
            except Exception as exc:
                if isinstance(exc, RunnerRefreshRejected):
                    try:
                        os.unlink(pending_path)
                    except OSError:
                        pass
                raise
            if isinstance(canonical, str):
                canonical = canonical.encode("utf-8")
            canonical = bytes(canonical)
            try:
                write_runner_login_pending(
                    pending_path,
                    runner_login_pending(
                        expected=login_digest(current.raw),
                        identity=current.identity,
                        login=canonical,
                    ),
                )
            except Exception as exc:
                raise ValueError("cannot preserve refreshed Runner login") from exc
            parse_runner_oauth(source.provider, canonical)
            if current.identity != "":
                identity_fn = source.identity
                canonical_identity = identity_fn(canonical) if callable(identity_fn) else ""
                if canonical_identity != current.identity:
                    raise ValueError("refreshed Runner login belongs to another account")
            try:
                _read_source(source)
            except Exception as exc:
                raise ValueError(
                    "Runner login source changed during refresh; response retained privately"
                ) from exc
            try:
                _replace_runner_login_file(
                    os.path.dirname(source.path),
                    os.path.basename(source.path),
                    current.raw,
                    canonical,
                )
            except Exception as exc:
                raise ValueError("refreshed Runner login is pending recovery") from exc
            try:
                updated = _read_source(source)
            except Exception as exc:
                raise ValueError("Runner login removed during refresh") from exc
            if updated.raw != canonical:
                if updated.identity == "" or updated.identity != current.identity:
                    raise ValueError("Runner account changed during refresh")
                return updated
            _record_runner_login(entry, pending_path, updated)
            return updated

        return await self.locked(ctx, source, run)

    Renew = renew

    async def refresh_oauth(self, ctx: Any, provider: str, original: bytes) -> bytes:
        snapshot = parse_runner_oauth(provider, original)
        endpoint = CODEX_OAUTH_ENDPOINT
        client_id = CODEX_OAUTH_CLIENT_ID
        body: dict[str, Any] = {
            "grant_type": "refresh_token",
            "refresh_token": snapshot.refresh,
        }
        try:
            parsed_original = json.loads(bytes(original).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            parsed_original = {}
        if not isinstance(parsed_original, dict):
            parsed_original = {}
        if provider == "claude-code":
            endpoint = CLAUDE_OAUTH_ENDPOINT
            client_id = CLAUDE_RUNNER_OAUTH_CLIENT_ID
            oauth = parsed_original.get("claudeAiOauth")
            scopes = oauth.get("scopes") if isinstance(oauth, dict) else None
            if isinstance(scopes, list) and len(scopes) > 0 and all(isinstance(item, str) for item in scopes):
                body["scope"] = " ".join(scopes)
        else:
            tokens = parsed_original.get("tokens")
            provenance = tokens.get("oauth_provenance") if isinstance(tokens, dict) else None
            issuer = provenance.get("issuer") if isinstance(provenance, dict) else ""
            client = provenance.get("client_id") if isinstance(provenance, dict) else ""
            if isinstance(issuer, str) and isinstance(client, str) and issuer != "" and client != "":
                endpoint = issuer.rstrip("/") + "/oauth/token"
                client_id = client
            else:
                override = (os.environ.get("CODEX_APP_SERVER_LOGIN_CLIENT_ID") or "").strip()
                if override != "":
                    client_id = override
            override = (os.environ.get("CODEX_REFRESH_TOKEN_URL_OVERRIDE") or "").strip()
            if override != "":
                endpoint = override
        body["client_id"] = client_id
        raw_body = _go_json_marshal(body).encode("utf-8")
        if not _valid_endpoint(endpoint):
            raise RunnerRefreshRejected("invalid Runner OAuth endpoint")
        try:
            status, data = await self._http_post(ctx, endpoint, raw_body)
        except RunnerRefreshRejected:
            raise
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("Runner login refresh unavailable; credentials retained") from exc
        failure_message = f"Runner login refresh rejected (HTTP {status}); credentials retained"
        if data is None:
            raise RunnerRefreshRejected(failure_message)
        if len(data) > (1 << 20) or status != 200:
            if status >= 400 and status < 500 and status != 408:
                raise RunnerRefreshRejected(failure_message)
            raise ValueError(failure_message)
        try:
            tokens_doc = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("invalid Runner OAuth response") from exc
        if not isinstance(tokens_doc, dict):
            raise ValueError("invalid Runner OAuth response")
        access = tokens_doc.get("access_token", "")
        refresh = tokens_doc.get("refresh_token", "")
        id_token = tokens_doc.get("id_token", "")
        expires_in = tokens_doc.get("expires_in", 0)
        scope = tokens_doc.get("scope", "")
        if not isinstance(access, str) or not isinstance(refresh, str) or not isinstance(id_token, str):
            raise ValueError("invalid Runner OAuth response")
        if not isinstance(scope, str):
            raise ValueError("invalid Runner OAuth response")
        if expires_in is None:
            expires_in = 0
        if not _is_int(expires_in):
            raise ValueError("invalid Runner OAuth response")
        if access == "":
            raise ValueError("invalid Runner OAuth response")
        doc = parsed_original
        key, access_key, refresh_key = "tokens", "access_token", "refresh_token"
        if provider == "claude-code":
            key, access_key, refresh_key = "claudeAiOauth", "accessToken", "refreshToken"
        values = doc.get(key)
        if not isinstance(values, dict):
            raise ValueError("invalid Runner OAuth record")
        values = dict(values)
        values[access_key] = access
        if refresh != "":
            values[refresh_key] = refresh
        if provider == "codex":
            if id_token != "":
                values["id_token"] = id_token
            doc["last_refresh"] = _rfc3339_nano_now()
        else:
            if expires_in <= 0:
                raise ValueError("Runner OAuth response has no expiry")
            values["expiresAt"] = int((time.time() + expires_in) * 1000)
            if scope != "":
                values["scopes"] = scope.split()
        doc[key] = values
        return _go_json_marshal(doc).encode("utf-8")

    refreshOAuth = refresh_oauth
    RefreshOAuth = refresh_oauth

    async def _http_post(self, ctx: Any, endpoint: str, raw_body: bytes) -> tuple[int, bytes | None]:
        headers = {"Content-Type": "application/json"}
        client = self.client
        if client is None:
            try:
                import httpx
            except ImportError:  # pragma: no cover - httpx is a project dependency
                return await asyncio.to_thread(_urllib_post, endpoint, raw_body, 25.0)
            try:
                async with httpx.AsyncClient(timeout=25.0, follow_redirects=False) as session:
                    response = await session.post(endpoint, content=raw_body, headers=headers)
                    body = response.content
                    return int(response.status_code), bytes(body)
            except Exception as exc:
                raise ValueError("Runner login refresh unavailable; credentials retained") from exc
        post = getattr(client, "post", None)
        if callable(post):
            try:
                result = post(endpoint, content=raw_body, headers=headers)
                response = await _maybe_await(result)
            except Exception as exc:
                raise ValueError("Runner login refresh unavailable; credentials retained") from exc
            status = getattr(response, "status_code", getattr(response, "status", 0))
            content = getattr(response, "content", None)
            if content is None:
                reader = getattr(response, "aread", None) or getattr(response, "read", None)
                if callable(reader):
                    try:
                        content = await _maybe_await(reader())
                    except Exception as exc:
                        raise ValueError("Runner login refresh unavailable; credentials retained") from exc
            if content is None:
                content = b""
            if isinstance(content, str):
                content = content.encode("utf-8")
            return int(status or 0), bytes(content)
        if callable(client):
            try:
                result = client(endpoint, raw_body, headers)
                response = await _maybe_await(result)
            except Exception as exc:
                raise ValueError("Runner login refresh unavailable; credentials retained") from exc
            return _response_tuple(response)
        raise ValueError("Runner login refresh unavailable; credentials retained")


runnerLoginManager = runner_login_manager


def _valid_endpoint(endpoint: str) -> bool:
    if not endpoint or any(ch in endpoint for ch in " \t\r\n\x00"):
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in endpoint):
        return False
    try:
        from urllib.parse import urlsplit

        parsed = urlsplit(endpoint)
    except ValueError:
        return False
    return not (parsed.scheme == "" and endpoint.startswith(":"))


def _response_tuple(response: Any) -> tuple[int, bytes]:
    status = getattr(response, "status_code", getattr(response, "status", 0))
    content = getattr(response, "content", None)
    if content is None:
        content = getattr(response, "body", b"")
    if isinstance(content, str):
        content = content.encode("utf-8")
    return int(status or 0), bytes(content or b"")


def _urllib_post(endpoint: str, raw_body: bytes, timeout: float) -> tuple[int, bytes]:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        endpoint,
        data=raw_body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read((1 << 20) + 1)
    except urllib.error.HTTPError as exc:
        try:
            data = exc.read((1 << 20) + 1)
        except Exception:
            data = b""
        return int(exc.code), data


def _rfc3339_nano_now() -> str:
    now = datetime.now(UTC)
    base = now.strftime("%Y-%m-%dT%H:%M:%S")
    micros = now.microsecond
    if micros:
        return base + "." + f"{micros:06d}".rstrip("0") + "Z"
    return base + "Z"


async def _refresh_without_cancelling(
    refresh: Callable[..., Any], ctx: Any, provider: str, raw: bytes
) -> Any:
    task = asyncio.ensure_future(_maybe_await(refresh(ctx, provider, raw)))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 30.0
    while True:
        if task.done():
            return task.result()
        remaining = deadline - loop.time()
        if remaining <= 0:
            task.cancel()
            raise TimeoutError
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=min(0.05, remaining))
        except TimeoutError:
            continue
        except asyncio.CancelledError:
            # The trusted exchange must finish even if its caller went away.
            if task.done():
                return task.result()
            continue


NATIVE_RUNNER_LOGINS = runner_login_manager()
native_runner_logins = NATIVE_RUNNER_LOGINS

__all__ = [
    "CLAUDE_RUNNER_OAUTH_CLIENT_ID",
    "NATIVE_RUNNER_LOGINS",
    "RunnerLoginContext",
    "RunnerLoginEntry",
    "RunnerLoginPending",
    "RunnerLoginReceipt",
    "RunnerLoginSnapshot",
    "RunnerLoginSource",
    "RunnerRefreshRejected",
    "file_runner_login_source",
    "jwt_runner_principal",
    "login_digest",
    "native_runner_logins",
    "parse_runner_oauth",
    "recordRunnerLogin",
    "runner_login_manager",
    "runner_login_pending",
    "runner_login_receipt",
    "runner_login_receipt_path",
    "runner_login_snapshot",
    "runner_login_source",
    "write_runner_login_pending",
    "write_runner_login_state",
]