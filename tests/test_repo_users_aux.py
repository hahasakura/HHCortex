"""Auth integration and CodeBuddy sponsor repository tests."""

from __future__ import annotations

import pytest

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.repo import users as users_mod
from hhcortex.repo.users_aux import (
    CODEBUDDY_SPONSOR_LOGIN_ENV,
    SPONSORED_CODEBUDDY_MODEL,
    PlatformCodeBuddyKeyUpdate,
    SharedCodeBuddyKey,
    SharedCodeBuddyKeyRequiredError,
    SharedCodeBuddyModelsRequiredError,
    decode_shared_models,
)


def test_shared_code_buddy_key_model_selection() -> None:
    key = SharedCodeBuddyKey(models=["first", "second"])
    assert key.model("") == ("first", True)
    assert key.model("  second ") == ("second", True)
    assert key.model("third") == ("", False)
    assert SharedCodeBuddyKey().model("first") == ("", False)


def test_decode_shared_models_handles_invalid_values() -> None:
    assert decode_shared_models(None) is None
    assert decode_shared_models("not json") is None
    assert decode_shared_models('{"a":1}') is None
    assert decode_shared_models("[1]") is None
    assert decode_shared_models('["a", null]') == ["a", ""]
    assert decode_shared_models(b'["x"]') == ["x"]


async def test_github_client_id_round_trip() -> None:
    st = await repo.open_test()
    try:
        users = st.users
        assert await users.github_client_id("fallback") == "fallback"
        await users.set_github_client_id("first")
        assert await users.github_client_id("fallback") == "first"
        await users.set_github_client_id("second")
        assert await users.github_client_id("fallback") == "second"
        await users.set_github_client_id("")
        assert await users.github_client_id("fallback") == ""
    finally:
        await st.close()


async def test_platform_shared_code_buddy_key_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CODEBUDDY_SPONSOR_LOGIN_ENV, raising=False)
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(users_mod.User(login_name="shared-key-admin"))
        admin = await users.user_by_login_name("shared-key-admin")
        assert admin is not None

        key, ok = await users.shared_code_buddy_key()
        assert not ok and key.api_key == ""
        assert await users.shared_code_buddy_models() is None
        status = await users.platform_code_buddy_key_status()
        assert not status.configured
        assert status.models == []
        assert status.to_wire() == {
            "configured": False,
            "internetEnvironment": "",
            "models": [],
        }

        with pytest.raises(SharedCodeBuddyModelsRequiredError):
            await users.set_platform_code_buddy_key(
                PlatformCodeBuddyKeyUpdate(api_key="key", models=[]), admin.id
            )
        with pytest.raises(SharedCodeBuddyKeyRequiredError):
            await users.set_platform_code_buddy_key(
                PlatformCodeBuddyKeyUpdate(models=["model-a"]), admin.id
            )

        await users.set_platform_code_buddy_key(
            PlatformCodeBuddyKeyUpdate(
                api_key="  key-1  ",
                internet_environment="internal",
                models=["model-a", "model-b"],
            ),
            admin.id,
        )
        key, ok = await users.shared_code_buddy_key()
        assert ok
        assert key.api_key == "key-1"
        assert key.internet_environment == "internal"
        assert key.models == ["model-a", "model-b"]
        assert key.sponsor_id == 0
        assert await users.shared_code_buddy_models() == ["model-a", "model-b"]

        status = await users.platform_code_buddy_key_status()
        assert status.configured
        assert status.internet_environment == "internal"
        assert status.models == ["model-a", "model-b"]
        assert status.updated_by == "shared-key-admin"
        assert status.updated_at is not None
        wire = status.to_wire()
        assert wire["configured"] is True
        assert "apiKey" not in wire
        assert wire["updatedBy"] == "shared-key-admin"
        assert "updatedAt" in wire

        # An empty API key keeps the stored key while replacing the settings.
        await users.set_platform_code_buddy_key(
            PlatformCodeBuddyKeyUpdate(
                internet_environment="", models=["model-c"]
            ),
            admin.id,
        )
        key, ok = await users.shared_code_buddy_key()
        assert ok
        assert key.api_key == "key-1"
        assert key.internet_environment == ""
        assert key.models == ["model-c"]

        await users.clear_platform_code_buddy_key()
        key, ok = await users.shared_code_buddy_key()
        assert not ok
        status = await users.platform_code_buddy_key_status()
        assert not status.configured
    finally:
        await st.close()


