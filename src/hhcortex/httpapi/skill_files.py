"""Skill and MCP file upload helpers."""

from __future__ import annotations

import io
import stat
import zipfile
from typing import Any

from starlette.responses import Response

from . import gin_helpers as gh

SKILL_UPLOAD_BODY_LIMIT = (64 << 20) + (1 << 20)


def _limits() -> tuple[int, int, int, int, int, int]:
    try:
        from hhcortex.domain import assets

        return (
            int(assets.SkillFileMaxBytes),
            int(assets.SkillMaxFileCount),
            int(assets.SkillTotalMaxBytes),
            int(assets.MCPFileMaxBytes),
            int(assets.MCPMaxFileCount),
            int(assets.MCPTotalMaxBytes),
        )
    except Exception:
        return (1 << 20, 500, 64 << 20, 1 << 20, 500, 64 << 20)


def _validate_relative(name: str) -> None:
    from hhcortex.domain.assets import validate_relative_file_path

    validate_relative_file_path(name)


def top(name: str) -> str:
    index = name.find("/")
    if index > 0:
        return name[:index]
    return ""


def shared_top_dir(names: list[str]) -> tuple[str, bool]:
    if not names:
        return "", False
    first = top(names[0])
    if first == "":
        return "", False
    for name in names[1:]:
        if top(name) != first:
            return "", False
    return first, True


def clean_upload_path(name: str) -> str:
    clean = (name or "").strip().replace("\\", "/")
    clean = clean.removeprefix("./")
    try:
        _validate_relative(clean)
    except Exception:
        raise ValueError(f"无效文件路径 {_go_quote(name)}") from None
    return clean


def _go_path_clean(name: str) -> str:
    if name == "":
        return "."
    rooted = name.startswith("/")
    parts: list[str] = []
    for part in name.split("/"):
        if part == "" or part == ".":
            continue
        if part == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            elif not rooted:
                parts.append("..")
            continue
        parts.append(part)
    cleaned = "/".join(parts)
    if rooted:
        return "/" + cleaned
    return cleaned or "."


def _go_quote(value: str) -> str:
    try:
        from hhcortex.gofmt import go_quote as _quote

        return _quote(value)
    except Exception:
        return gh.go_quote(value)


def strip_upload_top_dir(paths: list[str]) -> list[str]:
    _first, nested = shared_top_dir(paths)
    if not nested:
        return list(paths)
    out: list[str] = []
    for name in paths:
        short = "/".join(name.split("/")[1:])
        out.append(clean_upload_path(short))
    return out


async def read_bounded_part(upload: Any, max_file_bytes: int) -> bytes:
    filename = getattr(upload, "filename", "") or ""
    try:
        content = await upload.read(max_file_bytes + 1)
    except Exception:
        raise ValueError(f"无法读取上传文件 {filename}") from None
    if content is None:
        content = b""
    if len(content) > max_file_bytes:
        raise ValueError(f"文件 {filename} 超过 {max_file_bytes >> 20}MB 限制")
    return bytes(content)


