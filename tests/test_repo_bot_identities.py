"""The methods live on ``UsersRepo``, so this module exercises ``store.users``."""

from __future__ import annotations

import asyncio
import datetime as dt
import os

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.repo._db import time_ptr, utc_now


def _dsn() -> str:
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    return dsn


@pytest.fixture(params=["sqlite", "mysql"])
async def store(request: pytest.FixtureRequest) -> repo.MysqlStore:
    if request.param == "sqlite":
        st = await repo.open_test()
    else:
        st = await repo.open_store(_dsn())
    try:
        yield st
    finally:
        await st.close()


def _wecom_bot(external: str) -> models.NotificationBot:
    """Legacy WeCom configuration whose identity scope is the external bot id."""
    return models.NotificationBot(id=f"cfg-{external}", bot_id=external)


async def _insert_binding(
    store: repo.MysqlStore,
    binding_id: str,
    *,
    bot_id: str,
    sender_id: str,
    user_id: int,
    sender_name: str | None = None,
) -> None:
    now = utc_now()
    async with store.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO bot_user_bindings (id, bot_id, config_id, channel, "
                "guide_count, sender_id, sender_name, user_id, created_at, updated_at) "
                "VALUES (:id, :bot, '', '', 0, :sender, :name, :user, :now, :now)"
            ),
            {
                "id": binding_id,
                "bot": bot_id,
                "sender": sender_id,
                "name": sender_name,
                "user": user_id,
                "now": time_ptr(now),
            },
        )


async def _insert_challenge(
    store: repo.MysqlStore,
    challenge_id: str,
    *,
    status: str,
    expires_at: dt.datetime,
    binding_id: str = "",
) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO bot_binding_challenges (id, binding_id, config_id, channel, "
                "sender_mask, user_id, code_hash, status, attempts, expires_at, created_at) "
                "VALUES (:id, :binding, '', '', '', 0, '', :status, 0, :expires, :expires)"
            ),
            {
                "id": challenge_id,
                "binding": binding_id,
                "status": status,
                "expires": time_ptr(expires_at),
            },
        )


async def _drop_identity(store: repo.MysqlStore, binding_id: str) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(
            text("DELETE FROM bot_binding_challenges WHERE binding_id = :id"),
            {"id": binding_id},
        )
        await conn.execute(
            text("DELETE FROM bot_user_bindings WHERE id = :id"), {"id": binding_id}
        )


async def test_note_bot_sender_name_updates_legacy_binding(store: repo.MysqlStore) -> None:
    users = store.users
    bot, sender = f"bot-{repo.rand_text()}", "staff-1"
    binding_id = repo.bot_identity_id(bot, sender)
    try:
        await _insert_binding(
            store, binding_id, bot_id=bot, sender_id=sender, user_id=42
        )
        name = "张" * constants.BotSenderNameMaxRunes
        await users.note_bot_sender_name(bot, sender, name)
        binding = await users.bot_user_binding(bot, sender)
        assert binding is not None and binding.sender_name == name

        # An empty request name never clears the cached one.
        await users.note_bot_sender_name(bot, sender, "   ")
        again = await users.bot_user_binding(bot, sender)
        assert again is not None and again.sender_name == name
    finally:
        await _drop_identity(store, binding_id)


async def test_binding_requires_both_identities_and_rejects_replay(
    store: repo.MysqlStore,
) -> None:
    users = store.users
    bot_name = f"bot-{repo.rand_text()}"
    bot = _wecom_bot(bot_name)
    binding_id = repo.bot_identity_id(bot_name, "sender")
    now = dt.datetime(2026, 10, 8, 12, 0, 0)
    try:
        token = await users.new_bot_binding_challenge(bot, "sender", now, True)
        assert await users.bot_user_binding(bot_name, "sender") is None
        assert len(token) == 64

        code = await users.claim_bot_binding_challenge(token, 42, now)
        assert len(code) == 20
        again = await users.claim_bot_binding_challenge(
            token, 42, now + dt.timedelta(minutes=1)
        )
        assert again == code
        with pytest.raises(RuntimeError):
            await users.claim_bot_binding_challenge(token, 43, now)

        with pytest.raises(repo.BotBindingCodeError):
            await users.confirm_bot_user_binding(bot, "other-sender", code, now)
        with pytest.raises(repo.BotBindingCodeError):
            await users.confirm_bot_user_binding(_wecom_bot("other-bot"), "sender", code, now)

        async with store.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, code_hash FROM bot_binding_challenges "
                        "WHERE binding_id = :id"
                    ),
                    {"id": binding_id},
                )
            ).first()
        assert row is not None
        assert row._mapping["id"] != token
        assert row._mapping["code_hash"] not in ("", code)

        async def confirm() -> bool:
            try:
                await users.confirm_bot_user_binding(bot, "sender", code, now)
            except Exception:
                return False
            return True

        if store.is_mysql():
            results = await asyncio.gather(
                *(confirm() for _ in range(8)), return_exceptions=True
            )
            winners = sum(1 for item in results if item is True)
        else:
            # The test database has one SQLite connection; serialize in process instead
            # of opening overlapping write transactions.
            winners = sum([await confirm() for _ in range(8)])
        assert winners == 1

        binding = await users.bot_user_binding(bot_name, "sender")
        assert binding is not None and binding.user_id == 42

        with pytest.raises(repo.RecordNotFoundError):
            await users.revoke_bot_user_binding(binding.id, 43, now)
        await users.revoke_bot_user_binding(binding.id, 42, now)
        with pytest.raises(repo.BotBindingCodeError):
            await users.confirm_bot_user_binding(bot, "sender", code, now)
        with pytest.raises(repo.BotBindingChallengeError):
            await users.bot_binding_challenge_status(token, 42, now)
    finally:
        await _drop_identity(store, binding_id)


