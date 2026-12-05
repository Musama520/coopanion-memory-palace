"""Verify Phase 2 artifacts and write metadata-only acceptance reports."""

import argparse
import json
import math
import re
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

if __package__:
    from .compare_usage import (
        INPUT_ERRORS, compare_usage, ensure_separate_outputs, is_count, read_rows, reject_json_constant,
    )
    from .verify_source import sensitive_types, write_text
else:
    from compare_usage import (
        INPUT_ERRORS, compare_usage, ensure_separate_outputs, is_count, read_rows, reject_json_constant,
    )
    from verify_source import sensitive_types, write_text


NOISE_TYPES = {
    "reasoning", "reasoning_content", "thinking", "function_call", "function_call_output",
    "tool", "tool_use", "tool_call", "tool_calls", "tool_result", "tool_output", "external_event_frame",
}
NOISE_KEYS = NOISE_TYPES - {"tool", "thinking"}
SECRET_FIELDS = {"apikey", "xapikey", "privatekey", "clientsecret", "accesstoken", "refreshtoken"}
REDACTED_VALUE = re.compile(r"\[REDACTED:[a-z_]+\]", re.IGNORECASE)
LABELED_KEY = re.compile(
    r"\b(?:[\w-]+[_-])?(?:api[ _-]?key|private[ _-]?key)[\"']?\s*[:=]\s*"
    r"[\"']?(?P<value>\[REDACTED:[a-z_]+\]|[A-Za-z0-9_+./=-]{8,})",
    re.IGNORECASE,
)
OBJECT_START = re.compile(r"\{")
DECODER = json.JSONDecoder(parse_constant=reject_json_constant)
CASE_IDS = tuple(f"C{number:02d}" for number in range(1, 11))
BLIND_MAX_CHARS = 1500
BLIND_MAX_P95_MS = 500.0
GATES = {
    "run_coverage_28": "扫描运行数符合预期",
    "zero_crash_scan": "扫描无崩溃",
    "source_prefix_preserved": "源文件前缀保持完整",
    "schema_enumerated": "已枚举事件、工具调用和转录结构",
    "skipped_log_present": "跳过记录日志存在",
    "corpus_counts_match": "语料记录数与规范化报告一致",
    "provenance_verified": "消息与分块的来源可追溯",
    "zero_tool_or_reasoning_noise": "无工具调用或推理 JSON 残留",
    "zero_plaintext_secrets": "无明文密钥残留",
    "blind_eval_passed": "盲测达到命中、拒答、预算和延迟要求",
    "ab_positive_token_savings": "A/B 总输入 Token 净节省为正",
    "ab_zero_recent_overlap": "A/B 注入与近期窗口零重叠",
    "ab_native_history_preserved": "A/B 原生历史保持完整",
    "ab_injection_budget_passed": "A/B 注入长度符合预算",
}


def json_object(path):
    with path.open(encoding="utf-8-sig") as stream:
        value = json.load(stream, parse_constant=reject_json_constant)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def load_evidence(label, load, errors, default):
    try:
        return load()
    except INPUT_ERRORS:
        errors[label] = "工件缺失、不可读取或格式无效"
        return default


def object_or_empty(value):
    return value if isinstance(value, dict) else {}


def count_or_none(value):
    return value if is_count(value) else None


def finite_measurement(value):
    if is_count(value):
        return value
    return value if type(value) is float and math.isfinite(value) and value >= 0 else None


def bool_or_none(value):
    return value if type(value) is bool else None


def embedded_objects(text):
    """Find JSON objects in dialogue text, including fenced payloads."""
    position = 0
    while match := OBJECT_START.search(text, position):
        try:
            obj, position = DECODER.raw_decode(text, match.start())
        except (ValueError, RecursionError):
            position = match.end()
        else:
            yield obj


