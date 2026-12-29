"""Canary traffic adjustments."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .business_permissions import repo_call
from .evolution_settings import private_evolution_asset
from .runs_helpers import path_param


async def decode_body(request: Request) -> dict:
    raw = await gh.decode(request)
    if not isinstance(raw, dict):
        raise gh.HTTPError(400, "invalid request body")
    return raw


async def decode_optional_body(request: Request) -> dict:
    raw = await gh.decode_optional(request)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise gh.HTTPError(400, "invalid request body")
    return raw


def int_field(data: dict, name: str, default: int = 0) -> int:
    value = data.get(name, default)
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise gh.HTTPError(400, f"json: cannot unmarshal number {value} into Go struct field .{name} of type int")
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            raise gh.HTTPError(
                400, f'json: cannot unmarshal string into Go struct field .{name} of type int'
            ) from None
    raise gh.HTTPError(400, f"json: cannot unmarshal {type(value).__name__} into Go value of type int")


def str_field(data: dict, name: str, default: str = "") -> str:
    value = data.get(name, default)
    if value is None:
        return default
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    raise gh.HTTPError(400, f"json: cannot unmarshal {type(value).__name__} into Go struct field .{name} of type string")


def bool_field(data: dict, name: str, default: bool = False) -> bool:
    value = data.get(name, default)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise gh.HTTPError(400, f"json: cannot unmarshal {type(value).__name__} into Go struct field .{name} of type bool")


class EvolutionTrafficMixin:
    """Canary traffic handler attached to EvolutionHandlers."""

    async def adjustCanaryTraffic(self, request: Request) -> Response:
        try:
            req = await decode_body(request)
            percent = int_field(req, "percent")
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if percent < 1 or percent > 99:
            return gh.json_response({"error": "灰度流量必须在 1% 至 99% 之间"}, 400)
        proposal_id = path_param(request, "id")
        p = await repo_call(self, "evolution", ("evo_proposal", "EvoProposal"), proposal_id, default=None)
        if p is None:
            return gh.json_response({"error": "提案不存在"}, 404)
        denied = await self.requireProjectReader(request, str(getattr(p, "project_id", "") or ""))
        if denied is not None:
            return denied
        asset = await self.loadAsset(
            str(getattr(p, "asset_kind", "") or ""), str(getattr(p, "asset_id", "") or "")
        )
        if asset is None:
            return gh.json_response({"error": "资产不存在"}, 404)
        denied = await self.requireAssetWriter(request, asset)
        if denied is not None:
            return denied
        err = private_evolution_asset(asset, str(getattr(p, "project_id", "") or ""))
        if err is not None:
            from .evolution_jobs import respond_evo_error

            return await respond_evo_error(self, err)
        from .evolution_jobs import respond_evo_error

        try:
            out = await repo_call(
                self, "evolution", ("adjust_evo_canary_traffic", "AdjustEvoCanaryTraffic"), p, percent, default=None
            )
        except Exception as exc:
            return await respond_evo_error(self, exc)
        if out is None:
            return gh.json_response({"error": "提案不存在"}, 404)
        return gh.json_response(self.evoProposalView(out, False), 200)


__all__ = [
    "EvolutionTrafficMixin",
    "bool_field",
    "decode_body",
    "decode_optional_body",
    "int_field",
    "str_field",
]