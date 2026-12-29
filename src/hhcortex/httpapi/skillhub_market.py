"""SkillHub market proxy and install endpoints."""

from __future__ import annotations

import asyncio
import copy
import math
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from . import project_access as pa
from . import skill_files
from .skillhub_client import (
    SKILLHUB_SITE_URL,
    SkillhubClient,
    SkillhubError,
    is_skillhub_not_found,
    new_skillhub_client_from_env,
    skillhub_user_key,
)

SKILLHUB_DEFAULT_PAGE_SIZE = 24
SKILLHUB_MAX_PAGE_SIZE = 50
SKILLHUB_MAX_DESCRIPTION = 500
SKILLHUB_FILE_PREVIEW_LIMIT = 1 << 20

SKILLHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SKILLHUB_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}$")
SKILLHUB_SKILL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SKILLHUB_SORT_FIELDS = frozenset({"downloads", "score", "updated_at"})
SKILLHUB_REPORT_TONES = frozenset({"benign"})
SKILLHUB_PROVIDER = "skillhub"
SKILL_SOURCE_SKILLHUB = "skillhub"


def _sorted_map(values: dict[str, Any]) -> dict[str, Any]:
    return {key: values[key] for key in sorted(values)}


def _first_non_empty(*values: Any) -> str:
    for value in values:
        text = value if isinstance(value, str) else ""
        if text.strip() != "":
            return text
    return ""


