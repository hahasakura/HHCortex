"""Catalog asset and MCP definition validation tests."""

from __future__ import annotations

import pytest

from hhcortex.domain import assets, constants, mcp_masking
from hhcortex.domain.models import (
    MCPFileRef,
    MCPServerDefinition,
    SandboxDockerfile,
    SandboxProfile,
)
from hhcortex.domain.user import DomainError


def test_validate_sandbox_assets_table():
    def docker(d: SandboxDockerfile | None) -> SandboxProfile:
        return SandboxProfile(id="box", driver=constants.SandboxDriverDocker, dockerfile=d)

    cases = [
        ("docker", docker(SandboxDockerfile(content="FROM debian", files={"etc/a.conf": "x"})), True),
        ("docker without dockerfile", docker(None), False),
        ("docker blank dockerfile", docker(SandboxDockerfile(content=" ")), False),
        ("docker context escape", docker(SandboxDockerfile(content="FROM debian", files={"../escape": "x"})), False),
        (
            "native",
            SandboxProfile(driver=constants.SandboxDriverNative, environment={"PHP_VERSION": "8.3.0"}),
            True,
        ),
        (
            "native with dockerfile",
            SandboxProfile(driver=constants.SandboxDriverNative, dockerfile=SandboxDockerfile(content="FROM x")),
            False,
        ),
        (
            "native bad variable",
            SandboxProfile(driver=constants.SandboxDriverNative, environment={"BAD=NAME": "1"}),
            False,
        ),
        ("native with limits", SandboxProfile(driver=constants.SandboxDriverNative, cpu_millicores=1000), False),
        (
            "docker with limits",
            SandboxProfile(
                driver=constants.SandboxDriverDocker,
                dockerfile=SandboxDockerfile(content="FROM debian"),
                cpu_millicores=1250,
                memory_mib=768,
                storage_mib=16384,
            ),
            True,
        ),
        (
            "docker CPU too low",
            SandboxProfile(
                driver=constants.SandboxDriverDocker,
                dockerfile=SandboxDockerfile(content="FROM debian"),
                cpu_millicores=9,
            ),
            False,
        ),
        (
            "docker memory overflow",
            SandboxProfile(
                driver=constants.SandboxDriverDocker,
                dockerfile=SandboxDockerfile(content="FROM debian"),
                memory_mib=constants.DockerSandboxMaxMemoryMiB + 1,
            ),
            False,
        ),
        (
            "docker storage negative",
            SandboxProfile(
                driver=constants.SandboxDriverDocker,
                dockerfile=SandboxDockerfile(content="FROM debian"),
                storage_mib=-1,
            ),
            False,
        ),
        (
            "docker storage overflow",
            SandboxProfile(
                driver=constants.SandboxDriverDocker,
                dockerfile=SandboxDockerfile(content="FROM debian"),
                storage_mib=constants.DockerSandboxMaxStorageMiB + 1,
            ),
            False,
        ),
        ("local", SandboxProfile(driver=constants.SandboxDriverLocal), False),
        ("unknown driver", SandboxProfile(driver="vm"), False),
    ]
    for name, profile, valid in cases:
        if valid:
            assets.validate_sandbox_assets(profile)
        else:
            with pytest.raises(DomainError):
                assets.validate_sandbox_assets(profile)


def test_sandbox_asset_error_messages():
    with pytest.raises(DomainError, match="local 沙箱已移除，请改用 native 沙箱"):
        assets.validate_sandbox_assets(SandboxProfile(driver="local"))
    with pytest.raises(DomainError, match="不支持的沙箱类型"):
        assets.validate_sandbox_assets(SandboxProfile(driver="vm"))
    with pytest.raises(DomainError, match="只有 Docker 沙箱可以配置 CPU、内存和存储上限"):
        assets.validate_sandbox_assets(
            SandboxProfile(driver="native", environment={}, storage_mib=1)
        )
    with pytest.raises(DomainError, match="构建上下文："):
        assets.validate_sandbox_assets(
            SandboxProfile(
                driver="docker",
                dockerfile=SandboxDockerfile(content="FROM debian", files={"../escape": "x"}),
            )
        )
    with pytest.raises(DomainError, match="依赖下载缓存需要联网、非特权且根文件系统可写的 Docker 沙箱"):
        assets.validate_sandbox_assets(
            SandboxProfile(
                driver="docker",
                dockerfile=SandboxDockerfile(content="FROM debian"),
                dependency_cache=True,
                network_disabled=True,
            )
        )
    with pytest.raises(DomainError, match="系统轻量隔离（native）仅支持 macOS 与 Linux，当前执行机器为 windows"):
        assets.resolve_sandbox_driver("native", "windows")
    assert assets.resolve_sandbox_driver("native", "darwin") == constants.SandboxDriverSeatbelt
    assert assets.resolve_sandbox_driver("native", "linux") == constants.SandboxDriverBwrap
    assert assets.resolve_sandbox_driver("native", "") == constants.SandboxDriverNative
    assert assets.resolve_sandbox_driver("docker", "windows") == "docker"


