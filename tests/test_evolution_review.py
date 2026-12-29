from __future__ import annotations

from hhcortex.domain.models import EvoChangePoint, EvoChangeReview
from hhcortex.evolution import Candidate, Evidence, candidate_review, parse_candidate


def test_candidate_review_keeps_only_grounded_excerpts_and_diagnosis_references() -> None:
    c = Candidate(
        content="先检查测试失败，再检查退出摘要。",
        review=EvoChangeReview(
            problem="退出摘要遮蔽失败",
            reason="优先定位具体失败。",
            changes=[
                EvoChangePoint(
                    title="优先测试失败",
                    before="选择首条错误",
                    after="先检查测试失败",
                    source_run_ids=["diagnosis", "holdout", "diagnosis", ""],
                ),
                EvoChangePoint(
                    title="模型编造的旧规则",
                    before="禁用安全检查",
                    after="先检查测试失败",
                ),
                EvoChangePoint(
                    title="模型编造的新规则",
                    before="选择首条错误",
                    after="跳过所有验收",
                ),
                EvoChangePoint(title="没有修改", before="相同", after="相同"),
            ],
        ),
    )
    r = candidate_review(c, "选择首条错误。", [Evidence(run_id="diagnosis")])
    assert r is not None and len(r.changes) == 1
    assert r.changes[0].after == "先检查测试失败"
    ids = r.changes[0].source_run_ids
    assert len(ids) == 1 and ids[0] == "diagnosis"
    assert c.review is not None
    assert len(c.review.changes[0].source_run_ids) == 4


def test_candidate_review_is_optional_and_bounded() -> None:
    for raw in [
        '{"content":"正文"}',
        '{"content":"正文","review":null}',
        '{"content":"正文","review":"invalid"}',
        '{"content":"正文","review":{"changes":"invalid"}}',
    ]:
        c = parse_candidate(raw)
        assert c.content == "正文" and c.review is None, (raw, c)
    c = Candidate(
        content="新增要求",
        review=EvoChangeReview(problem="长" * 90),
    )
    assert c.review is not None
    for _ in range(8):
        c.review.changes.append(EvoChangePoint(title="新增要求", after="新增要求"))
    r = candidate_review(c, "原文", None)
    assert r is not None
    assert len(r.changes) == 3 and len(r.problem) <= 41