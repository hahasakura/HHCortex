"""Legacy platform-wide knowledge settings helpers."""

from __future__ import annotations

from dataclasses import replace

from .models import KnowledgeSettings


def knowledge_settings_public(settings: KnowledgeSettings) -> KnowledgeSettings:
    """Strip the token and report whether one is configured."""
    return replace(settings, token_configured=(settings.token or "").strip() != "", token="")


def knowledge_settings_ready(settings: KnowledgeSettings) -> bool:
    """Whether the legacy platform-wide KB upstream is configured and enabled."""
    return (
        bool(settings.enabled)
        and (settings.url or "").strip() != ""
        and (settings.token or "").strip() != ""
    )


def knowledge_sources_for_project(settings: KnowledgeSettings, project_id: str) -> list[str]:
    """Legacy sources a project may read."""
    key = (project_id or "").strip()
    project_sources = settings.project_sources or {}
    if key in project_sources:
        return project_sources[key]
    return settings.default_sources


__all__ = [
    "knowledge_settings_public",
    "knowledge_settings_ready",
    "knowledge_sources_for_project",
]