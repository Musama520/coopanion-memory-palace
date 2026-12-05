"""Compare all input-token requests in two matched Phase 2 experiment arms."""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

if __package__:
    from .verify_source import sensitive_types, write_text
else:
    from verify_source import sensitive_types, write_text


METADATA_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:@-]{0,95}")
INPUT_ERRORS = (OSError, ValueError, RecursionError, OverflowError, RuntimeError)


def reject_json_constant(_value):
    raise ValueError("non-JSON constant")


def read_rows(path, label):
    with path.open(encoding="utf-8-sig") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line, parse_constant=reject_json_constant)
            except (ValueError, RecursionError):
                raise ValueError(f"{label} line {line_number}: invalid JSON") from None
            if not isinstance(row, dict):
                raise ValueError(f"{label} line {line_number}: expected a JSON object")
            yield line_number, row


def is_count(value):
    return type(value) is int and value >= 0


def safe_label(value):
    if METADATA_LABEL.fullmatch(value) and not sensitive_types(value):
        return value
    digest = hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()
    return f"<redacted:{digest}>"


def ensure_separate_outputs(outputs, inputs):
    """Stop resolved aliases, including hard links, before writing reports."""
    inputs = tuple(inputs)
    protected = {path.resolve() for path in inputs}
    existing_inputs = [path for path in inputs if path.exists()]
    for output in outputs:
        resolved = output.resolve()
        if (output.is_symlink() or resolved in protected or
                (output.exists() and any(output.samefile(path) for path in existing_inputs))):
            raise ValueError("report output conflicts with an input or is a symbolic link")
        protected.add(resolved)


def read_arm(path, arm):
    records = {}
    for line_number, row in read_rows(path, arm):
        location = f"{arm} line {line_number}"
        query_id, model = row.get("query_id"), row.get("model")
        if not all(isinstance(value, str) and value.strip() for value in (query_id, model)):
            raise ValueError(f"{location}: query_id and model must be nonempty strings")
        if query_id in records:
            raise ValueError(f"{location}: duplicate query_id")
        if row.get("arm") != arm:
            raise ValueError(f"{location}: unexpected arm")
        requests = row.get("requests")
        if not isinstance(requests, list) or any(
            not isinstance(request, dict) or not is_count(request.get("input_tokens"))
            for request in requests
        ):
            raise ValueError(f"{location}: requests must contain nonnegative integer input_tokens")
        total = sum(request["input_tokens"] for request in requests)
        if "total_input_tokens" in row and (
            not is_count(row["total_input_tokens"]) or row["total_input_tokens"] != total
        ):
            raise ValueError(f"{location}: total_input_tokens does not match summed requests")

        record = {"model": model, "input_tokens": total, "requests": len(requests)}
        for key in ("pruned_records", "injected_chars", "overlap_with_recent_window"):
            value = row.get(key, 0)
            if not is_count(value):
                raise ValueError(f"{location}: {key} must be a nonnegative integer")
            record[key] = value
        for key in ("hook_applied", "native_history_mutated", "recall_hit"):
            if key in row and type(row[key]) is not bool:
                raise ValueError(f"{location}: {key} must be a boolean")
        record.update(hook_applied=row.get("hook_applied", False),
                      native_history_mutated=row.get("native_history_mutated", False),
                      recall_hit=row.get("recall_hit"))
        records[query_id] = record
    return records


def savings_percent(delta, baseline):
    return round(100 * delta / baseline, 2) if baseline else 0.0


