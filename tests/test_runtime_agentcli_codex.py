"""Codex SOP runtime tests."""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from hhcortex.runtime.codex_sop import (
    CodexPipeInput,
    CodexSOPClient,
    CodexSOPError,
    codex_sop_path,
    new_codex_sop_client,
    prepare_codex_sop,
)
from hhcortex.runtime.codex_sop_profile import (
    lookup_env_slice,
    merge_codex_profile_toml,
    prepare_codex_sop_profile,
)
from hhcortex.runtime.codex_sop_trust import codex_project_trust_target


def _command(argv: list[str], cwd: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        argv=argv,
        working_dir=cwd,
        environment={},
        own_process_group=False,
        codex_sop=None,
        provider="codex",
    )


def test_codex_profile_option_forms() -> None:
    for args in (["--profile", "work"], ["--profile=work"], ["-p", "work"], ["-p=work"], ["-pwork"]):
        cmd = prepare_codex_sop(_command(["codex", "exec", *args, "prompt"]), "")
        assert cmd.codex_sop is not None
        assert cmd.codex_sop.profile == "work"
        assert cmd.argv[:2] == ["codex", "app-server"]
        assert cmd.argv[-1] == "--stdio"
        assert cmd.own_process_group is True
    for flag in ("--profile=../outside", "--trust=false", "--dangerously-bypass-hook-trust=false"):
        with pytest.raises(CodexSOPError):
            prepare_codex_sop(_command(["codex", "exec", flag, "prompt"]), "")


def test_codex_sop_option_parse_details() -> None:
    cmd = prepare_codex_sop(
        _command(
            [
                "codex",
                "exec",
                "--json",
                "--model",
                "gpt-5",
                "--ephemeral",
                "--dangerously-bypass-hook-trust",
                "--trust",
                "-c",
                "a=b",
                "-i",
                "one.png,two.png",
                "--add-dir",
                "extra",
                "-C",
                "sub",
                "--output-schema",
                "schema.json",
                "-o",
                "last.txt",
                "--strict-config",
                "prompt",
            ]
        ),
        "",
    )
    sop = cmd.codex_sop
    assert sop.prompt == "prompt"
    assert sop.thread == {"model": "gpt-5", "ephemeral": True}
    assert sop.images == ["one.png", "two.png"]
    assert sop.additional_dirs == ["extra"]
    assert sop.cwd == "sub"
    assert sop.output_schema == "schema.json"
    assert sop.output_last == "last.txt"
    assert sop.bypass_hook_trust is True
    assert sop.trust is True
    assert "--strict-config" in cmd.argv
    assert "exec" not in cmd.argv


def test_codex_sop_invalid_options() -> None:
    with pytest.raises(CodexSOPError, match="requires a value"):
        prepare_codex_sop(_command(["codex", "exec", "--model", "p"]), "")
    with pytest.raises(CodexSOPError, match="does not take a value"):
        prepare_codex_sop(_command(["codex", "exec", "--trust=true", "p"]), "")
    with pytest.raises(CodexSOPError, match="unsupported"):
        prepare_codex_sop(_command(["codex", "exec", "--unknown", "p"]), "")


@pytest.fixture
def policy_toml_cases() -> list[tuple[str, str, str, str, str]]:
    return [
        ("replace legacy arrays", "exclude = ['a']\ninclude_only = ['b']\n", "filters = {}\n", "filters = {}\n", ""),
        ("replace filters", "filters = {a = 'include'}\n", "include_only = []\n", "include_only = []\n", ""),
        (
            "merge case insensitive patterns",
            "filters = {A = 'exclude', b = 'include'}\n",
            "filters = {a = 'include'}\n",
            "filters = {a = 'include', b = 'include'}\n",
            "",
        ),
        (
            "preserve distinct Unicode patterns",
            "filters = {'İ' = 'exclude', i = 'include'}\n",
            "filters = {}\n",
            "filters = {'i\u0307' = 'exclude', i = 'include'}\n",
            "",
        ),
        (
            "preserve inherited filters",
            "filters = {a = 'include'}\n",
            "ignore_default_excludes = true\n",
            "filters = {a = 'include'}\nignore_default_excludes = true\n",
            "",
        ),
        (
            "reject duplicates in a layer",
            "filters = {A = 'exclude', a = 'include'}\n",
            "filters = {}\n",
            "",
            "duplicate shell environment filter",
        ),
        ("reject mixed forms in a layer", "filters = {}\nexclude = []\n", "exclude = []\n", "", "cannot mix filters"),
        (
            "reject invalid displaced action",
            "filters = {a = 'unknown'}\n",
            "exclude = []\n",
            "",
            "must be include or exclude",
        ),
        ("reject invalid displaced array", "include_only = [1]\n", "filters = {}\n", "", "must be an array of strings"),
    ]


