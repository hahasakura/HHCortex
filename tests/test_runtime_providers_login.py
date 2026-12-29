"""Runner login manager, lease, Antigravity and Claude bridge tests."""

# ruff: noqa: B023 - test closures run synchronously within each loop iteration.

from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.runtime import runner_login_antigravity_identity as agy_identity
from hhcortex.runtime.conversation_runner_login import runner_login_spec
from hhcortex.runtime.core import CommandSpec
from hhcortex.runtime.runner_login_antigravity import (
    antigravity_keyring_login,
    parse_antigravity_login,
    read_antigravity_runner_login,
    same_antigravity_login,
)
from hhcortex.runtime.runner_login_antigravity_identity import (
    canonical_antigravity_refresh,
    google_runner_identity,
    verify_antigravity_refresh_identity,
)
from hhcortex.runtime.runner_login_claude import claude_login_bridge
from hhcortex.runtime.runner_login_lease import (
    bind_runner_login_lease,
    new_runner_login_lease,
)
from hhcortex.runtime.runner_login_manager import (
    RunnerRefreshRejected,
    file_runner_login_source,
    login_digest,
    parse_runner_oauth,
    runner_login_manager,
    runner_login_pending,
    write_runner_login_pending,
)

AGY_ORIGINAL_LOGIN = (
    '{"token":{"access_token":"old-access","refresh_token":"original-refresh",'
    '"expiry":"2026-11-01T00:00:00Z"},"auth_method":"consumer",'
    '"id_token_email":"owner@example.test"}'
)


def _agy_refreshed_expiry() -> str:
    expiry = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)
    return expiry.strftime("%Y-%m-%dT%H:%M:%SZ")


def _agy_refreshed_login(expiry: str | None = None) -> str:
    return (
        '{"token":{"access_token":"new-access","refresh_token":"original-refresh",'
        '"token_type":"Bearer","expiry":"'
        + (expiry or _agy_refreshed_expiry())
        + '"},"auth_method":"consumer","id_token_email":"owner@example.test"}'
    )


def _same_json(left: bytes | str, right: bytes | str) -> bool:
    a = json.loads(left.decode("utf-8") if isinstance(left, bytes) else left)
    b = json.loads(right.decode("utf-8") if isinstance(right, bytes) else right)
    return a == b


@pytest.fixture
def agy_identity_fixture():
    previous = agy_identity.antigravityIdentityClient

    def install(email: str = "owner@example.test", *, fail: bool = False) -> None:
        class Client:
            def do(self, request: Any) -> tuple[int, bytes]:
                if fail:
                    raise ConnectionError("offline")
                authorization = ""
                headers = getattr(request, "headers", None) or {}
                for key, value in headers.items():
                    if str(key).lower() == "authorization":
                        authorization = str(value)
                owner = "other@example.test" if "foreign-access" in authorization else email
                body = json.dumps(
                    {
                        "sub": "fixture-subject-" + owner,
                        "email": owner,
                        "email_verified": True,
                    }
                ).encode("utf-8")
                return 200, body

        agy_identity._set_identity_client(Client())

    try:
        yield install
    finally:
        agy_identity._set_identity_client(previous)


def _agy_file_login_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, install: Any
) -> Path:
    install("owner@example.test")
    host = tmp_path / "host"
    monkeypatch.setenv("HOME", str(host))
    monkeypatch.setenv("USERPROFILE", str(host))
    monkeypatch.setenv("SSH_CONNECTION", "test-remote-session")
    path = host / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    path.parent.mkdir(parents=True)
    path.write_text(AGY_ORIGINAL_LOGIN, encoding="utf-8")
    return path


def test_antigravity_refresh_keeps_trusted_metadata(agy_identity_fixture: Any) -> None:
    agy_identity_fixture("owner@example.test")
    refreshed = _agy_refreshed_login()
    candidate = json.loads(refreshed)
    candidate["id_token"] = "sandbox-forged-identity"
    candidate["extra_setting"] = "sandbox-setting"
    raw = json.dumps(candidate).encode("utf-8")
    canonical = canonical_antigravity_refresh(AGY_ORIGINAL_LOGIN.encode("utf-8"), raw)
    assert canonical is not None
    assert _same_json(canonical, refreshed)


def test_antigravity_identity_failure_keeps_host(agy_identity_fixture: Any) -> None:
    agy_identity_fixture(fail=True)
    stored = AGY_ORIGINAL_LOGIN
    writes = 0

    def read() -> str:
        return stored

    def write(value: str) -> None:
        nonlocal stored, writes
        stored = value
        writes += 1

    _, keep = antigravity_keyring_login(read, write)
    with pytest.raises(ValueError):
        keep(_agy_refreshed_login().encode("utf-8"))
    assert writes == 0
    assert stored == AGY_ORIGINAL_LOGIN


