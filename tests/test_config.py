"""Endpoint configuration and environment defaults tests."""

from __future__ import annotations

import pytest

from hhcortex import config

_ENDPOINT_KEYS = [
    "AGENTFLOW_HTTP_PORT",
    "AGENTFLOW_API_URL",
    "AGENTFLOW_PLATFORM_MCP_URL",
    "AGENTFLOW_PLATFORM_MCP_TOKEN",
    "AGENTFLOW_CONTROL_URL",
    "AGENTFLOW_CONTROL_TOKEN",
    "AGENTFLOW_WORKER_URL",
    "AGENTFLOW_AGENT_TOOL_GATEWAY_URL",
]


def clear_endpoint_env(monkeypatch):
    for key in _ENDPOINT_KEYS:
        monkeypatch.setenv(key, "")


def test_loopback_url():
    cases = {
        ":8081": "http://127.0.0.1:8081",
        "0.0.0.0:8081": "http://127.0.0.1:8081",
        "10.0.0.2:9000": "http://10.0.0.2:9000",
        "": "",
        "bogus": "",
    }
    for value, want in cases.items():
        assert config.loopback_url(value) == want


def test_load_endpoints_api_follows_listen_addr(monkeypatch):
    clear_endpoint_env(monkeypatch)
    ep = config.load_endpoints("api", "0.0.0.0:18090")
    want = "http://127.0.0.1:18090"
    assert ep.listen_addr == "0.0.0.0:18090"
    assert ep.api_base == want
    assert ep.platform_base == want
    assert ep.agent_tool_gateway == want
    assert ep.collector_base == want

    monkeypatch.setenv("AGENTFLOW_HTTP_PORT", "9090")
    ep = config.load_endpoints("all", "")
    assert ep.listen_addr == ":9090"
    assert ep.api_base == "http://127.0.0.1:9090"

    monkeypatch.setenv("AGENTFLOW_HTTP_PORT", "nope")
    with pytest.raises(ValueError):
        config.load_endpoints("all", "")


def test_load_endpoints_worker(monkeypatch):
    clear_endpoint_env(monkeypatch)
    ep = config.load_endpoints("worker", "")
    assert ep.listen_addr == ":8081"
    assert ep.control_url == "http://127.0.0.1:8081"
    assert ep.platform_base == ""
    assert ep.collector_base == "http://127.0.0.1:8080"

    monkeypatch.setenv("AGENTFLOW_CONTROL_URL", "http://10.0.0.2:8081/")
    monkeypatch.setenv("AGENTFLOW_PLATFORM_MCP_URL", "http://10.0.0.2:8080/")
    monkeypatch.setenv("AGENTFLOW_PLATFORM_MCP_TOKEN", " tok ")
    ep = config.load_endpoints("worker", ":8099")
    assert ep.listen_addr == ":8099"
    assert ep.control_url == "http://10.0.0.2:8081"
    assert ep.platform_base == "http://10.0.0.2:8080"
    assert ep.platform_mcp_token == "tok"
    assert ep.collector_base == "http://10.0.0.2:8080"


def test_load_endpoints_api_url_fallback(monkeypatch):
    clear_endpoint_env(monkeypatch)
    monkeypatch.setenv("AGENTFLOW_API_URL", "http://api.internal:8080/")
    ep = config.load_endpoints("worker", "")
    assert ep.platform_base == "http://api.internal:8080"
    assert ep.api_base == "http://api.internal:8080"


def test_current_defaults_and_override(monkeypatch):
    clear_endpoint_env(monkeypatch)
    saved = config.current()
    config.reset_current()
    try:
        assert config.current().api_base == "http://127.0.0.1:8080"
        config.set_current(config.Endpoints(api_base="http://x"))
        assert config.current().api_base == "http://x"
    finally:
        config.set_current(saved)


def test_private_agent_tool_gateway_unless_overridden(monkeypatch):
    clear_endpoint_env(monkeypatch)
    ep = config.load_endpoints("api", "0.0.0.0:18090")
    private = config.with_private_agent_tool_gateway(ep, "http://127.0.0.1:41234/")
    assert private.agent_tool_gateway == "http://127.0.0.1:41234"
    assert private.api_base == "http://127.0.0.1:18090"

    monkeypatch.setenv("AGENTFLOW_AGENT_TOOL_GATEWAY_URL", "http://gateway.internal:9000")
    ep = config.load_endpoints("api", "0.0.0.0:18090")
    assert config.with_private_agent_tool_gateway(ep, "http://127.0.0.1:41234").agent_tool_gateway == (
        "http://gateway.internal:9000"
    )


def test_http_port_from_env(monkeypatch):
    cases = [
        ("", "8080", False),
        ("   ", "8080", False),
        (" 9090 ", "9090", False),
        ("1", "1", False),
        ("65535", "65535", False),
        ("0", None, True),
        ("65536", None, True),
        ("http", None, True),
    ]
    for value, want, want_err in cases:
        monkeypatch.setenv("AGENTFLOW_HTTP_PORT", value)
        if want_err:
            with pytest.raises(ValueError) as excinfo:
                config.load_endpoints("all", "")
            assert str(excinfo.value) == f'invalid AGENTFLOW_HTTP_PORT "{value}"'
        else:
            ep = config.load_endpoints("all", "")
            # Port is only observable through ListenAddr/APIBase.
            assert ep.api_base == f"http://127.0.0.1:{want}"


def test_load_endpoints_rejects_invalid_port(monkeypatch):
    clear_endpoint_env(monkeypatch)
    monkeypatch.setenv("AGENTFLOW_HTTP_PORT", "70000")
    with pytest.raises(ValueError):
        config.load_endpoints("api", "")


def test_env_url(monkeypatch):
    cases = {
        "": "",
        "  ": "",
        "/": "",
        " http://api.example/ ": "http://api.example",
        "http://api.example/base//": "http://api.example/base",
        "http://api.example/base": "http://api.example/base",
    }
    for value, want in cases.items():
        monkeypatch.setenv("AGENTFLOW_API_URL", value)
        ep = config.load_endpoints("api", ":8080")
        # Explicitly configured API URL wins over loopback; trailing slashes are trimmed.
        assert ep.api_base == (want or "http://127.0.0.1:8080")


def test_integration_hosts(monkeypatch):
    assert config.integration_host("Example.COM") == "example.com"
    assert config.integration_host("example.com:8443") == "example.com:8443"
    assert config.integration_host("https://example.com") == ""
    assert config.integration_host("user@example.com") == ""
    assert config.integration_host("example..com") == ""
    assert config.integration_host("example.com:0") == ""
    assert config.integration_host("example.com:abc") == ""

    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "https://git.example.com")
    assert config.gongfeng_host() == ""
    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "git.example.com")
    assert config.gongfeng_host() == "git.example.com"
    monkeypatch.setenv("AGENTFLOW_TAPD_HOST", "")
    assert config.tapd_web_host() == "www.tapd.cn"
    monkeypatch.setenv("AGENTFLOW_TAPD_HOST", "tapd.example.com")
    assert config.tapd_web_host() == "tapd.example.com"