def test_merge_codex_profile_shell_environment_policy(policy_toml_cases: list[tuple[str, str, str, str, str]]) -> None:
    inherited = "[shell_environment_policy]\ninherit = 'core'\n"
    policy = "shell_environment_policy"
    for name, base_text, profile_text, want_text, want_error in policy_toml_cases:
        base = tomllib.loads(inherited + base_text)
        overlay = tomllib.loads(f"[{policy}]\n" + profile_text)
        if want_error:
            with pytest.raises(CodexSOPError, match=want_error):
                merge_codex_profile_toml(base, overlay)
        else:
            merge_codex_profile_toml(base, overlay)
            assert base == tomllib.loads(inherited + want_text), name


def _git_workspace(root: Path) -> Path:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return root


def test_codex_project_trust_linked_worktree(tmp_path: Path) -> None:
    parent = tmp_path.resolve()
    main = parent / "main"
    worktree = parent / "linked"
    cwd = worktree / "subdir"
    admin = main / ".git" / "worktrees" / "linked"
    admin.mkdir(parents=True)
    (cwd / ".git").mkdir(parents=True)
    (worktree / ".git").write_text("gitdir: ../main/.git/worktrees/linked\n", encoding="utf-8")
    (admin / "gitdir").write_text(str(worktree / ".git") + "\n", encoding="utf-8")
    (admin / "commondir").write_text("../..\n", encoding="utf-8")

    def config(projects: dict[str, object] | None) -> str:
        return json.dumps(
            {
                "config": {"project_root_markers": []},
                "layers": [
                    {
                        "name": {"type": "sessionFlags"},
                        "config": {"projects": {str(worktree): {"trust_level": "trusted"}}},
                    },
                    {"name": {"type": "project"}, "config": {"project_root_markers": []}},
                    {"name": {"type": "user"}, "config": {"projects": projects}},
                ],
            }
        )

    assert codex_project_trust_target(str(cwd), config(None)) == str(main)
    saved: dict[str, object] = {}
    assert codex_project_trust_target(str(cwd), config(saved)) == str(main)
    saved[str(main)] = {"trust_level": "untrusted"}
    with pytest.raises(CodexSOPError, match="marked as untrusted"):
        codex_project_trust_target(str(cwd), config(saved))
    saved[str(worktree)] = {"trust_level": "trusted"}
    assert codex_project_trust_target(str(cwd), config(saved)) == ""
    del saved[str(worktree)]
    (admin / "gitdir").write_text(str(parent / "other" / ".git") + "\n", encoding="utf-8")
    assert codex_project_trust_target(str(cwd), config(saved)) == str(worktree)
    with pytest.raises(CodexSOPError, match="did not return the saved config layers"):
        codex_project_trust_target(str(cwd), json.dumps({}))


def test_codex_sop_named_profile_trust_handshake(tmp_path: Path) -> None:
    workspace = _git_workspace(tmp_path.resolve())
    home = workspace / "codex"
    (home / "sessions").mkdir(parents=True)
    base = "model = 'base'\n[shell_environment_policy]\nexclude = ['FIXTURE']\n"
    (home / "config.toml").write_text(base, encoding="utf-8")
    (home / "review.config.toml").write_text(
        "model = 'review'\n[shell_environment_policy.filters]\nFIXTURE = 'include'\n", encoding="utf-8"
    )
    (home / "sessions" / "fixture.txt").write_text("previous session", encoding="utf-8")

    was_symlink_supported = True
    try:
        os.symlink("probe-target", tmp_path / "probe-link")
    except (OSError, NotImplementedError):
        was_symlink_supported = False
    if not was_symlink_supported:
        pytest.skip("symlinks are not available on this host")
    try:
        (tmp_path / "probe-link").unlink()
    except OSError:
        pass

    cmd = SimpleNamespace(argv=["codex"], environment={"CODEX_HOME": str(home)})
    cleanup = prepare_codex_sop_profile(cmd, str(workspace), "review", True)
    try:
        staged = lookup_env_slice(cmd.environment, "CODEX_HOME")
        assert staged != str(home)
        assert lookup_env_slice(cmd.environment, "CODEX_SQLITE_HOME") == str(home)
        assert Path(staged, "sessions", "fixture.txt").read_text(encoding="utf-8") == "previous session"

        client = CodexSOPClient(
            input=CodexPipeInput(),
            thread={},
            turn={},
            thread_method="thread/start",
            workspace=str(workspace),
            cwd=str(workspace),
            home=str(home),
            config_home=staged,
            profile="review",
            trust=True,
        )
        sent: list[dict[str, object]] = []

        def capture(message: dict[str, object]) -> None:
            sent.append(message)
            client.input.write(json.dumps(message) + "\n")

        client.send = capture  # type: ignore[method-assign]
        client.translate('{"id":1,"result":{}}')
        assert sent[-2]["method"] == "initialized"
        assert sent[-1] == {"id": 4, "method": "config/read", "params": {"cwd": str(workspace), "includeLayers": True}}
        assert client.translate('{"id":4,"result":{"layers":[]}}') == ""
        assert client.err is None
        assert sent[-1]["method"] == "thread/start"
        output = client.translate(
            '{"id":2,"result":{"thread":{"id":"fixture"},'
            '"approvalsReviewer":"user","approvalPolicy":{"granular":{}}}}'
        )
        assert "thread.started" in output
        assert sent[-1]["id"] == 3
        assert sent[-1]["method"] == "turn/start"

        for path in (Path(staged, "config.toml"), home / "review.config.toml"):
            parsed = tomllib.loads(path.read_text(encoding="utf-8"))
            assert parsed["model"] == "review"
            assert parsed["projects"][str(workspace)]["trust_level"] == "trusted"
            assert parsed["shell_environment_policy"]["filters"]["FIXTURE"] == "include"
            assert "exclude" not in parsed["shell_environment_policy"]
        assert (home / "config.toml").read_text(encoding="utf-8") == base
    finally:
        cleanup()


