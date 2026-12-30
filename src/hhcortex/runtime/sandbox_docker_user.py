"""Docker mapped user accounts for macOS hosts."""

from __future__ import annotations

import asyncio
import os
from typing import Any

from .managed_files import write_managed_file

DOCKER_MAPPED_PASSWD = "sandbox-passwd"
dockerMappedPasswd = DOCKER_MAPPED_PASSWD


def _geteuid() -> int:
    getter = getattr(os, "geteuid", None)
    return int(getter()) if callable(getter) else 0


def _getegid() -> int:
    getter = getattr(os, "getegid", None)
    return int(getter()) if callable(getter) else 0


def mac_docker_mapped_user() -> str:
    import sys

    goos = "darwin" if sys.platform == "darwin" else ("windows" if os.name == "nt" else "linux")
    if goos != "darwin" or _geteuid() == 0:
        return ""
    return f"{_geteuid()}:{_getegid()}"


macDockerMappedUser = mac_docker_mapped_user


async def _run_output(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
    if ctx is not None and bool(getattr(ctx, "cancelled", False)):
        return b"", RuntimeError("context canceled")
    from .container_command import resolve_container_argv

    args = resolve_container_argv(list(args))
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return b"", exc
    out, _err = await proc.communicate()
    if proc.returncode != 0:
        return out or b"", RuntimeError(f"exit status {proc.returncode}")
    return out or b"", None


async def prepare_docker_mapped_passwd(ctx: Any, image: str, root: str) -> tuple[str, BaseException | None]:
    args = [
        "run",
        "--rm",
        "--pull=never",
        "--network",
        "none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        "0:0",
        "--workdir",
        "/",
        "--entrypoint",
        "sh",
        image,
        "-c",
        "if [ -r /etc/passwd ]; then cat /etc/passwd; fi",
    ]
    output, err = await _run_output(ctx, ["docker", *args])
    if err is not None:
        return "", RuntimeError(f"read Docker image user accounts: {err}")
    passwd, missing = docker_passwd_with_user(
        output.decode("utf-8", errors="replace"), _geteuid(), _getegid()
    )
    if not missing:
        return "", None
    path = os.path.join(root, DOCKER_MAPPED_PASSWD)
    try:
        write_managed_file(root, path, passwd.encode("utf-8"), 0o644)
    except Exception as exc:
        return "", RuntimeError(f"prepare Docker mapped user: {exc}")
    return path, None


prepareDockerMappedPasswd = prepare_docker_mapped_passwd


async def docker_mapped_user_exists(ctx: Any, name: str) -> tuple[bool, BaseException | None]:
    output, err = await _run_output(
        ctx,
        [
            "docker",
            "exec",
            "--workdir",
            "/",
            name,
            "sh",
            "-c",
            "if [ -r /etc/passwd ]; then cat /etc/passwd; fi",
        ],
    )
    if err is not None:
        return False, RuntimeError(f"read Docker sandbox user accounts: {err}")
    _passwd, missing = docker_passwd_with_user(
        output.decode("utf-8", errors="replace"), _geteuid(), _getegid()
    )
    return not missing, None


dockerMappedUserExists = docker_mapped_user_exists


def docker_passwd_with_user(passwd: str, uid: int, gid: int) -> tuple[str, bool]:
    names: set[str] = set()
    for line in (passwd or "").split("\n"):
        fields = line.split(":", 6)
        if len(fields) != 7:
            continue
        try:
            candidate = int(fields[2], 10)
        except ValueError:
            candidate = None
        if candidate is not None and candidate == uid:
            return passwd, False
        names.add(fields[0])
    name = "hhcortex-cli-" + str(uid)
    while name in names:
        name += "_"
    if passwd != "" and not passwd.endswith("\n"):
        passwd += "\n"
    return passwd + f"{name}:!:{uid}:{gid}:HHCortex CLI:/tmp:/bin/false\n", True


dockerPasswdWithUser = docker_passwd_with_user


__all__ = [
    "DOCKER_MAPPED_PASSWD",
    "dockerMappedPasswd",
    "dockerMappedUserExists",
    "dockerPasswdWithUser",
    "docker_mapped_user_exists",
    "docker_passwd_with_user",
    "macDockerMappedUser",
    "mac_docker_mapped_user",
    "prepareDockerMappedPasswd",
    "prepare_docker_mapped_passwd",
]