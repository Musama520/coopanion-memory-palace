import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from scripts.phase2 import scan_runs, verify_source


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "synthetic"
PROJECT = Path(__file__).resolve().parents[2]
DAY = date(2026, 7, 1)
EVENT_TS = "2026-07-01T12:10:00+08:00"
RUN_A = "r-20260701-080000-aa01"
RUN_B = "r-20260701-090000-bb02"


def jsonl(*records):
    return "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records).encode("utf-8")


class RunTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=FIXTURES)
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.root = self.workspace / "runs"
        self.root.mkdir()
        self.out = self.workspace / "audit"

    def make_run(self, name=RUN_A, **files):
        location = self.root / name
        location.mkdir()
        (location / "run.json").write_bytes(jsonl({"run": name, "startedAt": "2099-01-01T00:00:00Z"}))
        for filename, data in files.items():
            (location / filename).write_bytes(data)
        return location

    def scan(self, *, start=DAY, end=DAY, expect_runs=None, verify=False):
        return scan_runs.scan_runs(self.root, start, end, self.out, expect_runs, verify)

    def read(self, name):
        return json.loads((self.out / name).read_text(encoding="utf-8"))

    def skipped(self):
        return [
            json.loads(line)
            for line in (self.out / "skipped.log").read_text(encoding="utf-8").splitlines()
        ]

    def cli(self, script, *args):
        return subprocess.run(
            [
                sys.executable, "-B", str(PROJECT / "scripts" / "phase2" / script),
                "--runs-root", str(self.root), "--folder-date-from", str(DAY),
                "--folder-date-to", str(DAY), *map(str, args),
            ],
            cwd=PROJECT, capture_output=True, text=True, check=False,
        )


