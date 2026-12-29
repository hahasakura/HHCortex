"""Legacy knowledge settings and review-queue compatibility tests."""

from __future__ import annotations

import datetime as dt

import pytest

from hhcortex import repo
from hhcortex.domain import models
from hhcortex.domain.constants import (
    KnowledgeSubmissionPending,
    KnowledgeSubmissionPublished,
)


async def test_knowledge_settings_round_trip_hides_token() -> None:
    st = await repo.open_test()
    try:
        knowledge = st.knowledge
        assert await knowledge.knowledge_settings() == models.KnowledgeSettings()

        await knowledge.put_knowledge_settings(
            models.KnowledgeSettings(
                enabled=True,
                url=" https://kb.example.test ",
                token="  secret-token  ",
                token_configured=True,
                write_enabled=True,
                default_sources=["src-a"],
                project_sources={"p": ["src-p"]},
                updated_by="admin",
            )
        )
        loaded = await knowledge.knowledge_settings()
        assert loaded.enabled
        assert loaded.url == " https://kb.example.test "
        assert loaded.token == "secret-token"
        assert loaded.token_configured
        assert loaded.write_enabled
        assert loaded.default_sources == ["src-a"]
        assert loaded.project_sources == {"p": ["src-p"]}
        assert loaded.updated_by == "admin"
        assert loaded.updated_at is not None and loaded.updated_at.year > 1

        # Saving without a token clears the stored token while replacing the
        # remaining settings.
        await knowledge.put_knowledge_settings(
            models.KnowledgeSettings(enabled=False, url="https://other.test")
        )
        cleared = await knowledge.knowledge_settings()
        assert not cleared.enabled
        assert cleared.url == "https://other.test"
        assert cleared.token == ""
        assert not cleared.token_configured
        assert cleared.default_sources == []
        assert cleared.project_sources == {}
    finally:
        await st.close()


async def test_knowledge_submissions_filter_order_and_omit_content() -> None:
    st = await repo.open_test()
    try:
        knowledge = st.knowledge
        created = dt.datetime(2026, 1, 1, 0, 0, 0)
        await knowledge.put_knowledge_submission(
            models.KnowledgeSubmission(
                id="sub-a",
                project_id="p1",
                run_id="run-a",
                artifact_id="art-a",
                title="First",
                content="# full content",
                created_at=created,
            )
        )
        first, found = await knowledge.knowledge_submission("sub-a")
        assert found
        assert first.status == KnowledgeSubmissionPending
        assert first.content == "# full content"
        assert first.created_at == created
        assert first.updated_at is not None

        await knowledge.put_knowledge_submission(
            models.KnowledgeSubmission(
                id="sub-b",
                project_id="p2",
                run_id="run-b",
                artifact_id="art-b",
                title="Second",
                status=KnowledgeSubmissionPublished,
            )
        )
        await knowledge.put_knowledge_submission(
            models.KnowledgeSubmission(
                id="sub-c",
                project_id="p1",
                artifact_id="art-c",
                title="Third",
            )
        )

        listed = await knowledge.knowledge_submissions("", "", 0)
        assert {item.id for item in listed} == {"sub-a", "sub-b", "sub-c"}
        assert all(item.content == "" for item in listed)
        # Newest first by updated_at.
        assert listed[0].id == "sub-c"

        by_project = await knowledge.knowledge_submissions(" p1 ", "", 10)
        assert {item.id for item in by_project} == {"sub-a", "sub-c"}
        by_status = await knowledge.knowledge_submissions("", "published", 10)
        assert [item.id for item in by_status] == ["sub-b"]
        limited = await knowledge.knowledge_submissions("", "", 1)
        assert len(limited) == 1

        ids = await knowledge.knowledge_submission_ids_by_artifact(
            ["art-a", "art-b", "missing"]
        )
        assert ids == {"art-a": "sub-a", "art-b": "sub-b"}
        assert await knowledge.knowledge_submission_ids_by_artifact([]) == {}

        # Upsert keeps the original created_at and updates the mutable fields.
        await knowledge.put_knowledge_submission(
            models.KnowledgeSubmission(
                id="sub-a",
                project_id="p1",
                title="First edited",
                status=KnowledgeSubmissionPublished,
                content="updated content",
                created_at=created,
            )
        )
        updated, found = await knowledge.knowledge_submission("sub-a")
        assert found
        assert updated.title == "First edited"
        assert updated.status == KnowledgeSubmissionPublished
        assert updated.content == "updated content"
        assert updated.created_at == created

        missing, found = await knowledge.knowledge_submission("missing")
        assert not found and missing.id == ""

        await knowledge.delete_knowledge_submission("sub-b")
        assert not (await knowledge.knowledge_submission("sub-b"))[1]
        with pytest.raises(repo.RecordNotFoundError):
            await knowledge.delete_knowledge_submission("sub-b")
        with pytest.raises(ValueError, match="knowledge submission id is required"):
            await knowledge.put_knowledge_submission(
                models.KnowledgeSubmission(project_id="p1")
            )
    finally:
        await st.close()
