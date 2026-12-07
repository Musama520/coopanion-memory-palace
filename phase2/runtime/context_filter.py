"""Exact provenance filtering and temporary Cortico context replacement."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar
from uuid import uuid4

if TYPE_CHECKING:
    from memory_palace_p1.models import RetrievedMemory

INDEX_META_NAME = "phase2_index_meta.json"
EXTERNAL_EVENT_FRAME = "external_event_frame"
# 与宿主 memory_palace_hook.ts 保持一致：仅将真实用户对话事件计入对话轮次窗口。
CHAT_EVENT_TYPES = frozenset({
    "qq.message",
    "desktop-pet.message",
    "wechat.message",
    "desktop-pet.answer",
    "console.message",
})
Record = TypeVar("Record")


def _pointer(value):
    if isinstance(value, str):
        return value.strip()
    if type(value) is int:
        return str(value)
    return ""


def pointer_set(values):
    if not isinstance(values, (list, tuple, set, frozenset)):
        raise ValueError("expected a collection of source pointers")
    return {pointer for value in values if (pointer := _pointer(value))}


@dataclass
class MemoryPointers:
    msg_uids: set[str]
    run_ids: set[str]
    cursors: set[str]
    call_ids: set[str]
    source_refs: list[dict]


@dataclass
class PointerIndex:
    memories: dict[str, MemoryPointers]
    by_cursor: dict[str, set[str]]
    by_call_id: dict[str, set[str]]


def build_pointer_index(metadata_path: Path, corpus_messages_path: Path | None = None) -> PointerIndex:
    """Join indexed references to normalized corpus rows by stable message UID."""
    with metadata_path.open(encoding="utf-8") as stream:
        memories = json.load(stream)["memories"]

    index = PointerIndex({}, {}, {})
    corpus_by_uid = {}

    def register(row, uid):
        cursor = _pointer(row.get("source_cursor"))
        call_id = _pointer(row.get("call_id"))
        if uid and cursor:
            index.by_cursor.setdefault(cursor, set()).add(uid)
        if uid and call_id:
            index.by_call_id.setdefault(call_id, set()).add(uid)

    if corpus_messages_path is None:
        sibling = metadata_path.parent.parent / "corpus" / "messages.jsonl"
        if sibling.is_file():
            corpus_messages_path = sibling
    if corpus_messages_path is not None:
        with corpus_messages_path.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                row = json.loads(line)
                uid = _pointer(row["msg_uid"])
                if not uid:
                    raise ValueError("missing corpus message UID")
                register(row, uid)
                corpus_by_uid.setdefault(uid, []).append(row)

    for memory_id, metadata in memories.items():
        refs = metadata["source_refs"]
        if not isinstance(refs, list):
            raise ValueError("invalid source references")
        msg_uids = pointer_set(metadata["msg_uids"])
        pointers = MemoryPointers(msg_uids, pointer_set(metadata["run_ids"]),
                                  pointer_set(metadata.get("cursors", [])),
                                  pointer_set(metadata.get("call_ids", [])), refs)
        for ref in refs:
            uid = _pointer(ref.get("msg_uid"))
            if uid:
                msg_uids.add(uid)
            register(ref, uid)
        rows = [*refs, *(row for uid in msg_uids for row in corpus_by_uid.get(uid, ()))]
        for row in rows:
            for key, values in (("run_id", pointers.run_ids), ("source_cursor", pointers.cursors),
                                ("call_id", pointers.call_ids)):
                if value := _pointer(row.get(key)):
                    values.add(value)
        index.memories[memory_id] = pointers
    return index


@dataclass(frozen=True)
class DedupResult:
    hits: tuple["RetrievedMemory", ...]
    mode: str
    fail_open: bool
    reason: str
    excluded_msg_uids: frozenset[str]
    retrieved_msg_uids: frozenset[str]
    excluded_overlap_count: int


def filter_hits(
    hits: Sequence["RetrievedMemory"],
    index: PointerIndex,
    *,
    current_window_msg_uids: set[str],
    current_window_cursors: set[str],
    current_window_call_ids: set[str],
    current_run_id: str | None,
) -> DedupResult:
    exact = bool(current_window_msg_uids or current_window_cursors or current_window_call_ids)
    if not exact and not current_run_id:
        return DedupResult((), "refused_no_pointers", True, "missing_source_pointers",
                           frozenset(), frozenset(), 0)

    excluded = set(current_window_msg_uids)
    for cursor in current_window_cursors:
        excluded.update(index.by_cursor.get(cursor, ()))
    for call_id in current_window_call_ids:
        excluded.update(index.by_call_id.get(call_id, ()))

    kept = []
    retrieved = set()
    for hit in hits:
        source = index.memories[hit.memory_id]
        if exact:
            overlap = bool(source.msg_uids & excluded or source.cursors & current_window_cursors
                           or source.call_ids & current_window_call_ids)
        else:
            overlap = current_run_id in source.run_ids
        if not overlap:
            kept.append(hit)
            retrieved.update(source.msg_uids)
    assert retrieved.isdisjoint(excluded)
    return DedupResult(tuple(kept), "exact_pointers" if exact else "run_fallback", False,
                       "passed" if kept else "no_hits_after_dedup",
                       frozenset(excluded), frozenset(retrieved), len(hits) - len(kept))


def _get(value, key, default=None):
    if isinstance(value, Mapping):
        return value.get(key, default)
    return getattr(value, key, default)


def _frame_events(context):
    events = _get(_get(context, "frame"), "events")
    if isinstance(events, Sequence) and not isinstance(events, (str, bytes)) and len(events) > 0:
        return events
    return None


def _is_chat_event(event) -> bool:
    tags = _get(event, "tags")
    if isinstance(tags, (list, tuple, set, frozenset)) and "snapshot" in tags:
        return False
    event_type = _get(event, "type")
    return isinstance(event_type, str) and event_type in CHAT_EVENT_TYPES


def _item_text(item) -> str:
    content = _get(item, "content")
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
        parts = []
        for part in content:
            text = _get(part, "text")
            if isinstance(text, str):
                parts.append(text)
                continue
            refusal = _get(part, "refusal")
            if isinstance(refusal, str):
                parts.append(refusal)
        return "".join(parts)
    return ""


@dataclass(frozen=True)
class ContextBounds:
    start: int
    end: int
    insert_at: int


def context_bounds(
    records: Sequence[Record],
    recent_window_turns: int = 10,
    prune_chunk_size: int = 6,
) -> ContextBounds | None:
    """Compute chunked pruning bounds and a safe postfix injection boundary."""
    if recent_window_turns < 1 or prune_chunk_size < 1:
        return None
    prefix_end = 0
    uncertain_start = len(records)
    tools = {}
    event_ids = set()
    frame_has_chat: dict[str, bool] = {}
    for i, entry in enumerate(records):
        item = _get(entry, "item", entry)
        context = _get(entry, "context")
        kind = _get(item, "type")
        if _get(context, "head") is True or _get(item, "role") in ("system", "developer"):
            prefix_end = i + 1
        if any(status not in (None, "completed") for status in
               (_get(item, "status"), _get(context, "responseStatus"))):
            uncertain_start = min(uncertain_start, i)
        if kind in ("function_call", "function_call_output"):
            call_id = _get(item, "call_id")
            if not call_id:
                uncertain_start = min(uncertain_start, i)
                continue
            tools.setdefault(call_id, []).append((i, kind))
            if kind == "function_call" and _get(item, "name") == EXTERNAL_EVENT_FRAME:
                event_ids.add(call_id)
            if kind == "function_call_output":
                events = _frame_events(context)
                if events:
                    has_chat = any(_is_chat_event(event) for event in events)
                    frame_has_chat[call_id] = frame_has_chat.get(call_id, False) or has_chat

    # A cut between a call and its output would split the pair.
    crossings = [0] * (len(records) + 1)
    for group in tools.values():
        first, last = group[0][0], group[-1][0]
        crossings[first + 1] += 1
        crossings[last + 1] -= 1
        if len(group) != 2 or [kind for _, kind in group] != ["function_call", "function_call_output"]:
            uncertain_start = min(uncertain_start, first)

    starts = []
    open_crossings = 0
    has_response = True
    prev_response_id = None
    for i, entry in enumerate(records):
        open_crossings += crossings[i]
        item = _get(entry, "item", entry)
        context = _get(entry, "context")
        kind, role = _get(item, "type"), _get(item, "role")
        response_id = _get(context, "responseId")
        same_response = response_id is not None and response_id == prev_response_id
        prev_response_id = response_id
        if _get(context, "head") is True or _get(context, "ephemeral") is True or role in ("system", "developer"):
            continue
        events = _frame_events(context)
        call_id = _get(item, "call_id")
        is_event_call = kind == "function_call" and call_id in event_ids
        is_event_output = kind == "function_call_output" and (call_id in event_ids or bool(events))
        is_input = role == "user" or is_event_call or is_event_output
        if is_input:
            if has_response:
                starts.append({
                    "index": i,
                    "safe": open_crossings == 0 and not same_response,
                    "has_dialogue": False,
                    "has_non_chat_frame": False,
                })
            current = starts[-1]
            if role == "user":
                if events:
                    if any(_is_chat_event(event) for event in events):
                        current["has_dialogue"] = True
                    else:
                        current["has_non_chat_frame"] = True
                elif not _item_text(item).lstrip().startswith("[system]"):
                    current["has_dialogue"] = True
            elif is_event_output:
                if events:
                    if any(_is_chat_event(event) for event in events):
                        current["has_dialogue"] = True
                    else:
                        current["has_non_chat_frame"] = True
                else:
                    current["has_dialogue"] = True
            elif is_event_call:
                if frame_has_chat.get(call_id) is False:
                    current["has_non_chat_frame"] = True
                else:
                    current["has_dialogue"] = True
            has_response = False
        else:
            has_response = True

    post_prefix = [turn for turn in starts if turn["index"] >= prefix_end]
    if not post_prefix:
        return None
    safe_starts = [turn["index"] for turn in post_prefix if turn["safe"]]
    if not safe_starts:
        return None
    # 仅按真实对话轮次计算裁剪台阶，避免 gaming.observation 等非对话观测帧挤占最近对话窗口。
    dialogue_turns = [turn for turn in post_prefix if turn["has_dialogue"] or not turn["has_non_chat_frame"]]
    drop_turns = (max(0, len(dialogue_turns) - recent_window_turns) // prune_chunk_size) * prune_chunk_size
    target_index = dialogue_turns[drop_turns]["index"] if drop_turns > 0 else post_prefix[0]["index"]
    limit = min(target_index, uncertain_start)
    safe_cuts = [i for i in safe_starts if i <= limit]
    if not safe_cuts:
        return None
    return ContextBounds(start=safe_cuts[0], end=safe_cuts[-1], insert_at=safe_starts[-1])


def replacement_bounds(
    records: Sequence[Record],
    recent_window_turns: int = 10,
    prune_chunk_size: int = 6,
) -> tuple[int, int] | None:
    """Find a range of old turns between the protected prefix and an atomic recent suffix."""
    bounds = context_bounds(records, recent_window_turns, prune_chunk_size)
    return None if bounds is None else (bounds.start, bounds.end)


def replace_historical_context(
    records: Sequence[Record],
    injected_text: str,
    *,
    recent_window_turns: int = 10,
    prune_chunk_size: int = 6,
    always_prune: bool = True,
    max_injection_chars: int = 1500,
    enabled: bool = True,
    fail_open: bool = False,
    accepted: bool = True,
    dedup_mode: str | None = None,
) -> Sequence[Record | dict]:
    """Build a request-only view with chunked pruning and postfix memory injection."""
    if not enabled:
        return records
    bounds = context_bounds(records, recent_window_turns, prune_chunk_size)
    if bounds is None:
        return records
    can_inject = (
        not fail_open
        and accepted
        and dedup_mode != "refused_no_pointers"
        and bool(injected_text.strip())
        and len(injected_text) <= max_injection_chars
        and len(injected_text.encode("utf-16-le", errors="surrogatepass")) // 2 <= max_injection_chars
    )
    if not can_inject:
        if always_prune and bounds.end > bounds.start:
            return [*records[:bounds.start], *records[bounds.end:]]
        return records
    entry = {
        "version": 2,
        "item": {"type": "message", "id": f"msg_{uuid4()}", "status": "completed", "role": "user",
                 "content": [{"type": "input_text", "text": injected_text}]},
        "context": {"ephemeral": True},
    }
    return [*records[:bounds.start], *records[bounds.end:bounds.insert_at], entry, *records[bounds.insert_at:]]