def test_antigravity_keyring_login_refresh_table(agy_identity_fixture: Any) -> None:
    agy_identity_fixture("owner@example.test")
    refreshed_login = _agy_refreshed_login()
    expiry_field = json.dumps(_agy_refreshed_expiry())
    cases = [
        ("refresh", "", refreshed_login, True, False),
        ("host switched accounts", "different-host-login", refreshed_login, False, False),
        ("host logged out", "missing", refreshed_login, False, False),
        (
            "sandbox switched accounts",
            "",
            refreshed_login.replace("owner@example.test", "other@example.test"),
            False,
            True,
        ),
        (
            "sandbox changed only refresh token",
            "",
            AGY_ORIGINAL_LOGIN.replace("original-refresh", "foreign-refresh"),
            False,
            True,
        ),
        (
            "sandbox forged local identity",
            "",
            refreshed_login.replace("new-access", "foreign-access"),
            False,
            True,
        ),
        ("unchanged", "", AGY_ORIGINAL_LOGIN, False, False),
        (
            "unchanged access with updated metadata",
            "",
            refreshed_login.replace("new-access", "old-access", 1),
            False,
            False,
        ),
        (
            "refresh with malformed expiry",
            "",
            refreshed_login.replace(expiry_field, '"expiry":"invalid"', 1),
            False,
            True,
        ),
        (
            "refresh with missing expiry",
            "",
            refreshed_login.replace("," + '"expiry":' + expiry_field, "", 1),
            False,
            True,
        ),
        (
            "refresh with null expiry",
            "",
            refreshed_login.replace(expiry_field, '"expiry":null', 1),
            False,
            True,
        ),
        (
            "refresh with already expired metadata",
            "",
            refreshed_login.replace(expiry_field, '"expiry":"2000-01-01T00:00:00Z"', 1),
            False,
            True,
        ),
        (
            "refresh with invalid token type",
            "",
            refreshed_login.replace('"Bearer"', '"unsupported"', 1),
            False,
            True,
        ),
        (
            "refresh without token type",
            "",
            refreshed_login.replace('"token_type":"Bearer",', "", 1),
            True,
            False,
        ),
    ]
    for name, concurrent, refreshed, want_write, want_error in cases:
        stored = AGY_ORIGINAL_LOGIN
        writes = 0

        def read() -> str:
            if stored == "missing":
                raise FileNotFoundError("missing")
            return stored

        def write(value: str) -> None:
            nonlocal stored, writes
            stored = value
            writes += 1

        _, keep = antigravity_keyring_login(read, write)
        if concurrent:
            stored = concurrent
        error: BaseException | None = None
        try:
            keep(refreshed.encode("utf-8"))
        except BaseException as exc:
            error = exc
        assert (error is not None) is want_error, (name, error)
        assert (writes == 1) is want_write, (name, writes, error)

    def failing_read() -> str:
        raise RuntimeError("private-keychain-diagnostic")

    with pytest.raises(ValueError) as exc_info:
        antigravity_keyring_login(failing_read, lambda _value: None)
    assert "private-keychain-diagnostic" not in str(exc_info.value)


def test_antigravity_file_login_ignores_metadata_only_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agy_identity_fixture: Any
) -> None:
    path = _agy_file_login_fixture(tmp_path, monkeypatch, agy_identity_fixture)
    original, keep = read_antigravity_runner_login()
    candidate = original.decode("utf-8").replace("2026-11-01T00:00:00Z", "invalid", 1)
    keep(candidate.encode("utf-8"))
    assert path.read_bytes() == original


def test_antigravity_file_login_keep_canonicalizes_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agy_identity_fixture: Any
) -> None:
    path = _agy_file_login_fixture(tmp_path, monkeypatch, agy_identity_fixture)
    original, keep = read_antigravity_runner_login()
    refreshed = _agy_refreshed_login()
    candidate = json.loads(refreshed)
    candidate["id_token"] = "sandbox-forged-identity"
    candidate["extra_setting"] = "sandbox-setting"
    keep(json.dumps(candidate).encode("utf-8"))
    stored = path.read_bytes()
    assert _same_json(stored, refreshed)
    assert "sandbox-forged-identity" not in stored.decode("utf-8")
    assert "extra_setting" not in stored.decode("utf-8")
    assert original == AGY_ORIGINAL_LOGIN.encode("utf-8")


