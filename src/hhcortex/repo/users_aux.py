"""Auxiliary user attributes: GitHub OAuth client id and shared CodeBuddy key.

The shared key is stored in platform_codebuddy_keys; like personal keys it is
never returned by the API, and platform administrators only see its status.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text

from ._db import time_ptr, upsert_columns, utc_now

CODEBUDDY_SPONSOR_LOGIN_ENV = "AGENTFLOW_ASSISTANT_SPONSOR_LOGIN"
SPONSORED_CODEBUDDY_MODEL = "deepseek-v4.1-flash"
MAX_SHARED_CODEBUDDY_MODELS = 32
PLATFORM_CODEBUDDY_KEY_ID = 1

ERR_SHARED_CODEBUDDY_KEY_REQUIRED = "shared CodeBuddy API Key is required"
ERR_SHARED_CODEBUDDY_MODELS_REQUIRED = "at least one shared CodeBuddy model is required"


class SharedCodeBuddyKeyRequiredError(Exception):
    """Shared CodeBuddy key is required."""

    def __init__(self) -> None:
        super().__init__(ERR_SHARED_CODEBUDDY_KEY_REQUIRED)


class SharedCodeBuddyModelsRequiredError(Exception):
    """Shared CodeBuddy models are required."""

    def __init__(self) -> None:
        super().__init__(ERR_SHARED_CODEBUDDY_MODELS_REQUIRED)


@dataclass
class SharedCodeBuddyKey:
    """The key users without their own borrow."""

    api_key: str = ""
    internet_environment: str = ""
    models: list[str] = field(default_factory=list)
    sponsor_id: int = 0

    def model(self, requested: str) -> tuple[str, bool]:
        """The model a shared-key turn runs."""
        if not self.models:
            return "", False
        requested = (requested or "").strip()
        if requested == "":
            return self.models[0], True
        for model_id in self.models:
            if model_id == requested:
                return model_id, True
        return "", False


@dataclass
class PlatformCodeBuddyKeyStatus:
    configured: bool = False
    internet_environment: str = ""
    models: list[str] = field(default_factory=list)
    updated_at: dt.datetime | None = None
    updated_by: str = ""
    legacy_sponsor: str = ""
    legacy_sponsor_model: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "configured": self.configured,
            "internetEnvironment": self.internet_environment,
            "models": list(self.models),
        }
        if self.updated_at is not None and self.updated_at.year > 1:
            from hhcortex.domain.models import _wire_time

            out["updatedAt"] = _wire_time(self.updated_at)
        if self.updated_by != "":
            out["updatedBy"] = self.updated_by
        if self.legacy_sponsor != "":
            out["legacySponsor"] = self.legacy_sponsor
        if self.legacy_sponsor_model != "":
            out["legacySponsorModel"] = self.legacy_sponsor_model
        return out


@dataclass
class PlatformCodeBuddyKeyUpdate:
    api_key: str = ""
    internet_environment: str = ""
    models: list[str] = field(default_factory=list)


def decode_shared_models(raw: Any) -> list[str] | None:
    """Decode the stored JSON model list; ``None`` for missing values."""
    if raw is None:
        return None
    if isinstance(raw, bytes | bytearray):
        raw = bytes(raw).decode("utf-8", "replace")
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    if not isinstance(value, list):
        return None
    out: list[str] = []
    for item in value:
        if item is None:
            out.append("")
        elif isinstance(item, str):
            out.append(item)
        else:
            return None
    return out


class AuthIntegrationMixin:
    """GitHub OAuth client id stored in auth_integrations."""

    async def github_client_id(self, fallback: str) -> str:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT provider, client_id FROM auth_integrations "
                        "WHERE provider = :provider LIMIT 1"
                    ),
                    {"provider": "github"},
                )
            ).first()
        if row is None:
            return fallback
        value = row[1]
        return "" if value is None else str(value)

    async def set_github_client_id(self, client_id: str) -> None:
        async with self.engine.begin() as conn:
            await upsert_columns(
                conn,
                "auth_integrations",
                {"provider": "github", "client_id": client_id},
                ["client_id"],
                is_mysql=self._is_mysql(),
            )


class CodeBuddySponsorMixin:
    """Shared CodeBuddy key persistence and legacy sponsor resolution."""

    async def _platform_code_buddy_key_row(self) -> dict[str, Any] | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, api_key, internet_environment, models, updated_by, "
                        "updated_at FROM platform_codebuddy_keys WHERE id = :id LIMIT 1"
                    ),
                    {"id": PLATFORM_CODEBUDDY_KEY_ID},
                )
            ).first()
        if row is None:
            return None
        value = row._mapping
        updated = value.get("updated_at")
        if isinstance(updated, str):
            try:
                updated = dt.datetime.fromisoformat(updated)
            except ValueError:
                updated = None
        return {
            "id": int(value.get("id") or 0),
            "api_key": "" if value.get("api_key") is None else str(value["api_key"]),
            "internet_environment": "" if value.get("internet_environment") is None else str(value["internet_environment"]),
            "models": "" if value.get("models") is None else str(value["models"]),
            "updated_by": int(value.get("updated_by") or 0),
            "updated_at": updated if isinstance(updated, dt.datetime) else None,
        }

    async def _legacy_code_buddy_sponsor(self):
        login = (os.environ.get(CODEBUDDY_SPONSOR_LOGIN_ENV) or "").strip()
        if login == "":
            return None
        sponsor = await self.user_by_login_name(login)
        if sponsor is None:
            return None
        if (sponsor.code_buddy_api_key or "").strip() == "":
            return None
        from hhcortex.domain.user import code_buddy_uses_enterprise_endpoint

        if code_buddy_uses_enterprise_endpoint(
            sponsor.code_buddy_internet_environment
        ):
            return None
        return sponsor

    async def shared_code_buddy_key(self) -> tuple[SharedCodeBuddyKey, bool]:
        row = await self._platform_code_buddy_key_row()
        if row is not None:
            models = decode_shared_models(row["models"])
            if (row["api_key"] or "").strip() != "" and models:
                return (
                    SharedCodeBuddyKey(
                        api_key=row["api_key"],
                        internet_environment=row["internet_environment"],
                        models=models,
                    ),
                    True,
                )
        sponsor = await self._legacy_code_buddy_sponsor()
        if sponsor is None:
            return SharedCodeBuddyKey(), False
        return (
            SharedCodeBuddyKey(
                api_key=sponsor.code_buddy_api_key,
                internet_environment=sponsor.code_buddy_internet_environment,
                models=[SPONSORED_CODEBUDDY_MODEL],
                sponsor_id=sponsor.id,
            ),
            True,
        )

    async def shared_code_buddy_models(self) -> list[str] | None:
        key, ok = await self.shared_code_buddy_key()
        if not ok:
            return None
        return list(key.models)

    async def platform_code_buddy_key_status(self) -> PlatformCodeBuddyKeyStatus:
        status = PlatformCodeBuddyKeyStatus(models=[])
        row = await self._platform_code_buddy_key_row()
        if row is not None and (row["api_key"] or "").strip() != "":
            status.configured = True
            status.internet_environment = row["internet_environment"]
            models = decode_shared_models(row["models"])
            if models is not None:
                status.models = models
            status.updated_at = row["updated_at"]
            if row["updated_by"] != 0:
                user = await self.user(row["updated_by"])
                if user is not None:
                    status.updated_by = user.login_name
        sponsor = await self._legacy_code_buddy_sponsor()
        if sponsor is not None:
            status.legacy_sponsor = sponsor.login_name
            status.legacy_sponsor_model = SPONSORED_CODEBUDDY_MODEL
        return status

    async def set_platform_code_buddy_key(
        self, update: PlatformCodeBuddyKeyUpdate, actor_id: int
    ) -> None:
        if not update.models:
            raise SharedCodeBuddyModelsRequiredError()
        row = await self._platform_code_buddy_key_row()
        api_key = ""
        if row is not None:
            api_key = row["api_key"]
        key = (update.api_key or "").strip()
        if key != "":
            api_key = key
        if (api_key or "").strip() == "":
            raise SharedCodeBuddyKeyRequiredError()
        now = utc_now()
        raw_models = json.dumps(
            list(update.models), ensure_ascii=False, separators=(",", ":")
        )
        async with self.engine.begin() as conn:
            await upsert_columns(
                conn,
                "platform_codebuddy_keys",
                {
                    "id": PLATFORM_CODEBUDDY_KEY_ID,
                    "api_key": api_key,
                    "internet_environment": update.internet_environment,
                    "models": raw_models,
                    "updated_by": actor_id,
                    "updated_at": time_ptr(now),
                },
                [
                    "api_key",
                    "internet_environment",
                    "models",
                    "updated_by",
                    "updated_at",
                ],
                is_mysql=self._is_mysql(),
            )

    async def clear_platform_code_buddy_key(self) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM platform_codebuddy_keys WHERE id = :id"),
                {"id": PLATFORM_CODEBUDDY_KEY_ID},
            )