import hashlib
from dataclasses import replace

if __package__:
    from .test_normalizer import RUN_A, RUN_B, SyntheticRunCase, qq_event, rows, toolcall, transcript_call
else:
    from test_normalizer import RUN_A, RUN_B, SyntheticRunCase, qq_event, rows, toolcall, transcript_call

from phase2.adapter.normalizer import build_chunks
from phase2.adapter.provenance import (
    ProvenanceIndex,
    build_linkage_index,
    compute_msg_uid,
    compute_text_hash,
    verify_provenance,
)
from phase2.adapter.reader import read_jsonl


class ProvenanceTests(SyntheticRunCase):
    def test_uid_is_deterministic_and_sensitive_to_source_coordinates(self):
        filename = f"{RUN_A}/toolcalls.jsonl"
        uid = compute_msg_uid(self.root, filename, 3)
        self.assertRegex(uid, r"^[a-f0-9]{64}$")
        self.assertEqual(uid, compute_msg_uid(str(self.root), filename.replace("/", "\\"), 3, sub_idx=0))
        self.assertNotEqual(uid, compute_msg_uid(self.root, filename, 3, sub_idx=1))
        self.assertNotEqual(uid, compute_msg_uid(self.root, filename, 4))
        self.assertNotEqual(uid, compute_msg_uid(self.root, f"{RUN_B}/toolcalls.jsonl", 3))
        self.assertNotEqual(uid, compute_msg_uid(self.workspace, filename, 3))

    def test_text_hash_normalizes_whitespace(self):
        self.assertEqual(compute_text_hash("你好\r\n\t world "), hashlib.sha256("你好 world".encode()).hexdigest())

    def test_linkage_is_run_scoped_and_audit_only(self):
        def reply(text, call_id):
            return toolcall("console_send", {"text": text}, "[sent]", call=call_id)

        self.make_run(toolcalls=rows(reply("reply A", "shared"), reply("orphan kept", "cross-run")), transcript=rows(
            transcript_call("shared"),
            {"kind": "external_event_frame", "item": {"type": "function_call", "call_id": "cross-run"}},
            {"item": {"type": "function_call_output", "call_id": "cross-run"}},
            {"item": {"type": "message", "role": "assistant", "text": "internal"}},
        ))
        self.make_run(RUN_B, toolcalls=rows(reply("reply B", "shared")),
                      transcript=rows(transcript_call("cross-run"), transcript_call("shared")))
        transcript = [row for run in (RUN_A, RUN_B) for row in read_jsonl(self.root, run, "transcript.jsonl")]
        self.assertEqual(build_linkage_index(transcript), {
            (RUN_A, "shared"): [(f"{RUN_A}/transcript.jsonl", 1)],
            (RUN_B, "cross-run"): [(f"{RUN_B}/transcript.jsonl", 1)],
            (RUN_B, "shared"): [(f"{RUN_B}/transcript.jsonl", 2)],
        })
        self.assertEqual([msg.content_clean for msg in self.normalize(RUN_A, RUN_B)], ["reply A", "orphan kept", "reply B"])
        self.assertEqual(dict(self.audit.linkage), {"matched": 2, "orphan_toolcalls": 1, "orphan_transcript": 1})
        self.assertEqual(self.audit.anomalies, [
            {"run_id": RUN_A, "source_file": "toolcalls.jsonl", "source_line": 2,
             "anomaly_type": "orphan_call_id", "field_name": "call_id"},
            {"run_id": RUN_B, "source_file": "transcript.jsonl", "source_line": 1,
             "anomaly_type": "orphan_call_id", "field_name": "call_id"},
        ])

    def test_reverse_lookup_and_source_verification(self):
        self.make_run(events=b"corrupt record\n" + rows(qq_event("question"), qq_event("another question")), toolcalls=rows(
            toolcall("qq_send", {"to": "private:fixture", "text": "one\n\ntwo\n\nthree"},
                     "partial 2/3 message_id: 123,456", call_id="fixture-call", failed=True),
        ), transcript=rows(transcript_call("fixture-call")))
        messages = self.normalize()
        chunks = build_chunks(messages)
        index = ProvenanceIndex(messages)
        refs = index.lookup_chunk(chunks[0])
        self.assertEqual(refs[0], index.lookup_message(messages[0].msg_uid))
        self.assertEqual([(ref["source_file"], ref["source_line"], ref["call_id"]) for ref in refs], [
            (f"{RUN_A}/events.jsonl", 2, None),
            (f"{RUN_A}/events.jsonl", 3, None),
            (f"{RUN_A}/toolcalls.jsonl", 1, "fixture-call"),
            (f"{RUN_A}/toolcalls.jsonl", 1, "fixture-call"),
        ])
        self.assertEqual(messages[3].msg_uid, compute_msg_uid(self.root, f"{RUN_A}/toolcalls.jsonl", 1, sub_idx=1))
        self.assertTrue(verify_provenance(self.root, messages, chunks))
        self.assertFalse(verify_provenance(self.root, [replace(messages[0], source_line=1), *messages[1:]], []))
        self.assertFalse(verify_provenance(self.root, [replace(messages[0], source_line=3), *messages[1:]], []))
        forged_chunk = replace(chunks[0], source_refs=[{**refs[0], "source_line": 1}, *refs[1:]])
        self.assertFalse(verify_provenance(self.root, messages, [forged_chunk]))
