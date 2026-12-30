"""Tests for gitwork pure helpers, URL redaction and credential handling, remote parsing and work-branch identity."""

from __future__ import annotations

import pathlib
import subprocess

import pytest

import hhcortex.gitwork as gw
from hhcortex.domain.user import DomainError
from hhcortex.gitwork.http_credentials import http_credential_for_command


def _git_credential_fill(ctx, cwd: pathlib.Path, stdin_text: str) -> tuple[str, int]:
    argv, env, directory = gw.command_argv_env(str(cwd), ctx, {}, ["credential", "fill"])
    cmd = subprocess.run(
        argv,
        cwd=directory,
        env=dict(entry.split("=", 1) for entry in env if "=" in entry),
        input=stdin_text.encode(),
        capture_output=True,
        check=False,
    )
    return (cmd.stdout + cmd.stderr).decode("utf-8", errors="replace"), cmd.returncode


# --- URL redaction ---


def test_redact_masks_url_userinfo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_GIT_TOKEN", "")
    out = gw.Redact(
        "fatal: unable to access 'https://user:s3cret-token@github.com/acme/app.git/': 403 and "
        "https://ghp_abc123@github.com/x.git",
        "unrelated-git-token",
    )
    assert "s3cret-token" not in out
    assert "ghp_abc123" not in out
    assert "user:" not in out
    assert "https://***@github.com/acme/app.git" in out
    ssh = gw.Redact("ssh://git@git.example.com/r.git ssh://git:pw@git.example.com/r.git")
    assert ssh == "ssh://git@git.example.com/r.git ssh://git:***@git.example.com/r.git"
    plain = "see https://github.com/acme/app and mail a@b.example"
    assert gw.Redact(plain) == plain


# --- Git remote helpers ---


@pytest.mark.parametrize(
    "raw",
    [
        "https://github.com/Tencent/HHCortex.git",
        "http://git.example.com/a/b.git",
        "ssh://git@git.example.com:22/a/b.git",
        "git://git.example.com/a/b.git",
        "git@git.example.com:a/b.git",
        "git@[::1]:a/b.git",
    ],
)
def test_validate_remote_url_accepts_supported(raw: str) -> None:
    gw.ValidateRemoteURL(raw, False)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "ext::bash -c id>/tmp/pwn_rce",
        "ext::sh -c touch% /tmp/pwn",
        "fd::17",
        "EXT::bash",
        "-u touch /tmp/pwn_ok",
        "--upload-pack=touch /tmp/pwn",
        "ssh://-oProxyCommand=touch%20/tmp/pwn/a",
        "-oProxyCommand=id:a/b",
        "ftp://example.com/a.git",
        "https://git.example.com/a\n.git",
        "/srv/other-project",
        "file:///srv/other-project",
    ],
)
def test_validate_remote_url_rejects_unsafe(raw: str) -> None:
    with pytest.raises(gw.RemoteURLError):
        gw.ValidateRemoteURL(raw, False)


@pytest.mark.parametrize("raw", ["/srv/repo", "./repo", "file:///srv/repo"])
def test_validate_remote_url_allows_local_when_enabled(raw: str) -> None:
    gw.ValidateRemoteURL(raw, True)


def test_validate_remote_url_local_does_not_enable_helpers() -> None:
    with pytest.raises(gw.RemoteURLError):
        gw.ValidateRemoteURL("ext::bash -c id", True)


def test_env_pins_allowed_protocols(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "ext")
    monkeypatch.setenv("GIT_PROTOCOL_FROM_USER", "1")
    env = "\n".join(gw.Env(""))
    assert "GIT_ALLOW_PROTOCOL=ext" not in env
    assert "GIT_PROTOCOL_FROM_USER=" not in env
    assert "GIT_ALLOW_PROTOCOL=" + gw.AllowedProtocols in env


def test_env_blocks_ext_transport_even_when_config_allows_it(tmp_path: pathlib.Path) -> None:
    marker = tmp_path / "pwned"
    cmd = [
        "git",
        "-c",
        "protocol.ext.allow=always",
        "clone",
        "--quiet",
        "--",
        "ext::sh -c touch% " + str(marker),
        str(tmp_path / "ws"),
    ]
    subprocess.run(cmd, env=dict(entry.split("=", 1) for entry in gw.Env("") if "=" in entry), check=False)
    assert not marker.exists()


