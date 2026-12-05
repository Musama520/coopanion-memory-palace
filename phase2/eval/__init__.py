"""File formats shared by the offline Phase 2 evaluation commands."""

import json
from pathlib import Path


INDEX_META_NAME = "phase2_index_meta.json"


def read_jsonl(path: Path) -> list[dict]:
    records = []
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"invalid JSON on line {line_number} of {path}") from exc
            if not isinstance(record, dict):
                raise ValueError(f"expected an object on line {line_number} of {path}")
            records.append(record)
    return records


def by_query_id(records: list[dict]) -> dict[str, dict]:
    keyed = {}
    for record in records:
        query_id = record.get("query_id")
        if not isinstance(query_id, str) or not query_id.strip() or query_id in keyed:
            raise ValueError("query_id must be nonempty and unique within each input")
        keyed[query_id] = record
    return keyed
