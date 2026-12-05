"""上下文注入模块：严格预算裁剪、长度统计与记忆缺失拒答护栏。"""

from __future__ import annotations

from ..models import InjectionBundle, RetrievalResult
from ..retrieval.tokenizer import estimate_tokens

_NO_MATCH_CONTEXT = (
    "[记忆检索结果：无匹配]\n"
    "核心记忆库中未检索到与当前问题相关的记录。\n"
    "要求：请直接说明记忆库中没有相关记录、无法确认答案，严禁猜测或编造。"
)


class ContextInjector:
    """将检索命中的记忆按预算拼装为可注入上下文，并记录精确长度指标。"""

    def __init__(self, default_max_chars: int = 1500):
        if default_max_chars < 120:
            raise ValueError("default_max_chars 不得小于 120")
        self.default_max_chars = default_max_chars

    def build(
        self,
        query: str,
        retrieval: RetrievalResult,
        *,
        max_chars: int | None = None,
    ) -> InjectionBundle:
        budget = max_chars if max_chars is not None else self.default_max_chars
        if budget < 120:
            raise ValueError("max_chars 不得小于 120")

        if retrieval.no_match or not retrieval.hits:
            text = _NO_MATCH_CONTEXT[:budget]
            return InjectionBundle(
                query=query,
                context_text=text,
                injected_chars=len(text),
                injected_tokens_est=estimate_tokens(text),
                included_memory_ids=(),
                memory_missing=True,
                truncated=len(_NO_MATCH_CONTEXT) > budget,
            )

        header = "[已召回核心记忆（仅作事实参考，严禁超越此范围推断）]\n"
        lines: list[str] = [header.rstrip("\n")]
        used_chars = len(header)
        included_ids: list[str] = []
        truncated = False

        for hit in retrieval.hits:
            entry = (
                f"- [{hit.memory_id}] {hit.title}（更新于 {hit.updated_at}）：{hit.content}"
            )
            needed = len(entry) + 1
            if used_chars + needed <= budget:
                lines.append(entry)
                used_chars += needed
                included_ids.append(hit.memory_id)
            else:
                remaining = budget - used_chars - 4
                if not included_ids and remaining >= 30:
                    lines.append(entry[:remaining] + "...")
                    included_ids.append(hit.memory_id)
                truncated = True
                break

        context_text = "\n".join(lines)
        return InjectionBundle(
            query=query,
            context_text=context_text,
            injected_chars=len(context_text),
            injected_tokens_est=estimate_tokens(context_text),
            included_memory_ids=tuple(included_ids),
            memory_missing=False,
            truncated=truncated,
        )
