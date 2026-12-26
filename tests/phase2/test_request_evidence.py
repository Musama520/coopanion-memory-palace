"""Isolated regressions for single-user binding and actual send receipts."""
import hashlib
import unittest
from unittest.mock import patch
from pathlib import Path
import tempfile

from phase2.runtime.incremental_index import sync_incremental_index
from phase2.runtime.search_bridge import search, _pruned_turns
from phase2.runtime.snapshot import current_snapshot, Snapshot


class RequestEvidence(unittest.TestCase):
    def test_same_generation_owner_before_any_search_or_salvage(self):
        base = Path(tempfile.mkdtemp(prefix="mp-bound-"))
        runs, corpus, store = (base / name for name in ("runs", "corpus", "store"))
        runs.mkdir()
        sync_incremental_index(runs, corpus, store, private_peer="private:A")
        owner = hashlib.sha256(b"private:A").hexdigest()
        req = dict(query="刚才说的是什么？", current_run_id="synthetic", store_root=str(store),
                   pruned_turns=[dict(user="question", assistant="PRIVATE_FIXTURE")])
        with patch("phase2.runtime.search_bridge.candidates", side_effect=AssertionError("read before identity check")):
            for wrong in (None, "", "unknown", "0" * 64):
                result = search(dict(req, expected_owner=wrong))
                self.assertEqual(result["reason"], "owner_mismatch")
                self.assertFalse(result["accepted"])
                self.assertNotIn("PRIVATE_FIXTURE", str(result))
            good = current_snapshot(store).watermarks()
            for bad in (dict(good, generation="0" * 32), dict(good, owner=None), {}, None):
                with patch.object(Snapshot, "watermarks", return_value=bad):
                    self.assertEqual(search(dict(req, expected_owner=owner))["reason"], "owner_mismatch")
        self.assertIn("PRIVATE_FIXTURE", search(dict(req, expected_owner=owner))["injected_text"])

    def test_receipt_validation_keeps_confirmed_content_only(self):
        sends = [
            dict(tool="qq_send", text="first\nnever", receipt="[partial 1/2] message_ids=42"),
            dict(tool="pet_say", text="never", receipt="已排队"),
            dict(tool="pet_say", text="display", receipt="已开始显示"),
            dict(tool="console_send", text="never", receipt="[tool failed]"),
            dict(tool="console_send", text="printed", receipt="[sent]"),
            dict(tool="qq_send", text="never", receipt="已发送"),
        ]
        reply = _pruned_turns({"pruned_turns": [{"user": "test", "sends": sends}]})[0][1]
        self.assertNotIn("never", reply)
        for word in ("first", "display", "printed", "部分"):
            self.assertIn(word, reply)
