"""Read one local search request from stdin and emit one JSON response."""

from dataclasses import replace
import json
import math
from pathlib import Path
import re
import sys
from time import perf_counter
import unicodedata

if __name__ == "__main__" and not __package__:
    REPO_ROOT = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(REPO_ROOT), str(REPO_ROOT / "src")]

from phase2.runtime.context_filter import INDEX_META_NAME, build_pointer_index, filter_hits, pointer_set

# 实时对话历史检索三路径通用闸门（零测试词硬编码）：
# - 路径 A（明确记忆检索）：仅保留显式历史回溯词与严格形态的技术/版本标识符两类硬锚点，沿用配置阈值。
# - 路径 B（短实体有条件放行）：非日常对话短语，基于语料 IDF 区分度、标题/正文完整词块命中与聚焦度放行，不再按 4 字硬切。
# - 路径 C（普通日常交流）：日常寒暄、人称/语气词短句及低 IDF 堆分片段默认不注入。
_RECALL_CUE_RE = re.compile(
    r"之前|以前|上次|上回|那次|那时|当时|曾经|还记得|记得吗|记不记得"
    r"|提过|提到|聊过|聊到|说过|说到|谈过|谈到|讲过|讲到|推荐过|讨论过|回忆"
)
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[._/-][A-Za-z0-9]+)*")
_CAMEL_IDENT_RE = re.compile(r"[a-z][A-Z]|[A-Z]{2,}[a-z]")
_EN_CHAT_ACRONYMS = frozenset({
    "OK", "HI", "HA", "GG", "LOL", "OMG", "BRB", "WTF", "FYI", "IMO", "TBH", "TY", "NP", "GN", "GM",
})
_EN_CHAT_WORDS = frozenset({
    "hi", "hey", "hello", "yo", "ok", "okay", "yes", "yep", "yup", "no", "nah", "nope",
    "good", "morning", "afternoon", "evening", "night", "bye", "goodbye", "later", "tomorrow",
    "thanks", "thank", "thx", "sorry", "please", "welcome", "nice", "cool", "great", "fine",
    "haha", "hahaha", "lol", "lmao", "wow", "hmm", "umm", "brb", "ttyl", "gg",
    "there", "here", "just", "checking", "in", "out", "up", "to", "how", "are", "you", "im",
    "what", "doing", "going", "see", "got", "it", "a", "lot", "tired", "sleepy", "after", "work",
    "hungry", "bored", "busy", "back", "soon", "wait", "sec", "one", "moment",
})
_SALUTATION_ONLY_RE = re.compile(
    r"^(?:早安+|午安+|晚安+|早呀|早上好|中午好|下午好|晚上好|拜拜|再见|回见|好久不见"
    r"|谢谢你?|多谢|不客气|抱歉|不好意思|没事|没关系|好的|好哒|行吧|可以|收到|明白|知道了"
    r"|嗯+|哦+|哈+|嘿+|呜+|哇+|加油|辛苦了?|在吗|在不在)[！!。.~～]*$"
)
_CONVERSATIONAL_MARKER_RE = re.compile(
    r"[我你咱俺]"
    r"|(?:[了啊呀吧呢哦啦嘛哈嘿哇哟噢嗯]+|[吗嘛呢]+[呀啊]?)$"
    r"|(?:怎么样|咋样|如何|干嘛|干啥|吃什么|吃啥|做什么|干什么)$"
    r"|^(?:今天|今晚|明天|昨晚|刚才|刚刚|刚|现在|一会儿|以后|别|不要|不想|先|正在|怎么|为什么|记得(?!吗)|去)"
)
_SYNTHETIC_TERM_PREFIXES = ("字:", "量:", "等价:", "意图:")
_SMALL_CORPUS_LIMIT = 10


