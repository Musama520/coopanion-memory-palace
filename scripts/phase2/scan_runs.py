"""Scan Coopanion runs and write a metadata-only audit."""

import argparse
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

if __package__:
    from . import verify_source as source
else:
    import verify_source as source


CHECKPOINT_FILES = ("events.jsonl", "toolcalls.jsonl", "transcript.jsonl")
SCHEMA_FILES = ("run.json", *CHECKPOINT_FILES)
OPTIONAL_FILES = (*CHECKPOINT_FILES, "log.jsonl")
TRANSCRIPT_TYPES = (
    "reasoning", "function_call", "function_call_output", "external_event_frame", "boundary"
)
TIMESTAMP = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:[.,]([0-9]+))?(Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)"
)
AUDIT_LABEL = re.compile(r"[A-Za-z0-9_$][A-Za-z0-9_.$:@/-]{0,95}")
CREDENTIAL_FIELDS = {
    "apikey": "api_key_field",
    "xapikey": "api_key_field",
    "authorization": "authorization_field",
    "cookie": "cookie",
    "setcookie": "cookie",
    "code": "oauth_callback",
    "accesstoken": "oauth_callback",
    "refreshtoken": "oauth_callback",
    "idtoken": "oauth_callback",
    "privatekey": "private_key",
    "clientsecret": "secret_field",
    "password": "secret_field",
    "secret": "secret_field",
    "token": "secret_field",
}
RECEIPT_STATUS = re.compile(
    r"\b(?:delivered|unconfirmed|review_or_disabled|failed)\b", re.IGNORECASE
)
RECEIPT_RATIO = re.compile(
    r"\b(partial)\s+([0-9]{1,6})/([0-9]{1,6})(?![0-9])"
    r"|(?<![\w/])0/([0-9]{1,6})(?![\w/])",
    re.IGNORECASE,
)

# UTC boundaries from the IANA tzdb Asia/Shanghai rules. This keeps historical
# local dates available on Windows installations without an IANA database.
# https://data.iana.org/time-zones/tzdb/asia
SHANGHAI_STANDARD_TIME = datetime(1900, 12, 31, 15, 54, 17, tzinfo=UTC)
SHANGHAI_DAYLIGHT_PERIODS = tuple(
    (datetime.fromisoformat(start + "Z"), datetime.fromisoformat(end + "Z"))
    for start, end in (
        ("1919-04-12T16:00", "1919-09-30T15:00"),
        ("1940-05-31T16:00", "1940-10-12T15:00"),
        ("1941-03-14T16:00", "1941-11-01T15:00"),
        ("1942-01-30T16:00", "1945-09-01T15:00"),
        ("1946-05-14T16:00", "1946-09-30T15:00"),
        ("1947-04-14T16:00", "1947-10-31T15:00"),
        ("1948-04-30T16:00", "1948-09-30T15:00"),
        ("1949-04-30T16:00", "1949-05-27T15:00"),
        ("1986-05-03T18:00", "1986-09-13T17:00"),
        ("1987-04-11T18:00", "1987-09-12T17:00"),
        ("1988-04-16T18:00", "1988-09-10T17:00"),
        ("1989-04-15T18:00", "1989-09-16T17:00"),
        ("1990-04-14T18:00", "1990-09-15T17:00"),
        ("1991-04-13T18:00", "1991-09-14T17:00"),
    )
)


def shanghai_date(instant):
    if instant < SHANGHAI_STANDARD_TIME:
        offset = timedelta(hours=8, minutes=5, seconds=43)
    elif any(start <= instant < end for start, end in SHANGHAI_DAYLIGHT_PERIODS):
        offset = timedelta(hours=9)
    else:
        offset = timedelta(hours=8)
    return (instant + offset).date()


def timestamp(value):
    match = TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("invalid timestamp")
    base, fraction, zone = match.groups()
    instant = datetime.fromisoformat(base + zone).astimezone(UTC)
    shanghai_date(instant)  # Check that both report views are representable.
    return instant, (fraction or "").rstrip("0")


def timestamp_json(value):
    if value is None:
        return None
    instant, fraction = value
    suffix = "." + fraction if fraction else ""
    return {
        "utc": instant.isoformat(timespec="seconds").removesuffix("+00:00") + suffix + "Z",
        "local_date": shanghai_date(instant).isoformat(),
    }


