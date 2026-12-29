"""TAPD URL and task URL tests."""

from __future__ import annotations

import pytest

from hhcortex.tracker import (
    TAPDStoryRef,
    parse_tapd_story_url,
    tapd_work_item_url,
)


def test_tapd_configured_web_host(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_TAPD_HOST", "tapd.review.test:8443")
    detail = (
        "tapd.review.test:8443/tapd_fe/10000000/story/detail/1010000000100001554"
    )
    ref = parse_tapd_story_url("测试工作项\n" + detail)
    assert ref == TAPDStoryRef("10000000", "1010000000100001554", "story")
    assert tapd_work_item_url(ref.workspace_id, ref.kind, ref.story_id) == "https://" + detail


def test_parse_tapd_story_url_pasted_text():
    story_url = (
        "https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100001554"
    )
    want = TAPDStoryRef("10000000", "1010000000100001554", "story")
    cases = {
        "plain URL": story_url,
        "title on preceding line": (
            "【【DP】【国际站】关闭套餐，只更新免费队列，付费队列无降级或删除操作，导致付费队列存在脏数据】\n"
            + story_url
        ),
        "single line": "关闭套餐需求 " + story_url,
        "CRLF and whitespace": "  关闭套餐需求\r\n\t" + story_url + "  \r\n",
        "markdown link": "[关闭套餐需求](" + story_url + ")",
        "markdown title": '[关闭套餐需求](' + story_url + ' "TAPD")',
        "angle brackets": "关闭套餐需求：<" + story_url + ">",
        "Chinese parentheses": "关闭套餐需求（" + story_url + "）",
        "Chinese brackets": "关闭套餐需求【" + story_url + "】",
        "trailing punctuation": "关闭套餐需求：" + story_url + "。",
        "inline code": "需求：`" + story_url + "`",
        "protocol relative": story_url.removeprefix("https:"),
        "unicode space": story_url + "\u00a0",
        "without scheme": (
            "关闭套餐需求\ntapd.example.com/tapd_fe/10000000/story/detail/1010000000100001554"
        ),
        "public TAPD": "https://www.tapd.cn/10000000/prong/stories/view/1010000000100001554",
        "uppercase scheme and host": (
            "HTTPS://TAPD.EXAMPLE.COM/tapd_fe/10000000/story/detail/1010000000100001554"
        ),
        "HTTP": story_url.replace("https://", "http://", 1),
        "duplicate links": story_url + "\n[同一需求](" + story_url + "?from=share)",
        "same record preview": (
            story_url
            + "\nhttps://tapd.example.com/tapd_fe/10000000/iteration/card/1001"
            "?dialog_preview_id=story_1010000000100001554"
        ),
        "other reference": "仓库 https://git.example.com/org/repo\n需求 " + story_url,
    }
    for name, value in cases.items():
        assert parse_tapd_story_url(value) == want, name


def test_parse_tapd_story_url_pasted_bug():
    want = TAPDStoryRef("10000000", "1010000000100002109", "bug")
    for value in (
        "修复缺陷\nhttps://tapd.example.com/tapd_fe/10000000/bug/detail/1010000000100002109",
        "[缺陷](https://www.tapd.cn/10000000/bugs/view/1010000000100002109)",
        ("缺陷：https://tapd.example.com/tapd_fe/10000000/iteration/card/1001"
        "?dialog_preview_id=bug_1010000000100002109。"),
    ):
        assert parse_tapd_story_url(value) == want


def test_parse_tapd_story_url_rejects_ambiguous_paste():
    story_url = (
        "https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100001554"
    )
    others = {
        "another story": (
            "https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100001665"
        ),
        "another workspace": (
            "https://tapd.example.com/tapd_fe/10132092/story/detail/1010000000100001554"
        ),
        "bug instead": (
            "https://tapd.example.com/tapd_fe/10000000/bug/detail/1010000000100001554"
        ),
    }
    for other in others.values():
        with pytest.raises(ValueError) as exc_info:
            parse_tapd_story_url("第一条\n" + story_url + "\n第二条\n" + other)
        assert "多个不同" in str(exc_info.value)


def test_parse_tapd_story_url_rejects_invalid_paste():
    cases = {
        "empty": " \n ",
        "title only": "【DP】关闭套餐需求",
        "foreign host": (
            "需求\nhttps://example.com/tapd_fe/10000000/story/detail/1010000000100001554"
        ),
        "host suffix": (
            "需求\nhttps://tapd.example.com.example.com/tapd_fe/10000000/story/detail/1010000000100001554"
        ),
        "bare host prefix": (
            "需求\nevil-tapd.example.com/tapd_fe/10000000/story/detail/1010000000100001554"
        ),
        "userinfo spoof": (
            "https://tapd.example.com@example.com/tapd_fe/10000000/story/detail/1010000000100001554"
        ),
        "embedded TAPD URL": (
            "https://example.com/redirect?url=https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100001554"
        ),
        "unsupported scheme": (
            "ftp://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100001554"
        ),
        "no record": "https://tapd.example.com/tapd_fe/10000000/story/list",
        "iteration is not story": (
            "https://tapd.example.com/tapd_fe/10000000/iteration/card/1010000000100001554"
        ),
        "invalid preview": (
            "https://tapd.example.com/tapd_fe/10000000/iteration/card/1010000000100001554"
            "?dialog_preview_id=story_invalid"
        ),
        "ID suffix": (
            "https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100001554invalid"
        ),
        "missing workspace": (
            "https://tapd.example.com/story/detail/1010000000100001554"
        ),
    }
    for name, value in cases.items():
        with pytest.raises(ValueError):
            parse_tapd_story_url(value)
        # avoid unused name warning / keep failure readable
        assert name


def test_service_url_helpers():
    ref = parse_tapd_story_url(
        "https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100000555"
    )
    assert ref.workspace_id == "10000000"
    assert ref.story_id == "1010000000100000555"
    ref = parse_tapd_story_url(
        "https://tapd.example.com/tapd_fe/755/iteration/card/1000000000200000111"
        "?dialog_preview_id=story_1000000000200000222"
    )
    assert ref.workspace_id == "755"
    assert ref.story_id == "1000000000200000222"
    with pytest.raises(ValueError):
        parse_tapd_story_url("https://git.example.com/example/agent-flow")


def test_parse_tapd_task_url():
    task_url = (
        "https://www.tapd.cn/tapd_fe/10000000/task/detail/1010000000100000444"
    )
    want = TAPDStoryRef("10000000", "1010000000100000444", "task")
    inputs = [
        task_url,
        "【DP】修复付费队列\n" + task_url,
        "[开发任务](" + task_url + ")",
        "开发任务（" + task_url + "）",
        "https://www.tapd.cn/10000000/tasks/view/1010000000100000444",
        ("https://tapd.example.com/tapd_fe/10000000/iteration/card/1001"
        "?dialog_preview_id=task_1010000000100000444"),
    ]
    for value in inputs:
        assert parse_tapd_story_url(value) == want
    with pytest.raises(ValueError) as exc_info:
        parse_tapd_story_url(task_url + "\n" + task_url.replace("/task/", "/story/", 1))
    assert "多个不同" in str(exc_info.value)