def test_antigravity_login_identity_migration(agy_identity_fixture: Any) -> None:
    agy_identity_fixture("owner@example.test")
    claims = base64.urlsafe_b64encode(json.dumps({"email": "owner@example.test"}).encode()).decode().rstrip("=")
    original = json.loads(AGY_ORIGINAL_LOGIN)
    original.pop("id_token_email")
    original["id_token"] = "header." + claims + ".signature"
    raw = json.dumps(original).encode("utf-8")
    assert same_antigravity_login(raw, _agy_refreshed_login().encode("utf-8"))
    other = _agy_refreshed_login().replace("owner@example.test", "other@example.test")
    assert not same_antigravity_login(raw, other.encode("utf-8"))


def test_antigravity_identity_decoder_and_verifier(agy_identity_fixture: Any) -> None:
    agy_identity_fixture("owner@example.test")
    identity = google_runner_identity("new-access")
    assert identity.subject == "fixture-subject-owner@example.test"
    assert identity.email == "owner@example.test"
    assert identity.verified

    before = parse_antigravity_login(AGY_ORIGINAL_LOGIN.encode("utf-8"))
    assert before.auth_method == "consumer"
    assert before.email == "owner@example.test"
    assert before.token is not None and before.token.access == "old-access"
    verify_antigravity_refresh_identity(before, "new-access")
    with pytest.raises(ValueError, match="account changed"):
        verify_antigravity_refresh_identity(before, "foreign-access")

    # The strict decoder rejects wrong field types and non-JSON constants.
    previous = agy_identity.antigravityIdentityClient

    class BadClient:
        def __init__(self, body: bytes) -> None:
            self.body = body

        def do(self, request: Any) -> tuple[int, bytes]:
            return 200, self.body

    try:
        for body in (b'{"sub":1}', b'{"sub":"x","email_verified":"yes"}', b'{"sub":NaN}'):
            agy_identity._set_identity_client(BadClient(body))
            with pytest.raises(ValueError, match="cannot verify"):
                google_runner_identity("token")
        agy_identity._set_identity_client(BadClient(b'{"sub":"x"'))
        with pytest.raises(ValueError, match="cannot verify"):
            google_runner_identity("token")
    finally:
        agy_identity._set_identity_client(previous)


def _jwt(user: str, generation: int) -> str:
    claims = {
        "sub": user,
        "jti": generation,
        "exp": int(time.time() + 3600),
        "https://api.openai.com/auth": {"chatgpt_user_id": user},
    }
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "header." + payload + ".signature"


def _managed_login_fixture(
    tmp_path: Path, provider: str, label: str = ""
) -> tuple[Any, bytes, bytes]:
    root = tmp_path / ("login-" + (label or provider) + "-" + str(time.time_ns()))
    root.mkdir(parents=True)

    def make_login(generation: int) -> bytes:
        if provider == "codex":
            doc: dict[str, Any] = {
                "auth_mode": "chatgpt",
                "tokens": {
                    "id_token": _jwt("user-a", generation),
                    "account_id": "account-a",
                    "access_token": _jwt("user-a", generation),
                    "refresh_token": f"host-refresh-{generation}",
                },
            }
        else:
            doc = {
                "claudeAiOauth": {
                    "accessToken": f"claude-access-{generation}",
                    "refreshToken": f"host-refresh-{generation}",
                    "expiresAt": int((time.time() + 3600) * 1000),
                    "subscriptionType": "test",
                }
            }
        return json.dumps(doc).encode("utf-8")

    login = runner_login_spec(provider)
    assert login is not None
    source = file_runner_login_source(login, str(root))
    if provider == "claude-code":
        (root / ".claude.json").write_text(
            '{"oauthAccount":{"accountUuid":"user-a","organizationUuid":"org-a"}}',
            encoding="utf-8",
        )
    original, renewed = make_login(0), make_login(1)
    Path(source.path).write_bytes(original)
    return source, original, renewed


def test_runner_login_manager_coalesces_concurrent_refresh(tmp_path: Path) -> None:
    for provider in ("codex", "claude-code"):
        source, original, renewed = _managed_login_fixture(tmp_path, provider)
        calls = 0
        calls_lock = threading.Lock()

        def refresh(_ctx: Any, _provider: str, _raw: bytes) -> bytes:
            nonlocal calls
            with calls_lock:
                calls += 1
            time.sleep(0.02)
            return renewed

        manager = runner_login_manager(state_dir=str(tmp_path / ("state-" + provider)), refresh=refresh)
        stale = asyncio.run(manager.current(None, source))
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                got = asyncio.run(manager.renew(None, source, stale))
                if got.raw != renewed:
                    errors.append(AssertionError("did not reuse authoritative pair"))
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors, errors
        assert calls == 1, calls
        current = Path(source.path).read_bytes()
        assert current != original and current == renewed


