"""Run control interrupts, promotion wakes and instance heartbeat."""

from __future__ import annotations

import asyncio
import hmac
import inspect
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

_log = logging.getLogger(__name__)

CONTROL_TOKEN_HEADER = "X-Agentflow-Control-Token"
QUEUED_RUN_PROMOTION_PATH = "/internal/runs/promote"


def _trim(value: str | None) -> str:
    return (value or "").strip()


def _trim_right_slash(value: str | None) -> str:
    return _trim(value).rstrip("/")


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


@dataclass
class ControlConfig:
    role: str = ""
    url: str = ""
    token: str = ""
    fallback_url: str = ""
    api_url: str = ""

    @property
    def Role(self) -> str:
        return self.role

    @property
    def URL(self) -> str:
        return self.url


async def _post_run_interrupt(
    base_url: str, run_id: str, token: str, timeout: float = 0.8
) -> None:
    base_url = _trim(base_url)
    run_id = _trim(run_id)
    if base_url == "" or run_id == "":
        return
    url = (
        base_url.rstrip("/")
        + "/internal/runs/"
        + quote(run_id, safe="")
        + "/interrupt"
    )
    headers: dict[str, str] = {}
    if token != "":
        headers[CONTROL_TOKEN_HEADER] = token
    try:
        import httpx

        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=False
        ) as client:
            resp = await client.post(url, headers=headers)
            if resp.status_code >= 300:
                _log.warning(
                    "run control notify %s: worker returned %s", run_id, resp.status_code
                )
    except Exception as err:
        _log.warning("run control notify %s: %s", run_id, err)


def http_run_control_notify(
    base_url: str, token: str
) -> Callable[[str], Any]:
    base = _trim_right_slash(base_url)

    def notify(run_id: str) -> Any:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            return loop.create_task(_post_run_interrupt(base, run_id, token))

        def runner() -> None:
            asyncio.run(_post_run_interrupt(base, run_id, token))

        import threading

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        return thread

    return notify


