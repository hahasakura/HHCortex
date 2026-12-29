"""CodeBuddy enterprise model catalog discovery."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from contextlib import suppress
from typing import Any

from .assistant_engines import CodeBuddyEnterpriseCatalogUnavailable
from .feature_model import assistant_valid_engine_model, code_buddy_is_default_model

CODE_BUDDY_ENTERPRISE_MODEL_LIMIT = 100
ERR_INVALID_CLI_BASE_URL = "Base URL 必须为 HTTP(S) 服务地址，不能包含账号密码、查询参数或片段"
_MAX_RESPONSE_BYTES = 4 << 20
_TIMEOUT = 10.0

codeBuddyEnterpriseCatalogUnavailable = CodeBuddyEnterpriseCatalogUnavailable


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return None


def _trimmed(value: Any) -> str:
    return str(value or "").strip()


def _read_body(response: Any, limit: int) -> bytes:
    chunks: list[bytes] = []
    remaining = limit
    while remaining > 0:
        chunk = response.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _payload_ids(data: dict[str, Any]) -> tuple[dict[str, str], list[str]]:
    raw_models = data.get("models")
    names: dict[str, str] = {}
    ids: list[str] = []
    if isinstance(raw_models, list):
        for model in raw_models:
            if not isinstance(model, dict):
                continue
            model_id = _trimmed(model.get("id", ""))
            ids.append(model_id)
            names[model_id] = _trimmed(model.get("name", ""))
    agents = data.get("agents")
    if isinstance(agents, list):
        for agent in agents:
            if not isinstance(agent, dict):
                continue
            if agent.get("name") != "cli":
                continue
            models = agent.get("models")
            if isinstance(models, list) and len(models) > 0:
                ids = [str(value) for value in models]
                break
    return names, ids


def discover_enterprise_code_buddy_models(*args: Any, **kwargs: Any) -> list[Any]:
    """Load the CodeBuddy enterprise model catalog.

    Accepts both the ``(ctx, api_key, base_url)`` call style and the historical
    two-argument ``(api_key, base_url)`` call.
    """
    if len(args) >= 3:
        api_key, base_url = args[1], args[2]
    elif len(args) == 2:
        api_key, base_url = args[0], args[1]
    elif len(args) == 1:
        api_key, base_url = kwargs.get("apiKey", kwargs.get("api_key", "")), args[0]
    else:
        api_key = kwargs.get("apiKey", kwargs.get("api_key", args[0] if args else ""))
        base_url = kwargs.get("baseURL", kwargs.get("base_url", ""))
    api_key = str(api_key or "")
    base_url = _trimmed(base_url)
    if base_url == "":
        from hhcortex.domain import user as user_domain

        raise user_domain.err_code_buddy_enterprise_endpoint_required
    from hhcortex.domain import user as user_domain

    if not user_domain.valid_cli_base_url(base_url):
        raise ValueError(ERR_INVALID_CLI_BASE_URL)
    url = base_url.rstrip("/") + "/v3/config"
    request = urllib.request.Request(url, method="GET")
    request.add_header("Accept", "application/json")
    request.add_header("Authorization", "Bearer " + api_key)
    request.add_header("X-Api-Key", api_key)
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        response = opener.open(request, timeout=_TIMEOUT)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        with suppress(Exception):
            exc.close()
        message = f"CodeBuddy 企业配置接口返回 HTTP {status}"
        if 500 <= status < 600:
            raise CodeBuddyEnterpriseCatalogUnavailable(message) from exc
        raise RuntimeError(message) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise CodeBuddyEnterpriseCatalogUnavailable("无法连接 CodeBuddy 企业服务") from exc
    try:
        status = int(getattr(response, "status", 0) or 0)
        if status != 200:
            message = f"CodeBuddy 企业配置接口返回 HTTP {status}"
            if 500 <= status < 600:
                raise CodeBuddyEnterpriseCatalogUnavailable(message)
            raise RuntimeError(message)
        try:
            body = _read_body(response, _MAX_RESPONSE_BYTES)
        except Exception as exc:
            raise CodeBuddyEnterpriseCatalogUnavailable("无法读取 CodeBuddy 企业模型目录") from exc
    finally:
        with suppress(Exception):
            response.close()
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise RuntimeError("CodeBuddy 企业服务返回了无效的模型配置") from exc
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise RuntimeError("CodeBuddy 企业服务返回了无效的模型配置")
    raw_data = payload.get("data")
    if raw_data is None:
        data: dict[str, Any] = {}
    elif isinstance(raw_data, dict):
        data = raw_data
    else:
        raise RuntimeError("CodeBuddy 企业服务返回了无效的模型配置")
    names, ids = _payload_ids(data)
    models: list[Any] = []
    seen: set[str] = set()
    from .assistant_models import AssistantDiscoveredModel

    for raw in ids:
        model_id = _trimmed(raw)
        if (
            code_buddy_is_default_model(model_id)
            or not assistant_valid_engine_model(model_id)
            or model_id in seen
        ):
            continue
        seen.add(model_id)
        models.append(AssistantDiscoveredModel(id=model_id, name=names.get(model_id, "")))
        if len(models) == CODE_BUDDY_ENTERPRISE_MODEL_LIMIT:
            break
    return models


__all__ = [
    "CODE_BUDDY_ENTERPRISE_MODEL_LIMIT",
    "ERR_INVALID_CLI_BASE_URL",
    "CodeBuddyEnterpriseCatalogUnavailable",
    "codeBuddyEnterpriseCatalogUnavailable",
    "discover_enterprise_code_buddy_models",
]