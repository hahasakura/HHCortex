"""Live engine instance registry.

Api/worker processes advertise an
interrupt URL and expire when their heartbeat stops.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from ._db import time_ptr, upsert, utc_now
from .errors import RunLeaseLostError


@dataclass
class EngineInstance:
    instance_id: str = ""
    role: str = ""
    control_url: str = ""
    workspace_host: str = ""


class EngineInstancesRepo:
    """EngineInstancesRepo stores advertised worker interrupt URLs."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    async def heartbeat_engine_instance(
        self, inst: EngineInstance, ttl: dt.timedelta
    ) -> None:
        instance_id = (inst.instance_id or "").strip()
        if not instance_id or ttl <= dt.timedelta(0):
            raise RunLeaseLostError()
        now = utc_now()
        lease_until = now + ttl
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "engine_instances",
                {
                    "instance_id": instance_id,
                    "role": (inst.role or "").strip(),
                    "control_url": (inst.control_url or "").strip().rstrip("/"),
                    "workspace_host": (inst.workspace_host or "").strip(),
                    "heartbeat_at": time_ptr(now),
                    "lease_until": time_ptr(lease_until),
                },
                is_mysql=self._is_mysql(),
            )

    async def delete_engine_instance(self, instance_id: str) -> None:
        instance_id = (instance_id or "").strip()
        if not instance_id:
            return
        async with self.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM engine_instances WHERE instance_id = :id"),
                {"id": instance_id},
            )

    async def workspace_host_alive(self, host: str) -> bool:
        """Whether a live worker still advertises *host*."""
        host = (host or "").strip()
        if not host:
            return False
        try:
            async with self.engine.connect() as conn:
                count = (
                    await conn.execute(
                        text(
                            "SELECT COUNT(*) FROM engine_instances WHERE workspace_host = :host "
                            "AND lease_until > :now AND role IN ('worker', 'all')"
                        ),
                        {"host": host, "now": time_ptr(utc_now())},
                    )
                ).scalar()
        except Exception:
            return True
        return bool(count)

    async def engine_instance_control_url(self, instance_id: str) -> str:
        instance_id = (instance_id or "").strip()
        if not instance_id:
            return ""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT control_url FROM engine_instances WHERE instance_id = :id "
                        "AND control_url <> '' AND lease_until > :now"
                    ),
                    {"id": instance_id, "now": time_ptr(utc_now())},
                )
            ).first()
        if row is None:
            return ""
        return (row._mapping["control_url"] or "").strip().rstrip("/")

    async def has_live_worker(self) -> bool:
        async with self.engine.connect() as conn:
            count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM engine_instances "
                        "WHERE lease_until > :now AND role IN ('worker', 'all')"
                    ),
                    {"now": time_ptr(utc_now())},
                )
            ).scalar()
        return bool(count)

    async def live_worker_control_urls(self) -> list[str]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT control_url FROM engine_instances "
                        "WHERE control_url <> '' AND lease_until > :now "
                        "AND role IN ('worker', 'all')"
                    ),
                    {"now": time_ptr(utc_now())},
                )
            ).fetchall()
        seen: set[str] = set()
        out: list[str] = []
        for row in rows:
            url = (row._mapping["control_url"] or "").strip().rstrip("/")
            if not url or url in seen:
                continue
            seen.add(url)
            out.append(url)
        return out

    async def workspace_host_control_url(self, host: str) -> str:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT control_url FROM engine_instances WHERE workspace_host = :host "
                        "AND control_url <> '' AND lease_until > :now "
                        "AND role IN ('worker', 'all') ORDER BY heartbeat_at DESC LIMIT 1"
                    ),
                    {"host": host, "now": time_ptr(utc_now())},
                )
            ).first()
        if row is None:
            return ""
        return (row._mapping["control_url"] or "").strip().rstrip("/")


__all__ = ["EngineInstance", "EngineInstancesRepo"]