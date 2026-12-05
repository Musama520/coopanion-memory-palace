"""静态聊天记录读取、多格式解析与 JSONL 格式统一。"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
from typing import Any, Iterable

from ..models import ChatMessage

# 支持原始纯文本/Markdown 聊天导出行：
#   [2026-11-01 09:15:00] 林晚: 内容
#   [2026-11-01T09:15:00+08:00] 林晚：内容
#   2026-11-01 09:15 林晚: 内容
_RAW_TS_LINE = re.compile(
    r"^\s*(?:\[(?P<ts_br>[^\]]+)\]|(?P<ts_plain>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?))\s+"
    r"(?P<speaker>[^:：\n]{1,40})\s*[:：]\s*(?P<content>.+?)\s*$"
)
_RAW_NO_TS_LINE = re.compile(
    r"^\s*(?P<speaker>[^:：\[\]\n]{1,40})\s*[:：]\s*(?P<content>.+?)\s*$"
)


def normalize_timestamp(value: Any) -> str | None:
    """将时间字段统一归一化为 ISO 8601 字符串；缺失或空串返回 None，非法格式抛 ValueError。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"timestamp 必须为字符串或 None，实际收到: {type(value).__name__}")
    raw = value.strip()
    if not raw:
        return None

    candidate = raw.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        raise ValueError(f"非法 ISO 8601 时间格式: {raw!r}") from None

    # 若原始只给了日期 YYYY-MM-DD，保持标准 ISO 8601 日期串；否则输出完整 ISO 时间串
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return raw
    return dt.isoformat()


def normalize_message(raw: dict[str, Any], index: int = 0) -> ChatMessage:
    """校验并归一化单条消息字典为统一的 ChatMessage。"""
    if not isinstance(raw, dict):
        raise ValueError(f"第 {index + 1} 条消息必须为 JSON 对象")

    timestamp = normalize_timestamp(raw.get("timestamp"))
    speaker_val = raw.get("speaker")
    content_val = raw.get("content")

    if not isinstance(speaker_val, str) or not speaker_val.strip():
        raise ValueError(f"第 {index + 1} 条消息缺少非空 speaker 字段")
    if not isinstance(content_val, str) or not content_val.strip():
        raise ValueError(f"第 {index + 1} 条消息缺少非空 content 字段")

    return ChatMessage(
        timestamp=timestamp,
        speaker=speaker_val.strip(),
        content=content_val.strip(),
        index=index,
    )


def load_jsonl(path: str | Path) -> list[ChatMessage]:
    """读取标准 JSONL 静态聊天记录文件，严格保留原始顺序。"""
    file_path = Path(path)
    messages: list[ChatMessage] = []
    with file_path.open("r", encoding="utf-8-sig") as handle:
        for line_no, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                raw = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{file_path.name} 第 {line_no} 行 JSON 解析失败: {exc.msg}") from None
            messages.append(normalize_message(raw, index=len(messages)))
    return messages


def load_raw_text(path: str | Path) -> list[ChatMessage]:
    """读取简单纯文本/Markdown 导出聊天记录并转换为统一 ChatMessage 列表。"""
    file_path = Path(path)
    messages: list[ChatMessage] = []
    with file_path.open("r", encoding="utf-8-sig") as handle:
        for line_no, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("---"):
                continue
            m_ts = _RAW_TS_LINE.match(stripped)
            if m_ts:
                ts_raw = (m_ts.group("ts_br") or m_ts.group("ts_plain") or "").strip()
                messages.append(
                    normalize_message(
                        {
                            "timestamp": ts_raw,
                            "speaker": m_ts.group("speaker"),
                            "content": m_ts.group("content"),
                        },
                        index=len(messages),
                    )
                )
                continue
            m_no_ts = _RAW_NO_TS_LINE.match(stripped)
            if m_no_ts:
                messages.append(
                    normalize_message(
                        {
                            "timestamp": None,
                            "speaker": m_no_ts.group("speaker"),
                            "content": m_no_ts.group("content"),
                        },
                        index=len(messages),
                    )
                )
                continue
            raise ValueError(f"{file_path.name} 第 {line_no} 行无法解析为聊天消息: {stripped!r}")
    return messages


def load_messages(path: str | Path) -> list[ChatMessage]:
    """根据扩展名自动读取 `.jsonl` 或原始纯文本/Markdown 聊天记录。"""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"未找到聊天样本文件: {file_path}")
    suffix = file_path.suffix.lower()
    if suffix == ".jsonl":
        return load_jsonl(file_path)
    return load_raw_text(file_path)


def export_jsonl(messages: Iterable[ChatMessage], output_path: str | Path) -> Path:
    """将 ChatMessage 序列导出为标准 UTF-8 JSONL（每行仅含 timestamp/speaker/content）。"""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(msg.to_jsonl_dict(), ensure_ascii=False)
        for msg in messages
    ]
    out.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return out