def contamination(row):
    """Return only whether this row contains a credential or structural noise."""
    secret = noise = False
    pending = [row]
    while pending and not (secret and noise):
        value = pending.pop()
        if isinstance(value, dict):
            noise |= bool(NOISE_KEYS.intersection(value) or (
                "tool" in value and {"args", "arguments", "receipt"}.intersection(value)
            ))
            noise |= any(
                isinstance(value.get(key), str) and value[key].casefold() in NOISE_TYPES
                for key in ("type", "kind", "role", "speaker_role")
            )
            for key, child in value.items():
                secret |= bool(sensitive_types(key))
                if re.sub(r"[^a-z]", "", key.casefold()) in SECRET_FIELDS and isinstance(child, str):
                    secret |= bool(child.strip()) and REDACTED_VALUE.fullmatch(child.strip()) is None
                pending.append(child)
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str):
            if not secret:
                secret = bool(sensitive_types(value)) or any(
                    REDACTED_VALUE.fullmatch(match["value"]) is None for match in LABELED_KEY.finditer(value)
                )
            pending.extend(embedded_objects(value))
    return secret, noise


def source_coordinates(row):
    """Use the same source-reference fields as the corpus builder."""
    if not isinstance(row, dict):
        return None
    ids = tuple(row.get(key) for key in ("msg_uid", "run_id", "source_file"))
    line, call_id = row.get("source_line"), row.get("call_id")
    if (not all(isinstance(value, str) and value.strip() for value in ids)
            or not is_count(line) or line == 0
            or (call_id is not None and not isinstance(call_id, str))):
        return None
    return (*ids, line, call_id)


def scan_corpus(messages_path, chunks_path):
    messages = {}
    counts = {}
    for name, path in (("message", messages_path), ("chunk", chunks_path)):
        total = missing = secrets = noise = 0
        for _, row in read_rows(path, name):
            total += 1
            secret_hit, noise_hit = contamination(row)
            secrets += secret_hit
            noise += noise_hit
            if name == "message":
                coordinates = source_coordinates(row)
                if coordinates is None or coordinates[0] in messages:
                    missing += 1
                else:
                    messages[coordinates[0]] = coordinates
            else:
                ids, refs = row.get("msg_uids"), row.get("source_refs")
                if (not isinstance(ids, list) or not ids or not isinstance(refs, list)
                        or len(ids) != len(refs) or any(
                            not isinstance(uid, str) or uid not in messages or source_coordinates(ref) != messages[uid]
                            for uid, ref in zip(ids, refs)
                        )):
                    missing += 1
        counts[f"{name}_count"] = total
        counts[f"{name}s_missing_provenance"] = missing
        counts[f"{name}s_with_plaintext_secrets"] = secrets
        counts[f"{name}s_with_tool_or_reasoning_noise"] = noise
    return counts


EVAL_COUNTS = (
    "total_questions", "positive_count", "positive_hit_at_3", "negative_count", "negative_refused",
    "false_positives", "max_injection_chars", "llm_api_calls", "embedding_api_calls",
)


def eval_metrics(score, max_chars, max_p95_ms):
    metrics = {key: count_or_none(score.get(key)) for key in EVAL_COUNTS}
    for percentile in ("p50", "p95", "max"):
        key = f"latency_ms_{percentile}"
        metrics[key] = finite_measurement(score.get(key))
    metrics["reported_passed"] = bool_or_none(score.get("passed"))
    details = score.get("details")
    case_rows = {}
    for detail in details if isinstance(details, list) else ():
        detail = object_or_empty(detail)
        case_id = detail.get("query_id")
        if isinstance(case_id, str) and case_id in CASE_IDS:
            case_rows[case_id] = detail
    metrics["details"] = []
    for case_id in CASE_IDS:
        detail = case_rows.get(case_id, {})
        metrics["details"].append({
            "query_id": case_id,
            **{key: bool_or_none(detail.get(key)) for key in (
                "expected_accept", "accepted", "hit_at_3", "refusal_passed", "false_positive",
            )},
            "matching_rank": count_or_none(detail.get("matching_rank")),
            "injection_chars": count_or_none(detail.get("injection_chars")),
            "latency_ms": finite_measurement(detail.get("latency_ms")),
        })
    metrics["passed"] = (
        metrics["reported_passed"] is True and metrics["positive_count"] == 8
        and metrics["positive_hit_at_3"] in (7, 8)
        and metrics["negative_count"] == metrics["negative_refused"] == 2
        and ("total_questions" not in score or metrics["total_questions"] == len(CASE_IDS))
        and metrics["false_positives"] == metrics["llm_api_calls"] == metrics["embedding_api_calls"] == 0
        and metrics["max_injection_chars"] is not None and metrics["max_injection_chars"] <= max_chars
        and metrics["latency_ms_p95"] is not None and metrics["latency_ms_p95"] <= max_p95_ms
    )
    return metrics