def test_runner_login_manager_coordinates_instances(tmp_path: Path) -> None:
    source, _original, renewed = _managed_login_fixture(tmp_path, "codex")
    state = str(tmp_path / "state-shared")
    calls = 0
    calls_lock = threading.Lock()

    def refresh(_ctx: Any, _provider: str, _raw: bytes) -> bytes:
        nonlocal calls
        with calls_lock:
            calls += 1
        time.sleep(0.04)
        return renewed

    a = runner_login_manager(state_dir=state, refresh=refresh)
    b = runner_login_manager(state_dir=state, refresh=refresh)
    stale = asyncio.run(a.current(None, source))
    errors: list[BaseException] = []

    def worker(manager: runner_login_manager) -> None:
        try:
            asyncio.run(manager.renew(None, source, stale))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(m,)) for m in (a, b)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors, errors
    assert calls == 1, calls


def test_runner_login_manager_recovers_before_retry(tmp_path: Path) -> None:
    source, original, renewed = _managed_login_fixture(tmp_path, "codex")

    def refresh(_ctx: Any, _provider: str, _raw: bytes) -> bytes:
        raise AssertionError("consumed refresh token redeemed again")

    manager = runner_login_manager(state_dir=str(tmp_path / "state"), refresh=refresh)
    stale = asyncio.run(manager.current(None, source))
    _entry, path, _ = manager.entry(source)
    write_runner_login_pending(
        path + ".pending",
        runner_login_pending(
            expected=login_digest(original),
            identity=stale.identity,
            login=renewed,
        ),
    )
    got = asyncio.run(manager.renew(None, source, stale))
    assert got.raw == renewed


def test_runner_login_manager_receipt_without_account_metadata(tmp_path: Path) -> None:
    source, _original, renewed = _managed_login_fixture(tmp_path, "claude-code")
    source.identity = lambda _raw: ""
    state = str(tmp_path / "state")
    first = runner_login_manager(state_dir=state, refresh=lambda _c, _p, _r: renewed)
    stale = asyncio.run(first.current(None, source))
    asyncio.run(first.renew(None, source, stale))

    def unexpected(_ctx: Any, _provider: str, _raw: bytes) -> bytes:
        raise AssertionError("unnecessary second exchange")

    restarted = runner_login_manager(state_dir=state, refresh=unexpected)
    got = asyncio.run(restarted.renew(None, source, stale))
    assert got.raw == renewed

    foreign = renewed.replace(b"claude-access-1", b"foreign-access")
    Path(source.path).write_bytes(foreign)
    with pytest.raises(ValueError):
        asyncio.run(restarted.renew(None, source, stale))


class _OAuthClient:
    def __init__(self, before_refresh: str, after: dict[str, str], rotate: bool) -> None:
        self.before_refresh = before_refresh
        self.after = after
        self.rotate = rotate
        self.requests: list[tuple[str, bytes]] = []

    def post(self, endpoint: str, content: bytes = b"", headers: Any = None) -> Any:
        self.requests.append((endpoint, content))
        request = json.loads(content.decode("utf-8"))
        assert request["refresh_token"] == self.before_refresh
        assert request["grant_type"] == "refresh_token"
        assert request["client_id"]
        response: dict[str, Any] = {
            "access_token": self.after["access"],
            "expires_in": 3600,
            "scope": "user:inference user:profile",
        }
        if self.rotate:
            response["refresh_token"] = self.after["refresh"]

        class Response:
            status_code = 200
            content_body = json.dumps(response).encode("utf-8")

            @property
            def content(self) -> bytes:
                return self.content_body

        return Response()


def test_runner_login_oauth_adapter(tmp_path: Path) -> None:
    for provider in ("codex", "claude-code"):
        for rotate in (False, True):
            source, original, renewed = _managed_login_fixture(
                tmp_path, provider, f"{provider}-{rotate}"
            )
            before = parse_runner_oauth(provider, original)
            after = parse_runner_oauth(provider, renewed)
            client = _OAuthClient(
                before.refresh,
                {"access": after.access, "refresh": after.refresh},
                rotate,
            )
            manager = runner_login_manager(
                state_dir=str(tmp_path / f"state-{provider}-{rotate}"), client=client
            )
            stale = asyncio.run(manager.current(None, source))
            got = asyncio.run(manager.renew(None, source, stale))
            want_refresh = after.refresh if rotate else before.refresh
            assert got.access == after.access
            assert got.refresh == want_refresh
            assert client.requests and client.requests[0][0].startswith("https://")
            if provider == "claude-code" and got.expiry is not None:
                remaining = (got.expiry - datetime.now(UTC)).total_seconds()
                assert remaining >= 59 * 60
            _entry, path, _ = manager.entry(source)
            assert not Path(path + ".pending").exists()
            receipt = Path(path + ".receipt").read_bytes()
            assert b"host-refresh" not in receipt


