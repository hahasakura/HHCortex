"""hhcortex-account: explicitly provision or toggle a local account.

It never runs on service startup.
The password is read from stdin so it does not enter argv.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable
from typing import TextIO

from .. import repo

MAX_LOGIN_LENGTH = 64
_STDIN_LIMIT = 74

StoreOpener = Callable[[], Awaitable[repo.MysqlStore]]


class AccountCliError(Exception):
    """Fatal command error printed to stderr with exit status 1."""


def _validate_login(login: str) -> None:
    if (
        not login
        or len(login.encode("utf-8")) > MAX_LOGIN_LENGTH
        or any(ch in login for ch in " \t\r\n")
    ):
        raise AccountCliError("a login of 1–64 characters without spaces is required")


def read_password(stdin: TextIO | None = None) -> str:
    """Read up to 74 bytes, strip one newline and optional CR, validate length."""
    stream = stdin if stdin is not None else sys.stdin
    raw = stream.read(_STDIN_LIMIT)
    if raw is None:
        raw = ""
    data = raw if isinstance(raw, bytes) else raw.encode("utf-8")
    data = data[:_STDIN_LIMIT]
    if data.endswith(b"\n"):
        data = data[:-1]
    if data.endswith(b"\r"):
        data = data[:-1]
    password = data.decode("utf-8", errors="replace")
    size = len(data)
    if size < repo.MIN_PASSWORD_LENGTH or size > repo.MAX_PASSWORD_LENGTH:
        raise AccountCliError(
            f"password must contain {repo.MIN_PASSWORD_LENGTH}–{repo.MAX_PASSWORD_LENGTH} bytes on stdin"
        )
    return password


async def set_disabled(users: repo.UsersRepo, login: str, disabled: bool) -> str:
    """停用 or 启用 an existing account; it never creates one."""
    user = await users.user_by_login_name(login)
    if user is None:
        raise AccountCliError(f"account {login} does not exist")
    updated = await users.set_user_disabled(user.id, disabled, "hhcortex-account")
    if updated.disabled():
        return f"Account {login} is disabled; it can no longer sign in."
    return f"Account {login} is enabled."


async def _open_store() -> repo.MysqlStore:
    try:
        store = await repo.open_store()
    except repo.StoreConfigError as err:
        raise AccountCliError(str(err)) from err
    try:
        await repo.auto_migrate_incremental(store)
    except Exception as err:
        await store.close()
        raise AccountCliError(f"auto migrate: {err}") from err
    return store


async def _run(args: argparse.Namespace, stdin: TextIO | None, opener: StoreOpener) -> str:
    login = args.user
    _validate_login(login)
    if args.disable or args.enable:
        if (args.disable and args.enable) or args.admin:
            raise AccountCliError("use either -disable or -enable, without -admin")
        store = await opener()
        try:
            users = repo.UsersRepo(store.engine)
            return await set_disabled(users, login, args.disable)
        finally:
            await store.close()
    password = read_password(stdin)
    store = await opener()
    try:
        users = repo.UsersRepo(store.engine)
        await users.put_user(repo.User(login_name=login, chinese_name=login))
        user = await users.user_by_login_name(login)
        if user is None:
            raise AccountCliError("could not read account")
        await users.set_local_password(user.id, password)
        if args.admin:
            await users.set_user_platform_role(user.id, repo.PLATFORM_ROLE_ADMIN)
        return f"Account {login} is ready."
    finally:
        await store.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hhcortex-account",
        description="Provision a local account or disable/enable an existing one.",
    )
    parser.add_argument("-user", "--user", dest="user", default="", help="account login")
    parser.add_argument(
        "-admin",
        "--admin",
        dest="admin",
        action="store_true",
        help="grant platform administration",
    )
    parser.add_argument(
        "-disable",
        "--disable",
        dest="disable",
        action="store_true",
        help="停用 the existing account: it can no longer sign in and its sessions end",
    )
    parser.add_argument(
        "-enable",
        "--enable",
        dest="enable",
        action="store_true",
        help="启用 a disabled account again",
    )
    return parser


def main(
    argv: list[str] | None = None,
    stdin: TextIO | None = None,
    opener: StoreOpener | None = None,
) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    store_opener: StoreOpener = opener or _open_store
    try:
        message = asyncio.run(_run(args, stdin, store_opener))
    except AccountCliError as err:
        print(str(err), file=sys.stderr)
        return 1
    except Exception as err:
        print(str(err), file=sys.stderr)
        return 1
    print(message)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())