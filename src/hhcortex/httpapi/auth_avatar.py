"""Local initials avatars for deployments without a photo service."""

from __future__ import annotations

AVATAR_COLORS = (
    "#2563eb",
    "#7c3aed",
    "#db2777",
    "#ea580c",
    "#16a34a",
    "#0891b2",
    "#4f46e5",
    "#ca8a04",
)


def _fnv1a_32(data: bytes) -> int:
    value = 2166136261
    for byte in data:
        value ^= byte
        value = (value * 16777619) & 0xFFFFFFFF
    return value


def initials_avatar(name: str) -> bytes:
    """Render a local avatar for deployments without a photo service.

    ``name`` must already be sanitized to ``[A-Za-z0-9_.-]``.
    """
    color = AVATAR_COLORS[_fnv1a_32(name.encode("utf-8")) % len(AVATAR_COLORS)]
    letter = name[:1].upper()
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        f'<rect width="100" height="100" fill="{color}"/>'
        '<text x="50" y="50" dy=".35em" text-anchor="middle" '
        f'font-family="system-ui,sans-serif" font-size="48" font-weight="600" fill="#fff">{letter}</text>'
        "</svg>"
    )
    return svg.encode("utf-8")


__all__ = ["AVATAR_COLORS", "initials_avatar"]