def test_runner_login_executor_runner_rejects_incomplete_oauth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hhcortex.runtime.conversation_runner_login import prepare_conversation_runner_login

    for provider in ("codex", "claude-code"):
        login = runner_login_spec(provider)
        assert login is not None
        host = tmp_path / ("host-" + provider)
        host.mkdir()
        root = tmp_path / ("root-" + provider)
        monkeypatch.setenv(login.config_env, str(host))
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "")
        raw = '{"tokens":{"refresh_token":"host-only-refresh"}}'
        if provider == "claude-code":
            raw = '{"claudeAiOauth":{"refreshToken":"host-only-refresh"}}'
        (host / login.file).write_text(raw, encoding="utf-8")
        with pytest.raises(ValueError, match="不完整"):
            prepare_conversation_runner_login(str(root), login, True)
        assert not (root / "home" / login.dir / login.file).exists()


def test_runner_login_refresh_survives_caller_cancellation(
    tmp_path: Path,
) -> None:
    source, _original, renewed = _managed_login_fixture(tmp_path, "codex")
    started = threading.Event()
    release = threading.Event()

    async def refresh(_ctx: Any, _provider: str, _raw: bytes) -> bytes:
        started.set()
        await asyncio.to_thread(release.wait, 5)
        return renewed

    manager = runner_login_manager(
        state_dir=str(tmp_path / "state"), refresh=refresh
    )
    stale = asyncio.run(manager.current(None, source))

    async def run() -> Any:
        task = asyncio.create_task(manager.renew(None, source, stale))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        release.set()
        return await task

    got = asyncio.run(run())
    assert got.raw == renewed
    assert Path(source.path).read_bytes() == renewed


def test_runner_login_manager_uncertain_exchange(tmp_path: Path) -> None:
    for definitive in (False, True):
        source, original, _renewed = _managed_login_fixture(
            tmp_path, "codex", f"codex-{definitive}"
        )
        calls = 0

        def refresh(_ctx: Any, _provider: str, _raw: bytes) -> bytes:
            nonlocal calls
            calls += 1
            error = RuntimeError("no response")
            if definitive:
                raise RunnerRefreshRejected(str(error))
            raise error

        manager = runner_login_manager(
            state_dir=str(tmp_path / f"state-{definitive}"), refresh=refresh
        )
        stale = asyncio.run(manager.current(None, source))
        for _ in range(2):
            with pytest.raises(Exception):  # noqa: B017
                asyncio.run(manager.renew(None, source, stale))
        assert calls == (2 if definitive else 1), calls
        restarted = runner_login_manager(
            state_dir=manager.state_dir, refresh=refresh
        )
        current = asyncio.run(restarted.current(None, source))
        assert current.raw == original
        if not definitive:
            with pytest.raises(ValueError, match="unknown"):
                asyncio.run(restarted.renew(None, source, current))
            assert calls == 1


