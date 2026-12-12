"""Normalize chat messages and assemble non-overlapping dialogue chunks."""

import hashlib
import re
import unicodedata
from collections import Counter
from pathlib import Path

from scripts.phase2.scan_runs import objects, timestamp
from scripts.phase2.verify_source import SENSITIVE_PATTERNS, audit_path

from .provenance import (
    build_linkage_index,
    compute_msg_uid,
    compute_text_hash,
    metadata_identifier,
    record_call_id,
    source_ref,
)
from .reader import parse_timestamp, read_jsonl, shanghai_minute
from .receipts import TOOLS, evaluate_receipt
from .schema import DialogueChunk, StandardMessage


QQ_EVENT = ("qqbot", "qq.message", "external")
DESKTOP_EVENT = ("desktop-pet", "desktop-pet.message", "external")
NON_CHAT_TYPES = {
    "desktop-pet.self", "console.self", "qq.proactive", "qq.poke", "desktop-pet.touch",
    "desktop-pet.figure",
}
PERSONA_NON_CHAT_TYPES = {"handoff", "handoff-note", "notice", "opening"}
NON_CHAT_PREFIXES = (
    "gaming.", "journey.", "agenda.", "break.", "clock.", "coopanion.", "core.", "persona.",
)
QQ_ENVELOPE = re.compile(r"^【QQ私聊(?:[ \t][^】\r\n]*)?】[ \t]*[：:][ \t]*(?:#[0-9]+(?=\s|$)[ \t]*)?")
TYPED_ENVELOPE = re.compile(r"^\[[^\]\r\n]*\][ \t]*\[typed\][ \t]+[^:：\r\n]+[:：][ \t]?")
PEM_BLOCK = re.compile(r"-----BEGIN ((?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?)-----.*?-----END \1-----", re.S)
COOKIE = re.compile(
    r"\b(?:Set-Cookie|Cookie)[\"']?[ \t]*[:=][ \t]*"
    r"(?:\"(?:[^\"\\\r\n]|\\.)*\"|'(?:[^'\\\r\n]|\\.)*'|[^\r\n]*)"
    r"(?:\r?\n[ \t]+[^\r\n]*)*", re.I,
)
OAUTH = re.compile(
    r"(?i)(?:[?&#](?:code|state|session_state)|(?<![\w-])"
    r"(?:access_token|refresh_token|id_token|client_secret|code_verifier|oauth_token)|"
    r"(?m:^[ \t]*code))"
    r"[\"']?[ \t]*[=:][ \t]*(?:\"(?:[^\"\\\r\n]|\\.)*\"|'(?:[^'\\\r\n]|\\.)*'|[^\s&#,;\"'<>]+)"
)
BEARER = re.compile(r"(?:\bAuthorization[\"']?[ \t]*:[ \t]*[\"']?)?\bBearer[ \t]+[^\s,;\"'<>]+", re.I)
REDACTION_MARKER = re.compile(r"\[REDACTED:[a-z_]+\]")
SURROGATE = re.compile(r"[\ud800-\udfff]")
SESSION_GAP_SECONDS = 1800


class NormalizationAudit:
    """Collect fixed-label counters and metadata-only diagnostics."""

    def __init__(self):
        self.anomalies = []
        self.excluded = Counter()
        self.receipts = {tool: Counter() for tool in TOOLS}
        self.linkage = Counter()

    def anomaly(self, run_id, filename, line, kind, field=None):
        self.anomalies.append({
            "run_id": audit_path(Path(run_id)),
            "source_file": filename,
            "source_line": line,
            "anomaly_type": kind,
            "field_name": field,
        })

    def for_row(self, row, kind, field=None):
        self.anomaly(row.run_id, row.source_file.rsplit("/", 1)[-1], row.source_line, kind, field)


