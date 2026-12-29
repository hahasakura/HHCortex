"""Account CLI tests for provisioning, toggling and error messages."""

from __future__ import annotations

import asyncio
import io

import pytest

from hhcortex import repo
from hhcortex.cli import account


def run_cli(argv, tmp_path, stdin_text=None):
    """Run main() against a scratch SQLite file reused between invocations."""
    path = tmp_path / "account.sqlite3"

    async def opener() -> repo.MysqlStore:
        return await repo.open_test(path)

    stdin = io.StringIO(stdin_text) if stdin_text is not None else io.StringIO("")
    return account.main(argv, stdin=stdin, opener=opener)


async def test_set_disabled_refuses_missing_accounts_and_keeps_the_password():
    st = await repo.open_test()
    try:
        users = repo.UsersRepo(st.engine)
        with pytest.raises(account.AccountCliError) as missing:
            await account.set_disabled(users, "missing", True)
        assert "does not exist" in str(missing.value)

        await users.create_local_account("cli-user", "cli-password", False)
        msg = await account.set_disabled(users, "cli-user", True)
        assert msg == "Account cli-user is disabled; it can no longer sign in."

        disabled = await users.user_by_login_name("cli-user")
        assert disabled is not None and disabled.disabled()
        assert disabled.disabled_by == "hhcortex-account"
        assert await users.check_local_password(disabled.id, "cli-password")

        msg = await account.set_disabled(users, "cli-user", False)
        assert msg == "Account cli-user is enabled."
        enabled = await users.user_by_login_name("cli-user")
        assert enabled is not None and not enabled.disabled()
        assert enabled.disabled_by == ""
        assert await users.check_local_password(enabled.id, "cli-password")
    finally:
        await st.close()


def test_read_password_strips_one_newline_and_validates_bytes():
    assert account.read_password(io.StringIO("secret1\n")) == "secret1"
    assert account.read_password(io.StringIO("secret1\r\n")) == "secret1"
    assert account.read_password(io.StringIO("secret1\r")) == "secret1"
    assert account.read_password(io.StringIO("secret1")) == "secret1"
    assert account.read_password(io.StringIO("a" * 72)) == "a" * 72
    # Only 74 bytes are read; only a trailing \n then \r is stripped.
    assert account.read_password(io.BytesIO(b"secret1\nmore")) == "secret1\nmore"

    for raw in ("", "12345\n", "12345", "x" * 73 + "\n", "密" * 25):
        with pytest.raises(account.AccountCliError) as err:
            account.read_password(io.StringIO(raw))
        assert str(err.value) == "password must contain 6–72 bytes on stdin"


def test_login_validation_errors(capsys, tmp_path):
    for argv in (["-user", ""], ["-user", "bad login"], ["-user", "a" * 65], []):
        code = run_cli(argv, tmp_path)
        out, err = capsys.readouterr()
        assert code == 1
        assert out == ""
        assert err.strip() == "a login of 1–64 characters without spaces is required"


def test_flag_combinations_are_refused_before_opening_the_store(capsys):
    async def must_not_open():
        raise AssertionError("store opened")

    for argv in (
        ["-user", "bob", "-disable", "-enable"],
        ["-user", "bob", "-disable", "-admin"],
        ["-user", "bob", "-enable", "-admin"],
    ):
        code = account.main(argv, stdin=io.StringIO(""), opener=must_not_open)
        out, err = capsys.readouterr()
        assert code == 1
        assert out == ""
        assert err.strip() == "use either -disable or -enable, without -admin"


def test_cli_provisions_and_toggles_accounts(capsys, tmp_path):
    code = run_cli(["-user", "alice"], tmp_path, "alice-password\n")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert out.strip() == "Account alice is ready."

    code = run_cli(["-user", "ops", "-admin"], tmp_path, "ops-password\n")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert out.strip() == "Account ops is ready."

    # Re-running the same login updates its password instead of failing.
    code = run_cli(["-user", "alice"], tmp_path, "new-password\n")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert out.strip() == "Account alice is ready."

    code = run_cli(["-user", "missing", "-disable"], tmp_path)
    out, err = capsys.readouterr()
    assert code == 1
    assert err.strip() == "account missing does not exist"

    code = run_cli(["-user", "alice", "-disable"], tmp_path)
    out, err = capsys.readouterr()
    assert code == 0
    assert out.strip() == "Account alice is disabled; it can no longer sign in."

    async def inspect():
        st = await repo.open_test(tmp_path / "account.sqlite3")
        try:
            users = repo.UsersRepo(st.engine)
            alice = await users.user_by_login_name("alice")
            assert alice is not None and alice.disabled_by == "hhcortex-account"
            assert await users.check_local_password(alice.id, "new-password")
            assert not await users.check_local_password(alice.id, "alice-password")
            ops = await users.user_by_login_name("ops")
            assert ops is not None and ops.is_platform_admin()
            assert await users.check_local_password(ops.id, "ops-password")
        finally:
            await st.close()

    asyncio.run(inspect())

    code = run_cli(["-user", "alice", "-enable"], tmp_path)
    out, err = capsys.readouterr()
    assert code == 0
    assert out.strip() == "Account alice is enabled."


def test_missing_dsn_and_bad_stdin_are_reported(capsys, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_MYSQL_DSN", raising=False)
    code = account.main(["-user", "alice"], stdin=io.StringIO("alice-password\n"))
    out, err = capsys.readouterr()
    assert code == 1 and out == ""
    assert err.strip() == "AGENTFLOW_MYSQL_DSN 未配置：MySQL 是唯一数据源，缺少 DSN 时拒绝启动"

    code = account.main(["-user", "alice"], stdin=io.StringIO("short\n"))
    out, err = capsys.readouterr()
    assert code == 1 and out == ""
    assert err.strip() == "password must contain 6–72 bytes on stdin"