"""Application capability manifest shared by HTTP and MCP planes."""

from .operations import Operation, public_operations

__all__ = ["Operation", "public_operations"]