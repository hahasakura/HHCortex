"""Bot credential sealing and the -credential-action reencrypt report.

The methods belong to UsersRepo, so
they live here as a mixin rather than in a repo of their own.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex import credcrypt
from hhcortex.domain import models
from hhcortex.domain.notification import channel_kind

BOT_CREDENTIAL_EVENT_CREDENTIAL = "bot-credential"
FORMAT_ENCRYPTED = "encrypted"
FORMAT_PLAINTEXT = "plaintext"


def bot_credential_aad(config_id: str, channel: str) -> str:
    """Bind a sealed secret to one configuration and its immutable channel."""
    kind = channel_kind(models.NotificationBot(channel=channel))
    return f"{BOT_CREDENTIAL_EVENT_CREDENTIAL}|{config_id}|{kind}"


def bot_route_aad(config_id: str, interaction_id: str) -> str:
    return f"bot-route|{config_id}|{interaction_id}|session_webhook"


@dataclass
class CredentialReport:
    """Summarizes stored bot credentials without ever printing a value."""

    current_kid: str = ""
    total: int = 0
    plaintext: int = 0
    by_kid: dict[str, int] = field(default_factory=dict)
    rewrapped: int = 0
    skipped: int = 0
    failed: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        parts = [
            (
                f"current_kid={self.current_kid} total={self.total} "
                f"plaintext={self.plaintext}"
            )
        ]
        for kid in sorted(self.by_kid):
            parts.append(f"kid_{kid}={self.by_kid[kid]}")
        parts.append(
            f"rewrapped={self.rewrapped} skipped={self.skipped} "
            f"failed={len(self.failed)}"
        )
        return " ".join(parts)


class BotCredentialsMixin:
    engine: AsyncEngine

    def _is_mysql(self) -> bool:  # pragma: no cover - supplied by UsersRepo
        raise NotImplementedError

    def _lock_clause(self) -> str:  # pragma: no cover - supplied by UsersRepo
        raise NotImplementedError

    def _credential_keyring(self) -> credcrypt.Keyring | None:  # pragma: no cover
        raise NotImplementedError

    # ------------------------------------------------------------------
    # Routes
    # ------------------------------------------------------------------
    async def seal_bot_route(
        self, config_id: str, interaction_id: str, route: str
    ) -> str:
        """Seal reply routing that carries authority, bound to one interaction."""
        keyring = self._credential_keyring()
        if not keyring:
            raise credcrypt.CredentialKeyMissing()
        return keyring.seal(route.encode("utf-8"), bot_route_aad(config_id, interaction_id))

    async def open_bot_route(
        self, config_id: str, interaction_id: str, stored: str
    ) -> str:
        """Unsealed values are routing data without authority; return them."""
        if not credcrypt.is_sealed(stored):
            return stored
        keyring = self._credential_keyring()
        if not keyring:
            raise credcrypt.CredentialKeyMissing()
        return keyring.open(stored, bot_route_aad(config_id, interaction_id)).decode(
            "utf-8"
        )

    # ------------------------------------------------------------------
    # Secrets
    # ------------------------------------------------------------------
    async def _bot_channel(self, conn, bot_id: str) -> str:
        """The immutable channel of a configuration; legacy rows are WeCom."""
        value = (
            await conn.execute(
                text("SELECT channel FROM notification_bots WHERE id = :id"),
                {"id": bot_id},
            )
        ).scalar()
        return "" if value is None else str(value)

    async def _seal_bot_secret(self, bot_id: str, channel: str, secret: str) -> str:
        keyring = self._credential_keyring()
        if not keyring:
            raise credcrypt.CredentialKeyMissing()
        plain = json.dumps(
            {"secret": secret}, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        return keyring.seal(plain, bot_credential_aad(bot_id, channel))

    async def _open_bot_secret(
        self, bot_id: str, channel: str, stored: str
    ) -> str:
        """Legacy plaintext is returned as-is; a sealed value must open."""
        if not credcrypt.is_sealed(stored):
            return stored
        keyring = self._credential_keyring()
        if not keyring:
            raise credcrypt.CredentialKeyMissing()
        plain = keyring.open(stored, bot_credential_aad(bot_id, channel))
        try:
            payload = json.loads(plain.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as err:
            raise credcrypt.CredentialDecryptFailed() from err
        if not isinstance(payload, dict):
            raise credcrypt.CredentialDecryptFailed()
        return str(payload.get("secret") or "")

    async def bot_credential(self, bot_id: str) -> str:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT ciphertext FROM user_bot_credentials "
                        "WHERE bot_id = :id"
                    ),
                    {"id": bot_id},
                )
            ).first()
            if row is None:
                raise ValueError("record not found")
            channel = await self._bot_channel(conn, bot_id)
            stored = str(row._mapping["ciphertext"] or "")
        return await self._open_bot_secret(bot_id, channel, stored)

    async def bot_credential_formats(self, ids: list[str]) -> dict[str, str]:
        """Reports plaintext/encrypted per configuration ID."""
        out: dict[str, str] = {}
        if not ids:
            return out
        statement = text(
            "SELECT bot_id, ciphertext FROM user_bot_credentials "
            "WHERE bot_id IN :ids"
        ).bindparams(bindparam("ids", expanding=True))
        async with self.engine.connect() as conn:
            rows = (await conn.execute(statement, {"ids": list(ids)})).mappings()
            for row in rows:
                stored = str(row["ciphertext"] or "")
                out[str(row["bot_id"])] = (
                    FORMAT_ENCRYPTED
                    if credcrypt.is_sealed(stored)
                    else FORMAT_PLAINTEXT
                )
        return out

    async def put_bot_credential(self, conn, bot_id: str, channel: str, secret: str) -> None:
        sealed = await self._seal_bot_secret(bot_id, channel, secret)
        if self._is_mysql():
            await conn.execute(
                text(
                    "INSERT INTO user_bot_credentials (bot_id, ciphertext) "
                    "VALUES (:id, :secret) ON DUPLICATE KEY UPDATE "
                    "ciphertext = VALUES(ciphertext)"
                ),
                {"id": bot_id, "secret": sealed},
            )
            return
        await conn.execute(
            text(
                "INSERT INTO user_bot_credentials (bot_id, ciphertext) "
                "VALUES (:id, :secret) ON CONFLICT(bot_id) DO UPDATE SET "
                "ciphertext = excluded.ciphertext"
            ),
            {"id": bot_id, "secret": sealed},
        )

    async def delete_bot_credential(self, conn, bot_id: str) -> None:
        await conn.execute(
            text("DELETE FROM user_bot_credentials WHERE bot_id = :id"),
            {"id": bot_id},
        )

    # ------------------------------------------------------------------
    # Maintenance
    # ------------------------------------------------------------------
    async def bot_credential_status(self) -> CredentialReport:
        keyring = self._credential_keyring()
        report = CredentialReport(
            current_kid="" if not keyring else keyring.current_kid(), by_kid={}
        )
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT bot_id, ciphertext FROM user_bot_credentials "
                        "ORDER BY bot_id"
                    )
                )
            ).mappings()
            for row in rows:
                report.total += 1
                kid = credcrypt.kid_of(str(row["ciphertext"] or ""))
                if kid:
                    report.by_kid[kid] = report.by_kid.get(kid, 0) + 1
                else:
                    report.plaintext += 1
        return report

    async def reencrypt_bot_credentials(self) -> CredentialReport:
        """Seal legacy plaintext and rewrap with the current key, row by row."""
        keyring = self._credential_keyring()
        report = CredentialReport(
            current_kid="" if not keyring else keyring.current_kid(), by_kid={}
        )
        if not keyring or keyring.current_kid() == "":
            raise credcrypt.CredentialKeyMissing()
        async with self.engine.connect() as conn:
            ids = [
                str(row[0])
                for row in (
                    await conn.execute(
                        text("SELECT bot_id FROM user_bot_credentials ORDER BY bot_id")
                    )
                ).fetchall()
            ]
        for bot_id in ids:
            report.total += 1
            rewrapped = False
            failure: str | None = None
            try:
                async with self.engine.begin() as conn:
                    row = (
                        await conn.execute(
                            text(
                                "SELECT ciphertext FROM user_bot_credentials "
                                "WHERE bot_id = :id" + self._lock_clause()
                            ),
                            {"id": bot_id},
                        )
                    ).first()
                    if row is not None:
                        stored = str(row._mapping["ciphertext"] or "")
                        if keyring.needs_rewrap(stored):
                            channel = await self._bot_channel(conn, bot_id)
                            secret = await self._open_bot_secret(
                                bot_id, channel, stored
                            )
                            sealed = await self._seal_bot_secret(
                                bot_id, channel, secret
                            )
                            rewrapped = True
                            await conn.execute(
                                text(
                                    "UPDATE user_bot_credentials "
                                    "SET ciphertext = :secret WHERE bot_id = :id"
                                ),
                                {"secret": sealed, "id": bot_id},
                            )
            except Exception as err:
                failure = str(err) or type(err).__name__
            if failure is not None:
                report.failed.append(bot_id + ": " + failure)
            elif rewrapped:
                report.rewrapped += 1
            else:
                report.skipped += 1
        try:
            final = await self.bot_credential_status()
        except Exception:
            return report
        report.plaintext, report.by_kid = final.plaintext, final.by_kid
        return report


__all__ = [
    "BOT_CREDENTIAL_EVENT_CREDENTIAL",
    "FORMAT_ENCRYPTED",
    "FORMAT_PLAINTEXT",
    "BotCredentialsMixin",
    "CredentialReport",
    "bot_credential_aad",
    "bot_route_aad",
]