def test_codex_sop_declines_unattended_requests() -> None:
    client = CodexSOPClient(input=CodexPipeInput())
    for line, expected in (
        ('{"id":7,"method":"item/commandExecution/requestApproval"}', {"id": 7, "error": {"code": -32601}}),
        ('{"id":8,"method":"mcpServer/elicitation/request"}', {"id": 8, "result": {"action": "cancel"}}),
    ):
        client.input.drain()
        assert client.translate(line) == ""
        assert client.err is None
        reply = json.loads(client.input.getvalue())
        if "error" in expected:
            assert reply["id"] == expected["id"]
            assert reply["error"]["code"] == expected["error"]["code"]
        else:
            assert reply == expected


def test_codex_seatbelt_restores_exec_jsonl_events() -> None:
    client = CodexSOPClient(thread_id="thread", input=CodexPipeInput())
    cases = [
        (
            (
                '{"method":"item/completed","params":{"threadId":"thread","item":'
                '{"id":"change","type":"fileChange","status":"completed","changes":'
                '[{"path":"note.txt","kind":{"type":"add"},"diff":"raw diff"}]}}}'
            ),
            '"item":{"changes":[{"kind":"add","path":"note.txt"}],"id":"change","status":"completed","type":"file_change"}',
        ),
        (
            (
                '{"method":"item/completed","params":{"threadId":"thread","item":'
                '{"id":"search","type":"webSearch","query":"test","action":'
                '{"type":"openPage","url":"https://example.org"}}}}'
            ),
            '"type":"open_page"',
        ),
        (
            (
                '{"method":"turn/plan/updated","params":{"threadId":"thread","turnId":"turn",'
                '"plan":[{"step":"Prepare","status":"completed"}]}}'
            ),
            '"item":{"id":"turn-plan","items":[{"completed":true,"text":"Prepare"}],"type":"todo_list"}',
        ),
    ]
    for packet, want in cases:
        event = client.translate(packet)
        assert want in event
        assert "raw diff" not in event
    completed = client.finish_plan("turn completed")
    assert '"type":"item.completed"' in completed
    assert completed.endswith("\nturn completed")


def test_new_codex_sop_client_handshake(tmp_path: Path) -> None:
    workspace = _git_workspace(tmp_path.resolve())
    (workspace / "prompt.txt").write_text("hi", encoding="utf-8")
    (workspace / "schema.json").write_text('{"type":"object"}', encoding="utf-8")
    cmd = SimpleNamespace(
        argv=["codex", "app-server", "--stdio"],
        working_dir=str(workspace),
        environment={"CODEX_HOME": str(workspace / "codex")},
        own_process_group=True,
        codex_sop=None,
        provider="codex",
    )
    (workspace / "codex").mkdir()
    sop = prepare_codex_sop(
        _command(
            [
                "codex",
                "exec",
                "--model",
                "gpt-5",
                "--output-schema",
                "schema.json",
                "--output-last-message",
                "last.txt",
                "-i",
                "img.png",
                "hello",
            ]
        ),
        "",
    ).codex_sop
    client = new_codex_sop_client(cmd, sop)
    first = json.loads(client.input.getvalue().decode("utf-8"))
    assert first["id"] == 1 and first["method"] == "initialize"
    assert client.thread["sandbox"] == "danger-full-access"
    assert client.thread["approvalsReviewer"] == "user"
    assert client.thread["model"] == "gpt-5"
    assert client.turn["outputSchema"] == {"type": "object"}
    assert client.turn["input"][0] == {"type": "text", "text": "hello"}
    assert client.turn["input"][1] == {
        "type": "localImage",
        "path": codex_sop_path(str(workspace), "img.png"),
    }
    assert client.output_last == codex_sop_path(str(workspace), "last.txt")
    cleanup = client.cleanup
    if cleanup is not None:
        cleanup()


def test_new_codex_sop_client_rejects_invalid_schema(tmp_path: Path) -> None:
    workspace = _git_workspace(tmp_path.resolve())
    (workspace / "bad.json").write_text("{not json", encoding="utf-8")
    cmd = SimpleNamespace(
        argv=["codex", "app-server"],
        working_dir=str(workspace),
        environment={},
        own_process_group=True,
        codex_sop=None,
        provider="codex",
    )
    sop = prepare_codex_sop(_command(["codex", "exec", "--output-schema", "bad.json", "p"]), "").codex_sop
    with pytest.raises(CodexSOPError, match="invalid Codex output schema JSON"):
        new_codex_sop_client(cmd, sop)