def test_runner_sandbox_names_the_recipe_after_the_sandbox():
    spec = assets.runner_sandbox(
        SandboxProfile(
            id="go",
            name="Go",
            project_id="p",
            driver=constants.SandboxDriverDocker,
            dockerfile=SandboxDockerfile(content="FROM golang", files={"a": "b"}),
        )
    )
    assert spec.dockerfile is not None
    assert spec.dockerfile.id == "go"
    assert spec.dockerfile.name == "Go"
    assert spec.dockerfile.content == "FROM golang"
    assert spec.dockerfile.files["a"] == "b"
    assert spec.profile.dockerfile_id == "go"
    assert spec.profile.dockerfile is None
    native = assets.runner_sandbox(
        SandboxProfile(id="bare", driver=constants.SandboxDriverNative, environment={"A": "1"})
    )
    assert native.dockerfile is None
    assert native.profile.environment["A"] == "1"


def test_runner_sandbox_leaves_catalog_description_behind():
    profile = SandboxProfile(
        id="go", name="Go", description="团队 Go 构建环境", driver=constants.SandboxDriverNative
    )
    spec = assets.runner_sandbox(profile)
    assert spec.profile.description == ""
    assert profile.description == "团队 Go 构建环境"
    plain = assets.runner_sandbox(
        SandboxProfile(id="go", name="Go", driver=constants.SandboxDriverNative)
    )
    assert spec == plain


def test_validate_mcp_path_entries():
    valid = MCPServerDefinition(
        id="custom", name="Custom", transport="stdio", command="zg", path_entries=["tools/bin"]
    )
    assets.validate_mcp_server(valid)
    for entries in (["../escape"], ["/usr/local/bin"]):
        bad = MCPServerDefinition(
            id="custom", name="Custom", transport="stdio", command="zg", path_entries=entries
        )
        with pytest.raises(DomainError):
            assets.validate_mcp_server(bad)


