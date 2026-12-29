"""Extra coverage for user helpers, schedule usage aliases, shared schedule and sandbox limits."""

from __future__ import annotations

import pytest

from hhcortex.domain import assets, schedule_execution, shared_schedule, user
from hhcortex.domain.models import (
    GitHTTPCredential,
    GitHTTPCredentialSecret,
    SandboxProfile,
    ScheduleJobExecution,
    ScheduleParameter,
    SharedScheduleVersion,
    TokenUsage,
    User,
)
from hhcortex.domain.user import DomainError


def test_git_http_credential_helpers():
    assert user.git_username(GitHTTPCredential()) == "x-access-token"
    assert user.git_username(GitHTTPCredential(username=" alice ")) == "alice"
    assert user.api_base(GitHTTPCredential(platform="github", host="github.com")) == "https://api.github.com"
    assert user.api_base(GitHTTPCredential(platform="github", host="git.example.com")) == (
        "https://git.example.com/api/v3"
    )
    assert user.api_base(GitHTTPCredential(platform="gitlab", host="gitlab.example.com")) == (
        "https://gitlab.example.com/api/v4"
    )
    assert user.api_base(GitHTTPCredential(platform="other", host="x")) == ""
    assert user.api_base(GitHTTPCredential(platform="github", host="http://git.example.com")) == ""
    assert user.api_auth_header(
        GitHTTPCredentialSecret(platform="gitlab", username="oauth2", token="t")
    ) == ("Authorization", "Bearer t")
    assert user.api_auth_header(
        GitHTTPCredentialSecret(platform="gitlab", username="alice", token="t")
    ) == ("PRIVATE-TOKEN", "t")
    assert user.api_auth_header(GitHTTPCredentialSecret(platform="github", token="t")) == (
        "Authorization",
        "Bearer t",
    )


def test_platform_admin_and_enterprise_helpers():
    assert user.is_platform_admin(User(platform_role=" Admin "))
    assert user.is_platform_admin_user(User(platform_role="admin"))
    assert not user.is_platform_admin(User(platform_role="user"))
    assert user.code_buddy_uses_enterprise_endpoint(" CloudHosted ")
    assert not user.code_buddy_uses_enterprise_endpoint("public")
    assert user.normalize_code_buddy_internet_environment("CN") == ("internal", True)


def test_schedule_usage_aliases():
    execution = ScheduleJobExecution()
    usage = TokenUsage(input_tokens=1000, output_tokens=100, total_tokens=1100)
    schedule_execution.record_usage(execution, "gpt-5.5", usage)
    assert execution.usage is not None
    assert execution.model == "gpt-5.5"
    schedule_execution.record_usage(execution, "x", None)
    assert execution.model == "gpt-5.5"


def test_shared_schedule_render_alias():
    version = SharedScheduleVersion(
        name="巡检",
        prompt="{{params.days}} 天：{{ params.team }}",
        parameters=[
            ScheduleParameter(name="days", label="天数", type="integer", required=True, default="3"),
            ScheduleParameter(name="team", label="业务", type="string", required=True),
        ],
    )
    prompt, values = shared_schedule.render(version, {"team": "pay"})
    assert prompt == "3 天：pay"
    assert values == {"days": "3", "team": "pay"}


def test_validate_resource_limits_alias():
    assets.validate_resource_limits(SandboxProfile(driver="native"))
    with pytest.raises(DomainError) as exc:
        assets.validate_resource_limits(SandboxProfile(driver="native", cpu_millicores=100))
    assert str(exc.value) == "只有 Docker 沙箱可以配置 CPU、内存和存储上限"
    assets.validate_resource_limits(SandboxProfile(driver="docker", cpu_millicores=10, memory_mib=6, storage_mib=1024))
    with pytest.raises(DomainError):
        assets.validate_resource_limits(SandboxProfile(driver="docker", storage_mib=-1))