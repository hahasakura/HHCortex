"""Shared Git fixtures for gitwork tests."""

from __future__ import annotations

import os
import pathlib
import subprocess

__test__ = False

GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "tester",
    "GIT_AUTHOR_EMAIL": "tester@example.com",
    "GIT_COMMITTER_NAME": "tester",
    "GIT_COMMITTER_EMAIL": "tester@example.com",
}


def git_command_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(GIT_ENV)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    return env


def run_git(directory: pathlib.Path | str, *args: str) -> str:
    cmd = ["git", "-C", str(directory), *args]
    result = subprocess.run(
        cmd,
        env=git_command_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"git {args} in {directory} failed: {result.stderr or result.stdout}")
    return (result.stdout + result.stderr).strip()


def run_git_args(directory: pathlib.Path | str, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(directory),
        env=git_command_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"git {args} in {directory} failed: {result.stderr or result.stdout}")
    return (result.stdout + result.stderr).strip()


def work_branch_fixture(root: pathlib.Path) -> tuple[str, str]:
    source = root / "source"
    remote = root / "remote.git"
    checkout = root / "checkout"
    source.mkdir(parents=True)
    run_git(source, "init", "-q", "-b", "main")
    run_git(source, "config", "user.name", "Test")
    run_git(source, "config", "user.email", "test@example.com")
    (source / "README.md").write_text("baseline\n", encoding="utf-8")
    run_git(source, "add", "README.md")
    run_git(source, "commit", "-qm", "baseline")
    run_git(source, "branch", "feature/existing")
    run_git(root, "clone", "-q", "--bare", str(source), str(remote))
    run_git(root, "clone", "-q", str(remote), str(checkout))
    run_git(checkout, "checkout", "-q", "feature/existing")
    run_git(checkout, "config", "user.name", "Test")
    run_git(checkout, "config", "user.email", "test@example.com")
    return str(remote), str(checkout)


def cache_test_commit(directory: pathlib.Path | str, name: str) -> str:
    path = pathlib.Path(directory) / name
    path.write_text(name, encoding="utf-8")
    run_git(directory, "add", name)
    run_git(directory, "commit", "-q", "-m", name)
    return run_git(directory, "rev-parse", "HEAD")


def undelivered_fixture(root: pathlib.Path) -> tuple[str, str]:
    remote = root / "remote.git"
    work = root / "work"
    remote.mkdir()
    work.mkdir()
    run_git(remote, "init", "--bare", "-b", "main")
    run_git(work, "init", "-b", "main")
    run_git(work, "remote", "add", "origin", str(remote))
    write_file(work, "src/app.js", "export const a = 1\n")
    run_git(work, "add", ".")
    run_git(work, "commit", "-m", "init")
    run_git(work, "push", "-u", "origin", "main")
    return str(remote), str(work)


def write_file(directory: pathlib.Path | str, rel: str, content: str) -> None:
    path = pathlib.Path(directory) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")