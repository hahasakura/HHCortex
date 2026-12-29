"""Bot credential repository contract tests."""

from __future__ import annotations

import base64
import os

import pytest
from sqlalchemy import text

from hhcortex import credcrypt, repo


def _dsn() -> str:
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    return dsn


def _keyring(spec: str) -> credcrypt.Keyring:
    """Build a keyring with one repeated byte per key id."""
    parts = []
    for kid in spec.split(","):
        parts.append(kid + ":" + base64.b64encode(kid[0].encode() * 32).decode())
    return credcrypt.parse(",".join(parts))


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


async def _put_bot(st: repo.MysqlStore, bot_id: str, channel: str) -> None:
    async with st.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO notification_bots (id, project_id, payload, channel) "
                "VALUES (:id, :project, '{}', :channel)"
            ),
            {"id": bot_id, "project": "platform", "channel": channel},
        )


async def _cleanup(st: repo.MysqlStore, ids: list[str]) -> None:
    async with st.engine.begin() as conn:
        for bot_id in ids:
            await conn.execute(
                text("DELETE FROM user_bot_credentials WHERE bot_id = :id"),
                {"id": bot_id},
            )
            await conn.execute(
                text("DELETE FROM notification_bots WHERE id = :id"), {"id": bot_id}
            )


async def test_bot_credential_sealed_legacy_readable_and_reencrypt(
    store: repo.MysqlStore,
) -> None:
    users = store.users
    store.set_credential_keyring(_keyring("a1"))
    ids = ["bot-cfg", "bot-other", "bot-legacy"]
    await _put_bot(store, "bot-cfg", "feishu")
    await _put_bot(store, "bot-other", "feishu")
    await _put_bot(store, "bot-legacy", "wecom")
    try:
        async with store.engine.begin() as conn:
            await users.put_bot_credential(conn, "bot-cfg", "feishu", "app-secret")
        async with store.engine.connect() as conn:
            stored = (
                await conn.execute(
                    text(
                        "SELECT ciphertext FROM user_bot_credentials "
                        "WHERE bot_id = 'bot-cfg'"
                    )
                )
            ).scalar()
        assert isinstance(stored, str)
        assert stored.startswith("lf1:a1:") and "app-secret" not in stored
        assert await users.bot_credential("bot-cfg") == "app-secret"

        # A ciphertext copied to another configuration does not open.
        async with store.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO user_bot_credentials (bot_id, ciphertext) "
                    "VALUES ('bot-other', :secret)"
                ),
                {"secret": stored},
            )
        with pytest.raises(credcrypt.CredentialDecryptFailed):
            await users.bot_credential("bot-other")
        async with store.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM user_bot_credentials WHERE bot_id = 'bot-other'")
            )

        # Legacy plaintext stays readable and is reported for migration.
        async with store.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO user_bot_credentials (bot_id, ciphertext) "
                    "VALUES ('bot-legacy', 'plain-secret')"
                )
            )
        assert await users.bot_credential("bot-legacy") == "plain-secret"
        formats = await users.bot_credential_formats(["bot-cfg", "bot-legacy"])
        assert formats == {
            "bot-cfg": repo.FORMAT_ENCRYPTED,
            "bot-legacy": repo.FORMAT_PLAINTEXT,
        }

        # Rotation: the new key first, the old key still readable.
        store.set_credential_keyring(_keyring("b2,a1"))
        report = await users.reencrypt_bot_credentials()
        assert report.rewrapped == 2
        assert report.plaintext == 0
        assert report.by_kid == {"b2": 2}

        again = await users.reencrypt_bot_credentials()
        assert again.rewrapped == 0 and again.skipped == 2

        assert await users.bot_credential("bot-cfg") == "app-secret"
        assert await users.bot_credential("bot-legacy") == "plain-secret"

        status = await users.bot_credential_status()
        assert status.total == 2 and status.plaintext == 0
        assert status.current_kid == "b2"
        assert "app-secret" not in str(status)
        assert "kid_b2=2" in str(status)
    finally:
        await _cleanup(store, ids)


async def test_bot_route_is_bound_to_one_interaction(
    store: repo.MysqlStore,
) -> None:
    users = store.users
    store.set_credential_keyring(_keyring("a1"))
    sealed = await users.seal_bot_route("cfg", "interaction-1", "https://hook.example")
    assert credcrypt.is_sealed(sealed)
    assert await users.open_bot_route("cfg", "interaction-1", sealed) == (
        "https://hook.example"
    )
    with pytest.raises(credcrypt.CredentialDecryptFailed):
        await users.open_bot_route("cfg", "interaction-2", sealed)

    # Routing data without authority is not sealed and passes through.
    assert await users.open_bot_route("cfg", "interaction-1", "om_message") == (
        "om_message"
    )

    store.set_credential_keyring(None)
    with pytest.raises(credcrypt.CredentialKeyMissing):
        await users.seal_bot_route("cfg", "interaction-1", "https://hook.example")
    with pytest.raises(credcrypt.CredentialKeyMissing):
        await users.reencrypt_bot_credentials()