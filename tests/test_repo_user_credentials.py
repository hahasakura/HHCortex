"""Provider credential and user-config repository tests."""

from __future__ import annotations

import datetime as dt
import json

import pytest

from hhcortex import repo
from hhcortex.domain import models
from hhcortex.domain import user as user_rules
from hhcortex.repo import users as users_mod


async def test_assistant_defaults_follow_credential_changes():
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(users_mod.User(login_name="assistant-defaults-owner"))
        user = await users.user_by_login_name("assistant-defaults-owner")
        assert user is not None

        async def update(change: users_mod.UserCredentialUpdate):
            await users.update_user_credentials(user.id, change)
            saved = await users.user(user.id)
            assert saved is not None
            return saved.assistant_defaults

        got = await update(users_mod.UserCredentialUpdate(codex_api_key="fixture-key"))
        assert got.executor == "codex"

        got = await update(users_mod.UserCredentialUpdate(code_buddy_api_key="fixture-key"))
        assert got.executor == "codex"

        chosen = models.AssistantDefaults(
            executor="codebuddy", model="deepseek-v4.1-flash", effort="high", approval="assisted"
        )
        got = await update(users_mod.UserCredentialUpdate(assistant_defaults=chosen))
        assert got.executor == "codebuddy"
        assert got.model == "deepseek-v4.1-flash"
        assert got.effort == "high"
        assert got.approval == "assisted"

        got = await update(users_mod.UserCredentialUpdate(code_buddy_api_key_clear=True))
        assert got.executor == "codex"
        assert got.model == ""
        assert got.effort == ""
        assert got.approval == "assisted"

        with pytest.raises(users_mod.AssistantDefaultExecutorUnavailableError):
            await users.update_user_credentials(
                user.id, users_mod.UserCredentialUpdate(assistant_defaults=chosen)
            )
        with pytest.raises(repo.UserNotFoundError):
            await users.update_user_credentials(
                9999, users_mod.UserCredentialUpdate(codex_api_key="x")
            )
    finally:
        await st.close()


async def test_agent_cli_credentials_round_trip():
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(users_mod.User(login_name="agent-cli-owner"))
        user = await users.user_by_login_name("agent-cli-owner")
        assert user is not None

        base = "https://gateway.example/v1"
        catalog = [models.CLIModel(id="model-a", name="Model A")]
        with pytest.raises(ValueError, match="不支持的 CLI：shell"):
            await users.update_user_credentials(
                user.id,
                users_mod.UserCredentialUpdate(
                    agent_cli_credentials={
                        "opencode": users_mod.AgentCLICredentialUpdate(
                            api_key="oc-secret", base_url=base, protocol="chat", models=catalog
                        ),
                        "shell": users_mod.AgentCLICredentialUpdate(api_key="nope"),
                    }
                ),
            )

        await users.update_user_credentials(
            user.id,
            users_mod.UserCredentialUpdate(
                agent_cli_credentials={
                    "opencode": users_mod.AgentCLICredentialUpdate(
                        api_key="oc-secret", base_url=base, protocol="chat", models=catalog
                    )
                }
            ),
        )
        await users.put_user(
            users_mod.User(id=user.id, login_name="agent-cli-owner", chinese_name="刷新")
        )
        got = await users.user(user.id)
        assert got is not None
        cred = got.agent_cli_credentials["opencode"]
        assert cred.api_key == "oc-secret"
        assert cred.base_url == base
        assert cred.protocol == "chat"
        assert len(cred.models) == 1
        assert cred.models[0].id == "model-a"
        assert got.codex_api_key == ""

        public = user_rules.public_user(got)
        raw = json.dumps(public.to_wire(), ensure_ascii=False)
        assert "oc-secret" not in raw
        assert public.agent_cli_credentials["opencode"].api_key_configured is True

        cleared = await users.update_user_credentials(
            user.id,
            users_mod.UserCredentialUpdate(
                agent_cli_credentials={
                    "opencode": users_mod.AgentCLICredentialUpdate(
                        api_key_clear=True,
                        base_url="",
                        protocol="",
                        models=[],
                    )
                }
            ),
        )
        assert cleared.agent_cli_credentials == {}

        with pytest.raises(ValueError, match="opencode 不支持协议 turbo"):
            await users.update_user_credentials(
                user.id,
                users_mod.UserCredentialUpdate(
                    agent_cli_credentials={
                        "opencode": users_mod.AgentCLICredentialUpdate(protocol="turbo")
                    }
                ),
            )
    finally:
        await st.close()


