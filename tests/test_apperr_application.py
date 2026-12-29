"""Tests for application error kinds and the public capability manifest."""

from __future__ import annotations

from hhcortex import apperr
from hhcortex.application import operations


def test_apperr_kinds_and_fields():
    err = apperr.new(apperr.Kind.CONFLICT, "project changed").with_field("projectId", 3)
    assert str(err) == "project changed"
    assert err.kind == apperr.Kind.CONFLICT
    assert err.fields == {"projectId": 3}
    assert apperr.is_app_error(err) is err

    wrapped = RuntimeError("outer")
    wrapped.__cause__ = err
    assert apperr.is_app_error(wrapped) is err
    assert apperr.is_app_error(RuntimeError("plain")) is None

    assert apperr.newf(apperr.Kind.NOT_FOUND, "user %d not found", 7).message == "user 7 not found"


def test_public_operations_match_go_manifest():
    ops = operations.public_operations()
    assert len(ops) == 117
    by_name = {op.name: op for op in ops}
    assert by_name["health_get"].method == "GET"
    assert by_name["health_get"].path == "/api/health"
    assert by_name["health_get"].read_only is True
    assert by_name["runs_start"].method == "POST"
    assert by_name["runs_start"].path == "/api/runs"
    assert by_name["runs_start"].read_only is False
    assert by_name["schedule_jobs_save"].method == "PUT"
    assert by_name["schedule_jobs_save"].read_only is False
    # JSON serialization uses the documented wire field names.
    wire = operations.public_operations()[0].to_wire()
    assert wire == {
        "name": "health_get",
        "description": "Check HHCortex service health",
        "method": "GET",
        "path": "/api/health",
        "readOnly": True,
    }