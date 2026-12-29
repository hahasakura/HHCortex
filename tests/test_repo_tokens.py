"""API token repository tests."""

from __future__ import annotations

import datetime as dt

import pytest

from hhcortex import repo
from hhcortex.domain import models


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def test_api_token_seal_and_reveal_lifecycle():
    st = await repo.open_test()
    try:
        now = _now()
        plain = "afp_secret_value_for_mcp"
        sealed = await st.tokens.seal_api_token(7, "tok-1", plain)
        assert sealed != "" and sealed != plain

        await st.tokens.put_api_token(
            models.APIToken(
                id="tok-1",
                user_id=7,
                name="CLI",
                prefix="afp_secret_",
                token_hash="hash-1",
                sealed_token=sealed,
                created_at=now,
            )
        )

        assert await st.tokens.reveal_api_token("tok-1", 7, now) == plain
        with pytest.raises(repo.APITokenNotFoundError):
            await st.tokens.reveal_api_token("tok-1", 8, now)

        listed = await st.tokens.api_tokens(7)
        assert len(listed) == 1
        assert listed[0].retrievable
        assert listed[0].sealed_token != plain

        assert await st.tokens.revoke_api_token("tok-1", 7, now)
        with pytest.raises(repo.APITokenNotFoundError):
            await st.tokens.reveal_api_token("tok-1", 7, now)

        from sqlalchemy import text

        async with st.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT sealed_token, revoked_at FROM api_tokens WHERE id = 'tok-1'")
                )
            ).first()
        assert row is not None
        assert row._mapping["sealed_token"] == ""
        assert row._mapping["revoked_at"] is not None

        # The revoked token stays listed for the owner's audit.
        assert len(await st.tokens.api_tokens(7)) == 1
        assert await st.tokens.api_tokens(0) == []
    finally:
        await st.close()


async def test_api_token_fallback_secret_when_keyring_is_nil(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "session-fallback-test-secret")
    st = await repo.open_test()
    try:
        st.set_credential_keyring(None)
        now = _now()
        plain = "afp_session_fallback_token"
        sealed = await st.tokens.seal_api_token(11, "tok-s1", plain)
        assert sealed.startswith(repo.tokens.SESSION_SEAL_PREFIX)
        assert sealed != plain

        await st.tokens.put_api_token(
            models.APIToken(
                id="tok-s1",
                user_id=11,
                name="Fallback",
                prefix="afp_session",
                token_hash="hash-s1",
                sealed_token=sealed,
                created_at=now,
            )
        )
        assert await st.tokens.reveal_api_token("tok-s1", 11, now) == plain
    finally:
        await st.close()


async def test_api_token_without_any_secret_is_hash_only(monkeypatch):
    monkeypatch.delenv("AGENTFLOW_SESSION_SECRET", raising=False)
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    st = await repo.open_test()
    try:
        st.set_credential_keyring(None)
        assert await st.tokens.seal_api_token(3, "tok-2", "plain") == ""
        with pytest.raises(ValueError, match="api token seal requires"):
            await st.tokens.seal_api_token(0, "tok-2", "plain")
    finally:
        await st.close()


async def test_active_api_token_by_hash_refreshes_last_used_at_throttled():
    st = await repo.open_test()
    try:
        now = _now()
        await st.tokens.put_api_token(
            models.APIToken(
                id="tok-active",
                user_id=5,
                name="Active",
                token_hash="hash-active",
                created_at=now,
                expires_at=now + dt.timedelta(hours=1),
            )
        )
        token = await st.tokens.active_api_token_by_hash("hash-active", now)
        assert token is not None and token.id == "tok-active"
        assert token.last_used_at == now

        later = now + dt.timedelta(minutes=1)
        again = await st.tokens.active_api_token_by_hash("hash-active", later)
        assert again is not None
        assert again.last_used_at == now  # within five minutes: not rewritten

        after = now + dt.timedelta(minutes=6)
        third = await st.tokens.active_api_token_by_hash("hash-active", after)
        assert third is not None
        assert third.last_used_at == after

        assert await st.tokens.active_api_token_by_hash("", now) is None
        assert await st.tokens.active_api_token_by_hash("missing", now) is None

        expired = await st.tokens.active_api_token_by_hash(
            "hash-active", after + dt.timedelta(days=365)
        )
        assert expired is None
    finally:
        await st.close()


async def test_put_and_revoke_api_token_validation():
    st = await repo.open_test()
    try:
        with pytest.raises(ValueError, match="api token id, userId, and tokenHash"):
            await st.tokens.put_api_token(models.APIToken(id="", user_id=1, token_hash="h"))
        assert not await st.tokens.revoke_api_token("", 1, _now())
        assert not await st.tokens.revoke_api_token("tok", 0, _now())
        assert not await st.tokens.revoke_api_token("missing", 1, _now())
        assert await st.tokens.api_tokens(0) == []
    finally:
        await st.close()