async def test_provider_user_credentials_survive_refresh():
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(users_mod.User(login_name="provider-owner"))
        user = await users.user_by_login_name("provider-owner")
        assert user is not None

        codex_url = "https://codex.example/v1"
        claude_url = "https://claude.example"
        codex_models = [
            models.CLIModel(
                id="gpt-5.5", name="gpt-5.5", reasoning_efforts=[" low ", "xhigh", "low"]
            )
        ]
        claude_models = [models.CLIModel(id="claude-sonnet", name="Sonnet", reasoning_efforts=[])]
        await users.update_user_credentials(
            user.id,
            users_mod.UserCredentialUpdate(
                codex_api_key="codex-secret",
                codex_base_url=codex_url,
                codex_models=codex_models,
                claude_code_api_key="claude-secret",
                claude_code_base_url=claude_url,
                claude_code_models=claude_models,
            ),
        )

        # A login refresh and a partial credential save preserve every provider.
        await users.put_user(
            users_mod.User(id=user.id, login_name="provider-owner", chinese_name="更新姓名")
        )
        got = await users.user(user.id)
        assert got is not None
        assert got.codex_api_key == "codex-secret"
        assert got.claude_code_api_key == "claude-secret"
        assert got.codex_base_url == codex_url
        assert got.claude_code_base_url == claude_url
        assert len(got.codex_models) == 1
        assert got.codex_models[0].id == "gpt-5.5"
        assert got.codex_models[0].name == ""
        assert got.codex_models[0].reasoning_efforts == ["low", "xhigh"]
        assert len(got.claude_code_models) == 1
        assert got.claude_code_models[0].name == "Sonnet"
        assert got.claude_code_models[0].reasoning_efforts == []

        async with st.engine.connect() as conn:
            from sqlalchemy import text

            rows = (
                await conn.execute(
                    text("SELECT COUNT(*) FROM user_configs WHERE user_id = :uid"),
                    {"uid": user.id},
                )
            ).scalar()
        assert rows == 1

        public = user_rules.public_user(got)
        raw = json.dumps(public.to_wire(), ensure_ascii=False)
        assert "secret" not in raw
        assert public.codex_api_key_configured is True
        assert public.claude_code_api_key_configured is True
        assert public.claude_code_auth_mode == "api-key"

        await users.update_user_credentials(
            user.id,
            users_mod.UserCredentialUpdate(
                codex_api_key_clear=True,
                claude_code_api_key_clear=True,
                codex_base_url="",
                claude_code_base_url="",
                codex_models=[],
                claude_code_models=[],
            ),
        )
        cleared = await users.user(user.id)
        assert cleared is not None
        assert cleared.codex_api_key == ""
        assert cleared.claude_code_api_key == ""
        assert cleared.codex_base_url == ""
        assert cleared.claude_code_base_url == ""
        assert cleared.codex_models == []
        assert cleared.claude_code_models == []
    finally:
        await st.close()


async def test_cursor_family_efforts_round_trip():
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(users_mod.User(login_name="cursor-owner"))
        user = await users.user_by_login_name("cursor-owner")
        assert user is not None
        catalog = [
            models.CLIModel(
                id="widget",
                name="Widget",
                efforts={"low": "widget-low", "medium": "widget", "xhigh": "widget-extra-high"},
                default_effort="medium",
            ),
            models.CLIModel(id="solo", efforts={"ultra": "solo-ultra"}, default_effort="high"),
            models.CLIModel(id="plain-model"),
        ]
        await users.update_user_credentials(
            user.id,
            users_mod.UserCredentialUpdate(
                agent_cli_credentials={
                    "cursor": users_mod.AgentCLICredentialUpdate(
                        api_key="crsr_secret", models=catalog
                    )
                }
            ),
        )
        got = await users.user(user.id)
        assert got is not None
        saved = got.agent_cli_credentials["cursor"].models
        assert len(saved) == 3
        assert saved[0].efforts["xhigh"] == "widget-extra-high"
        assert saved[0].default_effort == "medium"
        assert saved[1].default_effort == ""
        assert saved[2].efforts in (None, {})

        # The catalog came from this key's plan; saving the same key keeps it.
        await users.update_user_credentials(
            user.id,
            users_mod.UserCredentialUpdate(
                agent_cli_credentials={
                    "cursor": users_mod.AgentCLICredentialUpdate(api_key="crsr_secret")
                }
            ),
        )
        got = await users.user(user.id)
        assert len(got.agent_cli_credentials["cursor"].models) == 3

        # A new key drops it.
        await users.update_user_credentials(
            user.id,
            users_mod.UserCredentialUpdate(
                agent_cli_credentials={
                    "cursor": users_mod.AgentCLICredentialUpdate(api_key="crsr_other")
                }
            ),
        )
        got = await users.user(user.id)
        assert got.agent_cli_credentials["cursor"].models == []

        for bad in (
            models.CLIModel(id="widget", efforts={"turbo": "widget-turbo"}),
            models.CLIModel(id="widget", efforts={"low": "widget low"}),
            models.CLIModel(id="widget", reasoning_efforts=["turbo"]),
        ):
            with pytest.raises(Exception):  # noqa: B017 - domain validation copy varies
                await users.update_user_credentials(
                    user.id,
                    users_mod.UserCredentialUpdate(
                        agent_cli_credentials={
                            "cursor": users_mod.AgentCLICredentialUpdate(models=[bad])
                        }
                    ),
                )
    finally:
        await st.close()


