"""Run preview plane HTTP handlers."""

from __future__ import annotations

import datetime as dt
import email.utils
import logging
import re
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .runs_helpers import (
    path_param,
    preview_serveable,
    public_preview,
    sorted_map,
    subrepo,
    wire_time,
)
from .server import HandlerBase

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"^[A-Za-z0-9!#$&+\-.^_`|~]+$")


def _format_media_type(value: str, params: dict[str, str]) -> str:
    """Build an attachment Content-Disposition value for filenames."""
    parts = [value]
    for key, raw in params.items():
        if raw == "":
            continue
        if _TOKEN_RE.match(raw):
            parts.append(f"{key}={raw}")
        else:
            escaped = raw.replace("\\", "\\\\").replace('"', '\\"')
            parts.append(f'{key}="{escaped}"')
    return "; ".join(parts)


def _http_date(value: dt.datetime | None) -> str:
    if value is None or getattr(value, "year", 0) <= 1:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return email.utils.format_datetime(value.astimezone(dt.UTC), usegmt=True)


def _matches(err: BaseException, *names: str) -> bool:
    for item in (err, getattr(err, "__cause__", None), getattr(err, "__context__", None)):
        if item is None:
            continue
        if type(item).__name__ in names:
            return True
    return False


async def _preview_service(handler: Any) -> Any:
    engine = getattr(handler, "engine", None)
    if engine is None:
        server = getattr(handler, "server", None)
        engine = getattr(server, "engine", None) if server is not None else None
    if engine is None:
        return None
    fn = getattr(engine, "preview", None)
    if not callable(fn):
        fn = getattr(engine, "Preview", None)
    if not callable(fn):
        return None
    svc = await gh.await_maybe(fn())
    return svc


async def _service_enabled(svc: Any) -> bool:
    if svc is None:
        return False
    fn = getattr(svc, "enabled", None) or getattr(svc, "Enabled", None)
    if callable(fn):
        return bool(await gh.await_maybe(fn()))
    return True


