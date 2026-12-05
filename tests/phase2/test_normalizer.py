import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch


PROJECT = Path(__file__).resolve().parents[2]
# Full-suite discovery imports tests/phase2 as phase2. Make the adapter visible
# to that test package while keeping the existing discovery entry point.
if __package__ == "phase2":
    sys.modules[__package__].__path__.append(str(PROJECT / "phase2"))

from phase2.adapter.normalizer import NormalizationAudit, build_chunks, normalize_runs
from phase2.adapter.reader import read_jsonl
from scripts.phase2 import scan_runs


RUN_A = "r-20260101-080000-aaaa"
RUN_B = "r-20260102-080000-bbbb"
STAMP = "2026-10-02T15:57:00Z"


def rows(*records):
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records).encode("utf-8")


def qq_event(text, ts=STAMP, **fields):
    return {
        "source": "qqbot", "type": "qq.message", "origin": "external", "senderKey": "private:fixture",
        "ts": ts, "text": text, **fields,
    }


def desktop_event(text, ts=STAMP, **fields):
    return {
        "source": "desktop-pet", "type": "desktop-pet.message", "origin": "external",
        "senderKey": "desktop-pet.text", "ts": ts, "text": text, **fields,
    }


def toolcall(tool, args, receipt, ts=STAMP, **fields):
    return {"tool": tool, "args": args, "receipt": receipt, "ts": ts, "failed": False, **fields}


def transcript_call(call_id):
    return {"kind": "item", "item": {"type": "function_call", "call_id": call_id}}


class SyntheticRunCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=PROJECT)
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.root = self.workspace / "runs"
        self.root.mkdir()
        self.out = self.workspace / "corpus"
        self.audit = NormalizationAudit()

    def make_run(self, name=RUN_A, *, events=b"", toolcalls=b"", transcript=b""):
        folder = self.root / name
        folder.mkdir()
        for filename, data in (("events", events), ("toolcalls", toolcalls), ("transcript", transcript)):
            if data is not None:
                (folder / f"{filename}.jsonl").write_bytes(data)
        return folder

    def normalize(self, *runs):
        return normalize_runs(self.root, runs or [RUN_A], audit=self.audit)


