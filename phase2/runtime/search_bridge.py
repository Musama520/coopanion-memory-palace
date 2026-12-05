"""Read one local search request from stdin and emit one JSON response."""

from dataclasses import replace
import json
import math
from pathlib import Path
import sys
from time import perf_counter

if __name__ == "__main__" and not __package__:
    REPO_ROOT = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(REPO_ROOT), str(REPO_ROOT / "src")]

from phase2.runtime.context_filter import INDEX_META_NAME, build_pointer_index, filter_hits, pointer_set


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
    from memory_palace_p1.store.core_store import CoreMemoryStore

    index = build_pointer_index(meta_path, corpus_path)
    memories = CoreMemoryStore(store_root).list_all()
    if (index.memories.keys() != {item.memory_id for item in memories}
            or any(not item.source_slices or not set(item.source_slices) <= index.memories[item.memory_id].msg_uids
                   for item in memories)):
        return _response(start, ok=False, reason="store_provenance_mismatch")

    # Rank the full store before exclusion so overlapping top hits cannot consume top_k.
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

    hits = tuple(hit for hit in dedup.hits if hit.score >= threshold)[:top_k]
    if not hits:
        return _response(start, reason="below_relevance_threshold", **details)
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