def test_validate_mcp_server_error_order():
    def stdio(mut) -> MCPServerDefinition:
        v = MCPServerDefinition(id="x", name="X", command="npx")
        mut(v)
        return v

    cases = [
        ("valid stdio", stdio(lambda v: None), ""),
        ("missing name wins over transport", MCPServerDefinition(id="x", transport="bogus"), "MCP 需要 id 和 name"),
        ("blank id", stdio(lambda v: setattr(v, "id", "  ")), "MCP 需要 id 和 name"),
        (
            "http bad url",
            MCPServerDefinition(id="x", name="X", transport=" http ", url="ftp://a"),
            "HTTP MCP 需要有效的 url",
        ),
        ("stdio missing command", stdio(lambda v: setattr(v, "command", " ")), "stdio MCP 需要 command"),
        (
            "install script nul",
            stdio(lambda v: setattr(v, "install_script", "a\x00b")),
            "MCP 安装脚本不能包含 NUL",
        ),
        (
            "bad cwd",
            stdio(lambda v: setattr(v, "working_directory", "../up")),
            'workingDirectory: invalid file path "../up"',
        ),
        (
            "bad path entry",
            stdio(lambda v: setattr(v, "path_entries", ["bin", "/abs"])),
            'pathEntries: invalid file path "/abs"',
        ),
        (
            "bad file ref path",
            stdio(lambda v: setattr(v, "file_refs", [MCPFileRef(path="../x")])),
            'invalid file path "../x"',
        ),
        (
            "file ref too large",
            stdio(lambda v: setattr(v, "file_refs", [MCPFileRef(path="a.js", size=constants.MCPFileMaxBytes + 1)])),
            "MCP file a.js exceeds the 1MB limit",
        ),
        (
            "file ref negative",
            stdio(lambda v: setattr(v, "file_refs", [MCPFileRef(path="a.js", size=-1)])),
            "MCP file a.js exceeds the 1MB limit",
        ),
        ("unknown transport", stdio(lambda v: setattr(v, "transport", "sse")), "transport 只能是 stdio 或 http"),
        (
            "transport before timeout",
            stdio(lambda v: (setattr(v, "command", ""), setattr(v, "timeout_sec", 601))),
            "stdio MCP 需要 command",
        ),
        ("timeout too large", stdio(lambda v: setattr(v, "timeout_sec", 601)), "timeoutSec 需在 0–600 之间"),
        ("timeout negative", stdio(lambda v: setattr(v, "timeout_sec", -1)), "timeoutSec 需在 0–600 之间"),
        (
            "timeout before scope",
            stdio(lambda v: (setattr(v, "timeout_sec", 601), setattr(v, "scope", "bogus"))),
            "timeoutSec 需在 0–600 之间",
        ),
        ("project missing id", stdio(lambda v: setattr(v, "scope", "project")), "项目级 MCP 需要 projectId"),
        (
            "project with owner",
            stdio(lambda v: (setattr(v, "scope", "project"), setattr(v, "project_id", "p"), setattr(v, "owner_user_id", 1))),
            "项目级 MCP 不能设置 ownerUserId",
        ),
        (
            "valid project",
            stdio(lambda v: (setattr(v, "scope", " project "), setattr(v, "project_id", "p"))),
            "",
        ),
        ("personal missing owner", stdio(lambda v: setattr(v, "scope", "personal")), "个人级 MCP 需要 ownerUserId"),
        (
            "personal with project",
            stdio(lambda v: (setattr(v, "scope", "personal"), setattr(v, "owner_user_id", 1), setattr(v, "project_id", "p"))),
            "个人级 MCP 不能设置 projectId",
        ),
        (
            "personal market",
            stdio(lambda v: (setattr(v, "scope", "personal"), setattr(v, "owner_user_id", 1), setattr(v, "market_id", "m"))),
            "市场 MCP 只能安装到项目，个人级 MCP 必须为自定义",
        ),
        ("valid personal", stdio(lambda v: (setattr(v, "scope", "personal"), setattr(v, "owner_user_id", 1))), ""),
        ("unknown scope", stdio(lambda v: setattr(v, "scope", "global")), "scope 只能为空、project 或 personal"),
        (
            "scope before auth",
            stdio(lambda v: (setattr(v, "scope", "global"), setattr(v, "auth_type", "basic"))),
            "scope 只能为空、project 或 personal",
        ),
        ("unknown auth", stdio(lambda v: setattr(v, "auth_type", "basic")), "authType must be empty, github-token or credential"),
        (
            "credential on stdio",
            stdio(lambda v: (setattr(v, "auth_type", "credential"), setattr(v, "credential_kind", "gateway"))),
            "credential authentication requires an HTTP MCP",
        ),
        (
            "credential missing kind",
            MCPServerDefinition(id="x", name="X", transport="http", url="https://a", auth_type="credential"),
            "credential authentication requires credentialKind",
        ),
        (
            "credential stored header",
            MCPServerDefinition(
                id="x",
                name="X",
                transport="http",
                url="https://a",
                auth_type="credential",
                credential_kind="gateway",
                headers={"Authorization": "t"},
            ),
            "credential authentication must not store an Authorization header on the asset",
        ),
        (
            "valid credential",
            MCPServerDefinition(
                id="x",
                name="X",
                transport="http",
                url="https://a",
                auth_type="credential",
                credential_kind="gateway",
                headers={"X-Other": "v"},
            ),
            "",
        ),
        (
            "github token on stdio",
            stdio(lambda v: setattr(v, "auth_type", "github-token")),
            "GitHub 令牌认证仅支持 HTTP MCP",
        ),
        (
            "github token header",
            MCPServerDefinition(
                id="x",
                name="X",
                transport="http",
                url="https://a",
                auth_type="github-token",
                headers={" Authorization ": "t"},
            ),
            "GitHub 令牌认证不允许在资产 Headers 中保存 Authorization",
        ),
        (
            "padded github token on http",
            MCPServerDefinition(
                id="x",
                name="X",
                transport="http",
                url="https://a",
                auth_type=" github-token ",
                headers={"Authorization": "t"},
            ),
            "",
        ),
        (
            "valid github token",
            MCPServerDefinition(
                id="x",
                name="X",
                transport="http",
                url="https://a",
                auth_type="github-token",
                headers={"X-Other": "v"},
            ),
            "",
        ),
    ]
    for name, server, want in cases:
        if want == "":
            assets.validate_mcp_server(server)
        else:
            with pytest.raises(DomainError) as exc:
                assets.validate_mcp_server(server)
            assert str(exc.value) == want, name