class NormalizerTests(SyntheticRunCase):
    def test_message_allowlists_roles_channels_and_timestamp(self):
        stack = "Traceback (most recent call last):\n    raise ValueError('fixture')\nValueError: fixture"
        false_event = {"source": "qqbot", "type": "qq.message", "origin": "internal", "text": "internal"}
        known_types = (
            "desktop-pet.self", "console.self", "qq.proactive", "qq.poke", "desktop-pet.touch",
            "desktop-pet.figure", "gaming.x", "journey.x", "agenda.x", "break.x", "clock.x",
            "coopanion.x", "core.x", "persona.x",
        )
        self.make_run(
            events=rows(
                qq_event("【QQ私聊 2026-10-02 23:57 用户(QQ:0)】：#123 [图片] [表情]\n" + stack),
                qq_event("【QQ私聊 23:58 用户】: 引用", "2026-10-02T23:58:00+08:00",
                         senderKey=None, meta={"conv": "private:test"}),
                desktop_event("unused", "2026-10-02T16:01:00Z", meta={"text": "桌面输入"}),
                desktop_event("[00:02] [typed] 用户: fallback", "2026-10-02T16:02:00Z"),
                qq_event("group from sender", senderKey="group:test", meta={"conv": "private:test"}),
                qq_event("group from meta", meta={"conv": "group:test"}),
                desktop_event("voice", senderKey="desktop-pet.voice"),
                false_event, qq_event("unknown", type="fixture.private.unknown"),
                *[qq_event("non chat", type=kind) for kind in known_types],
            ),
            toolcalls=rows(
                toolcall("qq_send", {"to": "private:fixture", "text": "QQ回复"},
                         "已发送（编号 fixture）到 私聊：已向 测试 发送 1/1 段\nmessage_id: 123",
                         "2026-10-02T16:00:00Z"),
                toolcall("pet_say", {"script": "【期待】桌面回复"}, "已开始显示", "2026-10-02T16:03:00Z"),
                toolcall("console_send", {"text": "控制台回复"}, "[sent]", "2026-10-02T16:04:00Z"),
                toolcall("qq_send", {"to": "group:fixture", "text": "group reply"}, "delivered message_id: 123"),
                toolcall("announce_say_async", {"script": "unsupported proactive"}, "delivered"),
            ),
            transcript=rows(*[
                {"kind": kind, "item": {"type": kind, "role": "assistant", "text": "internal monologue"}}
                for kind in ("reasoning", "function_call", "function_call_output", "external_event_frame", "boundary", "message")
            ]),
        )
        messages = self.normalize()
        self.assertEqual([msg.content_clean for msg in messages], [
            "[图片] [表情]\n" + stack, "引用", "QQ回复", "桌面输入", "fallback", "桌面回复", "控制台回复",
        ])
        self.assertEqual([msg.channel for msg in messages], [
            "qq", "qq", "qq", "desktop_typed", "desktop_typed", "desktop_typed", "console",
        ])
        self.assertEqual([msg.speaker_role for msg in messages], [
            "user", "user", "assistant", "user", "user", "assistant", "assistant",
        ])
        self.assertEqual([msg.direction for msg in messages], [
            "inbound", "inbound", "outbound", "inbound", "inbound", "outbound", "outbound",
        ])
        self.assertEqual(messages[1].timestamp_utc, "2026-10-02T15:58:00Z")
        self.assertEqual([msg.local_date for msg in messages], ["2026-10-02"] * 2 + ["2026-10-03"] * 5)
        self.assertEqual(messages[0].delivery_status, "historical")
        self.assertEqual(messages[2].delivery_status, "delivered")
        self.assertEqual(self.audit.excluded["known_non_chat_event"], len(known_types))
        self.assertEqual([entry["anomaly_type"] for entry in self.audit.anomalies], ["unknown_event_type"] * 2)

    def test_persona_non_chat_events_require_the_verified_source_and_type(self):
        self.make_run(events=rows(
            *[qq_event("persona fixture", source="persona", type=kind, origin="internal")
              for kind in ("handoff", "handoff-note", "notice", "opening")],
            qq_event("unknown type", source="persona", type="unrecognized", origin="internal"),
            qq_event("wrong source", source="qqbot", type="opening", origin="internal"),
        ))
        self.assertEqual(self.normalize(), [])
        self.assertEqual(self.audit.excluded, {"known_non_chat_event": 4, "unknown_event_type": 2})
        self.assertEqual([(row["source_line"], row["anomaly_type"]) for row in self.audit.anomalies], [
            (5, "unknown_event_type"), (6, "unknown_event_type"),
        ])

    def test_jsonl_bad_records_tails_and_invalid_timestamps(self):
        folder = self.make_run(
            events=b"\xff\n{} nonsense\n[]\n" + rows(
                qq_event("valid"), qq_event("naive", "2026-10-02T15:57:00"),
                qq_event("bad offset", "2026-10-02T15:57:00+08:70"), qq_event("missing", None),
                {key: value for key, value in qq_event("missing field").items() if key != "ts"},
            ) + rows(qq_event("unterminated valid JSON")).rstrip(b"\n"),
            toolcalls=None,
        )
        before = (folder / "events.jsonl").read_bytes()
        messages = self.normalize()
        self.assertEqual([(msg.content_clean, msg.source_line) for msg in messages], [("valid", 4)])
        self.assertEqual((folder / "events.jsonl").read_bytes(), before)
        self.assertEqual([entry["anomaly_type"] for entry in self.audit.anomalies], [
            "corrupt_json", "corrupt_json", "non_object_json", "invalid_timestamp", "invalid_timestamp",
            "invalid_timestamp", "invalid_timestamp", "pending_unterminated_tail", "missing_optional_file",
        ])
        self.assertEqual(self.audit.anomalies[-2]["source_line"], 9)

    def test_cursor_dedup_and_partial_segments_keep_source_order(self):
        partial = toolcall("qq_send", {"to": "private:fixture", "text": "甲\n\n乙\n\n未确认"},
                           "partial 2/3 message_id: fixture-1, fixture-2", cursor="same-cursor", failed=True)
        self.make_run(events=rows(qq_event("first", cursor="same-cursor"),
                                  qq_event("duplicate", cursor="same-cursor")), toolcalls=rows(partial))
        self.make_run(RUN_B, events=rows(qq_event("same content can recur"), qq_event("first")),
                      toolcalls=rows(partial))
        messages = self.normalize(RUN_B, RUN_A, RUN_A)
        self.assertEqual([msg.content_clean for msg in messages], ["first", "same content can recur", "first", "甲", "乙"])
        self.assertEqual([msg.delivery_status for msg in messages[-2:]], ["partial", "partial"])
        self.assertEqual([msg.source_line for msg in messages[-2:]], [1, 1])
        self.assertNotEqual(messages[-2].msg_uid, messages[-1].msg_uid)
        self.assertEqual([entry["anomaly_type"] for entry in self.audit.anomalies], ["duplicate_source_cursor"] * 2)

    def test_reader_does_not_read_beyond_the_opening_extent(self):
        pending = rows(qq_event("committed while reading"))
        folder = self.make_run(events=b"\xef\xbb\xbf" + rows(qq_event("committed earlier")) + pending[:-1])
        source_path = folder / "events.jsonl"
        open_file = Path.open

        def append_before_open(path, mode):
            if path == source_path and mode == "rb":
                with open_file(path, "ab") as stream:
                    stream.write(b"\n" + rows(qq_event("appended while reading")))
            return open_file(path, mode)

        with patch.object(Path, "open", append_before_open):
            records = list(read_jsonl(self.root, RUN_A, "events.jsonl", self.audit.anomaly))
        self.assertEqual([record.data["text"] for record in records], ["committed earlier"])
        self.assertEqual(self.audit.anomalies[0]["anomaly_type"], "pending_unterminated_tail")
        self.assertEqual(self.audit.anomalies[0]["source_line"], 2)

    def test_chunking_uses_three_turns_and_exact_gap_across_midnight(self):
        self.make_run(
            events=rows(*[qq_event(text, f"2026-10-02T{time}Z") for time, text in (
                ("15:59:00", "user one"), ("16:00:00", "continued user one"),
                ("16:02:00", "user two"), ("16:04:00", "user three"),
                ("16:06:00", "user only"), ("16:36:00", "next session"),
            )]),
            toolcalls=rows(*[toolcall("console_send", {"text": text}, "[sent]", f"2026-10-02T{time}Z")
                             for time, text in (("15:58:00", "standalone"), ("16:01:00", "reply one"),
                                                ("16:03:00", "reply two"), ("16:05:00", "reply three"))]),
        )
        messages = self.normalize()
        chunks = build_chunks(messages)
        self.assertEqual([chunk.turn_count for chunk in chunks], [3, 2, 1])
        self.assertEqual(chunks[0].session_id, chunks[1].session_id)
        self.assertNotEqual(chunks[1].session_id, chunks[2].session_id)
        self.assertEqual(chunks[0].local_dates, ["2026-10-02", "2026-10-03"])
        self.assertIn("[2026-10-02 23:58] 助手: standalone", chunks[0].text)
        self.assertIn("[2026-10-03 00:00] 用户: continued user one", chunks[0].text)
        self.assertIn("用户: user only", chunks[1].text)
        self.assertEqual([uid for chunk in chunks for uid in chunk.msg_uids], [msg.msg_uid for msg in messages])

    def test_chunk_gap_keeps_timestamp_fraction_precision(self):
        self.make_run(events=rows(
            qq_event("first", "2026-10-02T15:00:00.000000002Z"),
            qq_event("just under 30 minutes", "2026-10-02T15:30:00.000000001Z"),
            qq_event("exactly 30 minutes", "2026-10-02T16:00:00.000000001Z"),
        ))
        chunks = build_chunks(self.normalize())
        self.assertEqual([len(chunk.msg_uids) for chunk in chunks], [2, 1])