def audit_label(value):
    if value is None:
        return None
    if not isinstance(value, str):
        return "<invalid-type>"
    if not AUDIT_LABEL.fullmatch(value) or source.sensitive_types(value):
        return "<redacted>"
    return value


def audit_field(name):
    # Dots separate path components in output. A field name containing a dot
    # is valid schema metadata, so escape it before combining nested paths.
    return audit_label(name).replace(".", r"\.")


def _reject_json_constant(_value):
    raise ValueError("non-JSON constant")


def decode_json(data):
    return json.loads(data, parse_constant=_reject_json_constant)


def objects(value):
    return value if isinstance(value, dict) else {}


def embedded_json(value):
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return decode_json(value)
        except (ValueError, RecursionError):
            pass
    return value


def value_type(value):
    return {
        str: "string", int: "number", float: "number", bool: "boolean",
        list: "array", dict: "object", type(None): "null",
    }[type(value)]


def sensitive_fields(record):
    """Yield one hit per pattern and dotted field path in a record."""
    hits = set()
    stack = [("", record)]
    while stack:
        path, value = stack.pop()
        if isinstance(value, dict):
            for name, child in value.items():
                field = f"{path}.{audit_field(name)}" if path else audit_field(name)
                hits.update((kind, field) for kind in source.sensitive_types(name))
                normalized = re.sub(r"[^a-z]", "", name.lower())
                category = CREDENTIAL_FIELDS.get(normalized)
                if category and child is not None and child != "":
                    # A numeric status code does not represent an OAuth secret.
                    if normalized != "code" or isinstance(child, str):
                        hits.add((category, field))
                stack.append((field, child))
        elif isinstance(value, list):
            stack.extend((path + "[]", child) for child in value)
        elif isinstance(value, str):
            hits.update((kind, path) for kind in source.sensitive_types(value))
            if path in {"args", "receipt"}:
                embedded = embedded_json(value)
                if isinstance(embedded, (dict, list)):
                    stack.append((path, embedded))
    return sorted(hits)


def receipt_patterns(receipt):
    """Read status vocabulary and structural keys from a send receipt."""
    receipt = embedded_json(receipt)
    patterns, keys = set(), set()
    if isinstance(receipt, (dict, list)):
        stack = [("", receipt)]
        texts = []
        while stack:
            path, value = stack.pop()
            if isinstance(value, dict):
                for name, child in value.items():
                    field = f"{path}.{audit_field(name)}" if path else audit_field(name)
                    keys.add(field)
                    stack.append((field, child))
                    if name.lower() in {"status", "state", "result", "delivery_status"}:
                        if isinstance(child, str):
                            texts.append(child)
                    if child is True and RECEIPT_STATUS.fullmatch(name):
                        texts.append(name)
            elif isinstance(value, list):
                stack.extend((path + "[]", child) for child in value)
    else:
        texts = [receipt] if isinstance(receipt, str) else []
    for text in texts:
        for status in RECEIPT_STATUS.findall(text):
            patterns.add("REVIEW_OR_DISABLED" if status.lower() == "review_or_disabled" else status.lower())
        for partial, numerator, denominator, zero_denominator in RECEIPT_RATIO.findall(text):
            if partial:
                patterns.add(f"partial {int(numerator)}/{int(denominator)}")
            else:
                patterns.add(f"0/{int(zero_denominator)}")
    if not patterns:
        patterns.add("missing" if receipt is None else "other")
    return patterns, keys


def call_id(record):
    for key in ("call_id", "callId", "call"):
        candidate = record.get(key)
        if isinstance(candidate, dict):
            candidate = candidate.get("call_id") or candidate.get("callId") or candidate.get("id")
        if isinstance(candidate, str) and candidate.strip():
            return candidate
        if type(candidate) is int:
            return candidate
    return None


def counter_rows(counter, columns):
    return [
        dict(zip(columns, values), count=count)
        for values, count in sorted(counter.items(), key=lambda pair: json.dumps(pair[0]))
    ]


