"""Normalized messages and turn-based dialogue chunks."""

from dataclasses import dataclass
from typing import Literal, TypedDict


class SourceRef(TypedDict):
    msg_uid: str
    run_id: str
    source_file: str
    source_line: int
    call_id: str | None


@dataclass(frozen=True)
class StandardMessage:
    msg_uid: str
    run_id: str
    channel: Literal["qq", "wechat", "desktop_typed", "console"]
    speaker_role: Literal["user", "assistant"]
    direction: Literal["inbound", "outbound"]
    timestamp_utc: str
    local_date: str
    content_clean: str
    delivery_status: Literal["delivered", "partial", "failed", "unconfirmed", "historical"]
    source_file: str
    source_line: int
    source_cursor: str | None
    call_id: str | None
    text_hash: str


@dataclass(frozen=True)
class DialogueChunk:
    chunk_id: str
    session_id: str
    run_ids: list[str]
    local_dates: list[str]
    channels: list[str]
    start_ts_utc: str
    end_ts_utc: str
    turn_count: int
    msg_uids: list[str]
    source_refs: list[SourceRef]
    text: str
