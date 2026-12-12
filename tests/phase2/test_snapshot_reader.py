"""Read-only snapshots must distinguish an empty source from an unstable one."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch


if __package__ == "phase2":
    sys.modules[__package__].__path__.append(str(Path(__file__).resolve().parents[2] / "phase2"))

from phase2.adapter.normalizer import NormalizationAudit
from phase2.adapter.reader import read_jsonl


RUN = "r-20260101-080000-aaaa"
FIRST = b'{"fixture":1}\n'
SECOND = b'{"fixture":2}\n'


class SnapshotReaderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="mp-b1-reader-"))
        self.path = self.root / RUN / "events.jsonl"
        self.path.parent.mkdir()
        self.audit = NormalizationAudit()

    def records(self):
        return read_jsonl(self.root, RUN, self.path.name, self.audit.anomaly)

    def anomalies(self):
        return [row["anomaly_type"] for row in self.audit.anomalies]

    def test_empty_file_is_a_successful_read(self):
        self.path.touch()
        self.assertEqual(list(self.records()), [])
        self.assertEqual(self.anomalies(), [])

    def test_absent_optional_file_is_not_a_read_failure(self):
        self.assertEqual(list(self.records()), [])
        self.assertEqual(self.anomalies(), ["missing_optional_file"])

    def test_disappearance_after_stat_is_not_initial_absence(self):
        self.path.write_bytes(FIRST)
        with patch.object(Path, "open", side_effect=FileNotFoundError):
            self.assertEqual(list(self.records()), [])
        self.assertEqual(self.anomalies(), ["source_read_error"])

    @unittest.skipUnless(os.name == "nt", "requires Windows file sharing modes")
    def test_exclusive_windows_open_reports_failure_then_recovers(self):
        import _winapi

        self.path.write_bytes(FIRST)
        handle = _winapi.CreateFile(str(self.path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            self.assertEqual(self.path.lstat().st_size, len(FIRST))
            with self.assertRaises(PermissionError):
                self.path.read_bytes()
            self.assertEqual(list(self.records()), [])
            self.assertEqual(self.anomalies(), ["source_read_error"])
        finally:
            _winapi.CloseHandle(handle)
        self.audit = NormalizationAudit()
        self.assertEqual([r.data for r in self.records()], [{"fixture": 1}])
        self.assertEqual(self.anomalies(), [])
        self.assertEqual(self.path.read_bytes(), FIRST)

    def test_append_during_read_invalidates_the_bounded_snapshot(self):
        self.path.write_bytes(FIRST)
        records = self.records()
        self.assertEqual(next(records).data, {"fixture": 1})
        with self.path.open("ab") as stream:
            stream.write(SECOND)
        self.assertEqual(list(records), [])
        self.assertEqual(self.anomalies(), ["source_read_error"])
        self.assertEqual(self.path.read_bytes(), FIRST + SECOND)

    def test_shrink_after_a_buffered_read_is_not_a_clean_eof(self):
        self.path.write_bytes(FIRST)
        info = self.path.lstat()
        records = self.records()
        self.assertEqual(next(records).data, {"fixture": 1})
        # Simulate a truncated open file without destroying the fixture.
        changed = SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino, st_mode=info.st_mode,
                                  st_mtime_ns=info.st_mtime_ns, st_size=1)
        with patch.object(os, "fstat", return_value=changed):
            self.assertEqual(list(records), [])
        self.assertEqual(self.anomalies(), ["source_read_error"])

    def test_replacement_after_open_invalidates_the_snapshot_even_at_same_size_and_mtime(self):
        self.path.write_bytes(FIRST)
        replacement = self.path.with_name("replacement.jsonl")
        replacement.write_bytes(SECOND)
        before = self.path.lstat()
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = replacement.lstat()
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))
        self.assertFalse(os.path.samestat(before, after))

        records = self.records()
        self.assertEqual(next(records).data, {"fixture": 1})
        # Windows may forbid replacing an open file. Model a different path binding at EOF.
        with patch.object(Path, "lstat", return_value=after):
            self.assertEqual(list(records), [])
        self.assertEqual(self.anomalies(), ["source_read_error"])


if __name__ == "__main__":
    unittest.main()
