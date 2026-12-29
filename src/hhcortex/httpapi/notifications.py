"""Notification bot, delivery and preview endpoints."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import secrets
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import feature_model as fm
from . import gin_helpers as gh
from . import language as lang_module
from . import project_access as pa

_BOT_CHANNEL_WECOM = "wecom"
_BOT_CHANNEL_FEISHU = "feishu"
_BOT_CHANNEL_DINGTALK = "dingtalk"
_BOT_CHANNEL_WECOM_WEBHOOK = "wecom_webhook"
_BOT_WRITE_READONLY = "readonly"
_BOT_WRITE_CONFIRM = "confirm"
_BOT_WRITE_AUTO = "auto"
_BOT_TENANT_LOCKED = "locked"
_DEFAULT_NOTIFICATION_REPORT_MODEL = "default"

_IMMUTABLE_FIELD_MESSAGE = "机器人渠道、项目和应用标识创建后不可修改，请新建配置"


def _trim(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _str_value(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _opt_str(raw: dict[str, Any], key: str) -> str | None:
    if key not in raw or raw.get(key) is None:
        return None
    return _str_value(raw.get(key))


def _opt_bool(raw: dict[str, Any], key: str) -> bool | None:
    if key not in raw or raw.get(key) is None:
        return None
    value = raw.get(key)
    if isinstance(value, bool):
        return value
    return bool(value)


def _opt_int(raw: dict[str, Any], key: str) -> int | None:
    if key not in raw or raw.get(key) is None:
        return None
    value = raw.get(key)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _now_utc() -> dt.datetime:
    """Naive UTC, matching the repository's ``time.Now().UTC()`` convention."""
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _rfc3339_utc(value: dt.datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    else:
        value = value.astimezone(dt.UTC)
    if value.microsecond:
        text = value.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip("0").rstrip(".")
        return text + "Z"
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _sorted_map(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _sorted_map(value[key]) for key in sorted(value.keys(), key=str)}
    if isinstance(value, list):
        return [_sorted_map(item) for item in value]
    if isinstance(value, tuple):
        return [_sorted_map(item) for item in value]
    return value


def _json(payload: Any, status: int = 200) -> Response:
    return gh.json_response(_sorted_map(payload), status)


def _random_id() -> str:
    return secrets.token_urlsafe(12)


def _lang_text(lang: str, zh: str, en: str) -> str:
    try:
        from hhcortex import locale

        return locale.text(lang, zh, en)
    except Exception:
        return en if lang == "en" else zh


def _channel_kind_str(channel: str) -> str:
    value = (channel or "").strip()
    if value in (_BOT_CHANNEL_FEISHU, _BOT_CHANNEL_DINGTALK, _BOT_CHANNEL_WECOM_WEBHOOK):
        return value
    return _BOT_CHANNEL_WECOM


def _bot_channel_kind(bot: Any) -> str:
    if bot is None:
        return _BOT_CHANNEL_WECOM
    try:
        from hhcortex.domain.notification import channel_kind

        return channel_kind(bot)
    except Exception:
        return _channel_kind_str(_str_value(getattr(bot, "channel", "")))


def _is_webhook(bot: Any) -> bool:
    return _bot_channel_kind(bot) == _BOT_CHANNEL_WECOM_WEBHOOK


def _wecom_webhook_key(raw: str) -> str:
    from hhcortex.botinteraction import wecom_webhook_key

    return wecom_webhook_key(raw)


def _wecom_webhook_target() -> Any:
    try:
        from hhcortex.domain.notification import wecom_webhook_target

        return wecom_webhook_target()
    except Exception:
        from hhcortex.domain import models

        return models.BotChat(id="webhook", name="Webhook 所在群聊", type="group")


def _immutable_field_message() -> str:
    try:
        from hhcortex.repo import BotImmutableField

        return str(BotImmutableField())
    except Exception:
        return _IMMUTABLE_FIELD_MESSAGE


def _credential(secret: str) -> Any:
    try:
        from hhcortex.botinteraction import Credential

        return Credential(secret=secret)
    except Exception:
        return SimpleNamespace(secret=secret)


def _request_ctx() -> Any:
    try:
        from hhcortex.botinteraction import Context

        return Context()
    except Exception:
        return None


def _bot_workers_enabled() -> bool:
    try:
        from hhcortex.notification import bot_workers_enabled

        return bool(bot_workers_enabled())
    except Exception:
        return True


def _interactions(service: Any) -> Any:
    if service is None:
        return None
    interactions = getattr(service, "interactions", None)
    if interactions is None:
        interactions = getattr(service, "Interactions", None)
    return interactions


def _store_of(server: Any) -> Any:
    if server is None:
        return None
    store = getattr(server, "store", None)
    if store is not None:
        return store
    return getattr(server, "repo", None)


def _find_named(err: BaseException | None, name: str) -> BaseException | None:
    if err is None:
        return None
    seen: set[int] = set()
    stack: list[BaseException] = [err]
    while stack:
        current = stack.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        if type(current).__name__ == name:
            return current
        cause = getattr(current, "__cause__", None)
        context = getattr(current, "__context__", None)
        if isinstance(cause, BaseException):
            stack.append(cause)
        if isinstance(context, BaseException):
            stack.append(context)
    return None


def _has_named(err: BaseException | None, name: str) -> bool:
    return _find_named(err, name) is not None


def _outcome_of(failed: BaseException) -> Any:
    result = getattr(failed, "result", None)
    outcome = getattr(result, "outcome", "")
    return "" if outcome is None else outcome


def _trial_error_response(
    err: BaseException,
    *,
    prefix: str = "",
    unverified_message: str = "",
) -> Response:
    failed = _find_named(err, "PushTargetError")
    if failed is not None:
        return _json(
            {
                "error": prefix + str(failed),
                "code": "push_trial_failed",
                "outcome": _outcome_of(failed),
            },
            502,
        )
    if unverified_message and _has_named(err, "NotificationTargetUnverified"):
        return _json(
            {"error": unverified_message, "code": "push_target_unverified"},
            409,
        )
    return _json({"error": str(err), "code": "push_target_unavailable"}, 409)


async def _service_method(service: Any, names: tuple[str, ...], *args: Any) -> Any:
    if service is None:
        raise LookupError("notification service unavailable")
    for name in names:
        method = getattr(service, name, None)
        if callable(method):
            return await gh.await_maybe(method(*args))
    raise LookupError(names[0])


async def _adapter_channel(interactions: Any, bot: Any) -> Any:
    if interactions is None:
        raise LookupError("channel not ready")
    method = getattr(interactions, "channel", None)
    if not callable(method):
        method = getattr(interactions, "Channel", None)
    if not callable(method):
        raise TypeError("channel not ready")
    return await gh.await_maybe(method(bot))


def _bot_binding_same_origin(request: Request) -> bool:
    origin = request.headers.get("origin", "") or ""
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.netloc
    if "@" in host:
        host = host.rsplit("@", 1)[-1]
    request_host = request.headers.get("host", "") or ""
    return bool(host) and host == request_host


def bot_channel_open(channel: str) -> bool:
    return channel in (
        _BOT_CHANNEL_WECOM,
        _BOT_CHANNEL_FEISHU,
        _BOT_CHANNEL_DINGTALK,
        _BOT_CHANNEL_WECOM_WEBHOOK,
    )


def bot_save_error_response(err: BaseException) -> Response:
    if _has_named(err, "InteractiveBotAlreadyExists"):
        return _json(
            {
                "error": "这个应用已在另一个配置中启用对话，请复用原配置",
                "code": "receive_slot_taken",
            },
            409,
        )
    if _has_named(err, "BotConfigChanged"):
        return _json(
            {"error": "配置已被其他人修改，请刷新后重试", "code": "config_changed"},
            409,
        )
    if _has_named(err, "BotImmutableField"):
        return _json({"error": str(err), "code": "immutable_field"}, 400)
    if _has_named(err, "CredentialKeyMissing"):
        return _json(
            {
                "error": "平台未配置凭据加密密钥，暂时无法保存 Secret，请联系管理员",
                "code": "credential_key_missing",
            },
            503,
        )
    return gh.respond(err)


def _assistant_catalog_lists(model_id: str) -> bool:
    try:
        from .assistant_models import assistant_catalog_lists, assistant_known_catalog
    except Exception:
        return False
    try:
        catalog = assistant_known_catalog()
    except Exception:
        return False
    return bool(assistant_catalog_lists(catalog, model_id))


def _bot_credential_method(store: Any) -> Any:
    users = getattr(store, "users", None) if store is not None else None
    method = getattr(users, "bot_credential", None)
    if callable(method):
        return method
    notifications = getattr(store, "notifications", None) if store is not None else None
    method = getattr(notifications, "bot_credential", None)
    if callable(method):
        return method
    return None


async def _bot_credential(store: Any, bot_id: str) -> Any:
    method = _bot_credential_method(store)
    if method is None:
        raise LookupError("bot credential unavailable")
    return await gh.await_maybe(method(bot_id))


class NotificationHandlers:
    """Handler group for notification bots, deliveries, targets and previews."""

    def __init__(
        self,
        server: Any,
        *,
        service: Any = None,
        store: Any = None,
    ) -> None:
        self.server = server
        self._service = service
        self.store = store if store is not None else _store_of(server)
        self.repo = self.store

    @property
    def service(self) -> Any:
        if self._service is not None:
            return self._service
        candidate = getattr(self.server, "notifications", None) if self.server is not None else None
        if isinstance(candidate, NotificationHandlers):
            candidate = getattr(candidate, "service", None)
        elif candidate is not None:
            inner = getattr(candidate, "service", None)
            if inner is not None:
                candidate = inner
        if candidate is not None:
            self._service = candidate
            return candidate
        try:
            from hhcortex.notification.service import Service

            self._service = Service.new(self._store(self.server))
        except Exception:
            self._service = None
        return self._service

    @service.setter
    def service(self, value: Any) -> None:
        self._service = value

    def _store(self, server: Any) -> Any:
        store = _store_of(server)
        if store is None:
            store = self.store
        return store

    async def _access_error(
        self,
        request: Request,
        server: Any,
        project_id: str,
        write: bool,
    ) -> Response | None:
        store = self._store(server)
        project = await pa._project(store, project_id)
        if project is None:
            return _json({"error": "项目不存在"}, 404)
        user = await ac.request_user(request, True, server)
        if user is None:
            if not ac.auth_required():
                return None
            return _json({"error": "请先登录"}, 401)
        user_id = int(getattr(user, "id", 0) or 0)
        if await ac.is_platform_admin(request, server) or int(
            getattr(project, "owner_id", 0) or 0
        ) == user_id:
            return None
        for member in getattr(project, "members", None) or []:
            if int(getattr(member, "user_id", 0) or 0) != user_id:
                continue
            role = _str_value(getattr(member, "role", "")).strip().lower()
            if not write or role != "viewer":
                return None
        return _json({"error": "你没有该项目的通知管理权限"}, 403)

    async def access(self, request: Request, *args: Any) -> Any:
        """Project access check.

        ``access(request, server, project_id, write)`` returns ``Response | None``
        (a denied response or None). ``access(request, project_id, write)`` returns
        a plain bool for boolean-result callers.
        """
        if len(args) == 3:
            server, project_id, write = args
            return await self._access_error(request, server, _str_value(project_id), bool(write))
        if len(args) == 2:
            project_id, write = args
            denied = await self._access_error(
                request, self.server, _str_value(project_id), bool(write)
            )
            return denied is None
        raise TypeError("access expects (request, project_id, write) or (request, server, project_id, write)")

    async def _managed_error(self, request: Request, server: Any, bot: Any) -> Response | None:
        denied = await self._access_error(
            request, server, _str_value(getattr(bot, "project_id", "")), True
        )
        if denied is not None:
            return denied
        if not ac.auth_required() or await ac.is_platform_admin(request, server):
            return None
        user = await ac.request_user(request, True, server)
        if user is None:
            return _json(
                {"error": "只有创建者或项目管理员可以修改机器人和发送测试通知"}, 403
            )
        user_id = int(getattr(user, "id", 0) or 0)
        project = await pa._project(self._store(server), _str_value(getattr(bot, "project_id", "")))
        project_owner = int(getattr(project, "owner_id", 0) or 0) if project is not None else 0
        if int(getattr(bot, "owner_id", 0) or 0) == user_id or project_owner == user_id:
            return None
        for member in getattr(project, "members", None) or []:
            if int(getattr(member, "user_id", 0) or 0) != user_id:
                continue
            if _str_value(getattr(member, "role", "")).strip().lower() == "maintainer":
                return None
        return _json({"error": "只有创建者或项目管理员可以修改机器人和发送测试通知"}, 403)

    async def managed(self, request: Request, bot: Any, server: Any = None) -> Response | None:
        return await self._managed_error(
            request, server if server is not None else self.server, bot
        )

    async def _find(self, request: Request, server: Any, write: bool) -> tuple[Any, Response | None]:
        store = self._store(server)
        bot_id = _str_value((request.path_params or {}).get("id"))
        notifications = getattr(store, "notifications", None) if store is not None else None
        try:
            if notifications is None:
                raise LookupError("notifications repository unavailable")
            bot = await gh.await_maybe(notifications.notification_bot(bot_id))
        except Exception:
            return None, _json({"error": "机器人不存在"}, 404)
        if bot is None:
            return None, _json({"error": "机器人不存在"}, 404)
        if write:
            return bot, await self._managed_error(request, server, bot)
        return bot, await self._access_error(
            request, server, _str_value(getattr(bot, "project_id", "")), False
        )

    async def find(self, request: Request, server: Any, write: bool) -> tuple[Any, Response | None]:
        return await self._find(request, server, write)

    async def _adapter_verify(
        self,
        bot: Any,
        channel: str,
        secret: str,
    ) -> tuple[Any, Response | None]:
        service = self.service
        if channel == _BOT_CHANNEL_WECOM_WEBHOOK and _interactions(service) is None:
            try:
                _wecom_webhook_key(secret)
            except Exception as err:
                return None, _json(
                    {"error": "凭据校验失败：" + str(err), "code": "credential_invalid"}, 400
                )
            return SimpleNamespace(tenant_key="", tenant_name=""), None
        try:
            adapter = await _adapter_channel(_interactions(service), bot)
        except Exception:
            return None, _json({"error": "该渠道尚未开放", "code": "channel_not_ready"}, 409)
        verify = getattr(adapter, "verify", None)
        if not callable(verify):
            verify = getattr(adapter, "Verify", None)
        if not callable(verify):
            return None, _json({"error": "该渠道尚未开放", "code": "channel_not_ready"}, 409)
        try:
            verified = await gh.await_maybe(verify(_request_ctx(), bot, _credential(secret)))
        except Exception as err:
            return None, _json(
                {"error": "凭据校验失败：" + str(err), "code": "credential_invalid"}, 400
            )
        return verified, None

    async def bots(self, request: Request, server: Any) -> Response:
        method = request.method.upper()
        if method == "GET":
            project_id = gh.query(request, "projectId").strip()
            denied = await self._access_error(request, server, project_id, False)
            if denied is not None:
                return denied
            store = self._store(server)
            notifications = getattr(store, "notifications", None) if store is not None else None
            try:
                if notifications is None:
                    raise LookupError("notifications repository unavailable")
                bots = await gh.await_maybe(notifications.notification_bots(project_id))
            except Exception as err:
                return gh.respond(err)
            return gh.json_response(list(bots or []))
        if method == "POST":
            return await self.save(request, server, None)
        return _json({"error": "method not allowed"}, 405)

    async def bot(self, request: Request, server: Any) -> Response:
        method = request.method.upper()
        if method == "PUT":
            bot, denied = await self._find(request, server, True)
            if denied is not None:
                return denied
            return await self.save(request, server, bot)
        if method == "DELETE":
            bot, denied = await self._find(request, server, True)
            if denied is not None:
                return denied
            if not _bot_workers_enabled():
                return _json(
                    {"error": "机器人配置维护中，请稍后再试", "code": "bot_maintenance"}, 503
                )
            store = self._store(server)
            notifications = getattr(store, "notifications", None) if store is not None else None
            try:
                if notifications is None:
                    raise LookupError("notifications repository unavailable")
                await gh.await_maybe(notifications.delete_notification_bot(bot.id))
            except Exception as err:
                return gh.respond(err)
            return gh.respond(None)
        return _json({"error": "method not allowed"}, 405)

    async def save(self, request: Request, server: Any, old: Any = None) -> Response:
        if not _bot_workers_enabled():
            return _json(
                {"error": "机器人配置维护中，请稍后再试", "code": "bot_maintenance"}, 503
            )
        try:
            raw = await gh.decode(request)
        except gh.HTTPError as err:
            return gh.respond(err)
        if not isinstance(raw, dict):
            return _json({"error": "invalid request body"}, 400)
        from hhcortex.domain.models import NotificationBot

        name = _trim(_str_value(raw.get("name")))
        bot_id_req = _trim(_str_value(raw.get("botId")))
        secret = _trim(_str_value(raw.get("secret")))
        enabled = bool(raw.get("enabled"))
        channel_raw = _str_value(raw.get("channel"))
        channel = _channel_kind_str(channel_raw.strip())
        if channel_raw != "" and channel_raw != channel:
            return _json({"error": "不支持的渠道"}, 400)
        old_is_webhook = old is not None and _is_webhook(old)
        if channel == _BOT_CHANNEL_WECOM_WEBHOOK or old_is_webhook:
            if secret != "":
                try:
                    secret = _wecom_webhook_key(secret)
                except Exception as err:
                    return _json({"error": str(err), "code": "credential_invalid"}, 400)
            if old is not None:
                bot_id_req = _str_value(getattr(old, "bot_id", ""))
            elif secret != "":
                digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()
                bot_id_req = "webhook-" + digest[:16]
        if (
            name == ""
            or len(name) > 80
            or bot_id_req == ""
            or len(bot_id_req.encode("utf-8")) > 191
            or len(secret.encode("utf-8")) > 512
        ):
            return _json({"error": "请填写有效的名称、应用标识和 Secret"}, 400)
        if old is None:
            bot = NotificationBot(
                id="bot-" + _random_id(),
                project_id=_trim(_str_value(raw.get("projectId"))),
                name=name,
                channel=channel,
                bot_id=bot_id_req,
                enabled=enabled,
                health="unchecked",
                write_approval=_BOT_WRITE_READONLY,
            )
        else:
            bot = copy.deepcopy(old)
            bot.name = name
            bot.enabled = enabled
            old_channel = _bot_channel_kind(old)
            if channel_raw != "" and channel != old_channel:
                return _json(
                    {"error": _immutable_field_message(), "code": "immutable_field"}, 400
                )
            channel = old_channel
            if _str_value(getattr(old, "bot_id", "")) != bot_id_req:
                if channel != _BOT_CHANNEL_WECOM:
                    return _json(
                        {"error": _immutable_field_message(), "code": "immutable_field"}, 400
                    )
                if secret == "":
                    return _json({"error": "修改 Bot ID 时必须同时填写新 Secret"}, 400)
                bot.bot_id = bot_id_req
                bot.target = None
                bot.health = "unchecked"
                bot.last_checked_at = None
        if not bot_channel_open(channel):
            return _json({"error": "该渠道尚未开放", "code": "channel_not_ready"}, 409)
        write_approval = _opt_str(raw, "writeApproval")
        if write_approval is not None:
            mode = write_approval.strip()
            if mode in (_BOT_WRITE_READONLY, _BOT_WRITE_CONFIRM) or (
                mode == _BOT_WRITE_AUTO and channel == _BOT_CHANNEL_WECOM
            ):
                bot.write_approval = mode
            else:
                return _json({"error": "该渠道只支持只读查询或网页确认"}, 400)
        interaction_enabled = _opt_bool(raw, "interactionEnabled")
        if interaction_enabled is not None:
            bot.interaction_enabled = interaction_enabled
        if channel == _BOT_CHANNEL_WECOM_WEBHOOK and bot.interaction_enabled:
            return _json({"error": "企业微信群机器人只能发送通知，不能启用对话"}, 400)
        if channel == _BOT_CHANNEL_DINGTALK:
            tenant_key_opt = _opt_str(raw, "tenantKey")
            corp = tenant_key_opt.strip() if tenant_key_opt is not None else ""
            if corp == "" and old is None:
                return _json(
                    {"error": "请填写钉钉企业 CorpId", "code": "tenant_required"}, 400
                )
            if len(corp.encode("utf-8")) > 191 or any(ch in corp for ch in " \t\r\n"):
                return _json({"error": "钉钉企业 CorpId 格式无效"}, 400)
            if (
                corp != ""
                and old is not None
                and _str_value(getattr(old, "tenant_state", "")) == _BOT_TENANT_LOCKED
                and corp != _str_value(getattr(old, "tenant_key", ""))
            ):
                return _json(
                    {"error": "企业已确认，更换企业请新建配置", "code": "immutable_field"}, 400
                )
            if corp != "":
                bot.tenant_expected = corp
                user = await ac.request_user(request, True, server)
                if user is not None:
                    bot.tenant_expected_by = int(getattr(user, "id", 0) or 0)
            card_template = _opt_str(raw, "cardTemplateId")
            if card_template is not None:
                tpl = card_template.strip()
                if len(tpl.encode("utf-8")) > 128 or any(
                    ch in tpl for ch in " \t\r\n/?#"
                ):
                    return _json({"error": "钉钉互动卡片模板 ID 格式无效"}, 400)
                bot.card_template_id = tpl
        model_opt = _opt_str(raw, "model")
        if model_opt is not None:
            try:
                model = fm.normalize_feature_model(model_opt)
            except Exception as err:
                return _json({"error": str(err)}, 400)
            if (
                not fm.assistant_model_has_engine_prefix(model)
                and not fm.code_buddy_is_default_model(model)
                and (old is None or _str_value(getattr(old, "model", "")) != model)
                and not _assistant_catalog_lists(model)
            ):
                return _json({"error": fm.FEATURE_MODEL_ERROR}, 400)
            bot.model = model
        if bot.model == "":
            bot.model = _DEFAULT_NOTIFICATION_REPORT_MODEL
        denied = await self._access_error(
            request, server, _str_value(getattr(bot, "project_id", "")), True
        )
        if denied is not None:
            return denied
        if old is None:
            user = await ac.request_user(request, True, server)
            if user is not None:
                bot.owner_id = int(getattr(user, "id", 0) or 0)
            if secret == "":
                return _json({"error": "新建机器人需要 Secret"}, 400)
        if secret != "":
            bot.secret_configured = True
            bot.health = "unchecked"
            bot.last_checked_at = None
            if channel != _BOT_CHANNEL_WECOM:
                verified, verify_err = await self._adapter_verify(bot, channel, secret)
                if verify_err is not None:
                    return verify_err
                bot.health = "ready"
                bot.last_checked_at = _now_utc()
                tenant_name = _str_value(getattr(verified, "tenant_name", ""))
                if tenant_name != "":
                    bot.tenant_name = tenant_name
        if bot.interaction_enabled and int(getattr(bot, "owner_id", 0) or 0) == 0:
            return _json(
                {"error": "请登录后创建支持对话的 Bot，平台需要记录创建者的执行身份"}, 400
            )
        store = self._store(server)
        service = self.service
        switched_target = None
        target_id_opt = _opt_str(raw, "targetId")
        pending_action = _str_value(raw.get("pendingTargetAction"))
        if channel == _BOT_CHANNEL_WECOM_WEBHOOK:
            bot.target = _wecom_webhook_target()
        elif target_id_opt is not None:
            target_id = target_id_opt
            if target_id == "":
                bot.target = None
            elif channel != _BOT_CHANNEL_WECOM:
                if old is None or secret != "":
                    return _json({"error": "请先保存凭据，再选择通知接收人"}, 400)
                old_target = getattr(old, "target", None)
                unchanged = (
                    old_target is not None
                    and _str_value(getattr(old_target, "id", "")) == target_id
                    and getattr(old_target, "verified_at", None) is not None
                )
                if not unchanged:
                    if not bot.enabled:
                        return _json(
                            {"error": "请先启用此 Bot，再试发并选择通知接收人"}, 409
                        )
                    notifications = getattr(store, "notifications", None) if store is not None else None
                    try:
                        if notifications is None:
                            raise LookupError("notifications repository unavailable")
                        pending = await gh.await_maybe(
                            notifications.pending_notifications_for_other_targets(
                                bot.id, target_id
                            )
                        )
                    except Exception as err:
                        return gh.respond(err)
                    pending_count = int(pending or 0)
                    if pending_count > 0 and pending_action not in ("cancel", "migrate"):
                        return _json(
                            {
                                "error": (
                                    f"原接收人还有 {pending_count} 条待发通知，"
                                    "请选择取消或改发到新接收人"
                                ),
                                "code": "pending_deliveries",
                                "pending": pending_count,
                            },
                            409,
                        )
                    try:
                        target = await _service_method(
                            service,
                            ("verify_push_target", "VerifyPushTarget"),
                            _request_ctx(),
                            bot,
                            target_id,
                        )
                    except Exception as err:
                        return _trial_error_response(
                            err,
                            prefix="试发未成功，接收人未保存：",
                            unverified_message="只能选择已在本 Bot 单聊中绑定平台账号的成员",
                        )
                    bot.target = target
                    switched_target = target
            else:
                if old is None or secret != "" or _str_value(getattr(old, "bot_id", "")) != bot_id_req:
                    return _json({"error": "请先保存凭据，再刷新并选择接收会话"}, 400)
                try:
                    chats = await _service_method(
                        service, ("sessions", "Sessions"), _request_ctx(), bot
                    )
                except Exception as err:
                    return self._provider_error_response(err)
                found = None
                for chat in list(chats or []):
                    if _str_value(getattr(chat, "id", "")) == target_id:
                        found = chat
                        break
                if found is None:
                    return _json({"error": "目标会话已不可用，请刷新列表"}, 409)
                bot.target = copy.deepcopy(found)
                bot.health = "ready"
                bot.last_checked_at = _now_utc()
        notifications = getattr(store, "notifications", None) if store is not None else None
        config_version = _opt_int(raw, "configVersion")
        try:
            if notifications is None:
                raise LookupError("notifications repository unavailable")
            saved = await gh.await_maybe(
                notifications.save_notification_bot_checked(bot, secret, config_version)
            )
        except Exception as err:
            return bot_save_error_response(err)
        saved_id = _str_value(getattr(saved, "id", ""))
        if saved_id == "":
            saved_id = _str_value(getattr(bot, "id", ""))
        if switched_target is not None and pending_action in ("cancel", "migrate"):
            try:
                if notifications is None:
                    raise LookupError("notifications repository unavailable")
                await gh.await_maybe(
                    notifications.switch_notification_target(
                        saved_id, switched_target, pending_action
                    )
                )
            except Exception as err:
                return gh.respond(err)
        try:
            if notifications is None:
                raise LookupError("notifications repository unavailable")
            stored = await gh.await_maybe(notifications.notification_bot(saved_id))
        except Exception as err:
            return gh.respond(err)
        if stored is None:
            return _json({"error": "机器人不存在"}, 404)
        return gh.json_response(stored)

    async def tenant(self, request: Request, server: Any) -> Response:
        bot, denied = await self._find(request, server, True)
        if denied is not None:
            return denied
        channel = _bot_channel_kind(bot)
        if channel in (_BOT_CHANNEL_WECOM, _BOT_CHANNEL_WECOM_WEBHOOK):
            return _json({"error": "该渠道没有企业确认", "code": "channel_not_ready"}, 409)
        try:
            adapter = await _adapter_channel(_interactions(self.service), bot)
        except Exception:
            return _json({"error": "该渠道没有企业确认", "code": "channel_not_ready"}, 409)
        store = self._store(server)
        try:
            secret = await _bot_credential(store, _str_value(getattr(bot, "id", "")))
        except Exception:
            return _json({"error": "机器人凭据不可用"}, 409)
        info: dict[str, Any] = {
            "tenantState": _str_value(getattr(bot, "tenant_state", "")),
            "candidate": getattr(bot, "tenant_candidate", None),
            "tenantKey": _str_value(getattr(bot, "tenant_key", "")),
            "configVersion": int(getattr(bot, "config_version", 0) or 0),
        }
        verify = getattr(adapter, "verify", None)
        if not callable(verify):
            verify = getattr(adapter, "Verify", None)
        try:
            if not callable(verify):
                raise TypeError("channel not ready")
            verified = await gh.await_maybe(verify(_request_ctx(), bot, _credential(secret)))
        except Exception as err:
            info["queryError"] = str(err)
        else:
            tenant_name = _str_value(getattr(verified, "tenant_name", ""))
            info["queried"] = {
                "tenantKey": _str_value(getattr(verified, "tenant_key", "")),
                "tenantName": tenant_name,
            }
            if tenant_name != "" and tenant_name != _str_value(getattr(bot, "tenant_name", "")):
                notifications = getattr(store, "notifications", None) if store is not None else None
                try:
                    if notifications is None:
                        raise LookupError("notifications repository unavailable")
                    await gh.await_maybe(notifications.set_bot_tenant_name(bot.id, tenant_name))
                except Exception:
                    pass
        return _json(info)

    async def tenant_confirm(self, request: Request, server: Any) -> Response:
        bot, denied = await self._find(request, server, True)
        if denied is not None:
            return denied
        if not _bot_binding_same_origin(request):
            return _json({"error": "请从平台页面操作"}, 403)
        try:
            raw = await gh.decode(request)
        except gh.HTTPError as err:
            return gh.respond(err)
        if not isinstance(raw, dict):
            return _json({"error": "invalid request body"}, 400)
        tenant_key = _str_value(raw.get("tenantKey")).strip()
        config_version = _opt_int(raw, "configVersion")
        if config_version is None:
            config_version = 0
        rediscover = bool(_opt_bool(raw, "rediscover"))
        store = self._store(server)
        notifications = getattr(store, "notifications", None) if store is not None else None
        bot_id = _str_value(getattr(bot, "id", ""))
        try:
            if notifications is None:
                raise LookupError("notifications repository unavailable")
            if rediscover:
                saved = await gh.await_maybe(
                    notifications.rediscover_bot_tenant(bot_id, config_version)
                )
            else:
                actor = 0
                user = await ac.request_user(request, True, server)
                if user is not None:
                    actor = int(getattr(user, "id", 0) or 0)
                saved = await gh.await_maybe(
                    notifications.confirm_bot_tenant(
                        bot_id, tenant_key, config_version, actor
                    )
                )
        except Exception as err:
            if _has_named(err, "BotTenantCandidateMismatch"):
                return _json(
                    {
                        "error": "企业候选已变化或与当前凭据不一致，请刷新后重新确认",
                        "code": "tenant_candidate_mismatch",
                    },
                    409,
                )
            return bot_save_error_response(err)
        saved_id = _str_value(getattr(saved, "id", "")) or bot_id
        try:
            if notifications is None:
                raise LookupError("notifications repository unavailable")
            stored = await gh.await_maybe(notifications.notification_bot(saved_id))
        except Exception as err:
            return gh.respond(err)
        if stored is None:
            return _json({"error": "机器人不存在"}, 404)
        return gh.json_response(stored)

    async def sessions(self, request: Request, server: Any) -> Response:
        bot, denied = await self._find(request, server, True)
        if denied is not None:
            return denied
        error: BaseException | None = None
        chats: Any = None
        try:
            chats = await _service_method(
                self.service, ("sessions", "Sessions"), _request_ctx(), bot
            )
        except Exception as err:
            error = err
        if error is not None and _bot_channel_kind(bot) != _BOT_CHANNEL_WECOM:
            return _json({"error": str(error), "code": "push_target_unavailable"}, 409)
        if error is not None:
            return self._provider_error_response(error)
        query = gh.query(request, "q").strip().lower()
        chats_list = list(chats or [])
        filtered = [
            chat
            for chat in chats_list
            if query == "" or query in _str_value(getattr(chat, "name", "")).lower()
        ]
        return _json(
            {
                "sessions": filtered,
                "total": len(chats_list),
                "checkedAt": _rfc3339_utc(_now_utc()),
            }
        )

    async def test(self, request: Request, server: Any) -> Response:
        bot, denied = await self._find(request, server, True)
        if denied is not None:
            return denied
        target = getattr(bot, "target", None)
        if target is None:
            return _json({"error": "请先选择并保存接收会话"}, 400)
        service = self.service
        if _is_webhook(bot):
            try:
                sent_target = await _service_method(
                    service, ("send_webhook_test", "SendWebhookTest"), _request_ctx(), bot
                )
            except Exception as err:
                return _trial_error_response(err)
            return _json(
                {"success": True, "targetName": _str_value(getattr(sent_target, "name", ""))}
            )
        if _bot_channel_kind(bot) != _BOT_CHANNEL_WECOM:
            try:
                sent_target = await _service_method(
                    service,
                    ("verify_push_target", "VerifyPushTarget"),
                    _request_ctx(),
                    bot,
                    _str_value(getattr(target, "id", "")),
                )
            except Exception as err:
                return _trial_error_response(err)
            return _json(
                {"success": True, "targetName": _str_value(getattr(sent_target, "name", ""))}
            )
        from hhcortex.domain.models import NotificationDelivery

        content = "### 平台通知测试\n机器人：" + _str_value(getattr(bot, "name", "")) + "\n这是一条测试通知，不代表实际任务状态。"
        now = _now_utc()
        item = NotificationDelivery(
            id="test-" + _random_id(),
            project_id=_str_value(getattr(bot, "project_id", "")),
            bot_id=_str_value(getattr(bot, "id", "")),
            event_type="test",
            target_id=_str_value(getattr(target, "id", "")),
            target_name=_str_value(getattr(target, "name", "")),
            content=content,
            status="sending",
            attempts=1,
            lease_token=_random_id(),
            created_at=now,
            next_attempt_at=now,
            lease_until=now + dt.timedelta(minutes=2),
        )
        store = self._store(server)
        notifications = getattr(store, "notifications", None) if store is not None else None
        try:
            if notifications is None:
                raise LookupError("notifications repository unavailable")
            await gh.await_maybe(notifications.create_notification_delivery(item))
        except Exception as err:
            return gh.respond(err)
        try:
            await _service_method(
                service,
                ("send", "Send"),
                _request_ctx(),
                bot,
                _str_value(getattr(target, "id", "")),
                content,
            )
        except Exception as err:
            status = "failed"
            provider = _find_named(err, "ProviderError")
            if provider is not None:
                try:
                    code = int(getattr(provider, "code", 0) or 0)
                except (TypeError, ValueError):
                    code = 0
                if code in (850003, 853004):
                    status = "awaiting_authorization"
                elif code == 404:
                    status = "target_unavailable"
            try:
                if notifications is None:
                    raise LookupError("notifications repository unavailable")
                await gh.await_maybe(
                    notifications.finish_notification(item, status, str(err), now)
                )
            except Exception:
                pass
            return self._provider_error_response(err)
        try:
            if notifications is None:
                raise LookupError("notifications repository unavailable")
            await gh.await_maybe(notifications.finish_notification(item, "sent", "", now))
        except Exception as err:
            return gh.respond(err)
        return _json(
            {"success": True, "targetName": _str_value(getattr(target, "name", ""))}
        )

    async def verify_target(self, request: Request, server: Any) -> Response:
        bot, denied = await self._find(request, server, True)
        if denied is not None:
            return denied
        if _bot_channel_kind(bot) == _BOT_CHANNEL_WECOM or _is_webhook(bot):
            return _json({"error": "企业微信不需要试发验证", "code": "state_conflict"}, 409)
        if not _bot_binding_same_origin(request):
            return _json({"error": "请从平台页面操作"}, 403)
        try:
            raw = await gh.decode(request)
        except gh.HTTPError as err:
            return gh.respond(err)
        if not isinstance(raw, dict):
            return _json({"error": "invalid request body"}, 400)
        target_id = _str_value(raw.get("targetId")).strip()
        try:
            target = await _service_method(
                self.service,
                ("verify_push_target", "VerifyPushTarget"),
                _request_ctx(),
                bot,
                target_id,
            )
        except Exception as err:
            return _trial_error_response(
                err,
                prefix="试发未成功：",
                unverified_message="只能试发给已在本 Bot 单聊中绑定平台账号的成员",
            )
        return gh.json_response(target)

    def _provider_error_response(self, err: BaseException) -> Response:
        provider = _find_named(err, "ProviderError")
        code = 0
        if provider is not None:
            try:
                code = int(getattr(provider, "code", 0) or 0)
            except (TypeError, ValueError):
                code = 0
        return _json({"error": str(err), "code": code}, 502)

    async def deliveries(self, request: Request, server: Any) -> Response:
        project_id = gh.query(request, "projectId").strip()
        denied = await self._access_error(request, server, project_id, False)
        if denied is not None:
            return denied
        store = self._store(server)
        notifications = getattr(store, "notifications", None) if store is not None else None
        try:
            if notifications is None:
                raise LookupError("notifications repository unavailable")
            items = await gh.await_maybe(notifications.notification_deliveries(project_id))
        except Exception as err:
            return gh.respond(err)
        return gh.json_response(list(items or []))

    async def retry(self, request: Request, server: Any) -> Response:
        project_id = gh.query(request, "projectId").strip()
        denied = await self._access_error(request, server, project_id, True)
        if denied is not None:
            return denied
        store = self._store(server)
        notifications = getattr(store, "notifications", None) if store is not None else None
        try:
            if notifications is None:
                raise LookupError("notifications repository unavailable")
            items = await gh.await_maybe(notifications.notification_deliveries(project_id))
        except Exception as err:
            return gh.respond(err)
        delivery_id = _str_value((request.path_params or {}).get("deliveryId"))
        found = None
        for item in list(items or []):
            if _str_value(getattr(item, "id", "")) == delivery_id:
                found = item
                break
        if found is None:
            return _json({"error": "发送记录不存在"}, 404)
        try:
            if notifications is None:
                raise LookupError("notifications repository unavailable")
            bot = await gh.await_maybe(
                notifications.notification_bot(_str_value(getattr(found, "bot_id", "")))
            )
        except Exception:
            return _json({"error": "机器人已删除"}, 404)
        if bot is None:
            return _json({"error": "机器人已删除"}, 404)
        managed_denied = await self._managed_error(request, server, bot)
        if managed_denied is not None:
            return managed_denied
        item_id = _str_value(getattr(found, "id", ""))
        if request.url.path == "/api/notification-deliveries/" + item_id + "/confirm":
            actor = 0
            user = await ac.request_user(request, True, server)
            if user is not None:
                actor = int(getattr(user, "id", 0) or 0)
            try:
                if notifications is None:
                    raise LookupError("notifications repository unavailable")
                await gh.await_maybe(
                    notifications.confirm_notification_received(project_id, item_id, actor)
                )
            except Exception as err:
                if _has_named(err, "NotificationDeliveryNotFoundError"):
                    return _json({"error": "只有送达结果未知的记录可以确认收到"}, 409)
                return gh.respond(err)
            return gh.respond(None)
        try:
            if notifications is None:
                raise LookupError("notifications repository unavailable")
            await gh.await_maybe(notifications.retry_notification(project_id, item_id))
        except Exception as err:
            if _has_named(err, "NotificationDeliveryNotFoundError"):
                return _json({"error": "当前记录不可重试"}, 409)
            return gh.respond(err)
        return gh.respond(None)

    async def preview(self, request: Request, server: Any) -> Response:
        try:
            raw = await gh.decode(request)
        except gh.HTTPError as err:
            return gh.respond(err)
        if not isinstance(raw, dict):
            return _json({"error": "invalid request body"}, 400)
        from hhcortex.domain import models

        try:
            binding = models.NotificationBinding.from_wire(raw.get("binding"))
        except Exception as err:
            return _json({"error": str(err)}, 400)
        project_id = _str_value(raw.get("projectId"))
        source_type = _str_value(raw.get("sourceType"))
        denied = await self._access_error(request, server, project_id, False)
        if denied is not None:
            return denied
        store = self._store(server)
        project = await pa._project(store, project_id)
        lang = lang_module.request_language(request)
        values: dict[str, str] = {
            "project": _str_value(getattr(project, "name", "")),
            "workflow": _lang_text(lang, "需求交付流程", "Requirement delivery"),
            "node": _lang_text(lang, "实现功能", "Implement feature"),
            "status": _lang_text(lang, "节点已完成", "Node completed"),
            "issue.title": _lang_text(lang, "登录校验优化", "Improve sign-in validation"),
            "issue.id": _lang_text(lang, "示例需求", "example-1"),
            "task.name": _lang_text(lang, "每日进度汇总", "Daily progress summary"),
            "input": _lang_text(lang, "优化登录校验并完成验证", "Improve and verify sign-in validation"),
            "error": _lang_text(lang, "示例错误（仅失败时可用）", "Example failure detail"),
        }
        if binding.scope == "run":
            values["status"] = _lang_text(lang, "LOOP 已完成", "LOOP completed")
            values["node"] = _lang_text(lang, "全部节点", "All nodes")
        if source_type in ("schedule_job", "assistant_task"):
            values["status"] = _lang_text(lang, "任务已完成", "Task completed")
        result = (
            "已完成登录校验优化，并通过相关测试。\n\n```notification\n"
            '{"title":"登录校验优化进展","summary":"已完成校验优化，相关测试通过。",'
            '"body":"已完成校验优化，相关测试通过。后续可进行人工验收。"}\n```'
        )
        if lang == "en":
            result = (
                "Sign-in validation was improved and verified.\n\n```notification\n"
                '{"title":"Sign-in validation progress","summary":"Validation updated and tested.",'
                '"body":"The implementation is ready for acceptance."}\n```'
            )
        if binding.scope == "run":
            try:
                from hhcortex.domain.notification_workflow import build_workflow_notification_result

                run = models.Run(
                    execution_context=models.TelemetryContext(language=lang),
                    workflow_snapshot=models.WorkflowDefinition(
                        name=_lang_text(lang, "需求交付流程", "Requirement delivery"),
                        nodes=[
                            models.WorkflowNode(
                                id="plan",
                                name=_lang_text(lang, "需求分析", "Analyze requirement"),
                            ),
                            models.WorkflowNode(
                                id="impl",
                                name=_lang_text(lang, "实现与验证", "Implement and verify"),
                            ),
                        ],
                    ),
                    nodes={
                        "plan": models.NodeRun(
                            status="succeeded",
                            output=_lang_text(lang, "已明确验收标准", "Acceptance criteria confirmed"),
                        ),
                        "impl": models.NodeRun(status="succeeded", output=result),
                    },
                )
                result = build_workflow_notification_result(run)
            except Exception:
                pass
        try:
            from hhcortex.domain.constants import NotificationURLMarker
            from hhcortex.domain.notification_template import render_notification

            content, source, render_err = render_notification(
                binding,
                models.NotificationContext(
                    language=lang,
                    values=values,
                    result=result,
                    fallback=_lang_text(lang, "示例执行已完成", "Example execution completed"),
                    source_type=source_type,
                ),
            )
        except Exception as err:
            return _json({"error": str(err)}, 400)
        if render_err is not None:
            return _json({"error": str(render_err)}, 400)
        try:
            address = await _service_method(
                self.service, ("public_address", "PublicAddress")
            )
        except Exception as err:
            return gh.respond(err)
        link = _str_value(address) + "/#/runs/example"
        content = _str_value(content).replace(NotificationURLMarker, link)
        return _json(
            {
                "content": content,
                "contentSource": _str_value(source),
                "note": "示例预览，不发送消息；AI 内容在实际执行时生成",
            }
        )

    tenantConfirm = tenant_confirm
    verifyTarget = verify_target


def ensure_handler(server: Any) -> NotificationHandlers:
    handlers = getattr(server, "handlers", None)
    if not isinstance(handlers, dict):
        handlers = {}
        try:
            server.handlers = handlers
        except Exception:
            pass
    existing = handlers.get("notifications")
    if isinstance(existing, NotificationHandlers):
        return existing
    for attr_name in ("notifications_handler", "notification_handlers"):
        attr = getattr(server, attr_name, None)
        if isinstance(attr, NotificationHandlers):
            handlers["notifications"] = attr
            return attr
    direct = getattr(server, "notifications", None)
    if isinstance(direct, NotificationHandlers):
        handlers["notifications"] = direct
        return direct
    handler = NotificationHandlers(server)
    handlers["notifications"] = handler
    try:
        server.notifications_handler = handler
    except Exception:
        pass
    return handler


def register_routes(server: Any) -> NotificationHandlers:
    handler = ensure_handler(server)
    server.get("/api/notification-bots", handler.bots)
    server.post("/api/notification-bots", handler.bots)
    server.put("/api/notification-bots/:id", handler.bot)
    server.delete("/api/notification-bots/:id", handler.bot)
    server.get("/api/notification-bots/:id/sessions", handler.sessions)
    server.post("/api/notification-bots/:id/test", handler.test)
    server.post("/api/notification-bots/:id/targets/verify", handler.verify_target)
    server.post("/api/notification-preview", handler.preview)
    server.get("/api/notification-deliveries", handler.deliveries)
    server.post("/api/notification-deliveries/:deliveryId/retry", handler.retry)
    server.post("/api/notification-deliveries/:deliveryId/confirm", handler.retry)
    server.get("/api/notification-bots/:id/tenant", handler.tenant)
    server.post("/api/notification-bots/:id/tenant/confirm", handler.tenant_confirm)
    return handler


__all__ = [
    "NotificationHandlers",
    "bot_channel_open",
    "bot_save_error_response",
    "ensure_handler",
    "register_routes",
]