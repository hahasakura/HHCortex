"""Assistant preferences, bindable skills and approval review model probe.

* ``GET/PUT /api/assistant/preferences``
* ``GET /api/assistant/preferences/skills``
* ``POST /api/assistant/approval-review/probe``
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

from . import auth_context as ac
from . import gin_helpers as gh
from .language import request_language

ASSISTANT_PREFERENCES_INSTRUCTIONS_MAX = 4000
ASSISTANT_PREFERENCES_MEMORY_MAX = 4000
ASSISTANT_PREFERENCES_SKILLS_MAX = 20
APPROVAL_TARGET_PROTOCOLS = ("chat", "responses", "messages", "gemini")
ASSISTANT_ANTHROPIC_API_BASE = "https://api.anthropic.com"
APPROVAL_EGRESS_ALLOW_CIDRS_ENV = "AGENTFLOW_APPROVAL_EGRESS_ALLOW_CIDRS"


# ---------------------------------------------------------------------------
# Small duck-typing helpers shared by the assistant mixins


async def _maybe_call(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        method = getattr(obj, name, None)
        if callable(method):
            return await gh.await_maybe(method(*args))
    return default


def handler_repo(handler: Any) -> Any:
    return getattr(handler, "repo", None) or getattr(handler, "store", None)


async def repo_call(handler: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    repo = handler_repo(handler)
    if repo is None:
        return default
    value = await _maybe_call(repo, names, *args, default=None)
    if value is not None:
        return value
    # Repository methods live on the domain repository object (e.g. store.assistant).
    for attr in ("assistant", "catalog", "projects", "users", "project_credentials"):
        sub = getattr(repo, attr, None)
        if sub is None:
            continue
        value = await _maybe_call(sub, names, *args, default=None)
        if value is not None:
            return value
    return default


async def current_user(handler: Any, request: Any) -> Any:
    resolver = getattr(handler, "request_user", None)
    user: Any = None
    value: Any = None
    if callable(resolver):
        try:
            value = resolver(request, True)
        except TypeError:
            try:
                value = resolver(request)
            except TypeError:
                value = None
        if value is not None:
            value = await gh.await_maybe(value)
    if value is None:
        value = await ac.request_user(request, True, getattr(handler, "server", None))
    user = value
    if isinstance(user, tuple):
        user = user[0] if user else None
    return user


def _lang(request: Any) -> str:
    try:
        return request_language(request)
    except Exception:
        return "zh"


def lt(request: Any, zh: str, en: str) -> str:
    return en if _lang(request) == "en" else zh


async def _project_allowed(handler: Any, request: Any, project_id: str, user_id: int) -> bool:
    if project_id == "":
        return True
    check = getattr(handler, "workbench_project_allowed", None)
    if callable(check):
        try:
            return bool(await gh.await_maybe(check(request, project_id, user_id)))
        except TypeError:
            try:
                return bool(await gh.await_maybe(check(project_id, user_id)))
            except Exception:
                pass
        except Exception:
            pass
    project = await repo_call(handler, ("project", "Project"), project_id, default=None)
    if project is None:
        return False
    try:
        is_admin = await ac.is_platform_admin(request, getattr(handler, "server", None))
    except Exception:
        is_admin = False
    if is_admin:
        return True
    if getattr(project, "owner_id", 0) == user_id:
        return True
    members = getattr(project, "members", None) or []
    if getattr(project, "owner_id", 0) == 0 and not members:
        return True
    return any(getattr(member, "user_id", 0) == user_id for member in members)


# ---------------------------------------------------------------------------
# Preferences validation helpers


def _prefs_to_wire(prefs: Any) -> Any:
    if prefs is None:
        return gh.json_response(_default_sanitized_wire())
    try:
        from hhcortex.domain import assistant as domain_assistant

        safe = domain_assistant.sanitized_preferences(prefs)
    except Exception:
        safe = prefs
    if hasattr(safe, "to_wire"):
        return safe.to_wire()
    return safe


def _default_sanitized_wire() -> dict[str, Any]:
    try:
        from hhcortex.domain.assistant import sanitized_preferences
        from hhcortex.domain.models import AssistantPreferences

        return sanitized_preferences(AssistantPreferences()).to_wire()
    except Exception:
        return {
            "proactiveRoles": False,
            "proactiveSops": False,
            "steerOnSend": False,
            "workspaceDriver": "",
            "instructions": "",
            "skills": [],
            "memoryEnabled": False,
            "memory": "",
            "updatedAt": "0001-01-01T00:00:00Z",
        }


def _as_bool(value: Any, field: str) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    raise ValueError(f"json: cannot unmarshal {type(value).__name__} into Go struct field .{field} of type bool")


def _as_str(value: Any, field: str) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raise ValueError(f"json: cannot unmarshal {type(value).__name__} into Go struct field .{field} of type string")


def _as_str_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise TypeError(f"json: cannot unmarshal {type(value).__name__} into Go struct field .{field} of type []string")
    out: list[str] = []
    for item in value:
        if item is None:
            out.append("")
        elif isinstance(item, str):
            out.append(item)
        else:
            raise ValueError(f"json: cannot unmarshal {type(item).__name__} into Go struct field .{field} of type string")
    return out


def _api_config_from_dict(raw: Any) -> Any:
    from hhcortex.domain.models import ApprovalReviewAPIConfig

    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise TypeError("json: cannot unmarshal value into Go struct field .approvalReviewApi")
    return ApprovalReviewAPIConfig(
        protocol=_as_str(raw.get("protocol"), "protocol"),
        base_url=_as_str(raw.get("baseUrl"), "baseUrl"),
        model=_as_str(raw.get("model"), "model"),
        api_key=_as_str(raw.get("apiKey"), "apiKey"),
        api_key_configured=_as_bool(raw.get("apiKeyConfigured"), "apiKeyConfigured"),
        api_key_clear=_as_bool(raw.get("apiKeyClear"), "apiKeyClear"),
    )


def _parse_preferences_body(data: dict[str, Any], existing: Any) -> tuple[Any, dict[str, bool]]:
    from hhcortex.domain.models import AssistantPreferences

    body = AssistantPreferences(
        proactive_roles=_as_bool(data.get("proactiveRoles"), "proactiveRoles"),
        proactive_sops=_as_bool(data.get("proactiveSops"), "proactiveSops"),
        steer_on_send=_as_bool(data.get("steerOnSend"), "steerOnSend"),
        workspace_driver=_as_str(data.get("workspaceDriver"), "workspaceDriver"),
        instructions=_as_str(data.get("instructions"), "instructions"),
        skills=_as_str_list(data.get("skills"), "skills"),
        memory_enabled=_as_bool(data.get("memoryEnabled"), "memoryEnabled"),
        memory=_as_str(data.get("memory"), "memory"),
        approval_review_mode=_as_str(data.get("approvalReviewMode"), "approvalReviewMode"),
        approval_review_model=_as_str(data.get("approvalReviewModel"), "approvalReviewModel"),
        approval_review_api=_api_config_from_dict(data.get("approvalReviewApi")),
    )
    pointers = {
        "workspaceDriver": "workspaceDriver" in data,
        "skills": "skills" in data and data.get("skills") is not None,
        "memoryEnabled": "memoryEnabled" in data and data.get("memoryEnabled") is not None,
        "memory": "memory" in data and data.get("memory") is not None,
    }
    # The embedded struct decoder cannot tell an omitted bool from false, but
    # pointer fields keep the existing value when omitted.
    body.workspace_driver = existing.workspace_driver
    if "workspaceDriver" in data and data.get("workspaceDriver") is not None:
        body.workspace_driver = str(data.get("workspaceDriver") or "").strip()
    body.skills = list(existing.skills or [])
    body.memory_enabled = bool(existing.memory_enabled)
    body.memory = existing.memory
    return body, pointers


def _trim(value: Any) -> str:
    return (str(value) if value is not None else "").strip()


def approval_review_effective_origin(protocol: str, raw_base_url: str) -> str:
    base_url = _trim(raw_base_url)
    if base_url == "":
        proto = _trim(protocol)
        if proto == "messages":
            base_url = ASSISTANT_ANTHROPIC_API_BASE
        elif proto in ("chat", "responses"):
            base_url = "https://api.openai.com/v1"
        elif proto == "gemini":
            base_url = "https://generativelanguage.googleapis.com"
        else:
            return ""
    try:
        parsed = urlsplit(base_url)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    try:
        port = parsed.port
    except ValueError:
        return ""
    if not port:
        port = 443 if scheme == "https" else 80
    return f"{scheme}://{host}:{port}"


def approval_review_same_origin(proto_a: str, base_a: str, proto_b: str, base_b: str) -> bool:
    origin_a = approval_review_effective_origin(proto_a, base_a)
    origin_b = approval_review_effective_origin(proto_b, base_b)
    return origin_a != "" and origin_a == origin_b


def _allowed_egress_prefixes() -> list[str]:
    raw = __import__("os").environ.get(APPROVAL_EGRESS_ALLOW_CIDRS_ENV, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def validate_approval_review_base_url(raw: str, lang: str = "zh") -> Exception | None:
    en = lang == "en"
    if len(raw) > 512 or any(ch in raw for ch in " \t\r\n"):
        return ValueError("Invalid Base URL format." if en else "Base URL 格式不正确")
    try:
        parsed = urlsplit(raw)
    except ValueError:
        parsed = None
    if (
        parsed is None
        or parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ValueError("Base URL must start with https://." if en else "Base URL 必须以 https:// 开头")
    if parsed.scheme == "http" and len(_allowed_egress_prefixes()) == 0:
        if en:
            return ValueError(
                "Custom review Base URL requires https:// (to allow an internal http:// gateway, configure "
                f"{APPROVAL_EGRESS_ALLOW_CIDRS_ENV})."
            )
        return ValueError(
            "自定义审查 Base URL 仅支持 https://（如需允许内网 http:// 网关，请配置 "
            f"{APPROVAL_EGRESS_ALLOW_CIDRS_ENV}）。"
        )
    return None


def validate_approval_review_api_shape(cfg: Any, lang: str = "zh") -> Exception | None:
    en = lang == "en"
    if cfg is None:
        return ValueError("Enter the custom review API settings." if en else "请填写自定义审查 API 设置")
    if cfg.protocol not in APPROVAL_TARGET_PROTOCOLS:
        msg = (
            "Select a supported API protocol (Chat Completions, Responses, Messages, or Gemini)."
            if en
            else "请选择支持的接口协议（Chat Completions / Responses / Messages / Gemini）"
        )
        return ValueError(msg)
    if cfg.base_url:
        err = validate_approval_review_base_url(cfg.base_url, lang)
        if err is not None:
            return err
    if cfg.model == "":
        return ValueError("Enter the custom review model ID." if en else "请填写自定义审查模型 ID")
    if len(cfg.model) > 160 or not _valid_engine_model(cfg.model):
        return ValueError("Invalid custom review model ID." if en else "自定义审查模型 ID 格式不正确")
    return None


def validate_approval_review_api_key(cfg: Any, lang: str = "zh") -> Exception | None:
    en = lang == "en"
    if cfg is None or not cfg.api_key:
        return ValueError("Enter the custom review API key." if en else "请填写自定义审查 API Key")
    if len(cfg.api_key) > 512 or "\r" in cfg.api_key or "\n" in cfg.api_key:
        return ValueError("Invalid custom review API key format." if en else "自定义审查 API Key 格式不正确")
    return None


def validate_approval_review_model(raw: str, lang: str = "zh") -> tuple[str, Exception | None]:
    from . import feature_model as fm

    en = lang == "en"
    value = _trim(raw)
    if value == "":
        return "", None
    prefix = fm.ASSISTANT_ENGINE_CODEBUDDY + ":"
    if value.startswith(prefix):
        value = value[len(prefix) :].strip()
        if value == "":
            return "", ValueError("Review model ID cannot be empty." if en else "审查模型 ID 不能为空")
    if len(value) > 160:
        return "", ValueError("Review model ID is too long." if en else "审查模型 ID 过长")
    if ":" in value and not fm.assistant_model_has_engine_prefix(value):
        return "", ValueError(
            "Unsupported CLI prefix for review model. Choose a configured model or use <CLI>:<model-id>."
            if en
            else "审查模型 CLI 前缀不受支持；请选择已配置模型或使用 <CLI>:<模型ID> 的格式"
        )
    _engine, model_id = fm.assistant_model_engine(value)
    if not fm.assistant_valid_engine_model(model_id):
        return "", ValueError("Invalid review model ID." if en else "审查模型 ID 格式不正确")
    return value, None


def _valid_engine_model(model: str) -> bool:
    from . import feature_model as fm

    return fm.assistant_valid_engine_model(model)


def normalize_and_validate_assistant_preferences(body: Any, existing: Any, lang: str = "zh") -> tuple[Any, Exception | None]:
    from hhcortex.domain.assistant import effective_approval_review_mode
    from hhcortex.domain.models import ApprovalReviewAPIConfig

    en = lang == "en"
    out = replace(body)
    out.skills = list(body.skills or [])
    raw_mode = _trim(body.approval_review_mode)
    mode_explicit = raw_mode != ""
    mode = raw_mode
    if mode == "":
        api = body.approval_review_api
        if api is not None and (_trim(api.model) != "" or _trim(api.api_key) != "" or _trim(api.base_url) != ""):
            mode = "api"
        elif _trim(body.approval_review_model) != "":
            mode = "cli"
        else:
            mode = effective_approval_review_mode(existing)
    if mode not in ("follow", "cli", "api"):
        return out, ValueError("Unsupported review mode." if en else "审查模式不受支持")
    out.approval_review_mode = mode

    if _trim(body.approval_review_model) != "":
        model, err = validate_approval_review_model(body.approval_review_model, lang)
        if err is not None:
            return out, err
        out.approval_review_model = model
    elif mode_explicit and mode == "cli":
        return out, ValueError(
            "Select or enter a custom review model ID." if en else "请选择或填写自定义审查模型 ID"
        )
    else:
        out.approval_review_model = existing.approval_review_model

    origin_changed_without_key = False
    if body.approval_review_api is not None:
        cfg = ApprovalReviewAPIConfig(
            protocol=_trim(body.approval_review_api.protocol),
            base_url=_trim(body.approval_review_api.base_url),
            model=_trim(body.approval_review_api.model),
        )
        existing_api = existing.approval_review_api
        if body.approval_review_api.api_key_clear:
            cfg.api_key = ""
        elif _trim(body.approval_review_api.api_key) != "":
            cfg.api_key = _trim(body.approval_review_api.api_key)
        elif existing_api is not None and _trim(existing_api.api_key) != "":
            if approval_review_same_origin(
                existing_api.protocol, existing_api.base_url, cfg.protocol, cfg.base_url
            ):
                cfg.api_key = _trim(existing_api.api_key)
            else:
                origin_changed_without_key = True
        if cfg.protocol == "" and cfg.base_url == "" and cfg.model == "" and cfg.api_key == "":
            out.approval_review_api = None
        else:
            out.approval_review_api = cfg
    else:
        out.approval_review_api = existing.approval_review_api

    if mode == "api":
        err = validate_approval_review_api_shape(out.approval_review_api, lang)
        if err is not None:
            return out, err
        if origin_changed_without_key:
            return out, ValueError(
                "API origin changed. Re-enter the custom review API key."
                if en
                else "API 地址已跨源变更，请重新填写自定义审查 API Key"
            )
        err = validate_approval_review_api_key(out.approval_review_api, lang)
        if err is not None:
            return out, err
    elif out.approval_review_api is not None and out.approval_review_api.base_url != "":
        err = validate_approval_review_base_url(out.approval_review_api.base_url, lang)
        if err is not None:
            return out, err
    return out, None


def _skill_wire(skill: Any, project_names: dict[str, str]) -> dict[str, Any]:
    project_id = getattr(skill, "project_id", "") or ""
    out: dict[str, Any] = {
        "id": getattr(skill, "id", ""),
        "name": getattr(skill, "name", ""),
    }
    description = getattr(skill, "description", "") or ""
    if description:
        out["description"] = description
    if project_id:
        out["projectId"] = project_id
    project_name = project_names.get(project_id, "")
    if project_name:
        out["projectName"] = project_name
    out["shared"] = bool(getattr(skill, "shared", False))
    return out


class AssistantPreferencesMixin:
    """Assistant preferences and approval review probe handlers."""

    async def preferences(self, request: Any) -> Any:
        user = await current_user(self, request)
        lang = _lang(request)
        if user is None or getattr(user, "id", 0) <= 0:
            return gh.json_response({"error": lt(request, "请先登录", "Sign in first.")}, 401)
        if request.method.upper() == "GET":
            prefs = await repo_call(self, ("assistant_preferences", "AssistantPreferences"), user.id) or None
            return gh.json_response(_prefs_to_wire(prefs))
        try:
            data = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        except Exception:
            data = None
        if not isinstance(data, dict):
            return gh.json_response({"error": lt(request, "设置格式不正确", "Invalid settings format.")}, 400)
        en = lang == "en"
        existing = await repo_call(
            self, ("assistant_preferences", "AssistantPreferences"), user.id, default=None
        )
        if existing is None:
            from hhcortex.domain.models import AssistantPreferences

            existing = AssistantPreferences()
        try:
            body, _pointers = _parse_preferences_body(data, existing)
        except (ValueError, TypeError):
            return gh.json_response({"error": lt(request, "设置格式不正确", "Invalid settings format.")}, 400)
        instructions = body.instructions or ""
        if len(instructions) > ASSISTANT_PREFERENCES_INSTRUCTIONS_MAX:
            msg = (
                f"Custom instructions cannot exceed {ASSISTANT_PREFERENCES_INSTRUCTIONS_MAX} characters."
                if en
                else f"自定义规则最多 {ASSISTANT_PREFERENCES_INSTRUCTIONS_MAX} 字"
            )
            return gh.json_response({"error": msg}, 400)
        if "workspaceDriver" in data and data.get("workspaceDriver") is not None:
            driver = str(data.get("workspaceDriver") or "").strip()
            body.workspace_driver = driver
            from hhcortex.domain.assistant import valid_assistant_workspace_driver

            if not valid_assistant_workspace_driver(driver):
                msg = (
                    "Workspace preference must be docker, native, or empty."
                    if en
                    else "对话工作区倾向只能是 docker、native 或留空"
                )
                return gh.json_response({"error": msg}, 400)
        if "memoryEnabled" in data and data.get("memoryEnabled") is not None:
            try:
                body.memory_enabled = _as_bool(data.get("memoryEnabled"), "memoryEnabled")
            except (ValueError, TypeError):
                return gh.json_response({"error": lt(request, "设置格式不正确", "Invalid settings format.")}, 400)
        if "memory" in data and data.get("memory") is not None:
            try:
                body.memory = _trim(_as_str(data.get("memory"), "memory"))
            except (ValueError, TypeError):
                return gh.json_response({"error": lt(request, "设置格式不正确", "Invalid settings format.")}, 400)
            if len(body.memory) > ASSISTANT_PREFERENCES_MEMORY_MAX:
                msg = (
                    f"Memory cannot exceed {ASSISTANT_PREFERENCES_MEMORY_MAX} characters."
                    if en
                    else f"记忆最多 {ASSISTANT_PREFERENCES_MEMORY_MAX} 字"
                )
                return gh.json_response({"error": msg}, 400)
        if "skills" in data and data.get("skills") is not None:
            try:
                raw_skills = _as_str_list(data.get("skills"), "skills")
            except (ValueError, TypeError):
                return gh.json_response({"error": lt(request, "设置格式不正确", "Invalid settings format.")}, 400)
            skills, bind_err = await self.assistant_bindable_skills(request, user.id, raw_skills, lang)
            if bind_err is not None:
                return gh.json_response({"error": str(bind_err)}, 400)
            body.skills = skills
        normalized, err = normalize_and_validate_assistant_preferences(body, existing, lang)
        if err is not None:
            return gh.json_response({"error": str(err)}, 400)
        try:
            from hhcortex.repo.assistant import AssistantPreferencesKeep

            keep = AssistantPreferencesKeep(
                skills="skills" not in data or data.get("skills") is None,
                memory_enabled="memoryEnabled" not in data or data.get("memoryEnabled") is None,
                memory="memory" not in data or data.get("memory") is None,
            )
        except Exception:
            keep = None
        try:
            saved = await repo_call(
                self,
                ("save_assistant_preferences", "SaveAssistantPreferences"),
                user.id,
                normalized,
                keep,
            )
        except Exception:
            return gh.json_response(
                {"error": lt(request, "保存设置失败，请重试", "Could not save settings. Try again.")}, 500
            )
        if saved is None:
            return gh.json_response(
                {"error": lt(request, "保存设置失败，请重试", "Could not save settings. Try again.")}, 500
            )
        return gh.json_response(_prefs_to_wire(saved))

    async def skill_bindable(self, request: Any, skill: Any, user_id: int) -> bool:
        if bool(getattr(skill, "shared", False)):
            return True
        project_id = getattr(skill, "project_id", "") or ""
        return project_id != "" and await _project_allowed(self, request, project_id, user_id)

    async def bindable_skills(self, request: Any) -> Any:
        user = await current_user(self, request)
        if user is None or getattr(user, "id", 0) <= 0:
            return gh.json_response({"error": lt(request, "请先登录", "Sign in first.")}, 401)
        projects = await repo_call(self, ("projects", "Projects"), default=[]) or []
        project_names = {getattr(p, "id", ""): getattr(p, "name", "") for p in projects}
        skills = await repo_call(self, ("skills", "Skills"), default=[]) or []
        out: list[dict[str, Any]] = []
        for skill in skills:
            if not await self.skill_bindable(request, skill, user.id):
                continue
            out.append(_skill_wire(skill, project_names))
        return gh.json_response(out)

    async def assistant_bindable_skills(
        self, request: Any, user_id: int, ids: list[str], lang: str = "zh"
    ) -> tuple[list[str], Exception | None]:
        en = lang == "en"
        out: list[str] = []
        seen: set[str] = set()
        for raw in ids:
            skill_id = _trim(raw)
            if skill_id == "" or skill_id in seen:
                continue
            seen.add(skill_id)
            skill = await repo_call(self, ("skill", "Skill"), skill_id, default=None)
            if skill is None or not await self.skill_bindable(request, skill, user_id):
                msg = (
                    f"Skill {skill_id} does not exist or you cannot use it."
                    if en
                    else f"技能 {skill_id} 不存在或你没有权限使用"
                )
                return [], ValueError(msg)
            out.append(skill_id)
        if len(out) > ASSISTANT_PREFERENCES_SKILLS_MAX:
            msg = (
                f"You can bind up to {ASSISTANT_PREFERENCES_SKILLS_MAX} skills."
                if en
                else f"最多绑定 {ASSISTANT_PREFERENCES_SKILLS_MAX} 个技能"
            )
            return [], ValueError(msg)
        return out, None

    async def probe_approval_review_models(self, request: Any) -> Any:
        user = await current_user(self, request)
        if user is None or getattr(user, "id", 0) <= 0:
            return gh.json_response({"error": lt(request, "请先登录", "Sign in first.")}, 401)
        try:
            data = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        if not isinstance(data, dict):
            return gh.json_response({"error": lt(request, "未登录或参数无效", "Invalid request.")}, 400)
        lang = _lang(request)
        protocol = _trim(data.get("protocol"))
        if protocol not in APPROVAL_TARGET_PROTOCOLS:
            return gh.json_response(
                {
                    "error": lt(
                        request,
                        "请选择支持的接口协议（Chat Completions / Responses / Messages / Gemini）",
                        "Select a supported API protocol (Chat Completions, Responses, Messages, or Gemini).",
                    )
                }
            )
        existing_api = None
        if handler_repo(self) is not None:
            prefs = await repo_call(
                self, ("assistant_preferences", "AssistantPreferences"), user.id, default=None
            )
            existing_api = getattr(prefs, "approval_review_api", None) if prefs is not None else None
        base_url = ""
        if existing_api is not None:
            base_url = _trim(getattr(existing_api, "base_url", ""))
        if "baseUrl" in data and data.get("baseUrl") is not None:
            base_url = _trim(data.get("baseUrl"))
        if base_url != "":
            err = validate_approval_review_base_url(base_url, lang)
            if err is not None:
                return gh.json_response({"error": str(err)})
        api_key = _trim(data.get("apiKey"))
        api_key_clear = bool(data.get("apiKeyClear"))
        if (
            api_key == ""
            and not api_key_clear
            and existing_api is not None
            and _trim(getattr(existing_api, "api_key", "")) != ""
        ):
            if approval_review_same_origin(
                getattr(existing_api, "protocol", ""),
                getattr(existing_api, "base_url", ""),
                protocol,
                base_url,
            ):
                api_key = _trim(getattr(existing_api, "api_key", ""))
            else:
                return gh.json_response(
                    {
                        "error": lt(
                            request,
                            "API 地址已跨源变更，请重新填写自定义审查 API Key",
                            "API origin changed. Re-enter the custom review API key.",
                        )
                    }
                )
        if api_key == "":
            return gh.json_response(
                {
                    "error": lt(
                        request,
                        "请先填写自定义审查 API Key",
                        "Enter the custom review API key first.",
                    )
                }
            )
        try:
            from .assistant_approval_http import discover_approval_review_api_models

            models = await discover_approval_review_api_models(protocol, api_key, base_url, timeout=10.0)
        except Exception as exc:
            return gh.json_response(
                {
                    "error": lt(request, "获取模型列表失败：", "Could not load models: ")
                    + str(exc)
                }
            )
        if not models:
            return gh.json_response(
                {
                    "error": lt(
                        request,
                        "服务没有返回可用模型，可以手动填写模型 ID",
                        "The provider returned no models. You can enter a model ID manually.",
                    )
                }
            )
        return gh.json_response({"models": [_cli_model_wire(m) for m in models], "source": "remote"})


def _cli_model_wire(model: Any) -> dict[str, Any]:
    if hasattr(model, "to_wire"):
        wire = model.to_wire()
        return {k: wire.get(k) for k in ("id", "name", "efforts", "defaultEffort", "reasoningEfforts", "discoveredReasoningEfforts") if k in wire}
    if isinstance(model, dict):
        out: dict[str, Any] = {"id": model.get("id", "")}
        if model.get("name"):
            out["name"] = model["name"]
        if model.get("efforts"):
            out["efforts"] = model["efforts"]
        if model.get("defaultEffort"):
            out["defaultEffort"] = model["defaultEffort"]
        if model.get("reasoningEfforts") is not None:
            out["reasoningEfforts"] = model["reasoningEfforts"]
        if model.get("discoveredReasoningEfforts") is not None:
            out["discoveredReasoningEfforts"] = model["discoveredReasoningEfforts"]
        return out
    out = {"id": getattr(model, "id", "")}
    if getattr(model, "name", ""):
        out["name"] = model.name
    return out


class _RouteProxy:
    """Binds an AssistantPreferencesMixin method to a lazily-created handler."""

    def __init__(self, server: Any, method: str) -> None:
        self.server = server
        self.method = method

    def _handler(self) -> Any:
        handler = self.server.handlers.get("assistant")
        if handler is None:
            handler = _StandaloneAssistantHandlers(self.server)
            self.server.handlers["assistant"] = handler
            self.server.assistant = handler
        return handler

    async def __call__(self, request: Any) -> Any:
        return await getattr(self._handler(), self.method)(request)


class _StandaloneAssistantHandlers(AssistantPreferencesMixin):
    def __init__(self, server: Any) -> None:
        self.server = server
        self.repo = getattr(server, "store", None) or getattr(server, "repo", None)
        self.store = self.repo
        self.engine = getattr(server, "engine", None)
        self.notifications = getattr(server, "notifications", None)


def register_routes(server: Any) -> None:
    server.add_route("GET", "/api/assistant/preferences", _RouteProxy(server, "preferences"))
    server.add_route("PUT", "/api/assistant/preferences", _RouteProxy(server, "preferences"))
    server.add_route("GET", "/api/assistant/preferences/skills", _RouteProxy(server, "bindable_skills"))
    server.add_route(
        "POST", "/api/assistant/approval-review/probe", _RouteProxy(server, "probe_approval_review_models")
    )


__all__ = [
    "APPROVAL_EGRESS_ALLOW_CIDRS_ENV",
    "APPROVAL_TARGET_PROTOCOLS",
    "ASSISTANT_PREFERENCES_INSTRUCTIONS_MAX",
    "ASSISTANT_PREFERENCES_MEMORY_MAX",
    "ASSISTANT_PREFERENCES_SKILLS_MAX",
    "AssistantPreferencesMixin",
    "approval_review_effective_origin",
    "approval_review_same_origin",
    "handler_repo",
    "normalize_and_validate_assistant_preferences",
    "register_routes",
    "repo_call",
    "validate_approval_review_api_key",
    "validate_approval_review_api_shape",
    "validate_approval_review_base_url",
    "validate_approval_review_model",
]