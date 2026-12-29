"""Cursor model catalog helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .. import domain


@dataclass
class CursorModel:
    """One model family of cursor-agent.

    The CLI has no effort flag; every reasoning effort is its own model ID, so
    the family picks the ID for the chosen effort.
    """

    id: str = ""
    name: str = ""
    # Default is the effort cursor-agent presents as the plain model; empty
    # for a model without effort variants.
    default: str = ""
    # Variants maps an effort to the cursor-agent model ID; the only key of
    # a model without effort variants is "".
    variants: dict[str, str] = field(default_factory=dict)


# Mirrors `cursor-agent models` (2026.11). Fast variants are families of their
# own: speed is not a reasoning effort.
CURSOR_MODELS: list[CursorModel] = [
    CursorModel(id='auto', name='Auto', default='', variants={'': 'auto'}),
    CursorModel(id='composer-2.5', name='Composer 2.5', default='', variants={'': 'composer-2.5'}),
    CursorModel(id='composer-2.5-fast', name='Composer 2.5 Fast', default='', variants={'': 'composer-2.5-fast'}),
    CursorModel(id='grok-4.7', name='Grok 4.7', default='medium', variants={'low': 'grok-4.7-low', 'medium': 'grok-4.7-medium', 'high': 'grok-4.7-high', 'xhigh': 'grok-4.7-xhigh'}),
    CursorModel(id='grok-4.7-fast', name='Grok 4.7 Fast', default='medium', variants={'low': 'grok-4.7-low-fast', 'medium': 'grok-4.7-medium-fast', 'high': 'grok-4.7-high-fast', 'xhigh': 'grok-4.7-xhigh-fast'}),
    CursorModel(id='cursor-grok-4.6', name='Grok 4.6', default='high', variants={'low': 'cursor-grok-4.6-low', 'medium': 'cursor-grok-4.6-medium', 'high': 'cursor-grok-4.6-high', 'xhigh': 'cursor-grok-4.6-xhigh'}),
    CursorModel(id='cursor-grok-4.6-fast', name='Grok 4.6 Fast', default='high', variants={'low': 'cursor-grok-4.6-low-fast', 'medium': 'cursor-grok-4.6-medium-fast', 'high': 'cursor-grok-4.6-high-fast', 'xhigh': 'cursor-grok-4.6-xhigh-fast'}),
    CursorModel(id='cursor-grok-4.5', name='Grok 4.5', default='high', variants={'low': 'cursor-grok-4.5-low', 'medium': 'cursor-grok-4.5-medium', 'high': 'cursor-grok-4.5-high'}),
    CursorModel(id='cursor-grok-4.5-fast', name='Grok 4.5 Fast', default='high', variants={'low': 'cursor-grok-4.5-low-fast', 'medium': 'cursor-grok-4.5-medium-fast', 'high': 'cursor-grok-4.5-high-fast'}),
    CursorModel(id='claude-fable-5-1', name='Claude Fable 5.1 (NO ZDR)', default='high', variants={'low': 'claude-fable-5-1-low', 'medium': 'claude-fable-5-1-medium', 'high': 'claude-fable-5-1-high', 'xhigh': 'claude-fable-5-1-xhigh', 'max': 'claude-fable-5-1-max'}),
    CursorModel(id='claude-fable-5-1-thinking', name='Claude Fable 5.1 Thinking (NO ZDR)', default='high', variants={'low': 'claude-fable-5-1-thinking-low', 'medium': 'claude-fable-5-1-thinking-medium', 'high': 'claude-fable-5-1-thinking-high', 'xhigh': 'claude-fable-5-1-thinking-xhigh', 'max': 'claude-fable-5-1-thinking-max'}),
    CursorModel(id='claude-fable-5', name='Claude Fable 5 (NO ZDR)', default='high', variants={'low': 'claude-fable-5-low', 'medium': 'claude-fable-5-medium', 'high': 'claude-fable-5-high', 'xhigh': 'claude-fable-5-xhigh', 'max': 'claude-fable-5-max'}),
    CursorModel(id='claude-fable-5-thinking', name='Claude Fable 5 Thinking (NO ZDR)', default='high', variants={'low': 'claude-fable-5-thinking-low', 'medium': 'claude-fable-5-thinking-medium', 'high': 'claude-fable-5-thinking-high', 'xhigh': 'claude-fable-5-thinking-xhigh', 'max': 'claude-fable-5-thinking-max'}),
    CursorModel(id='claude-opus-5-5', name='Claude Opus 5.5', default='medium', variants={'low': 'claude-opus-5-5-low', 'medium': 'claude-opus-5-5-medium', 'high': 'claude-opus-5-5-high', 'xhigh': 'claude-opus-5-5-xhigh', 'max': 'claude-opus-5-5-max'}),
    CursorModel(id='claude-opus-5-5-fast', name='Claude Opus 5.5 Fast', default='medium', variants={'low': 'claude-opus-5-5-low-fast', 'medium': 'claude-opus-5-5-medium-fast', 'high': 'claude-opus-5-5-high-fast', 'xhigh': 'claude-opus-5-5-xhigh-fast', 'max': 'claude-opus-5-5-max-fast'}),
    CursorModel(id='claude-opus-5', name='Claude Opus 5', default='high', variants={'low': 'claude-opus-5-low', 'medium': 'claude-opus-5-medium', 'high': 'claude-opus-5-high'}),
    CursorModel(id='claude-opus-5-thinking', name='Claude Opus 5 Thinking', default='high', variants={'low': 'claude-opus-5-thinking-low', 'medium': 'claude-opus-5-thinking-medium', 'high': 'claude-opus-5-thinking-high', 'xhigh': 'claude-opus-5-thinking-xhigh', 'max': 'claude-opus-5-thinking-max'}),
    CursorModel(id='claude-opus-5-fast', name='Claude Opus 5 Fast', default='high', variants={'low': 'claude-opus-5-low-fast', 'medium': 'claude-opus-5-medium-fast', 'high': 'claude-opus-5-high-fast'}),
    CursorModel(id='claude-opus-5-thinking-fast', name='Claude Opus 5 Thinking Fast', default='high', variants={'low': 'claude-opus-5-thinking-low-fast', 'medium': 'claude-opus-5-thinking-medium-fast', 'high': 'claude-opus-5-thinking-high-fast', 'xhigh': 'claude-opus-5-thinking-xhigh-fast', 'max': 'claude-opus-5-thinking-max-fast'}),
    CursorModel(id='claude-opus-4-8', name='Claude Opus 4.8', default='high', variants={'low': 'claude-opus-4-8-low', 'medium': 'claude-opus-4-8-medium', 'high': 'claude-opus-4-8-high', 'xhigh': 'claude-opus-4-8-xhigh', 'max': 'claude-opus-4-8-max'}),
    CursorModel(id='claude-opus-4-8-thinking', name='Claude Opus 4.8 Thinking', default='high', variants={'low': 'claude-opus-4-8-thinking-low', 'medium': 'claude-opus-4-8-thinking-medium', 'high': 'claude-opus-4-8-thinking-high', 'xhigh': 'claude-opus-4-8-thinking-xhigh', 'max': 'claude-opus-4-8-thinking-max'}),
    CursorModel(id='claude-opus-4-8-fast', name='Claude Opus 4.8 Fast', default='high', variants={'low': 'claude-opus-4-8-low-fast', 'medium': 'claude-opus-4-8-medium-fast', 'high': 'claude-opus-4-8-high-fast', 'xhigh': 'claude-opus-4-8-xhigh-fast', 'max': 'claude-opus-4-8-max-fast'}),
    CursorModel(id='claude-opus-4-8-thinking-fast', name='Claude Opus 4.8 Thinking Fast', default='high', variants={'low': 'claude-opus-4-8-thinking-low-fast', 'medium': 'claude-opus-4-8-thinking-medium-fast', 'high': 'claude-opus-4-8-thinking-high-fast', 'xhigh': 'claude-opus-4-8-thinking-xhigh-fast', 'max': 'claude-opus-4-8-thinking-max-fast'}),
    CursorModel(id='claude-opus-4-7', name='Claude Opus 4.7', default='xhigh', variants={'low': 'claude-opus-4-7-low', 'medium': 'claude-opus-4-7-medium', 'high': 'claude-opus-4-7-high', 'xhigh': 'claude-opus-4-7-xhigh', 'max': 'claude-opus-4-7-max'}),
    CursorModel(id='claude-opus-4-7-thinking', name='Claude Opus 4.7 Thinking', default='xhigh', variants={'low': 'claude-opus-4-7-thinking-low', 'medium': 'claude-opus-4-7-thinking-medium', 'high': 'claude-opus-4-7-thinking-high', 'xhigh': 'claude-opus-4-7-thinking-xhigh', 'max': 'claude-opus-4-7-thinking-max'}),
    CursorModel(id='claude-opus-4-7-fast', name='Claude Opus 4.7 Fast', default='xhigh', variants={'low': 'claude-opus-4-7-low-fast', 'medium': 'claude-opus-4-7-medium-fast', 'high': 'claude-opus-4-7-high-fast', 'xhigh': 'claude-opus-4-7-xhigh-fast', 'max': 'claude-opus-4-7-max-fast'}),
    CursorModel(id='claude-opus-4-7-thinking-fast', name='Claude Opus 4.7 Thinking Fast', default='xhigh', variants={'low': 'claude-opus-4-7-thinking-low-fast', 'medium': 'claude-opus-4-7-thinking-medium-fast', 'high': 'claude-opus-4-7-thinking-high-fast', 'xhigh': 'claude-opus-4-7-thinking-xhigh-fast', 'max': 'claude-opus-4-7-thinking-max-fast'}),
    CursorModel(id='claude-4.6-opus', name='Claude Opus 4.6', default='high', variants={'high': 'claude-4.6-opus-high', 'max': 'claude-4.6-opus-max'}),
    CursorModel(id='claude-4.6-opus-thinking', name='Claude Opus 4.6 Thinking', default='high', variants={'high': 'claude-4.6-opus-high-thinking', 'max': 'claude-4.6-opus-max-thinking'}),
    CursorModel(id='claude-4.5-opus', name='Claude Opus 4.5', default='high', variants={'high': 'claude-4.5-opus-high'}),
    CursorModel(id='claude-4.5-opus-thinking', name='Claude Opus 4.5 Thinking', default='high', variants={'high': 'claude-4.5-opus-high-thinking'}),
    CursorModel(id='claude-sonnet-5-5', name='Claude Sonnet 5.5', default='medium', variants={'low': 'claude-sonnet-5-5-low', 'medium': 'claude-sonnet-5-5-medium', 'high': 'claude-sonnet-5-5-high', 'xhigh': 'claude-sonnet-5-5-xhigh', 'max': 'claude-sonnet-5-5-max'}),
    CursorModel(id='claude-sonnet-5', name='Claude Sonnet 5', default='high', variants={'low': 'claude-sonnet-5-low', 'medium': 'claude-sonnet-5-medium', 'high': 'claude-sonnet-5-high', 'xhigh': 'claude-sonnet-5-xhigh', 'max': 'claude-sonnet-5-max'}),
    CursorModel(id='claude-sonnet-5-thinking', name='Claude Sonnet 5 Thinking', default='high', variants={'low': 'claude-sonnet-5-thinking-low', 'medium': 'claude-sonnet-5-thinking-medium', 'high': 'claude-sonnet-5-thinking-high', 'xhigh': 'claude-sonnet-5-thinking-xhigh', 'max': 'claude-sonnet-5-thinking-max'}),
    CursorModel(id='claude-4.6-sonnet', name='Claude Sonnet 4.6', default='medium', variants={'medium': 'claude-4.6-sonnet-medium'}),
    CursorModel(id='claude-4.6-sonnet-thinking', name='Claude Sonnet 4.6 Thinking', default='medium', variants={'medium': 'claude-4.6-sonnet-medium-thinking'}),
    CursorModel(id='claude-4.5-sonnet', name='Claude Sonnet 4.5', default='', variants={'': 'claude-4.5-sonnet'}),
    CursorModel(id='claude-4.5-sonnet-thinking', name='Claude Sonnet 4.5 Thinking', default='', variants={'': 'claude-4.5-sonnet-thinking'}),
    CursorModel(id='claude-4-sonnet', name='Claude Sonnet 4', default='', variants={'': 'claude-4-sonnet'}),
    CursorModel(id='claude-4-sonnet-thinking', name='Claude Sonnet 4 Thinking', default='', variants={'': 'claude-4-sonnet-thinking'}),
    CursorModel(id='claude-haiku-5-5', name='Claude Haiku 5.5', default='medium', variants={'low': 'claude-haiku-5-5-low', 'medium': 'claude-haiku-5-5-medium', 'high': 'claude-haiku-5-5-high', 'xhigh': 'claude-haiku-5-5-xhigh', 'max': 'claude-haiku-5-5-max'}),
    CursorModel(id='claude-haiku-5-5-thinking', name='Claude Haiku 5.5 Thinking', default='medium', variants={'low': 'claude-haiku-5-5-thinking-low', 'medium': 'claude-haiku-5-5-thinking-medium', 'high': 'claude-haiku-5-5-thinking-high', 'xhigh': 'claude-haiku-5-5-thinking-xhigh', 'max': 'claude-haiku-5-5-thinking-max'}),
    CursorModel(id='gpt-5.6-sol', name='GPT-5.6 Sol', default='medium', variants={'none': 'gpt-5.6-sol-none', 'low': 'gpt-5.6-sol-low', 'medium': 'gpt-5.6-sol-medium', 'high': 'gpt-5.6-sol-high', 'xhigh': 'gpt-5.6-sol-xhigh', 'max': 'gpt-5.6-sol-max'}),
    CursorModel(id='gpt-5.6-sol-fast', name='GPT-5.6 Sol Fast', default='medium', variants={'none': 'gpt-5.6-sol-none-fast', 'low': 'gpt-5.6-sol-low-fast', 'medium': 'gpt-5.6-sol-medium-fast', 'high': 'gpt-5.6-sol-high-fast', 'xhigh': 'gpt-5.6-sol-xhigh-fast', 'max': 'gpt-5.6-sol-max-fast'}),
    CursorModel(id='gpt-5.6-terra', name='GPT-5.6 Terra', default='medium', variants={'none': 'gpt-5.6-terra-none', 'low': 'gpt-5.6-terra-low', 'medium': 'gpt-5.6-terra-medium', 'high': 'gpt-5.6-terra-high', 'xhigh': 'gpt-5.6-terra-xhigh', 'max': 'gpt-5.6-terra-max'}),
    CursorModel(id='gpt-5.6-terra-fast', name='GPT-5.6 Terra Fast', default='medium', variants={'none': 'gpt-5.6-terra-none-fast', 'low': 'gpt-5.6-terra-low-fast', 'medium': 'gpt-5.6-terra-medium-fast', 'high': 'gpt-5.6-terra-high-fast', 'xhigh': 'gpt-5.6-terra-xhigh-fast', 'max': 'gpt-5.6-terra-max-fast'}),
    CursorModel(id='gpt-5.6-luna', name='GPT-5.6 Luna', default='medium', variants={'none': 'gpt-5.6-luna-none', 'low': 'gpt-5.6-luna-low', 'medium': 'gpt-5.6-luna-medium', 'high': 'gpt-5.6-luna-high', 'xhigh': 'gpt-5.6-luna-xhigh', 'max': 'gpt-5.6-luna-max'}),
    CursorModel(id='gpt-5.6-luna-fast', name='GPT-5.6 Luna Fast', default='medium', variants={'none': 'gpt-5.6-luna-none-fast', 'low': 'gpt-5.6-luna-low-fast', 'medium': 'gpt-5.6-luna-medium-fast', 'high': 'gpt-5.6-luna-high-fast', 'xhigh': 'gpt-5.6-luna-xhigh-fast', 'max': 'gpt-5.6-luna-max-fast'}),
    CursorModel(id='gpt-5.5', name='GPT-5.5', default='medium', variants={'none': 'gpt-5.5-none', 'low': 'gpt-5.5-low', 'medium': 'gpt-5.5-medium', 'high': 'gpt-5.5-high', 'xhigh': 'gpt-5.5-extra-high'}),
    CursorModel(id='gpt-5.5-fast', name='GPT-5.5 Fast', default='medium', variants={'none': 'gpt-5.5-none-fast', 'low': 'gpt-5.5-low-fast', 'medium': 'gpt-5.5-medium-fast', 'high': 'gpt-5.5-high-fast', 'xhigh': 'gpt-5.5-extra-high-fast'}),
    CursorModel(id='gpt-5.4', name='GPT-5.4', default='medium', variants={'low': 'gpt-5.4-low', 'medium': 'gpt-5.4-medium', 'high': 'gpt-5.4-high', 'xhigh': 'gpt-5.4-xhigh'}),
    CursorModel(id='gpt-5.4-fast', name='GPT-5.4 Fast', default='medium', variants={'medium': 'gpt-5.4-medium-fast', 'high': 'gpt-5.4-high-fast', 'xhigh': 'gpt-5.4-xhigh-fast'}),
    CursorModel(id='gpt-5.4-mini', name='GPT-5.4 Mini', default='medium', variants={'none': 'gpt-5.4-mini-none', 'low': 'gpt-5.4-mini-low', 'medium': 'gpt-5.4-mini-medium', 'high': 'gpt-5.4-mini-high', 'xhigh': 'gpt-5.4-mini-xhigh'}),
    CursorModel(id='gpt-5.4-nano', name='GPT-5.4 Nano', default='medium', variants={'none': 'gpt-5.4-nano-none', 'low': 'gpt-5.4-nano-low', 'medium': 'gpt-5.4-nano-medium', 'high': 'gpt-5.4-nano-high', 'xhigh': 'gpt-5.4-nano-xhigh'}),
    CursorModel(id='gpt-5.3-codex', name='Codex 5.3', default='medium', variants={'low': 'gpt-5.3-codex-low', 'medium': 'gpt-5.3-codex', 'high': 'gpt-5.3-codex-high', 'xhigh': 'gpt-5.3-codex-xhigh'}),
    CursorModel(id='gpt-5.3-codex-fast', name='Codex 5.3 Fast', default='medium', variants={'low': 'gpt-5.3-codex-low-fast', 'medium': 'gpt-5.3-codex-fast', 'high': 'gpt-5.3-codex-high-fast', 'xhigh': 'gpt-5.3-codex-xhigh-fast'}),
    CursorModel(id='gpt-5.2', name='GPT-5.2', default='medium', variants={'low': 'gpt-5.2-low', 'medium': 'gpt-5.2', 'high': 'gpt-5.2-high', 'xhigh': 'gpt-5.2-xhigh'}),
    CursorModel(id='gpt-5.2-fast', name='GPT-5.2 Fast', default='medium', variants={'low': 'gpt-5.2-low-fast', 'medium': 'gpt-5.2-fast', 'high': 'gpt-5.2-high-fast', 'xhigh': 'gpt-5.2-xhigh-fast'}),
    CursorModel(id='gpt-5.1', name='GPT-5.1', default='medium', variants={'low': 'gpt-5.1-low', 'medium': 'gpt-5.1', 'high': 'gpt-5.1-high'}),
    CursorModel(id='gpt-5-mini', name='GPT-5 Mini', default='', variants={'': 'gpt-5-mini'}),
    CursorModel(id='gemini-4-neon', name='Gemini 4 Neon', default='medium', variants={'low': 'gemini-4-neon-low', 'medium': 'gemini-4-neon-medium', 'high': 'gemini-4-neon-high', 'xhigh': 'gemini-4-neon-xhigh'}),
    CursorModel(id='gemini-4-carbon', name='Gemini 4 Carbon', default='medium', variants={'low': 'gemini-4-carbon-low', 'medium': 'gemini-4-carbon-medium', 'high': 'gemini-4-carbon-high'}),
    CursorModel(id='gemini-4-hydrogen', name='Gemini 4 Hydrogen', default='medium', variants={'low': 'gemini-4-hydrogen-low', 'medium': 'gemini-4-hydrogen-medium', 'high': 'gemini-4-hydrogen-high', 'xhigh': 'gemini-4-hydrogen-xhigh'}),
    CursorModel(id='gemini-4-argon', name='Gemini 4 Argon', default='medium', variants={'low': 'gemini-4-argon-low', 'medium': 'gemini-4-argon-medium', 'high': 'gemini-4-argon-high'}),
    CursorModel(id='gemini-3.8-flash', name='Gemini 3.8 Flash', default='medium', variants={'low': 'gemini-3.8-flash-low', 'medium': 'gemini-3.8-flash-medium', 'high': 'gemini-3.8-flash-high'}),
    CursorModel(id='gemini-3.7-flash', name='Gemini 3.7 Flash', default='high', variants={'low': 'gemini-3.7-flash-low', 'medium': 'gemini-3.7-flash-medium', 'high': 'gemini-3.7-flash-high'}),
    CursorModel(id='gemini-3.6-flash', name='Gemini 3.6 Flash', default='high', variants={'minimal': 'gemini-3.6-flash-minimal', 'low': 'gemini-3.6-flash-low', 'medium': 'gemini-3.6-flash-medium', 'high': 'gemini-3.6-flash-high'}),
    CursorModel(id='gemini-3.5-flash', name='Gemini 3.5 Flash', default='', variants={'': 'gemini-3.5-flash'}),
    CursorModel(id='gemini-3.1-pro', name='Gemini 3.1 Pro', default='', variants={'': 'gemini-3.1-pro'}),
    CursorModel(id='gemini-3-flash', name='Gemini 3 Flash', default='', variants={'': 'gemini-3-flash'}),
    CursorModel(id='kimi-k3', name='Kimi K3', default='max', variants={'low': 'kimi-k3-low', 'high': 'kimi-k3-high', 'max': 'kimi-k3-max'}),
    CursorModel(id='kimi-k2.7-code', name='Kimi K2.7 Code', default='', variants={'': 'kimi-k2.7-code'}),
    CursorModel(id='deepseek-v41-flash-1017', name='DeepSeek V4.1 Flash 1017', default='medium', variants={'none': 'deepseek-v41-flash-1017-none', 'low': 'deepseek-v41-flash-1017-low', 'medium': 'deepseek-v41-flash-1017-medium', 'high': 'deepseek-v41-flash-1017-high', 'max': 'deepseek-v41-flash-1017-max'}),
    CursorModel(id='glm-5.2', name='GLM 5.2', default='high', variants={'high': 'glm-5.2-high', 'max': 'glm-5.2-max'}),
    CursorModel(id='muse-spark-1.3', name='Muse Spark 1.3', default='high', variants={'minimal': 'muse-spark-1.3-minimal', 'low': 'muse-spark-1.3-low', 'medium': 'muse-spark-1.3-medium', 'high': 'muse-spark-1.3-high', 'xhigh': 'muse-spark-1.3-xhigh', 'max': 'muse-spark-1.3-max'}),
    CursorModel(id='muse-wonder-1.0', name='Muse Wonder', default='medium', variants={'minimal': 'muse-wonder-1.0-minimal', 'low': 'muse-wonder-1.0-low', 'medium': 'muse-wonder-1.0-medium', 'high': 'muse-wonder-1.0-high', 'xhigh': 'muse-wonder-1.0-xhigh', 'max': 'muse-wonder-1.0-max'}),
]

CURSOR_MODEL_BY_ID: dict[str, CursorModel] = {}
CURSOR_MODEL_BY_VARIANT: dict[str, CursorModel] = {}
for _model in CURSOR_MODELS:
    CURSOR_MODEL_BY_ID[_model.id] = _model
    for _variant_id in _model.variants.values():
        CURSOR_MODEL_BY_VARIANT[_variant_id] = _model


def cursor_models() -> list[CursorModel]:
    return list(CURSOR_MODELS)


def cursor_model_family(model_id: str) -> tuple[CursorModel, bool]:
    model = CURSOR_MODEL_BY_VARIANT.get(model_id)
    if model is None:
        return CursorModel(), False
    return model, True


def _effort_levels() -> list[str]:
    return domain.user.ExecutorEffortLevels["cursor"]


def cursor_model_efforts(model_id: str, catalog: list[Any] | None = None) -> list[str] | None:
    model, ok = lookup_cursor_family(model_id, catalog or [])
    if not ok:
        return None
    out: list[str] = []
    for effort in _effort_levels():
        if effort in model.variants:
            out.append(effort)
    return out if out else None


def cursor_model_id(model_id: str, effort: str, catalog: list[Any] | None = None) -> str:
    model, ok = lookup_cursor_family(model_id, catalog or [])
    if ok:
        return cursor_variant_id(model, effort)
    return model_id


def cursor_variant_id(model: CursorModel, effort: str) -> str:
    raw = model.variants.get("")
    if raw is not None:
        return raw
    raw = model.variants.get(effort)
    if raw is not None:
        return raw
    levels = _effort_levels()
    want = levels.index(effort) if effort in levels else -1
    if want < 0:
        return model.variants.get(model.default, "")
    best, distance = model.default, len(levels)
    for i, level in enumerate(levels):
        if level in model.variants and abs(i - want) <= distance:
            best, distance = level, abs(i - want)
    return model.variants.get(best, "")


CURSOR_EFFORT_SUFFIXES = [
    ("extra-high", "xhigh"),
    ("minimal", "minimal"),
    ("medium", "medium"),
    ("xhigh", "xhigh"),
    ("ultra", "ultra"),
    ("high", "high"),
    ("none", "none"),
    ("max", "max"),
    ("low", "low"),
]

CURSOR_EFFORT_NAME_SUFFIXES = [
    "Extra High",
    "Minimal",
    "Medium",
    "Xhigh",
    "Ultra",
    "High",
    "None",
    "Max",
    "Low",
]


def _entry_field(entry: Any, name: str, default: Any = None) -> Any:
    if isinstance(entry, dict):
        return entry.get(name, default)
    return getattr(entry, name, default)


def lookup_cursor_family(model_id: str, catalog: list[Any]) -> tuple[CursorModel, bool]:
    model = CURSOR_MODEL_BY_ID.get(model_id)
    if model is not None:
        return model, True
    for entry in catalog:
        if _entry_field(entry, "id") != model_id:
            continue
        efforts = _entry_field(entry, "efforts", None) or {}
        if len(efforts) == 0:
            continue
        variants: dict[str, str] = {}
        for effort, raw in efforts.items():
            raw_text = str(raw).strip()
            if cursor_effort_token(str(effort)) != "" and raw_text != "":
                variants[str(effort)] = raw_text
        if len(variants) == 0:
            return CursorModel(), False
        default = str(_entry_field(entry, "default_effort", "") or "")
        if default not in variants:
            default = inferred_cursor_default(variants)
        return (
            CursorModel(
                id=model_id,
                name=str(_entry_field(entry, "name", "") or ""),
                default=default,
                variants=variants,
            ),
            True,
        )
    return CursorModel(), False


def cursor_effort_token(effort: str) -> str:
    if effort.strip() in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
        return effort
    return ""


def split_cursor_effort_id(model_id: str) -> tuple[str, str, bool]:
    fast = False
    if model_id.endswith("-fast") and model_id[:-5] != "":
        model_id, fast = model_id[:-5], True
    for token, effort in CURSOR_EFFORT_SUFFIXES:
        suffix = "-" + token
        if not model_id.endswith(suffix):
            continue
        base = model_id[: -len(suffix)]
        if base == "":
            continue
        if fast:
            base += "-fast"
        return base, effort, True
    return "", "", False


def strip_cursor_effort_name(name: str) -> str:
    name = name.strip()
    notes = ""
    while name.endswith(")"):
        open_index = name.rfind(" (")
        if open_index <= 0:
            break
        notes = name[open_index:] + notes
        name = name[:open_index].strip()
    fast = False
    if name.endswith(" Fast") and name[:-5].strip() != "":
        name, fast = name[:-5].strip(), True
    for suffix in CURSOR_EFFORT_NAME_SUFFIXES:
        if len(name) <= len(suffix) + 1 or name[len(name) - len(suffix) - 1] != " ":
            continue
        if name[-len(suffix) :].lower() == suffix.lower():
            name = name[: -len(suffix)].strip()
            break
    if fast:
        name += " Fast"
    return name + notes


def inferred_cursor_default(variants: dict[str, str]) -> str:
    if "medium" in variants:
        return "medium"
    levels = _effort_levels()
    want = levels.index("medium") if "medium" in levels else -1
    best, distance, best_index = "", len(levels) + 1, -1
    for i, level in enumerate(levels):
        if level not in variants:
            continue
        gap = abs(i - want)
        if best == "" or gap < distance or (gap == distance and i > best_index):
            best, distance, best_index = level, gap, i
    return best


def fold_cursor_cli_models(models: list[Any]) -> list[Any]:
    from ..domain.models import CLIModel

    present, groups, tail = scan_cursor_cli_models(models)
    dynamic = merge_plain_cursor_families(tail, groups)
    out: list[Any] = []
    for family in CURSOR_MODELS:
        if present.get(family.id):
            out.append(CLIModel(id=family.id, name=family.name))
    for item in dynamic:
        if not item.family:
            out.append(item.plain)
            continue
        out.append(cursor_family_row(item.id, groups[item.id]))
    return out


@dataclass
class CursorFamilyGroup:
    name: str = ""
    variants: dict[str, str] = field(default_factory=dict)


@dataclass
class CursorModelSlot:
    family: bool = False
    id: str = ""
    plain: Any = None


def scan_cursor_cli_models(
    models: list[Any],
) -> tuple[dict[str, bool], dict[str, CursorFamilyGroup], list[CursorModelSlot]]:
    from ..domain.models import CLIModel

    present: dict[str, bool] = {}
    groups: dict[str, CursorFamilyGroup] = {}
    tail: list[CursorModelSlot] = []
    seen: dict[str, bool] = {}
    for model in models:
        model_id = str(_entry_field(model, "id", "") or "").strip()
        if model_id == "":
            continue
        family, ok = cursor_model_family(model_id)
        if ok:
            present[family.id] = True
            continue
        family_id, effort, split = split_cursor_effort_id(model_id)
        if split:
            if family_id in CURSOR_MODEL_BY_ID:
                present[family_id] = True
                continue
            group = groups.get(family_id)
            if group is None:
                group = CursorFamilyGroup(variants={})
                groups[family_id] = group
                if not seen.get("family:" + family_id):
                    seen["family:" + family_id] = True
                    tail.append(CursorModelSlot(family=True, id=family_id))
            if effort not in group.variants:
                group.variants[effort] = model_id
            stripped = strip_cursor_effort_name(str(_entry_field(model, "name", "") or ""))
            if stripped != "" and (group.name == "" or effort == "medium"):
                group.name = stripped
            continue
        if seen.get("plain:" + model_id):
            continue
        seen["plain:" + model_id] = True
        tail.append(
            CursorModelSlot(
                family=False,
                id=model_id,
                plain=CLIModel(id=model_id, name=str(_entry_field(model, "name", "") or "").strip()),
            )
        )
    return present, groups, tail


def merge_plain_cursor_families(
    tail: list[CursorModelSlot], groups: dict[str, CursorFamilyGroup]
) -> list[CursorModelSlot]:
    dynamic: list[CursorModelSlot] = []
    for item in tail:
        if item.family:
            dynamic.append(item)
            continue
        group = groups.get(item.id)
        if group is None:
            dynamic.append(item)
            continue
        if "medium" not in group.variants:
            group.variants["medium"] = item.id
            if item.plain is not None and item.plain.name != "":
                group.name = item.plain.name
    return dynamic


def cursor_family_row(model_id: str, group: CursorFamilyGroup) -> Any:
    from ..domain.models import CLIModel

    name = group.name
    if name == "":
        name = model_id
    variants = dict(group.variants)
    return CLIModel(
        id=model_id,
        name=name,
        efforts=variants,
        default_effort=inferred_cursor_default(variants),
    )