class PreviewsHandlers(HandlerBase):
    """previewsHandlers: preview lookup, download, sessions and backend updates."""

    def preview_host(self) -> Any:
        handler = self

        class PreviewHostMiddleware:
            def __init__(self, app: Any) -> None:
                self.app = app

            async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
                if scope.get("type") != "http":
                    await self.app(scope, receive, send)
                    return
                svc = await _preview_service(handler)
                if svc is None or not await _service_enabled(svc):
                    await self.app(scope, receive, send)
                    return
                request = Request(scope, receive)
                try:
                    from hhcortex.preview.path import parse_preview_path
                except Exception:
                    parse_preview_path = None
                parsed = None
                if parse_preview_path is not None:
                    try:
                        parsed = parse_preview_path(request.url.path)
                    except Exception:
                        parsed = None
                if not parsed or (isinstance(parsed, tuple) and len(parsed) >= 3 and not parsed[2]):
                    stray_fn = getattr(svc, "stray_navigation_target", None)
                    if callable(stray_fn):
                        target, stray = await gh.await_maybe(stray_fn(request))
                        if stray and target:
                            response = Response(status_code=303, headers={"location": str(target)})
                            await response(scope, receive, send)
                            return
                    await self.app(scope, receive, send)
                    return
                serve = getattr(svc, "serve_http", None) or getattr(svc, "ServeHTTP", None)
                if callable(serve):
                    result = await gh.await_maybe(serve(request))
                    if isinstance(result, Response):
                        await result(scope, receive, send)
                        return
                await self.app(scope, receive, send)

        return PreviewHostMiddleware

    async def _run_or_error(self, request: Request) -> tuple[Any, Response | None]:
        svc = await _preview_service(self)
        if svc is None:
            return None, gh.json_response({"error": "preview is not enabled"}, 404)
        return svc, None

    async def _lookup(self, request: Request) -> tuple[Any, Any, Response | None]:
        svc = await _preview_service(self)
        if svc is None:
            return None, None, gh.json_response({"error": "preview is not enabled"}, 404)
        runs = subrepo(self, "runs")
        run_id = path_param(request, "id")
        run = await gh.await_maybe(runs.run(run_id)) if runs is not None else None
        if run is None:
            return None, None, gh.json_response({"error": "run not found"}, 404)
        previews = subrepo(self, "previews")
        preview = await gh.await_maybe(previews.preview_by_run(run_id)) if previews is not None else None
        if preview is None:
            return None, None, gh.json_response({"error": "preview not found"}, 404)
        return svc, preview, None

    async def run_preview(self, request: Request) -> Any:
        svc = await _preview_service(self)
        if svc is None:
            return gh.json_response({"error": "preview is not enabled"}, 404)
        runs = subrepo(self, "runs")
        run_id = path_param(request, "id")
        run = await gh.await_maybe(runs.run(run_id)) if runs is not None else None
        if run is None:
            return gh.json_response({"error": "run not found"}, 404)
        previews = subrepo(self, "previews")
        preview = await gh.await_maybe(previews.preview_by_run(run_id)) if previews is not None else None
        if preview is None:
            return gh.json_response({"error": "preview not found"}, 404)
        return gh.json_response(public_preview(preview))

    async def download_run_preview(self, request: Request) -> Any:
        svc = await _preview_service(self)
        if svc is None:
            return gh.json_response({"error": "preview is not enabled"}, 404)
        runs = subrepo(self, "runs")
        run_id = path_param(request, "id")
        run = await gh.await_maybe(runs.run(run_id)) if runs is not None else None
        if run is None:
            return gh.json_response({"error": "run not found"}, 404)
        previews = subrepo(self, "previews")
        preview = await gh.await_maybe(previews.preview_by_run(run_id)) if previews is not None else None
        if preview is None:
            return gh.json_response({"error": "preview not found"}, 404)
        try:
            file = await gh.await_maybe(svc.open_download(preview, request))
        except Exception as exc:
            if _matches(exc, "ErrPreviewNotReady"):
                return gh.json_response({"error": str(exc)}, 409)
            if _matches(exc, "ErrPreviewExpired"):
                return gh.json_response({"error": str(exc)}, 410)
            if _matches(exc, "ErrPreviewNotFound"):
                return gh.json_response({"error": "preview bundle not found"}, 404)
            logger.exception("preview download %s failed", run_id)
            return gh.json_response({"error": "preview download failed"}, 500)
        name = "preview-" + run_id + ".zip"
        headers = {
            "content-type": "application/zip",
            "content-disposition": _format_media_type("attachment", {"filename": name}),
            "cache-control": "private, no-store",
            "x-content-type-options": "nosniff",
            "accept-ranges": "bytes",
        }
        updated_at = getattr(preview, "updated_at", None)
        last_modified = _http_date(updated_at)
        if last_modified:
            headers["last-modified"] = last_modified
        try:
            if hasattr(file, "seek"):
                try:
                    file.seek(0)
                except Exception:
                    pass
            data = file.read() if hasattr(file, "read") else file
            if isinstance(data, str):
                data = data.encode("utf-8")
        finally:
            close = getattr(file, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        headers["content-length"] = str(len(data))
        return Response(content=bytes(data), status_code=200, headers=headers)

    async def run_preview_session(self, request: Request) -> Any:
        svc, preview, error = await self._lookup(request)
        if error is not None:
            return error
        try:
            body = await gh.decode_optional(request)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        backend_url = getattr(preview, "backend_url", "")
        if isinstance(body, dict) and body.get("backendUrl") is not None:
            backend_url = str(body.get("backendUrl"))
        elif body is not None and not isinstance(body, dict):
            backend_url = ""
        try:
            session, url = await gh.await_maybe(svc.create_session(preview, request, backend_url))
        except Exception as exc:
            status = 409
            if _matches(exc, "InvalidPreviewBackendURLError"):
                status = 400
            return gh.json_response({"error": str(exc)}, status)
        return gh.json_response(
            sorted_map(
                {
                    "id": getattr(session, "id", ""),
                    "previewId": getattr(session, "preview_id", ""),
                    "url": url,
                    "backendUrl": getattr(session, "backend_url", ""),
                    "expiresAt": wire_time(getattr(session, "expires_at", None)),
                }
            )
        )

    async def update_preview_backend(self, request: Request) -> Any:
        svc, preview, error = await self._lookup(request)
        if error is not None:
            return error
        try:
            body = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(body, dict):
            return gh.json_response({"error": "invalid request body"}, 400)
        backend_url = body.get("backendUrl")
        if backend_url is None:
            backend_url = ""
        elif not isinstance(backend_url, str):
            return gh.json_response({"error": "invalid request body"}, 400)
        site = path_param(request, "site")
        try:
            if site != "":
                from hhcortex.domain.constants import RepositoryPreviewSitesDir

                updated = await gh.await_maybe(
                    svc.set_preview_site_backend(
                        preview, f"{RepositoryPreviewSitesDir}/{site}", backend_url, request
                    )
                )
            else:
                updated = await gh.await_maybe(svc.set_preview_backend(preview.id, backend_url))
        except Exception as exc:
            status = 409
            if _matches(exc, "InvalidPreviewBackendURLError"):
                status = 400
            elif _matches(exc, "ErrPreviewSiteNotFound", "ErrPreviewNotFound"):
                status = 404
            return gh.json_response({"error": str(exc)}, status)
        resp: dict[str, Any] = {"preview": public_preview(updated)}
        if site == "" and preview_serveable(updated):
            try:
                session, url = await gh.await_maybe(
                    svc.create_session(updated, request, getattr(updated, "backend_url", ""))
                )
                resp["session"] = sorted_map(
                    {
                        "id": getattr(session, "id", ""),
                        "previewId": getattr(session, "preview_id", ""),
                        "url": url,
                        "backendUrl": getattr(session, "backend_url", ""),
                        "expiresAt": wire_time(getattr(session, "expires_at", None)),
                    }
                )
            except Exception:
                pass
        return gh.json_response(sorted_map(resp))

    async def delete_preview_session(self, request: Request) -> Any:
        svc = await _preview_service(self)
        if svc is None:
            return gh.json_response({"error": "preview is not enabled"}, 404)
        previews = subrepo(self, "previews")
        preview = (
            await gh.await_maybe(previews.preview_by_run(path_param(request, "id")))
            if previews is not None
            else None
        )
        session = (
            await gh.await_maybe(previews.preview_session(path_param(request, "sid")))
            if previews is not None
            else None
        )
        if preview is None or session is None or getattr(session, "preview_id", "") != getattr(preview, "id", ""):
            return gh.json_response({"error": "preview session not found"}, 404)
        try:
            await gh.await_maybe(svc.revoke_session(getattr(session, "id", "")))
        except Exception as exc:
            return gh.respond(exc)
        return gh.respond(None)

    async def delete_preview(self, request: Request) -> Any:
        svc = await _preview_service(self)
        if svc is None:
            return gh.json_response({"error": "preview is not enabled"}, 404)
        previews = subrepo(self, "previews")
        preview = (
            await gh.await_maybe(previews.preview_by_run(path_param(request, "id")))
            if previews is not None
            else None
        )
        if preview is None:
            return gh.json_response({"error": "preview not found"}, 404)
        try:
            await gh.await_maybe(svc.delete_preview(preview))
        except Exception as exc:
            return gh.respond(exc)
        return gh.respond(None)


def previews_handler(server: Any) -> PreviewsHandlers:
    handler = server.handlers.get("previews")
    if handler is None:
        handler = getattr(server, "previews", None)
    if handler is None:
        handler = PreviewsHandlers(server)
    server.handlers["previews"] = handler
    try:
        server.previews = handler
    except Exception:
        pass
    return handler


def register_routes(server: Any) -> None:
    handler = previews_handler(server)
    server.get("/api/runs/:id/preview", handler.run_preview)
    server.get("/api/runs/:id/preview/download", handler.download_run_preview)
    server.put("/api/runs/:id/preview/backend", handler.update_preview_backend)
    server.put("/api/runs/:id/preview/sites/:site/backend", handler.update_preview_backend)
    server.post("/api/runs/:id/preview/session", handler.run_preview_session)
    server.delete("/api/runs/:id/preview/session/:sid", handler.delete_preview_session)
    server.delete("/api/runs/:id/preview", handler.delete_preview)


__all__ = [
    "PreviewsHandlers",
    "previews_handler",
    "register_routes",
]