def test_runner_login_lease_keeps_refresh_token_on_host(tmp_path: Path) -> None:
    source, _original, renewed = _managed_login_fixture(tmp_path, "codex")
    calls = 0

    def refresh(_ctx: Any, _provider: str, _raw: bytes) -> bytes:
        nonlocal calls
        calls += 1
        return renewed

    manager = runner_login_manager(
        state_dir=str(tmp_path / "state"), refresh=refresh
    )
    leases = []
    for _ in range(3):
        lease = new_runner_login_lease(None, manager, source, False)
        leases.append(lease)
        credential = lease.credential()
        assert b"host-refresh" not in credential

    def request(lease: Any, nonce: str) -> tuple[bytes, int]:
        import urllib.error
        import urllib.request

        body = json.dumps(
            {"grant_type": "refresh_token", "refresh_token": nonce}
        ).encode("utf-8")
        req = urllib.request.Request(
            lease.endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.read(), int(response.status)
        except urllib.error.HTTPError as exc:
            return exc.read(), int(exc.code)

    errors: list[BaseException] = []

    def worker(lease: Any) -> None:
        try:
            raw, status = request(lease, lease.id)
            assert status == 200 and b"host-refresh" not in raw
        except BaseException as exc:
            errors.append(exc)

    try:
        threads = [threading.Thread(target=worker, args=(lease,)) for lease in leases]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors, errors
        assert calls == 1, calls
        a, status = request(leases[0], leases[0].id)
        assert status == 200
        b, status = request(leases[0], leases[0].id)
        assert status == 200 and a == b
        assert calls == 1
        _raw, status = request(leases[0], "host-refresh-0")
        assert status == 400
        assert calls == 1
    finally:
        for lease in leases:
            lease.close()


def test_runner_login_pending_recovery(tmp_path: Path) -> None:
    for scenario in ("recover", "logout", "other account"):
        source, original, renewed = _managed_login_fixture(
            tmp_path, "codex", scenario.replace(" ", "-")
        )
        manager = runner_login_manager(state_dir=str(tmp_path / f"state-{scenario}"))
        _entry, path, _ = manager.entry(source)
        write_runner_login_pending(
            path + ".pending",
            runner_login_pending(
                expected=login_digest(original),
                identity=source.identity(original) if source.identity else "",
                login=renewed,
            ),
        )
        if scenario == "logout":
            Path(source.path).unlink()
        elif scenario == "other account":
            Path(source.path).write_bytes(original.replace(b"account-a", b"account-b"))
        if scenario == "recover":
            got = asyncio.run(manager.current(None, source))
            assert got.raw == renewed
        elif scenario == "logout":
            with pytest.raises(Exception):  # noqa: B017
                asyncio.run(manager.current(None, source))
            assert not Path(source.path).exists()
        else:
            got = asyncio.run(manager.current(None, source))
            assert b"account-b" in got.raw


def test_runner_login_does_not_adopt_another_account(tmp_path: Path) -> None:
    source, _original, renewed = _managed_login_fixture(tmp_path, "codex")

    def refresh(_ctx: Any, _provider: str, _raw: bytes) -> bytes:
        raise AssertionError("unexpected issuer request")

    manager = runner_login_manager(state_dir=str(tmp_path / "state"), refresh=refresh)
    stale = asyncio.run(manager.current(None, source))
    Path(source.path).write_bytes(renewed.replace(b"account-a", b"account-b"))
    with pytest.raises(ValueError, match="account changed"):
        asyncio.run(manager.renew(None, source, stale))


def test_runner_login_source_alias_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for scenario in (
        "logout",
        "retarget",
        "logout-during-exchange",
        "retarget-during-exchange",
    ):
        base = tmp_path / scenario
        base.mkdir()
        target, original, renewed = _managed_login_fixture(base, "codex")
        config = base / "config"
        config.mkdir()
        login = runner_login_spec("codex")
        assert login is not None
        alias = config / login.file
        try:
            os.symlink(target.path, alias)
        except OSError:
            pytest.skip("symlinks are unavailable on this platform")

        def change() -> None:
            alias.unlink()
            if scenario.startswith("retarget"):
                other_source, _o, _r = _managed_login_fixture(
                    base, "codex", "other-" + scenario
                )
                os.symlink(other_source.path, alias)

        def refresh(_ctx: Any, _provider: str, _raw: bytes) -> bytes:
            if not scenario.endswith("during-exchange"):
                raise AssertionError("detached source refreshed")
            change()
            return renewed

        source = file_runner_login_source(login, str(config))
        manager = runner_login_manager(
            state_dir=str(base / "state"), refresh=refresh
        )
        stale = asyncio.run(manager.current(None, source))
        if not scenario.endswith("during-exchange"):
            change()
        with pytest.raises(Exception):  # noqa: B017
            asyncio.run(manager.renew(None, source, stale))
        assert Path(target.path).read_bytes() == original


class _LineWriter:
    def __init__(self) -> None:
        self.data = bytearray()
        self.closed = False
        self.lock = threading.Lock()

    def write(self, data: bytes) -> int:
        with self.lock:
            self.data.extend(data)
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    def lines(self) -> list[dict[str, Any]]:
        with self.lock:
            return [
                json.loads(line)
                for line in bytes(self.data).decode("utf-8").splitlines()
                if line.strip()
            ]


def _wait_for(predicate: Any, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition was not met in time")


def test_managed_claude_bridge_control_and_refresh() -> None:
    class Lease:
        id = "lease-one"

        def __init__(self) -> None:
            self.renewed = 0

        def renew_claude(self, _ctx: Any) -> str:
            self.renewed += 1
            return "claude-access-1"

    writer = _LineWriter()
    lease = Lease()
    command = CommandSpec(
        provider="claude-code",
        argv=["claude", "-p", "--input-format", "stream-json", "--"],
        runner_login=lease,  # type: ignore[arg-type]
        runner_login_initialize=True,
        runner_login_prompt="original task prompt",
    )
    bridge = claude_login_bridge({"stdin": None, "writer": writer}, command)
    try:
        bridge.start()
        _wait_for(lambda: any(line.get("type") == "control_request" for line in writer.lines()))
        initialize = next(
            line for line in writer.lines() if line.get("type") == "control_request"
        )
        assert initialize["request"]["subtype"] == "initialize"
        assert not bridge.filter(json.dumps({
            "type": "control_response",
            "response": {
                "subtype": "success",
                "request_id": initialize["request_id"],
            },
        }))
        _wait_for(lambda: any(line.get("type") == "user" for line in writer.lines()))
        user = next(line for line in writer.lines() if line.get("type") == "user")
        assert user["message"]["content"] == "original task prompt"
        assert bridge.pending_turns == 1

        refresh_request = {
            "type": "control_request",
            "request_id": "refresh-one",
            "request": {"subtype": "oauth_token_refresh"},
        }
        assert not bridge.filter(json.dumps(refresh_request))
        response = next(
            line
            for line in writer.lines()
            if line.get("type") == "control_response"
            and line.get("response", {}).get("request_id") == "refresh-one"
        )
        assert response["response"]["subtype"] == "success"
        assert response["response"]["response"]["accessToken"] == "claude-access-1"
        assert lease.renewed == 1
        # result lines stay visible while control messages are never forwarded.
        assert bridge.filter(
            json.dumps({"type": "result", "is_error": False, "result": "bridge-ok"})
        )
        assert bridge.pending_turns == 0
        assert writer.closed
    finally:
        bridge.close()


def test_bind_runner_login_lease_rewrites_claude_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hhcortex.runtime import runner_login_lease

    source, _original, _renewed = _managed_login_fixture(tmp_path, "codex")
    manager = runner_login_manager(state_dir=str(tmp_path / "state"))
    lease = new_runner_login_lease(None, manager, source, False)
    try:
        command = CommandSpec(
            provider="codex",
            argv=["codex", "exec", "--json", "prompt"],
            environment=lease.environment(),
        )
        bound = bind_runner_login_lease(command)
        assert bound.runner_login is lease
        assert "AGENTFLOW_RUNNER_LOGIN_TOKEN" not in bound.environment
    finally:
        lease.close()
    # A claude lease rewrites argv for the stream-json initialize handshake.
    claude_source, _o, _r = _managed_login_fixture(tmp_path, "claude-code")
    claude_manager = runner_login_manager(state_dir=str(tmp_path / "state-claude"))
    claude_lease = new_runner_login_lease(None, claude_manager, claude_source, False)
    try:
        claude_command = CommandSpec(
            provider="claude-code",
            argv=[
                "claude",
                "--input-format",
                "text",
                "--model",
                "m",
                "--",
                "task prompt",
            ],
            environment=claude_lease.environment(),
        )
        bound = bind_runner_login_lease(claude_command)
        assert bound.argv == [
            "claude",
            "--model",
            "m",
            "--input-format",
            "stream-json",
            "--",
        ]
        assert bound.runner_login_prompt == "task prompt"
        assert bound.runner_login_initialize is True
        assert bound.runner_login is claude_lease
        assert runner_login_lease.value_after(bound.argv, "--input-format") == "stream-json"
    finally:
        claude_lease.close()


def test_managed_login_sandbox_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hhcortex.runtime import runner_login_manager as manager_module
    from hhcortex.runtime.conversation_runner_login import prepare_conversation_runner_login

    for provider in ("codex", "claude-code"):
        for mutation in ("whole-account", "refresh-only", "forged-identity"):
            base = tmp_path / f"{provider}-{mutation}"
            base.mkdir()
            source, original, _renewed = _managed_login_fixture(base, provider)
            login = runner_login_spec(provider)
            assert login is not None
            monkeypatch.setenv(login.config_env, str(Path(source.path).parent))
            monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "")

            def unexpected(_ctx: Any, _provider: str, _raw: bytes) -> bytes:
                raise AssertionError("sandbox caused upstream exchange")

            previous = manager_module.NATIVE_RUNNER_LOGINS
            manager_module.NATIVE_RUNNER_LOGINS = runner_login_manager(
                state_dir=str(base / "state"), refresh=unexpected
            )
            try:
                root = base / "root"
                cleanup, _env = prepare_conversation_runner_login(str(root), login, True)
                copy = root / "home" / login.dir / login.file
                doc = json.loads(original)
                if provider == "codex":
                    tokens = doc["tokens"]
                    tokens["refresh_token"] = "foreign-refresh"
                    if mutation != "refresh-only":
                        tokens["access_token"] = "foreign-access"
                        tokens["id_token"] = "forged-id"
                    if mutation == "whole-account":
                        tokens["account_id"] = "another-account"
                else:
                    tokens = doc["claudeAiOauth"]
                    tokens["refreshToken"] = "foreign-refresh"
                    if mutation != "refresh-only":
                        tokens["accessToken"] = "foreign-access"
                copy.write_text(json.dumps(doc), encoding="utf-8")
                if cleanup is not None:
                    cleanup()
                assert Path(source.path).read_bytes() == original
            finally:
                manager_module.NATIVE_RUNNER_LOGINS = previous


def test_antigravity_runner_login_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agy_identity_fixture: Any
) -> None:
    from hhcortex.runtime.agent_cli import AgentCLIHome, apply_agent_cli_credential
    from hhcortex.runtime.conversation_runner_login import (
        prepare_conversation_runner_login,
    )
    from hhcortex.runtime.conversation_runner_login import (
        runner_login_spec as login_spec,
    )
    from hhcortex.runtime.core import ProviderCredential

    source = _agy_file_login_fixture(tmp_path, monkeypatch, agy_identity_fixture)
    monkeypatch.setenv("SSH_CONNECTION", "test-remote-session")
    root = tmp_path / "root"
    login = login_spec("agy")
    assert login is not None
    settings = root / "home" / login.dir / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text('{"modelProvider":"gemini"}', encoding="utf-8")
    cleanup, env = prepare_conversation_runner_login(str(root), login, True)
    assert env is not None and env.get("SSH_CONNECTION")
    for key in (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "AGY_ADC_AUTH",
        "AGY_LLM_GATEWAY_API_KEY",
    ):
        assert key in env and env[key] == "", (key, env)
    assert settings.read_text(encoding="utf-8") == "{}"
    copy = root / "home" / login.dir / login.file
    assert copy.exists()
    refreshed = _agy_refreshed_login()
    copy.write_text(refreshed, encoding="utf-8")
    cleanup()
    stored = source.read_bytes()
    assert _same_json(stored, refreshed)
    assert not copy.exists()
    cleanup, _env = prepare_conversation_runner_login(str(root), login, True)
    assert _same_json(copy.read_bytes(), refreshed)
    cleanup()
    copy.write_text(AGY_ORIGINAL_LOGIN, encoding="utf-8")
    prepare_conversation_runner_login(str(root), login, False)
    assert not copy.exists()
    copy.write_text(AGY_ORIGINAL_LOGIN, encoding="utf-8")
    home = AgentCLIHome(str(root), "home")
    options = SimpleNamespace(
        kind="agy",
        agent_id="",
        model="gemini-test",
        extra={},
        read_only=False,
        image_input=False,
        effort="",
        prompt_file="",
        system_prompt_file="",
        approval_command="",
        subagent_blocked_tools=[],
    )
    env = apply_agent_cli_credential(
        "agy",
        ProviderCredential(api_key="personal-key"),
        options,
        home,
        str(root / "home"),
        ["agy", "-p", "test"],
    )[1]
    if isinstance(env, dict):
        assert env.get("GEMINI_API_KEY") == "personal-key" or env.get("AGY_ADC_AUTH") == ""
    assert not copy.exists()


