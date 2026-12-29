"""User repository, platform admin and configuration edge-case tests."""

from __future__ import annotations

import asyncio
import datetime as dt

import pytest

from hhcortex import repo


async def test_store_user_memory():
    st = await repo.open_test()
    try:
        users = repo.UsersRepo(st.engine)
        u1 = repo.User(
            staff_id=1001,
            login_name="alice",
            chinese_name="爱丽丝",
            dept_id=10,
            dept_name="基础架构部",
        )
        await users.put_user(u1)

        got = await users.user_by_login_name("alice")
        assert got is not None
        assert got.id > 0
        assert got.chinese_name == "爱丽丝"
        assert got.staff_id == 1001
        assert isinstance(got.created_at, dt.datetime)

        got_by_id = await users.user(got.id)
        assert got_by_id is not None and got_by_id.login_name == "alice"
        assert (await users.user(0)) is None

        # Case-insensitive login lookup, as MySQL collation provides.
        got_upper = await users.user_by_login_name("ALICE")
        assert got_upper is not None and got_upper.staff_id == 1001

        first_created = got.created_at
        first_updated = got.updated_at
        await asyncio.sleep(0.01)
        update = got
        update.chinese_name = "爱丽丝新"
        await users.put_user(update)

        updated = await users.user(got.id)
        assert updated is not None and updated.chinese_name == "爱丽丝新"
        assert updated.created_at == first_created
        assert updated.updated_at is not None and first_updated is not None
        assert updated.updated_at >= first_updated

        await users.put_user(repo.User(staff_id=1002, login_name="bob", chinese_name="鲍勃"))
        all_users = await users.users()
        # The seeded demo owner stays, as in every test store.
        assert [u.login_name for u in all_users] == ["alice", "bob", "demo-owner"]
    finally:
        await st.close()


async def test_put_user_validation_and_explicit_id():
    st = await repo.open_test()
    try:
        users = repo.UsersRepo(st.engine)
        with pytest.raises(ValueError) as excinfo:
            await users.put_user(repo.User())
        assert str(excinfo.value) == "user loginName, staffId, or ID is required"

        explicit = repo.User(id=42, login_name="zhangsan", chinese_name="张三")
        await users.put_user(explicit)
        got = await users.user(42)
        assert got is not None and got.login_name == "zhangsan"

        # Updating by explicit id keeps the row and preserves created_at.
        created = got.created_at
        await users.put_user(repo.User(id=42, login_name="zhangsan", chinese_name="张三丰"))
        updated = await users.user(42)
        assert updated is not None and updated.chinese_name == "张三丰"
        assert updated.created_at == created
    finally:
        await st.close()


async def test_set_user_disabled_keeps_data_and_the_first_timestamp():
    st = await repo.open_test()
    try:
        users = repo.UsersRepo(st.engine)
        with pytest.raises(repo.UserNotFoundError) as excinfo:
            await users.set_user_disabled(99, True, "admin")
        assert "not found" in str(excinfo.value)

        created = await users.create_local_account("ada", "ada-password", False)
        assert created.id > 0

        disabled = await users.set_user_disabled(created.id, True, "root")
        assert disabled.disabled()
        assert disabled.disabled_by == "root"
        assert isinstance(disabled.disabled_at, dt.datetime)

        again = await users.set_user_disabled(created.id, True, "someone-else")
        assert again.disabled_by == "root"
        assert again.disabled_at == disabled.disabled_at
        assert await users.check_local_password(created.id, "ada-password")

        enabled = await users.set_user_disabled(created.id, False, "root")
        assert not enabled.disabled()
        assert enabled.disabled_by == ""
        assert await users.check_local_password(created.id, "ada-password")

        accounts = await users.list_platform_accounts()
        assert [a["loginName"] for a in accounts] == ["demo-owner", "ada"]
        account = accounts[1]
        assert account["loginName"] == "ada"
        assert account["disabled"] is False
        assert "disabledAt" not in account
        assert "disabledBy" not in account
        assert account["password"] is True
        assert account["admin"] is False

        # A second disable records the new administrator.
        red = await users.set_user_disabled(created.id, True, "root")
        assert red.disabled_at is not None and red.disabled_at > disabled.disabled_at  # type: ignore[operator]
        listed = next(a for a in await users.list_platform_accounts() if a["loginName"] == "ada")
        assert listed["disabled"] is True
        assert listed["disabledAt"] == red.disabled_at
        assert listed["disabledBy"] == "root"
    finally:
        await st.close()