def _user_message(row, audit, strict, private_peer=None):
    record = row.data
    triple = tuple(record.get(key) for key in ("source", "type", "origin"))
    meta = objects(record.get("meta"))
    sender = record.get("senderKey")
    text = record.get("text")
    if triple == QQ_EVENT:
        keys = [key for key in (sender, meta.get("conv")) if isinstance(key, str)]
        if any(key.startswith("group:") for key in keys) or not any(key.startswith("private:") for key in keys):
            audit.excluded["non_private_qq_event"] += 1
            return None
        if private_peer and {k for k in keys if k.startswith("private:")} != {private_peer}:
            audit.excluded["other_private_peer"] += 1
            return None
        body = QQ_ENVELOPE.sub("", text, count=1) if isinstance(text, str) else ""
        return "qq", body, "text"
    if triple == DESKTOP_EVENT:
        if sender != "desktop-pet.text":
            audit.excluded["non_typed_desktop_event"] += 1
            return None
        preferred = meta.get("text")
        if isinstance(preferred, str) and preferred.strip():
            return "desktop_typed", preferred, "meta.text"
        body = TYPED_ENVELOPE.sub("", text, count=1) if isinstance(text, str) else ""
        return "desktop_typed", body, "text"

    kind = record.get("type")
    if isinstance(kind, str) and (
        kind in NON_CHAT_TYPES
        or kind.startswith(NON_CHAT_PREFIXES)
        or (record.get("source") == "persona" and kind in PERSONA_NON_CHAT_TYPES)
    ):
        audit.excluded["known_non_chat_event"] += 1
    else:
        audit.excluded["unknown_event_type"] += 1
        if strict:
            audit.for_row(row, "unknown_event_type", "type")
    return None


def _cursor(row):
    for record in (row.data, objects(row.data.get("meta"))):
        for key in ("source_cursor", "sourceCursor", "export_cursor", "exportCursor", "cursor"):
            cursor = metadata_identifier(record.get(key))
            if cursor is not None:
                return cursor
    return None


