"""Covers version extraction from provider output, discarding oversized probe
output, immediate package metadata reporting, and isolated HOME/environment
for host CLI version probes.

Overlap notes:
- Version-output table and executable package-metadata cases overlap ``test_runtime_agentcli_install.py``; this file keeps the table verbatim and the symlinked-package immediate-report scenario.
- Isolated-home/environment probe checks add ``--version`` argument, stripped secrets and ``HOME == TMPDIR == cwd`` assertions.

Platform adaptations:
- The oversized-output fixture is a Python subprocess printing > 8 KiB instead
  of a POSIX ``sh``/``head`` pipeline so it runs on win32.
- The isolated probe fixture is a POSIX shell script on POSIX hosts; on win32
  it is a ``.cmd`` launcher running a Python script with the same checks
  (argument, stripped secrets, HOME/TMPDIR/cwd equality), because extensionless
  shell scripts cannot be executed directly on Windows.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from hhcortex.runtime import cli_version


def _require_symlinks(tmp_path: Path) -> None:
    probe = tmp_path / "symlink-probe"
    try:
        os.symlink("probe-target", probe)
    except OSError:
        pytest.skip("symlinks are not available")


def test_cli_version_from_output() -> None:
    cases = [
        ("codebuddy", "2.185.0\n", "2.185.0"),
        ("codex", "codex-cli 0.163.0\n", "0.163.0"),
        ("claude-code", "2.1.326 (Claude Code)\n", "2.1.326"),
        ("opencode", "1.19.6\n", "1.19.6"),
        ("cursor", "2026.11.13-eacade1\n", "2026.11.13-eacade1"),
        ("agy", "1.5.13\n", "1.5.13"),
        ("kimi", "2.7.1\n", "2.7.1"),
        ("pi", "1.5.2\n", "1.5.2"),
        ("dsh", "0.2.2-rc.1+build\n", "0.2.2-rc.1+build"),
        ("zcode", "0.17.1\n", "0.17.1"),
        ("zcode", "ZCode CLI v0.17.1\n", "0.17.1"),
        ("zcode", "Node 20.20.2\nUpgrade available: 0.17.1\n", ""),
    ]
    for provider, output, want in cases:
        assert cli_version.cli_version_from_output(provider, output) == want


async def test_cli_version_probe_discards_oversized_process_output() -> None:
    out = await asyncio.wait_for(
        cli_version.run_cli_version_probe(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('1.2.3\\n'); sys.stdout.write('x' * 50000)",
            ],
            timeout=4.0,
        ),
        timeout=5.0,
    )
    assert out == ""


async def test_observe_cli_version_uses_executable_package_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_symlinks(tmp_path)
    pkg = tmp_path / "pkg"
    binary = pkg / "bin" / "dsh"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"#!/bin/sh\nexit 1\n")
    if os.name != "nt":
        os.chmod(binary, 0o700)
    (pkg / "package.json").write_text(
        '{"name":"@deepseek-ai/dsh","version":"0.2.2-rc.1"}', encoding="utf-8"
    )
    link = tmp_path / "dsh-link"
    try:
        os.symlink(binary, link)
    except OSError:
        pytest.skip("symlinks are not available")
    monkeypatch.delenv("AGENTFLOW_MANAGED_CLI_ROOT", raising=False)
    metadata: list[tuple[str, str]] = []
    cancel = cli_version.observe_cli_version(
        None,
        None,
        "dsh",
        str(link),
        lambda version, source: metadata.append((version, source)),
    )
    try:
        assert metadata == [("0.2.2-rc.1", "package_metadata")]
    finally:
        cancel()
        await asyncio.sleep(0)


async def test_observe_cli_version_uses_isolated_home_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROBE_FIXTURE_SECRET", "only-for-the-normal-process")
    if os.name == "nt":
        probe = tmp_path / "codebuddy_probe.py"
        probe.write_text(
            "import os, sys\n"
            "if sys.argv[1:] != ['--version']:\n"
            "    sys.exit(1)\n"
            "if os.environ.get('CODEBUDDY_API_KEY', '') or os.environ.get('PROBE_FIXTURE_SECRET', ''):\n"
            "    sys.exit(2)\n"
            "home = os.environ.get('HOME', '')\n"
            "if not home or os.environ.get('TMPDIR') != home:\n"
            "    sys.exit(3)\n"
            "try:\n"
            "    cwd = os.path.normcase(os.path.realpath(os.getcwd()))\n"
            "    target = os.path.normcase(os.path.realpath(home))\n"
            "except OSError:\n"
            "    sys.exit(3)\n"
            "if cwd != target:\n"
            "    sys.exit(3)\n"
            "sys.stdout.write('Node.js 20.20.2\\nCodeBuddy v2.185.0-beta.1+fixture\\n')\n",
            encoding="utf-8",
        )
        binary = tmp_path / "codebuddy.cmd"
        binary.write_bytes(
            f'@echo off\r\n"{sys.executable}" "{probe}" %*\r\n'.encode()
        )
    else:
        binary = tmp_path / "codebuddy"
        script = (
            "#!/bin/sh\n"
            'test "$1" = "--version" || exit 1\n'
            'test -z "${CODEBUDDY_API_KEY:-}${PROBE_FIXTURE_SECRET:-}" || exit 2\n'
            'test "$HOME" = "$TMPDIR" && test . -ef "$HOME" || exit 3\n'
            "printf 'Node.js 20.20.2\\nCodeBuddy v2.185.0-beta.1+fixture\\n'\n"
        )
        binary.write_text(script, encoding="utf-8")
        binary.chmod(0o700)

    seen: list[tuple[str, str]] = []
    done = asyncio.Event()

    def report(version: str, source: str) -> None:
        seen.append((version, source))
        done.set()

    cancel = cli_version.observe_cli_version(
        None, None, "codebuddy", str(binary), report
    )
    try:
        await asyncio.wait_for(done.wait(), timeout=10.0)
    finally:
        cancel()
        await asyncio.sleep(0)
    assert seen == [("2.185.0-beta.1+fixture", "version_probe")]
