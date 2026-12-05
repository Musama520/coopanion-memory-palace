"""Memory Palace Phase 1 — 冻结共享数据契约。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class ChatMessage:
    """统一后的单条聊天消息（对应 JSONL 单行）。"""

    timestamp: str | None
    speaker: str
    content: str
    index: int = 0

    def to_jsonl_dict(self) -> dict[str, str | None]:
        return {
            "timestamp": self.timestamp,
            "speaker": self.speaker,
            "content": self.content,
        }


@dataclass(frozen=True)
class MessageSlice:
    """按自然日与字符上限顺序切分后的消息分片。"""

    slice_id: str
    day: str
    part_index: int
    messages: tuple[ChatMessage, ...]
    char_count: int

    def render_text(self) -> str:
        lines: list[str] = []
        for msg in self.messages:
            ts = msg.timestamp or "unknown-time"
            lines.append(f"[{ts}] {msg.speaker}: {msg.content}")
        return "\n".join(lines)


@dataclass
class MemoryItem:
    """独立记忆条目（核心记忆库与 Obsidian Markdown 的统一基本单元）。"""

    memory_id: str
    title: str
    updated_at: str
    content: str
    tags: list[str] = field(default_factory=list)
    source_slices: list[str] = field(default_factory=list)
    version: int = 1
    dedup_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RetrievedMemory:
    """单条检索命中的记忆片段及其评分细节。"""

    memory_id: str
    title: str
    updated_at: str
    content: str
    score: float
    coverage: float
    max_idf: float
    matched_terms: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["matched_terms"] = list(self.matched_terms)
        return data


@dataclass(frozen=True)
class RetrievalResult:
    """一次记忆检索的完整结果。"""

    query: str
    hits: tuple[RetrievedMemory, ...]
    no_match: bool
    query_terms: tuple[str, ...] = ()
    candidate_count: int = 0
    gate_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "no_match": self.no_match,
            "candidate_count": self.candidate_count,
            "gate_reason": self.gate_reason,
            "query_terms": list(self.query_terms),
            "hits": [hit.to_dict() for hit in self.hits],
        }


@dataclass(frozen=True)
class InjectionBundle:
    """上下文注入产物与精确长度统计。"""

    query: str
    context_text: str
    injected_chars: int
    injected_tokens_est: int
    included_memory_ids: tuple[str, ...]
    memory_missing: bool
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "context_text": self.context_text,
            "injected_chars": self.injected_chars,
            "injected_tokens_est": self.injected_tokens_est,
            "included_memory_ids": list(self.included_memory_ids),
            "memory_missing": self.memory_missing,
            "truncated": self.truncated,
        }


@dataclass(frozen=True)
class AnswerResult:
    """端到端问答单次运行结果。"""

    question: str
    retrieved_memories: tuple[RetrievedMemory, ...]
    no_match: bool
    injected_chars: int
    injected_tokens_est: int
    context_text: str
    answer: str
    used_memory_ids: tuple[str, ...]
    provider_mode: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "retrieved_memories": [m.to_dict() for m in self.retrieved_memories],
            "no_match": self.no_match,
            "injected_chars": self.injected_chars,
            "injected_tokens_est": self.injected_tokens_est,
            "context_text": self.context_text,
            "answer": self.answer,
            "used_memory_ids": list(self.used_memory_ids),
            "provider_mode": self.provider_mode,
        }
