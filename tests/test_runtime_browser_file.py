"""Workspace file preview tests."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.models import BrowserRequest
from hhcortex.runtime import browser_devserver, browser_file
from hhcortex.runtime.browser import BrowserEndpoint
from hhcortex.runtime.browser_file import (
    DEV_SERVER_BODY_LIMIT,
    WORKSPACE_FILE_DIRECTORY,
    WORKSPACE_FILE_MISSING,
    WORKSPACE_FILE_NO_INDEX_HTML,
    WORKSPACE_FILE_OK,
    WORKSPACE_FILE_OUTSIDE,
    WORKSPACE_FILE_SCRIPT,
    WORKSPACE_FILE_TOO_LARGE,
    handle_workspace_file,
    serve_workspace_file,
)
from hhcortex.runtime.browser_view import handle_browser


def _workspace_file_tree(tmp_path: Path) -> tuple[Path, bool]:
    base = tmp_path / "base"
    root = base / "ws"
    files = {
        "ws/demo.html": "<h1>demo</h1>",
        "ws/site/index.html": "<p>site</p>",
        "ws/site/app.js": "console.log(1)",
        "ws/empty/.keep": "",
        "ws/big.txt": "x" * 64,
        "secret.txt": "secret",
    }
    for name, body in files.items():
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    link_ok = True
    try:
        os.symlink(base / "secret.txt", root / "leak.txt")
    except (OSError, NotImplementedError):
        link_ok = False
    return root, link_ok


def _cases(link_ok: bool) -> list[tuple[str, int, str]]:
    cases = [
        ("/demo.html", WORKSPACE_FILE_OK, "<h1>demo</h1>"),
        ("/site/", WORKSPACE_FILE_OK, "<p>site</p>"),
        ("/site/app.js", WORKSPACE_FILE_OK, "console.log(1)"),
        ("/site", WORKSPACE_FILE_DIRECTORY, ""),
        ("/empty/", WORKSPACE_FILE_NO_INDEX_HTML, ""),
        ("/missing.html", WORKSPACE_FILE_MISSING, ""),
        ("/../secret.txt", WORKSPACE_FILE_OUTSIDE, ""),
        ("/big.txt", WORKSPACE_FILE_TOO_LARGE, ""),
    ]
    if link_ok:
        cases.insert(6, ("/leak.txt", WORKSPACE_FILE_OUTSIDE, ""))
    return cases


def test_serve_workspace_file_stays_in_the_workspace(tmp_path: Path) -> None:
    root, link_ok = _workspace_file_tree(tmp_path)
    for rel, want_code, want_body in _cases(link_ok):
        body, code = serve_workspace_file(str(root), str(root) + rel, 32)
        assert code == want_code, rel
        assert bytes(body).decode("utf-8") == want_body, rel


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("node") is None,
    reason="sidecar script containment check expects POSIX paths and node",
)
def test_workspace_file_script_matches_host_reader(tmp_path: Path) -> None:
    root, link_ok = _workspace_file_tree(tmp_path)
    for rel, want_code, want_body in _cases(link_ok):
        result = subprocess.run(
            ["node", "-e", WORKSPACE_FILE_SCRIPT, str(root), str(root) + rel, "32"],
            capture_output=True,
            check=False,
        )
        assert result.returncode == want_code, rel
        if want_code == 0:
            assert result.stdout.decode("utf-8") == want_body, rel


async def test_handle_workspace_file_responses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root, link_ok = _workspace_file_tree(tmp_path)
    monkeypatch.setattr(
        browser_devserver,
        "DEV_SERVER_LOOKUP",
        lambda ctx, run_id: (BrowserEndpoint(kind="docker", container="sidecar"), True),
    )
    seen: list[str] = []

    async def exec_file(ctx: Any, container: str, file: str) -> tuple[bytes, int, None]:
        del ctx
        seen.append(container + " " + file)
        body, code = serve_workspace_file(
            str(root),
            str(root) + file[len("/workspace") :],
            32,
        )
        return body, code, None

    monkeypatch.setattr(browser_file, "WORKSPACE_FILE_EXEC", exec_file)

    async def get(file: str) -> Any:
        state, err = await handle_browser(
            None,
            "file-run",
            BrowserRequest(operation="file", file=file),
        )
        assert err is None, file
        return state

    cases = [
        ("/workspace/demo.html", "text/html; charset=utf-8", 200),
        ("/workspace/site/", "text/html; charset=utf-8", 200),
        ("/workspace/site/app.js", "text/javascript; charset=utf-8", 200),
        ("/workspace/site", "", 301),
        ("/workspace/missing.html", "text/plain; charset=utf-8", 404),
    ]
    if link_ok:
        cases.append(("/workspace/leak.txt", "text/plain; charset=utf-8", 403))
    for file, content_type, status in cases:
        state = await get(file)
        assert state.http is not None and state.http.status == status, file
        got_type = "".join(state.http.header.get("Content-Type", []))
        assert got_type == content_type, file
    too_large = await get("/workspace/big.txt")
    assert too_large.http is None
    assert f"{DEV_SERVER_BODY_LIMIT >> 20} MB" in too_large.reason
    assert seen and seen[0] == "sidecar /workspace/demo.html"

    _, err = await handle_browser(
        None,
        "file-run",
        BrowserRequest(operation="file", file="relative.html"),
    )
    assert err is not None

    if sys.platform != "win32":
        monkeypatch.setattr(
            browser_devserver,
            "DEV_SERVER_LOOKUP",
            lambda ctx, run_id: (BrowserEndpoint(kind="local", workspace=str(root)), True),
        )
        state = await get(str(root) + "/site/")
        assert state.http is not None
        assert bytes(state.http.body) == b"<p>site</p>"

    monkeypatch.setattr(
        browser_devserver,
        "DEV_SERVER_LOOKUP",
        lambda ctx, run_id: (BrowserEndpoint(), False),
    )
    state = await get("/workspace/demo.html")
    assert not state.available and state.http is None


async def test_handle_workspace_file_missing_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        browser_devserver,
        "DEV_SERVER_LOOKUP",
        lambda ctx, run_id: (BrowserEndpoint(kind="local"), True),
    )
    state, err = await handle_workspace_file(None, "file-run", "/index.html")
    assert err is None
    assert state.available
    assert state.reason == "无法确定 Agent 浏览器的工作区目录"