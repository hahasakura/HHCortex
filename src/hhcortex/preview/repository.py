"""Preview repository interfaces.

Python persistence lives in
hhcortex.repo.previews; services accept any duck-typed repository.
"""

from __future__ import annotations

from typing import Protocol


class BlobRepository(Protocol):
    async def put_preview_blob(self, sha256_hex: str, content: bytes) -> None: ...
    async def preview_blob(self, sha256_hex: str) -> tuple[bytes | None, int, bool]: ...
    async def delete_preview_blob(self, sha256_hex: str) -> None: ...


class Repository(BlobRepository, Protocol):
    pass


__all__ = ["BlobRepository", "Repository"]