# --- Work-branch identity ---


async def test_with_fallback_identity(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args = ["commit", "-q", "-m", "msg"]
    workspace = tmp_path / "missing-identity"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home1"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg1"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    await gw.C(None, str(workspace), "init", "-q")
    got = await gw.with_fallback_identity(None, str(workspace), args)
    assert got == ["-c", "user.name=HHCortex", "-c", "user.email=hhcortex@local", *args]

    configured = tmp_path / "configured"
    configured.mkdir()
    await gw.C(None, str(configured), "init", "-q")
    await gw.C(None, str(configured), "config", "user.email", "dev@example.com")
    got = await gw.with_fallback_identity(None, str(configured), args)
    assert got == args


# --- Patch summary parsing ---


def test_parse_name_status_numstat_merges_and_sorts() -> None:
    name_status = (
        b"M\tz.go\r\nR087\told/a.go\tnew/a.go\nC100\tsrc.go\tcopy.go\nA\tadded.png\n"
        b"D\tgone.go\n\n   \nbad\n\tmissing-letter\n"
    )
    numstat = (
        b"1\t2\tz.go\n4\t0\tnew/a.go\n-\t-\tadded.png\n-\t-\tonly-numstat.bin\n"
        b"7\t8\tonly-numstat.go\nshort\t1\n"
    )
    got = gw.ParseNameStatusNumstat(name_status, numstat)
    assert got == [
        gw.PatchFileSummary(path="added.png", status="A", binary=True),
        gw.PatchFileSummary(path="copy.go", status="C", rename_from="src.go"),
        gw.PatchFileSummary(path="gone.go", status="D"),
        gw.PatchFileSummary(path="new/a.go", status="R", added=4, rename_from="old/a.go"),
        gw.PatchFileSummary(path="only-numstat.bin", status="B", binary=True),
        gw.PatchFileSummary(path="only-numstat.go", status="M", added=7, deleted=8),
        gw.PatchFileSummary(path="z.go", status="M", added=1, deleted=2),
    ]


def test_parse_name_status_numstat_unquotes_and_skips_empty_paths() -> None:
    name_status = b'M\t"dir/\\344\\270\\255.go"\nM\t""\n'
    numstat = b'3\t1\t"dir/\\344\\270\\255.go"\n1\t1\t\n'
    got = gw.ParseNameStatusNumstat(name_status, numstat)
    assert got == [gw.PatchFileSummary(path="dir/中.go", status="M", added=3, deleted=1)]
    assert gw.ParseNameStatusNumstat(None, None) == []


# --- HTTPS host handling ---


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("github.com", "github.com"),
        (" GitHub.COM ", "github.com"),
        ("https://gitlab.corp.example/", "gitlab.corp.example"),
        ("git.example.org:8443", "git.example.org:8443"),
        ("https://git.example.org:443", "git.example.org"),
        ("gitlab", "gitlab"),
        ("xn--fiq228c.example", "xn--fiq228c.example"),
        ("HTTPS://Code.Example.Org:8443/", "code.example.org:8443"),
        ("a-b.example.com", "a-b.example.com"),
        ("ghe.example.com:65535", "ghe.example.com:65535"),
        ("ghe.example.com:1", "ghe.example.com:1"),
        ("FD00:0:0:0:0:0:0:2", "[fd00::2]"),
        ("[fd00::2]", "[fd00::2]"),
        ("https://[FD00::2]:443/", "[fd00::2]"),
        ("[FD00::2]:8443", "[fd00::2]:8443"),
    ],
)
def test_https_host_scope_accepts(raw: str, want: str) -> None:
    assert gw.HTTPSHostScope(raw) == want


@pytest.mark.parametrize(
    "raw",
    [
        "https://ghe.example.com:08443",
        "http://github.com",
        "ssh://git@github.com",
        "github.com/org/repo",
        "user@github.com",
        "*.github.com",
        "10.0.0.1",
        "https://fd00::2",
        "[fd00::2]:0",
        "[fd00::2]:65536",
        "[fe80::2%eth0]:8443",
        "[::ffff:10.0.0.1]",
        "[github.com]",
        "1.2.3",
        "-bad.example.com",
        "bad-.example.com",
        "github.com:0",
        "github.com:65536",
        "github.com:",
        "github.com?x=1",
        "exa mple.com",
        "例子.example",
        "",
        "https://",
        "github.com%2fevil",
        "github.com\nhost=evil.example",
        "github..com",
        "github.com.",
        "https://github.com:8443/org.git",
    ],
)
def test_https_host_scope_rejects(raw: str) -> None:
    with pytest.raises(DomainError):
        gw.HTTPSHostScope(raw)


