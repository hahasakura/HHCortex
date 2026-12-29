"""Tracker delivery tests."""

from __future__ import annotations

import datetime as dt

from hhcortex.domain import models
from hhcortex.domain import mr as domain_mr
from hhcortex.tracker import (
    GongfengListedMR,
    enrich_delivery_mr_states,
    gongfeng_mr_merged_at,
    normalize_mr_state,
    parse_gongfeng_mr_details,
    parse_gongfeng_mr_records,
    parse_gongfeng_mr_state,
    parse_gongfeng_mr_status,
    parse_gongfeng_ref_names,
    parse_gongfeng_source_commit,
    parse_gongfeng_time,
)


def test_parse_gongfeng_mr_state_variants():
    assert (
        parse_gongfeng_mr_state('{"data":[{"iid":215,"state":"merged"}]}', 215)
        == "merged"
    )
    assert (
        parse_gongfeng_mr_state('{"data":{"iid":1,"state":"opened"}}', 1) == "opened"
    )
    assert parse_gongfeng_mr_state('[{"iid":8,"state":"closed"}]', 8) == "closed"


def test_parse_gongfeng_mr_status_target_branch():
    assert parse_gongfeng_mr_status(
        '{"data":[{"iid":286,"state":"merged","target_branch":"agentflow/integration"}]}',
        286,
    ) == ("merged", "agentflow/integration")
    assert parse_gongfeng_mr_status(
        '{"data":{"iid":67,"state":"merged","target_branch":"master"}}', 67
    ) == ("merged", "master")


def test_parse_gongfeng_mr_records_promote():
    items = parse_gongfeng_mr_records(
        '{"data":['
        '{"iid":284,"state":"opened","source_branch":"agentflow/integration","target_branch":"master"},'
        '{"iid":200,"state":"merged","source_branch":"agentflow/integration",'
        '"target_branch":"master","merged_at":"2026-08-01T10:00:00Z"}]}'
    )
    assert len(items) == 2
    assert items[0].iid == 284 and items[1].iid == 200
    assert items[1].merged_at != ""
    assert parse_gongfeng_time(items[1].merged_at) is not None


def test_parse_gongfeng_time_numeric_offset():
    assert parse_gongfeng_time("2026-10-12T03:08:58+0000") == dt.datetime(
        2026, 10, 12, 3, 8, 58
    )


def test_gongfeng_mr_merge_time():
    cases = [
        (
            "resolved at",
            ('{"data":[{"iid":422,"state":"merged","target_branch":"master",'
            '"resolved_at":"2026-10-20T08:20:18+0000","updated_at":"2026-10-21T03:00:00+0000"}]}'),
            dt.datetime(2026, 10, 20, 8, 20, 18),
        ),
        (
            "merged at wins",
            ('{"items":[{"iid":422,"state":"merged","merged_at":"2026-10-19T23:30:00+08:00",'
            '"resolved_at":"2026-10-20T08:20:18+0000"}]}'),
            dt.datetime(2026, 10, 19, 15, 30, 0),
        ),
        (
            "invalid merged at",
            ('{"iid":422,"state":"merged","merged_at":"invalid",'
            '"resolved_at":"2026-10-20T08:20:18+0000"}'),
            dt.datetime(2026, 10, 20, 8, 20, 18),
        ),
        (
            "updated at is not merge time",
            '[{"iid":422,"state":"merged","updated_at":"2026-10-20T08:20:18+0000"}]',
            None,
        ),
        (
            "closed is not merged",
            '{"data":{"iid":422,"state":"closed","resolved_at":"2026-10-20T08:20:18+0000"}}',
            None,
        ),
        (
            "different iid",
            '[{"iid":421,"state":"merged","resolved_at":"2026-10-20T08:20:18+0000"}]',
            None,
        ),
    ]
    for name, payload, want in cases:
        _, _, got = parse_gongfeng_mr_details(payload, 422)
        assert got == want, name


def test_work_commit_on_default_branch_uses_source_commit_refs():
    sha = parse_gongfeng_source_commit(
        '{"data":[{"iid":463,"source_commit":"cc798aff009ae069edf290d1a129333975991a54",'
        '"target_branch":"agentflow/integration"}]}',
        463,
    )
    assert sha == "cc798aff009ae069edf290d1a129333975991a54"
    names, ok = parse_gongfeng_ref_names(
        '[{"type":"branch","name":"agentflow/integration"},'
        '{"type":"branch","name":"feature/fix-issue-77"},'
        '{"type":"tag","name":"v1"}]'
    )
    assert ok
    assert not domain_mr.branch_listed(names, "master")
    assert domain_mr.branch_listed(list(names or []) + ["master"], "master")


def test_delivery_finalize_and_supplemental_gongfeng_parsing():
    items = [models.AnalyticsDelivery()]
    enrich_delivery_mr_states(items)
    assert normalize_mr_state("unknown") == ""
    assert parse_gongfeng_time("bad") is None
    merged = gongfeng_mr_merged_at(
        GongfengListedMR(state="merged", resolved_at="2026-01-01T00:00:00Z")
    )
    assert merged == dt.datetime(2026, 1, 1, 0, 0, 0)