def _has_technical_identifier(query: str) -> bool:
    """识别具备严格形态特征的技术/专有英文或版本标识符，排除普通英文寒暄与句末标点。"""
    raw = unicodedata.normalize("NFKC", query.strip())
    for match in _ASCII_TOKEN_RE.finditer(raw):
        token = match.group(0)
        if any(sep in token for sep in "._/-"):
            return True
        if any(ch.isalpha() for ch in token) and any(ch.isdigit() for ch in token):
            return True
        if _CAMEL_IDENT_RE.search(token):
            return True
        if len(token) >= 2 and token.isalpha() and token.isupper() and token not in _EN_CHAT_ACRONYMS:
            return True
    return False


def _has_retrieval_anchor(query: str, normalize_text=None) -> bool:
    """路径 A：仅保留显式历史回溯词与严格形态技术/版本标识符两类硬锚点。"""
    if normalize_text is None:
        from memory_palace_p1.retrieval.tokenizer import normalize_text as _default_normalize
        normalize_text = _default_normalize
    norm = normalize_text(query)
    if _RECALL_CUE_RE.search(norm):
        return True
    return _has_technical_identifier(query)


def _is_conversational_utterance(query: str, normalize_text) -> bool:
    """识别纯寒暄或人称/语气词主导的日常交流句，防止进入短实体放行路径。"""
    norm = normalize_text(query).strip()
    stripped = re.sub(r"[？?！!。.~～,，、\s]+$", "", norm)
    if not stripped:
        return True
    if _SALUTATION_ONLY_RE.fullmatch(stripped):
        return True
    if _CONVERSATIONAL_MARKER_RE.search(stripped):
        return True
    if re.fullmatch(r"[a-z0-9\s'.,!?~-]+", norm):
        words = re.findall(r"[a-z]+", norm)
        if not words or all(word in _EN_CHAT_WORDS for word in words):
            return True
    return False