def _redact(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    cleaned = PEM_BLOCK.sub("[REDACTED:private_key]", text)
    if SENSITIVE_PATTERNS["private_key"].search(cleaned) or SURROGATE.search(cleaned):
        return None
    for label, pattern in (
        ("cookie", COOKIE), ("oauth_callback", OAUTH), ("bearer", BEARER),
        *((label, SENSITIVE_PATTERNS[label]) for label in (
            "openai_api_key", "google_api_key", "github_token", "aws_access_key",
        )),
    ):
        cleaned = pattern.sub(f"[REDACTED:{label}]", cleaned)
    return cleaned


def _messages_from_row(root, row, channel, role, status, segments, field, identifier, audit):
    try:
        ts, local_date = parse_timestamp(row.data.get("ts"))
    except (ValueError, OverflowError):
        audit.for_row(row, "invalid_timestamp", "ts")
        return []

    clean_segments = [_redact(segment) for segment in segments]
    # A truncated PEM block can continue in a subsequent confirmed segment.
    if None in clean_segments:
        audit.for_row(row, "unsafe_content", field)
        return []

    messages = []
    cursor = _cursor(row)
    for sub_idx, content in enumerate(clean_segments):
        if not content.strip():
            audit.for_row(row, "empty_content", field)
            continue
        if REDACTION_MARKER.search(content) and not any(
            char.isalnum() or unicodedata.category(char) == "So"
            for char in REDACTION_MARKER.sub("", content)
        ):
            audit.for_row(row, "redacted_content_unusable", field)
            continue
        messages.append(StandardMessage(
            msg_uid=compute_msg_uid(root, row.source_file, row.source_line, sub_idx),
            run_id=row.run_id,
            channel=channel,
            speaker_role=role,
            direction="inbound" if role == "user" else "outbound",
            timestamp_utc=ts,
            local_date=local_date,
            content_clean=content,
            delivery_status=status,
            source_file=row.source_file,
            source_line=row.source_line,
            source_cursor=cursor,
            call_id=identifier,
            text_hash=compute_text_hash(content),
        ))
    return messages


def _audit_linkage(run_id, transcript, toolcalls, audit):
    audit.linkage["matched"] += len(toolcalls.keys() & transcript.keys())
    for key, lines in toolcalls.items():
        if key not in transcript:
            audit.linkage["orphan_toolcalls"] += 1
            for line in lines:
                audit.anomaly(run_id, "toolcalls.jsonl", line, "orphan_call_id", "call_id")
    for key, locations in transcript.items():
        if key not in toolcalls:
            audit.linkage["orphan_transcript"] += 1
            for _, line in locations:
                audit.anomaly(run_id, "transcript.jsonl", line, "orphan_call_id", "call_id")


def normalize_runs(source_root, run_ids, *, audit=None, strict_allowlist=True, private_peer=None) -> list[StandardMessage]:
    """Normalize selected run directories in stable source order."""
    root = Path(source_root).resolve(strict=True)
    audit = NormalizationAudit() if audit is None else audit
    messages = []
    seen_uids = set()
    seen_cursors = set()

    def add(candidates, filename, row):
        if not candidates:
            return
        cursor = candidates[0].source_cursor
        cursor_key = (filename, cursor)
        if cursor is not None and cursor_key in seen_cursors:
            audit.for_row(row, "duplicate_source_cursor")
            return
        for message in candidates:
            if message.msg_uid not in seen_uids:
                messages.append(message)
                seen_uids.add(message.msg_uid)
        if cursor is not None:
            seen_cursors.add(cursor_key)

    for run_id in sorted(set(run_ids)):
        for row in read_jsonl(root, run_id, "events.jsonl", audit.anomaly):
            user = _user_message(row, audit, strict_allowlist, private_peer)
            if user is not None:
                channel, text, field = user
                add(_messages_from_row(root, row, channel, "user", "historical", [text], field, None, audit),
                    "events.jsonl", row)

        transcript = build_linkage_index(read_jsonl(root, run_id, "transcript.jsonl", audit.anomaly))
        toolcalls = {}
        for row in read_jsonl(root, run_id, "toolcalls.jsonl", audit.anomaly):
            identifier = record_call_id(row.data)
            if identifier is not None:
                toolcalls.setdefault((run_id, identifier), []).append(row.source_line)
            tool = row.data.get("tool")
            if not isinstance(tool, str) or tool not in TOOLS:
                audit.excluded["unsupported_tool"] += 1
                continue
            if private_peer and tool == "qq_send" and objects(row.data.get("args")).get("to") != private_peer:
                audit.excluded["other_qq_target"] += 1
                continue
            result = evaluate_receipt(tool, row.data.get("args"), row.data.get("receipt"), row.data.get("failed"))
            field = "args.script" if tool == "pet_say" else "args.text"
            if result.reason == "non_private_target":
                audit.excluded["non_private_qq_target"] += 1
                continue
            audit.receipts[tool][result.status] += 1
            if not result.indexable:
                audit.for_row(row, result.reason, field if result.reason == "empty_content" else "receipt")
                continue
            add(_messages_from_row(root, row, TOOLS[tool], "assistant", result.status,
                                   result.confirmed_segments, field, identifier, audit), "toolcalls.jsonl", row)
        _audit_linkage(run_id, transcript, toolcalls, audit)

    return sorted(messages, key=_message_order)


def _message_order(message):
    return (message.timestamp_utc.removesuffix("Z"), message.speaker_role == "assistant",
            message.run_id, message.source_file, message.source_line)


def _make_chunk(turns, session_id):
    entries = [entry for turn in turns for entry in turn]
    messages = [message for message, _ in entries]
    first, last = messages[0], messages[-1]
    chunk_id = hashlib.sha256(f"chunk:{first.msg_uid}:{last.msg_uid}".encode("ascii")).hexdigest()
    dialogue = []
    for message, instant in entries:
        speaker = "用户" if message.speaker_role == "user" else "助手"
        dialogue.append(f"[{shanghai_minute(instant)}] {speaker}: {message.content_clean}")
    return DialogueChunk(
        chunk_id=chunk_id,
        session_id=session_id,
        run_ids=sorted({message.run_id for message in messages}),
        local_dates=sorted({message.local_date for message in messages}),
        channels=sorted({message.channel for message in messages}),
        start_ts_utc=first.timestamp_utc,
        end_ts_utc=last.timestamp_utc,
        turn_count=len(turns),
        msg_uids=[message.msg_uid for message in messages],
        source_refs=[source_ref(message) for message in messages],
        text="\n".join(dialogue),
    )


def build_chunks(messages, chunk_turns=3) -> list[DialogueChunk]:
    """Group turns by adjacent-message gaps and keep every message exactly once."""
    if type(chunk_turns) is not int or chunk_turns < 1:
        raise ValueError("chunk_turns must be positive")
    chunks = []
    turns = []
    session_id = None
    previous_instant = None
    previous_fraction = ""
    previous_role = None
    for message in sorted(messages, key=_message_order):
        instant, fraction = timestamp(message.timestamp_utc)
        gap = (instant - previous_instant).total_seconds() if previous_instant is not None else 0
        if session_id is None or gap > SESSION_GAP_SECONDS or (
            gap == SESSION_GAP_SECONDS and fraction >= previous_fraction
        ):
            if turns:
                chunks.append(_make_chunk(turns, session_id))
            turns = []
            session_id = hashlib.sha256(f"session:{message.msg_uid}".encode("ascii")).hexdigest()
        if not turns or (message.speaker_role == "user" and previous_role == "assistant"):
            if len(turns) == chunk_turns:
                chunks.append(_make_chunk(turns, session_id))
                turns = []
            turns.append([])
        turns[-1].append((message, instant))
        previous_instant, previous_fraction, previous_role = instant, fraction, message.speaker_role
    if turns:
        chunks.append(_make_chunk(turns, session_id))
    return chunks