def acceptance_report(audit_path, corpus_path, eval_path, ab_path, *, expect_runs, max_chars, max_p95_ms):
    audit_dir = audit_path.parent
    blind_max_chars = min(max_chars, BLIND_MAX_CHARS)
    blind_max_p95_ms = min(max_p95_ms, BLIND_MAX_P95_MS)
    errors = {}
    audit = load_evidence("scan-report.json", lambda: json_object(audit_path), errors, {})
    schema = load_evidence("schema-enum.json", lambda: json_object(audit_dir / "schema-enum.json"), errors, {})
    normalization = load_evidence("normalization-report.json",
                                  lambda: json_object(audit_dir / "normalization-report.json"), errors, {})
    corpus = load_evidence("corpus", lambda: scan_corpus(corpus_path / "messages.jsonl",
                                                        corpus_path / "chunks" / "chunks.jsonl"), errors, {})
    score = load_evidence("score-report.json", lambda: json_object(eval_path), errors, {})
    evaluation = eval_metrics(score, blind_max_chars, blind_max_p95_ms)
    ab = load_evidence("ab", lambda: compare_usage(ab_path / "baseline.jsonl", ab_path / "rag.jsonl",
                                                   max_chars=max_chars), errors, {})
    config_path = ab_path.parent / "config" / "hook-settings.json"
    config_present = config_path.is_file()
    settings = load_evidence("hook-settings.json", lambda: json_object(config_path), errors, {}) if config_present else {}
    enabled = bool_or_none(settings.get("enabled"))

    audit_metrics = {
        "run_count": count_or_none(audit.get("run_count")),
        "run_count_matches_expectation": bool_or_none(audit.get("run_count_matches_expectation")),
        "total_lines_scanned": count_or_none(audit.get("total_lines_scanned")),
        "source_read_errors": count_or_none(audit.get("source_read_errors")),
        "zero_crash": bool_or_none(audit.get("zero_crash")),
        "source_prefix_ok": bool_or_none(object_or_empty(audit.get("source_prefix_verification")).get("ok")),
        "skipped_log_present": (audit_dir / "skipped.log").is_file(),
    }
    corpus.update({"reported_message_count": count_or_none(normalization.get("message_count")),
                   "reported_chunk_count": count_or_none(normalization.get("chunk_count")),
                   "reported_provenance_verified": bool_or_none(normalization.get("provenance_verified"))})
    count_matches = all(corpus.get(f"{name}_count") is not None
                        and corpus[f"{name}_count"] == corpus[f"reported_{name}_count"]
                        for name in ("message", "chunk"))
    conditions = {
        "run_coverage_28": (audit_metrics["run_count"] == expect_runs
                            and audit_metrics["run_count_matches_expectation"] is True),
        "zero_crash_scan": audit_metrics["zero_crash"] is True,
        "source_prefix_preserved": audit_metrics["source_prefix_ok"] is True,
        "schema_enumerated": all(isinstance(schema.get(key), (dict, list))
                                 for key in ("events", "toolcalls", "transcript")),
        "skipped_log_present": audit_metrics["skipped_log_present"],
        "corpus_counts_match": count_matches,
        "provenance_verified": (corpus["reported_provenance_verified"] is True
                                and corpus.get("messages_missing_provenance") == 0
                                and corpus.get("chunks_missing_provenance") == 0),
        "zero_tool_or_reasoning_noise": (corpus.get("messages_with_tool_or_reasoning_noise") == 0
                                         and corpus.get("chunks_with_tool_or_reasoning_noise") == 0),
        "zero_plaintext_secrets": (corpus.get("messages_with_plaintext_secrets") == 0
                                   and corpus.get("chunks_with_plaintext_secrets") == 0),
        "blind_eval_passed": evaluation["passed"],
        "ab_positive_token_savings": ab.get("positive_savings") is True,
        "ab_zero_recent_overlap": ab.get("recent_overlap_total") == 0,
        "ab_native_history_preserved": ab.get("native_history_mutated_any") is False,
        "ab_injection_budget_passed": "max_injected_chars" in ab and ab["max_injected_chars"] <= max_chars,
    }
    return {
        "overall_passed": all(conditions.values()),
        "gates": {key: {"passed": conditions[key], "description": label} for key, label in GATES.items()},
        "limits": {"expect_runs": expect_runs, "max_chars": max_chars,
                   "blind_max_chars": blind_max_chars, "blind_max_p95_ms": blind_max_p95_ms},
        "audit": audit_metrics,
        "corpus": corpus,
        "blind_eval": evaluation,
        "ab": ab,
        "hook_switch": {"present": config_present, "valid": enabled is not None, "enabled": enabled},
        "evidence_errors": errors,
    }