class ScanTests(RunTestCase):
    def test_inclusive_folder_dates_and_sorted_runs(self):
        for name in (
            "r-20260702-070000-cc03", RUN_B, RUN_A, "r-20260630-235959-dd04",
            "r-20260703-000000-ff09", "r-20260631-080000-aaaa", "not-a-run",
        ):
            self.make_run(name)
        (self.root / "r-20260701-100000-file").touch()
        self.assertEqual(self.scan(end=date(2026, 7, 2), expect_runs=3), 0)
        entries = self.read("run-manifest.json")["runs"]
        self.assertEqual([run["run_id"] for run in entries], [RUN_A, RUN_B, "r-20260702-070000-cc03"])
        self.assertEqual([run["folder_date"] for run in entries], [str(DAY), str(DAY), "2026-07-02"])
        self.assertIsNone(self.read("scan-report.json")["runs"][0]["min_message_timestamp"])

    def test_expected_run_mismatch_writes_diagnostics(self):
        self.make_run()
        result = self.cli("scan_runs.py", "--out", self.out, "--expect-runs", 2)
        self.assertEqual(result.returncode, 1, result.stderr)
        report = self.read("scan-report.json")
        self.assertEqual(report["run_count"], 1)
        self.assertEqual(report["expected_runs"], 2)
        self.assertFalse(report["run_count_matches_expectation"])
        self.assertTrue(report["zero_crash"])
        self.assertEqual(
            {entry.name for entry in self.out.iterdir()},
            {"run-manifest.json", "schema-enum.json", "scan-report.json", "skipped.log"},
        )

    def test_schema_types_and_transcript_markers(self):
        events = (FIXTURES / "events.jsonl").read_bytes()
        self.make_run(**{
            "events.jsonl": events + jsonl({
                "type": "message", "ts": EVENT_TS, "source": "console",
                "origin": "internal", "senderKey": "console:test", "meta": None,
            }),
            "toolcalls.jsonl": jsonl(
                {"tool": "noop", "mod": "m", "role": "assistant", "ts": EVENT_TS,
                 "failed": False, "args": {"sample": 1, "options": []}},
                {"tool": "noop", "mod": "m", "role": "assistant", "ts": EVENT_TS,
                 "failed": False, "args": '{"sample":false}'},
            ),
            "transcript.jsonl": jsonl(
                {"kind": "item", "ts": EVENT_TS, "item": {"type": "reasoning", "summary": []}},
                {"kind": "external_event_frame", "ts": EVENT_TS, "item": {"type": "external_event_frame"}},
                {"kind": "boundary", "ts": EVENT_TS},
                {"kind": "item", "ts": EVENT_TS, "item": {"type": "message", "role": "user"}},
                {"kind": "item", "ts": EVENT_TS, "item": {"type": "message", "role": "assistant"}},
            ),
        })
        self.assertEqual(self.scan(), 0)
        schema = self.read("schema-enum.json")
        fields = schema["fields"]
        self.assertEqual(fields["run.json"], {"run": ["string"], "startedAt": ["string"]})
        self.assertEqual(fields["events.jsonl"]["meta"], ["null", "object"])
        self.assertEqual(fields["events.jsonl"]["tags"], ["array"])
        self.assertEqual(fields["toolcalls.jsonl"]["args"], ["object", "string"])
        self.assertEqual(fields["toolcalls.args"], {"options": ["array"], "sample": ["boolean", "number"]})
        self.assertEqual(fields["transcript.item"]["summary"], ["array"])
        self.assertIn(
            {"source": "qq", "type": "message", "origin": "external", "count": 2},
            schema["events"]["triples"],
        )
        self.assertIn({"senderKey": "qq:synthetic-user", "count": 2}, schema["events"]["sender_keys"])
        self.assertEqual(schema["toolcalls"]["tuples"], [
            {"tool": "noop", "mod": "m", "role": "assistant", "failed": False, "count": 2},
        ])
        self.assertIn(
            {"kind": "item", "item_type": "message", "item_role": "user", "count": 1},
            schema["transcript"]["triples"],
        )
        counts = schema["transcript"]["counts"]
        self.assertEqual(counts["reasoning"], 1)
        self.assertEqual(counts["external_event_frame"], 1)
        self.assertEqual(counts["boundary"], 1)
        self.assertEqual(counts["function_call"], 0)
        self.assertEqual(counts["message"], {
            "total": 2, "by_role": [{"role": "assistant", "count": 1}, {"role": "user", "count": 1}],
        })

    def test_timestamps_use_record_values_and_strict_timezones(self):
        self.make_run(**{
            "events.jsonl": (FIXTURES / "events.jsonl").read_bytes() + jsonl(
                {"type": "message", "ts": "2026-07-01 01:00:00Z"},
                {"type": "message", "ts": "2026-07-01T01:00:00"},
                {"type": "message", "ts": "2026-07-01T01:00:00+08:70"},
                {"type": "message", "ts": "2026-07-01T01:00:00+24:00"},
                {"type": "message", "ts": None},
                {"type": "message"},
            ),
            "transcript.jsonl": jsonl(
                {"ts": "2026-07-01T05:00:00.100000009Z", "item": {"type": "message"}},
                {"ts": "2026-07-01T05:00:00.100000001Z", "item": {"type": "message"}},
                {"ts": "2099-01-01T00:00:00Z", "item": {"type": "reasoning"}},
            ),
        })
        self.assertEqual(self.scan(), 0)
        run = self.read("scan-report.json")["runs"][0]
        self.assertEqual(run["min_message_timestamp"], {"utc": "2026-06-30T15:00:00Z", "local_date": "2026-06-30"})
        self.assertEqual(run["max_message_timestamp"], {
            "utc": "2026-07-01T05:00:00.100000009Z", "local_date": "2026-07-01",
        })
        self.assertEqual(run["invalid_timestamps"], 4)
        self.assertEqual(run["missing_timestamps"], 2)
        self.assertEqual(
            scan_runs.timestamp_json(scan_runs.timestamp("1990-06-01T15:30:00Z"))["local_date"],
            "1990-06-02",
        )
        self.assertEqual(
            scan_runs.timestamp_json(scan_runs.timestamp("1990-12-01T15:30:00Z"))["local_date"],
            "1990-12-01",
        )

    def test_corrupt_lines_and_active_tails_keep_independent_offsets(self):
        complete = (FIXTURES / "events.jsonl").read_bytes()
        for damaged in (b'{"broken" SYNTHETIC_CORRUPT_BODY}\n', b"\xff\n", b'{"x": NaN}\n'):
            complete = damaged + complete
        toolcalls = jsonl({"ts": EVENT_TS, "call": "fixture-call"}) + b'{"ts":'
        transcript = jsonl({"ts": EVENT_TS, "item": {"type": "reasoning"}})
        tail = b'{"pending":true}'  # Valid JSON that still lacks a commit newline.
        self.make_run(**{
            "events.jsonl": complete + tail,
            "toolcalls.jsonl": toolcalls,
            "transcript.jsonl": transcript,
            "log.jsonl": b'{"level":"info"}\n',
        })
        with patch.object(verify_source, "CHUNK_SIZE", 17):
            self.assertEqual(self.scan(verify=True), 0)
        files = {entry["path"]: entry for entry in self.read("run-manifest.json")["runs"][0]["files"]}
        for name, committed, pending in (
            ("events.jsonl", complete, len(tail)),
            ("toolcalls.jsonl", toolcalls[:-6], 6),
            ("transcript.jsonl", transcript, 0),
        ):
            with self.subTest(name=name):
                self.assertEqual(files[name]["committed_byte_offset"], len(committed))
                self.assertEqual(files[name]["committed_prefix_sha256"], hashlib.sha256(committed).hexdigest())
                self.assertEqual(files[name]["pending_tail_bytes"], pending)
                self.assertEqual(files[name]["pending_unterminated_tail"], pending > 0)
        report = self.read("scan-report.json")
        self.assertEqual(report["total_lines_scanned"], 8)
        self.assertEqual(report["anomalies"]["by_type"], {"corrupt_json": 3, "pending_unterminated_tail": 2})
        self.assertTrue(report["source_prefix_verification"]["ok"])
        self.assertEqual(report["source_read_errors"], 0)
        self.assertTrue(report["zero_crash"])
        self.assertEqual(self.skipped()[-1]["total_anomalies"], 5)

    def test_append_during_scan_cannot_extend_the_read_boundary(self):
        original = jsonl({"type": "message", "ts": EVENT_TS}) + b'{"type":"message"'
        run = self.make_run(**{"events.jsonl": original})
        events = run / "events.jsonl"
        actual_scan_file = scan_runs.scan_file

        def append_then_scan(audit, run_audit, name, state):
            if name == "events.jsonl":
                with events.open("ab") as stream:
                    stream.write(b"}\n")
            return actual_scan_file(audit, run_audit, name, state)

        with patch.object(scan_runs, "scan_file", side_effect=append_then_scan):
            self.assertEqual(self.scan(verify=True), 0)
        manifest = self.read("run-manifest.json")["runs"][0]
        event_inventory = next(entry for entry in manifest["files"] if entry["path"] == "events.jsonl")
        self.assertEqual(event_inventory["line_count"], 1)
        self.assertEqual(event_inventory["size_bytes"], len(original))
        self.assertTrue(event_inventory["pending_unterminated_tail"])
        verification = self.read("scan-report.json")["source_prefix_verification"]
        self.assertTrue(verification["ok"])
        self.assertIn(
            {"rel_path": f"{RUN_A}/events.jsonl", "status": "appended", "appended_bytes": 2},
            verification["files"],
        )

    def test_mutation_during_scan_fails_with_written_report(self):
        run = self.make_run(**{"events.jsonl": jsonl({"ts": EVENT_TS, "text": "fixture-old"})})
        events = run / "events.jsonl"
        original = scan_runs.scan_file

        def mutate_then_scan(audit, run_audit, name, state):
            if name == events.name:
                events.write_bytes(events.read_bytes().replace(b"old", b"new"))
            return original(audit, run_audit, name, state)

        with patch.object(scan_runs, "scan_file", side_effect=mutate_then_scan):
            self.assertEqual(self.scan(verify=True), 1)
        verification = self.read("scan-report.json")["source_prefix_verification"]
        self.assertFalse(verification["ok"])
        self.assertIn(
            {"rel_path": f"{RUN_A}/events.jsonl", "status": "failed", "reason": "prefix_sha256_changed"},
            verification["files"],
        )

    def test_missing_optional_and_linkage_with_run_scoping(self):
        self.make_run(**{
            "toolcalls.jsonl": jsonl(
                {"ts": EVENT_TS, "call": "synthetic-matched"},
                {"ts": EVENT_TS, "call": {"id": "synthetic-cross-run"}},
                {"ts": EVENT_TS, "call": "synthetic-matched"},
            ),
            "transcript.jsonl": jsonl(
                {"ts": EVENT_TS, "item": {"type": "function_call", "call_id": "synthetic-matched"}},
                {"ts": EVENT_TS, "item": {"type": "function_call_output", "call_id": "synthetic-matched"}},
                {"ts": EVENT_TS, "kind": "external_event_frame"},
            ),
        })
        self.make_run(RUN_B, **{
            "transcript.jsonl": jsonl(
                {"ts": EVENT_TS, "item": {"type": "function_call", "callId": "synthetic-cross-run"}},
                {"ts": EVENT_TS, "item": {"type": "function_call_output", "call_id": "synthetic-output-only"}},
            ),
        })
        self.assertEqual(self.scan(), 0)
        self.assertEqual(self.read("scan-report.json")["linkage"], {
            "matched": 1, "orphan_toolcalls": 1, "orphan_transcript": 2,
            "toolcalls_count": 3, "function_call_count": 2, "external_event_frame_count": 1,
            "function_call_minus_external_event_frame": 1,
        })
        counts = self.read("schema-enum.json")["transcript"]["counts"]
        self.assertEqual(counts["function_call_output"], 2)
        self.assertIn("toolcalls.jsonl", self.read("run-manifest.json")["runs"][1]["missing_optional_files"])
        self.assertIn({
            "run_id": RUN_B, "source_file": "toolcalls.jsonl", "source_line": None,
            "anomaly_type": "missing_optional_file", "field_name": None,
        }, self.skipped())

    def test_receipts_emit_statuses_and_keys_only(self):
        self.make_run(**{"toolcalls.jsonl": jsonl(
            {"ts": EVENT_TS, "tool": "qq_send", "receipt": "delivered: SYNTHETIC_RECEIPT_BODY"},
            {"ts": EVENT_TS, "tool": "qq_send", "receipt": "partial 2/3"},
            {"ts": EVENT_TS, "tool": "qq_send", "receipt": "0/3, unconfirmed"},
            {"ts": EVENT_TS, "tool": "qq_send", "receipt": '{"status":"REVIEW_OR_DISABLED","message":"SYNTHETIC_JSON_BODY"}'},
            {"ts": EVENT_TS, "tool": "pet_say", "receipt": {"failed": True, "details": {"message": "delivered"}}},
            {"ts": EVENT_TS, "tool": "console_send", "receipt": "unconfirmed"},
            {"ts": EVENT_TS, "tool": "announce_say_async", "receipt": "failed"},
            {"ts": EVENT_TS, "tool": "lookup", "receipt": "delivered"},
        )})
        self.assertEqual(self.scan(), 0)
        receipts = self.read("schema-enum.json")["toolcalls"]["send_receipts"]
        self.assertEqual(receipts["qq_send"], {
            "patterns": {"delivered": 1, "partial 2/3": 1, "0/3": 1, "unconfirmed": 1, "REVIEW_OR_DISABLED": 1},
            "json_keys": {"status": 1, "message": 1},
        })
        self.assertEqual(receipts["pet_say"]["patterns"], {"failed": 1})
        self.assertEqual(receipts["console_send"]["patterns"], {"unconfirmed": 1})
        self.assertEqual(receipts["announce_say_async"]["patterns"], {"failed": 1})
        self.assertNotIn("lookup", receipts)
        all_outputs = "".join(path.read_text(encoding="utf-8") for path in self.out.iterdir())
        self.assertNotIn("SYNTHETIC_RECEIPT_BODY", all_outputs)
        self.assertNotIn("SYNTHETIC_JSON_BODY", all_outputs)

    def test_sensitive_coverage_and_zero_leakage_in_all_outputs(self):
        credentials = {
            "openai_api_key": "sk-" + "SYNTHETICOPENAI123",
            "google_api_key": "AIza" + "SYNTHETICGOOGLE123",
            "github_token": "ghp_" + "SYNTHETICGITHUB123",
            "aws_access_key": "AKIA" + "SYNTHETICAWS123",
            "bearer": "Bearer " + "SYNTHETICOAUTHBEARER123",
            "cookie": "Cookie: " + "synthetic_session=COOKIEFAKE123",
            "oauth_callback": "code=" + "SYNTHETICCODE123",
            "private_key": "-----BEGIN PRIVATE KEY-----" + "SYNTHETICPKBODY",
        }
        extra = ["SYNTHETIC_ACCESS", "SYNTHETIC_REFRESH", "SYNTHETIC_ID", "SYNTHETIC_SET_COOKIE"]
        private_body = "SYNTHETIC_PRIVATE_EVENT_BODY"
        event = {
            "ts": EVENT_TS,
            "source": private_body + " with spaces",
            "senderKey": credentials["github_token"],
            "text": private_body + " " + " ".join(credentials.values()),
            credentials["aws_access_key"]: "untrusted field name",
            "meta": {"callback": f"https://example.invalid/?access_token={extra[0]}&refresh_token={extra[1]}&id_token={extra[2]}",
                     "headers": [{"Set-Cookie": extra[3]}]},
        }
        run = self.make_run(**{
            "events.jsonl": jsonl(event) + ("bad JSON: " + credentials["bearer"] + "\n").encode(),
            "toolcalls.jsonl": jsonl({
                "ts": EVENT_TS, "tool": "qq_send",
                "args": json.dumps({"access_token": "SYNTHETIC_EMBEDDED_TOKEN", "text": private_body}),
                "receipt": json.dumps({"status": "delivered", credentials["google_api_key"]: private_body}),
            }),
            "transcript.jsonl": jsonl({
                "ts": EVENT_TS, "item": {"type": "message", "content": [private_body, credentials["openai_api_key"]]},
            }),
        })
        (run / (credentials["openai_api_key"] + ".txt")).write_text(private_body, encoding="utf-8")
        started = verify_source.capture_snapshot(self.root, DAY, DAY)
        self.assertEqual(self.scan(verify=True), 0)
        self.assertEqual(verify_source.capture_snapshot(self.root, DAY, DAY), started)
        raw = "".join(path.read_text(encoding="utf-8") for path in self.out.iterdir())
        for marker in (*credentials.values(), *extra, "SYNTHETIC_EMBEDDED_TOKEN", private_body,
                       "SYNTHETICPKBODY", "COOKIEFAKE123", "SYNTHETICCODE123"):
            with self.subTest(marker=marker[:4]):
                self.assertNotIn(marker, raw)
        sensitive = self.read("scan-report.json")["sensitive_hits"]
        self.assertTrue(credentials.keys() <= sensitive["by_type"].keys())
        self.assertIn(
            {"type": "oauth_callback", "field_name": "args.access_token", "count": 1},
            sensitive["by_type_and_field"],
        )
        skipped = self.skipped()
        for entry in skipped[:-1]:
            self.assertEqual(
                set(entry), {"run_id", "source_file", "source_line", "anomaly_type", "field_name"},
            )
        self.assertEqual(skipped[-1]["total_anomalies"], len(skipped) - 1)

    def test_scan_refuses_output_inside_source_even_in_unselected_runs(self):
        excluded = self.make_run("r-20260702-080000-excl")
        destination = excluded / "uncreated"
        result = self.cli("scan_runs.py", "--out", destination, "--snapshot-prefix-verify")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(destination.exists())

    def test_atomic_outputs_do_not_modify_hard_linked_source_files(self):
        run = self.make_run()
        original = (run / "run.json").read_bytes()
        self.out.mkdir()
        try:
            os.link(run / "run.json", self.out / "scan-report.json")
        except OSError as error:
            self.skipTest(f"Hard links unavailable: {error}")
        self.assertEqual(self.scan(verify=True), 0)
        self.assertEqual((run / "run.json").read_bytes(), original)
        self.assertTrue(self.read("scan-report.json")["source_prefix_verification"]["ok"])


