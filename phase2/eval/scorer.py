"""Score saved blind predictions against separately supplied private gold."""

import json
import math
from pathlib import Path
from statistics import median

from . import by_query_id, read_jsonl


CRITERIA = ("expected_memory_ids", "expected_chunk_ids", "expected_msg_uids",
            "expected_source_files", "expected_evidence_any", "expected_evidence_all")


def _matches(hit: dict, criteria: dict[str, set[str]]) -> bool:
    paths = set()
    for ref in hit.get("source_refs", []):
        path = ref["source_file"].replace("\\", "/")
        paths.update((path, f"{path}:{ref['source_line']}"))

    identifiers = {
        "expected_memory_ids": {hit.get("memory_id")},
        "expected_chunk_ids": {hit.get("chunk_id")},
        "expected_msg_uids": set(hit.get("msg_uids", [])),
        "expected_source_files": paths,
    }
    text = hit.get("content", "").casefold()
    if not all(phrase.casefold() in text for phrase in criteria["expected_evidence_all"]):
        return False
    if any(criteria[key] for key in identifiers):
        return any(criteria[key] & values for key, values in identifiers.items())
    if criteria["expected_evidence_any"]:
        return any(phrase.casefold() in text for phrase in criteria["expected_evidence_any"])
    return bool(criteria["expected_evidence_all"])


def _nonnegative_int(row: dict, key: str) -> int:
    value = row.get(key)
    if type(value) is not int or value < 0:
        raise ValueError(f"{key} must be a nonnegative integer")
    return value


def score_eval(pred: Path, gold: Path, out: Path, *, max_chars: int = 1500,
               max_p95_ms: float = 500.0) -> dict:
    if max_chars < 0 or not math.isfinite(max_p95_ms) or max_p95_ms < 0:
        raise ValueError("scoring limits must be finite and nonnegative")
    predictions = by_query_id(read_jsonl(pred))
    expectations = by_query_id(read_jsonl(gold))
    if predictions.keys() != expectations.keys():
        raise ValueError("predictions and gold must contain the same query IDs")
    if out.resolve() in {pred.resolve(), gold.resolve()}:
        raise ValueError("the score report must be separate from its inputs")

    details = []
    latencies = []
    injection_max = llm_calls = embedding_calls = 0
    positive_count = positive_hits = negative_refused = false_positives = 0
    for query_id, expected in expectations.items():
        row = predictions[query_id]
        accepted, expected_accept = row.get("accepted"), expected.get("expected_accept")
        if type(accepted) is not bool or type(expected_accept) is not bool:
            raise ValueError("accepted and expected_accept must be booleans")
        injection_chars = _nonnegative_int(row, "injection_chars")
        injection_max = max(injection_max, injection_chars)
        llm_calls += _nonnegative_int(row, "llm_api_calls")
        embedding_calls += _nonnegative_int(row, "embedding_api_calls")
        latency = row.get("latency_ms")
        if type(latency) not in (int, float) or not math.isfinite(latency) or latency < 0:
            raise ValueError("latency_ms must be finite and nonnegative")
        latencies.append(float(latency))
        detail = {"query_id": query_id, "category": expected.get("category"),
                  "expected_accept": expected_accept, "accepted": accepted,
                  "injection_chars": injection_chars, "latency_ms": latency}

        if expected_accept:
            positive_count += 1
            criteria = {}
            for key in CRITERIA:
                values = expected.get(key, [])
                if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                    raise ValueError(f"{key} must be a list of nonempty strings")
                criteria[key] = set(values)
            criteria["expected_source_files"] = {path.replace("\\", "/")
                                                 for path in criteria["expected_source_files"]}
            matching_rank = None
            if accepted:
                for rank in range(1, 4):
                    hit = row.get(f"top{rank}")
                    if hit is not None and _matches(hit, criteria):
                        matching_rank = rank
                        break
            hit_at_3 = matching_rank is not None
            positive_hits += hit_at_3
            detail.update(hit_at_3=hit_at_3, matching_rank=matching_rank)
        else:
            refused = not accepted and injection_chars == 0
            negative_refused += refused
            false_positives += not refused
            detail.update(refusal_passed=refused, false_positive=not refused)
        details.append(detail)

    latencies.sort()
    p95 = latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else 0.0
    injection_passed = injection_max <= max_chars
    latency_passed = p95 <= max_p95_ms
    negative_count = len(details) - positive_count
    report = {
        "total_questions": len(details),
        "positive_count": positive_count,
        "positive_hit_at_3": positive_hits,
        "negative_count": negative_count,
        "negative_refused": negative_refused,
        "false_positives": false_positives,
        "max_injection_chars": injection_max,
        "injection_budget_passed": injection_passed,
        "latency_ms_p50": median(latencies) if latencies else 0.0,
        "latency_ms_p95": p95,
        "latency_ms_max": latencies[-1] if latencies else 0.0,
        "latency_p95_passed": latency_passed,
        "llm_api_calls": llm_calls,
        "embedding_api_calls": embedding_calls,
        "passed": (positive_count > 0 and positive_hits * 8 >= positive_count * 7
                   and negative_refused == negative_count and false_positives == 0
                   and injection_passed and latency_passed and llm_calls == embedding_calls == 0),
        "details": details,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    return report