async def test_codebuddy_enterprise_endpoint_rules():
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(users_mod.User(login_name="codebuddy-owner"))
        user = await users.user_by_login_name("codebuddy-owner")
        assert user is not None

        with pytest.raises(user_rules.DomainError):
            await users.update_user_credentials(
                user.id,
                users_mod.UserCredentialUpdate(
                    code_buddy_internet_environment="cloudhosted",
                    code_buddy_api_key="cb-key",
                ),
            )

        await users.update_user_credentials(
            user.id,
            users_mod.UserCredentialUpdate(
                code_buddy_internet_environment="cloudhosted",
                code_buddy_api_key="cb-key",
                code_buddy_base_url="https://codebuddy.example/v1",
            ),
        )
        got = await users.user(user.id)
        assert got is not None
        assert got.code_buddy_internet_environment == "cloudhosted"
        assert got.code_buddy_base_url == "https://codebuddy.example/v1"

        # Switching endpoint type drops the URL that belonged to the old one.
        await users.update_user_credentials(
            user.id,
            users_mod.UserCredentialUpdate(code_buddy_internet_environment="public"),
        )
        got = await users.user(user.id)
        assert got.code_buddy_internet_environment == "public"
        assert got.code_buddy_base_url == ""

        await users.update_user_credentials(
            user.id,
            users_mod.UserCredentialUpdate(
                code_buddy_api_key_clear=True,
                code_buddy_internet_environment="cloudhosted",
            ),
        )
        got = await users.user(user.id)
        assert got.code_buddy_api_key == ""
        assert got.code_buddy_base_url == ""
        assert got.code_buddy_internet_environment == ""
    finally:
        await st.close()


async def test_put_user_writes_config_for_new_user_and_lookup_by_staff_id():
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(
            users_mod.User(
                id=42,
                login_name="zhangsan",
                chinese_name="张三",
                git_token="git-user",
                code_buddy_api_key="ck-user",
            )
        )
        got = await users.user(42)
        assert got is not None
        assert got.git_token == "git-user"
        assert got.code_buddy_api_key == "ck-user"
        assert got.codex_api_key == ""

        await users.put_user(users_mod.User(staff_id=777, login_name="staffy"))
        found = await users.user_by_staff_id(777)
        assert found is not None and found.login_name == "staffy"

        # A login refresh never clears credentials stored in user_configs.
        await users.put_user(users_mod.User(id=42, login_name="zhangsan", chinese_name="张三丰"))
        again = await users.user(42)
        assert again is not None
        assert again.git_token == "git-user"
        assert again.code_buddy_api_key == "ck-user"
    finally:
        await st.close()


async def test_save_gongfeng_oauth_and_managed_credential(monkeypatch):
    st = await repo.open_test()
    try:
        users = st.users
        await users.put_user(users_mod.User(login_name="oauth-owner"))
        user = await users.user_by_login_name("oauth-owner")
        assert user is not None
        expires = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
        saved = await users.save_gongfeng_oauth(user.id, " access ", " refresh ", expires)
        assert saved.git_token == "access"
        assert saved.gongfeng_refresh_token == "refresh"
        assert saved.gongfeng_token_expires_at is not None
        assert saved.gongfeng_token_expires_at.tzinfo is None

        # A plain pasted token is a personal credential, not a managed one.
        assert users_mod.managed_git_http_credential(saved) is None
        assert saved.git_http_credentials_configured is False

        monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "git.internal.example")
        got = await users.user(user.id)
        assert got is not None
        assert got.git_http_credentials_configured is True
        secret = users_mod.managed_git_http_credential(got)
        assert secret is not None
        assert secret.token == "access"
        assert secret.host == "git.internal.example"
        assert secret.managed is True
        assert secret.expires_at is not None

        with pytest.raises(repo.UserNotFoundError):
            await users.save_gongfeng_oauth(9999, "a", "b", expires)
    finally:
        await st.close()