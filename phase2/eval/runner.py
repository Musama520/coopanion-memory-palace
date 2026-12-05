"""Run Phase 1 retrieval against blind questions with local provenance."""

from dataclasses import replace
import json
import math
from pathlib import Path
from time import perf_counter

from memory_palace_p1.injection.injector import ContextInjector
from memory_palace_p1.retrieval.retriever import MemoryRetriever, RetrievalConfig
from memory_palace_p1.store.core_store import CoreMemoryStore

from . import INDEX_META_NAME, by_query_id, read_jsonl


def run_eval(questions: Path, store_root: Path, out: Path, *, top_k: int = 3,
             max_chars: int = 1500, relevance_threshold: float | None = None) -> None:
    if top_k < 1:
        raise ValueError("top_k must be positive")
    if max_chars < 120:
        raise ValueError("max_chars must be at least 120 for the Phase 1 injector")
    if relevance_threshold is not None and not math.isfinite(relevance_threshold):
        raise ValueError("relevance_threshold must be finite")

    rows = by_query_id(read_jsonl(questions))
    for row in rows.values():
        if row.keys() - {"query_id", "query", "category"}:
            raise ValueError("blind questions may contain only query_id, query and category")
        if not isinstance(row.get("query"), str):
            raise ValueError("query must be a string")

    with (store_root / INDEX_META_NAME).open(encoding="utf-8") as stream:
        meta = json.load(stream)
    if meta["backend"] != "phase1":
        raise ValueError("expected a Phase 1 index")
    provenance = meta["memories"]
    memories = CoreMemoryStore(store_root).list_all()
    if (meta["chunk_count"] != len(memories)
            or provenance.keys() != {item.memory_id for item in memories}
            or any(provenance[item.memory_id]["chunk_id"] != item.dedup_key for item in memories)):
        raise ValueError("Phase 2 index metadata does not match the memory store")
    index = store_root.resolve()
    output = out.resolve()
    if (output in {questions.resolve(), index / INDEX_META_NAME, index / "Index.md"}
            or output.is_relative_to(index / "memories")):
        raise ValueError("results must be separate from the questions and index")

    retriever = MemoryRetriever(config=RetrievalConfig())
    injector = ContextInjector(default_max_chars=max_chars)
    results = []
    for query_id, question in rows.items():
        start = perf_counter()
        query = question["query"]
        retrieval = retriever.retrieve(query, memories, top_k=top_k)
        hits = () if retrieval.no_match else retrieval.hits
        if relevance_threshold is not None:
            hits = tuple(hit for hit in hits if hit.score >= relevance_threshold)
        gate_reason = retrieval.gate_reason
        if hits:
            filtered = replace(retrieval, hits=hits)
            bundle = injector.build(query, filtered, max_chars=max_chars)
            injected_context = bundle.context_text
        else:
            injected_context = ""
            if retrieval.hits and not retrieval.no_match:
                gate_reason = "below_relevance_threshold"

        top = []
        source_refs = []
        for rank, hit in enumerate(hits):
            origin = provenance[hit.memory_id]
            source_refs.extend(origin["source_refs"])
            if rank < 3:
                top.append({**hit.to_dict(), "chunk_id": origin["chunk_id"],
                            "msg_uids": origin["msg_uids"], "source_refs": origin["source_refs"]})
        top.extend([None] * (3 - len(top)))
        results.append({
            "query_id": query_id,
            "query": query,
            "top1": top[0],
            "top2": top[1],
            "top3": top[2],
            "relevance_score": float(retrieval.hits[0].score) if retrieval.hits else 0.0,
            "accepted": bool(hits),
            "latency_ms": (perf_counter() - start) * 1000,
            "injection_chars": len(injected_context),
            "source_refs": source_refs,
            "gate_reason": gate_reason,
            "injected_context": injected_context,
            "llm_api_calls": 0,
            "embedding_api_calls": 0,
        })

    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x", encoding="utf-8") as stream:
        for row in results:
            stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
