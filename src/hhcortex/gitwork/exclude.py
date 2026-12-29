"""Workspace path classification and untracked source staging."""

from __future__ import annotations

from ._exclude_data import (
    DEPENDENCY_DIR_NAMES,
    DEPENDENCY_OR_BINARY_EXTENSIONS,
    EXCLUDE_PATHSPECS,
    PATCH_EXCLUDE_BASENAMES,
    TEST_ARTIFACT_BASENAMES,
    TEST_ARTIFACT_DIR_NAMES,
    TEST_ARTIFACT_EXTENSIONS,
)
from .util import base_name, file_ext, filepath_to_slash

PatchExcludeBasenames = dict.fromkeys(PATCH_EXCLUDE_BASENAMES, True)
ExcludePathspecs = list(EXCLUDE_PATHSPECS)
dependencyDirNames = dict.fromkeys(DEPENDENCY_DIR_NAMES, True)
dependencyOrBinaryExtensions = dict.fromkeys(DEPENDENCY_OR_BINARY_EXTENSIONS, True)
testArtifactBasenames = dict.fromkeys(TEST_ARTIFACT_BASENAMES, True)
testArtifactDirNames = dict.fromkeys(TEST_ARTIFACT_DIR_NAMES, True)
testArtifactExtensions = dict.fromkeys(TEST_ARTIFACT_EXTENSIONS, True)

_SOURCE_EXTENSIONS = frozenset(
    {
        ".go",
        ".php",
        ".py",
        ".js",
        ".ts",
        ".jsx",
        ".tsx",
        ".java",
        ".rs",
        ".c",
        ".cc",
        ".cpp",
        ".cxx",
        ".h",
        ".hpp",
        ".cs",
        ".rb",
        ".swift",
        ".kt",
        ".dart",
    }
)


def is_dependency_path(rel: str) -> bool:
    path = filepath_to_slash(unquote_ls_files_path(rel))
    path = path.removeprefix("./")
    ext = file_ext(path).lower()
    if ext in dependencyOrBinaryExtensions:
        return True
    for part in path.split("/"):
        if (
            dependencyDirNames.get(part)
            or part.startswith("cmake-build-")
            or part.endswith((".egg-info", ".framework", ".xcframework", ".dSYM"))
        ):
            return True
    return "/pkg/mod/" in path or path.startswith("pkg/mod/")


IsDependencyPath = is_dependency_path


def is_sop_deliverable_or_control_file(rel: str) -> bool:
    path = filepath_to_slash(unquote_ls_files_path(rel))
    if path == ".agentflow" or path.startswith(".agentflow/"):
        return True
    if path == ".codebuddy" or path.startswith(".codebuddy/"):
        return True
    return bool(PatchExcludeBasenames.get(base_name(path)))


IsSOPDeliverableOrControlFile = is_sop_deliverable_or_control_file


def is_test_artifact_or_cache_path(rel: str) -> bool:
    path = filepath_to_slash(unquote_ls_files_path(rel))
    path = path.removeprefix("./")
    base = path.rsplit("/", 1)[-1]
    lower_base = base.lower()
    ext = file_ext(path).lower()
    if lower_base in ("phpunit.xml", "phpunit.xml.dist"):
        return False
    if ext in _SOURCE_EXTENSIONS:
        return False
    if testArtifactBasenames.get(base) or testArtifactBasenames.get(lower_base):
        return True
    if testArtifactExtensions.get(ext):
        return True
    if lower_base.endswith((".phpunit.result.cache", ".phpunit.cache")):
        return True
    if lower_base.startswith(".coverage."):
        return True
    if lower_base.endswith(".xml") and (
        "junit" in lower_base
        or "clover" in lower_base
        or lower_base.startswith("coverage")
        or lower_base.endswith(("_coverage.xml", "-coverage.xml"))
    ):
        return True
    parts = path.split("/")
    for index, part in enumerate(parts):
        if testArtifactDirNames.get(part):
            return True
        if part == "_output" and index > 0 and parts[index - 1] == "tests":
            return True
    return False


IsTestArtifactOrCachePath = is_test_artifact_or_cache_path


def is_credential_file(rel: str) -> bool:
    base = base_name(filepath_to_slash(rel))
    if base in (".env", ".npmrc", ".pypirc", ".netrc", ".git-credentials", ".dockercfg"):
        return True
    return (
        base.startswith(".env.")
        and not base.endswith(".example")
        and not base.endswith(".sample")
        and not base.endswith(".template")
    )


IsCredentialFile = is_credential_file


def excluded(rel: str) -> bool:
    return (
        is_sop_deliverable_or_control_file(rel)
        or is_dependency_path(rel)
        or is_test_artifact_or_cache_path(rel)
        or is_credential_file(rel)
    )


Excluded = excluded

_SIMPLE_ESCAPES = {
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
    "\\": b"\\",
    '"': b'"',
}


def _unquote_double(value: str) -> str | None:
    out = bytearray()
    index = 1
    end = len(value) - 1
    while index < end:
        ch = value[index]
        if ch != "\\":
            out.extend(ch.encode("utf-8"))
            index += 1
            continue
        index += 1
        if index >= end:
            return None
        esc = value[index]
        if esc in _SIMPLE_ESCAPES:
            out.extend(_SIMPLE_ESCAPES[esc])
            index += 1
        elif esc == "x":
            digits = value[index + 1 : index + 3]
            if len(digits) != 2 or any(c not in "0123456789abcdefABCDEF" for c in digits):
                return None
            out.append(int(digits, 16))
            index += 3
        elif esc == "u":
            digits = value[index + 1 : index + 5]
            if len(digits) != 4 or any(c not in "0123456789abcdefABCDEF" for c in digits):
                return None
            out.extend(chr(int(digits, 16)).encode("utf-8"))
            index += 5
        elif esc == "U":
            digits = value[index + 1 : index + 9]
            if len(digits) != 8 or any(c not in "0123456789abcdefABCDEF" for c in digits):
                return None
            codepoint = int(digits, 16)
            if codepoint > 0x10FFFF:
                return None
            out.extend(chr(codepoint).encode("utf-8"))
            index += 9
        elif esc in "01234567":
            digits = value[index : index + 3]
            if len(digits) != 3 or any(c not in "01234567" for c in digits):
                return None
            out.append(int(digits, 8))
            index += 3
        else:
            return None
    return out.decode("utf-8", errors="surrogateescape")


def unquote_ls_files_path(rel: str) -> str:
    value = (rel or "").strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        unquoted = _unquote_double(value)
        if unquoted is not None:
            return unquoted
    return value


UnquoteLsFilesPath = unquote_ls_files_path


async def stage_untracked(workspace: str) -> None:
    from .workspace_inspection import open_workspace_inspection

    inspection = await open_workspace_inspection(None, workspace)
    await inspection.stage_untracked()


StageUntracked = stage_untracked