class RunAudit:
    def __init__(self, run_id):
        self.run_id = run_id
        self.min_timestamp = None
        self.max_timestamp = None
        self.timestamp_errors = Counter()
        self.toolcalls = set()
        self.transcript_calls = set()

    def observe_timestamp(self, record, is_message):
        if "ts" not in record or record["ts"] is None:
            problem = "missing_timestamp"
        else:
            try:
                stamp = timestamp(record["ts"])
            except (ValueError, OverflowError):
                problem = "invalid_timestamp"
            else:
                if is_message:
                    if self.min_timestamp is None or stamp < self.min_timestamp:
                        self.min_timestamp = stamp
                    if self.max_timestamp is None or stamp > self.max_timestamp:
                        self.max_timestamp = stamp
                return None
        self.timestamp_errors[problem] += 1
        return problem

    def report(self):
        return {
            "run_id": self.run_id,
            "min_message_timestamp": timestamp_json(self.min_timestamp),
            "max_message_timestamp": timestamp_json(self.max_timestamp),
            "invalid_timestamps": self.timestamp_errors["invalid_timestamp"],
            "missing_timestamps": self.timestamp_errors["missing_timestamp"],
        }


class Audit:
    def __init__(self):
        self.fields = {name: defaultdict(set) for name in SCHEMA_FILES}
        self.item_fields = defaultdict(set)
        self.args_fields = defaultdict(set)
        self.event_triples = Counter()
        self.senders = Counter()
        self.tool_tuples = Counter()
        self.receipts = defaultdict(Counter)
        self.receipt_keys = defaultdict(Counter)
        self.transcript_triples = Counter()
        self.transcript_types = Counter()
        self.message_roles = Counter()
        self.anomalies = []
        self.by_type = Counter()
        self.sensitive_by_type = Counter()
        self.sensitive_by_field = Counter()
        self.total_lines = 0
        self.toolcalls_count = 0
        self.read_errors = 0

    def anomaly(self, run, filename, line, kind, field=None):
        self.anomalies.append({
            "run_id": run.run_id,
            "source_file": filename,
            "source_line": line,
            "anomaly_type": kind,
            "field_name": field,
        })
        self.by_type[kind] += 1

    def sensitive(self, run, filename, line, kind, field):
        self.anomaly(run, filename, line, kind, field)
        self.sensitive_by_type[kind] += 1
        self.sensitive_by_field[(kind, field)] += 1

    @staticmethod
    def observe_fields(fields, record):
        for name, value in record.items():
            fields[audit_label(name)].add(value_type(value))

    def observe(self, run, filename, line, raw):
        try:
            record = decode_json(raw)
        except (ValueError, RecursionError):
            self.anomaly(run, filename, line, "corrupt_json")
            for kind in sorted(source.sensitive_types(raw.decode("utf-8", errors="replace"))):
                self.sensitive(run, filename, line, kind, None)
            return
        for kind, field in sensitive_fields(record):
            self.sensitive(run, filename, line, kind, field or None)
        if not isinstance(record, dict):
            self.anomaly(run, filename, line, "non_object_json")
            return

        if filename not in self.fields:
            return
        self.observe_fields(self.fields[filename], record)
        if filename == "run.json":
            return
        if filename == "events.jsonl":
            self.observe_event(record)
            is_message = isinstance(record.get("text"), str) or record.get("type") == "message"
        elif filename == "toolcalls.jsonl":
            self.observe_toolcall(run, record)
            is_message = False
        else:
            is_message = self.observe_transcript(run, record)
        problem = run.observe_timestamp(record, is_message)
        if problem:
            self.anomaly(run, filename, line, problem, "ts")

    def observe_event(self, record):
        self.event_triples[tuple(audit_label(record.get(key)) for key in ("source", "type", "origin"))] += 1
        self.senders[(audit_label(record.get("senderKey")),)] += 1

    def observe_toolcall(self, run, record):
        self.toolcalls_count += 1
        self.observe_fields(self.args_fields, objects(embedded_json(record.get("args"))))
        tool, mod, role = (audit_label(record.get(key)) for key in ("tool", "mod", "role"))
        failed = record.get("failed")
        if failed is not None and not isinstance(failed, bool):
            failed = "<invalid-type>"
        self.tool_tuples[(tool, mod, role, failed)] += 1
        raw_tool = record.get("tool")
        if isinstance(raw_tool, str) and any(word in raw_tool.lower() for word in ("send", "say")):
            patterns, keys = receipt_patterns(record.get("receipt"))
            self.receipts[tool].update(patterns)
            self.receipt_keys[tool].update(keys)
        identifier = call_id(record)
        if identifier is not None:
            run.toolcalls.add(identifier)

    def observe_transcript(self, run, record):
        item = objects(record.get("item"))
        self.observe_fields(self.item_fields, item)
        kind, item_type, role = (
            audit_label(record.get("kind")), audit_label(item.get("type")), audit_label(item.get("role"))
        )
        self.transcript_triples[(kind, item_type, role)] += 1
        # Some transcript markers are a top-level kind, others are item types.
        for marker in {kind, item_type}.intersection(TRANSCRIPT_TYPES):
            self.transcript_types[marker] += 1
        if {kind, item_type}.intersection(("function_call", "function_call_output")):
            identifier = call_id(item)
            if identifier is None:
                identifier = call_id(record)
            if identifier is not None:
                run.transcript_calls.add(identifier)
        is_message = "message" in (kind, item_type)
        if is_message:
            self.message_roles[(role,)] += 1
        return is_message

    def schema(self):
        def fields_json(fields):
            return {name: sorted(types) for name, types in fields.items()}

        fields = {name: fields_json(schema) for name, schema in self.fields.items()}
        fields["transcript.item"] = fields_json(self.item_fields)
        fields["toolcalls.args"] = fields_json(self.args_fields)
        return {
            "fields": fields,
            "events": {
                "triples": counter_rows(self.event_triples, ("source", "type", "origin")),
                "sender_keys": counter_rows(self.senders, ("senderKey",)),
            },
            "toolcalls": {
                "tuples": counter_rows(self.tool_tuples, ("tool", "mod", "role", "failed")),
                "send_receipts": {
                    tool: {"patterns": counts, "json_keys": self.receipt_keys[tool]}
                    for tool, counts in self.receipts.items()
                },
            },
            "transcript": {
                "triples": counter_rows(self.transcript_triples, ("kind", "item_type", "item_role")),
                "counts": {
                    **{kind: self.transcript_types[kind] for kind in TRANSCRIPT_TYPES},
                    "message": {
                        "total": sum(self.message_roles.values()),
                        "by_role": counter_rows(self.message_roles, ("role",)),
                    },
                },
            },
        }

    def skipped_lines(self):
        for entry in self.anomalies:
            yield json.dumps(entry, sort_keys=True) + "\n"
        summary = {"summary": True, "total_anomalies": len(self.anomalies), "by_type": self.by_type}
        yield json.dumps(summary, sort_keys=True) + "\n"

    def linkage(self, runs):
        function_calls = self.transcript_types["function_call"]
        external_frames = self.transcript_types["external_event_frame"]
        return {
            "matched": sum(len(run.toolcalls & run.transcript_calls) for run in runs),
            "orphan_toolcalls": sum(len(run.toolcalls - run.transcript_calls) for run in runs),
            "orphan_transcript": sum(len(run.transcript_calls - run.toolcalls) for run in runs),
            "toolcalls_count": self.toolcalls_count,
            "function_call_count": function_calls,
            "external_event_frame_count": external_frames,
            "function_call_minus_external_event_frame": function_calls - external_frames,
        }