def _select_short_entity_hits(
    candidates,
    analysis,
    memories,
    *,
    top_k: int,
    normalize_text,
    tokenize_document,
):
    """路径 B：基于语料 IDF 区分度、标题/正文完整词块命中与聚焦度，有条件放行短实体查询。"""
    corpus_size = len(memories)
    if not candidates or corpus_size < 1:
        return ()

    effective_facets = tuple(facet for facet in analysis.facets if not facet.is_low_signal)
    total_query_terms = max(len(analysis.all_terms), 1)
    memory_by_id = {item.memory_id: item for item in memories}

    # 仅针对候选命中词元计算语料 DF，控制增量开销。
    target_terms: set[str] = set()
    for hit in candidates[:top_k]:
        for term in hit.matched_terms:
            if not term.startswith(_SYNTHETIC_TERM_PREFIXES):
                target_terms.add(term)
    if not target_terms:
        return ()

    df: dict[str, int] = {}
    max_idf = math.log(1.0 + (corpus_size - 0.5) / 1.5)
    if corpus_size >= _SMALL_CORPUS_LIMIT:
        for item in memories:
            doc_tokens = set(tokenize_document(f"{item.title} {' '.join(item.tags)} {item.content}"))
            for term in target_terms:
                if term in doc_tokens:
                    df[term] = df.get(term, 0) + 1

    accepted = []
    for idx, hit in enumerate(candidates[:top_k]):
        item = memory_by_id.get(hit.memory_id)
        if item is None:
            continue
        literal_terms = [t for t in hit.matched_terms if not t.startswith(_SYNTHETIC_TERM_PREFIXES)]
        if not literal_terms:
            continue
        term_match_ratio = len(literal_terms) / total_query_terms
        title_str = f"{item.title} {' '.join(item.tags)}"
        title_norm = normalize_text(title_str)
        content_norm = normalize_text(item.content)
        title_tokens = set(tokenize_document(title_str))
        title_hits = sum(1 for term in literal_terms if term in title_tokens)
        exact_in_title = any(facet.raw in title_norm for facet in effective_facets)
        exact_in_body = any(facet.raw in content_norm for facet in effective_facets)

        if corpus_size < _SMALL_CORPUS_LIMIT:
            if term_match_ratio >= 0.60 and title_hits >= 1 and (exact_in_title or len(literal_terms) >= 2):
                accepted.append(hit)
            continue

        ratios = [
            (math.log(1.0 + (corpus_size - df[t] + 0.5) / (df[t] + 0.5)) / max_idf) if df.get(t, 0) > 0 else 0.0
            for t in literal_terms
        ]
        avg_idf_ratio = sum(ratios) / len(ratios)
        max_idf_ratio = max(ratios)
        runner_up = candidates[idx + 1].score if idx + 1 < len(candidates) else 0.0
        focused = (runner_up <= 0.0) or (hit.score >= 1.6 * runner_up)

        # B1：短实体区分度证据：
        # - 干净短词满足 100% 词元覆盖 + 标题/标签完整字面命中时，归一化平均 IDF >= 0.50 即放行（兼顾高频个人主题）；
        # - 其他短实体命中保持高稀有度门槛（term_match_ratio >= 0.60 且 avg_idf_ratio >= 0.85）。
        b1_clean_title = (
            term_match_ratio >= 1.0
            and exact_in_title
            and avg_idf_ratio >= 0.50
        )
        b1_rare = (
            term_match_ratio >= 0.60
            and avg_idf_ratio >= 0.85
            and (
                exact_in_title
                or (exact_in_body and max_idf_ratio >= 0.90 and focused)
                or (len(literal_terms) >= 2 and title_hits >= 2 and avg_idf_ratio >= 0.90 and focused)
            )
        )
        # B2：含唯一/极稀有实体锚点的聚焦复合短语。
        b2_compound = (
            term_match_ratio >= 0.70
            and focused
            and max_idf_ratio >= 0.95
            and (title_hits >= 2 or exact_in_body)
            and avg_idf_ratio >= 0.60
        )
        # B3：非寒暄纯 ASCII 专有/技术词组标题命中（单词需聚焦且有区分度，多词需完整命中标题）。
        is_ascii_terms = all(re.fullmatch(r"[a-z0-9]+", term) for term in literal_terms)
        b3_ascii = (
            is_ascii_terms
            and term_match_ratio >= 0.80
            and exact_in_title
            and (
                (len(literal_terms) >= 2 and title_hits >= 2)
                or (focused and avg_idf_ratio >= 0.65)
            )
        )
        if b1_clean_title or b1_rare or b2_compound or b3_ascii:
            accepted.append(hit)
    return tuple(accepted)


def _response(start, *, ok=True, fail_open=True, reason, **details):
    return {
        "ok": ok, "fail_open": fail_open, "accepted": False, "dedup_mode": None,
        "injected_text": "", "injected_chars": 0, "hit_memory_ids": [],
        "retrieved_msg_uids": [], "excluded_overlap_count": 0, "relevance_score": 0.0,
        "latency_ms": (perf_counter() - start) * 1000,
        "llm_api_calls": 0, "embedding_api_calls": 0, "reason": reason,
        **details,
    }


def _required_text(request, key):
    value = request[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"invalid {key}")
    return value


def _pointers(request, key):
    values = request.get(key, [])
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError(f"invalid {key}")
    return pointer_set(values)


