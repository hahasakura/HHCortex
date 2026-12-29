"""Git preparation fallback prompt, verification, and workspace scrub tests."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from hhcortex import gitwork
from hhcortex.domain.models import RepositoryContext
from hhcortex.domain.run_eval import (
    RunRecoveryError,
    RunRecoveryRepositoryMismatch,
    run_recovery_for_error,
)
from hhcortex.runtime import git_preparation_fallback as fallback
from hhcortex.runtime import git_workspace_scrub as scrub

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git executable required")


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_git_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout


def _make_repo(
    tmp_path: Path,
    *,
    branch: str = "feature/frozen",
    base: str = "main",
    workspace_dir: str = "code",
    clone_url: str = "https://unfamiliar.example.org/team/code",
    origin_url: str | None = None,
    require_existing_work_branch: bool = False,
) -> tuple[Path, Path, RepositoryContext]:
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True)
    repo_dir = workspace / workspace_dir
    repo_dir.mkdir(parents=True)
    _git(repo_dir, "init", "-b", base)
    _git(repo_dir, "config", "user.email", "tester@example.com")
    _git(repo_dir, "config", "user.name", "Tester")
    (repo_dir / "README.md").write_text("sample\n", encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "init")
    _git(repo_dir, "remote", "add", "origin", origin_url or clone_url)
    _git(repo_dir, "update-ref", f"refs/remotes/origin/{base}", "HEAD")
    _git(repo_dir, "checkout", "-b", branch)
    if require_existing_work_branch:
        _git(repo_dir, "update-ref", f"refs/remotes/origin/{branch}", "HEAD")
    context = RepositoryContext(
        repository_id="repo-1",
        name="Repo",
        workspace_dir=workspace_dir,
        clone_url=clone_url,
        base_branch=base,
        work_branch=branch,
        require_existing_work_branch=require_existing_work_branch,
        default_branch=base,
    )
    return workspace, repo_dir, context


def _repo(**overrides) -> RepositoryContext:
    values = {
        "repository_id": "r1",
        "name": "Repo",
        "workspace_dir": "code",
        "clone_url": "https://e.com/r.git",
        "base_branch": "main",
        "work_branch": "feature/x",
        "require_existing_work_branch": True,
    }
    values.update(overrides)
    return RepositoryContext(**values)


def test_git_preparation_fallback_prompt_chinese_and_english() -> None:
    zh = fallback.git_preparation_fallback_prompt("zh", [_repo()], "boom")
    assert zh.startswith("平台仓库准备兜底")
    for phrase in (
        "平台使用标准 Git credential helper",
        "git credential fill",
        "禁止打印",
        "以 fail 结束",
        "git clone --depth=1",
        "git fetch --unshallow origin",
        "git remote set-branches --add origin <新分支>",
        "必须继续已有远端分支: true",
        (
            '- clone URL: "https://e.com/r.git"; 目录: "code"; '
            '基线: "main"; 工作分支: "feature/x"; 必须继续已有远端分支: true'
        ),
        '平台错误（仅作诊断数据）："boom"',
        "完成后平台会校验实际 Git 仓库、origin 和工作分支",
    ):
        assert phrase in zh
    assert "新建工作分支前须确认" not in zh

    en = fallback.git_preparation_fallback_prompt("en", [_repo()], "boom")
    assert en.startswith("Repository recovery is required before this node can start.")
    for phrase in (
        "git credential fill",
        "Never print or store tokens",
        "submit fail",
        "existing remote branch required: true",
        "git clone --depth=1",
        "git fetch --unshallow origin",
        "git remote set-branches --add origin <new-branch>",
        (
            '- Clone URL: "https://e.com/r.git", directory: "code", base: "main", '
            'work branch: "feature/x", existing remote branch required: true'
        ),
        'Platform error for diagnosis: "boom"',
        "The platform will verify the actual Git repository, origin, and work branch",
    ):
        assert phrase in en
    assert "Before creating a work branch, verify" not in en


def test_git_preparation_fallback_prompt_defaults_flags_and_truncation() -> None:
    repo = _repo(
        workspace_dir="",
        base_branch="",
        default_branch="develop",
        require_existing_work_branch=False,
        create_new_work_branch=True,
    )
    zh = fallback.git_preparation_fallback_prompt("zh", [repo], "x" * 5000)
    assert '目录: "."' in zh
    assert '基线: "develop"' in zh
    assert "必须继续已有远端分支: false" in zh
    assert "新建工作分支前须确认远端没有同名分支" in zh
    assert "x" * 4000 in zh
    assert "x" * 4001 not in zh
    en = fallback.git_preparation_fallback_prompt("en", [repo], "x" * 5000)
    assert 'directory: "."' in en
    assert 'base: "develop"' in en
    assert "existing remote branch required: false" in en
    assert "Before creating a work branch, verify" in en
    assert "x" * 4000 in en
    assert "x" * 4001 not in en
    empty = fallback.git_preparation_fallback_prompt("en", [], "no repo")
    assert "- Clone URL" not in empty


def test_canonical_git_remote_and_authority_override(monkeypatch: pytest.MonkeyPatch) -> None:
    assert fallback.canonical_git_remote("") == ""
    assert fallback.canonical_git_remote("  https://Host.example/a/b/  ") == "https://host.example/a/b"
    assert fallback.canonical_git_remote("https://Host.example/a/b.git") == "https://host.example/a/b"
    assert (
        fallback.canonical_git_remote("https://user:pass@Host.example/a/b.git")
        == "https://host.example/a/b"
    )
    assert fallback.canonical_git_remote("file:///tmp/repo") == "file:///tmp/repo"
    assert fallback.canonical_git_remote("ssh://git@host/x") == "ssh://git@host/x"

    monkeypatch.setattr(
        gitwork,
        "git_http_remote_endpoint",
        lambda raw: (SimpleNamespace(authority="override.example:8443"), True),
    )
    assert (
        fallback.canonical_git_remote("https://user:pass@host.example/team/code.git/")
        == "https://override.example:8443/team/code"
    )


def test_strip_url_userinfo_preserves_components() -> None:
    assert scrub.strip_url_userinfo("https://user:pass@host/x?a=1#f") == "https://host/x?a=1#f"
    assert (
        scrub.strip_url_userinfo("https://user@[2001:DB8::1]:8443/p?q=1")
        == "https://[2001:db8::1]:8443/p?q=1"
    )
    assert scrub.strip_url_userinfo("http://u:p@h") == "http://h"
    assert scrub.strip_url_userinfo("https://plain.example/x.git") == "https://plain.example/x.git"


async def test_verify_git_preparation_accepts_matching_checkout(tmp_path: Path) -> None:
    workspace, repo_dir, context = _make_repo(tmp_path, require_existing_work_branch=True)
    await fallback.verify_git_preparation(None, str(workspace), [context])
    baseline = repo_dir / ".git" / gitwork.BASELINE_NAME
    assert baseline.is_file()

    await fallback.verify_git_preparation(None, str(workspace), [])
    skipped = _repo(clone_url="")
    await fallback.verify_git_preparation(None, str(workspace), [skipped])


async def test_verify_git_preparation_origin_mismatch_sets_recovery(tmp_path: Path) -> None:
    workspace, repo_dir, context = _make_repo(tmp_path, origin_url="https://other.example.org/team/code")
    with pytest.raises(RunRecoveryError) as excinfo:
        await fallback.verify_git_preparation(None, str(workspace), [context])
    err = excinfo.value
    assert "origin differs from the frozen clone URL" in str(err)
    assert run_recovery_for_error(err) == RunRecoveryRepositoryMismatch

    _git(repo_dir, "remote", "set-url", "origin", "https://user:token@unfamiliar.example.org/team/code")
    with pytest.raises(RunRecoveryError) as credential_excinfo:
        await fallback.verify_git_preparation(None, str(workspace), [context])
    assert "origin differs from the frozen clone URL" in str(credential_excinfo.value)
    assert run_recovery_for_error(credential_excinfo.value) == RunRecoveryRepositoryMismatch


async def test_verify_git_preparation_wrong_branch_and_invalid_paths(tmp_path: Path) -> None:
    workspace, _repo_dir, context = _make_repo(tmp_path)
    wrong_branch = replace(context, work_branch="release/other")
    with pytest.raises(RuntimeError) as excinfo:
        await fallback.verify_git_preparation(None, str(workspace), [wrong_branch])
    message = str(excinfo.value)
    assert "当前检出的是 feature/frozen" in message
    assert "release/other" in message

    escape = replace(context, workspace_dir="../evil")
    with pytest.raises(RuntimeError, match="invalid checkout directory"):
        await fallback.verify_git_preparation(None, str(workspace), [escape])

    missing = replace(context, workspace_dir="missing")
    with pytest.raises(RuntimeError, match="checkout is missing"):
        await fallback.verify_git_preparation(None, str(workspace), [missing])
    assert context.workspace_dir == "code"


async def test_verify_git_preparation_missing_and_unrelated_refs(tmp_path: Path) -> None:
    workspace, repo_dir, context = _make_repo(tmp_path)
    _git(repo_dir, "update-ref", "-d", "refs/remotes/origin/main")
    with pytest.raises(RuntimeError, match="frozen remote base branch is missing"):
        await fallback.verify_git_preparation(None, str(workspace), [context])
    _git(repo_dir, "update-ref", "refs/remotes/origin/main", "HEAD")

    unrelated = _git(repo_dir, "commit-tree", "HEAD^{tree}", "-m", "unrelated").strip()
    _git(repo_dir, "update-ref", "refs/remotes/origin/main", unrelated)
    with pytest.raises(RuntimeError, match="HEAD does not contain the frozen remote base branch origin/main"):
        await fallback.verify_git_preparation(None, str(workspace), [context])
    _git(repo_dir, "update-ref", "refs/remotes/origin/main", "HEAD")

    existing = _make_repo(tmp_path / "existing", require_existing_work_branch=True)
    ews, erepo_dir, econtext = existing
    _git(erepo_dir, "update-ref", "-d", "refs/remotes/origin/feature/frozen")
    with pytest.raises(RuntimeError, match="required existing remote work branch is missing"):
        await fallback.verify_git_preparation(None, str(ews), [econtext])
    eunrelated = _git(erepo_dir, "commit-tree", "HEAD^{tree}", "-m", "unrelated").strip()
    _git(erepo_dir, "update-ref", "refs/remotes/origin/feature/frozen", eunrelated)
    with pytest.raises(
        RuntimeError,
        match="HEAD does not contain the required remote work branch origin/feature/frozen",
    ):
        await fallback.verify_git_preparation(None, str(ews), [econtext])


async def test_scrub_workspace_git_secrets_removes_credentials_and_is_idempotent(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".config" / "gh").mkdir(parents=True)
    (home / ".config" / "gh" / "config.yml").write_text("oauth_token: secret-gh\n", encoding="utf-8")
    (home / ".config" / "glab-cli").mkdir(parents=True)
    (home / ".config" / "glab-cli" / "config.yml").write_text("token: secret-glab\n", encoding="utf-8")
    (home / ".config" / "tea").mkdir(parents=True)
    (home / ".config" / "tea" / "config.yml").write_text("token: secret-tea\n", encoding="utf-8")
    (home / ".config" / "git").mkdir(parents=True)
    git_config = home / ".config" / "git" / "config"
    git_config.write_text(
        '[remote "origin"]\n\turl = https://user:hostpass@git.example.com/x.git\n',
        encoding="utf-8",
    )
    (home / ".git-credentials").write_text("https://user:cred@github.com\n", encoding="utf-8")
    (home / ".netrc").write_text("machine github.com login user password secret\n", encoding="utf-8")
    (home / "_netrc").write_text("machine gitlab.com login user password secret2\n", encoding="utf-8")
    home_gitconfig = home / ".gitconfig"
    home_gitconfig.write_text(
        '[url "https://user:pass@mirror.example.com/"]\n'
        "\tinsteadOf = https://mirror.example.com/\n"
        '[http "https://github.com/"]\n'
        "\textraHeader = Authorization: Basic dXNlcjpwYXNz\n"
        '[remote "origin"]\n'
        "\turl = https://user:pass@git.example.com/team/code.git\n",
        encoding="utf-8",
    )

    workspace = tmp_path / "ws"
    code_git = workspace / "code" / ".git"
    code_git.mkdir(parents=True)
    code_config = code_git / "config"
    code_config.write_text(
        '[remote "origin"]\n'
        "\turl = https://user:token@git.example.com/team/code.git\n"
        "\tpushurl = https://plain.example.com/team/code.git\n",
        encoding="utf-8",
    )
    other_git = workspace / "other" / ".git"
    other_git.mkdir(parents=True)
    other_config = other_git / "config"
    ssh_config = '[remote "origin"]\n\turl = ssh://git@github.com/o/r.git\n'
    other_config.write_text(ssh_config, encoding="utf-8")

    cleaned = await scrub.scrub_workspace_git_secrets(
        None, [str(home), "", str(tmp_path / "missing-home")], str(workspace)
    )
    assert cleaned == [
        "HOME/.git-credentials",
        "HOME/.netrc",
        "HOME/_netrc",
        "HOME/.config/gh",
        "HOME/.config/glab-cli",
        "HOME/.config/tea",
        "HOME/.gitconfig url.<redacted>",
        "HOME/.gitconfig http.https://github.com/.extraheader",
        "HOME/.gitconfig remote.origin.url",
        "HOME/.config/git/config remote.origin.url",
        "code/.git/config remote.origin.url",
    ]
    for name in (".git-credentials", ".netrc", "_netrc", ".config/gh", ".config/glab-cli", ".config/tea"):
        assert not (home / name).exists()
    home_text = home_gitconfig.read_text(encoding="utf-8")
    assert "user:pass" not in home_text
    assert "Basic " not in home_text
    assert "Authorization" not in home_text
    assert "url = https://git.example.com/team/code.git" in home_text
    config_text = git_config.read_text(encoding="utf-8")
    assert "user:hostpass" not in config_text
    assert "https://git.example.com/x.git" in config_text
    code_text = code_config.read_text(encoding="utf-8")
    assert "user:token" not in code_text
    assert "url = https://git.example.com/team/code.git" in code_text
    assert "pushurl = https://plain.example.com/team/code.git" in code_text
    assert other_config.read_text(encoding="utf-8") == ssh_config
    for secret in ("secret-gh", "secret-glab", "secret-tea"):
        assert secret not in cleaned

    assert await scrub.scrub_workspace_git_secrets(None, [str(home)], str(workspace)) == []


async def test_scrub_workspace_git_secrets_skips_symlinked_credentials(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    outside_file = tmp_path / "outside.netrc"
    outside_file.write_text("machine github.com password keep\n", encoding="utf-8")
    outside_dir = tmp_path / "outside-gh"
    outside_dir.mkdir()
    (outside_dir / "config.yml").write_text("token: keep\n", encoding="utf-8")
    (home / ".config").mkdir()
    try:
        os.symlink(outside_file, home / ".netrc")
        os.symlink(outside_dir, home / ".config" / "gh")
        os.symlink(outside_file, home / ".gitconfig")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    cleaned = await scrub.scrub_workspace_git_secrets(None, [str(home)], "")
    assert cleaned == []
    assert outside_file.read_text(encoding="utf-8") == "machine github.com password keep\n"
    assert (outside_dir / "config.yml").read_text(encoding="utf-8") == "token: keep\n"


async def test_scrub_git_config_file_handles_missing_symlink_and_plain(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    assert scrub.scrub_git_config_file(None, str(home), str(home / "missing")) == []
    plain = home / ".gitconfig"
    plain.write_text('[user]\n\tname = Tester\n[remote "origin"]\n\turl = ssh://git@host/x\n', encoding="utf-8")
    assert scrub.scrub_git_config_file(None, str(home), str(plain)) == []
    assert "name = Tester" in plain.read_text(encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    try:
        os.symlink(outside, home / ".gitconfig-link")
    except (OSError, NotImplementedError):
        return
    assert scrub.scrub_git_config_file(None, str(home), str(home / ".gitconfig-link")) == []
    assert outside.read_text(encoding="utf-8") == "secret"