def _write_fake_cli(directory: Path, name: str, script: str) -> Path:
    """Write a Python fake CLI plus an executable launcher (cross-platform)."""

    import os
    import stat
    import subprocess

    directory.mkdir(parents=True, exist_ok=True)
    script_path = directory / f"{name}.py"
    script_path.write_text(script, encoding="utf-8")
    if os.name == "nt":
        launcher = directory / f"{name}.cmd"
        launcher.write_text(
            f'@echo off\r\n"{subprocess.list2cmdline([__import__("sys").executable])}" '
            f'"{script_path}" %*\r\n',
            encoding="ascii",
        )
        return launcher
    launcher = directory / name
    launcher.write_text(
        f'#!/bin/sh\nexec {subprocess.list2cmdline([__import__("sys").executable, str(script_path)])} "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return launcher


async def test_antigravity_account_models_save_refreshed_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agy_identity_fixture: Any
) -> None:
    from hhcortex.runtime.conversation_login_models import discover_runner_login_models

    source = _agy_file_login_fixture(tmp_path, monkeypatch, agy_identity_fixture)
    refreshed = _agy_refreshed_login()
    script = f"""import os
import pathlib
import sys
assert sys.argv[1:] == ["models"], sys.argv
assert os.environ.get("SSH_CONNECTION")
assert not any(os.environ.get(key) for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH"))
target = pathlib.Path(os.environ["HOME"]) / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
assert target.is_file(), target
target.write_text({refreshed!r}, encoding="utf-8")
print("gemini-4-hydrogen-high\\tGemini 4 Hydrogen (High)")
print("gemini-4-hydrogen-high\\tDuplicate")
print("Fetching available models...", file=sys.stderr)
"""
    binary = _write_fake_cli(tmp_path / "bin", "agy", script)
    models = await discover_runner_login_models(None, "agy", str(binary))
    assert [model.id for model in models] == ["gemini-4-hydrogen-high"]

    from hhcortex.runtime.runner_login_antigravity import same_antigravity_login

    assert same_antigravity_login(source.read_bytes(), refreshed.encode("utf-8"))