async def test_local_password_accounts_and_errors():
    st = await repo.open_test()
    try:
        users = repo.UsersRepo(st.engine)
        assert await users.local_account_count() == 0
        assert await users.check_local_password(7, "whatever") is False

        with pytest.raises(repo.PasswordLengthError) as excinfo:
            await users.create_local_account("tiny", "12345", False)
        assert str(excinfo.value) == "password must contain 6–72 bytes"
        with pytest.raises(repo.PasswordLengthError):
            await users.create_local_account("long", "x" * 73, False)
        with pytest.raises(repo.PasswordLengthError):
            await users.create_local_account("multi", "密" * 25, False)  # 75 bytes

        first = await users.create_local_account("ada", "ada-password", False)
        assert first.login_name == "ada"
        assert first.chinese_name == "ada"
        assert first.platform_role == ""
        assert await users.local_account_count() == 1
        assert await users.check_local_password(first.id, "ada-password")
        assert not await users.check_local_password(first.id, "wrong-password")

        with pytest.raises(repo.LoginTakenError) as taken:
            await users.create_local_account("ADA", "other-password", False)
        assert str(taken.value) == "login already exists"

        admin = await users.create_local_account("ops", "ops-password", True)
        # CreateLocalAccount returns the user read before the role stamp is applied.
        assert admin.platform_role == ""
        stored = await users.user(admin.id)
        assert stored is not None and stored.is_platform_admin()

        with pytest.raises(repo.UserNotFoundError) as missing:
            await users.set_local_password(4242, "secret1")
        assert str(missing.value) == "user not found"
        with pytest.raises(repo.UserNotFoundError):
            await users.set_user_platform_role(4242, "admin")

        await users.set_local_password(first.id, "new-password")
        assert await users.check_local_password(first.id, "new-password")
        assert not await users.check_local_password(first.id, "ada-password")

        accounts = await users.list_platform_accounts()
        assert [a["loginName"] for a in accounts] == ["demo-owner", "ada", "ops"]
        assert accounts[2]["admin"] is True
        assert "chineseName" in accounts[0]
    finally:
        await st.close()


def test_builtin_platform_admin_allowlist():
    assert repo.BUILTIN_PLATFORM_ADMINS == []
    assert not repo.is_builtin_platform_admin("example-admin")
    assert not repo.is_builtin_platform_admin("alice")