def compare_usage(baseline_path, rag_path, *, max_chars=1500):
    """Return comparison metrics without writing any files."""
    if not is_count(max_chars):
        raise ValueError("max_chars must be a nonnegative integer")
    baseline = read_arm(baseline_path, "baseline")
    rag = read_arm(rag_path, "rag")
    if baseline.keys() != rag.keys():
        raise ValueError("baseline and rag must contain the same query IDs")

    per_question = []
    for query_id in sorted(baseline):
        before, after = baseline[query_id], rag[query_id]
        if before["model"] != after["model"]:
            raise ValueError("model mismatch for a matched query ID")
        delta = before["input_tokens"] - after["input_tokens"]
        per_question.append({
            "query_id": safe_label(query_id),
            "model": safe_label(before["model"]),
            "baseline_input_tokens": before["input_tokens"],
            "rag_input_tokens": after["input_tokens"],
            "baseline_requests": before["requests"],
            "rag_requests": after["requests"],
            "delta_tokens": delta,
            "delta_pct": savings_percent(delta, before["input_tokens"]),
            "hook_applied": after["hook_applied"],
            "pruned_records": after["pruned_records"],
            "injected_chars": max(before["injected_chars"], after["injected_chars"]),
            "overlap_with_recent_window": before["overlap_with_recent_window"] + after["overlap_with_recent_window"],
            "native_history_mutated": before["native_history_mutated"] or after["native_history_mutated"],
            "baseline_recall_hit": before["recall_hit"],
            "rag_recall_hit": after["recall_hit"],
        })

    baseline_tokens = sum(row["baseline_input_tokens"] for row in per_question)
    rag_tokens = sum(row["rag_input_tokens"] for row in per_question)
    delta = baseline_tokens - rag_tokens
    report = {
        "question_count": len(per_question),
        "models": sorted({row["model"] for row in per_question}),
        "baseline_total_input_tokens": baseline_tokens,
        "rag_total_input_tokens": rag_tokens,
        "baseline_total_requests": sum(row["baseline_requests"] for row in per_question),
        "rag_total_requests": sum(row["rag_requests"] for row in per_question),
        "net_savings_tokens": delta,
        "savings_pct": savings_percent(delta, baseline_tokens),
        "positive_savings": delta > 0,
        "hook_applied_count": sum(row["hook_applied"] for row in per_question),
        "total_pruned_records": sum(row["pruned_records"] for row in per_question),
        "max_injected_chars": max((row["injected_chars"] for row in per_question), default=0),
        "recent_overlap_total": sum(row["overlap_with_recent_window"] for row in per_question),
        "native_history_mutated_any": any(row["native_history_mutated"] for row in per_question),
        "per_question": per_question,
    }
    for arm, records in (("baseline", baseline), ("rag", rag)):
        outcomes = [record["recall_hit"] for record in records.values() if record["recall_hit"] is not None]
        if outcomes:
            report[f"{arm}_recall_hits"] = sum(outcomes)
            report[f"{arm}_recall_total"] = len(outcomes)
    report["passed"] = (report["positive_savings"] and report["recent_overlap_total"] == 0
                        and not report["native_history_mutated_any"] and report["max_injected_chars"] <= max_chars)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--rag", required=True, type=Path)
    parser.add_argument("--require-positive-savings", action="store_true")
    parser.add_argument("--max-chars", type=int, default=1500)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.max_chars < 0:
        parser.error("--max-chars must be nonnegative")
    out = args.out or args.rag.parent / "ab-comparison.json"

    try:
        ensure_separate_outputs((out,), (args.baseline, args.rag))
        report = compare_usage(args.baseline, args.rag, max_chars=args.max_chars)
        out.parent.mkdir(parents=True, exist_ok=True)
        write_text(out, (json.dumps(report, indent=2, allow_nan=False) + "\n",))
    except (UnicodeError, OSError, RecursionError, OverflowError, RuntimeError):
        parser.exit(2, "compare_usage: unable to read inputs or write the report\n")
    except ValueError as exc:
        parser.exit(2, f"compare_usage: {exc}\n")

    summary = {key: value for key, value in report.items() if key not in ("per_question", "models")}
    print(json.dumps(summary, separators=(",", ":"), allow_nan=False))
    return int(args.require_positive_savings and not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
