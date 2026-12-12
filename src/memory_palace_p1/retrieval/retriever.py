"""双闸门记忆检索器：BM25 + 语义块(Facet)覆盖 + 主体/目标属性分离 + 疑问证据校验。

核心设计目标：
1. 正样本高召回：支持中文 Bigram、英文/数字、高区分度单字实体与通用属性等价表达（如分辨率↔DPI）。
2. 同主题缺失属性精准拒识：区分“主题/实体命中”与“目标属性命中”，防止仅因共享实体名（如同一项目或人名）
   就强行召回其他属性的无关记忆（例如问“手册印多少本”绝不召回“手册校对负责人”）。
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Sequence

from ..models import MemoryItem, RetrievalResult, RetrievedMemory
from .tokenizer import (
    ATTRIBUTE_EQUIVALENTS,
    COLOR_EVIDENCE_RE,
    LOCATION_EVIDENCE_RE,
    LOW_SIGNAL_TERMS,
    NUMERIC_EVIDENCE_RE,
    QueryFacet,
    analyze_query,
    extract_salient_chars,
    normalize_text,
    tokenize_document,
)


@dataclass(frozen=True)
class CorpusStats:
    """Full-corpus statistics when an inverted index supplies the candidates."""
    size: int
    avg_length: float
    df: dict[str, int]
    focus_df: dict[str, int]


@dataclass(frozen=True)
class RetrievalConfig:
    """检索与防误召回闸门参数。"""

    min_facet_coverage: float = 0.40
    min_specific_hits: int = 1
    max_ubiquitous_df_ratio: float = 0.55
    min_relative_score: float = 0.45
    bm25_k1: float = 1.5
    bm25_b: float = 0.75
    title_boost: float = 1.8


def _facet_matches_document(
    facet: QueryFacet,
    doc_norm: str,
    doc_unique_tokens: set[str],
    doc_specific_focus: set[str],
    *,
    specific_terms: set[str],
    intent: str,
    qty_focus_tokens: tuple[str, ...],
    allow_attribute_evidence: bool,
) -> tuple[list[str], float, bool]:
    """返回命中词、附加分和是否存在有区分度的字面证据。"""
    matched_terms = [t for t in facet.terms if t in doc_unique_tokens]
    specific_count = 0 if facet.is_low_signal else len(specific_terms.intersection(matched_terms))
    # 单字补充召回仅用于短实体（如“猫”↔“橘猫”），避免“发车时间”仅凭“车”命中。
    matched_chars = [
        ch for ch in facet.salient_chars if len(facet.raw) <= 2 and ch in doc_specific_focus
    ]
    qty_hit = facet.raw in qty_focus_tokens and facet.raw in doc_specific_focus
    has_literal = bool(specific_count or matched_chars or qty_hit)

    if matched_terms and (
        len(matched_terms) / len(facet.terms) >= 0.33
        or (len(facet.terms) >= 4 and specific_count >= 2)
    ):
        return matched_terms, 0.0, has_literal
    if matched_chars:
        return [f"字:{c}" for c in matched_chars], 0.6, has_literal

    # 数量焦点单字直接命中（如问“几岁”命中“三岁”、问“几天”命中“三天”、问“印多少本”命中“印”或“本”）
    if qty_hit:
        return [f"量:{facet.raw}"], 0.7, has_literal

    if not allow_attribute_evidence:
        return [], 0.0, has_literal

    # 通用属性等价表达命中（如“分辨率”↔“dpi”、“颜色”↔“雾蓝色”、“饮品”↔“红茶”、“存储”↔“存放/obsidian”）
    for key, equivalents in ATTRIBUTE_EQUIVALENTS.items():
        if key in facet.raw and len(facet.raw) <= len(key) + 2:
            for eq in equivalents:
                if eq in doc_norm:
                    return [f"等价:{facet.raw}->{eq}"], 0.85, has_literal

    # 疑问类型结构证据兜底（仅针对对应的纯属性词块，例如“颜色”块遇“雾蓝色”）
    if intent == "COLOR" and facet.raw in ("色", "颜色"):
        if COLOR_EVIDENCE_RE.search(doc_norm):
            return ["意图:颜色"], 0.8, has_literal
    if intent == "LOCATION" and facet.raw in ("地点", "位置", "地方"):
        if LOCATION_EVIDENCE_RE.search(doc_norm):
            return ["意图:位置"], 0.8, has_literal

    return [], 0.0, has_literal


class MemoryRetriever:
    """基于独立记忆条目的主体/属性分离双闸门检索引擎。"""

    def __init__(self, config: RetrievalConfig | None = None):
        self.config = config or RetrievalConfig()

    def retrieve(
        self,
        query: str,
        memories: Sequence[MemoryItem],
        *,
        top_k: int = 3,
        stats: CorpusStats | None = None,
    ) -> RetrievalResult:
        query_str = query.strip()
        if not query_str or not memories or top_k <= 0:
            return RetrievalResult(
                query=query_str,
                hits=(),
                no_match=True,
                query_terms=(),
                candidate_count=0,
                gate_reason="empty_query_or_corpus",
            )

        analysis = analyze_query(query_str)
        q_terms = list(analysis.all_terms)
        if not q_terms:
            return RetrievalResult(
                query=query_str,
                hits=(),
                no_match=True,
                query_terms=(),
                candidate_count=0,
                gate_reason="no_query_terms",
            )

        corpus_size = stats.size if stats else len(memories)
        doc_records: list[tuple[MemoryItem, str, list[str], set[str], set[str], set[str]]] = []
        df = stats.df if stats else {}
        focus_df = stats.focus_df if stats else {}

        for item in memories:
            title_text = f"{item.title} {' '.join(item.tags)}"
            full_norm = normalize_text(f"{title_text} {item.content}")
            title_tokens = tokenize_document(title_text)
            body_tokens = tokenize_document(item.content)
            all_tokens = title_tokens + body_tokens
            unique_tokens = set(all_tokens)
            doc_focus = set(extract_salient_chars(full_norm))
            doc_focus.update(tok for tok in analysis.qty_focus_tokens if tok in full_norm)
            if stats is None:
                for tok in unique_tokens:
                    df[tok] = df.get(tok, 0) + 1
                for tok in doc_focus:
                    focus_df[tok] = focus_df.get(tok, 0) + 1
            doc_records.append((item, full_norm, all_tokens, set(title_tokens), unique_tokens, doc_focus))

        avg_dl = stats.avg_length if stats else sum(len(rec[2]) for rec in doc_records) / corpus_size

        def calc_idf(freq: int) -> float:
            return math.log(1.0 + (corpus_size - freq + 0.5) / (freq + 0.5))

        max_possible_idf = max(0.25, calc_idf(1))

        # 1. 识别跨文档泛滥词与泛滥语义块（如超过 55% 记忆都包含的同一主角名）
        ubiquitous_terms: set[str] = set()
        ubiquitous_focus: set[str] = set()
        if corpus_size >= 3:
            for term in q_terms:
                if df.get(term, 0) / corpus_size > self.config.max_ubiquitous_df_ratio:
                    ubiquitous_terms.add(term)
            ubiquitous_focus = {
                tok for tok, freq in focus_df.items()
                if freq / corpus_size > self.config.max_ubiquitous_df_ratio
            }

        def is_facet_ubiquitous(facet: QueryFacet) -> bool:
            if not facet.terms:
                return False
            return all(t in ubiquitous_terms for t in facet.terms)

        # 确定有效非泛滥、非低信号的语义块集合，并划分“实体块”与“目标属性块”
        effective_facet_indices = [
            i for i, f in enumerate(analysis.facets)
            if not f.is_low_signal and not is_facet_ubiquitous(f)
        ]
        if not effective_facet_indices:
            effective_facet_indices = [
                i for i, f in enumerate(analysis.facets) if not is_facet_ubiquitous(f)
            ] or list(range(len(analysis.facets)))

        # 若去除了泛滥主体（如每条记忆都含“林晚”）后仍剩 >= 2 个实义块，
        # 才严格区分主体块（entity）与目标属性块（target）
        eff_entity_indices = {
            i for i in analysis.entity_facet_indices if i in effective_facet_indices
        }
        eff_target_indices = [
            i for i in analysis.target_facet_indices if i in effective_facet_indices
        ]
        # 如果原首块是泛滥人名（如“林晚”）被剔除了，则不强行把剩下的单个主题当“缺属性”，
        # 有效主体和有效属性均存在时，启用主体与属性的双向校验。
        enforce_target_gate = bool(eff_entity_indices and eff_target_indices)
        effective_terms = {
            t for i in effective_facet_indices for t in analysis.facets[i].terms
        }
        specific_terms = effective_terms - ubiquitous_terms - ubiquitous_focus - LOW_SIGNAL_TERMS

        scored: list[RetrievedMemory] = []
        raw_candidate_count = 0
        blocked_by_missing_entity = 0
        blocked_by_missing_attr = 0
        blocked_by_missing_numeric = 0
        blocked_by_missing_literal = 0

        for item, full_norm, all_tokens, title_set, unique_tokens, doc_focus in doc_records:
            # 逐个语义块判定命中情况
            facet_hits: dict[int, list[str]] = {}
            literal_facet_indices: set[int] = set()
            equiv_bonus = 0.0
            doc_specific_focus = doc_focus - ubiquitous_focus
            for idx in effective_facet_indices:
                labels, bonus, has_literal = _facet_matches_document(
                    analysis.facets[idx],
                    full_norm,
                    unique_tokens,
                    doc_specific_focus,
                    specific_terms=specific_terms,
                    intent=analysis.intent,
                    qty_focus_tokens=analysis.qty_focus_tokens,
                    allow_attribute_evidence=idx not in eff_entity_indices,
                )
                if labels:
                    facet_hits[idx] = labels
                    equiv_bonus += bonus
                if has_literal:
                    literal_facet_indices.add(idx)

            if not facet_hits:
                continue
            raw_candidate_count += 1

            # 闸门 1：数量/金额/度量问句证据校验（如“印多少本”“多少钱”“几岁”“多高分辨率”）
            if analysis.require_numeric:
                content_norm = normalize_text(item.content)
                if not NUMERIC_EVIDENCE_RE.search(content_norm):
                    blocked_by_missing_numeric += 1
                    continue
                # 若问题有明确的数量动作/量词焦点（如“印”“本”“钱”“岁”“天”），至少需命中其一或等价属性词
                if analysis.qty_focus_tokens:
                    qty_ok = any(
                        tok in content_norm
                        or any(eq in content_norm for eq in ATTRIBUTE_EQUIVALENTS.get(tok, ()))
                        for tok in analysis.qty_focus_tokens
                    )
                    if not qty_ok:
                        blocked_by_missing_attr += 1
                        continue

            # 闸门 2：同时校验主体的字面命中和目标属性命中。
            if enforce_target_gate:
                if not any(i in facet_hits and i in literal_facet_indices for i in eff_entity_indices):
                    blocked_by_missing_entity += 1
                    continue
                if not any(i in facet_hits for i in eff_target_indices):
                    blocked_by_missing_attr += 1
                    continue

            if not literal_facet_indices:
                blocked_by_missing_literal += 1
                continue

            # 闸门 3：语义块覆盖率校验（按块计权，避免 4 字实体靠多个 Bigram 虚高覆盖率）
            facet_coverage = len(facet_hits) / max(1, len(effective_facet_indices))
            if facet_coverage < self.config.min_facet_coverage:
                continue

            # 计算 BM25 + 标题加权 + 等价属性匹配分
            dl = max(1, len(all_tokens))
            tf_map: dict[str, int] = {}
            for tok in all_tokens:
                tf_map[tok] = tf_map.get(tok, 0) + 1

            score = 0.0
            max_idf = 0.0
            for term in q_terms:
                if term not in unique_tokens:
                    continue
                idf = calc_idf(df.get(term, 0))
                if term in effective_terms:
                    max_idf = max(max_idf, idf)
                    weight = 1.0
                elif term in ubiquitous_terms:
                    weight = 0.08
                elif term in LOW_SIGNAL_TERMS:
                    weight = 0.15
                else:
                    weight = 0.25
                tf = tf_map.get(term, 0)
                k1 = self.config.bm25_k1
                b = self.config.bm25_b
                bm25_part = idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * dl / max(1.0, avg_dl)))
                if term in title_set and term in effective_terms:
                    bm25_part *= self.config.title_boost
                score += bm25_part * weight

            if equiv_bonus > 0:
                score += equiv_bonus * max_possible_idf
                max_idf = max(max_idf, max_possible_idf * 0.8)

            relative_score = score / max_possible_idf
            if relative_score < self.config.min_relative_score:
                continue

            matched_labels = tuple(
                dict.fromkeys(label for labels in facet_hits.values() for label in labels)
            )
            scored.append(
                RetrievedMemory(
                    memory_id=item.memory_id,
                    title=item.title,
                    updated_at=item.updated_at,
                    content=item.content,
                    score=round(score, 4),
                    coverage=round(facet_coverage, 4),
                    max_idf=round(max_idf, 4),
                    matched_terms=matched_labels,
                )
            )

        scored.sort(key=lambda r: (-r.score, -r.coverage, r.memory_id))
        top_hits = tuple(scored[:top_k])
        if not top_hits:
            if blocked_by_missing_numeric > 0:
                reason = "missing_numeric_or_quantity_evidence"
            elif blocked_by_missing_attr > 0:
                reason = "missing_target_attribute"
            elif blocked_by_missing_entity > 0:
                reason = "missing_subject_entity"
            elif blocked_by_missing_literal > 0:
                reason = "no_literal_evidence"
            elif raw_candidate_count == 0:
                reason = "no_specific_term_in_corpus"
            else:
                reason = "filtered_by_coverage_or_score_gate"
            return RetrievalResult(
                query=query_str,
                hits=(),
                no_match=True,
                query_terms=tuple(q_terms),
                candidate_count=raw_candidate_count,
                gate_reason=reason,
            )

        return RetrievalResult(
            query=query_str,
            hits=top_hits,
            no_match=False,
            query_terms=tuple(q_terms),
            candidate_count=raw_candidate_count,
            gate_reason="passed",
        )