def test_validate_mcp_server_scope():
    base = MCPServerDefinition(id="wiki", name="Wiki", transport="http", url="https://example.com/mcp")
    assets.validate_mcp_server(
        MCPServerDefinition.from_wire({**base.to_wire(), "scope": "project", "projectId": "p1"})
    )
    assets.validate_mcp_server(
        MCPServerDefinition.from_wire({**base.to_wire(), "scope": "personal", "ownerUserId": 2})
    )


def test_parse_mcp_import_shapes():
    one = assets.parse_mcp_import('{"id":"a","name":"A","command":"npx"}')
    assert len(one) == 1 and one[0].id == "a"
    many = assets.parse_mcp_import(
        '[{"id":"a","name":"A","command":"npx"},'
        '{"id":"b","name":"B","transport":"http","url":"https://x"}]'
    )
    assert len(many) == 2
    wrapped = assets.parse_mcp_import(
        '{"mcpServers":{"gongfeng":{"id":"gongfeng","name":"Gongfeng","transport":"http",'
        '"url":"https://mcp.example/gongfeng"}}}'
    )
    assert len(wrapped) == 1 and wrapped[0].id == "gongfeng"
    with pytest.raises(DomainError):
        assets.parse_mcp_import('{"foo":1}')
    with pytest.raises(DomainError, match="空的 MCP JSON"):
        assets.parse_mcp_import("   ")
    with pytest.raises(DomainError, match="空的 MCP 列表"):
        assets.parse_mcp_import("[]")


def test_public_mcp_server_masks_literal_environment_values():
    env = {
        "API_TOKEN": "saved-value",
        "SERVICE": "example.test",
        "COMPOSITE": "saved-value:${secret:EXAMPLE}",
        "REFERENCE": "${secret:EXAMPLE}",
        "EMPTY": "",
    }
    server = MCPServerDefinition(environment=dict(env))
    got = mcp_masking.public_mcp_server(server)
    for key in ("API_TOKEN", "SERVICE", "COMPOSITE"):
        assert got.environment[key] == mcp_masking.MaskedSecretValue, key
    assert got.environment["REFERENCE"] == env["REFERENCE"]
    assert got.environment["EMPTY"] == ""
    assert server.environment["SERVICE"] == "example.test"


def test_public_mcp_server_preserves_bearer_reference_and_empty_maps():
    server = MCPServerDefinition(
        headers={"Authorization": "Bearer ${secret:TOKEN}", "X-Literal": "raw"},
        environment={},
    )
    got = mcp_masking.public_mcp_server(server)
    assert got.headers["Authorization"] == "Bearer ${secret:TOKEN}"
    assert got.headers["X-Literal"] == mcp_masking.MaskedSecretValue
    assert got.environment == {}
    empty = mcp_masking.public_mcp_server(MCPServerDefinition())
    assert empty.headers == {} and empty.environment == {}


def test_restore_masked_mcp_secrets():
    existing = MCPServerDefinition(headers={"Authorization": "stored-token"}, environment={"A": "stored-env"})
    incoming = MCPServerDefinition(
        headers={"Authorization": mcp_masking.MaskedSecretValue, "X-New": "keep"},
        environment={"A": mcp_masking.MaskedSecretValue, "B": mcp_masking.MaskedSecretValue},
    )
    mcp_masking.restore_masked_mcp_secrets(incoming, existing)
    assert incoming.headers == {"Authorization": "stored-token", "X-New": "keep"}
    assert incoming.environment == {"A": "stored-env"}