async def test_binding_expiry_attempt_limit_and_latest_link(
    store: repo.MysqlStore,
) -> None:
    users = store.users
    bot_name = f"bot-{repo.rand_text()}"
    bot = _wecom_bot(bot_name)
    binding_id = repo.bot_identity_id(bot_name, "sender")
    now = dt.datetime(2026, 10, 8, 12, 0, 0)
    try:
        old = await users.new_bot_binding_challenge(bot, "sender", now, True)
        token = await users.new_bot_binding_challenge(
            bot, "sender", now + dt.timedelta(minutes=1, seconds=1), True
        )
        # Issuing a link expires the previous one.
        with pytest.raises(repo.BotBindingChallengeError):
            await users.claim_bot_binding_challenge(old, 42, now)

        code = await users.claim_bot_binding_challenge(token, 42, now)
        for _ in range(5):
            reopened = await users.claim_bot_binding_challenge(token, 42, now)
            assert reopened == code
            with pytest.raises(repo.BotBindingCodeError):
                await users.confirm_bot_user_binding(bot, "sender", "wrong", now)
        with pytest.raises(repo.BotBindingCodeError):
            await users.confirm_bot_user_binding(bot, "sender", code, now)

        later = now + dt.timedelta(minutes=3)
        token = await users.new_bot_binding_challenge(bot, "sender", later, True)
        code = await users.claim_bot_binding_challenge(token, 42, later)
        with pytest.raises(repo.BotBindingCodeError):
            await users.confirm_bot_user_binding(
                bot, "sender", code, now + dt.timedelta(minutes=19)
            )
    finally:
        await _drop_identity(store, binding_id)


async def test_binding_challenge_cleanup_retention_and_isolation(
    store: repo.MysqlStore,
) -> None:
    users = store.users
    prefix = f"cleanup-{repo.rand_text()}"
    now = dt.datetime(2026, 10, 8, 12, 0, 0)
    try:
        for status in ("pending", "claimed", "confirmed", "expired"):
            await _insert_challenge(
                store,
                f"{prefix}-old-{status}",
                status=status,
                expires_at=now - dt.timedelta(hours=25),
            )
        for challenge_id, status, expires in (
            (f"{prefix}-active", "claimed", now + dt.timedelta(minutes=1)),
            (f"{prefix}-recent-expired", "expired", now - dt.timedelta(hours=23)),
            (f"{prefix}-recent-confirmed", "confirmed", now - dt.timedelta(minutes=1)),
        ):
            await _insert_challenge(
                store, challenge_id, status=status, expires_at=expires
            )
        binding = repo.bot_identity_id(f"{prefix}-bot", f"{prefix}-sender")
        await _insert_binding(
            store,
            binding,
            bot_id=f"{prefix}-bot",
            sender_id=f"{prefix}-sender",
            user_id=42,
        )

        # Older rows of other tests share the table; delete in bounded batches
        # until our four expired rows are gone.
        removed_total = 0
        for _ in range(20):
            removed = await users.delete_expired_bot_binding_challenges(now)
            removed_total += removed
            if removed == 0:
                break
        assert removed_total >= 4

        async with store.engine.connect() as conn:
            remaining = list(
                (
                    await conn.execute(
                        text(
                            "SELECT id FROM bot_binding_challenges WHERE id LIKE :prefix"
                        ),
                        {"prefix": f"{prefix}%"},
                    )
                ).scalars()
            )
        assert sorted(remaining) == sorted(
            [
                f"{prefix}-active",
                f"{prefix}-recent-confirmed",
                f"{prefix}-recent-expired",
            ]
        )
        stored = await users.bot_user_binding(f"{prefix}-bot", f"{prefix}-sender")
        assert stored is not None and stored.user_id == 42
        # A second run removes nothing.
        assert await users.delete_expired_bot_binding_challenges(now) == 0
        with pytest.raises(RuntimeError):
            await users.delete_expired_bot_binding_challenges(now, cancelled=True)
    finally:
        async with store.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM bot_binding_challenges WHERE id LIKE :prefix"),
                {"prefix": f"{prefix}%"},
            )
        await _drop_identity(store, binding)