def test_env_platform_admins_are_configurable(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_PLATFORM_ADMINS", "alicewang, boblee; example-admin ALICEWANG")
    assert repo.env_platform_admins() == ["alicewang", "boblee", "example-admin"]
    assert repo.is_allowlisted_platform_admin("alicewang")
    assert repo.is_allowlisted_platform_admin("BobLee")
    assert not repo.is_allowlisted_platform_admin("")
    assert not repo.is_allowlisted_platform_admin("carol")


async def test_store_is_platform_admin_uses_allowlist_and_role(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_PLATFORM_ADMINS", "example-admin")
    st = await repo.open_test()
    try:
        users = repo.UsersRepo(st.engine)
        assert await users.is_platform_admin("example-admin")
        assert not await users.is_platform_admin("alice")

        await users.put_user(repo.User(login_name="alice", chinese_name="爱丽丝"))
        assert not await users.is_platform_admin("alice")
        alice = await users.user_by_login_name("alice")
        assert alice is not None
        await users.set_user_platform_role(alice.id, repo.PLATFORM_ROLE_ADMIN)
        assert await users.is_platform_admin("alice")

        await users.put_user(repo.User(login_name="example-admin", chinese_name="Robert"))
        stored = await users.user_by_login_name("example-admin")
        assert stored is not None and stored.platform_role == repo.PLATFORM_ROLE_ADMIN

        # Login refresh without a role keeps the stored platform role.
        await users.put_user(repo.User(login_name="example-admin", chinese_name="Robert 2"))
        stored = await users.user_by_login_name("example-admin")
        assert stored is not None and stored.platform_role == repo.PLATFORM_ROLE_ADMIN

        # No placeholder admin rows are materialized.
        assert await users.user_by_login_name("nobody") is None
    finally:
        await st.close()


async def test_grant_revoke_and_list_platform_admins(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_PLATFORM_ADMINS", "alicewang, boblee, example-admin")
    st = await repo.open_test()
    try:
        users = repo.UsersRepo(st.engine)
        assert await users.is_platform_admin("alicewang")
        assert await users.user_by_login_name("alicewang") is None

        granted = await users.grant_platform_admin("carol")
        assert granted.login_name == "carol"
        assert granted.source == "granted"
        assert granted.revocable is True
        assert await users.is_platform_admin("carol")
        carol = await users.user_by_login_name("carol")
        assert carol is not None and carol.chinese_name == "carol"
        assert granted.user_id == carol.id

        listed = await users.list_platform_admins()
        assert [rec.login_name for rec in listed] == ["alicewang", "boblee", "carol", "example-admin"]
        by_login = {rec.login_name: rec for rec in listed}
        assert by_login["example-admin"].source == "env"
        assert by_login["example-admin"].revocable is False
        assert by_login["carol"].source == "granted"
        assert by_login["carol"].to_wire() == {
            "loginName": "carol",
            "chineseName": "carol",
            "userId": carol.id,
            "source": "granted",
            "revocable": True,
        }
        assert by_login["alicewang"].to_wire() == {
            "loginName": "alicewang",
            "source": "env",
            "revocable": False,
        }

        # Granting an allowlisted or already granted admin is idempotent.
        again = await users.grant_platform_admin("example-admin")
        assert again.source == "env" and not again.revocable
        with pytest.raises(ValueError) as empty:
            await users.grant_platform_admin("  ")
        assert str(empty.value) == "loginName is required"

        await users.revoke_platform_admin("carol")
        assert not await users.is_platform_admin("carol")
        with pytest.raises(ValueError) as protected:
            await users.revoke_platform_admin("example-admin")
        assert str(protected.value) == "内置或环境变量配置的平台管理员不能通过界面撤销，请改 AGENTFLOW_PLATFORM_ADMINS 或代码白名单"
        with pytest.raises(repo.UserNotFoundError):
            await users.revoke_platform_admin("ghost")
        with pytest.raises(ValueError) as empty_revoke:
            await users.revoke_platform_admin("")
        assert str(empty_revoke.value) == "loginName is required"
    finally:
        await st.close()


async def test_grant_platform_admin_promotes_existing_user(monkeypatch):
    monkeypatch.delenv("AGENTFLOW_PLATFORM_ADMINS", raising=False)
    st = await repo.open_test()
    try:
        users = repo.UsersRepo(st.engine)
        await users.put_user(repo.User(login_name="dave", chinese_name="戴夫"))
        dave = await users.user_by_login_name("dave")
        assert dave is not None
        rec = await users.grant_platform_admin("dave")
        assert rec.source == "granted" and rec.revocable
        assert rec.login_name == "dave"
        assert rec.chinese_name == "戴夫"
        assert rec.user_id == dave.id
        assert await users.is_platform_admin("DAVE")
    finally:
        await st.close()


async def test_dsn_normalization_and_errors(monkeypatch):
    url = repo.normalize_dsn("user:pa ss@tcp(db.example.com:3307)/agentflow?charset=utf8mb4")
    assert url == "mysql+asyncmy://user:pa%20ss@db.example.com:3307/agentflow"
    assert repo.normalize_dsn("u:p@ss@tcp(127.0.0.1:3306)/db") == "mysql+asyncmy://u:p%40ss@127.0.0.1:3306/db"
    assert repo.normalize_dsn("@tcp(localhost)/db") == "mysql+asyncmy://localhost:3306/db"
    assert repo.normalize_dsn("mysql://u:p@localhost/db") == "mysql+asyncmy://u:p@localhost/db"
    assert repo.normalize_dsn("mysql+pymysql://u:p@localhost/db") == "mysql+asyncmy://u:p@localhost/db"
    assert repo.normalize_dsn("mysql+asyncmy://u:p@localhost/db") == "mysql+asyncmy://u:p@localhost/db"
    with pytest.raises(repo.StoreConfigError) as bad:
        repo.normalize_dsn("postgres://localhost/db")
    assert str(bad.value) == "unsupported AGENTFLOW_MYSQL_DSN format"

    monkeypatch.delenv("AGENTFLOW_MYSQL_DSN", raising=False)
    with pytest.raises(repo.StoreConfigError) as missing:
        repo.resolve_dsn("")
    assert str(missing.value) == "AGENTFLOW_MYSQL_DSN 未配置：MySQL 是唯一数据源，缺少 DSN 时拒绝启动"

    monkeypatch.setenv("AGENTFLOW_MYSQL_DSN", " user:pass@tcp(localhost:3306)/db ")
    assert repo.resolve_dsn("") == "user:pass@tcp(localhost:3306)/db"
    assert repo.resolve_dsn("explicit") == "explicit"

    monkeypatch.delenv("AGENTFLOW_MYSQL_DSN", raising=False)
    with pytest.raises(repo.StoreConfigError):
        await repo.open_store("")


async def test_retry_deadlock_and_incremental_ddl_on_sqlite():
    class FakeMySQLError(Exception):
        def __init__(self, number: int) -> None:
            super().__init__(number)
            self.number = number

    attempts = 0

    async def flaky():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise FakeMySQLError(1213)
        return "ok"

    assert await repo.retry_deadlock(flaky, base_delay=0) == "ok"
    assert attempts == 3

    always = 0

    async def stuck():
        nonlocal always
        always += 1
        raise FakeMySQLError(1213)

    with pytest.raises(FakeMySQLError):
        await repo.retry_deadlock(stuck, base_delay=0)
    assert always == 6

    other = 0

    async def broken():
        nonlocal other
        other += 1
        raise FakeMySQLError(1062)

    with pytest.raises(FakeMySQLError):
        await repo.retry_deadlock(broken, base_delay=0)
    assert other == 1

    st = await repo.open_test()
    try:
        await repo.auto_migrate_incremental(st)  # no-op outside MySQL
        assert st.dialect() == "sqlite"
        assert any("information_schema" in sql for sql in [repo._COLUMN_EXISTS_SQL])
        assert not any("ADD COLUMN IF NOT EXISTS" in sql for sql in repo.INCREMENTAL_DDL)
    finally:
        await st.close()


async def test_open_test_file_persists_across_engines(tmp_path):
    path = tmp_path / "store.sqlite3"
    st = await repo.open_test(path)
    try:
        await repo.UsersRepo(st.engine).put_user(repo.User(login_name="persisted"))
    finally:
        await st.close()
    again = await repo.open_test(path)
    try:
        got = await repo.UsersRepo(again.engine).user_by_login_name("persisted")
        assert got is not None and got.login_name == "persisted"
    finally:
        await again.close()