def scan_file(audit, run, filename, snapshot):
    entry = {"path": filename, "size_bytes": snapshot.size_bytes, "line_count": None}
    is_jsonl = snapshot.path.suffix == ".jsonl"
    if not is_jsonl and filename != "run.json":
        return entry
    if is_jsonl:
        entry.update(line_count=0, pending_unterminated_tail=False, pending_tail_bytes=0)
    digest = hashlib.sha256() if filename in CHECKPOINT_FILES else None
    if digest is not None:
        entry["committed_byte_offset"] = 0
    try:
        with snapshot.path.open("rb", buffering=0) as stream:
            if is_jsonl:
                _scan_jsonl(audit, run, filename, stream, entry, snapshot.size_bytes, digest)
            else:
                data = b"".join(source.bounded_chunks(stream, snapshot.size_bytes))
                entry["line_count"] = data.count(b"\n") + int(bool(data) and not data.endswith(b"\n"))
                audit.observe(run, filename, 1, data)
    except OSError:
        audit.read_errors += 1
        audit.anomaly(run, filename, None, "source_read_error")
        entry["read_error"] = True
    if digest is not None:
        entry["committed_prefix_sha256"] = digest.hexdigest()
    return entry


def _scan_jsonl(audit, run, filename, stream, entry, size, digest):
    line = bytearray()
    for chunk in source.bounded_chunks(stream, size):
        *complete, tail = chunk.split(b"\n")
        for fragment in complete:
            line.extend(fragment)
            line.append(10)
            entry["line_count"] += 1
            audit.total_lines += 1
            if digest is not None:
                digest.update(line)
                entry["committed_byte_offset"] += len(line)
            audit.observe(run, filename, entry["line_count"], line)
            line.clear()
        line.extend(tail)
    if line:
        entry["pending_unterminated_tail"] = True
        entry["pending_tail_bytes"] = len(line)
        audit.anomaly(run, filename, entry["line_count"] + 1, "pending_unterminated_tail")


