"""Opt-in skipped tracker integration tests.

The live GitHub and MCP client integration tests rely on opt-in external services and are not runnable in the offline Python test suite.
"""

from __future__ import annotations

import pytest


def test_github_live_import_and_delivery():
    pytest.skip(
        "opt in with AGENTFLOW_GITHUB_LIVE_WRITE=1 and a disposable "
        "repository/token file; requires live GitHub access"
    )


def test_mcp_client_integration_requires_live_gateway():
    pytest.skip(
        "MCP client integration test requires a live gateway/httptest server; "
        "covered offline by tests/test_tracker_cases.py and test_tracker_helpers.py"
    )