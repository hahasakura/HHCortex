"""Layer 3 AI reference comparison."""

from __future__ import annotations

import json
from typing import Any

from hhcortex import locale
from hhcortex.domain.evolution import trim_evo_text
from hhcortex.domain.models import EvoSemanticCheckItem, EvoSemanticComparison

from ._common import extract_json_object

DefaultSemanticChecklist = [
    "结论/交付物准确完整，无遗漏关键步骤",
    "表达简洁清晰，无明显冗余废话或跑偏",
    "遵循原任务约束，未引入错误假设",
]

_ENGLISH_CHECKLIST = [
    "The conclusion or deliverable is correct and complete.",
    "The output is clear, concise, and focused.",
    "The output follows the task constraints and introduces no incorrect assumptions.",
]


def build_semantic_judge_prompt(
    lang: str,
    old_out: str,
    new_out: str,
    swapped: bool,
    checklist: list[str] | None,
) -> tuple[str, str]:
    if not checklist:
        checklist = list(DefaultSemanticChecklist)
        if lang == locale.ENGLISH:
            checklist = list(_ENGLISH_CHECKLIST)
    system = locale.text(
        lang,
        '你是输出质量评审助手。请仅做客观对比，禁止给 0~100 打分，只输出严格 JSON：\n'
        '{"winner":"A|B|tie","checklist":[{"criterion":"...","aPass":true,"bPass":true}],"summary":"一句话结论"}\n'
        '判断标准：若两版实质等价请直接返回 "tie"。',
        'Compare output quality objectively using the binary checklist. Report "tie" when the substance is equivalent. '
        "Use English for the criteria and summary. Return only JSON:\n"
        '{"winner":"A|B|tie","checklist":[{"criterion":"...","aPass":true,"bPass":true}],"summary":"One-sentence conclusion"}',
    )
    opt_a, opt_b = old_out, new_out
    if swapped:
        opt_a, opt_b = new_out, old_out
    parts: list[str] = []
    parts.append(
        locale.text(
            lang,
            "请按以下「是/否」清单对比两版输出（忽略措辞长短偏好，只看业务质量）：\n",
            "Use the yes/no checklist to compare the substance of the outputs. Ignore differences in wording and length:\n",
        )
    )
    for i, criterion in enumerate(checklist):
        parts.append(f"{i + 1}. {criterion}\n")
    parts.append(locale.text(lang, "\n--- 方案 A ---\n", "\n--- Option A ---\n"))
    parts.append(trim_evo_text(opt_a, 2400))
    parts.append(locale.text(lang, "\n\n--- 方案 B ---\n", "\n\n--- Option B ---\n"))
    parts.append(trim_evo_text(opt_b, 2400))
    parts.append("\n")
    return system, "".join(parts)


def _decode_checklist(raw: Any) -> list[EvoSemanticCheckItem]:
    items: list[EvoSemanticCheckItem] = []
    if not isinstance(raw, list):
        return items
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        criterion = entry.get("criterion")
        if not isinstance(criterion, str):
            criterion = ""
        a_pass = entry.get("aPass")
        b_pass = entry.get("bPass")
        items.append(
            EvoSemanticCheckItem(
                criterion=criterion,
                old_pass=bool(a_pass),
                new_pass=bool(b_pass),
            )
        )
    return items


def parse_semantic_judge_response(
    raw: str, swapped: bool
) -> tuple[str, list[EvoSemanticCheckItem] | None, bool]:
    body = extract_json_object(raw)
    if body == "":
        return "", None, False
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return "", None, False
    if not isinstance(parsed, dict):
        return "", None, False
    winner_raw = parsed.get("winner")
    if not isinstance(winner_raw, str):
        winner_raw = ""
    w = winner_raw.strip().upper()
    if w == "A":
        winner = "new" if swapped else "old"
    elif w == "B":
        winner = "old" if swapped else "new"
    elif w == "TIE":
        winner = "tie"
    else:
        return "", None, False
    items: list[EvoSemanticCheckItem] = []
    checklist = parsed.get("checklist")
    if isinstance(checklist, list):
        for c in checklist:
            if not isinstance(c, dict):
                continue
            criterion = c.get("criterion")
            if not isinstance(criterion, str):
                criterion = ""
            crit = criterion.strip()
            if crit == "":
                continue
            a_pass = bool(c.get("aPass"))
            b_pass = bool(c.get("bPass"))
            if swapped:
                item = EvoSemanticCheckItem(criterion=crit, old_pass=b_pass, new_pass=a_pass)
            else:
                item = EvoSemanticCheckItem(criterion=crit, old_pass=a_pass, new_pass=b_pass)
            items.append(item)
    return winner, items, True


def combine_semantic_judge_rounds(
    lang: str,
    r1_winner: str,
    r2_winner: str,
    r1_items: list[EvoSemanticCheckItem] | None,
    r2_items: list[EvoSemanticCheckItem] | None,
    model: str,
) -> EvoSemanticComparison:
    cmp = EvoSemanticComparison(
        model=(model or "").strip(),
        round1_winner=r1_winner,
        round2_winner=r2_winner,
    )
    if r1_items:
        cmp.checklist = list(r1_items)
    elif r2_items:
        cmp.checklist = list(r2_items)
    if r1_winner != "" and r1_winner == r2_winner:
        cmp.consistent = True
        cmp.winner = r1_winner
        if r1_winner == "new":
            cmp.summary = locale.text(
                lang,
                "AI 换序双评一致（2/2）：候选版内容质量更优（仅供参考，不计入主分）",
                "Both AI reviews preferred the candidate. This reference result does not affect the main score.",
            )
        elif r1_winner == "old":
            cmp.summary = locale.text(
                lang,
                "AI 换序双评一致（2/2）：旧版内容质量更优（仅供参考，不计入主分）",
                "Both AI reviews preferred the baseline. This reference result does not affect the main score.",
            )
        else:
            cmp.summary = locale.text(
                lang,
                "AI 换序双评一致（2/2）：两版内容质量持平（仅供参考）",
                "Both AI reviews found the outputs equivalent.",
            )
        return cmp
    cmp.consistent = False
    cmp.winner = "inconsistent"
    template = locale.text(
        lang,
        "AI 换序双评结论不一致（第1评=%s，换序第2评=%s），已自动忽略以防偏置",
        "The AI reviews disagreed after swapping the outputs (round 1: %s, round 2: %s). "
        "The comparison was discarded.",
    )
    cmp.summary = template % (r1_winner, r2_winner)
    return cmp


BuildSemanticJudgePrompt = build_semantic_judge_prompt
ParseSemanticJudgeResponse = parse_semantic_judge_response
CombineSemanticJudgeRounds = combine_semantic_judge_rounds