class CorpusCliTests(SyntheticRunCase):
    def run_cli(self, *args, out=None):
        return subprocess.run(
            [sys.executable, "-B", str(PROJECT / "scripts" / "phase2" / "build_corpus.py"),
             "--runs-root", str(self.root), "--out", str(self.out if out is None else out), *map(str, args)],
            cwd=self.workspace, capture_output=True, text=True, check=False,
        )

    def read_records(self, path):
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_cli_uses_scan_selection_preserves_scan_anomalies_and_redacts(self):
        credentials = {
            "openai_api_key": "sk-FIXTURE_OPENAI", "google_api_key": "AIzaFIXTURE_GOOGLE",
            "github_token": "ghp_FIXTURE_GITHUB", "aws_access_key": "AKIAFIXTUREAWS",
            "bearer": "Bearer FIXTURE_BEARER", "cookie": "Cookie: one=FIXTURE_COOKIE; two=SECOND_COOKIE",
            "set_cookie": '"Set-Cookie": "sid=FIXTURE_SET_COOKIE; secure"',
            "oauth_callback": "https://example.invalid/callback?code=FIXTURE_CODE&state=FIXTURE_STATE&access_token=FIXTURE_ACCESS",
            "private_key": "-----BEGIN RSA PRIVATE KEY-----\nFIXTURE_PEM_BODY\n-----END RSA PRIVATE KEY-----",
        }
        body = "PRIVATE_CORPUS_BODY\n" + "\n".join(credentials.values())
        self.make_run(events=b"invalid PRIVATE_CORRUPT_BODY\n" + rows(
            qq_event(body), qq_event(credentials["openai_api_key"]),
            qq_event("-----BEGIN PRIVATE KEY-----\nUNENDED_PEM_BODY"), qq_event("PRIVATE_UNKNOWN_BODY", source="unknown"),
        ), toolcalls=rows(
            toolcall("qq_send", {"to": "private:fixture", "text": "PRIVATE_UNMAPPED_BODY"},
                     "partial 1/2 message_id: 123"),
            toolcall("console_send", {"text": "PRIVATE_UNDELIVERED_BODY"}, "PRIVATE_RAW_RECEIPT"),
        ))
        audit_dir = self.workspace / "audit"
        self.assertEqual(scan_runs.scan_runs(self.root, date(2026, 1, 1), date(2026, 1, 1), audit_dir), 0)
        scan_skipped = self.read_records(audit_dir / "skipped.log")[:-1]
        self.make_run(RUN_B, events=rows(qq_event("unselected run")))
        source_before = {path: path.read_bytes() for path in self.root.rglob("*.jsonl")}
        cli_args = ("--audit", audit_dir / "scan-report.json", "--folder-date-from", "2026-01-02", "--strict-allowlist")
        result = self.run_cli(*cli_args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*.jsonl")}, source_before)
        messages = self.read_records(self.out / "messages.jsonl")
        self.assertEqual(len(messages), 1)
        for kind in ("openai_api_key", "google_api_key", "github_token", "aws_access_key", "bearer", "cookie",
                     "oauth_callback", "private_key"):
            self.assertIn(f"[REDACTED:{kind}]", messages[0]["content_clean"])
        chunks = self.read_records(self.out / "chunks" / "chunks.jsonl")
        self.assertEqual(chunks[0]["source_refs"][0]["source_line"], 2)
        self.assertEqual(chunks[0]["msg_uids"], [messages[0]["msg_uid"]])
        manifest = json.loads((self.out / "chunks" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual((manifest["chunk_count"], manifest["message_count"], manifest["turn_count"]), (1, 1, 1))
        report_path = audit_dir / "normalization-report.json"
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["run_count"], 1)
        self.assertTrue(report["provenance_verified"])
        log = audit_dir / "skipped.log"
        skipped = self.read_records(log)
        self.assertEqual(skipped[:len(scan_skipped)], scan_skipped)
        self.assertEqual(skipped[-1]["total_anomalies"], len(skipped) - 1)
        self.assertEqual(skipped[-1]["by_type"]["partial_unmapped"], 1)
        self.assertEqual(skipped[-1]["by_type"]["redacted_content_unusable"], 1)
        for entry in skipped[:-1]:
            self.assertEqual(set(entry), {"run_id", "source_file", "source_line", "anomaly_type", "field_name"})
        private_values = ("FIXTURE_", "FIXTUREAWS", "SECOND_COOKIE", "UNENDED_PEM_BODY", "PRIVATE_")
        for path in (report_path, log, self.out / "messages.jsonl", self.out / "chunks" / "chunks.jsonl"):
            output = path.read_text(encoding="utf-8")
            if path.name in {"messages.jsonl", "chunks.jsonl"}:
                self.assertIn("PRIVATE_CORPUS_BODY", output)
                output = output.replace("PRIVATE_CORPUS_BODY", "")
            for value in private_values:
                self.assertNotIn(value, output)
        result = self.run_cli(*cli_args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_records(log), skipped)

    def test_cli_without_audit_uses_folder_dates_and_protects_runs_root(self):
        self.make_run(events=rows(qq_event("selected")))
        self.make_run(RUN_B, events=rows(qq_event("excluded")))
        args = ("--folder-date-from", "2026-01-01", "--folder-date-to", "2026-01-01", "--chunk-turns", 1)
        result = self.run_cli(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([row["content_clean"] for row in self.read_records(self.out / "messages.jsonl")], ["selected"])
        self.assertTrue((self.out / "normalization-report.json").is_file())
        self.assertTrue((self.out / "skipped.log").is_file())
        manifest = json.loads((self.out / "chunks" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["chunk_turns"], 1)
        result = self.run_cli(*args, out=self.root / RUN_B / "outside-selection")
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.root / RUN_B / "outside-selection").exists())

    def test_cli_output_hard_link_leaves_source_unchanged(self):
        events = rows(qq_event("source fixture"))
        folder = self.make_run(events=events)
        self.out.mkdir()
        os.link(folder / "events.jsonl", self.out / "messages.jsonl")
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((folder / "events.jsonl").read_bytes(), events)
