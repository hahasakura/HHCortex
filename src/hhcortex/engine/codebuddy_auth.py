"""CodeBuddy credential selection and sponsored model policy."""

from __future__ import annotations

from hhcortex.domain.models import TelemetryEvent
from hhcortex.repo.users_aux import SPONSORED_CODEBUDDY_MODEL, SharedCodeBuddyKey

from ._common import maybe_await, repo_call


def _runtime_core():
    from hhcortex.runtime import core

    return core


def resolve_code_buddy_credential(store, user_id: int):
    # Kept for callers that can await; sync stores are not used by the Python
    # backend, so the async variant below is the public path.
    return _resolve_code_buddy_credential_sync(store, user_id)


def _resolve_code_buddy_credential_sync(store, user_id: int):
    core = _runtime_core()
    if store is None or user_id <= 0:
        return core.CodeBuddyCredential()
    user = store.user(user_id) if hasattr(store, "user") else None
    if user is None:
        return core.CodeBuddyCredential()
    if (user.code_buddy_api_key or "").strip() != "":
        return core.codebuddy_user_credential(user)
    shared = store.shared_code_buddy_key() if hasattr(store, "shared_code_buddy_key") else None
    if isinstance(shared, tuple):
        shared = shared[0] if len(shared) > 1 and shared[1] else None
    if shared is None or (shared.sponsor_id != 0 and shared.sponsor_id == user.id):
        return core.CodeBuddyCredential(internet_environment=user.code_buddy_internet_environment)
    return core.CodeBuddyCredential(
        api_key=shared.api_key,
        internet_environment=shared.internet_environment,
        sponsored=True,
        sponsored_models=list(shared.models or []),
    )


async def resolve_code_buddy_credential_async(store, user_id: int):
    core = _runtime_core()
    if store is None or user_id <= 0:
        return core.CodeBuddyCredential()
    user = await _maybe_repo(store, "user", user_id, domain="users")
    if user is None:
        return core.CodeBuddyCredential()
    if (user.code_buddy_api_key or "").strip() != "":
        return core.codebuddy_user_credential(user)
    shared = await _maybe_repo(store, "shared_code_buddy_key", domain="users")
    if isinstance(shared, tuple):
        shared = shared[0] if len(shared) > 1 and shared[1] else None
    if shared is None or (shared.sponsor_id != 0 and shared.sponsor_id == user.id):
        return core.CodeBuddyCredential(internet_environment=user.code_buddy_internet_environment)
    return core.CodeBuddyCredential(
        api_key=shared.api_key,
        internet_environment=shared.internet_environment,
        sponsored=True,
        sponsored_models=list(shared.models or []),
    )


async def _maybe_repo(store, method: str, *args, domain: str | None = None):
    fn = getattr(store, method, None)
    if callable(fn):
        return await maybe_await(fn(*args))
    if domain:
        fn = getattr(getattr(store, domain, None), method, None)
        if callable(fn):
            return await maybe_await(fn(*args))
    return None


resolveCodeBuddyCredential = resolve_code_buddy_credential


def has_run_event(run, typ: str) -> bool:
    return any(getattr(event, "type", "") == typ for event in getattr(run, "events", []) or [])


hasRunEvent = has_run_event


class CodebuddyAuthMixin:
    async def _sponsored_run_state(self, run_id: str):
        try:
            state = await repo_call(self.repo, "run_state", run_id, domain="runs")
        except Exception:
            return None
        return state

    async def sponsored_executor(self, run_id: str, ex, models: list[str], sink):
        configured = (getattr(ex, "model", "") or "").strip()
        key = SharedCodeBuddyKey(models=list(models or []))
        model, allowed = key.model(configured)
        if not allowed:
            model, _ = key.model("")
        if model == "":
            model = SPONSORED_CODEBUDDY_MODEL
        ex.model = model
        message = "责任人未配置个人 CodeBuddy API Key，本节点使用平台共享 Key，模型 " + model
        if configured != "" and configured != model:
            message += "（角色配置的 " + configured + " 不在平台允许的模型中，本次不生效）"
        event = TelemetryEvent(
            category="model",
            name="model.sponsored",
            phase="start",
            message=message,
            provider=getattr(ex, "kind", ""),
            model=ex.model,
            attributes={"configuredModel": configured},
        )
        if sink is not None:
            sink(event)
        current = await self._sponsored_run_state(run_id)
        if current is not None and not has_run_event(current, "model.sponsored"):
            def mutate(r):
                if not has_run_event(r, "model.sponsored"):
                    text = (
                        "责任人未配置个人 CodeBuddy API Key，本次运行使用平台共享 Key，"
                        "只能使用平台管理员允许的模型（" + "、".join(models or []) + "）。"
                        "在个人配置中配置自己的 Key 后，可使用角色配置的任意模型"
                    )
                    self.event(r, "", "model.sponsored", text)

            update = getattr(self, "update_run", None)
            if callable(update):
                result = update(run_id, mutate)
                if hasattr(result, "__await__"):
                    await result
        return ex


__all__ = [
    "CodebuddyAuthMixin",
    "hasRunEvent",
    "has_run_event",
    "resolveCodeBuddyCredential",
    "resolve_code_buddy_credential",
    "resolve_code_buddy_credential_async",
]