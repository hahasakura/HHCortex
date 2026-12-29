"""MCP batch-save guard tests."""

from __future__ import annotations

import pytest

from hhcortex import repo
from hhcortex.domain import assets, models
from hhcortex.domain.mcp_masking import public_mcp_server
from hhcortex.repo.mcp_batch import MCPServerChange


async def test_save_mcp_servers_rejects_stale_create_and_rolls_back_batch() -> None:
    st = await repo.open_test()
    try:
        original = models.MCPServerDefinition(
            id="personal-mcp",
            name="Personal",
            scope="personal",
            owner_user_id=1,
            transport="http",
            url="https://example.test/mcp",
        )
        saved = await st.catalog.save_mcp_servers([MCPServerChange(definition=original)])
        assert [item.id for item in saved] == ["personal-mcp"]

        new_server = models.MCPServerDefinition.from_wire(original.to_wire())
        new_server.id = "another-mcp"
        with pytest.raises(repo.MCPServerChangedError):
            await st.catalog.save_mcp_servers(
                [
                    MCPServerChange(definition=new_server),
                    MCPServerChange(definition=original),
                ]
            )
        assert await st.catalog.mcp_server(new_server.id) is None

        edited = models.MCPServerDefinition.from_wire(original.to_wire())
        edited.name = "Updated personal"
        await st.catalog.save_mcp_servers(
            [MCPServerChange(definition=edited, previous=original)]
        )
        stored = await st.catalog.mcp_server(original.id)
        assert stored is not None
        assert stored.owner_user_id == original.owner_user_id
        assert stored.name == "Updated personal"
    finally:
        await st.close()


async def test_save_mcp_servers_rejects_duplicate_row_in_batch() -> None:
    st = await repo.open_test()
    try:
        original = models.MCPServerDefinition(
            id="dup-row-mcp",
            name="Original",
            scope="personal",
            owner_user_id=2,
            transport="http",
            url="https://example.test/original",
        )
        await st.catalog.save_mcp_servers([MCPServerChange(definition=original)])
        first_update = models.MCPServerDefinition.from_wire(original.to_wire())
        first_update.name = "First Update"
        first_update.url = "https://example.test/first"
        second_update = models.MCPServerDefinition.from_wire(original.to_wire())
        second_update.name = "Second Update"
        second_update.url = "https://example.test/second"
        with pytest.raises(repo.MCPImportDuplicateIDError):
            await st.catalog.save_mcp_servers(
                [
                    MCPServerChange(definition=first_update, previous=original),
                    MCPServerChange(definition=second_update, previous=original),
                ]
            )
        stored = await st.catalog.mcp_server(original.id)
        assert stored is not None
        assert stored.name == "Original"
        assert stored.url == original.url

        # Two fresh creates sharing one id collide on the primary key.
        twin = models.MCPServerDefinition(
            id="fresh-mcp",
            name="Fresh",
            scope="personal",
            owner_user_id=2,
            transport="http",
            url="https://example.test/fresh",
        )
        with pytest.raises(repo.MCPImportDuplicateIDError):
            await st.catalog.save_mcp_servers(
                [
                    MCPServerChange(definition=twin),
                    MCPServerChange(
                        definition=models.MCPServerDefinition.from_wire(twin.to_wire())
                    ),
                ]
            )
        assert await st.catalog.mcp_server("fresh-mcp") is None
    finally:
        await st.close()