class RunControlMixin:
    """Engine methods for run control."""

    def configure_control(self, cfg: ControlConfig | dict[str, Any]) -> None:
        if isinstance(cfg, dict):
            cfg = ControlConfig(
                role=cfg.get("role", ""),
                url=cfg.get("url", ""),
                token=cfg.get("token", ""),
                fallback_url=cfg.get("fallback_url", cfg.get("fallbackURL", "")),
                api_url=cfg.get("api_url", cfg.get("apiURL", "")),
            )
        elif not isinstance(cfg, ControlConfig):
            cfg = ControlConfig()
        with self.mu:
            self.control_role = _trim(cfg.role)
            self.control_url = _trim_right_slash(cfg.url)
            self.control_token = _trim(cfg.token)
            self.workspace_control_base = _trim_right_slash(cfg.api_url)
            self.fallback_worker_url = _trim_right_slash(cfg.fallback_url)
            if self.control_client is None:
                self.control_client = {"timeout": 0.8}

    def set_run_control_notify(self, fn: Callable[[str], Any] | None) -> None:
        with self.mu:
            self.run_control_notify = fn

    def _control_token_ok_value(self, got: str, want: str) -> bool:
        if want == "":
            return True
        if len(got) != len(want):
            return False
        return hmac.compare_digest(got.encode("utf-8"), want.encode("utf-8"))

    async def run_control_urls(self, run_id: str, fallback: str) -> list[str]:
        if run_id != "":
            try:
                r = await self.repo.runs.run_state(run_id)
            except Exception:
                r = None
            if r is not None:
                owner = getattr(r, "owner_instance_id", "") or ""
                if owner:
                    u = await self.repo.engine_instances.engine_instance_control_url(owner)
                    if u != "":
                        return [u]
        seen: set[str] = set()
        urls: list[str] = []

        def add(u: str) -> None:
            u = _trim_right_slash(u)
            if u == "" or u in seen:
                return
            seen.add(u)
            urls.append(u)

        for u in await self.repo.engine_instances.live_worker_control_urls():
            add(u)
        add(fallback)
        return urls

    async def notify_run_control(self, run_id: str) -> None:
        with self.mu:
            fn = self.run_control_notify
            fallback = self.fallback_worker_url
            token = self.control_token
        if _trim(run_id) == "":
            return
        if fn is not None:
            result = fn(run_id)
            await _maybe_await(result)
            return
        urls = await self.run_control_urls(run_id, fallback)
        if not urls:
            return
        await asyncio.gather(
            *(_post_run_interrupt(u, run_id, token) for u in urls),
            return_exceptions=True,
        )

    async def promote_queued_runs_async(self) -> None:
        if self.executes():
            self.wake_run_claim_loop()
            return
        with self.mu:
            fallback = self.fallback_worker_url
            token = self.control_token
            client = self.control_client
        if token == "" or client is None:
            return
        urls = await self.run_control_urls("", fallback)
        if not urls:
            return

        async def post_all() -> None:
            try:
                import httpx

                async with httpx.AsyncClient(
                    timeout=0.8, follow_redirects=False
                ) as http:
                    for base in urls:
                        try:
                            resp = await http.post(
                                base + QUEUED_RUN_PROMOTION_PATH,
                                headers={CONTROL_TOKEN_HEADER: token},
                            )
                            if resp.status_code == 204:
                                return
                        except Exception:
                            continue
            except Exception:
                return

        loop = asyncio.get_running_loop()
        loop.create_task(post_all())

    def handle_queued_run_promotion(self, token_header: str) -> tuple[int, str]:
        if not self.service_token_ok(token_header):
            return 401, "unauthorized\n"
        if not self.executes():
            return 503, "execution disabled\n"
        self.wake_run_claim_loop()
        return 204, ""

    async def start_instance_heartbeat(self, ctx: Any = None) -> asyncio.Task | None:
        await self.heartbeat_instance()
        if ctx is not None and getattr(ctx, "is_set", lambda: False)():
            return None
        with self.mu:
            interval = (self.lease_ttl.total_seconds() if self.lease_ttl else 0) / 3
        if interval <= 0:
            interval = 1.0

        async def loop() -> None:
            while True:
                try:
                    await asyncio.sleep(interval)
                except asyncio.CancelledError:
                    return
                if ctx is not None and getattr(ctx, "is_set", lambda: False)():
                    return
                await self.heartbeat_instance()

        task = asyncio.create_task(loop())
        self._heartbeat_task = task
        return task

    async def heartbeat_instance(self) -> None:
        with self.mu:
            instance_id = self.instance_id
            role = self.control_role
            control_url = self.control_url
            host = self.workspace_host
            ttl = self.lease_ttl
        if control_url == "" or instance_id == "":
            return
        if role == "":
            role = "worker"
        if ttl is None or ttl.total_seconds() <= 0:
            import datetime as dt

            ttl = dt.timedelta(seconds=30)
        try:
            from hhcortex.repo.engine_instances import EngineInstance

            await self.repo.engine_instances.heartbeat_engine_instance(
                EngineInstance(
                    instance_id=instance_id,
                    role=role,
                    control_url=control_url,
                    workspace_host=host,
                ),
                ttl,
            )
        except Exception as err:
            _log.warning("engine instance heartbeat: %s", err)

    async def interrupt(self, run_id: str) -> bool:
        if _trim(run_id) == "":
            return False
        if not await self.run_control_requested(run_id):
            return False
        with self.mu:
            cancel = self.running.get(run_id)
        if cancel is None:
            return False
        try:
            if hasattr(cancel, "cancel"):
                cancel.cancel()
            elif callable(cancel):
                result = cancel()
                await _maybe_await(result)
        except Exception:
            pass
        return True

    async def handle_run_interrupt(self, token_header: str, run_id: str) -> tuple[int, str, dict[str, Any]]:
        if not self.control_token_ok(token_header):
            return 401, "unauthorized\n", {}
        run_id = _trim(run_id)
        if run_id == "":
            return 400, "run id required\n", {}
        interrupted = await self.interrupt(run_id)
        return 200, "", {"interrupted": interrupted}

    def control_token_ok(self, got: str) -> bool:
        with self.mu:
            want = self.control_token
        return self._control_token_ok_value(got, want)

    def internal_api(self) -> tuple[str, str]:
        with self.mu:
            return self.workspace_control_base, self.control_token

    def service_token_ok(self, got: str) -> bool:
        with self.mu:
            configured = self.control_token != ""
        return configured and self.control_token_ok(got)

    ConfigureControl = configure_control  # type: ignore[assignment]
    SetRunControlNotify = set_run_control_notify  # type: ignore[assignment]
    StartInstanceHeartbeat = start_instance_heartbeat  # type: ignore[assignment]
    HandleRunInterrupt = handle_run_interrupt  # type: ignore[assignment]
    InternalAPI = internal_api  # type: ignore[assignment]
    ServiceTokenOK = service_token_ok  # type: ignore[assignment]
    Interrupt = interrupt  # type: ignore[assignment]
    PromoteQueuedRunsAsync = promote_queued_runs_async  # type: ignore[assignment]
    HandleQueuedRunPromotion = handle_queued_run_promotion  # type: ignore[assignment]


__all__ = [
    "CONTROL_TOKEN_HEADER",
    "QUEUED_RUN_PROMOTION_PATH",
    "ControlConfig",
    "RunControlMixin",
    "http_run_control_notify",
]