def scan_runs(root, date_from, date_to, out, expect_runs=None, verify_prefix=False):
    """Scan a fixed inventory and return the CLI success/failure code."""
    root = Path(root).resolve(strict=True)
    out = source.outside_source(out, root)
    runs = source.select_runs(root, date_from, date_to)
    files = source.inventory(root, runs)
    out.mkdir(parents=True, exist_ok=True)
    before = None
    if verify_prefix:
        before = source.snapshot_inventory(files, date_from, date_to)
        source.write_json(out / "source-before.json", before)

    by_run = defaultdict(list)
    for relative, info in files.items():
        run_name = info.path.relative_to(root).parts[0]
        by_run[run_name].append((relative.split("/", 1)[1], info))

    audit = Audit()
    manifests = []
    observed_runs = []
    for name, day in runs.items():
        run = RunAudit(source.audit_path(Path(name)))
        observed_runs.append(run)
        run_files = by_run[name]
        filenames = {filename for filename, _info in run_files}
        missing = [filename for filename in OPTIONAL_FILES if filename not in filenames]
        for filename in missing:
            audit.anomaly(run, filename, None, "missing_optional_file")
        if "run.json" not in filenames:
            audit.anomaly(run, "run.json", None, "missing_required_file")
        manifests.append({
            "run_id": run.run_id,
            "folder_date": day.isoformat(),
            "files": [scan_file(audit, run, filename, info) for filename, info in run_files],
            "missing_optional_files": missing,
        })

    verification = {"enabled": verify_prefix, "ok": None}
    if before is not None:
        after = source.capture_snapshot(root, date_from, date_to, before)
        source.write_json(out / "source-after.json", after)
        verification.update(source.verify_snapshots(before, after))

    count_matches = expect_runs is None or expect_runs == len(runs)
    report = {
        "run_count": len(runs),
        "expected_runs": expect_runs,
        "run_count_matches_expectation": count_matches,
        "total_lines_scanned": audit.total_lines,
        "zero_crash": True,
        "source_read_errors": audit.read_errors,
        "timestamp_timezone": "Asia/Shanghai",
        "runs": [run.report() for run in observed_runs],
        "linkage": audit.linkage(observed_runs),
        "sensitive_hits": {
            "total": sum(audit.sensitive_by_type.values()),
            "by_type": audit.sensitive_by_type,
            "by_type_and_field": counter_rows(audit.sensitive_by_field, ("type", "field_name")),
        },
        "anomalies": {"total": len(audit.anomalies), "by_type": audit.by_type},
        "source_prefix_verification": verification,
    }
    source.write_json(out / "run-manifest.json", {"runs": manifests})
    source.write_json(out / "schema-enum.json", audit.schema())
    source.write_json(out / "scan-report.json", report)
    source.write_text(out / "skipped.log", audit.skipped_lines())
    return int(not count_matches or audit.read_errors > 0 or verification["ok"] is False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source.add_scope_arguments(parser)
    parser.add_argument("--expect-runs", type=int)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--snapshot-prefix-verify", action="store_true")
    args = parser.parse_args(argv)
    if args.expect_runs is not None and args.expect_runs < 0:
        parser.error("--expect-runs must be non-negative")
    try:
        return scan_runs(
            args.runs_root, args.folder_date_from, args.folder_date_to, args.out,
            args.expect_runs, args.snapshot_prefix_verify,
        )
    except (ValueError, OSError, RuntimeError):
        parser.exit(2, "scan_runs: invalid or inaccessible input/output\n")


if __name__ == "__main__":
    raise SystemExit(main())
