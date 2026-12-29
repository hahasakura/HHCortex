"""Legacy knowledge compatibility tests."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from test_knowledge_helpers import is_app_err_kind

from hhcortex import apperr
from hhcortex.domain import models as dm
from hhcortex.knowledge import legacy_compat as lc


class LegacyMemoryStore:
    def __init__(self) -> None:
        self.settings = dm.KnowledgeSettings()
        self.submissions: dict[str, dm.KnowledgeSubmission] = {}
        self.candidates: list[dm.KnowledgeCandidate] = []
        self.artifacts: dict[tuple[str, str], dm.Artifact] = {}
        self.runs: dict[str, dm.Run] = {}

    def knowledge_settings(self) -> dm.KnowledgeSettings:
        return copy.deepcopy(self.settings)

    def put_knowledge_settings(self, settings: dm.KnowledgeSettings) -> None:
        self.settings = copy.deepcopy(settings)

    def knowledge_submissions(
        self, project_id: str, status: str, limit: int
    ) -> list[dm.KnowledgeSubmission]:
        out: list[dm.KnowledgeSubmission] = []
        for sub in self.submissions.values():
            if project_id and sub.project_id != project_id:
                continue
            if status and sub.status != status:
                continue
            out.append(copy.deepcopy(sub))
            if limit > 0 and len(out) >= limit:
                break
        return out

    def knowledge_submission(
        self, submission_id: str
    ) -> tuple[dm.KnowledgeSubmission, bool]:
        sub = self.submissions.get(submission_id)
        if sub is None:
            return dm.KnowledgeSubmission(), False
        return copy.deepcopy(sub), True

    def knowledge_submission_ids_by_artifact(self, artifact_ids: list[str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for aid in artifact_ids:
            for sub in self.submissions.values():
                if sub.artifact_id == aid:
                    out[aid] = sub.id
                    break
        return out

    def put_knowledge_submission(self, sub: dm.KnowledgeSubmission) -> None:
        self.submissions[sub.id] = copy.deepcopy(sub)

    def delete_knowledge_submission(self, submission_id: str) -> None:
        self.submissions.pop(submission_id, None)

    def knowledge_artifacts(self, project_id: str, limit: int) -> list[dm.KnowledgeCandidate]:
        out = [c for c in self.candidates if not project_id or c.project_id == project_id]
        return out[:limit] if limit > 0 else out

    def artifact(self, run_id: str, artifact_id: str) -> Any:
        return self.artifacts.get((run_id, artifact_id))

    def run_header(self, run_id: str) -> Any:
        return self.runs.get(run_id)


class FakeLegacyClient:
    def __init__(self) -> None:
        self.written: list[tuple[str, str, str]] = []
        self.sources = [
            lc.LegacySource(id="src-eng", name="研发文档", status="ready", doc_count=10),
            lc.LegacySource(id="src-sec", name="安全规范", status="ready", doc_count=2),
        ]

    def list_sources(self, ctx=None):
        return self.sources

    def search(self, ctx, query, sources):
        return lc.LegacySearchResult(
            query=query,
            mode="hybrid",
            results=[
                lc.LegacySearchHit(
                    source="src-eng",
                    path="guides/api.md",
                    title="API 规范",
                    start_line=1,
                    end_line=20,
                    snippet="Bearer auth",
                    score=0.9,
                )
            ],
        )

    def fetch(self, ctx, source, doc_path, start, end):
        return lc.LegacyDocument(
            source=source,
            path=doc_path,
            start_line=start,
            end_line=end,
            line_count=2,
            lines=[
                lc.LegacyLine(number=1, text="# API"),
                lc.LegacyLine(number=2, text="Details"),
            ],
        )

    def write_document(self, ctx, source, doc_path, content):
        self.written.append((source, doc_path, content))
        return lc.LegacyWriteResult(source=source, path=doc_path, commit="abc123")


def test_legacy_pure_helpers_parse_distilled_paths_and_scope():
    parsed = lc.parse_distilled(
        "---\r\ntitle: 'My Title'\r\nignored-line\r\nsource: kb1\r\npath: a/b.md\r\n---\r\n\r\nBody"
    )
    assert (parsed.title, parsed.source, parsed.path, parsed.body) == (
        "My Title",
        "kb1",
        "a/b.md",
        "Body",
    )
    unclosed = lc.parse_distilled("---\ntitle: Unclosed\n# Fallback Heading\nText")
    assert unclosed.title == "Fallback Heading"

    cases = [
        ("guides\\deploy guide.md", "guides/deploy-guide.md", True),
        ("../../etc/passwd.md", "etc/passwd.md", True),
        ("", "", False),
        (".", "", False),
        ("guides/readme.txt", "", False),
    ]
    for raw, want, ok in cases:
        assert lc.normalize_doc_path(raw) == (want, ok)

    got, err = lc.legacy_scope_sources(None, ["a", " a "])
    assert err is None and got == ["a"]
    got, err = lc.legacy_scope_sources(["a", "b"], None)
    assert err is None and got == ["a", "b"]
    with pytest.raises(ValueError):
        lc.legacy_scope_sources(["a"], ["b"])
    assert lc.legacy_source_allowed(None, "anything")
    assert not lc.legacy_source_allowed(["a"], "b")
    assert lc.clip_legacy("  hello world  ", 5) == "hello…"


async def test_legacy_settings_validation_and_token_policy():
    store = LegacyMemoryStore()
    svc = lc.LegacyService(store, new_id=lambda: "1")
    assert not (await svc.settings()).enabled

    for bad_url in (
        "ftp://kb.example.com/mcp",
        "http://",
        "http://169.254.169.254/mcp",
        "http://100.100.100.200/mcp",
    ):
        with pytest.raises(apperr.AppError) as exc:
            await svc.update_settings(
                lc.LegacySettingsInput(enabled=True, url=bad_url, token="tok"), "alice"
            )
        assert is_app_err_kind(exc.value, apperr.Kind.INVALID), bad_url

    with pytest.raises(apperr.AppError) as exc:
        await svc.update_settings(
            lc.LegacySettingsInput(enabled=True, url="https://kb.example.com/mcp"), "alice"
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)

    saved = await svc.update_settings(
        lc.LegacySettingsInput(
            enabled=True,
            url="https://kb.example.com/mcp",
            token="Bearer legacy-secret-1",
            write_enabled=True,
            default_sources=[" src-a ", "src-a", ""],
            project_sources={" proj-1 ": ["src-b", " src-b "], "   ": ["ignored"]},
        ),
        "alice",
    )
    assert saved.token == "legacy-secret-1" and saved.updated_by == "alice"
    assert len(saved.default_sources) == 1 and len(saved.project_sources) == 1

    updated = await svc.update_settings(
        lc.LegacySettingsInput(enabled=True, url="https://kb.example.com/mcp"), "bob"
    )
    assert updated.token == "legacy-secret-1"

    with pytest.raises(apperr.AppError) as exc:
        await svc.update_settings(
            lc.LegacySettingsInput(
                enabled=True, url="https://kb.example.com/mcp", clear_token=True
            ),
            "bob",
        )
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    cleared = await svc.update_settings(
        lc.LegacySettingsInput(enabled=False, url="https://kb.example.com/mcp", clear_token=True),
        "bob",
    )
    assert cleared.token == ""


async def test_legacy_check_sources_search_document_and_publish_flow():
    store = LegacyMemoryStore()
    svc = lc.LegacyService(store, new_id=lambda: "1")
    settings = await svc.update_settings(
        lc.LegacySettingsInput(
            enabled=True,
            url="https://kb.example.com/mcp",
            token="legacy-token",
            write_enabled=True,
            default_sources=["src-eng"],
        ),
        "alice",
    )
    assert settings.enabled

    fake = FakeLegacyClient()
    svc.dial = lambda _settings: fake

    checked = await svc.check(None)
    assert checked.ok and len(checked.sources) == 2

    views = await svc.sources(None, "proj-1")
    assert [v.id for v in views] == ["src-eng", "src-sec"]

    output = await svc.search(None, "proj-1", "Bearer auth", ["src-eng"])
    assert output.result.query == "Bearer auth" and output.sources == ["src-eng"]
    assert len(output.result.results) == 1
    assert output.result.results[0].path == "guides/api.md"

    doc = await svc.document(None, "proj-1", "src-eng", "guides/api.md", 1, 2)
    assert doc.line_count == 2 and doc.lines[0].text == "# API"

    submitted = await svc.submit(
        lc.LegacySubmissionInput(
            project_id="proj-1",
            title="API Guide",
            source="src-eng",
            path="guides/api.md",
            content="Body text",
        ),
        "alice",
    )
    assert submitted.id.startswith("kbs-")
    assert submitted.status == lc.KnowledgeSubmissionPending

    rejected = await svc.reject(submitted.id, "need updates", "bob")
    assert rejected.status == lc.KnowledgeSubmissionRejected

    edited = await svc.edit(
        submitted.id,
        lc.LegacySubmissionEdit(
            title="API Guide v2",
            source="src-eng",
            path="guides\\api-v2.md",
            content="Updated",
            review_note="fixed",
        ),
    )
    assert edited.status == lc.KnowledgeSubmissionPending

    published = await svc.publish(None, submitted.id, "bob")
    assert published.status == lc.KnowledgeSubmissionPublished
    assert published.commit == "abc123"
    assert published.path == "guides/api-v2.md"
    assert fake.written and fake.written[0][0] == "src-eng"

    with pytest.raises(apperr.AppError) as exc:
        await svc.delete(submitted.id)
    assert is_app_err_kind(exc.value, apperr.Kind.CONFLICT)

    listed = await svc.submissions("proj-1", "")
    assert [x.id for x in listed] == [submitted.id]

    # write failure surfaces Upstream and records the error.
    pending = await svc.submit(
        lc.LegacySubmissionInput(
            project_id="proj-1", source="src-eng", path="guides/fail.md", content="body"
        ),
        "alice",
    )

    def fail_dial(_settings):
        class FailClient:
            def write_document(self, ctx, source, doc_path, content):
                raise RuntimeError("boom")

        return FailClient()

    svc.dial = fail_dial
    with pytest.raises(apperr.AppError) as exc:
        await svc.publish(None, pending.id, "bob")
    assert is_app_err_kind(exc.value, apperr.Kind.UPSTREAM)
    stored = await svc.submission(pending.id)
    assert "boom" in stored.error
    await svc.delete(pending.id)
    with pytest.raises(apperr.AppError) as exc:
        await svc.submission(pending.id)
    assert is_app_err_kind(exc.value, apperr.Kind.NOT_FOUND)


async def test_legacy_publish_guards():
    store = LegacyMemoryStore()
    svc = lc.LegacyService(store, new_id=lambda: "9")
    item = await svc.submit(
        lc.LegacySubmissionInput(
            project_id="proj-1", source="src-eng", path="guides/a.md", content="body"
        ),
        "alice",
    )
    with pytest.raises(apperr.AppError) as exc:
        await svc.publish(None, item.id, "alice")
    assert is_app_err_kind(exc.value, apperr.Kind.UNAVAILABLE)

    store.settings = dm.KnowledgeSettings(
        enabled=True, url="https://kb.example.com/mcp", token="tok", write_enabled=False
    )
    with pytest.raises(apperr.AppError) as exc:
        await svc.publish(None, item.id, "alice")
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)

    # Invalid path rejected before calling upstream.
    store.settings.write_enabled = True
    item.path = "guides/readme.txt"
    store.put_knowledge_submission(item)
    svc.dial = lambda _s: FakeLegacyClient()
    with pytest.raises(apperr.AppError) as exc:
        await svc.publish(None, item.id, "alice")
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)