def _zip_regular(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0xFFFF
    if mode == 0:
        return True
    return stat.S_ISREG(mode)


def skill_zip_entries(
    archive: zipfile.ZipFile, label: str
) -> tuple[list[str], dict[str, zipfile.ZipInfo], dict[str, bytes]]:
    names: list[str] = []
    files: dict[str, zipfile.ZipInfo] = {}
    for info in archive.infolist():
        if info.is_dir() or info.filename.endswith("/"):
            continue
        if not _zip_regular(info):
            raise ValueError(f"zip 内含非常规文件条目 {info.filename}")
        name = info.filename.replace("\\", "/")
        name = _go_path_clean(name)
        while name.startswith("./"):
            name = name[2:]
        if top(name) == "__MACOSX" or name.rsplit("/", 1)[-1] == ".DS_Store":
            continue
        try:
            _validate_relative(name)
        except Exception:
            raise ValueError(f"zip 内含无效路径 {_go_quote(info.filename)}") from None
        names.append(name)
        files[name] = info
    if not names:
        raise ValueError(f"zip {label} 中没有可用的文件")
    _first, nested = shared_top_dir(names)
    if nested:
        for name in names:
            short = "/".join(name.split("/")[1:])
            try:
                _validate_relative(short)
            except Exception:
                raise ValueError(f"zip 内含无效路径 {_go_quote(name)}") from None
    return names, files, {}


def read_skill_zip_bytes(
    raw: bytes, label: str, seen: dict[str, bool] | None, max_file_bytes: int
) -> list[Any]:
    from hhcortex.repo.catalog_files import SkillFileInput

    if seen is None:
        seen = {}

    _skill_max, _skill_count, skill_total, _mcp_max, _mcp_count, _mcp_total = _limits()
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except Exception:
        raise ValueError(f"{label} 不是有效的 zip 文件") from None
    try:
        names, files, _unused = skill_zip_entries(archive, label)
        _first, nested = shared_top_dir(names)
        if nested:
            rewritten: list[str] = []
            new_files: dict[str, zipfile.ZipInfo] = {}
            for name in names:
                short = "/".join(name.split("/")[1:])
                new_files[short] = files[name]
                rewritten.append(short)
            names = rewritten
            files = new_files
        out: list[Any] = []
        total = 0
        for name in names:
            if seen.get(name):
                raise ValueError(f"上传中存在重复路径 {name}")
            info = files[name]
            try:
                with archive.open(info) as stream:
                    content = stream.read(max_file_bytes + 1)
            except Exception:
                raise ValueError(f"无法解压 {name}") from None
            if len(content) > max_file_bytes:
                raise ValueError(f"zip 内文件 {name} 超过 {max_file_bytes >> 20}MB 限制")
            total += len(content)
            if total > skill_total:
                raise ValueError("解压后总量超过 64MB 限制")
            seen[name] = True
            mode = (info.external_attr >> 16) & 0o777
            out.append(SkillFileInput(path=name, content=content, mode=int(mode)))
        return out
    finally:
        archive.close()


async def read_skill_zip(upload: Any, seen: dict[str, bool], max_file_bytes: int) -> list[Any]:
    label = getattr(upload, "filename", "") or ""
    try:
        raw = await upload.read(SKILL_UPLOAD_BODY_LIMIT)
    except Exception:
        raise ValueError(f"无法读取 zip {label}") from None
    if not raw:
        raise ValueError(f"无法读取 zip {label}")
    return read_skill_zip_bytes(bytes(raw), label, seen, max_file_bytes)


def path_escape_rfc5987(name: str) -> str:
    out: list[str] = []
    for byte in (name or "").encode("utf-8"):
        ch = chr(byte)
        if ch.isascii() and (ch.isalnum() or ch in "-._~"):
            out.append(ch)
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def attachment_disposition(file_path: str) -> str:
    base = (file_path or "").rsplit("/", 1)[-1]
    return f"attachment; filename*=UTF-8''{path_escape_rfc5987(base)}"


async def parse_multipart(request: Any, max_bytes: int = SKILL_UPLOAD_BODY_LIMIT) -> Any:
    try:
        content_length = int(request.headers.get("content-length", "0") or 0)
    except ValueError:
        content_length = 0
    if content_length > max_bytes:
        raise gh.HTTPError(400, "上传内容无效或超过 65MB 请求上限")
    try:
        return await request.form(max_files=10000, max_fields=10000)
    except Exception:
        raise gh.HTTPError(400, "上传内容无效或超过 65MB 请求上限") from None


def _form_files(form: Any) -> list[Any]:
    try:
        return list(form.getlist("files"))
    except Exception:
        return []


def _form_paths(form: Any) -> list[str]:
    try:
        return [str(value) for value in form.getlist("paths")]
    except Exception:
        return []


async def build_upload_inputs(
    form: Any,
    *,
    max_file_bytes: int,
    precheck_taken: Any = None,
    plain_conflict: bool = False,
) -> tuple[list[Any], dict[str, bool]]:
    """Shared multipart skill/MCP upload collection loop."""
    from hhcortex.repo.catalog_files import SkillFileInput

    headers = _form_files(form)
    if not headers:
        raise gh.HTTPError(400, "缺少名为 files 的上传文件")
    logical = _form_paths(form)
    if logical and len(logical) != len(headers):
        raise gh.HTTPError(400, "paths 与 files 数量不一致")
    plain: list[tuple[str, Any]] = []
    inputs: list[Any] = []
    seen: dict[str, bool] = {}
    for index, header in enumerate(headers):
        name = getattr(header, "filename", "") or ""
        if index < len(logical) and logical[index].strip() != "":
            name = logical[index]
        if name.lower().endswith(".zip"):
            items = await read_skill_zip(header, seen, max_file_bytes)
            inputs.extend(items)
            continue
        clean = clean_upload_path(name)
        plain.append((clean, header))
    names = [item[0] for item in plain]
    names = strip_upload_top_dir(names)
    for index, (old_path, header) in enumerate(plain):
        path = names[index]
        if precheck_taken is not None:
            err = precheck_taken(path)
            if err is not None:
                raise _ConflictError(str(err))
        if seen.get(path):
            raise _ConflictError(f"上传中存在重复路径 {path}")
        seen[path] = True
        try:
            content = await read_bounded_part(header, max_file_bytes)
        except ValueError as exc:
            raise gh.HTTPError(400, str(exc)) from None
        inputs.append(SkillFileInput(path=path, content=content))
    return inputs, seen


class _ConflictError(Exception):
    pass


def conflict_message(err: BaseException) -> str:
    return str(err)


def content_response(content: bytes, file_path: str) -> Response:
    return Response(
        content=bytes(content),
        status_code=200,
        headers={
            "content-type": "application/octet-stream",
            "content-disposition": attachment_disposition(file_path),
        },
    )


def parse_multipart_error() -> Response:
    return gh.json_response({"error": "上传内容无效或超过 65MB 请求上限"}, 400)


__all__ = [
    "SKILL_UPLOAD_BODY_LIMIT",
    "attachment_disposition",
    "build_upload_inputs",
    "clean_upload_path",
    "conflict_message",
    "content_response",
    "parse_multipart",
    "parse_multipart_error",
    "path_escape_rfc5987",
    "read_bounded_part",
    "read_skill_zip",
    "read_skill_zip_bytes",
    "shared_top_dir",
    "skill_zip_entries",
    "strip_upload_top_dir",
    "top",
]