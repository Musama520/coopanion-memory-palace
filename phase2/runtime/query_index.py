"""Build once per generation. Online reads touch only postings for the query."""

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

from memory_palace_p1.models import MemoryItem
from memory_palace_p1.retrieval.retriever import CorpusStats
from memory_palace_p1.retrieval.tokenizer import normalize_text, tokenize_document
from phase2.runtime.context_filter import (
    INDEX_META_NAME, MemoryPointers, PointerIndex, build_pointer_index,
)

DATABASE = "search.sqlite3"


def build_query_index(index: Path, data: Path, items: list[MemoryItem], *, notes=None):
    from phase2.runtime.calendar_lookup import build_calendar
    pointers = build_pointer_index(index / INDEX_META_NAME, data / "messages.jsonl")
    with closing(sqlite3.connect(index / DATABASE)) as db, db:
        db.executescript("""
            CREATE TABLE docs(id INTEGER PRIMARY KEY, item TEXT, sources TEXT);
            CREATE TABLE posting(term TEXT, id INTEGER, PRIMARY KEY(term,id)) WITHOUT ROWID;
            CREATE TABLE frequency(term TEXT PRIMARY KEY, n INTEGER) WITHOUT ROWID;
            CREATE TABLE corpus(size INTEGER, avg_length REAL);
        """)
        from phase2.runtime.workspace_notes import index_notes
        index_notes(db, notes or {})
        build_calendar(db, data / "messages.jsonl", items)
        total = 0
        for ordinal, item in enumerate(items, 1):
            source = pointers.memories[item.memory_id]
            if not item.source_slices or set(item.source_slices) != source.msg_uids:
                raise ValueError("source mismatch")
            fields = {k: sorted(getattr(source, k)) for k in ("run_ids", "cursors", "call_ids")}
            db.execute("INSERT INTO docs VALUES (?,?,?)",
                       (ordinal, json.dumps(item.to_dict(), ensure_ascii=False), json.dumps(fields)))
            title = f"{item.title} {' '.join(item.tags)}"
            tokens = tokenize_document(title) + tokenize_document(item.content)
            total += len(tokens)
            # The retriever also matches individual Han characters for short entities and units.
            keys = set(tokens)
            keys.update("#" + ch for ch in re.findall(r"[\u3400-\u9fff]", normalize_text(title + item.content)))
            db.executemany("INSERT INTO posting VALUES (?,?)", ((k, ordinal) for k in keys))
        db.execute("INSERT INTO frequency SELECT term,count(*) FROM posting GROUP BY term")
        db.execute("INSERT INTO corpus VALUES (?,?)", (len(items), total / max(len(items), 1)))


def candidates(path: Path, analysis, config):
    """Keep global BM25 statistics even when only a few documents match."""
    terms = set(analysis.all_terms)
    focus = {c for facet in analysis.facets if len(facet.raw) <= 2 for c in facet.salient_chars}
    focus.update(analysis.qty_focus_tokens)
    keys = terms | {"#" + c for c in focus if len(c) == 1}
    ids = set()
    memories = []
    pointers = PointerIndex({}, {}, {})
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        size, avg_length = db.execute("SELECT size,avg_length FROM corpus").fetchone()
        df = {}
        for key in keys:
            row = db.execute("SELECT n FROM frequency WHERE term=?", (key,)).fetchone()
            if row:
                df[key] = row[0]
        focus_df = {c: df.get("#" + c if len(c) == 1 else c, 0) for c in focus}
        stats = CorpusStats(size, avg_length, df, focus_df)
        # A ubiquitous token cannot by itself satisfy the literal evidence gate.
        for key, frequency in df.items():
            if size >= 3 and frequency > size * config.max_ubiquitous_df_ratio:
                continue
            for (ordinal,) in db.execute("SELECT id FROM posting WHERE term=?", (key,)):
                if ordinal in ids:
                    continue
                ids.add(ordinal)
        for ordinal in sorted(ids):
            item_json, source_json = db.execute("SELECT item,sources FROM docs WHERE id=?", (ordinal,)).fetchone()
            item = MemoryItem(**json.loads(item_json))
            fields = json.loads(source_json)
            memories.append(item)
            pointers.memories[item.memory_id] = MemoryPointers(
                set(item.source_slices), set(fields["run_ids"]), set(fields["cursors"]), set(fields["call_ids"]), [])
    return memories, pointers, stats
