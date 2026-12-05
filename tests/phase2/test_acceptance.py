"""Exercise P2-05 CLI reports using only synthetic temporary artifacts."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts" / "phase2"
PRIVATE_TEXT = "Synthetic private dialogue that must stay out of reports"
FAKE_SECRET = "sk-" + "synthetic-do-not-report-123456"


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")


def write_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def usage(arm, *tokens, query_id="Q01", model="synthetic-model", **metadata):
    return {
        "query_id": query_id, "query": PRIVATE_TEXT, "arm": arm, "model": model,
        "requests": [{"round": index, "input_tokens": count, "cached_tokens": 3, "output_tokens": 7}
                     for index, count in enumerate(tokens, 1)],
        "total_input_tokens": sum(tokens),
        **metadata,
    }


class AcceptanceCLITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=REPO, prefix="p2-acceptance-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ab = self.root / "ab"
        self.baseline = self.ab / "baseline.jsonl"
        self.rag = self.ab / "rag.jsonl"

    def cli(self, script, *args):
        result = subprocess.run([sys.executable, "-B", str(SCRIPTS / script), *map(str, args)],
                                cwd=self.root, capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertNotIn(PRIVATE_TEXT, result.stdout + result.stderr)
        self.assertNotIn(FAKE_SECRET, result.stdout + result.stderr)
        return result

    def read_report(self, path):
        text = path.read_text(encoding="utf-8")
        self.assertNotIn(PRIVATE_TEXT, text)
        self.assertNotIn(FAKE_SECRET, text)
        return text

    def compare(self, *args):
        return self.cli("compare_usage.py", "--baseline", self.baseline, "--rag", self.rag, *args)

    def test_all_rounds_are_counted_for_matched_questions(self):
        write_rows(self.baseline, [usage("baseline", 50, 50, recall_hit=True),
                                   usage("baseline", 75, 25, query_id="Q02", model="alternate-model")])
        write_rows(self.rag, [usage("rag", 20, 35, 5, query_id="Q02", model="alternate-model", recall_hit=False),
                              usage("rag", 20, 25, hook_applied=True, pruned_records=4,
                                    injected_chars=1500, recall_hit=True)])
        input_bytes = [path.read_bytes() for path in (self.baseline, self.rag)]

        result = self.compare("--require-positive-savings")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(self.read_report(self.ab / "ab-comparison.json"))
        self.assertTrue(report["passed"])
        self.assertEqual(report["models"], ["alternate-model", "synthetic-model"])
        self.assertEqual((report["question_count"], report["baseline_total_input_tokens"],
                          report["rag_total_input_tokens"], report["net_savings_tokens"], report["savings_pct"]),
                         (2, 200, 105, 95, 47.5))
        self.assertEqual((report["baseline_total_requests"], report["rag_total_requests"]), (4, 5))
        self.assertEqual((report["hook_applied_count"], report["total_pruned_records"],
                          report["max_injected_chars"]), (1, 4, 1500))
        self.assertEqual((report["baseline_recall_hits"], report["baseline_recall_total"],
                          report["rag_recall_hits"], report["rag_recall_total"]), (1, 1, 1, 2))
        first, second = report["per_question"]
        self.assertEqual((first["query_id"], first["delta_tokens"], first["delta_pct"]), ("Q01", 55, 55.0))
        self.assertEqual((second["query_id"], second["rag_requests"], second["rag_recall_hit"],
                          second["baseline_recall_hit"]), ("Q02", 3, False, None))
        self.assertEqual(json.loads(result.stdout)["net_savings_tokens"], 95)
        self.assertNotIn("per_question", json.loads(result.stdout))
        self.assertEqual([path.read_bytes() for path in (self.baseline, self.rag)], input_bytes)

    def test_required_savings_and_safety_failures(self):
        write_rows(self.baseline, [usage("baseline", 100)])
        out = self.root / "report.json"
        for tokens, metadata, metric, expected in (
            (100, {}, "net_savings_tokens", 0),
            (101, {}, "net_savings_tokens", -1),
            (50, {"overlap_with_recent_window": 1}, "recent_overlap_total", 1),
            (50, {"native_history_mutated": True}, "native_history_mutated_any", True),
            (50, {"injected_chars": 1501}, "max_injected_chars", 1501),
        ):
            with self.subTest(metric=metric, expected=expected):
                write_rows(self.rag, [usage("rag", tokens, **metadata)])
                result = self.compare("--require-positive-savings", "--out", out)
                self.assertEqual(result.returncode, 1, result.stderr)
                report = json.loads(self.read_report(out))
                self.assertFalse(report["passed"])
                self.assertEqual(report[metric], expected)
        result = self.compare("--out", out)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(json.loads(result.stdout)["passed"])

    def test_mismatched_or_invalid_usage_is_rejected(self):
        write_rows(self.baseline, [usage("baseline", 100, query_id=FAKE_SECRET)])
        valid = usage("rag", 20, query_id=FAKE_SECRET)
        for rows, error in (
            ([{**valid, "model": "other"}], "model mismatch"),
            ([{**valid, "query_id": "different"}], "same query IDs"),
            ([valid, valid], "duplicate query_id"),
            ([{**valid, "arm": "baseline"}], "unexpected arm"),
            ([{**valid, "requests": [{"input_tokens": True}]}], "nonnegative integer input_tokens"),
            ([{**valid, "total_input_tokens": 1}], "does not match summed requests"),
            ([{**valid, "overlap_with_recent_window": -1}], "nonnegative integer"),
        ):
            with self.subTest(error=error):
                write_rows(self.rag, rows)
                result = self.compare()
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(error, result.stderr)
                self.assertFalse((self.ab / "ab-comparison.json").exists())

    def test_sensitive_labels_are_redacted_and_input_alias_is_rejected(self):
        write_rows(self.baseline, [usage("baseline", 0, query_id=PRIVATE_TEXT, model=FAKE_SECRET)])
        write_rows(self.rag, [usage("rag", 1, query_id=PRIVATE_TEXT, model=FAKE_SECRET)])
        before = self.rag.read_bytes()
        result = self.compare("--out", self.rag)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.rag.read_bytes(), before)
        result = self.compare()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(self.read_report(self.ab / "ab-comparison.json"))
        row = report["per_question"][0]
        self.assertTrue(row["query_id"].startswith("<redacted:"))
        self.assertTrue(row["model"].startswith("<redacted:"))
        self.assertEqual(report["savings_pct"], 0.0)

    def fixture(self):
        audit = self.root / "audit"
        self.scan = audit / "scan-report.json"
        self.schema = audit / "schema-enum.json"
        self.skipped = audit / "skipped.log"
        self.normalization = audit / "normalization-report.json"
        self.corpus = self.root / "corpus"
        self.messages = self.corpus / "messages.jsonl"
        self.chunks = self.corpus / "chunks" / "chunks.jsonl"
        self.score = self.root / "eval" / "score-report.json"
        self.config = self.root / "config" / "hook-settings.json"
        self.audit_data = {"run_count": 28, "run_count_matches_expectation": True, "zero_crash": True,
                           "total_lines_scanned": 140, "source_prefix_verification": {"ok": True}}
        self.ref = {"msg_uid": "m1", "run_id": "r-synthetic", "source_file": "r-synthetic/events.jsonl",
                    "source_line": 4, "call_id": None}
        self.message = {**self.ref, "speaker_role": "user", "content_clean": PRIVATE_TEXT + " [REDACTED:private_key]"}
        self.chunk = {"chunk_id": "ch1", "msg_uids": ["m1"], "source_refs": [self.ref], "text": PRIVATE_TEXT}
        details = []
        for number in range(1, 11):
            positive = number <= 8
            detail = {"query_id": f"C{number:02d}", "category": PRIVATE_TEXT, "expected_accept": positive,
                      "accepted": positive, "injection_chars": 120 if positive else 0, "latency_ms": 15.2}
            if positive:
                detail.update(hit_at_3=number < 8, matching_rank=2 if number < 8 else None)
            else:
                detail.update(refusal_passed=True, false_positive=False)
            details.append(detail)
        self.score_data = {"passed": True, "total_questions": 10, "positive_count": 8, "positive_hit_at_3": 7,
                           "negative_count": 2, "negative_refused": 2, "false_positives": 0,
                           "max_injection_chars": 120, "latency_ms_p95": 15.2, "llm_api_calls": 0,
                           "embedding_api_calls": 0, "details": details}
        write_json(self.scan, self.audit_data)
        write_json(self.schema, {"events": {}, "toolcalls": {}, "transcript": {}})
        write_json(self.skipped, {"summary": True})
        write_json(self.normalization, {"message_count": 1, "chunk_count": 1, "provenance_verified": True})
        write_rows(self.messages, [self.message])
        write_rows(self.chunks, [self.chunk])
        write_json(self.score, self.score_data)
        write_rows(self.baseline, [usage("baseline", 100, 100)])
        write_rows(self.rag, [usage("rag", 50, 25, injected_chars=120, hook_applied=True)])

    def final_acceptance(self, *args):
        return self.cli("final_acceptance.py", "--audit", self.scan, "--corpus", self.corpus,
                        "--eval", self.score, "--ab", self.ab, *args)

    def test_final_acceptance_generates_both_reports_and_preserves_inputs(self):
        self.fixture()
        write_json(self.config, {"enabled": False, "store_root": PRIVATE_TEXT, "api_key": FAKE_SECRET})
        stale_comparison = self.ab / "ab-comparison.json"
        write_json(stale_comparison, {"passed": False, "net_savings_tokens": -999})
        inputs = tuple(path for path in self.root.rglob("*") if path.is_file())
        before = {path: path.read_bytes() for path in inputs}

        result = self.final_acceptance()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"overall_passed": True, "failed_gates": []})
        report = json.loads(self.read_report(self.root / "phase2-acceptance-report.json"))
        self.assertTrue(report["overall_passed"])
        self.assertTrue(all(gate["passed"] for gate in report["gates"].values()))
        self.assertEqual(report["ab"]["net_savings_tokens"], 125)
        self.assertEqual(report["corpus"]["chunk_count"], 1)
        self.assertEqual(report["hook_switch"], {"present": True, "valid": True, "enabled": False})
        self.assertTrue(report["blind_eval"]["details"][-1]["refusal_passed"])
        markdown = self.read_report(self.root / "phase2-acceptance-report.md")
        for entry in ("总体结果：通过", "完成标准", "C01", "C10", "`input_tokens`", "| 200 | 75 | 125 | 62.50% |"):
            self.assertIn(entry, markdown)
        self.assertEqual({path: path.read_bytes() for path in inputs}, before)

    def test_each_failed_gate_blocks_final_acceptance(self):
        self.fixture()
        failing_inputs = (
            ("run_coverage_28", self.scan, {**self.audit_data, "run_count_matches_expectation": False}),
            ("zero_crash_scan", self.scan, {**self.audit_data, "zero_crash": False}),
            ("source_prefix_preserved", self.scan, {**self.audit_data, "source_prefix_verification": {"ok": False}}),
            ("schema_enumerated", self.schema, {"events": {}, "toolcalls": {}}),
            ("corpus_counts_match", self.normalization, {"message_count": 2, "chunk_count": 1,
                                                          "provenance_verified": True}),
            ("provenance_verified", self.chunks, [{**self.chunk, "source_refs": [{**self.ref, "source_line": 99}]}]),
            ("provenance_verified", self.messages, [{**self.message, "source_line": None}]),
            ("zero_tool_or_reasoning_noise", self.messages,
             [{**self.message, "content_clean": '```json\n{"item":{"type":"function_call_output"}}\n```'}]),
            ("zero_plaintext_secrets", self.messages, [{**self.message, "content_clean": FAKE_SECRET}]),
            ("zero_plaintext_secrets", self.chunks, [{**self.chunk, "text": "-----BEGIN PRIVATE KEY-----"}]),
            ("blind_eval_passed", self.score, {**self.score_data, "passed": False}),
            ("ab_positive_token_savings", self.rag, [usage("rag", 50, 150)]),
            ("ab_zero_recent_overlap", self.rag, [usage("rag", 50, overlap_with_recent_window=1)]),
            ("ab_native_history_preserved", self.baseline, [usage("baseline", 200, native_history_mutated=True)]),
            ("ab_injection_budget_passed", self.rag, [usage("rag", 50, injected_chars=1501)]),
        )
        for gate, path, invalid_data in failing_inputs:
            with self.subTest(gate=gate, path=path.name):
                previous = path.read_bytes()
                if isinstance(invalid_data, list):
                    write_rows(path, invalid_data)
                else:
                    write_json(path, invalid_data)
                try:
                    report = self.assert_failed_report(gate)
                    self.assertFalse(report["hook_switch"]["present"])
                finally:
                    path.write_bytes(previous)

        self.skipped.rename(self.root / "held-skipped.log")
        self.assert_failed_report("skipped_log_present")

    def assert_failed_report(self, gate, *args):
        reports = self.root / "reports"
        result = self.final_acceptance("--out-dir", reports, *args)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(gate, json.loads(result.stdout)["failed_gates"])
        report = json.loads(self.read_report(reports / "phase2-acceptance-report.json"))
        self.assertFalse(report["overall_passed"])
        self.assertFalse(report["gates"][gate]["passed"])
        self.assertIn("总体结果：未通过", self.read_report(reports / "phase2-acceptance-report.md"))
        return report

    def test_eval_thresholds_are_checked_independently_of_reported_pass(self):
        self.fixture()
        for key, invalid_value in (("positive_count", 7), ("positive_hit_at_3", 6), ("negative_count", 1),
                                   ("negative_refused", 1), ("false_positives", 1), ("max_injection_chars", 1501),
                                   ("latency_ms_p95", 500.1), ("llm_api_calls", False), ("embedding_api_calls", 1)):
            with self.subTest(key=key):
                write_json(self.score, {**self.score_data, key: invalid_value})
                self.assert_failed_report("blind_eval_passed")

    def test_custom_limits_and_unreadable_evidence(self):
        self.fixture()
        write_json(self.scan, {**self.audit_data, "run_count": 2})
        result = self.final_acceptance("--expect-runs", 2, "--max-chars", 120, "--max-p95-ms", 15.2)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_failed_report("blind_eval_passed", "--expect-runs", 2, "--max-p95-ms", 15)
        self.assert_failed_report("ab_injection_budget_passed", "--expect-runs", 2, "--max-chars", 119)
        write_json(self.score, {**self.score_data, "max_injection_chars": 1501, "latency_ms_p95": 500.1})
        self.assert_failed_report("blind_eval_passed", "--expect-runs", 2,
                                  "--max-chars", 1600, "--max-p95-ms", 600)

        self.rag.write_text('invalid JSON with "' + FAKE_SECRET + '"', encoding="utf-8")
        report = self.assert_failed_report("ab_positive_token_savings", "--expect-runs", 2)
        self.assertIn("ab", report["evidence_errors"])


if __name__ == "__main__":
    unittest.main()