def search(request: dict) -> dict:
    start = perf_counter()
    query = _required_text(request, "query")
    store_root = Path(_required_text(request, "store_root"))
    top_k = request.get("top_k", 3)
    max_chars = request.get("max_injection_chars", 1500)
    threshold = request.get("relevance_threshold", 6.0)
    if (type(top_k) is not int or top_k < 1 or type(max_chars) is not int or max_chars < 120
            or type(threshold) not in (int, float) or not math.isfinite(threshold) or threshold < 0):
        raise ValueError("invalid search settings")

    corpus_path = None
    if request.get("corpus_messages_path") is not None:
        corpus_path = Path(_required_text(request, "corpus_messages_path"))
    uids = _pointers(request, "current_window_msg_uids")
    cursors = _pointers(request, "current_window_cursors")
    call_ids = _pointers(request, "current_window_call_ids")
    run_id = request.get("current_run_id")
    if run_id is not None and not isinstance(run_id, str):
        raise ValueError("invalid current_run_id")
    run_id = run_id.strip() if run_id else None

    meta_path = store_root / INDEX_META_NAME
    if not (store_root / "memories").is_dir() or not meta_path.is_file():
        return _response(start, ok=False, reason="missing_store")
    if not (uids or cursors or call_ids or run_id):
        return _response(start, reason="missing_source_pointers", dedup_mode="refused_no_pointers")

    from memory_palace_p1.injection.injector import ContextInjector
    from memory_palace_p1.retrieval.retriever import MemoryRetriever, RetrievalConfig
    from memory_palace_p1.retrieval.tokenizer import analyze_query, normalize_text, tokenize_document
    from memory_palace_p1.store.core_store import CoreMemoryStore

    index = build_pointer_index(meta_path, corpus_path)
    memories = CoreMemoryStore(store_root).list_all()
    if (index.memories.keys() != {item.memory_id for item in memories}
            or any(not item.source_slices or not set(item.source_slices) <= index.memories[item.memory_id].msg_uids
                   for item in memories)):
        return _response(start, ok=False, reason="store_provenance_mismatch")

    # Rank the full store before exclusion so overlapping top hits cannot consume top_k.
    analysis = analyze_query(query)
    retrieval = MemoryRetriever(config=RetrievalConfig()).retrieve(query, memories, top_k=len(memories))
    dedup = filter_hits(retrieval.hits, index, current_window_msg_uids=uids,
                        current_window_cursors=cursors, current_window_call_ids=call_ids,
                        current_run_id=run_id)
    details = {
        "dedup_mode": dedup.mode, "excluded_overlap_count": dedup.excluded_overlap_count,
        "relevance_score": float(dedup.hits[0].score) if dedup.hits else 0.0,
    }
    if not dedup.hits:
        reason = retrieval.gate_reason if retrieval.no_match else dedup.reason
        return _response(start, reason=reason, **details)

    scored_hits = tuple(hit for hit in dedup.hits if hit.score >= threshold)
    if not scored_hits:
        return _response(start, reason="below_relevance_threshold", **details)

    if _has_retrieval_anchor(query, normalize_text):
        hits = scored_hits[:top_k]
    elif _is_conversational_utterance(query, normalize_text):
        return _response(start, reason="insufficient_retrieval_intent", **details)
    else:
        hits = _select_short_entity_hits(
            scored_hits,
            analysis,
            memories,
            top_k=top_k,
            normalize_text=normalize_text,
            tokenize_document=tokenize_document,
        )
        if not hits:
            return _response(start, reason="insufficient_retrieval_intent", **details)
    bundle = ContextInjector(default_max_chars=max_chars).build(query, replace(retrieval, hits=hits))
    if not bundle.included_memory_ids:
        return _response(start, reason="no_hits_within_budget", **details)
    text = bundle.context_text
    retrieved_uids = set().union(*(index.memories[mid].msg_uids for mid in bundle.included_memory_ids))
    assert len(text) <= max_chars
    assert retrieved_uids.isdisjoint(dedup.excluded_msg_uids)
    return _response(start, fail_open=False, accepted=True, reason="passed", injected_text=text,
                     injected_chars=len(text), hit_memory_ids=list(bundle.included_memory_ids),
                     retrieved_msg_uids=sorted(retrieved_uids), **details)


def main() -> int:
    start = perf_counter()
    try:
        request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        if not isinstance(request, dict):
            raise ValueError("expected a JSON object")
    except (ValueError, OSError, RecursionError):
        result = _response(start, ok=False, reason="invalid_json")
    else:
        try:
            result = search(request)
        except Exception:
            # Do not expose paths, queries or exception text to the host.
            result = _response(start, ok=False, reason="bridge_error")
    print(json.dumps(result, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