def test_https_remote_host() -> None:
    cases = {
        "https://github.com/org/repo.git": "github.com",
        "https://x-access-token@ghe.example.com/o/r.git": "ghe.example.com",
        "https://gitlab.example.org:8443/g/sub/r.git": "gitlab.example.org:8443",
        "https://[FD00:0:0:0:0:0:0:2]:8443/g/r.git": "[fd00::2]:8443",
        "https://[fd00::2]:443/g/r.git": "[fd00::2]",
        "https://fd00::2/g/r.git": "",
        "http://github.com/org/repo.git": "",
        "git@github.com:org/repo.git": "",
        "ssh://git@github.com/org/repo.git": "",
    }
    for remote, want in cases.items():
        got, ok = gw.HTTPSRemoteHost(remote)
        assert ok == (want != "")
        assert got == want


# --- HTTP credentials ---


def test_plain_http_redirect_config_matches_ipv6_spellings(tmp_path: pathlib.Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    ctx = gw.WithHTTPCredentials(
        None,
        {
            "http://[fd00::2]": gw.HTTPCredential(token="fixture-http-token"),
            "http://[fd00::2]:8443": gw.HTTPCredential(token="fixture-http-token"),
        },
    )
    cases = [
        ("http://[FD00:0::0002]/team/app.git", True),
        ("http://[FD00:0:0:0:0:0:0:2]:8443/team/app=repo.git", True),
        ("http://[fd00::2]:8444/team/app.git", False),
        ("https://[fd00::2]:8443/team/app.git", False),
        ("http://localhost:8443/team/app.git", False),
    ]
    for url, want in cases:
        if want:
            key = "http." + url + ".followRedirects"
            subprocess.run(["git", "-C", str(tmp_path), "config", "--local", key, "true"], check=True)
        argv, env, directory = gw.command_argv_env(
            str(tmp_path), ctx, {}, ["config", "--get-urlmatch", "http.followRedirects", url]
        )
        cmd = subprocess.run(
            argv,
            cwd=directory,
            env=dict(entry.split("=", 1) for entry in env if "=" in entry),
            capture_output=True,
            check=False,
        )
        out = (cmd.stdout + cmd.stderr).decode("utf-8", errors="replace")
        if want:
            assert cmd.returncode == 0
            assert out.strip() == "false"
        else:
            assert cmd.returncode != 0
            assert out == ""


def test_https_credential_matches_only_its_host_and_protocol(tmp_path: pathlib.Path) -> None:
    ctx = gw.WithHTTPRemote(
        gw.WithHTTPCredentials(
            gw.WithToken(None, "legacy-must-not-answer"),
            {
                "cnb.cool": gw.HTTPCredential(username="cnb", token="fake-cnb-token"),
                "git.example.org:8443": gw.HTTPCredential(username="oauth2", token="fake-other-token"),
                "[fd00::2]:8443": gw.HTTPCredential(username="oauth2", token="fake-ipv6-token"),
            },
        ),
        "https://cnb.cool/owner/repository",
    )
    cases = [
        ("https", "cnb.cool", "fake-cnb-token"),
        ("https", "CNB.cool:443", "fake-cnb-token"),
        ("https", "unconfigured.example.org", ""),
        ("https", "cnb.cool:444", ""),
        ("http", "cnb.cool", ""),
    ]
    for protocol, host, want in cases:
        out, code = _git_credential_fill(ctx, tmp_path, f"protocol={protocol}\nhost={host}\n\n")
        if want == "":
            assert code != 0
            assert "password=" not in out
        else:
            assert code == 0
            assert f"username=cnb\npassword={want}" in out
        argv, _, _ = gw.command_argv_env(str(tmp_path), ctx, {}, ["credential", "fill"])
        assert "fake-cnb-token" not in " ".join(argv)

    credential, endpoint, remote = http_credential_for_command(
        ctx, ["ls-remote", "https://git.example.org:8443/owner/other"]
    )
    assert endpoint.scope() == "git.example.org:8443"
    assert remote is not None
    assert remote.host == endpoint.authority
    assert credential.token == "fake-other-token"

    ipv6 = gw.WithHTTPRemote(ctx, "https://[FD00:0:0:0:0:0:0:2]:8443/team/repo.git")
    for host, authorized in [
        ("[FD00:0:0:0:0:0:0:2]:8443", True),
        ("[fd00::2]:8443", True),
        ("[fd00:0:0:0:0:0:0:2]:8444", False),
        ("[fd00:0:0:0:0:0:0:3]:8443", False),
    ]:
        out, code = _git_credential_fill(ipv6, tmp_path, f"protocol=https\nhost={host}\n\n")
        if not authorized:
            assert code != 0
            assert "password=" not in out
        else:
            assert code == 0
            assert "password=fake-ipv6-token" in out


def test_git_http_repository_url_does_not_need_a_platform() -> None:
    cases = {
        "https://Unfamiliar.example.org:443/team/code.git": "https://unfamiliar.example.org/team/code.git",
        "http://unfamiliar.example.org:80/team/code.git": "http://unfamiliar.example.org/team/code.git",
        "http://192.0.2.13:8080/team/code.git": "http://192.0.2.13:8080/team/code.git",
        "http://[FD00:0::2]/team/code.git": "http://[fd00::2]/team/code.git",
    }
    for raw, want in cases.items():
        remote, name = gw.GitHTTPRepositoryURL(raw)
        assert remote == want
        assert name == "code"
    for raw in [
        "http://user:token@unfamiliar.example.org/team/code",
        "https://unfamiliar.example.org/",
        "https://unfamiliar.example.org/team/../code",
        "https://unfamiliar.example.org/team/code?token=x",
        "https://127.0.0.1/team/code",
        "http://0x7f000001/team/code",
        "http://127.1/team/code",
    ]:
        with pytest.raises(gw.GitRepositoryURLError):
            gw.GitHTTPRepositoryURL(raw)


def test_plain_http_credential_matches_only_its_endpoint(tmp_path: pathlib.Path) -> None:
    authority = "git.example.org:443"
    repo_url = "http://" + authority + "/team/code.git"
    cases = [
        ("configured", "http", authority, True, True),
        ("other scheme", "https", authority, True, False),
        ("other port", "http", "git.example.org", True, False),
        ("other host", "http", "elsewhere.example.org:443", True, False),
        ("absent credential", "http", authority, False, False),
    ]
    for name, protocol, host, configured, want in cases:
        credentials = {
            "git.example.org": gw.HTTPCredential(username="git", token="fake-secure-token"),
        }
        token = ""
        if configured:
            token = "fake-plaintext-token"
            credentials["http://" + authority] = gw.HTTPCredential(username="git", token=token)
        ctx = gw.WithHTTPRemote(gw.WithHTTPCredentials(None, credentials), repo_url)
        selected, endpoint, _ = http_credential_for_command(
            ctx, ["push", "origin", "HEAD:refs/heads/verification"]
        )
        assert name
        assert endpoint.url() + "/team/code.git" == repo_url
        assert selected.token == token
        out, code = _git_credential_fill(ctx, tmp_path, f"protocol={protocol}\nhost={host}\n\n")
        if want:
            assert code == 0, out
            assert "password=fake-plaintext-token" in out
        else:
            assert code != 0 or "password=" not in out
            assert "password=" not in out


# --- SSH remote parsing ---


def test_parse_ssh_remote_normalizes_accepted_addresses() -> None:
    cases = [
        (
            "git@GitLab.com:group/repo.git",
            gw.SSHRemote(url="git@gitlab.com:group/repo.git", user="git", host="gitlab.com", path="group/repo.git", port="22"),
        ),
        (
            ' git clone "git@gitlab.com:group/repo" ',
            gw.SSHRemote(url="git@gitlab.com:group/repo", user="git", host="gitlab.com", path="group/repo", port="22"),
        ),
        (
            "ssh://git@git.example.org:2222/group/repo.git",
            gw.SSHRemote(
                url="ssh://git@git.example.org:2222/group/repo.git",
                user="git",
                host="git.example.org",
                path="/group/repo.git",
                port="2222",
            ),
        ),
        (
            "ssh://git@git.example.org:02222/repo",
            gw.SSHRemote(
                url="ssh://git@git.example.org:2222/repo",
                user="git",
                host="git.example.org",
                path="/repo",
                port="2222",
            ),
        ),
        (
            "ssh://git@[::1]/repo.git",
            gw.SSHRemote(url="ssh://git@[::1]:22/repo.git", user="git", host="::1", path="/repo.git", port="22"),
        ),
        (
            "git@[0:0::1]:repo.git",
            gw.SSHRemote(url="git@[::1]:repo.git", user="git", host="::1", path="repo.git", port="22"),
        ),
    ]
    for raw, want in cases:
        got = gw.ParseSSHRemote(raw)
        assert got == want


def test_parse_ssh_remote_rejects_invalid_addresses() -> None:
    for raw in [
        "",
        "https://gitlab.com/group/repo.git",
        "gitlab.com:group/repo.git",
        "git@gitlab.com:group/repo.git?x=1",
        "git@gitlab.com:group/re po.git",
        "ssh://gitlab.com/group/repo.git",
        "ssh://git:secret@gitlab.com/group/repo.git",
        "ssh://git@gitlab.com:/group/repo.git",
        "ssh://git@gitlab.com:0/group/repo.git",
        "ssh://git@gitlab.com:65536/group/repo.git",
        "git@-gitlab.com:group/repo.git",
        "git@gitlab..com:group/repo.git",
        "-git@gitlab.com:group/repo.git",
        "git@gitlab.com:group/../repo.git",
        "git@gitlab.com:group//repo.git",
        "git@gitlab.com:group/.git",
        "git@gitlab.com:group/repo$.git",
    ]:
        with pytest.raises(DomainError):
            gw.ParseSSHRemote(raw)


def test_split_ssh_remote() -> None:
    user, host, path, port, ok = gw.split_ssh_remote("ssh://git@Host:2200/a/b.git")
    assert (user, host, path, port, ok) == ("git", "Host", "/a/b.git", "2200", True)
    user, host, path, port, ok = gw.split_ssh_remote("git@[::1]:a/b")
    assert (user, host, path, port, ok) == ("git", "::1", "a/b", "22", True)
    for raw in ["ssh://host/a", "ssh://u:p@host/a", "ssh://u@host:99999/a", "host:a/b"]:
        assert gw.split_ssh_remote(raw)[4] is False


def test_valid_ssh_repo_path() -> None:
    cases = {
        "group/repo.git": True,
        "/group/repo": True,
        "~user/repo.git": True,
        "": False,
        "/": False,
        "group/": False,
        "group/.git": False,
        "group/./repo": False,
        "group/../repo": False,
        "group/re:po.git": False,
    }
    for path, want in cases.items():
        assert gw.valid_ssh_repo_path(path) is want


# --- Auth helpers ---


def test_git_command_dir_prefers_existing_workspace(tmp_path: pathlib.Path) -> None:
    ws = tmp_path / "persist-run"
    ws.mkdir(mode=0o700)
    assert gw.CommandDir(str(ws)) == str(ws)
    missing = tmp_path / "gone"
    assert gw.CommandDir(str(missing)) == str(tmp_path)


def test_with_env_value_replaces_pwd() -> None:
    got = gw.WithEnvValue(["PATH=/bin", "PWD=/old", "LANG=C"], "PWD", "/ws")
    assert ",".join(got) == "PATH=/bin,PWD=/ws,LANG=C"


def test_rewrite_remote_for_git_token() -> None:
    token = "tok_secret"
    got = gw.RewriteRemoteForToken("git@git.review.test:example/skillhub.git", token)
    assert got == "https://private:tok_secret@git.review.test/example/skillhub.git"
    got = gw.RewriteRemoteForToken("https://git.review.test/example/skillhub.git", token)
    assert got == "https://private:tok_secret@git.review.test/example/skillhub.git"
    got = gw.RewriteRemoteForToken("https://oauth2:already@git.review.test/example/skillhub.git", token)
    assert got == "https://private:tok_secret@git.review.test/example/skillhub.git"
    got = gw.RewriteRemoteForToken("https://private:already@git.review.test/example/skillhub.git", token)
    assert got == "https://private:already@git.review.test/example/skillhub.git"
    assert (
        gw.RewriteRemoteForToken("git@git.review.test:example/skillhub.git", "oauth2:oauth_secret")
        == "https://oauth2:oauth_secret@git.review.test/example/skillhub.git"
    )
    assert gw.RewriteRemoteForToken("/tmp/local-repo", token) == "/tmp/local-repo"
    assert (
        gw.RewriteRemoteForToken("git@git.review.test:example/skillhub.git", "")
        == "git@git.review.test:example/skillhub.git"
    )


def test_redact_git_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(gw.TokenEnv, "tok_env")
    got = gw.Redact("fatal: https://private:tok_repo@git.review.test/x.git tok_env", "tok_repo")
    assert "tok_repo" not in got
    assert "tok_env" not in got
    assert "***" in got


def test_git_env_adds_instead_of_when_token_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "git.review.test")
    monkeypatch.setenv(gw.TokenEnv, "")
    joined = "\n".join(gw.Env("tok_secret"))
    assert "GIT_CONFIG_COUNT=" in joined
    assert "git@git.review.test:" in joined
    assert "https://private:tok_secret@git.review.test/" in joined
    assert gw.GIT_HTTP_PASS_ENV + "=tok_secret" in joined