class VerifySourceTests(RunTestCase):
    def test_snapshot_capture_and_append_with_new_file(self):
        run = self.make_run(**{"events.jsonl": b"abc\x00"})
        (run / "nested").mkdir()
        nested = run / "nested" / "empty.bin"
        nested.touch()
        before = verify_source.capture_snapshot(self.root, DAY, DAY)
        old = {entry["rel_path"]: entry for entry in before["files"]}
        self.assertEqual(old[f"{RUN_A}/events.jsonl"], {
            "rel_path": f"{RUN_A}/events.jsonl", "size_bytes": 4,
            "sha256": hashlib.sha256(b"abc\x00").hexdigest(),
            "mtime_ns": (run / "events.jsonl").stat().st_mtime_ns,
        })
        self.assertEqual(old[f"{RUN_A}/nested/empty.bin"]["sha256"], hashlib.sha256(b"").hexdigest())
        os.utime(run / "run.json", ns=(0, 0))
        with (run / "events.jsonl").open("ab") as stream:
            stream.write(b"\xff\n")
        nested.write_bytes(b"new bytes")
        (run / "trace.bin").touch()
        after = verify_source.capture_snapshot(self.root, DAY, DAY, before)
        result = verify_source.verify_snapshots(before, after)
        self.assertTrue(result["ok"])
        self.assertEqual(result["added_files"], [f"{RUN_A}/trace.bin"])
        self.assertEqual(result["files"], [
            {"rel_path": f"{RUN_A}/events.jsonl", "status": "appended", "appended_bytes": 2},
            {"rel_path": f"{RUN_A}/nested/empty.bin", "status": "appended", "appended_bytes": 9},
            {"rel_path": f"{RUN_A}/run.json", "status": "unchanged"},
        ])

    def test_same_size_mutation_growth_with_mutation_shrink_and_deletion_fail(self):
        run = self.make_run(**{"events.jsonl": b"1234", "toolcalls.jsonl": b"5678", "aux": b"1234", "drop": b"data"})
        before = verify_source.capture_snapshot(self.root, DAY, DAY)
        (run / "toolcalls.jsonl").write_bytes(b"5768_")
        (run / "events.jsonl").write_bytes(b"4321")
        (run / "aux").write_bytes(b"12")
        (run / "drop").rename(self.workspace / "removed-from-source")
        after = verify_source.capture_snapshot(self.root, DAY, DAY, before)
        result = verify_source.verify_snapshots(before, after)
        self.assertFalse(result["ok"])
        self.assertEqual(
            {entry["rel_path"]: entry["reason"] for entry in result["files"] if entry["status"] == "failed"},
            {f"{RUN_A}/aux": "file_shrank", f"{RUN_A}/drop": "file_disappeared",
             f"{RUN_A}/events.jsonl": "prefix_sha256_changed", f"{RUN_A}/toolcalls.jsonl": "prefix_sha256_changed"},
        )

    def test_cli_verifies_independent_snapshots_and_reports_nonzero(self):
        run = self.make_run(**{"events.jsonl": b"1234"})
        events = run / "events.jsonl"
        before_path, after_path = self.workspace / "before.json", self.workspace / "after.json"
        initial = self.cli("verify_source.py", "--snapshot", before_path)
        self.assertEqual(initial.returncode, 0, initial.stderr)
        events.write_bytes(b"123456")
        later = self.cli("verify_source.py", "--snapshot", after_path)
        self.assertEqual(later.returncode, 0, later.stderr)
        # A further append must leave independent after-snapshot evidence usable.
        events.write_bytes(b"12345678")
        pair = ("--verify-before", before_path, "--verify-after", after_path)
        success = self.cli("verify_source.py", *pair)
        self.assertEqual(success.returncode, 0, success.stderr)
        self.assertEqual(json.loads(success.stdout)["files"][0]["appended_bytes"], 2)
        # Replaying live bytes changed since the after snapshot must fail closed.
        events.write_bytes(b"1234XX78")
        stale = self.cli("verify_source.py", *pair)
        self.assertEqual(stale.returncode, 1, stale.stderr)
        self.assertEqual(json.loads(stale.stdout)["files"][0]["reason"], "after_snapshot_bytes_changed")
        events.write_bytes(b"432156")
        changed = self.cli("verify_source.py", "--snapshot", after_path)
        self.assertEqual(changed.returncode, 0, changed.stderr)
        failure = self.cli("verify_source.py", *pair)
        self.assertEqual(failure.returncode, 1, failure.stderr)
        self.assertEqual(json.loads(failure.stdout)["files"][0]["reason"], "prefix_sha256_changed")

    def test_snapshot_cli_refuses_writes_into_source(self):
        run = self.make_run()
        requested = run / "new" / "snapshot.json"
        result = self.cli("verify_source.py", "--snapshot", requested)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(requested.parent.exists())

    def test_source_directory_links_are_not_followed(self):
        run = self.make_run()
        external = self.workspace / "external"
        external.mkdir()
        (external / "private.txt").write_text("synthetic unrelated content", encoding="utf-8")
        try:
            (run / "linked").symlink_to(external, target_is_directory=True)
        except OSError as error:
            if os.name != "nt":
                self.skipTest(f"Symbolic links unavailable: {error}")
            # Windows may disallow symlinks for ordinary users. Junctions
            # exercise the same no-traversal requirement on that platform.
            junction = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", "linked", r"..\..\external"],
                cwd=run, capture_output=True, check=False,
            )
            self.assertEqual(junction.returncode, 0, junction.stderr)
        self.assertTrue((run / "linked" / "private.txt").is_file())
        snapshot = verify_source.capture_snapshot(self.root, DAY, DAY)
        self.assertEqual([entry["rel_path"] for entry in snapshot["files"]], [f"{RUN_A}/run.json"])
        # A directory pointing at the source from outside cannot be an output.
        try:
            (self.workspace / "source-alias").symlink_to(self.root, target_is_directory=True)
        except OSError:
            junction = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", "source-alias", "runs"],
                cwd=self.workspace, capture_output=True, check=False,
            )
            self.assertEqual(junction.returncode, 0, junction.stderr)
        destination = self.workspace / "source-alias" / "unexpected"
        result = self.cli("scan_runs.py", "--out", destination)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
