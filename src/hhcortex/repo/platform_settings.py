"""Platform-wide settings."""

from __future__ import annotations

import copy

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import models

from ._db import as_datetime, json_text, payload_value, time_ptr, upsert, utc_now

PLATFORM_SETTINGS_ID = "default"


class PlatformSettingsRepo:
    """One row read on use, so a change applies without a restart."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    async def platform_settings(self) -> models.PlatformSettings:
        """Stored settings, or the zero value when none were ever saved."""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT payload, updated_at FROM platform_settings WHERE id = :id"),
                    {"id": PLATFORM_SETTINGS_ID},
                )
            ).first()
        if row is None:
            return models.PlatformSettings()
        raw = payload_value(row._mapping["payload"])
        if not isinstance(raw, dict):
            return models.PlatformSettings()
        out = models.PlatformSettings.from_wire(raw)
        updated = as_datetime(row._mapping["updated_at"])
        if updated is not None:
            out.updated_at = updated
        return out

    async def put_platform_settings(self, settings: models.PlatformSettings) -> None:
        settings = copy.deepcopy(settings)
        now = utc_now()
        settings.public_url = (settings.public_url or "").strip()
        settings.updated_by = (settings.updated_by or "").strip()
        settings.updated_at = now
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "platform_settings",
                {"id": PLATFORM_SETTINGS_ID, "payload": json_text(settings), "updated_at": time_ptr(now)},
                is_mysql=self._is_mysql(),
            )


__all__ = ["PLATFORM_SETTINGS_ID", "PlatformSettingsRepo"]