def test_env_strips_inherited_commit_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_AUTHOR_NAME", "leaked")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "leaked@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "leaked")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "leaked@example.com")
    for kv in gw.Env(""):
        for prefix in (
            "GIT_AUTHOR_NAME=",
            "GIT_AUTHOR_EMAIL=",
            "GIT_COMMITTER_NAME=",
            "GIT_COMMITTER_EMAIL=",
        ):
            assert not kv.startswith(prefix)


def test_git_token_from_context_overrides_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(gw.TokenEnv, "tok_env")
    ctx = gw.WithToken(None, "tok_repo")
    assert gw.TokenFrom(ctx) == "tok_repo"
    assert gw.env_token() == "tok_env"


def test_git_auth_config_args(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "git.review.test")
    assert gw.AuthConfigArgs("") == []
    args = gw.AuthConfigArgs("tok_secret")
    joined = "\n".join(args)
    assert "credential.https://git.review.test.helper=" in joined
    assert "url.https://private:tok_secret@git.review.test/.insteadof=git@git.review.test:" in joined
    for i in range(len(args) - 1):
        if args[i] == "-c" and args[i + 1].startswith("credential.https://git.review.test.helper=!"):
            assert "tok_secret" not in args[i + 1]


def test_credential_helper_leaves_token_out_of_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "git.review.test")
    token = 'tok";touch /tmp/pwned;#'
    for arg in gw.AuthConfigArgs(token):
        if arg.startswith("credential.https://git.review.test.helper=!"):
            assert token not in arg
    env = "\n".join(gw.Env(token))
    assert gw.GIT_HTTP_PASS_ENV + "=" + token in env


