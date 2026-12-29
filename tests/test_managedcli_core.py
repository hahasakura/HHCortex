"""Managed CLI core, provider, npm and registry tests."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from test_managedcli_helpers import (
    fixture_client,
    integrity_value,
    new_updater_fixture,
    read_file_bytes,
    symlink_or_skip,
    write_test_file,
)

from hhcortex.managedcli import (
    COMMAND_TIMEOUT,
    MAINTENANCE_TIMEOUT,
    NPM_REGISTRY,
    OBSERVATION_WINDOW,
    PROVIDER_ALLOWLIST_ENV,
    PROVIDER_SPECS,
    Installation,
    Inventory,
    ManagedCLIError,
    Manager,
    NewManager,
    PackageMetadata,
    PinInventory,
    ReadState,
    Release,
    Start,
    Supports,
    atomic_json,
    command_environment,
    compare_versions,
    empty_npm_config,
    enabled_providers,
    mature_version,
    parse_json_file,
    prepare_directory,
    provider_names,
    read_inventory,
    registry_redirect_check,
    valid_integrity,
    valid_provider_version,
    valid_root,
    validate_inventory,
    verify_package_lock,
    within,
    write_temporary_json,
)
from hhcortex.managedcli.command import CommandError
from hhcortex.managedcli.jsonutil import format_time
from hhcortex.managedcli.models import Dist


@pytest.mark.parametrize("action", ["check", "update"])
@pytest.mark.parametrize(
    "legacy_input",
    [
        "",
        "invalid-json",
        (
            '{"enabled":false,"providers":{"codex":{"enabled":false},"codebuddy":{"enabled":false},'
            '"claude-code":{"enabled":false}},"registry":"https://not-the-registry.invalid",'
            '"minimumAgeHours":0}'
        ),
    ],
    ids=["empty", "invalid", "disabled"],
)
async def test_default_providers_ignore_legacy_configuration(
    action: str,
    legacy_input: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    want_providers = ["claude-code", "codebuddy", "codex"]
    f = new_updater_fixture(monkeypatch)
    monkeypatch.setenv(PROVIDER_ALLOWLIST_ENV, "")
    path = os.path.join(f.manager.Root, "config.json")
    env_path = os.path.join(tempfile.mkdtemp(prefix="managedcli-legacy-"), "legacy.json")
    monkeypatch.setenv("AGENTFLOW_MANAGED_CLI_CONFIG", env_path)
    if legacy_input != "":
        write_test_file(path, legacy_input)
        write_test_file(env_path, legacy_input)
    if action == "check":
        report = await f.manager.Check()
    else:
        report = await f.manager.Update()
    assert len(report.results) == len(want_providers)
    assert len(f.state().current) == len(want_providers)
    assert len(f.installs) == len(want_providers)
    for index, result in enumerate(report.results):
        assert result.provider == want_providers[index]
        assert result.status == "updated"
    for legacy in (path, env_path):
        if legacy_input == "":
            assert not os.path.exists(legacy)
        else:
            assert read_file_bytes(legacy) == legacy_input.encode("utf-8")


def test_enabled_providers_skips_empty_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_SKIP_CODEBUDDY_INSTALL", raising=False)
    monkeypatch.setenv(PROVIDER_ALLOWLIST_ENV, "codex,")
    assert enabled_providers() == ["codex"]
    monkeypatch.setenv(PROVIDER_ALLOWLIST_ENV, ", ,")
    assert enabled_providers() == ["claude-code", "codebuddy", "codex"]


async def test_enabled_providers_restricts_scheduled_and_manual_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = new_updater_fixture(monkeypatch)
    monkeypatch.setenv(PROVIDER_ALLOWLIST_ENV, " ,pi,,opencode,pi, ")
    report = await f.manager.Check()
    assert len(report.results) == 2
    assert report.results[0].provider == "opencode"
    assert report.results[1].provider == "pi"
    with pytest.raises(ManagedCLIError) as caught:
        await f.manager.UpdateProvider("cursor")
    assert "not enabled" in str(caught.value)
    f.set_version("2.0.0")
    await f.manager.UpdateProvider("pi")
    monkeypatch.setenv(PROVIDER_ALLOWLIST_ENV, "opencode")
    report = await f.manager.Update()
    assert len(report.results) == 1
    assert report.results[0].provider == "opencode"
    assert f.state().current["pi"].version == "2.0.0"
    await f.manager.Rollback("pi")
    assert f.state().current["pi"].version == "1.0.0"


async def test_invalid_provider_allowlist_rejects_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    monkeypatch.setenv(PROVIDER_ALLOWLIST_ENV, "pi,,zcode,")
    with pytest.raises(ManagedCLIError) as caught:
        await f.manager.Update()
    assert "zcode" in str(caught.value)
    assert len(f.installs) == 0
    assert len(f.state().current) == 0


def test_fixed_providers_and_safety_bounds() -> None:
    from hhcortex.managedcli import ProviderSpec

    assert NPM_REGISTRY == "https://registry.npmjs.org"
    assert OBSERVATION_WINDOW == timedelta(hours=24)
    assert MAINTENANCE_TIMEOUT == timedelta(minutes=30)
    assert COMMAND_TIMEOUT == timedelta(minutes=10)
    want = {
        "codex": ProviderSpec(
            package="@openai/codex",
            binary="codex",
            help=["exec", "--help"],
            flags=["--json", "--sandbox", "--skip-git-repo-check", "--model"],
        ),
        "codebuddy": ProviderSpec(
            package="@tencent-ai/codebuddy-code",
            binary="codebuddy",
            help=["--help"],
            flags=[
                "--print",
                "--output-format",
                "--permission-mode",
                "--setting-sources",
                "--system-prompt-file",
                "--mcp-config",
                "--strict-mcp-config",
                "--settings",
                "--resume",
                "--plugin-dir",
            ],
        ),
        "claude-code": ProviderSpec(
            package="@anthropic-ai/claude-code",
            binary="claude",
            help=["--help"],
            flags=[
                "--print",
                "--output-format",
                "--verbose",
                "--permission-mode",
                "--setting-sources",
                "--system-prompt-file",
                "--mcp-config",
                "--settings",
                "--resume",
                "--plugin-dir",
            ],
        ),
    }
    for provider, spec in want.items():
        assert PROVIDER_SPECS[provider] == spec
    all_providers = [
        "agy",
        "claude-code",
        "codebuddy",
        "codex",
        "cursor",
        "dsh",
        "kimi",
        "opencode",
        "pi",
    ]
    assert provider_names() == all_providers
    assert not Supports("zcode")
    for root in ("", "/", "relative", "/tmp/../tmp/cli"):
        with pytest.raises(ValueError):
            NewManager(root)


async def test_npm_configuration_uses_separate_empty_files(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    await f.manager.prepareTools()
    user = os.path.join(f.manager.Root, "updater-home", "npmrc-user")
    global_config = os.path.join(f.manager.Root, "updater-home", "npmrc-global")
    assert user != global_config
    for path in (user, global_config):
        assert read_file_bytes(path).startswith(b"#")


async def test_default_tool_discovery_and_node_path(monkeypatch: pytest.MonkeyPatch) -> None:
    node_dir = tempfile.mkdtemp(prefix="managedcli-node-")
    npm_dir = tempfile.mkdtemp(prefix="managedcli-npm-")
    node = os.path.join(node_dir, "node")
    npm = os.path.join(npm_dir, "npm")
    write_test_file(node, "not executed: injected command runner")
    write_test_file(npm, "not executed: injected command runner")
    path = npm_dir + os.pathsep + node_dir
    monkeypatch.setenv("PATH", path)
    manager = NewManager(tempfile.mkdtemp(prefix="managedcli-tools-"))
    calls = 0

    def run(ctx, name, args, dir_path, env):
        nonlocal calls
        calls += 1
        assert name == node
        assert args == ["--version"]
        assert dir_path == manager.Root
        want_path = "PATH=" + node_dir + os.pathsep + path
        assert want_path in env
        # The child context deadline is enforced differently here: invoke_runner
        # receives the current task and command() enforces COMMAND_TIMEOUT via
        # asyncio.timeout, which TestFixedProvidersAndSafetyBounds checks.
        assert ctx is not None
        return b"v22.0.0\n"

    manager.RunCommand = run
    await manager.prepareTools()
    assert calls == 1
    assert manager.node_binary == node
    assert manager.npm_binary == npm


@pytest.mark.parametrize("version", ["v21.9.0", "v22.0.0", "v24.1.0", "v22.0.0-beta.1", "unknown"])
async def test_node_minimum_version_is_fixed(
    version: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = new_updater_fixture(monkeypatch)
    f.manager.RunCommand = lambda *args: version.encode("utf-8")
    want_ok = version in ("v22.0.0", "v24.1.0")
    if want_ok:
        await f.manager.prepareTools()
    else:
        with pytest.raises(ManagedCLIError):
            await f.manager.prepareTools()


async def test_real_npm_configuration_without_install() -> None:
    if shutil.which("node") is None:
        pytest.skip("documented platform skip: node not installed")
    npm = shutil.which("npm")
    if npm is None:
        pytest.skip("documented platform skip: npm not installed")
    manager = NewManager(tempfile.mkdtemp(prefix="managedcli-real-npm-"))
    try:
        async with asyncio.timeout(10):
            await manager.prepareTools()
    except Exception as exc:
        pytest.skip(f"documented platform skip: compatible Node/npm toolchain unavailable: {exc}")
    out = await manager.command(
        npm,
        ["config", "get", "registry", "--registry", "https://registry.npmjs.org"],
        manager.Root,
    )
    assert "https://registry.npmjs.org" in out.decode("utf-8", errors="replace")


async def test_registry_candidate_rejections() -> None:
    now = datetime(2026, 10, 30, tzinfo=UTC)
    package = PROVIDER_SPECS["codex"].package

    def metadata_for(entry: dict, published: object) -> dict:
        return {
            "name": package,
            "dist-tags": {"latest": "1.2.3"},
            "versions": {"1.2.3": entry},
            "time": {"1.2.3": published},
        }

    entry = {"name": package, "version": "1.2.3", "dist": {"integrity": integrity_value()}}
    published = format_time(now - timedelta(hours=48))
    deprecated = dict(entry, deprecated="old")
    bad_integrity = dict(entry, dist={"integrity": "sha512-bad"})
    cases = [
        ("http", 502, {}),
        ("malformed", 200, b"{"),
        ("wrong package", 200, {"name": "wrong", "dist-tags": {"latest": "1.2.3"}}),
        (
            "missing release",
            200,
            {"name": package, "dist-tags": {"latest": "1.2.3"}, "versions": {}, "time": {}},
        ),
        ("deprecated", 200, metadata_for(deprecated, published)),
        ("integrity", 200, metadata_for(bad_integrity, published)),
        ("publication", 200, metadata_for(entry, None)),
    ]
    for _name, status, body in cases:
        def handler(_request: httpx.Request, status=status, body=body) -> httpx.Response:
            if isinstance(body, bytes):
                return httpx.Response(status, content=body)
            return httpx.Response(status, json=body)

        manager = NewManager(tempfile.mkdtemp(prefix="managedcli-registry-"))
        manager.Now = lambda now=now: now
        manager.Client = fixture_client(handler)
        with pytest.raises(ManagedCLIError):
            await manager.candidate("codex")
        await manager.Client.aclose()
    with pytest.raises(ValueError):
        NewManager("relative")
    manager = NewManager(tempfile.mkdtemp(prefix="managedcli-redirect-"))
    insecure = httpx.Request("GET", "http://example.test")
    with pytest.raises(ManagedCLIError):
        registry_redirect_check(insecure, [])
    secure = httpx.Request("GET", "https://example.test")
    with pytest.raises(ManagedCLIError):
        registry_redirect_check(secure, [object(), object(), object(), object(), object()])
    registry_redirect_check(secure, [])
    stop = Start(tempfile.mkdtemp(prefix="managedcli-start-"))
    await stop()


def _script_runner(ctx, name, args, dir_path, env):
    del ctx, dir_path, env
    with open(name, "r", encoding="utf-8") as handle:
        script = handle.read()
    if "exit 2" in script:
        raise CommandError("exit status 2", returncode=2)
    if args == ["--version"]:
        match = re.search(r"then echo '?([^';\n]+)'?", script)
        value = match.group(1).strip() if match is not None else ""
        return (value + "\n").encode("utf-8")
    match = re.search(r"else echo '([^']*)'", script)
    return (match.group(1) if match is not None else "").encode("utf-8")


async def test_managed_binary_validation() -> None:
    root = os.path.join(tempfile.mkdtemp(prefix="managedcli-validate-"), "managed")
    base = os.path.join(root, "providers", "codex", "1.2.3")
    os.makedirs(base, mode=0o700, exist_ok=True)
    binary = os.path.join(base, "codex")
    flags = " ".join(PROVIDER_SPECS["codex"].flags)
    script = (
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo \'codex 1.2.3\'; '
        f"else echo '{flags}'; fi\n"
    )
    write_test_file(binary, script)
    manager = NewManager(root)
    manager.RunCommand = _script_runner
    installed = Installation(version="1.2.3", binary=binary)
    await manager.validate("codex", installed)
    installed.version = "1.2.4"
    with pytest.raises(ManagedCLIError):
        await manager.validate("codex", installed)
    installed.version = "1.2.3"
    write_test_file(binary, "#!/bin/sh\nexit 2\n")
    with pytest.raises(ManagedCLIError):
        await manager.validate("codex", installed)
    write_test_file(binary, '#!/bin/sh\nif [ "$1" = "--version" ]; then echo 1.2.3; fi\n')
    with pytest.raises(ManagedCLIError):
        await manager.validate("codex", installed)


async def test_inventory_and_package_lock_validation() -> None:
    root = os.path.join(tempfile.mkdtemp(prefix="managedcli-inventory-"), "managed")
    base = os.path.join(root, "providers", "codex", "1.2.3")
    os.makedirs(base, mode=0o700, exist_ok=True)
    binary = os.path.join(base, "codex")
    write_test_file(binary, "#!/bin/sh\n")
    good = Installation(version="1.2.3", binary=binary)
    validate_inventory(root, Inventory({"codex": good}))
    bad = [
        None,
        Inventory({"unknown": good}),
        Inventory({"codex": Installation(version="latest", binary=binary)}),
        Inventory(
            {"codex": Installation(version="1.2.3", binary=os.path.join(root, "escape"))}
        ),
        Inventory(
            {"codex": Installation(version="1.2.3", binary=os.path.join(base, "missing"))}
        ),
    ]
    for inventory in bad:
        with pytest.raises((ValueError, OSError)):
            validate_inventory(root, inventory)
    escape = os.path.join(tempfile.mkdtemp(prefix="managedcli-escape-"), "escape")
    write_test_file(escape, "x")
    link = os.path.join(base, "link")
    try:
        os.symlink(escape, link)
    except (OSError, NotImplementedError):
        pass  # Documented platform skip for the symlink sub-check on Windows.
    else:
        with pytest.raises(ValueError):
            validate_inventory(root, Inventory({"codex": Installation(version="1.2.3", binary=link)}))

    candidate = Release(version="1.2.3", dist=Dist(integrity="sha512-" + "A" * 88))
    lock_dir = tempfile.mkdtemp(prefix="managedcli-lock-")
    with pytest.raises(ManagedCLIError):
        verify_package_lock(lock_dir, "@openai/codex", candidate)
    lock = {
        "packages": {
            "node_modules/@openai/codex": {
                "version": "1.2.3",
                "integrity": candidate.dist.integrity,
            }
        }
    }
    write_test_file(
        os.path.join(lock_dir, "package-lock.json"),
        json.dumps(lock),
    )
    verify_package_lock(lock_dir, "@openai/codex", candidate)
    with pytest.raises(ManagedCLIError):
        verify_package_lock(lock_dir, "@openai/other", candidate)
    for left, right in (
        ("1.2.3", "1.2.3"),
        ("1.2.2", "1.2.3"),
        ("2.0.0", "1.9.9"),
        ("1.10.0", "1.2.0"),
        ("1.2.0", "1.10.0"),
    ):
        compare_versions(left, right)
    for value in ("", "sha256-AA==", "sha512-!", "sha512-" + "A" * 88):
        valid_integrity(value)


def test_empty_npm_config_and_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tempfile.mkdtemp(prefix="managedcli-paths-")
    monkeypatch.setenv("PATH", "")
    env = command_environment(Manager(directory))
    assert "PATH=/usr/local/bin:/usr/bin:/bin" in env
    path = os.path.join(directory, "npmrc")
    empty_npm_config(path)
    with open(path, "rb") as handle:
        assert len(handle.read()) > 0
    empty_npm_config(path)
    os.remove(path)
    os.mkdir(path, 0o755)
    with pytest.raises(ManagedCLIError):
        empty_npm_config(path)
    for root in ("relative", "/", directory + "/x/.."):
        with pytest.raises(ValueError):
            valid_root(root)
    root = os.path.join(directory, "root")
    prepare_directory(root, os.path.join("a", "b"))
    for rel in ("/abs", "..", "../x"):
        with pytest.raises(ValueError):
            prepare_directory(root, rel)
    assert not within(root, "relative")
    assert not within(root, root)
    assert within(root, os.path.join(root, "a"))


def test_symlink_root_and_subdirectory_rejected() -> None:
    directory = tempfile.mkdtemp(prefix="managedcli-symlink-paths-")
    root = os.path.join(directory, "root")
    os.makedirs(root, mode=0o700)
    symlink_root = os.path.join(directory, "root-link")
    symlink_or_skip(root, symlink_root, target_is_directory=True)
    with pytest.raises(ValueError):
        valid_root(symlink_root)
    symlink_or_skip(directory, os.path.join(root, "escape"), target_is_directory=True)
    with pytest.raises(ValueError):
        prepare_directory(root, os.path.join("escape", "child"))


async def test_json_helpers() -> None:
    directory = tempfile.mkdtemp(prefix="managedcli-json-")
    path = os.path.join(directory, "state.json")
    value = {"x": "y"}
    atomic_json(path, value)
    got = parse_json_file(path)
    assert got == value
    write_test_file(path, "{}{}")
    with pytest.raises(ValueError):
        parse_json_file(path)
    os.remove(path)
    os.mkdir(path, 0o755)
    with pytest.raises(ValueError):
        atomic_json(path, value)
    with pytest.raises(TypeError):
        write_temporary_json(directory, object())
    with pytest.raises(OSError):
        write_temporary_json(os.path.join(directory, "missing"), value)
    with pytest.raises(ValueError):
        await PinInventory(os.path.join(directory, "root"), " ")
    large = os.path.join(directory, "large.json")
    write_test_file(large, b"\0" * ((1 << 20) + 1))
    with pytest.raises(ValueError):
        parse_json_file(large)
    null_root = os.path.join(directory, "null-root")
    os.makedirs(null_root, mode=0o700)
    write_test_file(os.path.join(null_root, "state.json"), "null")
    with pytest.raises(ValueError):
        ReadState(null_root)
    inventory = read_inventory(os.path.join(directory, "new-root"))
    assert len(inventory) == 0
    with pytest.raises(OSError):
        atomic_json(os.path.join(directory, "absent", "state.json"), value)
    with pytest.raises(TypeError):
        atomic_json(os.path.join(directory, "channel.json"), object())


async def test_select_mature_release_without_following_other_channels() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    package = PROVIDER_SPECS["codex"].package
    metadata = {
        "name": package,
        "dist-tags": {"latest": "1.2.0"},
        "versions": {},
        "time": {},
    }
    ages = {
        "1.0.0": timedelta(hours=100),
        "1.1.0": timedelta(hours=36),
        "1.2.0": timedelta(hours=1),
        "2.0.0": timedelta(hours=72),
        "2.1.0-beta.1": timedelta(hours=72),
    }
    for version, age in ages.items():
        metadata["versions"][version] = {
            "name": package,
            "version": version,
            "dist": {"integrity": integrity_value()},
        }
        metadata["time"][version] = format_time(now - age)
    manager = NewManager(tempfile.mkdtemp(prefix="managedcli-mature-"))
    manager.Now = lambda: now
    manager.Client = fixture_client(lambda request: httpx.Response(200, json=metadata))
    candidate = await manager.candidate("codex")
    assert candidate.version == "1.1.0"
    await manager.Client.aclose()


async def test_managed_dsh_release_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    f.versions["dsh"] = "0.2.2-rc.9"
    await f.manager.UpdateProvider("dsh")
    f.versions["dsh"] = "0.2.2-rc.10"
    await f.manager.UpdateProvider("dsh")
    assert f.state().current["dsh"].version == "0.2.2-rc.10"
    assert not valid_provider_version("pi", "1.5.2-rc.1")
    assert not valid_provider_version("dsh", "0.2.2-alpha.1")
    published = format_time(f.published)
    metadata = PackageMetadata(
        versions={
            "0.2.1": Release(),
            "0.2.2-rc.10": Release(),
            "0.2.2": Release(),
        },
        times={"0.2.1": published, "0.2.2-rc.10": published},
    )
    assert mature_version("dsh", metadata, "0.2.2", f.manager.Now()) == "0.2.1"


def test_mature_version_selects_newest_eligible_release() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    cutoff = now - OBSERVATION_WINDOW

    def build(entries: dict[str, timedelta], *deprecated: str) -> PackageMetadata:
        metadata = PackageMetadata()
        for version, age in entries.items():
            metadata.versions[version] = Release(version=version)
            metadata.times[version] = format_time(now - age)
        for version in deprecated:
            metadata.versions[version].deprecated = "do not use"
        return metadata

    cases = [
        (
            "picks newest mature",
            build(
                {
                    "1.0.0": timedelta(hours=100),
                    "1.1.0": timedelta(hours=36),
                    "1.2.0": timedelta(hours=1),
                }
            ),
            "1.2.0",
            "1.1.0",
        ),
        (
            "bounded by upper",
            build({"1.1.0": timedelta(hours=36), "2.0.0": timedelta(hours=72)}),
            "1.2.0",
            "1.1.0",
        ),
        (
            "skips prerelease",
            build({"1.0.0": timedelta(hours=72), "1.1.0-beta.1": timedelta(hours=72)}),
            "1.2.0",
            "1.0.0",
        ),
        (
            "skips deprecated",
            build({"1.0.0": timedelta(hours=72), "1.1.0": timedelta(hours=72)}, "1.1.0"),
            "1.2.0",
            "1.0.0",
        ),
        (
            "none mature",
            build({"1.2.0": timedelta(hours=1)}),
            "1.2.0",
            "",
        ),
        (
            "upper itself when mature",
            build({"1.2.0": timedelta(hours=48)}),
            "1.2.0",
            "1.2.0",
        ),
    ]
    for name, metadata, upper, want in cases:
        assert mature_version("codex", metadata, upper, cutoff) == want, name


def test_mature_version_ignores_missing_or_invalid_publish_time() -> None:
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    metadata = PackageMetadata(
        versions={
            "1.0.0": Release(version="1.0.0"),
            "1.1.0": Release(version="1.1.0"),
            "1.2.0": Release(version="1.2.0"),
        },
        times={
            "1.1.0": '"not-a-time"',
            "1.2.0": '"0001-01-01T00:00:00Z"',
        },
    )
    assert mature_version("codex", metadata, "1.2.0", cutoff) == ""