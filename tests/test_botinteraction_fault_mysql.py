"""Fault-injection tests that require a real MySQL and child receiver processes.

These tests never connect to a real MySQL server; they skip unless the dedicated fault-test DSN is configured, and even then the child-process harness is needed.
"""

from __future__ import annotations

import os

import pytest

_DSN_ENVS = ("AGENTFLOW_BOT_FAULT_TEST_MYSQL_DSN", "AGENTFLOW_TEST_MYSQL_DSN")


def _require_fault_dsn() -> str:
    for name in _DSN_ENVS:
        if os.environ.get(name):
            return name
    pytest.skip(
        "set AGENTFLOW_TEST_MYSQL_DSN (or AGENTFLOW_BOT_FAULT_TEST_MYSQL_DSN) "
        "to a dedicated, empty MySQL database"
    )
    return ""


def test_dingtalk_fault_child():
    if os.environ.get("AGENTFLOW_BOT_FAULT_CHILD") != "dingtalk":
        pytest.skip("receiver child process only")
    _require_fault_dsn()
    pytest.skip("Go fault-injection child harness is not available from pytest")


def test_feishu_fault_child():
    if os.environ.get("AGENTFLOW_BOT_FAULT_CHILD") != "1":
        pytest.skip("receiver child process only")
    _require_fault_dsn()
    pytest.skip("Go fault-injection child harness is not available from pytest")


async def test_dingtalk_fault_mysql():
    _require_fault_dsn()
    pytest.skip("Go fault-injection child harness is not available from pytest")


async def test_feishu_fault_mysql():
    _require_fault_dsn()
    pytest.skip("Go fault-injection child harness is not available from pytest")