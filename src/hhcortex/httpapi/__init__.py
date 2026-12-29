"""HHCortex HTTP API foundation package.

Domain lanes register their handlers on :class:`Server` through
``add_route`` / ``get`` / ``post`` / ``put`` / ``delete`` / ``patch`` / ``any``
and build a FastAPI application with :func:`create_app`.
"""

from __future__ import annotations

from .server import HandlerBase, Server, create_app, new_server

__all__ = ["HandlerBase", "Server", "create_app", "new_server"]