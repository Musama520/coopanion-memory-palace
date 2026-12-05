"""Build a dialogue corpus from read-only Coopanion run exports."""

import argparse
import json
import os
import re
import sys
from collections import Counter
from dataclasses import asdict
from datetime import date
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    if not __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from phase2.adapter.normalizer import SESSION_GAP_SECONDS, NormalizationAudit, build_chunks, normalize_runs
from phase2.adapter.provenance import verify_provenance
from phase2.adapter.reader import run_directory
from scripts.phase2 import verify_source as source


ANOMALY_FIELDS = {"run_id", "source_file", "source_line", "anomaly_type", "field_name"}
AUDIT_RUN_MASK = re.compile(r"<redacted:[0-9a-f]{64}>")
ANOMALY_TYPE = re.compile(r"[a-z][a-z0-9_]{0,95}")
AUDIT_METADATA = re.compile(r"[A-Za-z0-9_.$:@/<>\[\]\\-]{1,512}")


def _audit_runs(root, audit_path):
    with audit_path.open(encoding="utf-8") as stream:
        report = json.load(stream)
    if not isinstance(report, dict) or not isinstance(report.get("runs"), list):
        raise ValueError("invalid scan report")

    run_ids = []
    masked_ids = None
    for run in report["runs"]:
        name = run.get("run_id") if isinstance(run, dict) else None
        if isinstance(name, str) and AUDIT_RUN_MASK.fullmatch(name):
            if masked_ids is None:
                masked_ids = {source.audit_path(Path(name)): name for name in source.select_runs(root, date.min, date.max)}
            name = masked_ids.get(name)
        if not isinstance(name, str) or not source.RUN_NAME.fullmatch(name):
            raise ValueError("invalid scan run ID")
        run_directory(root, name)
        run_ids.append(name)
    if len(set(run_ids)) != len(run_ids):
        raise ValueError("duplicate scan run ID")
    return run_ids


def _prior_scan_anomalies(path):
    if not path.exists():
        return []
    entries = []
    prior_normalization_count = 0
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("invalid skipped.log entry")
            if record.get("summary") is True:
                prior_normalization_count = record.get("normalization_anomalies", 0)
                if type(prior_normalization_count) is not int or not 0 <= prior_normalization_count <= len(entries):
                    raise ValueError("invalid skipped.log summary")
                continue
            if (record.keys() != ANOMALY_FIELDS
                    or not isinstance(record["anomaly_type"], str)
                    or not ANOMALY_TYPE.fullmatch(record["anomaly_type"])
                    or source.sensitive_types(record["anomaly_type"])
                    or (record["source_line"] is not None and type(record["source_line"]) is not int)):
                raise ValueError("invalid skipped.log entry")
            for key in ("run_id", "source_file", "field_name"):
                value = record[key]
                if value is not None and (not isinstance(value, str) or not AUDIT_METADATA.fullmatch(value)
                                          or source.sensitive_types(value)):
                    record[key] = "<redacted>"
            entries.append(record)
    # A rerun refreshes the previous normalization section, preserving the scan section.
    return entries[:len(entries) - prior_normalization_count]


def _output_paths(requested, lexical_root, root):
    paths = {}
    for name, path in requested.items():
        source.outside_source(path, lexical_root)
        source.outside_source(path, root)
        # Keep the leaf name so replacement cannot follow a link at the leaf.
        output = path.parent.resolve() / path.name
        if output.is_symlink() or (output.exists() and not output.is_file()):
            raise ValueError("invalid corpus output file")
        paths[name] = output
    if len(set(paths.values())) != len(paths):
        raise ValueError("corpus outputs must be distinct")
    return paths


def _json_lines(records):
    for record in records:
        yield json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"


