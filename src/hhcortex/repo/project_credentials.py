"""Project credential storage.

Values are sealed with AES-256-GCM
under ``AGENTFLOW_PROJECT_CREDENTIAL_KEY`` and bound to their project and row ID
through the associated data, so a copied ciphertext cannot be replayed onto
another row.
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import models
from hhcortex.domain import project as project_rules

from ._db import as_datetime, time_ptr, utc_now

if TYPE_CHECKING:
    from .projects import ProjectsRepo

PROJECT_CREDENTIAL_KEY_ENV = "AGENTFLOW_PROJECT_CREDENTIAL_KEY"
PROJECT_CREDENTIAL_ASSOCIATED_DATA_PREFIX = b"hhcortex/project-credential/v1\x00"
MAX_PROJECT_CREDENTIAL_BINDINGS = 16
GCM_NONCE_BYTES = 12


class ProjectCredentialUnavailableError(Exception):
    def __init__(self, message: str = "项目凭据不存在、已停用或不属于当前项目") -> None:
        super().__init__(message)


class ProjectCredentialKeyError(Exception):
    def __init__(
        self,
        message: str = "请为平台配置 AGENTFLOW_PROJECT_CREDENTIAL_KEY（Base64 编码的 32 字节密钥）",
    ) -> None:
        super().__init__(message)


class ProjectCredentialNameError(Exception):
    def __init__(self, message: str = "该项目已有同名凭据") -> None:
        super().__init__(message)


class ProjectCredentialDecryptError(Exception):
    def __init__(self, message: str = "无法解密项目凭据，请检查平台密钥") -> None:
        super().__init__(message)


class ProjectCredentialDataError(Exception):
    def __init__(self, message: str = "项目凭据数据无效") -> None:
        super().__init__(message)


class ProjectCredentialMetadataError(Exception):
    def __init__(self, message: str = "读取项目凭据字段失败") -> None:
        super().__init__(message)


@dataclass
class _ProjectCredentialRow:
    id: str = ""
    project_id: str = ""
    name: str = ""
    kind: str = ""
    variables: list[str] | None = None
    ciphertext: bytes | None = None
    disabled: bool = False
    updated_at: object | None = None

    def associated_data(self) -> bytes:
        return (
            PROJECT_CREDENTIAL_ASSOCIATED_DATA_PREFIX
            + self.project_id.encode("utf-8")
            + b"\x00"
            + self.id.encode("utf-8")
        )

    def metadata(self) -> models.ProjectCredential:
        variables = self.variables
        if variables is None:
            raise ProjectCredentialMetadataError()
        return models.ProjectCredential(
            id=self.id,
            project_id=self.project_id,
            name=self.name,
            kind=self.kind,
            variables=list(variables),
            disabled=self.disabled,
            updated_at=as_datetime(self.updated_at),
        )

    def open(self, box: AESGCM) -> dict[str, str]:
        values = _open_secret(box, self.ciphertext or b"", self.associated_data())
        if not values:
            raise ProjectCredentialDataError()
        return values


def project_credential_cipher() -> AESGCM:
    raw = (os.environ.get(PROJECT_CREDENTIAL_KEY_ENV) or "").strip()
    try:
        key = base64.b64decode(raw, validate=True)
    except (ValueError, TypeError):
        raise ProjectCredentialKeyError() from None
    if len(key) != 32:
        raise ProjectCredentialKeyError()
    return AESGCM(key)


def _seal_secret(box: AESGCM, plaintext: bytes, associated_data: bytes) -> bytes:
    nonce = os.urandom(GCM_NONCE_BYTES)
    return nonce + box.encrypt(nonce, plaintext, associated_data)


def _open_secret(box: AESGCM, ciphertext: bytes, associated_data: bytes) -> dict[str, str]:
    if len(ciphertext) <= GCM_NONCE_BYTES:
        raise ProjectCredentialDecryptError()
    nonce, body = ciphertext[:GCM_NONCE_BYTES], ciphertext[GCM_NONCE_BYTES:]
    try:
        plaintext = box.decrypt(nonce, body, associated_data)
    except (InvalidTag, ValueError):
        raise ProjectCredentialDecryptError() from None
    try:
        values = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ProjectCredentialDataError() from None
    if not isinstance(values, dict) or not values:
        raise ProjectCredentialDataError()
    return {str(key): str(value) for key, value in values.items()}


def _row_from_mapping(mapping) -> _ProjectCredentialRow:
    variables_raw = mapping["variables"]
    variables: list[str] | None = None
    if variables_raw is not None:
        if isinstance(variables_raw, dict | list):
            decoded = variables_raw
        else:
            if isinstance(variables_raw, bytes | bytearray):
                variables_raw = bytes(variables_raw).decode("utf-8", "replace")
            try:
                decoded = json.loads(str(variables_raw))
            except ValueError:
                raise ProjectCredentialMetadataError() from None
        if not isinstance(decoded, list):
            raise ProjectCredentialMetadataError()
        variables = [str(item) for item in decoded]
    ciphertext = mapping.get("ciphertext")
    if ciphertext is not None and not isinstance(ciphertext, bytes | bytearray):
        ciphertext = str(ciphertext).encode("utf-8")
    return _ProjectCredentialRow(
        id=str(mapping["id"]),
        project_id=str(mapping["project_id"] or ""),
        name=str(mapping["name"] or ""),
        kind=str(mapping["kind"] or ""),
        variables=variables,
        ciphertext=bytes(ciphertext) if ciphertext is not None else None,
        disabled=bool(mapping["disabled"]),
        updated_at=mapping["updated_at"],
    )


def _metadata_rows(
    rows: list[_ProjectCredentialRow],
) -> tuple[list[models.ProjectCredential], list[str]]:
    items: list[models.ProjectCredential] = []
    names: list[str] = []
    seen: set[str] = set()
    for row in rows:
        item = row.metadata()
        for name in item.variables:
            project_rules.validate_project_credential_variable(name)
            key = name.upper()
            if key in seen:
                raise ValueError(f"所选凭据的环境变量 {name} 冲突")
            seen.add(key)
            names.append(name)
        items.append(item)
    names.sort()
    return items, names


def _environment(rows: list[_ProjectCredentialRow]) -> dict[str, str] | None:
    if not rows:
        return None
    box = project_credential_cipher()
    env: dict[str, str] = {}
    seen: set[str] = set()
    size = 0
    for row in rows:
        values = row.open(box)
        for name, value in values.items():
            project_rules.validate_project_credential_variable(name)
            key = name.upper()
            if key in seen:
                raise ValueError(f"所选凭据的环境变量 {name} 冲突")
            seen.add(key)
            env[name] = value
            size += len(name) + len(value) + 2
    if size > project_rules.ProjectCredentialEnvLimit:
        raise ValueError("凭据变量合计不能超过 64 KiB")
    return env


class ProjectCredentialsRepo:
    """Project-scoped environment variables bound to runs and conversations."""

    def __init__(self, engine: AsyncEngine, *, projects: ProjectsRepo) -> None:
        self.engine = engine
        self.projects = projects

    def _lock_clause(self) -> str:
        return " FOR UPDATE" if self.engine.dialect.name == "mysql" else ""

    async def project_credentials(
        self, project_id: str
    ) -> list[models.ProjectCredential]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, project_id, name, kind, variables, disabled, updated_at "
                        "FROM project_credentials WHERE project_id = :pid "
                        "ORDER BY name ASC, id ASC"
                    ),
                    {"pid": project_id},
                )
            ).all()
        out: list[models.ProjectCredential] = []
        for row in rows:
            item = _row_from_mapping(row._mapping)
            if item.project_id != project_id:
                continue
            out.append(item.metadata())
        return out

    async def save_project_credential(
        self,
        project_id: str,
        credential_id: str,
        create: bool,
        value: models.ProjectCredentialInput,
    ) -> models.ProjectCredential:
        project_rules.validate_project_credential_input(value)
        box = project_credential_cipher()
        row = _ProjectCredentialRow(id=credential_id, project_id=project_id)
        try:
            async with self.engine.begin() as conn:
                previous: dict[str, str] = {}
                if not create:
                    found = (
                        await conn.execute(
                            text(
                                "SELECT id, project_id, name, kind, variables, ciphertext, "
                                "disabled, updated_at FROM project_credentials "
                                f"WHERE project_id = :pid AND id = :id{self._lock_clause()}"
                            ),
                            {"pid": project_id, "id": credential_id},
                        )
                    ).first()
                    if found is None:
                        raise ProjectCredentialUnavailableError()
                    row = _row_from_mapping(found._mapping)
                    if row.project_id != project_id or row.id != credential_id:
                        raise ProjectCredentialUnavailableError()
                    # Replacing every value also recovers after a key change.
                    if any(field.value is None for field in value.fields):
                        previous = row.open(box)
                values: dict[str, str] = {}
                names: list[str] = []
                size = 0
                for field in value.fields:
                    old_name = field.previous_name or field.name
                    field_value = previous.get(old_name, "")
                    if field.value is not None:
                        field_value = field.value
                    if field_value == "" or "\x00" in field_value:
                        raise ValueError(f"请填写有效的 {field.name} 值")
                    size += len(field.name) + len(field_value) + 2
                    if size > project_rules.ProjectCredentialEnvLimit:
                        raise ValueError("凭据变量合计不能超过 64 KiB")
                    names.append(field.name)
                    values[field.name] = field_value
                row.name = value.name.strip()
                row.kind = value.kind
                row.disabled = value.disabled
                row.updated_at = utc_now()
                row.variables = names
                plaintext = json.dumps(
                    values, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
                row.ciphertext = _seal_secret(box, plaintext, row.associated_data())
                if create:
                    await conn.execute(
                        text(
                            "INSERT INTO project_credentials "
                            "(id, project_id, name, kind, variables, ciphertext, disabled, "
                            "updated_at) VALUES (:id, :pid, :name, :kind, :variables, "
                            ":ciphertext, :disabled, :updated_at)"
                        ),
                        {
                            "id": row.id,
                            "pid": row.project_id,
                            "name": row.name,
                            "kind": row.kind,
                            "variables": json.dumps(
                                names, ensure_ascii=False, separators=(",", ":")
                            ),
                            "ciphertext": row.ciphertext,
                            "disabled": 1 if row.disabled else 0,
                            "updated_at": time_ptr(row.updated_at),
                        },
                    )
                else:
                    await conn.execute(
                        text(
                            "UPDATE project_credentials SET name = :name, kind = :kind, "
                            "variables = :variables, ciphertext = :ciphertext, "
                            "disabled = :disabled, updated_at = :updated_at "
                            "WHERE project_id = :pid AND id = :id"
                        ),
                        {
                            "id": row.id,
                            "pid": row.project_id,
                            "name": row.name,
                            "kind": row.kind,
                            "variables": json.dumps(
                                names, ensure_ascii=False, separators=(",", ":")
                            ),
                            "ciphertext": row.ciphertext,
                            "disabled": 1 if row.disabled else 0,
                            "updated_at": time_ptr(row.updated_at),
                        },
                    )
        except IntegrityError:
            raise ProjectCredentialNameError() from None
        return row.metadata()

    async def delete_project_credential(
        self, project_id: str, credential_id: str
    ) -> None:
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "DELETE FROM project_credentials WHERE project_id = :pid AND id = :id"
                ),
                {"pid": project_id, "id": credential_id},
            )
            if (result.rowcount or 0) == 0:
                raise ProjectCredentialUnavailableError()

    async def _selected_project_credentials(
        self, project_id: str, ids: list[str], *, include_values: bool
    ) -> list[_ProjectCredentialRow]:
        rows = await self._available_project_credentials(
            project_id, ids, include_values=include_values
        )
        if len(rows) != len(ids):
            raise ProjectCredentialUnavailableError()
        return rows

    async def _available_project_credentials(
        self, project_id: str, ids: list[str], *, include_values: bool
    ) -> list[_ProjectCredentialRow]:
        if not ids:
            return []
        if len(ids) > MAX_PROJECT_CREDENTIAL_BINDINGS:
            raise ValueError(
                f"一次最多绑定 {MAX_PROJECT_CREDENTIAL_BINDINGS} 条项目凭据"
            )
        seen: set[str] = set()
        for credential_id in ids:
            if credential_id in seen:
                raise ValueError("绑定的项目凭据重复")
            seen.add(credential_id)
        project = await self.projects.project(project_id)
        if project is None or project.id != project_id or project.archived_at is not None:
            raise ProjectCredentialUnavailableError()
        placeholders = ", ".join(f":id{n}" for n in range(len(ids)))
        columns = "id, project_id, name, kind, variables, disabled, updated_at"
        if include_values:
            columns = "id, project_id, name, kind, variables, ciphertext, disabled, updated_at"
        params: dict[str, object] = {"pid": project_id}
        params.update({f"id{n}": value for n, value in enumerate(ids)})
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {columns} FROM project_credentials "
                        f"WHERE project_id = :pid AND id IN ({placeholders}) "
                        "AND disabled = :disabled"
                    ),
                    {**params, "disabled": 0},
                )
            ).all()
        available: list[_ProjectCredentialRow] = []
        for row in rows:
            item = _row_from_mapping(row._mapping)
            if item.project_id == project_id and item.id in seen:
                available.append(item)
        return available

    async def project_credential_variable_names(
        self, project_id: str, ids: list[str]
    ) -> list[str]:
        """Validate bindings without decrypting values."""
        rows = await self._selected_project_credentials(
            project_id, ids, include_values=False
        )
        _, names = _metadata_rows(rows)
        return names

    async def available_project_credential_metadata(
        self, project_id: str, ids: list[str]
    ) -> list[models.ProjectCredential]:
        """The currently usable part of a conversation's selection."""
        rows = await self._available_project_credentials(
            project_id, ids, include_values=False
        )
        items, _ = _metadata_rows(rows)
        return items

    async def resolve_project_credential_env(
        self, project_id: str, ids: list[str]
    ) -> dict[str, str] | None:
        """Every binding of a saved workflow must still resolve."""
        rows = await self._selected_project_credentials(
            project_id, ids, include_values=True
        )
        return _environment(rows)

    async def resolve_available_project_credential_env(
        self, project_id: str, ids: list[str]
    ) -> dict[str, str] | None:
        """Re-read the current bindings when a process launches."""
        rows = await self._available_project_credentials(
            project_id, ids, include_values=True
        )
        return _environment(rows)


__all__ = [
    "GCM_NONCE_BYTES",
    "MAX_PROJECT_CREDENTIAL_BINDINGS",
    "PROJECT_CREDENTIAL_KEY_ENV",
    "ProjectCredentialDataError",
    "ProjectCredentialDecryptError",
    "ProjectCredentialKeyError",
    "ProjectCredentialMetadataError",
    "ProjectCredentialNameError",
    "ProjectCredentialUnavailableError",
    "ProjectCredentialsRepo",
    "project_credential_cipher",
]