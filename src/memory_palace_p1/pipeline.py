"""Memory Palace Phase 1 端到端核心管线集成。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any

from .extraction import ANSWER_SYSTEM_PROMPT, MemoryExtractor, OpenAICompatibleConfig, OpenAICompatibleLLMClient
from .extraction.extractor import JSONLLMProtocol
from .injection import ContextInjector
from .models import AnswerResult, InjectionBundle, MemoryItem, MessageSlice, RetrievalResult
from .retrieval import MemoryRetriever, RetrievalConfig
from .store import CoreMemoryStore

_INJECTED_LINE_RE = re.compile(r"^- \[(?P<mid>[^\]]+)\]\s*(?P<rest>.*)$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _extract_injected_entries(context_text: str) -> dict[str, str]:
    """仅从实际进入注入上下文的文本中解析每条记忆的正文片段（绝不回读未截断原文）。"""
    entries: dict[str, str] = {}
    for line in context_text.splitlines():
        m = _INJECTED_LINE_RE.match(line.strip())
        if not m:
            continue
        mid = m.group("mid").strip()
        rest = m.group("rest").strip()
        if "）：" not in rest:
            continue
        body = rest.split("）：", 1)[1].strip()
        if body and body != "...":
            entries[mid] = body
    return entries


class GroundedResponder:
    """记忆问答生成器：支持真实 OpenAI-Compatible 模型与零依赖忠实证据模式。

    严格遵守注入预算单源原则：
    - 真实 LLM 请求只接收已被 ContextInjector 计量并裁剪的 `injected_context` 及非正文元数据（`allowed_memory_ids`），
      绝不再附带第二份完整未截断正文。
    - 离线确定性回答只从实际进入 `injection.context_text` 的片段中构造；若无任何有效片段进入上下文则拒答。
    """

    def __init__(self, llm_client: JSONLLMProtocol | None = None):
        self.llm_client = llm_client
        self.provider_mode = "live_llm" if llm_client is not None else "local_deterministic"

    def respond(
        self,
        question: str,
        retrieval: RetrievalResult,
        injection: InjectionBundle,
        *,
        call_id: str = "answer",
    ) -> tuple[str, tuple[str, ...]]:
        effective_missing = injection.memory_missing or not injection.included_memory_ids
        if self.llm_client is not None:
            payload = {
                "question": question,
                "memory_missing": effective_missing,
                "injected_context": injection.context_text,
                "allowed_memory_ids": list(injection.included_memory_ids),
            }
            raw = self.llm_client.complete_json(ANSWER_SYSTEM_PROMPT, payload, call_id=call_id)
            answer_text = str(raw.get("answer", "")).strip()
            used_raw = raw.get("used_memory_ids") or []
            allowed_ids = set(injection.included_memory_ids)
            used_ids = tuple(str(i) for i in used_raw if str(i) in allowed_ids)
            if not answer_text:
                raise ValueError("LLM 问答返回空 answer")
            return answer_text, used_ids

        # 离线忠实证据模式：严格依赖实际进入 injection.context_text 的文本片段，零越界回读
        if effective_missing or not retrieval.hits:
            return "当前核心记忆库中没有与该问题相关的记录，无法确认答案。", ()

        injected_entries = _extract_injected_entries(injection.context_text)
        included_set = set(injection.included_memory_ids)
        selected = [
            h for h in retrieval.hits
            if h.memory_id in included_set and h.memory_id in injected_entries
        ]
        if not selected:
            return "当前核心记忆库中没有与该问题相关的记录，无法确认答案。", ()

        primary = selected[0]
        primary_injected = injected_entries[primary.memory_id]
        if len(selected) == 1 or primary.score >= selected[1].score * 1.35:
            answer = f"根据核心记忆（{primary.memory_id} · {primary.title}）：{primary_injected}"
            return answer, (primary.memory_id,)

        parts = [f"【{h.title}】{injected_entries[h.memory_id]}" for h in selected[:2]]
        answer = "根据核心记忆库检索结果：" + "；".join(parts)
        return answer, tuple(h.memory_id for h in selected[:2])


class MemoryPalacePipeline:
    """Phase 1 静态样本端到端核心管线。"""

    def __init__(
        self,
        vault_dir: str | Path,
        *,
        llm_client: JSONLLMProtocol | None = None,
        retrieval_config: RetrievalConfig | None = None,
        default_max_context_chars: int = 1500,
    ):
        self.vault_dir = Path(vault_dir)
        self.store = CoreMemoryStore(self.vault_dir)
        self.extractor = MemoryExtractor(llm_client=llm_client)
        self.retriever = MemoryRetriever(config=retrieval_config)
        self.injector = ContextInjector(default_max_chars=default_max_context_chars)
        self.responder = GroundedResponder(llm_client=llm_client)
        self.provider_mode = self.extractor.provider_mode
        self.run_events: list[dict[str, Any]] = []

    @classmethod
    def from_openai_config(
        cls,
        vault_dir: str | Path,
        *,
        config_path: str | Path | None = None,
        trace_dir: str | Path | None = None,
    ) -> "MemoryPalacePipeline":
        cfg = (
            OpenAICompatibleConfig.from_json_file(config_path)
            if config_path is not None
            else OpenAICompatibleConfig.from_env()
        )
        client = OpenAICompatibleLLMClient(cfg, trace_dir=Path(trace_dir) if trace_dir else None)
        return cls(vault_dir, llm_client=client)

    def ingest_slices(self, slices: list[MessageSlice]) -> dict[str, Any]:
        """对已切分的消息分片执行记忆提取压缩并写入 Obsidian 核心记忆库。"""
        created = 0
        updated = 0
        skipped = 0
        slice_logs: list[dict[str, Any]] = []

        for msg_slice in slices:
            existing = self.store.list_all()
            ops = self.extractor.extract(msg_slice, existing)
            applied: list[dict[str, Any]] = []
            for op in ops:
                res = self.store.apply_operation(op)
                applied.append(res)
                if res["action"] == "created":
                    created += 1
                elif res["action"] == "updated":
                    updated += 1
                else:
                    skipped += 1
            entry = {
                "stage": "extract_and_store",
                "timestamp": _utc_now(),
                "slice_id": msg_slice.slice_id,
                "day": msg_slice.day,
                "message_count": len(msg_slice.messages),
                "char_count": msg_slice.char_count,
                "operations": applied,
            }
            slice_logs.append(entry)
            self.run_events.append(entry)

        summary = {
            "provider_mode": self.provider_mode,
            "slice_count": len(slices),
            "created": created,
            "updated": updated,
            "skipped": skipped,
            "total_memories": len(self.store.list_all()),
            "vault_dir": str(self.vault_dir),
            "slice_logs": slice_logs,
        }
        return summary

    def ingest_and_build(
        self,
        input_path: str | Path,
        *,
        max_slice_chars: int = 4000,
    ) -> dict[str, Any]:
        """读取静态聊天样本 -> 切片 -> 提取压缩 -> 核心记忆库入库 -> Obsidian Markdown 写入。"""
        # 按契约从 Codex 负责的 ingestion 子包延迟导入
        from .ingestion import load_messages, slice_messages

        messages = load_messages(input_path)
        slices = slice_messages(messages, max_chars=max_slice_chars)
        self.run_events.append(
            {
                "stage": "ingest_and_slice",
                "timestamp": _utc_now(),
                "input_path": str(input_path),
                "message_count": len(messages),
                "slice_count": len(slices),
                "max_slice_chars": max_slice_chars,
            }
        )
        result = self.ingest_slices(slices)
        result["input_path"] = str(input_path)
        result["message_count"] = len(messages)
        return result

    def update_memory(
        self,
        memory_id: str,
        *,
        title: str | None = None,
        content: str | None = None,
        tags: list[str] | None = None,
    ) -> MemoryItem:
        """按 memory_id 精确定位并更新单条核心记忆，同步回写 Obsidian Markdown。"""
        item = self.store.update(memory_id, title=title, content=content, tags=tags)
        self.run_events.append(
            {
                "stage": "manual_update",
                "timestamp": _utc_now(),
                "memory_id": item.memory_id,
                "version": item.version,
                "title": item.title,
            }
        )
        return item

    def answer(
        self,
        question: str,
        *,
        top_k: int = 3,
        max_context_chars: int = 1500,
        call_id: str = "answer",
    ) -> AnswerResult:
        """执行记忆检索 -> 上下文注入 -> 有依据回答。"""
        memories = self.store.list_all()
        retrieval = self.retriever.retrieve(question, memories, top_k=top_k)
        injection = self.injector.build(question, retrieval, max_chars=max_context_chars)
        answer_text, used_ids = self.responder.respond(
            question,
            retrieval,
            injection,
            call_id=call_id,
        )
        result = AnswerResult(
            question=question,
            retrieved_memories=retrieval.hits,
            no_match=retrieval.no_match,
            injected_chars=injection.injected_chars,
            injected_tokens_est=injection.injected_tokens_est,
            context_text=injection.context_text,
            answer=answer_text,
            used_memory_ids=used_ids,
            provider_mode=self.provider_mode,
        )
        self.run_events.append(
            {
                "stage": "query_and_answer",
                "timestamp": _utc_now(),
                "question": question,
                "no_match": retrieval.no_match,
                "gate_reason": retrieval.gate_reason,
                "retrieved_ids": [h.memory_id for h in retrieval.hits],
                "injected_chars": injection.injected_chars,
                "injected_tokens_est": injection.injected_tokens_est,
                "used_memory_ids": list(used_ids),
                "provider_mode": self.provider_mode,
            }
        )
        return result

    def save_run_log(self, output_dir: str | Path) -> tuple[Path, Path]:
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        json_path = out / "e2e_run_log.json"
        md_path = out / "e2e_run_log.md"
        payload = {
            "provider_mode": self.provider_mode,
            "vault_dir": str(self.vault_dir),
            "memory_count": len(self.store.list_all()),
            "events": self.run_events,
        }
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        lines = [
            "# Memory Palace Phase 1 — 端到端运行日志",
            "",
            f"- 运行模式 (`provider_mode`)：`{self.provider_mode}`",
            f"- 核心记忆 Vault：`{self.vault_dir}`",
            f"- 当前独立记忆条目数：**{len(self.store.list_all())}**",
            f"- 记录事件总数：**{len(self.run_events)}**",
            "",
            "## 执行轨迹",
            "",
        ]
        for idx, ev in enumerate(self.run_events, start=1):
            stage = ev.get("stage", "unknown")
            ts = ev.get("timestamp", "")
            if stage == "ingest_and_slice":
                lines.append(
                    f"{idx}. `{ts}` **[读取与切片]** 输入 `{ev['input_path']}` -> "
                    f"{ev['message_count']} 条消息，切分为 {ev['slice_count']} 个分片（上限 {ev['max_slice_chars']} 字符）。"
                )
            elif stage == "extract_and_store":
                ops = ev.get("operations", [])
                op_desc = ", ".join(f"{o['action']}:{o.get('memory_id')}" for o in ops) or "无新记忆写入"
                lines.append(
                    f"{idx}. `{ts}` **[提取与入库]** 分片 `{ev['slice_id']}`（{ev['message_count']} 条消息 / "
                    f"{ev['char_count']} 字符）-> {op_desc}。"
                )
            elif stage == "query_and_answer":
                ids = ", ".join(ev.get("retrieved_ids", [])) or "无匹配"
                lines.append(
                    f"{idx}. `{ts}` **[检索与注入]** 问题：「{ev['question']}」 -> "
                    f"`no_match={ev['no_match']}`（{ev['gate_reason']}），召回 `[{ids}]`，"
                    f"注入长度 {ev['injected_chars']} 字符 / 约 {ev['injected_tokens_est']} tokens。"
                )
            else:
                lines.append(f"{idx}. `{ts}` **[{stage}]** `{json.dumps(ev, ensure_ascii=False)}`")
        lines.append("")
        md_path.write_text("\n".join(lines), encoding="utf-8")
        return json_path, md_path