def build_corpus(runs_root, out, *, audit_file=None, folder_date_from=None, folder_date_to=None,
                 strict_allowlist=True, chunk_turns=3):
    lexical_root = Path(os.path.abspath(runs_root))
    root = lexical_root.resolve(strict=True)
    if not root.is_dir() or type(chunk_turns) is not int or chunk_turns < 1:
        raise ValueError("invalid corpus configuration")
    out = Path(out)
    if audit_file is not None:
        audit_file = Path(audit_file)
        audit_dir = audit_file.parent
        run_ids = _audit_runs(root, audit_file)
    else:
        audit_dir = out
        run_ids = list(source.select_runs(root, folder_date_from or date.min, folder_date_to or date.max))

    outputs = _output_paths({
        "messages": out / "messages.jsonl",
        "chunks": out / "chunks" / "chunks.jsonl",
        "manifest": out / "chunks" / "manifest.json",
        "report": audit_dir / "normalization-report.json",
        "skipped": audit_dir / "skipped.log",
    }, lexical_root, root)
    if audit_file is not None and audit_file.resolve() in outputs.values():
        raise ValueError("corpus output conflicts with scan report")
    existing = _prior_scan_anomalies(outputs["skipped"])

    audit = NormalizationAudit()
    messages = normalize_runs(root, run_ids, audit=audit, strict_allowlist=strict_allowlist)
    chunks = build_chunks(messages, chunk_turns)
    if not verify_provenance(root, messages, chunks):
        raise ValueError("invalid corpus provenance")

    manifest = {
        "schema_version": 1,
        "chunks_file": "chunks.jsonl",
        "chunk_count": len(chunks),
        "message_count": len(messages),
        "turn_count": sum(chunk.turn_count for chunk in chunks),
        "session_count": len({chunk.session_id for chunk in chunks}),
        "chunk_turns": chunk_turns,
        "session_gap_seconds": SESSION_GAP_SECONDS,
        "timestamp_timezone": "Asia/Shanghai",
    }
    report = {
        "run_count": len(run_ids),
        "strict_allowlist": strict_allowlist,
        "message_count": len(messages),
        "chunk_count": len(chunks),
        "session_count": manifest["session_count"],
        "messages_by_channel": Counter(message.channel for message in messages),
        "messages_by_role": Counter(message.speaker_role for message in messages),
        "excluded": audit.excluded,
        "receipts": audit.receipts,
        "linkage": audit.linkage,
        "anomalies": {
            "total": len(audit.anomalies),
            "by_type": Counter(entry["anomaly_type"] for entry in audit.anomalies),
        },
        "provenance_verified": True,
    }
    anomalies = existing + audit.anomalies
    summary = {
        "summary": True,
        "total_anomalies": len(anomalies),
        "normalization_anomalies": len(audit.anomalies),
        "by_type": Counter(entry["anomaly_type"] for entry in anomalies),
    }
    for path in outputs.values():
        path.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(outputs["messages"], _json_lines(map(asdict, messages)))
    source.write_text(outputs["chunks"], _json_lines(map(asdict, chunks)))
    source.write_json(outputs["report"], report)
    source.write_text(outputs["skipped"], _json_lines([*anomalies, summary]))
    source.write_json(outputs["manifest"], manifest)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs-root", required=True, type=Path)
    parser.add_argument("--audit", type=Path, help="select runs from a P2-01 scan-report.json")
    parser.add_argument("--folder-date-from", type=source.folder_date, help="inclusive start when no audit is given")
    parser.add_argument("--folder-date-to", type=source.folder_date, help="inclusive end when no audit is given")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--strict-allowlist", action="store_true", default=True, help="skip and audit unknown events (default)")
    parser.add_argument("--chunk-turns", type=int, default=3)
    args = parser.parse_args(argv)
    try:
        return build_corpus(
            args.runs_root, args.out, audit_file=args.audit, folder_date_from=args.folder_date_from,
            folder_date_to=args.folder_date_to, strict_allowlist=args.strict_allowlist, chunk_turns=args.chunk_turns,
        )
    except (ValueError, OSError, RecursionError, RuntimeError):
        parser.exit(2, "build_corpus: invalid or inaccessible input/output\n")


if __name__ == "__main__":
    raise SystemExit(main())