def _trim(value: Any) -> str:
    return (value if isinstance(value, str) else "").strip()


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _str_from(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def _int_from(data: dict[str, Any], key: str) -> int:
    value = data.get(key)
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return 0


def _limits() -> tuple[int, int, int]:
    try:
        from hhcortex.domain import assets as _assets

        return (
            int(_assets.SkillFileMaxBytes),
            int(_assets.SkillMaxFileCount),
            int(_assets.SkillTotalMaxBytes),
        )
    except Exception:
        return (1 << 20, 500, 64 << 20)


def skillhub_fail(c: Any, err: BaseException) -> Response:
    if isinstance(err, SkillhubError):
        return gh.json_response({"error": err.message}, err.status)
    return gh.respond(err)


def _path_escape(value: str) -> str:
    return skill_files.path_escape_rfc5987(value)


def skillhub_homepage(namespace: str, slug: str) -> str:
    if namespace == "":
        return SKILLHUB_SITE_URL + "/skills/" + _path_escape(slug)
    return SKILLHUB_SITE_URL + "/skills/" + _path_escape(namespace) + "/" + _path_escape(slug)


def _format_go_float(value: float) -> str:
    if math.isnan(value) or value in (float("inf"), float("-inf")):
        return str(value)
    if value == int(value) and abs(value) < 1e21:
        return str(int(value))
    text = repr(value)
    if "e" in text or "E" in text:
        # Expand scientific notation the way strconv.FormatFloat('f', -1, 64) does.
        from decimal import Decimal

        return format(Decimal(text), "f").rstrip(".") if "." in format(Decimal(text), "f") else format(Decimal(text), "f")
    if text.endswith(".0"):
        return text[:-2]
    return text


def skillhub_labels(raw: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(raw, dict):
        return out
    for key in sorted(raw):
        if not isinstance(key, str):
            continue
        value = raw[key]
        if isinstance(value, bool):
            out[key] = "true" if value else "false"
        elif isinstance(value, str):
            out[key] = value
        elif isinstance(value, (int, float)):
            out[key] = _format_go_float(float(value))
    return out


def skillhub_target(request: Request) -> tuple[str, str, bool]:
    slug = _trim((request.path_params or {}).get("slug"))
    namespace = _trim(gh.query(request, "namespace"))
    if not SKILLHUB_SLUG_RE.match(slug) or (namespace != "" and not SKILLHUB_SLUG_RE.match(namespace)):
        return "", "", False
    return slug, namespace, True


def skillhub_version_param(raw: Any) -> tuple[str, bool]:
    version = _trim(raw)
    if version != "" and not SKILLHUB_VERSION_RE.match(version):
        return "", False
    return version, True


async def skillhub_list_query(request: Request) -> tuple[dict[str, str], int, int]:
    query: dict[str, str] = {}
    keyword = _trim(gh.query(request, "keyword"))
    if keyword != "":
        if len(keyword) > 100:
            keyword = keyword[:100]
        query["keyword"] = keyword
    category = _trim(gh.query(request, "category"))
    if category != "" and SKILLHUB_SLUG_RE.match(category):
        query["category"] = category
    sort_by = _trim(gh.query(request, "sortBy"))
    if sort_by not in SKILLHUB_SORT_FIELDS:
        sort_by = "downloads"
    query["sortBy"] = sort_by
    query["order"] = "desc"
    try:
        page = int(_trim(gh.query(request, "page")))
    except ValueError:
        page = 1
    page = max(page, 1)
    raw_size = _trim(gh.query(request, "pageSize"))
    try:
        size = int(raw_size)
    except ValueError:
        size = SKILLHUB_DEFAULT_PAGE_SIZE
    if size < 1:
        size = SKILLHUB_DEFAULT_PAGE_SIZE
    size = min(size, SKILLHUB_MAX_PAGE_SIZE)
    query["page"] = str(page)
    query["pageSize"] = str(size)
    return query, page, size


def _skillhub_list_item(raw: dict[str, Any]) -> dict[str, Any]:
    ns = _dict(raw.get("namespace"))
    handle = _str_from(ns, "handle")
    display_name = _str_from(ns, "displayName")
    slug = _str_from(raw, "slug")
    out: dict[str, Any] = {}
    out["slug"] = slug
    out["namespace"] = handle
    out["name"] = _trim(_first_non_empty(_str_from(raw, "name"), slug))
    out["description"] = _trim(
        _first_non_empty(_str_from(raw, "description_zh"), _str_from(raw, "description"))
    )
    icon = _str_from(raw, "iconUrl")
    if icon != "":
        out["iconUrl"] = icon
    out["category"] = _str_from(raw, "category")
    out["version"] = _str_from(raw, "version")
    out["ownerName"] = _trim(
        _first_non_empty(display_name, _str_from(raw, "ownerName"), handle)
    )
    out["homepage"] = skillhub_homepage(handle, slug)
    out["downloads"] = _int_from(raw, "downloads")
    out["stars"] = _int_from(raw, "stars")
    out["labels"] = skillhub_labels(raw.get("labels"))
    if raw.get("verified") is True:
        out["verified"] = True
    updated_at = _int_from(raw, "updated_at")
    if updated_at != 0:
        out["updatedAt"] = updated_at
    return out


def _safe_report_url(raw: Any) -> str:
    text = _trim(raw)
    if text == "":
        return ""
    try:
        parsed = urlsplit(text)
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    if host is None or host == "":
        return ""
    return text


def skillhub_security_reports(raw: Any) -> dict[str, dict[str, Any]] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        import json

        try:
            raw = json.loads(raw)
        except Exception:
            return None
    if not isinstance(raw, dict) or len(raw) == 0:
        return None
    out: dict[str, dict[str, Any]] = {}
    for vendor in sorted(raw):
        entry = raw[vendor]
        if entry is None:
            entry = {}
        if not isinstance(entry, dict):
            return None
        status = _trim(entry.get("status"))
        status_text = _trim(_first_non_empty(entry.get("statusText"), status))
        report: dict[str, Any] = {}
        report["status"] = status
        report["statusText"] = status_text
        report_url = _safe_report_url(entry.get("reportUrl"))
        if report_url:
            report["reportUrl"] = report_url
        report["safe"] = status in SKILLHUB_REPORT_TONES
        out[vendor] = report
    return out


def skillhub_version_out(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    out["version"] = _str_from(raw, "version")
    out["changelog"] = _str_from(raw, "changelog")
    out["createdAt"] = _int_from(raw, "createdAt")
    reports = skillhub_security_reports(raw.get("securityReports"))
    if reports is not None:
        out["securityReports"] = reports
    return out


def _decode_payload(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        return None
    return raw


class SkillhubHandlers:
    """Handler group for /api/skillhub/* routes."""

    def __init__(self, server: Any, client: SkillhubClient | Any | None = None) -> None:
        self.server = server
        if client is None:
            client = getattr(server, "skillhub_client", None)
        if client is None:
            client = new_skillhub_client_from_env()
        self.client = client
        self._write_lock = asyncio.Lock()

    @property
    def store(self) -> Any:
        return ac._repo_of(self.server)

    async def user_key(self, request: Request, server: Any) -> str:
        user = await ac.request_user(request, True, server)
        if user is None:
            return ""
        return skillhub_user_key(
            int(getattr(user, "id", 0) or 0), str(getattr(user, "login_name", "") or "")
        )

    async def list(self, request: Request, server: Any) -> Response:
        query, page, size = await skillhub_list_query(request)
        try:
            remote = await self.client.list(query, await self.user_key(request, server))
        except Exception as err:
            return skillhub_fail(request, err)
        data = _dict(remote.get("data"))
        raw_skills = data.get("skills")
        skills = raw_skills if isinstance(raw_skills, list) else []
        items = [_skillhub_list_item(item) for item in skills if isinstance(item, dict)]
        payload = _sorted_map(
            {
                "total": _int_from(data, "total"),
                "page": page,
                "pageSize": size,
                "items": items,
            }
        )
        return gh.json_response(payload)

    async def categories(self, request: Request, server: Any) -> Response:
        try:
            items = await self.client.category_list(await self.user_key(request, server))
        except Exception as err:
            return skillhub_fail(request, err)
        return gh.json_response({"items": list(items or [])})

    async def detail(self, request: Request, server: Any) -> Response:
        slug, namespace, ok = skillhub_target(request)
        if not ok:
            return gh.json_response({"error": "无效的 SkillHub 技能标识"}, 400)
        try:
            raw_detail = await self.client.detail(slug, namespace, await self.user_key(request, server))
        except Exception as err:
            return skillhub_fail(request, err)
        d = _dict(raw_detail)
        d_ns = _dict(d.get("namespace"))
        d_owner = _dict(d.get("owner"))
        ns = _trim(_first_non_empty(_str_from(d_ns, "handle"), namespace, _str_from(d_owner, "handle")))
        latest_raw = d.get("latestVersion")
        latest: dict[str, Any] | None = None
        if isinstance(latest_raw, dict) and _str_from(latest_raw, "version") != "":
            latest = skillhub_version_out(latest_raw)
        s = _dict(d.get("skill"))
        stats = _dict(s.get("stats"))
        s_slug = _first_non_empty(_str_from(s, "slug"), slug)
        sub_categories: Any = None
        if isinstance(s.get("subCategories"), list):
            sub_categories = []
            for item in s["subCategories"]:
                cat = _dict(item)
                sub_categories.append(
                    {"key": _str_from(cat, "key"), "name": _str_from(cat, "name")}
                )
        skill = _sorted_map(
            {
                "slug": s_slug,
                "namespace": ns,
                "name": _trim(
                    _first_non_empty(_str_from(s, "displayName"), _str_from(s, "slug"), slug)
                ),
                "summary": _trim(
                    _first_non_empty(_str_from(s, "summary_zh"), _str_from(s, "summary"))
                ),
                "iconUrl": _str_from(s, "iconUrl"),
                "category": _str_from(s, "category"),
                "subCategories": sub_categories,
                "labels": skillhub_labels(s.get("labels")),
                "createdAt": _int_from(s, "createdAt"),
                "downloads": _int_from(stats, "downloads"),
                "stars": _int_from(stats, "stars"),
                "installs": _int_from(stats, "installs"),
                "versionCount": _int_from(stats, "versions"),
                "homepage": skillhub_homepage(ns, s_slug),
            }
        )
        owner = {
            "displayName": _trim(
                _first_non_empty(
                    _str_from(d_owner, "displayName"), _str_from(d_ns, "displayName"), ns
                )
            ),
            "handle": _str_from(d_owner, "handle"),
        }
        payload = _sorted_map(
            {
                "skill": skill,
                "latestVersion": latest,
                "owner": owner,
                "securityReports": skillhub_security_reports(d.get("securityReports")),
            }
        )
        return gh.json_response(payload)

    async def versions(self, request: Request, server: Any) -> Response:
        slug, namespace, ok = skillhub_target(request)
        if not ok:
            return gh.json_response({"error": "无效的 SkillHub 技能标识"}, 400)
        try:
            remote = await self.client.versions(slug, namespace, await self.user_key(request, server))
        except Exception as err:
            return skillhub_fail(request, err)
        out = [skillhub_version_out(_dict(item)) for item in list(remote or []) if isinstance(item, dict)]
        return gh.json_response({"versions": out})

    async def files(self, request: Request, server: Any) -> Response:
        slug, namespace, ok = skillhub_target(request)
        if not ok:
            return gh.json_response({"error": "无效的 SkillHub 技能标识"}, 400)
        version, ok = skillhub_version_param(gh.query(request, "version"))
        if not ok:
            return gh.json_response({"error": "无效的版本号"}, 400)
        try:
            raw_files = await self.client.files(
                slug, namespace, version, await self.user_key(request, server)
            )
        except Exception as err:
            return skillhub_fail(request, err)
        files: list[dict[str, Any]] = []
        for item in list(raw_files or []):
            if not isinstance(item, dict):
                continue
            entry: dict[str, Any] = {}
            entry["path"] = _str_from(item, "path")
            entry["size"] = _int_from(item, "size")
            sha = _str_from(item, "sha256")
            if sha != "":
                entry["sha256"] = sha
            files.append(entry)
        payload = _sorted_map({"version": version, "files": files})
        return gh.json_response(payload)

    async def file(self, request: Request, server: Any) -> Response:
        slug, namespace, ok = skillhub_target(request)
        if not ok:
            return gh.json_response({"error": "无效的 SkillHub 技能标识"}, 400)
        version, ok = skillhub_version_param(gh.query(request, "version"))
        if not ok:
            return gh.json_response({"error": "无效的版本号"}, 400)
        file_path = _trim(gh.query(request, "path"))
        try:
            from hhcortex.domain.assets import validate_relative_file_path

            validate_relative_file_path(file_path)
        except Exception:
            return gh.json_response({"error": "无效的文件路径"}, 400)
        try:
            content = await self.client.file(
                slug,
                namespace,
                version,
                file_path,
                await self.user_key(request, server),
                SKILLHUB_FILE_PREVIEW_LIMIT,
            )
        except SkillhubError as err:
            if err.upstream == 413:
                payload = _sorted_map(
                    {
                        "path": file_path,
                        "previewable": False,
                        "reason": "文件超过 1MB，不支持预览",
                    }
                )
                return gh.json_response(payload)
            return skillhub_fail(request, err)
        except Exception as err:
            return skillhub_fail(request, err)
        content = bytes(content or b"")
        try:
            text = content.decode("utf-8")
            valid = True
        except UnicodeDecodeError:
            text = ""
            valid = False
        if not valid:
            payload = _sorted_map(
                {
                    "path": file_path,
                    "size": len(content),
                    "previewable": False,
                    "reason": "二进制文件，不支持预览",
                }
            )
            return gh.json_response(payload)
        payload = _sorted_map(
            {
                "path": file_path,
                "size": len(content),
                "previewable": True,
                "content": text,
            }
        )
        return gh.json_response(payload)

    async def evaluation(self, request: Request, server: Any) -> Response:
        slug, namespace, ok = skillhub_target(request)
        if not ok:
            return gh.json_response({"error": "无效的 SkillHub 技能标识"}, 400)
        try:
            raw_eval = await self.client.evaluation(
                slug, namespace, await self.user_key(request, server)
            )
        except Exception as err:
            if is_skillhub_not_found(err):
                return gh.json_response({"available": False})
            return skillhub_fail(request, err)
        e = _dict(raw_eval)
        dimensions = e.get("dimensions")
        if dimensions is None or dimensions == "" or dimensions == "null":
            return gh.json_response({"available": False})
        updated_at = max(_int_from(e, "updatedAt"), _int_from(e, "createdAt"))
        payload = _sorted_map(
            {
                "available": True,
                "dimensions": dimensions,
                "summary": _str_from(e, "summary"),
                "userSummary": _str_from(e, "userSummary"),
                "updatedAt": updated_at,
            }
        )
        return gh.json_response(payload)

    async def _require_project_writer(self, request: Request, server: Any, project_id: str) -> Response | None:
        return await pa.require_project_writer(request, server, project_id)

    async def _require_asset_writer(
        self, request: Request, server: Any, project_id: str, global_asset: bool
    ) -> Response | None:
        return await pa.require_asset_writer(request, server, project_id, global_asset)

    async def skillhub_package(
        self, request: Request, server: Any, slug: str, namespace: str, version: str
    ) -> tuple[list[Any] | None, BaseException | None]:
        file_max, skill_count, skill_total = _limits()
        zip_limit = skill_total + (1 << 20)
        try:
            raw = await self.client.download(
                slug,
                namespace,
                version,
                await self.user_key(request, server),
                zip_limit,
            )
        except Exception as err:
            return None, err
        try:
            files = skill_files.read_skill_zip_bytes(
                bytes(raw or b""), f"{slug}-{version}.zip", None, file_max
            )
        except Exception as err:
            return None, gh.HTTPError(422, "技能包无法安装：" + str(err))
        if len(files) > skill_count:
            return None, gh.HTTPError(
                422,
                f"技能包无法安装：包含 {len(files)} 个文件，超过单个技能最多 {skill_count} 个文件的限额",
            )
        return files, None

    async def _install_conflict(
        self, project_id: str, namespace: str, slug: str, ident: str
    ) -> gh.HTTPError | None:
        store = self.store
        catalog = getattr(store, "catalog", None) if store is not None else None
        skills = await gh.await_maybe(catalog.skills()) if catalog is not None else []
        for skill in list(skills or []):
            src = getattr(skill, "source", None)
            if str(getattr(skill, "project_id", "") or "") != project_id or src is None:
                continue
            if str(getattr(src, "provider", "") or "") != SKILLHUB_PROVIDER:
                continue
            if str(getattr(src, "slug", "") or "") != slug:
                continue
            src_ns = str(getattr(src, "namespace", "") or "")
            if namespace == "" or src_ns == "" or src_ns == namespace:
                return gh.HTTPError(
                    409,
                    f"本项目已安装该技能（标识 {getattr(skill, 'id', '')}），如需新版本请使用更新",
                )
        existing = await gh.await_maybe(catalog.skill(ident)) if catalog is not None else None
        if existing is not None:
            owner = "其他项目"
            existing_project = str(getattr(existing, "project_id", "") or "")
            if existing_project == project_id:
                owner = "本项目"
            else:
                projects = getattr(store, "projects", None) if store is not None else None
                if projects is not None:
                    project = await gh.await_maybe(projects.project(existing_project))
                    if project is not None and _trim(getattr(project, "name", "")) != "":
                        owner = "项目「" + str(getattr(project, "name", "")) + "」"
            return gh.HTTPError(409, f"技能标识「{ident}」已被{owner}使用，请换一个")
        return None

    async def install(self, request: Request, server: Any) -> Response:
        try:
            raw = await gh.decode(request)
        except gh.HTTPError as err:
            return gh.respond(err)
        if not isinstance(raw, dict):
            return gh.json_response({"error": "invalid request body"}, 400)
        slug = _trim(raw.get("slug"))
        namespace = _trim(raw.get("namespace"))
        if not SKILLHUB_SLUG_RE.match(slug) or (
            namespace != "" and not SKILLHUB_SLUG_RE.match(namespace)
        ):
            return gh.json_response({"error": "无效的 SkillHub 技能标识"}, 400)
        version, ok = skillhub_version_param(raw.get("version"))
        if not ok:
            return gh.json_response({"error": "无效的版本号"}, 400)
        project_id = _trim(raw.get("projectId"))
        if project_id == "":
            return gh.json_response({"error": "请先选择项目"}, 400)
        store = self.store
        projects = getattr(store, "projects", None) if store is not None else None
        project = await gh.await_maybe(projects.project(project_id)) if projects is not None else None
        if project is None:
            return gh.json_response({"error": "项目不存在"}, 404)
        denied = await self._require_project_writer(request, server, project_id)
        if denied is not None:
            return denied
        ident = _trim(_first_non_empty(raw.get("id"), slug))
        if not SKILLHUB_SKILL_ID_RE.match(ident):
            return gh.json_response(
                {
                    "error": (
                        "技能标识只能包含字母、数字、点、下划线和连字符，且以字母或数字开头（最长 64 位）"
                    )
                },
                400,
            )
        conflict = await self._install_conflict(project_id, namespace, slug, ident)
        if conflict is not None:
            return gh.respond(conflict)
        try:
            detail = await self.client.detail(
                slug, namespace, await self.user_key(request, server)
            )
        except Exception as err:
            return skillhub_fail(request, err)
        d = _dict(detail)
        d_ns = _dict(d.get("namespace"))
        d_owner = _dict(d.get("owner"))
        namespace = _trim(
            _first_non_empty(namespace, _str_from(d_ns, "handle"), _str_from(d_owner, "handle"))
        )
        latest = d.get("latestVersion")
        if version == "" and isinstance(latest, dict):
            version = _trim(latest.get("version"))
        if version == "":
            return gh.json_response({"error": "SkillHub 未返回可安装的版本"}, 502)
        files, err = await self.skillhub_package(request, server, slug, namespace, version)
        if err is not None:
            return skillhub_fail(request, err)
        skill_raw = _dict(d.get("skill"))
        name = _trim(raw.get("name"))
        if name == "":
            name = _trim(_first_non_empty(_str_from(skill_raw, "displayName"), slug))
        if len(name) > 100:
            name = name[:100]
        now = datetime.now(UTC)
        from hhcortex.domain.models import SkillDefinition, SkillSource

        description = truncate_skillhub_text(
            _first_non_empty(_str_from(skill_raw, "summary_zh"), _str_from(skill_raw, "summary"))
        )
        skill = SkillDefinition(
            id=ident,
            name=name,
            project_id=project_id,
            description=description,
            source=SkillSource(
                provider=SKILL_SOURCE_SKILLHUB,
                namespace=namespace,
                slug=slug,
                version=version,
                homepage=skillhub_homepage(namespace, slug),
                installed_at=now,
                updated_at=now,
            ),
        )
        async with self._write_lock:
            denied = await self._require_project_writer(request, server, project_id)
            if denied is not None:
                return denied
            conflict = await self._install_conflict(project_id, namespace, slug, ident)
            if conflict is not None:
                return gh.respond(conflict)
            catalog = getattr(store, "catalog", None) if store is not None else None
            try:
                if catalog is not None:
                    await gh.await_maybe(catalog.put_skill_snapshot(skill, files or [], create=True))
            except Exception as exc:
                try:
                    from hhcortex.repo.catalog_files import SkillExistsError

                    if isinstance(exc, SkillExistsError):
                        return gh.json_response(
                            {"error": f"技能标识「{ident}」已被占用，请换一个"}, 409
                        )
                except Exception:
                    pass
                return gh.respond(exc)
            saved = await gh.await_maybe(catalog.skill(ident)) if catalog is not None else None
        return gh.json_response(saved, 201)

    async def update(self, request: Request, server: Any) -> Response:
        try:
            raw = await gh.decode(request)
        except gh.HTTPError as err:
            return gh.respond(err)
        if not isinstance(raw, dict):
            return gh.json_response({"error": "invalid request body"}, 400)
        version, ok = skillhub_version_param(raw.get("version"))
        if not ok:
            return gh.json_response({"error": "无效的版本号"}, 400)
        skill_id = _trim(raw.get("skillId"))
        store = self.store
        catalog = getattr(store, "catalog", None) if store is not None else None
        skill = await gh.await_maybe(catalog.skill(skill_id)) if catalog is not None else None
        if skill is None:
            return gh.json_response({"error": "skill not found"}, 404)
        project_id = _trim(getattr(skill, "project_id", ""))
        denied = await self._require_asset_writer(request, server, project_id, project_id == "")
        if denied is not None:
            return denied
        source = getattr(skill, "source", None)
        if source is None or str(getattr(source, "provider", "") or "") != SKILLHUB_PROVIDER:
            return gh.json_response(
                {"error": "该技能不是从 SkillHub 安装的，无法更新"}, 400
            )
        src = copy.deepcopy(source)
        src_slug = str(getattr(src, "slug", "") or "")
        src_ns = str(getattr(src, "namespace", "") or "")
        if version == "":
            try:
                detail = await self.client.detail(
                    src_slug, src_ns, await self.user_key(request, server)
                )
            except Exception as err:
                return skillhub_fail(request, err)
            latest = _dict(detail).get("latestVersion")
            if isinstance(latest, dict):
                version = _trim(latest.get("version"))
            if version == "":
                return gh.json_response({"error": "SkillHub 未返回可安装的版本"}, 502)
        files, err = await self.skillhub_package(request, server, src_slug, src_ns, version)
        if err is not None:
            return skillhub_fail(request, err)
        need_conflict = {"error": "技能已被删除或修改，请刷新后重试"}
        async with self._write_lock:
            current = await gh.await_maybe(catalog.skill(skill_id)) if catalog is not None else None
            if (
                current is None
                or getattr(current, "source", None) is None
                or getattr(current, "source", None) != src
            ):
                return gh.json_response(need_conflict, 409)
            current_project = _trim(getattr(current, "project_id", ""))
            denied = await self._require_asset_writer(request, server, current_project, current_project == "")
            if denied is not None:
                return denied
            next_source = copy.deepcopy(current.source)
            next_source.version = version
            next_source.updated_at = datetime.now(UTC)
            if not str(getattr(next_source, "homepage", "") or ""):
                next_source.homepage = skillhub_homepage(
                    str(getattr(next_source, "namespace", "") or ""),
                    str(getattr(next_source, "slug", "") or ""),
                )
            current.source = next_source
            try:
                if catalog is not None:
                    await gh.await_maybe(catalog.put_skill_snapshot(current, files or [], create=False))
            except Exception as exc:
                try:
                    from hhcortex.repo.catalog_files import SkillChangedError

                    if isinstance(exc, SkillChangedError):
                        return gh.json_response(need_conflict, 409)
                except Exception:
                    pass
                return gh.respond(exc)
            saved = await gh.await_maybe(catalog.skill(skill_id)) if catalog is not None else None
        return gh.json_response(saved)


def truncate_skillhub_text(text: str) -> str:
    value = (text or "").strip()
    if len(value) > SKILLHUB_MAX_DESCRIPTION:
        return value[:SKILLHUB_MAX_DESCRIPTION] + "…"
    return value


def ensure_handler(server: Any) -> SkillhubHandlers:
    handlers = getattr(server, "handlers", None)
    if not isinstance(handlers, dict):
        handlers = {}
        try:
            server.handlers = handlers
        except Exception:
            pass
    existing = handlers.get("skillhub")
    if isinstance(existing, SkillhubHandlers):
        return existing
    attr = getattr(server, "skillhub", None)
    if isinstance(attr, SkillhubHandlers):
        handlers["skillhub"] = attr
        return attr
    handler = SkillhubHandlers(server)
    handlers["skillhub"] = handler
    try:
        server.skillhub = handler
    except Exception:
        pass
    return handler


def register_routes(server: Any) -> SkillhubHandlers:
    handler = ensure_handler(server)
    server.get("/api/skillhub/skills", handler.list)
    server.get("/api/skillhub/categories", handler.categories)
    server.get("/api/skillhub/skills/:slug", handler.detail)
    server.get("/api/skillhub/skills/:slug/versions", handler.versions)
    server.get("/api/skillhub/skills/:slug/files", handler.files)
    server.get("/api/skillhub/skills/:slug/file", handler.file)
    server.get("/api/skillhub/skills/:slug/evaluation", handler.evaluation)
    server.post("/api/skillhub/install", handler.install)
    server.post("/api/skillhub/update", handler.update)
    return handler


__all__ = [
    "SKILLHUB_DEFAULT_PAGE_SIZE",
    "SKILLHUB_FILE_PREVIEW_LIMIT",
    "SKILLHUB_MAX_PAGE_SIZE",
    "SkillhubHandlers",
    "ensure_handler",
    "register_routes",
    "skillhub_fail",
    "skillhub_homepage",
    "skillhub_labels",
    "skillhub_security_reports",
    "skillhub_target",
    "skillhub_version_out",
    "skillhub_version_param",
    "truncate_skillhub_text",
]