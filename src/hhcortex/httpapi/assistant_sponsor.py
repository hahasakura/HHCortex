"""Shared CodeBuddy sponsor key helpers."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from . import feature_model as fm

ASSISTANT_SPONSOR_LOGIN_ENV = "AGENTFLOW_CODEBUDDY_SPONSOR_LOGIN"
ASSISTANT_SPONSORED_MODEL = "deepseek-v4.1-flash"


@dataclass
class SharedCodeBuddyKey:
    api_key: str = ""
    internet_environment: str = "ioa"
    models: list[str] = field(default_factory=list)
    sponsor_id: int = 0

    def model(self, requested: str = "") -> tuple[str, bool]:
        value = (requested or "").strip()
        allowed = self.models or []
        if not allowed:
            return "", False
        if value in ("", fm.ASSISTANT_DEFAULT_MODEL):
            return allowed[0], True
        if value in allowed:
            return value, True
        return "", False


@dataclass
class AssistantModel:
    id: str = ""
    name: str = ""
    family: str = ""
    credits: str = ""
    efforts: list[str] = field(default_factory=list)
    engine: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "family": self.family,
            "credits": self.credits,
            "efforts": list(self.efforts),
        }
        if self.engine:
            out["engine"] = self.engine
        return out


@dataclass
class AssistantModelCatalog:
    default: str = ""
    custom_model: bool = False
    default_efforts: list[str] = field(default_factory=list)
    models: list[AssistantModel] = field(default_factory=list)
    sponsored_model: str = ""
    sponsored_models: list[str] = field(default_factory=list)
    engines: list[Any] = field(default_factory=list)
    preferences: Any = None
    cursor_models_pending: bool = False
    code_buddy_discovery_unavailable: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"default": self.default}
        if self.custom_model:
            out["customModel"] = True
        if self.default_efforts:
            out["defaultEfforts"] = list(self.default_efforts)
        out["models"] = [m.to_wire() if isinstance(m, AssistantModel) else m for m in self.models]
        if self.sponsored_model:
            out["sponsoredModel"] = self.sponsored_model
        if self.sponsored_models:
            out["sponsoredModels"] = list(self.sponsored_models)
        if self.engines:
            out["engines"] = self.engines
        if self.preferences is not None:
            out["preferences"] = self.preferences
        if self.cursor_models_pending:
            out["cursorModelsPending"] = True
        return out


def err_assistant_sponsored_model(models: list[str]) -> str:
    return "平台共享 CodeBuddy 仅允许以下模型：" + "、".join(models) + "。使用其他模型时，请选择已配置个人凭据的执行器"


def _repo_of(handler: Any) -> Any:
    return getattr(handler, "repo", None) or getattr(handler, "store", None)


class AssistantSponsorMixin:
    """Sponsor/shared-key helpers attached to AssistantHandlers."""

    def assistant_shared_key(self) -> tuple[SharedCodeBuddyKey, bool]:
        if self is None:
            return SharedCodeBuddyKey(), False
        repo = _repo_of(self)
        if repo is None:
            return SharedCodeBuddyKey(), False
        getter = getattr(repo, "shared_code_buddy_key", None)
        if getter is None:
            getter = getattr(repo, "SharedCodeBuddyKey", None)
        if getter is None:
            return SharedCodeBuddyKey(), False
        try:
            value = getter()
        except Exception:
            return SharedCodeBuddyKey(), False
        if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], bool):
            ok = value[1]
            value = value[0]
            if not ok or value is None:
                return SharedCodeBuddyKey(), False
        if value is None:
            return SharedCodeBuddyKey(), False
        if isinstance(value, dict):
            return (
                SharedCodeBuddyKey(
                    api_key=str(value.get("apiKey", value.get("api_key", "")) or ""),
                    internet_environment=str(
                        value.get("internetEnvironment", value.get("internet_environment", "")) or ""
                    ),
                    models=list(value.get("models") or []),
                    sponsor_id=int(value.get("sponsorId", value.get("sponsor_id", 0)) or 0),
                ),
                True,
            )
        models = getattr(value, "models", None) or []
        return (
            SharedCodeBuddyKey(
                api_key=str(getattr(value, "api_key", "") or getattr(value, "apiKey", "") or ""),
                internet_environment=str(
                    getattr(value, "internet_environment", "") or getattr(value, "internetEnvironment", "") or ""
                ),
                models=list(models),
                sponsor_id=int(getattr(value, "sponsor_id", 0) or getattr(value, "sponsorId", 0) or 0),
            ),
            True,
        )

    def assistant_chat_user(self, user: Any) -> tuple[Any, list[str] | None, bool]:
        if (getattr(user, "code_buddy_api_key", "") or "").strip() != "":
            return user, None, True
        key, found = self.assistant_shared_key()
        if not found or (key.sponsor_id != 0 and key.sponsor_id == getattr(user, "id", 0)):
            return user, None, False
        try:
            updated = replace(
                user,
                code_buddy_api_key=key.api_key,
                code_buddy_base_url="",
                code_buddy_internet_environment=key.internet_environment,
                code_buddy_models=[],
            )
        except Exception:
            updated = user
            for name, value in (
                ("code_buddy_api_key", key.api_key),
                ("code_buddy_base_url", ""),
                ("code_buddy_internet_environment", key.internet_environment),
                ("code_buddy_models", []),
            ):
                try:
                    setattr(updated, name, value)
                except Exception:
                    pass
        return updated, list(key.models), True

    async def uses_shared_key(self, user: Any) -> bool:
        if self is None or getattr(user, "id", 0) <= 0:
            return False
        repo = _repo_of(self)
        if repo is None:
            return False
        getter = getattr(repo, "user", None) or getattr(repo, "User", None)
        if getter is None:
            return False
        try:
            import inspect

            stored = getter(getattr(user, "id", 0))
            if inspect.isawaitable(stored):
                stored = await stored
        except Exception:
            return False
        if isinstance(stored, tuple):
            stored = stored[0] if stored and stored[0] is not None else None
        if stored is None:
            return False
        return (getattr(stored, "code_buddy_api_key", "") or "").strip() == ""

    async def chat_catalog(self, ctx: Any, user: Any) -> Any:
        from . import assistant_models as models_mod

        key, shared = self.assistant_shared_key()
        if not shared or not await self.uses_shared_key(user):
            catalog = models_mod.assistant_chat_catalog(
                getattr(user, "code_buddy_internet_environment", "") or "",
                getattr(user, "code_buddy_api_key", "") or "",
                None,
            )
            return await models_mod.with_code_buddy_personal_models(ctx, catalog, user)
        catalog = models_mod.assistant_chat_catalog(
            getattr(user, "code_buddy_internet_environment", "") or "",
            getattr(user, "code_buddy_api_key", "") or "",
            key.models,
        )
        return restrict_assistant_catalog(catalog, key.models)

    async def turn_catalog(self, ctx: Any, user: Any, model: str) -> Any:
        from . import assistant_models as models_mod

        catalog = await self.chat_catalog(ctx, user)
        model = (model or "").strip()
        if model == "" or assistant_catalog_lists(catalog, model):
            return catalog
        await models_mod.refresh_official_code_buddy_models(ctx, user)
        return await self.chat_catalog(ctx, user)


def assistant_sponsored_model_for(shared: list[str], requested: str) -> tuple[str, bool]:
    return SharedCodeBuddyKey(models=shared).model(requested)


def assistant_catalog_lists(catalog: Any, model_id: str) -> bool:
    for model in getattr(catalog, "models", []) or []:
        if (model.get("id") if isinstance(model, dict) else getattr(model, "id", "")) == model_id:
            return True
    return False


def restrict_assistant_catalog(catalog: Any, allowed: list[str]) -> Any:
    from .assistant_models import AssistantModel as _Model
    from .assistant_models import assistant_listed_model

    by_id: dict[str, Any] = {}
    for model in getattr(catalog, "models", []) or []:
        model_id = model.get("id") if isinstance(model, dict) else getattr(model, "id", "")
        by_id[model_id] = model
    restricted = AssistantModelCatalog(
        sponsored_model=getattr(catalog, "sponsored_model", ""),
        sponsored_models=list(getattr(catalog, "sponsored_models", []) or []),
    )
    for model_id in allowed:
        model = by_id.get(model_id)
        if model is None:
            model = assistant_listed_model(model_id, model_id, "")
        if isinstance(model, _Model) or hasattr(model, "to_wire"):
            restricted.models.append(model)
        else:
            restricted.models.append(model)
    if allowed:
        restricted.default = allowed[0]
    return restricted


class AssistantSponsorMixinAliases(AssistantSponsorMixin):
    pass


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "ASSISTANT_SPONSORED_MODEL",
    "ASSISTANT_SPONSOR_LOGIN_ENV",
    "AssistantModel",
    "AssistantModelCatalog",
    "AssistantSponsorMixin",
    "SharedCodeBuddyKey",
    "assistant_catalog_lists",
    "assistant_sponsored_model_for",
    "err_assistant_sponsored_model",
    "register_routes",
    "restrict_assistant_catalog",
]