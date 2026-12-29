"""Layer 2 result assertions."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from functools import cmp_to_key
from typing import Any

from hhcortex import locale
from hhcortex.domain._util import go_quote
from hhcortex.domain.constants import (
    EvoAssertArtifactExists,
    EvoAssertCommandExit,
    EvoAssertGateVerdict,
    EvoAssertJSONField,
    EvoAssertJSONValid,
    EvoAssertOutputRegex,
)
from hhcortex.domain.evolution import is_evolution_replay, trim_evo_text
from hhcortex.domain.models import (
    Artifact,
    EvoAssertionBacktest,
    EvoAssertionResult,
    EvoRunAssertionReport,
    EvoSOPAssertion,
    Run,
)

from ._common import as_utc, extract_json_object, first_text, utc_now
from .replay import run_score as RunScore

re_file_name_token = re.compile(
    r"([a-zA-Z0-9_./-]+\.(?:json|md|txt|ya?ml|csv|xml|html|log))", re.IGNORECASE
)
re_run_id_token = re.compile(r"\b(run-[a-zA-Z0-9_-]{3,})\b")
re_field_equals = re.compile(
    r"([a-zA-Z_][a-zA-Z0-9_.]*)\s*(?:==|=|必须等于|等于|必须为|必须是|为)\s*[\"“”']?([a-zA-Z0-9_.-]+)[\"“”']?",
    re.IGNORECASE,
)
re_field_allowed = re.compile(
    r"([a-zA-Z_][a-zA-Z0-9_.]*)\s*(?:只能是|取值|属于|必须是以下之一|in)\s*[:：]?\s*([^\n。；;]+)",
    re.IGNORECASE,
)
re_required_fields = re.compile(
    r"(?:包含|必填|必须有|含字段|字段)\s*[:：]?\s*([a-zA-Z0-9_.,、/，\s]+)",
    re.IGNORECASE,
)
re_contains_quoted = re.compile(r"[「“\"']([^」”\"']{1,40})[」”\"']")


def active_sop_assertions(assertions: list[EvoSOPAssertion] | None) -> list[EvoSOPAssertion]:
    out: list[EvoSOPAssertion] = []
    for a in assertions or []:
        if a.enabled and (a.kind or "").strip() != "":
            out.append(a)
    return out


def valid_sop_assertion_kind(kind: str) -> bool:
    return (kind or "").strip() in (
        EvoAssertArtifactExists,
        EvoAssertJSONValid,
        EvoAssertJSONField,
        EvoAssertOutputRegex,
        EvoAssertGateVerdict,
        EvoAssertCommandExit,
    )


def _clean_string_slice(values: list[str] | None) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    seen: dict[str, bool] = {}
    for v in values:
        s = (v or "").strip()
        if s == "" or seen.get(s):
            continue
        seen[s] = True
        out.append(s)
    return out


def validate_sop_assertion(a: EvoSOPAssertion) -> EvoSOPAssertion:
    a = EvoSOPAssertion(**{f.name: getattr(a, f.name) for f in a.__dataclass_fields__.values()})
    a.kind = (a.kind or "").strip()
    if not valid_sop_assertion_kind(a.kind):
        raise ValueError(f"不支持的验收规则类型：{go_quote(a.kind)}")
    a.name = (a.name or "").strip()
    a.target_scope = (a.target_scope or "").strip()
    a.path = (a.path or "").strip()
    a.field_path = (a.field_path or "").strip()
    a.expected_value = (a.expected_value or "").strip()
    a.regex = (a.regex or "").strip()
    a.sample_run_id = (a.sample_run_id or "").strip()
    a.prompt = (a.prompt or "").strip()
    a.required_fields = _clean_string_slice(a.required_fields)
    a.allowed_values = _clean_string_slice(a.allowed_values)
    a.contains = _clean_string_slice(a.contains)

    if a.regex != "":
        try:
            re.compile(a.regex)
        except re.error as exc:
            raise ValueError(f"正则表达式无效：{exc}") from exc

    if a.kind == EvoAssertArtifactExists:
        if a.path == "":
            raise ValueError("产物存在检查需要指定产物文件名或路径")
    elif a.kind == EvoAssertJSONField:
        if a.field_path == "":
            raise ValueError("JSON 字段检查需要指定字段路径（如 route）")
        if not a.allowed_values and a.expected_value == "" and a.regex == "":
            raise ValueError("JSON 字段检查需要指定允许值、期望值或正则之一")
    elif a.kind == EvoAssertOutputRegex:
        if a.regex == "" and not a.contains:
            raise ValueError("内容检查需要指定关键字或正则表达式")
    elif a.kind == EvoAssertCommandExit:
        if a.expected_value == "":
            a.expected_value = "0"
    elif a.kind == EvoAssertGateVerdict and a.expected_value == "":
        a.expected_value = "pass"

    a.expression = format_assertion_expression(a)
    if a.name == "":
        a.name = default_assertion_name(locale.CHINESE, a)
    if (a.id or "").strip() == "":
        a.id = deterministic_assertion_id(a)
    if a.created_at is None:
        a.created_at = utc_now()
    return a


def format_assertion_expression(a: EvoSOPAssertion) -> str:
    target = "output"
    if (a.path or "").strip() != "":
        target = f"artifact({go_quote(a.path.strip())})"
    scope_prefix = ""
    if (a.sample_run_id or "").strip() != "":
        scope_prefix = f"sample({go_quote(a.sample_run_id.strip())})."
    elif (a.target_scope or "").strip() != "" and (a.target_scope or "").strip() != "sop":
        scope_prefix = a.target_scope.strip() + "."
    if a.kind == EvoAssertArtifactExists:
        return f"{scope_prefix}artifact.exists({go_quote(a.path)})"
    if a.kind == EvoAssertJSONValid:
        if a.required_fields:
            return "{}{}.json().required([{}])".format(
                scope_prefix,
                target,
                ", ".join(a.required_fields),
            )
        return f"{scope_prefix}{target}.isValidJSON()"
    if a.kind == EvoAssertJSONField:
        if a.expected_value != "":
            return f"{scope_prefix}{target}.{a.field_path} == {go_quote(a.expected_value)}"
        if a.allowed_values:
            return "{}{}.{} in [{}]".format(
                scope_prefix,
                target,
                a.field_path,
                ", ".join(a.allowed_values),
            )
        return f"{scope_prefix}{target}.{a.field_path} =~ /{a.regex}/"
    if a.kind == EvoAssertOutputRegex:
        if a.contains and a.regex == "":
            return "{}{}.contains([{}])".format(scope_prefix, target, ", ".join(a.contains))
        if a.contains:
            return "{}{}.contains([{}]) && =~ /{}/".format(
                scope_prefix,
                target,
                ", ".join(a.contains),
                a.regex,
            )
        return f"{scope_prefix}{target} =~ /{a.regex}/"
    if a.kind == EvoAssertGateVerdict:
        return "{}gate.verdict == {}".format(
            scope_prefix,
            go_quote(first_text(a.expected_value, "pass")),
        )
    if a.kind == EvoAssertCommandExit:
        return "{}command.exit_code == {}".format(
            scope_prefix,
            first_text(a.expected_value, "0"),
        )
    return a.kind


def localize_default_assertion_name(lang: str, a: EvoSOPAssertion) -> EvoSOPAssertion:
    if lang == locale.ENGLISH and a.name == default_assertion_name(locale.CHINESE, a):
        a = EvoSOPAssertion(**{f.name: getattr(a, f.name) for f in a.__dataclass_fields__.values()})
        a.name = default_assertion_name(lang, a)
    return a


def default_assertion_name(lang: str, a: EvoSOPAssertion) -> str:
    output = first_text(a.path, locale.text(lang, "输出", "Output"))
    if a.kind == EvoAssertArtifactExists:
        return locale.text(lang, "必须产出 ", "Required artifact: ") + a.path
    if a.kind == EvoAssertJSONValid:
        if a.required_fields:
            return locale.text(
                lang, "%s 需为合法 JSON 且含字段 %s", "%s is valid JSON with fields %s"
            ) % (output, "/".join(a.required_fields))
        return locale.text(lang, "%s 需为合法 JSON", "%s is valid JSON") % output
    if a.kind == EvoAssertJSONField:
        if a.expected_value != "":
            return locale.text(lang, "字段 %s 必须等于 %s", "Field %s equals %s") % (
                a.field_path,
                a.expected_value,
            )
        if a.allowed_values:
            return locale.text(lang, "字段 %s 只能是 %s", "Field %s allows %s") % (
                a.field_path,
                " / ".join(a.allowed_values),
            )
        return locale.text(lang, "字段 %s 需匹配正则 %s", "Field %s matches pattern %s") % (
            a.field_path,
            a.regex,
        )
    if a.kind == EvoAssertOutputRegex:
        if a.contains:
            return locale.text(lang, "%s 必须包含 %s", "%s contains %s") % (
                output,
                locale.text(lang, "、", ", ").join(a.contains),
            )
        return locale.text(lang, "%s 需匹配模式 %s", "%s matches pattern %s") % (output, a.regex)
    if a.kind == EvoAssertGateVerdict:
        return locale.text(lang, "所有门禁结论必须通过", "All verification gates pass")
    if a.kind == EvoAssertCommandExit:
        return locale.text(
            lang, "命令/脚本验收退出码必须为 ", "Required command or script exit code: "
        ) + first_text(a.expected_value, "0")
    return a.kind


def evaluate_run_assertions(run: Run, assertions: list[EvoSOPAssertion]) -> EvoRunAssertionReport:
    return evaluate_run_assertions_for_source(run, run.id, assertions)


def evaluate_run_assertions_for_source(
    run: Run, source_run_id: str, assertions: list[EvoSOPAssertion]
) -> EvoRunAssertionReport:
    lang = run.execution_context.language or locale.CHINESE
    active = active_sop_assertions(assertions)
    if not active:
        return EvoRunAssertionReport(configured=False, all_passed=True)
    report = EvoRunAssertionReport(configured=True, all_passed=True)
    for a in active:
        if a.sample_run_id != "" and a.sample_run_id != run.id and a.sample_run_id != source_run_id:
            continue
        passed, detail = eval_one_assertion(lang, run, a)
        report.total += 1
        if passed:
            report.passed += 1
        else:
            report.all_passed = False
        report.results.append(
            EvoAssertionResult(
                assertion_id=a.id,
                name=localize_default_assertion_name(lang, a).name,
                kind=a.kind,
                passed=passed,
                detail=detail,
            )
        )
    return report


def eval_one_assertion(lang: str, run: Run, a: EvoSOPAssertion) -> tuple[bool, str]:
    if run.status in ("failed", "cancelled"):
        return False, locale.text(lang, "运行终态失败或取消", "The run failed or was canceled.")
    if a.kind == EvoAssertArtifactExists:
        art, ok = find_run_artifact(run, a.path)
        if ok:
            return True, locale.text(lang, "已产出 %s", "Produced %s.") % first_text(
                art.path, art.name
            )
        return False, locale.text(lang, "未找到预期产物 %s", "Expected artifact %s was not found.") % a.path
    if a.kind == EvoAssertJSONValid:
        raw, src, ok = load_assertion_text(lang, run, a.path)
        if not ok:
            return False, locale.text(
                lang, "未找到可校验内容 %s", "Nothing to verify was found at %s."
            ) % a.path
        val, err = parse_json_payload(raw)
        if err is not None:
            return False, locale.text(lang, "%s 不是合法 JSON：%s", "%s is not valid JSON: %s") % (
                src,
                err,
            )
        if a.required_fields:
            for field in a.required_fields:
                _, exists = lookup_json_path(val, field)
                if not exists:
                    return False, locale.text(
                        lang, "%s 缺少必填字段 %s", "%s is missing required field %s."
                    ) % (src, field)
        return True, locale.text(
            lang,
            "%s JSON 合法且必填字段齐全",
            "%s is valid JSON and includes every required field.",
        ) % src
    if a.kind == EvoAssertJSONField:
        raw, src, ok = load_assertion_text(lang, run, a.path)
        if not ok:
            return False, locale.text(lang, "未找到目标内容 %s", "The target %s was not found.") % a.path
        val, err = parse_json_payload(raw)
        if err is not None:
            return False, locale.text(lang, "%s JSON 解析失败", "Could not parse %s as JSON.") % src
        got, exists = lookup_json_path(val, a.field_path)
        if not exists:
            return False, locale.text(lang, "%s 缺少字段 %s", "%s is missing field %s.") % (
                src,
                a.field_path,
            )
        got_str = stringify_json_scalar(got)
        if a.expected_value != "" and got_str.lower() != a.expected_value.lower():
            return False, locale.text(
                lang,
                "%s.%s 实际为 %s，期望 %s",
                "%s.%s is %s, expected %s.",
            ) % (src, a.field_path, go_quote(got_str), go_quote(a.expected_value))
        if a.allowed_values:
            matched = any(got_str.lower() == allowed.lower() for allowed in a.allowed_values)
            if not matched:
                return False, locale.text(
                    lang,
                    "%s.%s 实际为 %s，不在允许范围 [%s]",
                    "%s.%s is %s, outside allowed values [%s].",
                ) % (src, a.field_path, go_quote(got_str), ", ".join(a.allowed_values))
        if a.regex != "":
            try:
                matched = re.search(a.regex, got_str) is not None
            except re.error:
                matched = False
            if not matched:
                return False, locale.text(
                    lang,
                    "%s.%s=%s 不匹配正则 /%s/",
                    "%s.%s=%s does not match /%s/.",
                ) % (src, a.field_path, go_quote(got_str), a.regex)
        return True, locale.text(
            lang, "%s.%s=%s 符合预期", "%s.%s=%s matches the expected value."
        ) % (src, a.field_path, go_quote(got_str))
    if a.kind == EvoAssertOutputRegex:
        raw, src, ok = load_assertion_text(lang, run, a.path)
        if not ok:
            return False, locale.text(
                lang, "未找到可校验内容 %s", "Nothing to verify was found at %s."
            ) % a.path
        for kw in a.contains:
            if kw not in raw:
                kw_arg = go_quote(kw) if lang == locale.ENGLISH else kw
                return False, locale.text(
                    lang,
                    "%s 未包含预期关键字「%s」",
                    "%s does not contain the expected keyword %s.",
                ) % (src, kw_arg)
        if a.regex != "":
            try:
                matched = re.search(a.regex, raw) is not None
            except re.error:
                matched = False
            if not matched:
                return False, locale.text(
                    lang, "%s 未匹配正则 /%s/", "%s does not match /%s/."
                ) % (src, a.regex)
        return True, locale.text(
            lang, "%s 内容校验通过", "%s passed content verification."
        ) % src
    if a.kind == EvoAssertGateVerdict:
        want = first_text(a.expected_value, "pass").lower()
        for node_id in sorted_run_node_ids(run):
            nr = (run.nodes or {}).get(node_id)
            if nr is None or nr.gate_result is None:
                continue
            dec = (nr.gate_result.decision or "").strip().lower()
            if dec != "" and dec != want:
                node_arg = (
                    go_quote(node_display_name(run, node_id))
                    if lang == locale.ENGLISH
                    else node_display_name(run, node_id)
                )
                return False, locale.text(
                    lang,
                    "节点「%s」门禁结论为 %s（期望 %s）",
                    "Node %s submitted %s, expected %s.",
                ) % (node_arg, dec, want)
        return True, locale.text(lang, "所有门禁节点均通过", "All verification gates passed.")
    if a.kind == EvoAssertCommandExit:
        for node_id in sorted_run_node_ids(run):
            nr = (run.nodes or {}).get(node_id)
            if nr is None:
                continue
            if nr.status == "failed":
                node_arg = (
                    go_quote(node_display_name(run, node_id))
                    if lang == locale.ENGLISH
                    else node_display_name(run, node_id)
                )
                return False, locale.text(lang, "节点「%s」执行失败：%s", "Node %s failed: %s") % (
                    node_arg,
                    trim_evo_text(nr.error, 80),
                )
            if nr.gate_result is not None and (nr.gate_result.decision or "").strip().lower() == "fail":
                node_arg = (
                    go_quote(node_display_name(run, node_id))
                    if lang == locale.ENGLISH
                    else node_display_name(run, node_id)
                )
                return False, locale.text(
                    lang,
                    "节点「%s」命令门禁退出非 0：%s",
                    "Node %s did not exit with code 0: %s",
                ) % (node_arg, trim_evo_text(nr.gate_result.reason, 80))
        return True, locale.text(
            lang, "命令/门禁退出码均为 0", "All commands and gates exited with code 0."
        )
    return False, locale.text(lang, "未知断言类型", "Unknown assertion type.")


def backtest_assertion(
    lang: str, a: EvoSOPAssertion, runs: list[Run]
) -> EvoAssertionBacktest:
    a = EvoSOPAssertion(**{f.name: getattr(a, f.name) for f in a.__dataclass_fields__.values()})
    a.enabled = True
    try:
        a = validate_sop_assertion(a)
    except ValueError:
        pass
    bt = EvoAssertionBacktest(
        assertion=localize_default_assertion_name(lang, a),
        expression=format_assertion_expression(a),
        all_passed=True,
    )
    clean: list[Run] = []
    for r in runs or []:
        if is_evolution_replay(r.execution_context) or RunScore(r) != 2:
            continue
        if a.sample_run_id != "" and r.id != a.sample_run_id:
            continue
        clean.append(r)
        if len(clean) >= 5:
            break
    if not clean:
        bt.all_passed = True
        return bt
    for r in clean:
        bt.tested_runs += 1
        ok, detail = eval_one_assertion(lang, r, a)
        if ok:
            bt.passed_runs += 1
        else:
            bt.all_passed = False
            if len(bt.details) < 3:
                bt.details.append(f"{short_run_tag(r.id)}: {detail}")
    return bt


def diagnose_unsatisfiable_assertions(
    assertions: list[EvoSOPAssertion], runs: list[Run]
) -> str:
    active = active_sop_assertions(assertions)
    if not active:
        return ""
    for a in active:
        if (a.sample_run_id or "").strip() != "":
            continue
        bt = backtest_assertion(locale.CHINESE, a, runs)
        if bt.tested_runs > 0 and bt.passed_runs == 0:
            label = first_text(a.name, bt.expression, a.kind)
            return (
                f"结果验收规则「{label}」在最近 {bt.tested_runs} 次历史成功运行上均未通过"
                f"（0/{bt.tested_runs}），已暂停后台自动优化，请先调整结果验收规则"
            )
    return ""


def suggest_assertions_from_runs(runs: list[Run]) -> list[EvoSOPAssertion]:
    clean: list[Run] = []
    for r in runs or []:
        if is_evolution_replay(r.execution_context) or RunScore(r) != 2:
            continue
        clean.append(r)
        if len(clean) >= 5:
            break
    if not clean:
        return []
    first_set: dict[str, bool] = {}
    common_names: list[str] = []
    for art in clean[0].artifacts or []:
        name = canonical_artifact_name(art)
        if name != "" and not first_set.get(name):
            first_set[name] = True
            common_names.append(name)
    common_names.sort()
    out: list[EvoSOPAssertion] = []
    for name in common_names:
        all_have = True
        json_key_sets: list[dict[str, bool]] = []
        is_json = name.lower().endswith(".json")
        for r in clean:
            art, ok = find_run_artifact(r, name)
            if not ok:
                all_have = False
                break
            if is_json:
                val, err = parse_json_payload(art.content)
                if err is None and isinstance(val, dict):
                    json_key_sets.append({str(k): True for k in val})
        if not all_have:
            continue
        if is_json and len(json_key_sets) == len(clean):
            common_keys = intersect_key_sets(json_key_sets)
            if len(common_keys) > 6:
                common_keys = common_keys[:6]
            try:
                a = validate_sop_assertion(
                    EvoSOPAssertion(
                        kind=EvoAssertJSONValid,
                        enabled=True,
                        path=name,
                        required_fields=common_keys,
                        name=f"必须产出合法 {name}",
                    )
                )
                out.append(a)
            except ValueError:
                pass
        else:
            try:
                a = validate_sop_assertion(
                    EvoSOPAssertion(
                        kind=EvoAssertArtifactExists,
                        enabled=True,
                        path=name,
                        name=f"必须产出 {name}",
                    )
                )
                out.append(a)
            except ValueError:
                pass
        if len(out) >= 3:
            break
    if len(out) < 3:
        has_gate = False
        for r in clean:
            for nr in (r.nodes or {}).values():
                if nr is not None and nr.gate_result is not None:
                    has_gate = True
                    break
            if has_gate:
                break
        if has_gate:
            try:
                out.append(
                    validate_sop_assertion(
                        EvoSOPAssertion(
                            kind=EvoAssertGateVerdict,
                            enabled=True,
                            expected_value="pass",
                            name="所有门禁验收必须通过",
                        )
                    )
                )
            except ValueError:
                pass
    return out


def parse_assertion_from_sentence(sentence: str, sample_runs: list[Run]) -> list[EvoSOPAssertion]:
    text = (sentence or "").strip()
    if text == "":
        return []
    out: list[EvoSOPAssertion] = []

    file_path = ""
    m = re_file_name_token.search(text)
    if m:
        file_path = m.group(1).strip()
    sample_run_id = ""
    m = re_run_id_token.search(text)
    if m:
        sample_run_id = m.group(1).strip()
    lower = text.lower()

    if "退出码" in text or "exit code" in lower or "exit_code" in lower:
        try:
            out.append(
                validate_sop_assertion(
                    EvoSOPAssertion(
                        kind=EvoAssertCommandExit,
                        enabled=True,
                        expected_value="0",
                        prompt=text,
                    )
                )
            )
        except ValueError:
            pass
    elif "门禁" in text and ("通过" in text or "pass" in lower):
        try:
            out.append(
                validate_sop_assertion(
                    EvoSOPAssertion(
                        kind=EvoAssertGateVerdict,
                        enabled=True,
                        expected_value="pass",
                        prompt=text,
                    )
                )
            )
        except ValueError:
            pass

    m = re_field_allowed.search(text)
    if m:
        field = m.group(1).strip()
        vals = split_enum_tokens(m.group(2))
        if field != "" and len(vals) >= 2:
            target_path = file_path or infer_default_json_artifact(sample_runs)
            try:
                out.append(
                    validate_sop_assertion(
                        EvoSOPAssertion(
                            kind=EvoAssertJSONField,
                            enabled=True,
                            path=target_path,
                            field_path=field,
                            allowed_values=vals,
                            sample_run_id=sample_run_id,
                            prompt=text,
                        )
                    )
                )
            except ValueError:
                pass

    if len(out) == 0:
        m = re_field_equals.search(text)
        if m:
            field = m.group(1).strip()
            val = m.group(2).strip()
            if field != "" and val != "" and field.lower() != "exit_code":
                target_path = file_path or infer_default_json_artifact(sample_runs)
                try:
                    out.append(
                        validate_sop_assertion(
                            EvoSOPAssertion(
                                kind=EvoAssertJSONField,
                                enabled=True,
                                path=target_path,
                                field_path=field,
                                expected_value=val,
                                sample_run_id=sample_run_id,
                                prompt=text,
                            )
                        )
                    )
                except ValueError:
                    pass

    if file_path != "" and file_path.lower().endswith(".json"):
        req_fields: list[str] = []
        m = re_required_fields.search(text)
        if m:
            req_fields = split_field_tokens(m.group(1))
        if req_fields or "json" in lower or len(out) == 0:
            try:
                out.append(
                    validate_sop_assertion(
                        EvoSOPAssertion(
                            kind=EvoAssertJSONValid,
                            enabled=True,
                            path=file_path,
                            required_fields=req_fields,
                            prompt=text,
                        )
                    )
                )
            except ValueError:
                pass
    elif file_path != "" and len(out) == 0:
        try:
            out.append(
                validate_sop_assertion(
                    EvoSOPAssertion(
                        kind=EvoAssertArtifactExists,
                        enabled=True,
                        path=file_path,
                        prompt=text,
                    )
                )
            )
        except ValueError:
            pass

    if len(out) == 0:
        kws: list[str] = []
        for m in re_contains_quoted.finditer(text):
            if len(kws) >= 6:
                break
            kw = m.group(1).strip()
            if kw != "":
                kws.append(kw)
        if not kws:
            cleaned = text
            cleaned = cleaned.removeprefix("必须包含")
            cleaned = cleaned.removeprefix("包含")
            cleaned = cleaned.strip()
            if cleaned != "":
                kws = [cleaned]
        if kws:
            try:
                out.append(
                    validate_sop_assertion(
                        EvoSOPAssertion(
                            kind=EvoAssertOutputRegex,
                            enabled=True,
                            path=file_path,
                            contains=kws,
                            prompt=text,
                        )
                    )
                )
            except ValueError:
                pass
    return dedupe_assertions(out)


_ASSERTION_GEN_ZH = (
    "你是慧核结果验收规则编译器。请把用户的一句话验收要求转换为 1 到 3 条确定性规则 JSON（禁止输出多余解释）。\n"
    "支持的 kind：\n"
    '- artifact_exists: {"kind":"artifact_exists","name":"...","path":"文件名"}\n'
    '- json_valid: {"kind":"json_valid","name":"...","path":"文件名(可空)","requiredFields":["field1","field2"]}\n'
    '- json_field: {"kind":"json_field","name":"...","path":"文件名(可空)","fieldPath":"route","allowedValues":["a","b"],"expectedValue":"","regex":""}\n'
    '- output_regex: {"kind":"output_regex","name":"...","path":"文件名(可空)","contains":["关键字"],"regex":""}\n'
    '- gate_verdict: {"kind":"gate_verdict","name":"...","expectedValue":"pass"}\n'
    '- command_exit: {"kind":"command_exit","name":"...","expectedValue":"0"}\n'
    '输出格式严格为 JSON 对象：{"assertions":[...]}'
)
_ASSERTION_GEN_EN = (
    "Compile the HHCortex acceptance request into one to three deterministic rules. "
    "Use English names and preserve exact filenames, fields, and values. "
    'Return only a JSON object {"assertions":[...]}.\n'
    "Supported rule examples:\n"
    '- {"kind":"artifact_exists","name":"...","path":"filename"}\n'
    '- {"kind":"json_valid","name":"...","path":"optional filename","requiredFields":["field1","field2"]}\n'
    '- {"kind":"json_field","name":"...","path":"optional filename","fieldPath":"route",'
    '"allowedValues":["a","b"],"expectedValue":"","regex":""}\n'
    '- {"kind":"output_regex","name":"...","path":"optional filename","contains":["keyword"],"regex":""}\n'
    '- {"kind":"gate_verdict","name":"...","expectedValue":"pass"}\n'
    '- {"kind":"command_exit","name":"...","expectedValue":"0"}'
)


def build_assertion_gen_prompt(
    lang: str, wf: Any, sentence: str, sample_runs: list[Run]
) -> tuple[str, str]:
    system = locale.text(lang, _ASSERTION_GEN_ZH, _ASSERTION_GEN_EN)
    parts: list[str] = []
    parts.append(locale.text(lang, "SOP 名称：", "LOOP name: "))
    parts.append(first_text(wf.name, wf.id))
    parts.append("\n")
    if sample_runs:
        names: dict[str, bool] = {}
        for r in sample_runs:
            for art in r.artifacts or []:
                n = canonical_artifact_name(art)
                if n != "":
                    names[n] = True
        if names:
            parts.append(locale.text(lang, "最近历史运行产物：", "Artifacts from recent runs: "))
            parts.append(", ".join(sorted(names.keys())))
            parts.append("\n")
    parts.append(locale.text(lang, "用户一句话验收要求：\n", "Acceptance request:\n"))
    parts.append((sentence or "").strip())
    return system, "".join(parts)


def parse_assertion_gen_response(raw: str, original_prompt: str) -> list[EvoSOPAssertion]:
    body = extract_json_object(raw)
    if body == "":
        return []
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return []
    if not isinstance(payload, dict):
        return []
    raw_assertions = payload.get("assertions")
    if raw_assertions is None:
        raw_assertions = []
    if not isinstance(raw_assertions, list):
        return []
    out: list[EvoSOPAssertion] = []
    for item in raw_assertions:
        try:
            a = EvoSOPAssertion.from_wire(item)
        except Exception:
            continue
        a.enabled = True
        if (a.prompt or "").strip() == "":
            a.prompt = (original_prompt or "").strip()
        try:
            out.append(validate_sop_assertion(a))
        except ValueError:
            pass
        if len(out) >= 4:
            break
    return dedupe_assertions(out)


def _posix_base(p: str) -> str:
    p = p.replace("\\", "/")
    return posixpath.basename(p)


def find_run_artifact(run: Run, want: str) -> tuple[Artifact, bool]:
    want = (want or "").strip()
    if want == "":
        return Artifact(), False
    want_lower = want.lower()
    want_base = _posix_base(want).lower()
    best_idx = -1
    best_attempt = -1
    for i, art in enumerate(run.artifacts or []):
        n_lower = (art.name or "").strip().lower()
        p_lower = (art.path or "").strip().lower()
        matched = (
            n_lower == want_lower
            or p_lower == want_lower
            or p_lower.endswith("/" + want_lower)
            or (
                want_base != ""
                and (_posix_base(p_lower) == want_base or _posix_base(n_lower) == want_base)
            )
        )
        if matched and (art.attempt or 0) >= best_attempt:
            best_idx = i
            best_attempt = art.attempt or 0
    if best_idx >= 0:
        return run.artifacts[best_idx], True
    return Artifact(), False


def load_assertion_text(lang: str, run: Run, file_path: str) -> tuple[str, str, bool]:
    file_path = (file_path or "").strip()
    if file_path != "":
        art, ok = find_run_artifact(run, file_path)
        if ok:
            return art.content, first_text(art.path, art.name, file_path), True
        return "", file_path, False
    sb: list[str] = []
    for node_id in sorted_run_node_ids(run):
        nr = (run.nodes or {}).get(node_id)
        if nr is not None and (nr.output or "").strip() != "":
            sb.append(nr.output)
    if sb:
        return "\n".join(sb), locale.text(lang, "节点输出", "Node output"), True
    if run.artifacts:
        last = run.artifacts[-1]
        return last.content, first_text(last.path, last.name), True
    return "", "运行输出", False


def parse_json_payload(raw: str) -> tuple[Any, Exception | None]:
    trimmed = (raw or "").strip()
    if trimmed == "":
        return None, ValueError("空内容")
    try:
        return json.loads(trimmed), None
    except (ValueError, TypeError):
        pass
    extracted = extract_json_object(trimmed)
    if extracted != "":
        try:
            return json.loads(extracted), None
        except (ValueError, TypeError):
            pass
    return None, ValueError("JSON 语法无效")


def lookup_json_path(root: Any, field_path: str) -> tuple[Any, bool]:
    path = (field_path or "").strip()
    path = path.removeprefix("$.")
    parts = path.split(".")
    cur: Any = root
    for p in parts:
        p = p.strip()
        if p == "":
            continue
        if not isinstance(cur, dict):
            return None, False
        if p not in cur:
            return None, False
        cur = cur[p]
    if cur is None:
        return None, False
    if isinstance(cur, str) and cur.strip() == "":
        return None, False
    return cur, True


def stringify_json_scalar(v: Any) -> str:
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v == float(int(v)):
            return str(int(v))
        return str(v)
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def canonical_artifact_name(art: Artifact) -> str:
    p = (art.path or "").strip()
    if p != "":
        return _posix_base(p)
    return (art.name or "").strip()


def intersect_key_sets(sets: list[dict[str, bool]]) -> list[str]:
    if not sets:
        return []
    out: list[str] = []
    for k in sets[0]:
        ok = True
        for i in range(1, len(sets)):
            if not sets[i].get(k):
                ok = False
                break
        if ok:
            out.append(k)
    out.sort()
    return out


def infer_default_json_artifact(runs: list[Run]) -> str:
    for r in runs or []:
        for art in r.artifacts or []:
            name = canonical_artifact_name(art)
            if name.lower().endswith(".json"):
                return name
    return ""


def split_enum_tokens(raw: str) -> list[str]:
    s = raw
    for old in ("、", "，", "/", "|", "或", "和", "[", "]", "（", "）", "“", "”", '"', "'"):
        s = s.replace(old, "," if old in ("、", "，", "/", "|", "或", "和") else "")
    out: list[str] = []
    seen: dict[str, bool] = {}
    for p in s.split(","):
        tok = p.strip()
        if tok == "" or len(tok) > 40 or seen.get(tok):
            continue
        seen[tok] = True
        out.append(tok)
    return out


def split_field_tokens(raw: str) -> list[str]:
    s = raw
    for old, new in (
        ("、", ","),
        ("，", ","),
        ("/", ","),
        ("和", ","),
        ("与", ","),
        ("及", ","),
        ("字段", ""),
    ):
        s = s.replace(old, new)
    out: list[str] = []
    seen: dict[str, bool] = {}
    for p in s.split(","):
        for sub in p.split():
            tok = sub.strip(".,;:`\"'()[]{}")
            if tok == "" or len(tok) > 48 or seen.get(tok):
                continue
            valid = True
            for ch in tok:
                if not (
                    ("a" <= ch <= "z")
                    or ("A" <= ch <= "Z")
                    or ("0" <= ch <= "9")
                    or ch in ("_", "-", ".")
                ):
                    valid = False
                    break
            if not valid or tok.lower().endswith(".json"):
                continue
            seen[tok] = True
            out.append(tok)
    return out


def deterministic_assertion_id(a: EvoSOPAssertion) -> str:
    digest = hashlib.sha256((a.kind + "|" + a.expression).encode("utf-8")).hexdigest()
    return "eva-" + digest[:10]


def dedupe_assertions(inp: list[EvoSOPAssertion]) -> list[EvoSOPAssertion]:
    seen: dict[str, bool] = {}
    out: list[EvoSOPAssertion] = []
    for a in inp:
        key = a.kind + "|" + a.expression
        if seen.get(key):
            continue
        seen[key] = True
        out.append(a)
    return out


def short_run_tag(run_id: str) -> str:
    if len(run_id) > 12:
        return run_id[-12:]
    return run_id


def sorted_run_node_ids(run: Run) -> list[str]:
    return sorted((run.nodes or {}).keys())


def node_display_name(run: Run, node_id: str) -> str:
    for n in run.workflow_snapshot.nodes or []:
        if n.id == node_id and (n.name or "").strip() != "":
            return n.name.strip()
    return node_id


ActiveSOPAssertions = active_sop_assertions
ValidSOPAssertionKind = valid_sop_assertion_kind
ValidateSOPAssertion = validate_sop_assertion
FormatAssertionExpression = format_assertion_expression
LocalizeDefaultAssertionName = localize_default_assertion_name
EvaluateRunAssertions = evaluate_run_assertions
EvaluateRunAssertionsForSource = evaluate_run_assertions_for_source
BacktestAssertion = backtest_assertion
DiagnoseUnsatisfiableAssertions = diagnose_unsatisfiable_assertions
SuggestAssertionsFromRuns = suggest_assertions_from_runs
ParseAssertionFromSentence = parse_assertion_from_sentence
BuildAssertionGenPrompt = build_assertion_gen_prompt
ParseAssertionGenResponse = parse_assertion_gen_response
stringifyJSONScalar = stringify_json_scalar
_ = cmp_to_key
_ = as_utc