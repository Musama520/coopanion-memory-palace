"""Stable message identities, transcript linkage, and source lookups."""

import hashlib
import json
from collections import defaultdict
from pathlib import Path, PurePosixPath

from scripts.phase2.scan_runs import call_id, objects
from scripts.phase2.verify_source import sensitive_types

from .reader import read_jsonl
from .receipts import evaluate_receipt
from .schema import SourceRef


def compute_msg_uid(source_root, source_file, source_line, sub_idx=0):
    """Hash a canonical tuple of physical source coordinates and segment index."""
    root = Path(source_root).resolve().as_posix()
    filename = PurePosixPath(str(source_file).replace("\\", "/")).as_posix()
    coordinates = (root, filename, str(source_line), str(sub_idx))
    encoded = json.dumps(coordinates, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def compute_text_hash(content_clean: str) -> str:
    normalized = " ".join(content_clean.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def metadata_identifier(value):
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        return None
    if sensitive_types(value) or not value.isprintable():
        return "sha256:" + hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()
    return value


def record_call_id(record):
    """Use the P2-01 call aliases and a common string key for both files."""
    return metadata_identifier(call_id(record))


def build_linkage_index(transcript_rows):
    """Index function_call items by (run_id, call_id) and their locations."""
    index = defaultdict(list)
    for row in transcript_rows:
        item = objects(row.data.get("item"))
        if row.data.get("kind") == "external_event_frame":
            continue
        if item.get("type", row.data.get("kind")) != "function_call":
            continue
        identifier = record_call_id(item) or record_call_id(row.data)
        if identifier is not None:
            index[row.run_id, identifier].append((row.source_file, row.source_line))
    return dict(index)


def source_ref(message) -> SourceRef:
    return {
        "msg_uid": message.msg_uid,
        "run_id": message.run_id,
        "source_file": message.source_file,
        "source_line": message.source_line,
        "call_id": message.call_id,
    }


class ProvenanceIndex:
    """Resolve message and chunk references using the normalized messages."""

    def __init__(self, messages):
        self._refs = {}
        for message in messages:
            if message.msg_uid in self._refs:
                raise ValueError("duplicate message UID")
            self._refs[message.msg_uid] = source_ref(message)

    def lookup_message(self, msg_uid) -> SourceRef:
        return self._refs[msg_uid].copy()

    def lookup_chunk(self, chunk) -> list[SourceRef]:
        refs = [self.lookup_message(msg_uid) for msg_uid in chunk.msg_uids]
        if not refs or refs != chunk.source_refs:
            raise ValueError("chunk provenance mismatch")
        return refs


def verify_provenance(source_root, messages, chunks):
    """Check chunk references and resolve every message to a committed source row."""
    try:
        messages = list(messages)
        index = ProvenanceIndex(messages)
        for chunk in chunks:
            index.lookup_chunk(chunk)

        expected = defaultdict(lambda: defaultdict(list))
        for message in messages:
            filename = "events.jsonl" if message.speaker_role == "user" else "toolcalls.jsonl"
            if (message.source_file != f"{message.run_id}/{filename}"
                    or message.source_line < 1
                    or message.text_hash != compute_text_hash(message.content_clean)):
                return False
            expected[message.run_id, filename][message.source_line].append(message)

        for (run_id, filename), lines in expected.items():
            for row in read_jsonl(source_root, run_id, filename):
                candidates = lines.pop(row.source_line, ())
                if candidates and not _verify_source_row(source_root, row, filename, candidates):
                    return False
                if not lines:
                    break
            if lines:
                return False
    except (KeyError, ValueError, OSError):
        return False
    return True


def _verify_source_row(root, row, filename, messages):
    identifier = None
    segment_count = 1
    if filename == "toolcalls.jsonl":
        data = row.data
        identifier = record_call_id(data)
        receipt = evaluate_receipt(data.get("tool"), data.get("args"), data.get("receipt"), data.get("failed"))
        segment_count = len(receipt.confirmed_segments)
    valid_uids = {
        compute_msg_uid(root, row.source_file, row.source_line, index)
        for index in range(segment_count)
    }
    return all(message.call_id == identifier and message.msg_uid in valid_uids for message in messages)