async def test_legacy_code_buddy_sponsor_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CODEBUDDY_SPONSOR_LOGIN_ENV, raising=False)
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(
            users_mod.User(
                login_name="legacy-sponsor",
                code_buddy_api_key="sponsor-key",
            )
        )
        sponsor = await users.user_by_login_name("legacy-sponsor")
        assert sponsor is not None

        monkeypatch.setenv(CODEBUDDY_SPONSOR_LOGIN_ENV, "legacy-sponsor")
        key, ok = await users.shared_code_buddy_key()
        assert ok
        assert key.api_key == "sponsor-key"
        assert key.models == [SPONSORED_CODEBUDDY_MODEL]
        assert key.sponsor_id == sponsor.id
        assert await users.shared_code_buddy_models() == [SPONSORED_CODEBUDDY_MODEL]
        status = await users.platform_code_buddy_key_status()
        assert not status.configured
        assert status.legacy_sponsor == "legacy-sponsor"
        assert status.legacy_sponsor_model == SPONSORED_CODEBUDDY_MODEL
        assert status.to_wire()["legacySponsor"] == "legacy-sponsor"
        assert status.to_wire()["legacySponsorModel"] == SPONSORED_CODEBUDDY_MODEL

        # The platform-managed shared key wins over the legacy sponsor.
        await users.set_platform_code_buddy_key(
            PlatformCodeBuddyKeyUpdate(api_key="managed-key", models=["model-a"]),
            sponsor.id,
        )
        key, ok = await users.shared_code_buddy_key()
        assert ok
        assert key.api_key == "managed-key"
        assert key.sponsor_id == 0
        status = await users.platform_code_buddy_key_status()
        assert status.configured
        assert status.legacy_sponsor == "legacy-sponsor"
        await users.clear_platform_code_buddy_key()

        # A sponsor whose key targets an enterprise endpoint is never lent.
        await users.put_user(
            users_mod.User(
                login_name="enterprise-sponsor",
                code_buddy_api_key="sponsor-key",
                code_buddy_internet_environment=constants.CodeBuddyCloudHosted,
            )
        )
        monkeypatch.setenv(CODEBUDDY_SPONSOR_LOGIN_ENV, "enterprise-sponsor")
        key, ok = await users.shared_code_buddy_key()
        assert not ok
        status = await users.platform_code_buddy_key_status()
        assert status.legacy_sponsor == ""

        # An unknown login or a sponsor without a key is ignored too.
        monkeypatch.setenv(CODEBUDDY_SPONSOR_LOGIN_ENV, "missing-login")
        assert not (await users.shared_code_buddy_key())[1]
        await users.put_user(users_mod.User(login_name="keyless-sponsor"))
        monkeypatch.setenv(CODEBUDDY_SPONSOR_LOGIN_ENV, "keyless-sponsor")
        assert not (await users.shared_code_buddy_key())[1]
    finally:
        await st.close()


async def test_platform_settings_round_trip() -> None:
    from sqlalchemy import text

    st = await repo.open_test()
    try:
        assert await st.platform_settings.platform_settings() == models.PlatformSettings()
        await st.platform_settings.put_platform_settings(
            models.PlatformSettings(
                public_url="  https://hhcortex.example.com  ",
                updated_by=" platform-admin ",
            )
        )
        saved = await st.platform_settings.platform_settings()
        assert saved.public_url == "https://hhcortex.example.com"
        assert saved.updated_by == "platform-admin"
        assert saved.updated_at is not None and saved.updated_at.year > 1

        await st.platform_settings.put_platform_settings(
            models.PlatformSettings(
                public_url="https://other.example.com", updated_by="someone-else"
            )
        )
        again = await st.platform_settings.platform_settings()
        assert again.public_url == "https://other.example.com"
        assert again.updated_by == "someone-else"
        async with st.engine.connect() as conn:
            count = (
                await conn.execute(text("SELECT COUNT(*) FROM platform_settings"))
            ).scalar()
        assert count == 1

        await st.platform_settings.put_platform_settings(models.PlatformSettings())
        cleared = await st.platform_settings.platform_settings()
        assert cleared.public_url == ""
        assert cleared.updated_by == ""
    finally:
        await st.close()
