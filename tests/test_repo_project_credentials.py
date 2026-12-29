"""Project credential repository tests."""

from __future__ import annotations

import base64
import datetime as dt
import json

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.domain import user as user_rules
from hhcortex.repo import project_credentials


def _key(byte: int = 0) -> str:
    return base64.b64encode(bytes([byte]) * 32).decode("ascii")


async def test_project_credential_storage_and_rotation(monkeypatch):
    monkeypatch.setenv(project_credentials.PROJECT_CREDENTIAL_KEY_ENV, _key())
    st = await repo.open_test()
    try:
        project_id, other_id = "credential-example", "credential-other"
        for identifier in (project_id, other_id):
            await st.projects.put_project(models.Project(id=identifier, name=identifier))

        credentials = st.project_credentials
        credential_id = "credential-record"
        username, password = "fixture-user", "fixture-first-password"
        value = models.ProjectCredentialInput(
            name="Registry",
            kind=constants.ProjectCredentialPassword,
            fields=[
                models.ProjectCredentialVariableInput(
                    name="REGISTRY_USERNAME", value=username
                ),
                models.ProjectCredentialVariableInput(
                    name="REGISTRY_PASSWORD", value=password
                ),
            ],
        )
        metadata = await credentials.save_project_credential(
            project_id, credential_id, True, value
        )
        assert metadata.variables == ["REGISTRY_USERNAME", "REGISTRY_PASSWORD"]

        # The stored ciphertext and the public metadata never carry plaintext.
        async with st.engine.connect() as conn:
            stored = (
                await conn.execute(
                    text("SELECT ciphertext FROM project_credentials WHERE id = :id"),
                    {"id": credential_id},
                )
            ).scalar()
        assert isinstance(stored, bytes)
        public = json.dumps(
            [item.to_wire() for item in await credentials.project_credentials(project_id)],
            ensure_ascii=False,
        )
        for data in (stored, public.encode()):
            assert password.encode() not in data
            assert username.encode() not in data

        items = await credentials.project_credentials(project_id)
        assert len(items) == 1 and items[0].id == credential_id

        with pytest.raises(repo.ProjectCredentialUnavailableError):
            await credentials.resolve_project_credential_env(other_id, [credential_id])

        with pytest.raises(ValueError, match="重复"):
            await credentials.project_credential_variable_names(
                project_id, [credential_id, credential_id]
            )

        with pytest.raises(repo.ProjectCredentialUnavailableError):
            await credentials.delete_project_credential(other_id, credential_id)

        replacement = "fixture-rotated-password"
        value.fields = [
            models.ProjectCredentialVariableInput(
                name="REGISTRY_LOGIN", previous_name="REGISTRY_USERNAME"
            ),
            models.ProjectCredentialVariableInput(
                name="REGISTRY_PASSWORD", value=replacement
            ),
        ]
        await credentials.save_project_credential(project_id, credential_id, False, value)
        env = await credentials.resolve_project_credential_env(project_id, [credential_id])
        assert env == {
            "REGISTRY_LOGIN": username,
            "REGISTRY_PASSWORD": replacement,
        }

        ids = [credential_id, "missing-binding"]
        available = await credentials.available_project_credential_metadata(project_id, ids)
        assert [item.id for item in available] == [credential_id]
        env = await credentials.resolve_available_project_credential_env(project_id, ids)
        assert env is not None and env["REGISTRY_PASSWORD"] == replacement
        with pytest.raises(repo.ProjectCredentialUnavailableError):
            await credentials.resolve_project_credential_env(project_id, ids)

        value.disabled = True
        value.fields = [
            models.ProjectCredentialVariableInput(name="REGISTRY_LOGIN"),
            models.ProjectCredentialVariableInput(name="REGISTRY_PASSWORD"),
        ]
        await credentials.save_project_credential(project_id, credential_id, False, value)
        with pytest.raises(repo.ProjectCredentialUnavailableError):
            await credentials.resolve_project_credential_env(project_id, [credential_id])
        env = await credentials.resolve_available_project_credential_env(project_id, ids)
        assert not env

        # A key change cannot reopen the old ciphertext.
        monkeypatch.setenv(project_credentials.PROJECT_CREDENTIAL_KEY_ENV, _key(1))
        value.disabled = False
        with pytest.raises(repo.ProjectCredentialDecryptError):
            await credentials.save_project_credential(project_id, credential_id, False, value)
        value.fields[0].value = username
        value.fields[1].value = replacement
        restored = await credentials.save_project_credential(
            project_id, credential_id, False, value
        )
        assert restored.id == credential_id
        env = await credentials.resolve_project_credential_env(project_id, [credential_id])
        assert env == {"REGISTRY_LOGIN": username, "REGISTRY_PASSWORD": replacement}
    finally:
        await st.close()