def report_markdown(report):
    def display(value):
        if type(value) is bool:
            return "是" if value else "否"
        return "—" if value is None else str(value)

    def table_row(*values):
        return "| " + " | ".join(map(display, values)) + " |"

    def status(passed):
        return "通过" if passed else "未通过"

    lines = ["# Memory-Palace-Lite Phase 2 验收报告", "",
             f"**总体结果：{status(report['overall_passed'])}**", "", "## 完成标准", "",
             "| 检查项 | 标准 | 结果 |", "| --- | --- | --- |"]
    for name, gate in report["gates"].items():
        lines.append(table_row(f"`{name}`", gate["description"], status(gate["passed"])))

    audit, corpus, evaluation, ab = (report[key] for key in ("audit", "corpus", "blind_eval", "ab"))
    limits, switch = report["limits"], report["hook_switch"]
    lines.extend(["", "## 扫描与语料", "", "| 指标 | 实测值 | 预期值 |", "| --- | ---: | ---: |",
                  table_row("扫描运行数", audit["run_count"], limits["expect_runs"]),
                  table_row("扫描行数", audit["total_lines_scanned"], None),
                  table_row("来源读取错误数", audit["source_read_errors"], None),
                  table_row("消息数", corpus.get("message_count"), corpus["reported_message_count"]),
                  table_row("分块数", corpus.get("chunk_count"), corpus["reported_chunk_count"])])
    for name, label in (("messages", "消息"), ("chunks", "分块")):
        for key, description in (("missing_provenance", "来源有误的"),
                                 ("with_plaintext_secrets", "含明文密钥的"),
                                 ("with_tool_or_reasoning_noise", "含工具或推理 JSON 的")):
            lines.append(table_row(f"{description}{label}数", corpus.get(f"{name}_{key}"), 0))
    lines.extend(["", f"独立 Hook 开关配置存在：{display(switch['present'])}，"
                  f"配置有效：{display(switch['valid'])}，当前启用：{display(switch['enabled'])}。",
                  "", "## 盲测 C01–C10", "",
                  "| 指标 | 实测值 | 验收要求 |", "| --- | ---: | ---: |",
                  table_row("Hit@3", evaluation["positive_hit_at_3"], "≥ 7 / 8"),
                  table_row("负例拒答", evaluation["negative_refused"], "2 / 2"),
                  table_row("误触发数", evaluation["false_positives"], 0),
                  table_row("最大注入字符数", evaluation["max_injection_chars"], f"≤ {limits['blind_max_chars']}"),
                  table_row("P95 延迟（ms）", evaluation["latency_ms_p95"], f"≤ {limits['blind_max_p95_ms']:g}"),
                  table_row("LLM API 调用数", evaluation["llm_api_calls"], 0),
                  table_row("Embedding API 调用数", evaluation["embedding_api_calls"], 0), "",
                  "| 用例 | 预期接受 | 实际接受 | Hit@3 | 命中名次 | 拒答达标 | 注入字符 | 延迟（ms） |",
                  "| --- | --- | --- | --- | ---: | --- | ---: | ---: |"])
    for detail in evaluation["details"]:
        lines.append(table_row(*(detail[key] for key in (
            "query_id", "expected_accept", "accepted", "hit_at_3", "matching_rank", "refusal_passed",
            "injection_chars", "latency_ms",
        ))))

    savings = ab.get("savings_pct")
    lines.extend(["", "## Baseline 与 Treatment（RAG）用量对比", "",
                  "| 指标 | Baseline | Treatment（RAG） | 净节省 | 节省率 |",
                  "| --- | ---: | ---: | ---: | ---: |",
                  table_row("总输入 Token（`input_tokens`）", ab.get("baseline_total_input_tokens"),
                            ab.get("rag_total_input_tokens"), ab.get("net_savings_tokens"),
                            f"{savings:.2f}%" if savings is not None else None),
                  table_row("请求次数", ab.get("baseline_total_requests"), ab.get("rag_total_requests"), None, None),
                  "", "| A/B 核验指标 | 实测值 |", "| --- | ---: |",
                  table_row("配对问题数", ab.get("question_count")),
                  table_row("应用 Hook 的问题数", ab.get("hook_applied_count")),
                  table_row("移除的记录数", ab.get("total_pruned_records")),
                  table_row("近期窗口重叠总数", ab.get("recent_overlap_total")),
                  table_row("原生历史发生修改", ab.get("native_history_mutated_any")),
                  table_row("最大注入字符数", ab.get("max_injected_chars"))])
    if report["evidence_errors"]:
        lines.extend(["", "## 工件读取情况", ""])
        lines.extend(f"- `{name}`：{error}。" for name, error in report["evidence_errors"].items())
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("audit", "corpus", "eval", "ab"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--expect-runs", type=int, default=28)
    parser.add_argument("--max-chars", type=int, default=BLIND_MAX_CHARS,
                        help="A/B injection limit, also caps the blind eval budget when below 1500")
    parser.add_argument("--max-p95-ms", type=float, default=BLIND_MAX_P95_MS,
                        help="blind eval p95 limit, capped at 500 ms")
    args = parser.parse_args(argv)
    if args.expect_runs < 0 or args.max_chars < 0 or finite_measurement(args.max_p95_ms) is None:
        parser.error("acceptance limits must be finite and nonnegative")

    out_dir = args.out_dir or args.ab.parent
    json_path = out_dir / "phase2-acceptance-report.json"
    markdown_path = out_dir / "phase2-acceptance-report.md"
    audit_dir = args.audit.parent
    inputs = (args.audit, audit_dir / "schema-enum.json", audit_dir / "skipped.log",
              audit_dir / "normalization-report.json", args.corpus / "messages.jsonl",
              args.corpus / "chunks" / "chunks.jsonl", args.eval, args.ab / "baseline.jsonl",
              args.ab / "rag.jsonl", args.ab / "ab-comparison.json", args.ab.parent / "config" / "hook-settings.json")
    try:
        ensure_separate_outputs((json_path, markdown_path), inputs)
        report = acceptance_report(args.audit, args.corpus, args.eval, args.ab, expect_runs=args.expect_runs,
                                   max_chars=args.max_chars, max_p95_ms=args.max_p95_ms)
        structured = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        markdown = report_markdown(report)
        out_dir.mkdir(parents=True, exist_ok=True)
        write_text(markdown_path, (markdown,))
        write_text(json_path, (structured,))
    except INPUT_ERRORS:
        parser.exit(2, "final_acceptance: unable to read inputs or write separate reports\n")

    print(json.dumps({"overall_passed": report["overall_passed"],
                      "failed_gates": [key for key, gate in report["gates"].items() if not gate["passed"]]}))
    return int(not report["overall_passed"])


if __name__ == "__main__":
    raise SystemExit(main())