async def test_save_mcp_servers_checks_identity_and_restores_masked_secrets() -> None:
    st = await repo.open_test()
    try:
        original = models.MCPServerDefinition(
            id="masked-mcp",
            name="Masked",
            scope="personal",
            owner_user_id=5,
            transport="http",
            url="https://example.test/mcp",
            headers={"Authorization": "Bearer secret-token", "X-Ref": "${secret:TOKEN}"},
            environment={"API_KEY": "plain-secret"},
        )
        await st.catalog.save_mcp_servers([MCPServerChange(definition=original)])
        stored = await st.catalog.mcp_server(original.id)
        assert stored is not None
        assert stored.headers["Authorization"] == "Bearer secret-token"
        assert stored.environment["API_KEY"] == "plain-secret"

        # The API returns masked values; saving that payload back keeps the
        # stored secrets while accepting real edits.
        masked = public_mcp_server(stored)
        assert masked.headers["Authorization"] == "******"
        assert masked.headers["X-Ref"] == "${secret:TOKEN}"
        assert masked.environment["API_KEY"] == "******"
        masked.name = "Masked Edited"
        masked.headers["X-New"] = "value"
        masked.environment["API_KEY"] = "new-secret"
        await st.catalog.save_mcp_servers(
            [MCPServerChange(definition=masked, previous=stored)]
        )
        updated = await st.catalog.mcp_server(original.id)
        assert updated is not None
        assert updated.name == "Masked Edited"
        assert updated.headers["Authorization"] == "Bearer secret-token"
        assert updated.headers["X-New"] == "value"
        assert updated.environment["API_KEY"] == "new-secret"

        # A previous definition that no longer matches the stored scope/owner
        # is rejected as stale.
        stale_previous = models.MCPServerDefinition.from_wire(updated.to_wire())
        stale_previous.owner_user_id = 6
        renamed = models.MCPServerDefinition.from_wire(updated.to_wire())
        renamed.name = "Nope"
        with pytest.raises(repo.MCPServerChangedError):
            await st.catalog.save_mcp_servers(
                [MCPServerChange(definition=renamed, previous=stale_previous)]
            )
        still = await st.catalog.mcp_server(original.id)
        assert still is not None and still.name == "Masked Edited"

        # Moving the owner is allowed at the repo layer (the handler owns the
        # authorization rule); masked secrets are not restored across owners.
        moved = models.MCPServerDefinition.from_wire(updated.to_wire())
        moved.owner_user_id = 6
        moved.headers["Authorization"] = "******"
        moved.environment["API_KEY"] = "******"
        await st.catalog.save_mcp_servers(
            [MCPServerChange(definition=moved, previous=updated)]
        )
        relocated = await st.catalog.mcp_server(original.id)
        assert relocated is not None
        assert relocated.owner_user_id == 6
        assert relocated.headers.get("Authorization") == "******"
        assert relocated.environment.get("API_KEY") == "******"

        # Updating without a previous value is treated as a stale create.
        renamed = models.MCPServerDefinition.from_wire(updated.to_wire())
        renamed.name = "Nope"
        with pytest.raises(repo.MCPServerChangedError):
            await st.catalog.save_mcp_servers([MCPServerChange(definition=renamed)])
        latest = await st.catalog.mcp_server(original.id)
        assert latest is not None and latest.name == "Masked Edited"
    finally:
        await st.close()


async def test_save_mcp_servers_validates_definition_and_payload() -> None:
    st = await repo.open_test()
    try:
        with pytest.raises(assets.DomainError):
            await st.catalog.save_mcp_servers(
                [
                    MCPServerChange(
                        definition=models.MCPServerDefinition(
                            id="", name="Missing id", transport="http", url="https://x"
                        )
                    )
                ]
            )
        with pytest.raises(assets.DomainError):
            await st.catalog.save_mcp_servers(
                [
                    MCPServerChange(
                        definition=models.MCPServerDefinition(
                            id="bad-url",
                            name="Bad",
                            scope="personal",
                            owner_user_id=1,
                            transport="http",
                            url="ftp://example.test",
                        )
                    )
                ]
            )
        assert await st.catalog.mcp_server("bad-url") is None

        # A stored row with an undecodable payload is reported, not overwritten.
        from sqlalchemy import text

        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO mcp_servers (id, name, payload, updated_at) "
                    "VALUES (:id, :name, :payload, NULL)"
                ),
                {"id": "corrupt-mcp", "name": "Corrupt", "payload": '"corrupt"'},
            )
        previous = models.MCPServerDefinition(id="corrupt-mcp", scope="personal", owner_user_id=1)
        with pytest.raises(ValueError, match="mcp server payload is invalid"):
            await st.catalog.save_mcp_servers(
                [
                    MCPServerChange(
                        definition=models.MCPServerDefinition(
                            id="corrupt-mcp",
                            name="Fixed",
                            scope="personal",
                            owner_user_id=1,
                            transport="http",
                            url="https://example.test/mcp",
                        ),
                        previous=previous,
                    )
                ]
            )
    finally:
        await st.close()
