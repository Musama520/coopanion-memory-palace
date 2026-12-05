"""聊天切片器：优先按自然日组织，单日超限时按时间/消息原顺序继续切分。"""

from __future__ import annotations

from typing import Sequence

from ..models import ChatMessage, MessageSlice


def _day_bucket(msg: ChatMessage) -> str:
    if msg.timestamp and len(msg.timestamp) >= 10:
        return msg.timestamp[:10]
    return "unknown-date"


def _rendered_line_len(msg: ChatMessage) -> int:
    ts = msg.timestamp or "unknown-time"
    return len(f"[{ts}] {msg.speaker}: {msg.content}")


def slice_messages(
    messages: Sequence[ChatMessage],
    *,
    max_chars: int = 4000,
) -> list[MessageSlice]:
    """按自然日优先、单日超限按原顺序继续切分，严格保留消息原始顺序。

    规则：
    1. 连续同自然日（`YYYY-MM-DD`，缺失时间归入 `unknown-date`）聚为同一组，不打乱跨日顺序；
    2. 单日累计渲染字符数超过 `max_chars` 时，按原顺序拆分为连续分片（`part_index = 1, 2, ...`）；
    3. 单条消息自身超过 `max_chars` 时独立成片，不截断、不丢消息。
    """
    if max_chars <= 0:
        raise ValueError("max_chars 必须为正整数")
    if not messages:
        return []

    slices: list[MessageSlice] = []
    day_part_counter: dict[str, int] = {}

    current_day: str | None = None
    current_msgs: list[ChatMessage] = []
    current_chars = 0

    def flush() -> None:
        nonlocal current_msgs, current_chars
        if not current_msgs or current_day is None:
            return
        part_idx = day_part_counter.get(current_day, 0) + 1
        day_part_counter[current_day] = part_idx
        slices.append(
            MessageSlice(
                slice_id=f"{current_day}#p{part_idx}",
                day=current_day,
                part_index=part_idx,
                messages=tuple(current_msgs),
                char_count=current_chars,
            )
        )
        current_msgs = []
        current_chars = 0

    for msg in messages:
        day = _day_bucket(msg)
        line_len = _rendered_line_len(msg)

        if current_day is not None and day != current_day:
            flush()

        current_day = day
        additional = line_len if not current_msgs else (1 + line_len)

        if current_msgs and (current_chars + additional > max_chars):
            flush()
            current_msgs.append(msg)
            current_chars = line_len
        else:
            current_msgs.append(msg)
            current_chars += additional

    flush()
    return slices
