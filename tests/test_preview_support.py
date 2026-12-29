"""Shared fixtures and fakes for the preview tests."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import tempfile
from dataclasses import dataclass
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.preview import Config, Limits, Service, archive_dir

DEFAULT_TEST_CFG = Config(
    public_scheme="https",
    public_host="preview.example",
    max_files=20,
    max_compressed=1 << 20,
    max_expanded=1 << 20,
    default_retention=3600.0,
    finalization_timeout=60.0,
    session_ttl=60.0,
)


class CaseHeaders:
    def __init__(self, values: dict[str, str] | None = None) -> None:
        self._data: dict[str, tuple[str, str]] = {}
        for key, value in (values or {}).items():
            self[key] = value

    def __setitem__(self, key: str, value: str) -> None:
        self._data[key.lower()] = (key, value)

    def set(self, key: str, value: str) -> None:
        self[key] = value

    def get(self, key: str, default=None):
        pair = self._data.get(key.lower())
        if pair is None:
            return default
        return pair[1]

    def items(self):
        return list(self._data.values())

    def __contains__(self, key: str) -> bool:
        return key.lower() in self._data


class FakeRequest:
    def __init__(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        host: str | None = None,
        scope_path: str | None = None,
    ) -> None:
        parts = urlsplit(url)
        self.method = method.upper()
        path = unquote(parts.path or "/")
        self.url = SimpleNamespace(
            scheme=parts.scheme,
            netloc=parts.netloc,
            path=path,
            query=parts.query,
        )
        self.headers = CaseHeaders(headers)
        self.host = host if host is not None else parts.netloc
        if host is not None:
            self.headers["Host"] = host
        self.scheme = parts.scheme
        self.scope = {"path": scope_path if scope_path is not None else path}


class CanceledContext:
    def cancelled(self) -> bool:
        return True


@dataclass
class RaisingReader:
    message: str = "read failure"

    def read(self, _size: int = -1) -> bytes:
        raise RuntimeError(self.message)


class FakeContext:
    def __init__(self, cancelled: bool = False) -> None:
        self._cancelled = cancelled

    def cancelled(self) -> bool:
        return self._cancelled


class PreviewRepoFacade:
    """Expose PreviewsRepo methods plus Run lookup on the same object."""

    def __init__(self, store: repo.MysqlStore) -> None:
        self.store = store

    def __getattr__(self, name: str):
        previews = self.store.previews
        if hasattr(previews, name):
            return getattr(previews, name)
        return getattr(self.store.runs, name)

    async def put_run(self, run) -> None:
        await self.store.runs.put_run(run)

    async def run(self, run_id: str):
        return await self.store.runs.run(run_id)


class PreviewHost:
    def __init__(self) -> None:
        self.workspace = ""
        self.facts = models.RunnerWorkspaceFacts()
        self.facts_ok = False
        self.queued: list[models.RunnerPreviewArchiveSpec] = []
        self.released: list[str] = []
        self.cancelled: list[str] = []
        self.events: list[str] = []
        self.queue_err: Exception | None = None

    def run_workspace(self, _run_id: str) -> str:
        return self.workspace

    def run_workspace_facts(self, _run_id: str):
        return self.facts, self.facts_ok

    def queue_preview_archive(self, _run, spec: models.RunnerPreviewArchiveSpec) -> None:
        self.queued.append(spec)
        if self.queue_err is not None:
            raise self.queue_err

    def cancel_preview_archive(self, run_id: str) -> None:
        self.cancelled.append(run_id)

    def release_workspace(self, run_id: str) -> None:
        self.released.append(run_id)

    def append_run_event(self, _run_id: str, typ: str, _message: str) -> None:
        self.events.append(typ)


@contextlib.asynccontextmanager
async def preview_service(cfg: Config | None = None, *, with_store: bool = True):
    st = await repo.open_test()
    try:
        facade = PreviewRepoFacade(st)
        if cfg is None:
            cfg = Config(
                public_scheme=DEFAULT_TEST_CFG.public_scheme,
                public_host=DEFAULT_TEST_CFG.public_host,
                max_files=DEFAULT_TEST_CFG.max_files,
                max_compressed=DEFAULT_TEST_CFG.max_compressed,
                max_expanded=DEFAULT_TEST_CFG.max_expanded,
                default_retention=DEFAULT_TEST_CFG.default_retention,
                finalization_timeout=DEFAULT_TEST_CFG.finalization_timeout,
                session_ttl=DEFAULT_TEST_CFG.session_ttl,
            )
        svc = Service(facade, None if with_store else object(), cfg)
        yield svc, st
    finally:
        await st.close()


def write_fixture(workspace: str, rel: str, content: str | bytes) -> None:
    full = os.path.join(workspace, *rel.split("/"))
    os.makedirs(os.path.dirname(full), mode=0o755, exist_ok=True)
    if isinstance(content, bytes):
        with open(full, "wb") as handle:
            handle.write(content)
        return
    with open(full, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)


def archive_of(limits: Limits, files: dict[str, str | bytes]) -> bytes:
    workspace = tempfile.mkdtemp(prefix="preview-test-")
    try:
        for name, body in files.items():
            write_fixture(workspace, "dist/" + name, body)
        out = io.BytesIO()
        archive_dir(workspace, "dist", "index.html", limits, out)
        return out.getvalue()
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def event_types(host: PreviewHost) -> list[str]:
    return list(host.events)


def run_with_preview(run_id: str, **contract_kwargs) -> models.Run:
    return models.Run(
        id=run_id,
        workflow_snapshot=models.WorkflowDefinition(preview=models.PreviewContract(**contract_kwargs)),
    )


__all__ = [
    "DEFAULT_TEST_CFG",
    "CanceledContext",
    "CaseHeaders",
    "FakeContext",
    "FakeRequest",
    "PreviewHost",
    "PreviewRepoFacade",
    "RaisingReader",
    "archive_of",
    "constants",
    "event_types",
    "preview_service",
    "run_with_preview",
    "write_fixture",
]