async def test_project_credential_validation(monkeypatch):
    st = await repo.open_test()
    try:
        project_id = "credential-validation"
        await st.projects.put_project(models.Project(id=project_id, name=project_id))
        credentials = st.project_credentials

        # A missing platform key blocks every write and every resolve.
        monkeypatch.delenv(project_credentials.PROJECT_CREDENTIAL_KEY_ENV, raising=False)
        with pytest.raises(repo.ProjectCredentialKeyError):
            await credentials.save_project_credential(
                project_id,
                "credential-record",
                True,
                models.ProjectCredentialInput(
                    name="Registry",
                    kind=constants.ProjectCredentialToken,
                    fields=[
                        models.ProjectCredentialVariableInput(
                            name="REGISTRY_TOKEN", value="secret"
                        )
                    ],
                ),
            )

        monkeypatch.setenv(project_credentials.PROJECT_CREDENTIAL_KEY_ENV, _key())
        with pytest.raises(user_rules.DomainError, match="1 到 80"):
            await credentials.save_project_credential(
                project_id,
                "credential-record",
                True,
                models.ProjectCredentialInput(
                    name="   ",
                    kind=constants.ProjectCredentialToken,
                    fields=[
                        models.ProjectCredentialVariableInput(
                            name="REGISTRY_TOKEN", value="secret"
                        )
                    ],
                ),
            )

        with pytest.raises(user_rules.DomainError, match="凭据类型"):
            await credentials.save_project_credential(
                project_id,
                "credential-record",
                True,
                models.ProjectCredentialInput(
                    name="Registry",
                    kind="unknown",
                    fields=[
                        models.ProjectCredentialVariableInput(
                            name="REGISTRY_TOKEN", value="secret"
                        )
                    ],
                ),
            )

        with pytest.raises(user_rules.DomainError, match="由沙箱保留"):
            await credentials.save_project_credential(
                project_id,
                "credential-record",
                True,
                models.ProjectCredentialInput(
                    name="Registry",
                    kind=constants.ProjectCredentialToken,
                    fields=[
                        models.ProjectCredentialVariableInput(
                            name="PATH", value="secret"
                        )
                    ],
                ),
            )

        await credentials.save_project_credential(
            project_id,
            "credential-record",
            True,
            models.ProjectCredentialInput(
                name="Registry",
                kind=constants.ProjectCredentialToken,
                fields=[
                    models.ProjectCredentialVariableInput(
                        name="REGISTRY_TOKEN", value="secret"
                    )
                ],
            ),
        )
        with pytest.raises(repo.ProjectCredentialNameError):
            await credentials.save_project_credential(
                project_id,
                "credential-other-record",
                True,
                models.ProjectCredentialInput(
                    name="Registry",
                    kind=constants.ProjectCredentialToken,
                    fields=[
                        models.ProjectCredentialVariableInput(
                            name="REGISTRY_TOKEN", value="other"
                        )
                    ],
                ),
            )

        with pytest.raises(ValueError, match="最多绑定"):
            await credentials.available_project_credential_metadata(
                project_id, [f"id-{n}" for n in range(17)]
            )
        with pytest.raises(ValueError, match="有效的"):
            await credentials.save_project_credential(
                project_id,
                "credential-empty",
                True,
                models.ProjectCredentialInput(
                    name="Empty",
                    kind=constants.ProjectCredentialToken,
                    fields=[models.ProjectCredentialVariableInput(name="EMPTY_TOKEN", value="")],
                ),
            )

        # Archived projects cannot resolve credentials.
        await st.projects.set_project_archived(
            project_id, dt.datetime.now(dt.UTC).replace(tzinfo=None)
        )
        with pytest.raises(repo.ProjectCredentialUnavailableError):
            await credentials.resolve_project_credential_env(
                project_id, ["credential-record"]
            )
    finally:
        await st.close()