async def test_c_includes_output_on_failure(tmp_path: pathlib.Path) -> None:
    with pytest.raises(gw.GitError) as info:
        await gw.C(None, str(tmp_path), "status")
    msg = str(info.value)
    assert "exit status" in msg
    assert "fatal" in msg or "not a git repository" in msg


async def test_git_discovery_stops_before_parent_repository(tmp_path: pathlib.Path) -> None:
    parent = tmp_path
    await gw.C(None, str(parent), "init", "-q")
    workspace = parent / "workspace"
    workspace.mkdir(mode=0o700)
    with pytest.raises(gw.GitError):
        await gw.C(None, str(workspace), "rev-parse", "--show-toplevel")
    await gw.C(None, str(workspace), "init", "-q")
    got = await gw.C(None, str(workspace), "rev-parse", "--show-toplevel")
    assert pathlib.Path(got).resolve() == workspace.resolve()

def test_context_with_value_accepts_mapping_with_callable_values() -> None:
    from starlette.requests import Request

    from hhcortex.gitwork.context import as_context
    from hhcortex.gitwork.http_credentials import with_http_remote

    request = Request(
        {
            "type": "http",
            "headers": [],
            "method": "POST",
            "path": "/api/issues/issue-1/dispatch-preflight",
            "query_string": b"",
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )
    ctx = with_http_remote(request, "https://github.com/acme/app.git")
    assert ctx.get("http_remote") == "https://github.com/acme/app.git"

    copied = as_context({"existing": "value"}).with_value("added", "value")
    assert copied.get("existing") == "value"
    assert copied.get("added") == "value"
