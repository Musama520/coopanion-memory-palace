"""Read-only health diagnostic for Coopanion host, Hook, usage cache, and Phase 2 index."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import sqlite3
import math
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO), str(REPO / "src")]

from phase2.runtime.snapshot import CURRENT, current_snapshot  # noqa: E402
from scripts.phase2.coopanion import inspect_host  # noqa: E402

RUN_ID_RE = re.compile(r"^r-(\d{8})-(\d{6})-[A-Za-z0-9]+$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DEFAULT_DAYS = 7
DEFAULT_CACHE_DISCOUNT = 0.1
DEFAULT_PEAK_THRESHOLD = 150_000
# Log inputs are untrusted. Only display the request Hook's fixed diagnostic vocabulary.
RECALL_REASONS = frozenset({
    'passed', 'pruned_turn_salvage', 'workspace_note', 'date_ordinal', 'date_recap', 'date_topic',
    'date_no_match', 'date_invalid', 'date_index_unavailable', 'no_hits_after_dedup',
    'missing_source_pointers', 'empty_query_or_corpus', 'no_query_terms',
    'missing_numeric_or_quantity_evidence', 'missing_target_attribute', 'missing_subject_entity',
    'no_literal_evidence', 'no_specific_term_in_corpus', 'filtered_by_coverage_or_score_gate',
    'below_relevance_threshold', 'insufficient_retrieval_intent', 'no_hits_within_budget',
    'store_provenance_mismatch', 'owner_mismatch', 'missing_store', 'offline_rebuild_required',
    'invalid_json', 'bridge_error', 'unverified_event', 'bridge_unavailable', 'bridge_invalid_result',
    'unknown', 'no_query',
})


def _parse_iso_date(raw: str, label: str) -> date:
    if not isinstance(raw, str) or not ISO_DATE_RE.fullmatch(raw) or raw.startswith("0000"):
        raise ValueError(f"invalid {label} date: expected YYYY-MM-DD")
    return date.fromisoformat(raw)


def _parse_ts(raw: Any) -> datetime | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        # 兼容秒级与毫秒级 Unix 时间戳。
        value = float(raw)
        if value > 1e12:
            value /= 1000.0
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _dig(obj: Any, path: str) -> Any:
    current = obj
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _first_number(objs: tuple[Any, ...], paths: tuple[str, ...]) -> float | None:
    for obj in objs:
        if not isinstance(obj, dict):
            continue
        for path in paths:
            val = _dig(obj, path)
            if val is None or isinstance(val, bool):
                continue
            if isinstance(val, (int, float)) and math.isfinite(val):
                return float(val)
            if isinstance(val, str):
                text = val.strip()
                if not text:
                    continue
                try:
                    if math.isfinite(number := float(text)):
                        return number
                except ValueError:
                    continue
    return None


def _first_str(objs: tuple[Any, ...], paths: tuple[str, ...]) -> str | None:
    for obj in objs:
        if not isinstance(obj, dict):
            continue
        for path in paths:
            val = _dig(obj, path)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _resolve_config_path(config: Path | None) -> Path | None:
    if config is not None:
        return Path(config)
    env_cfg = os.environ.get("MP_P2_HOOK_CONFIG", "").strip()
    if env_cfg:
        candidate = Path(env_cfg)
        return candidate if candidate.is_file() else None
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidate = Path(local_app_data) / "Memory-Palace-Lite" / "phase2" / "config" / "hook-settings.json"
        if candidate.is_file():
            return candidate
    return None


def _read_config_paths(config_path: Path | None) -> dict[str, Any]:
    # Keep only paths, activation state and a local digest. Never emit the peer or its digest.
    out: dict[str, Any] = dict(runs_root=None, store_root=None, usage_path=None, corpus_root=None,
                               enabled=None, owner=None, invalid=False)
    if config_path is None:
        return out
    try:
        data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        out["invalid"] = True
        return out
    for key in ("runs_root", "store_root", "usage_path", "corpus_root"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = Path(val)
    if isinstance(data.get("corpus_messages_path"), str):
        out["corpus_root"] = Path(data["corpus_messages_path"]).parent
    out["enabled"] = data.get("enabled") if type(data.get("enabled")) is bool else None
    peer = data.get("private_peer")
    if isinstance(peer, str) and re.fullmatch(r"private:\S+", peer):
        out["owner"] = hashlib.sha256(peer.encode()).hexdigest()
    elif "private_peer" in data or "history_messages" in data:
        out["invalid"] = True
        out["owner"] = "invalid"
    return out


def _discover_disk_runs(runs_root: Path | None) -> list[str]:
    if runs_root is None or not runs_root.is_dir():
        return []
    try:
        names = [p.name for p in runs_root.iterdir() if p.is_dir() and RUN_ID_RE.fullmatch(p.name)]
    except OSError:
        return []
    return sorted(names)


def _scan_latest_run_log(runs_root: Path | None, latest_run: str | None) -> dict[str, Any]:
    stats = {
        "log_present": False, "hook_total": 0, "hook_injected": 0, "hook_prune_only": 0,
        "startup_sync": 0, "startup_result": 0, "session_guard": 0, "handoff": 0,
        "malformed_lines": 0, "request_total": 0, "fold_only": 0, "blocked": 0,
        "measured_requests": 0, "last_input_estimate": None,
        "window_shifts": 0, "warm_requests": 0, "carried_tokens": 0,
        "lookup_pending": 0, "lookup_hints": 0, "feedback_decisions": {},
        "last_mode": None, "defaults_used": 0, "owner_mismatches": 0, "bridge_errors": 0,
        "near_limit": 0, "checked_rounds": set(), "debug_rounds": set(), "recall_reasons": {},
    }
    if runs_root is None or not latest_run:
        return stats
    folder = runs_root / latest_run
    # Runlog rotates log.jsonl to log.1.jsonl. Keep round evidence across the boundary.
    for name in ("log.1.jsonl", "log.jsonl"):
        path = folder / name
        if not path.is_file() or path.is_symlink():
            continue
        try:
            with path.open("r", encoding="utf-8-sig", errors="replace") as stream:
                stats["log_present"] = True
                for line in stream:
                    if not line.strip():
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        stats["malformed_lines"] += 1
                        continue
                    if isinstance(entry, dict) and entry.get("run") in (None, latest_run):
                        _count_event(stats, entry)
        except OSError:
            stats["malformed_lines"] += 1
    return stats


def _input_estimate(data, number):
    """Keep only bounded numbers from a consistent, allowed pre-send estimate."""
    parts = data.get("inputParts")
    keys = ("tools", "system", "history", "handoff", "memory", "current", "other")
    if not isinstance(parts, dict) or set(parts) != set(keys):
        return None
    total = data.get("estimatedInput")
    tools, compacted, saved = (data.get(k) for k in ("toolCount", "compactedTools", "toolTokensSaved"))
    if (any(type(n) is not int or not 0 <= n <= 100_000_000
            for n in (total, tools, compacted, saved, *parts.values()))
            or compacted > tools or sum(parts.values()) != total or (saved and not compacted)):
        return None
    return dict(round=number, estimated_input=total, input_parts={k: parts[k] for k in keys},
                tool_count=tools, compacted_tools=compacted, tool_tokens_saved=saved)


def _count_event(stats, entry):
    event = _first_str((entry,), ("event", "meta.event", "data.event")) or ""
    data = entry["data"] if isinstance(entry.get("data"), dict) else {}
    number = data.get("round", entry.get("round"))
    valid_round = type(number) is int and number > 0
    if event == "memory_palace_request":
        stats["request_total"] += 1
        if "retrievalReason" in data:
            reason = data["retrievalReason"]
            if not isinstance(reason, str) or reason not in RECALL_REASONS:
                reason = "unknown"
            counts = stats["recall_reasons"]
            counts[reason] = counts.get(reason, 0) + 1
        mode = data.get("mode")
        allowed = ("active", "disabled", "invalid_config", "config_unavailable", "hook_error")
        stats["last_mode"] = mode if mode in allowed else "unknown"
        if data.get("blocked") is True:
            stats["blocked"] += 1
        elif valid_round:
            stats["checked_rounds"].add(number)
            if mode == "active" and data.get("blocked") is False:
                stats["window_shifts"] += int(data.get("windowShift") is True)
                carried = data.get("carriedTokens")
                if data.get("warmWindow") is True and type(carried) is int and 0 < carried <= 3600:
                    stats["warm_requests"] += 1
                    stats["carried_tokens"] += carried
                if data.get("lookupPending") is True:
                    stats["lookup_pending"] += 1
                    stats["lookup_hints"] += int(data.get("lookupHint") is True)
            estimate = _input_estimate(data, number)
            if estimate and data.get("blocked") is False and mode == "active":
                stats["measured_requests"] += 1
                stats["last_input_estimate"] = estimate
        if data.get("folded") and not data.get("prunedRecords") and not data.get("injectedChars"):
            stats["fold_only"] += 1
        stats["defaults_used"] += int(data.get("defaulted") is True)
        stats["near_limit"] += int(data.get("nearLimit") is True)
        stats["owner_mismatches"] += int(data.get("retrieval") == "owner_mismatch")
        stats["bridge_errors"] += int(data.get("retrieval") == "bridge_error")
    elif event == "memory_palace_feedback" and valid_round and type(data.get("hinted")) is bool:
        # A call choice does not establish handler success or message delivery.
        value = data.get("decision")
        if value in ("reply_requested", "end_without_reply", "no_channel_call", "other_tool", "incomplete"):
            counts = stats["feedback_decisions"]
            counts[value] = counts.get(value, 0) + 1
    elif event == "round" and valid_round and entry.get("level") in ("debug", "trace"):
        stats["debug_rounds"].add(number)
    elif event == "memory_palace_hook":
        stats["hook_total"] += 1
        injected = _first_number((entry,), ("data.injectedChars", "injectedChars", "data.injected_chars", "injected_chars"))
        stats["hook_injected" if (injected or 0) > 0 else "hook_prune_only"] += 1
    elif event == "memory_palace_startup_sync":
        stats["startup_sync"] += 1
    elif event == "memory_palace_startup_result":
        stats["startup_result"] += 1
    elif event == "memory_palace_session_guard":
        stats["session_guard"] += 1
    elif event in ("handoff", "context_handoff", "session_handoff"):
        stats["handoff"] += 1


def _resolve_usage_path(usage: Path | None, runs_root: Path | None, latest_run: str | None) -> Path | None:
    if usage is not None:
        candidate = usage / "usage.jsonl" if usage.is_dir() else usage
        return candidate if candidate.is_file() else candidate
    if runs_root is not None:
        candidates = [runs_root.parent / "usage.jsonl", runs_root / "usage.jsonl"]
        if latest_run:
            candidates.append(runs_root / latest_run / "usage.jsonl")
        for candidate in candidates:
            if candidate.is_file():
                return candidate
    return None


def _parse_usage_row(row: dict[str, Any]) -> dict[str, Any]:
    usage_obj = row.get("usage")
    attempt_obj = row.get("attempt")
    objs = (row, usage_obj, attempt_obj)

    prompt = _first_number(
        objs,
        (
            "promptTokens",
            "attempt.meters.input",
            "meters.input",
            "inputTokens",
            "input_tokens",
            "prompt_tokens",
            "totalInputTokens",
        ),
    )
    cached = _first_number(
        objs,
        (
            "cacheHitTokens",
            "attempt.meters.cachedInput",
            "meters.cachedInput",
            "cachedTokens",
            "cached_tokens",
            "cache_read_input_tokens",
            "cacheReadTokens",
            "prompt_tokens_details.cached_tokens",
            "input_tokens_details.cached_tokens",
        ),
    )
    cache_miss = _first_number(objs, ("cacheMissTokens", "cache_miss_tokens"))
    output = _first_number(
        objs,
        (
            "completionTokens",
            "attempt.meters.output",
            "meters.output",
            "outputTokens",
            "output_tokens",
            "completion_tokens",
        ),
    )

    meters = _dig(row, "attempt.meters")
    if isinstance(meters, dict):
        # V2 top-level counters turn nullable measurements into zero. Trust the meters.
        if "input" in meters:
            prompt = _first_number((meters,), ("input",))
        if "cachedInput" in meters or "uncachedInput" in meters:
            cached = _first_number((meters,), ("cachedInput",))
            cache_miss = _first_number((meters,), ("uncachedInput",))
    if prompt is None and cached is not None and cache_miss is not None:
        prompt = cached + cache_miss
    if cached is None and prompt is not None and cache_miss is not None:
        cached = prompt - cache_miss
    prompt_val = max(0.0, prompt or 0.0)
    known = cached is not None and 0 <= cached <= prompt_val
    cached_val = cached if known else 0.0
    uncached_val = prompt_val - cached_val if known else 0.0
    number = row.get("round")
    number = number if type(number) is int and number > 0 else None
    is_main = (number is not None or isinstance(row.get("sources"), dict)) and not str(row.get("role")).startswith("worlds.")
    output_val = max(0.0, output or 0.0)

    model = _first_str((row, attempt_obj, usage_obj), ("model",)) or "unknown"
    ts_dt = _parse_ts(row.get("ts") or row.get("timestamp") or row.get("time"))
    run_id = _first_str((row, usage_obj), ("run", "runId", "run_id"))
    return {
        "prompt": prompt_val,
        "cached": cached_val,
        "uncached": uncached_val,
        "output": output_val,
        "model": model,
        "ts": ts_dt,
        "run": run_id, "round": number, "main": is_main, "cache_known": known, "input_known": prompt is not None,
    }


def _read_usage_rows(path: Path | None) -> tuple[bool, list[dict[str, Any]], int]:
    if path is None or not path.is_file():
        return False, [], 0
    rows: list[dict[str, Any]] = []
    malformed = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                text = line.strip()
                if not text:
                    continue
                try:
                    raw = json.loads(text)
                except json.JSONDecodeError:
                    malformed += 1
                    continue
                if not isinstance(raw, dict):
                    continue
                rows.append(_parse_usage_row(raw))
    except OSError:
        return False, [], malformed
    return True, rows, malformed


def _aggregate_bucket(items: list[dict[str, Any]], cache_discount: float, peak_threshold: int) -> dict[str, Any]:
    calls = len(items)
    if calls == 0:
        return {
            "calls": 0, "cache_unknown_calls": 0,
            "total_prompt": 0,
            "avg_prompt": 0.0,
            "total_cached": 0,
            "total_uncached": 0,
            "cache_hit_rate_pct": 0.0,
            "total_eq_10pct": 0.0,
            "avg_eq_10pct": 0.0,
            "cold_calls": 0,
            "cold_share_pct": 0.0,
            "peak_prompt": 0,
            "peak_over_threshold_count": 0,
            "total_output": 0,
        }
    total_prompt = sum(item["prompt"] for item in items)
    unknown = sum(not item["cache_known"] for item in items)
    total_cached = sum(item["cached"] for item in items)
    total_uncached = sum(item["uncached"] for item in items)
    total_output = sum(item["output"] for item in items)
    total_eq = sum(item["uncached"] + cache_discount * item["cached"] for item in items)
    cold_calls = sum(1 for item in items if item["cache_known"] and item["cached"] / item["prompt"] < 0.5)
    peak_prompt = max(item["prompt"] for item in items)
    peak_over = sum(1 for item in items if item["prompt"] > peak_threshold)
    return {
        "calls": calls, "cache_unknown_calls": unknown,
        "total_prompt": int(round(total_prompt)),
        "avg_prompt": round(total_prompt / calls, 1),
        "total_cached": None if unknown else int(round(total_cached)),
        "total_uncached": None if unknown else int(round(total_uncached)),
        "cache_hit_rate_pct": None if unknown else round(100.0 * total_cached / total_prompt, 2) if total_prompt > 0 else 0.0,
        "total_eq_10pct": None if unknown else round(total_eq, 1),
        "avg_eq_10pct": None if unknown else round(total_eq / calls, 1),
        "cold_calls": cold_calls,
        "cold_share_pct": None if unknown else round(100.0 * cold_calls / calls, 2),
        "peak_prompt": int(round(peak_prompt)),
        "peak_over_threshold_count": peak_over,
        "total_output": int(round(total_output)),
    }


def _latest_main_usage(latest_run, usage_path, usage_rows, runs_root):
    if not latest_run:
        return []
    local = runs_root / latest_run / "usage.jsonl"
    if local.is_file():
        if usage_path != local:
            _, usage_rows, _ = _read_usage_rows(local)
        runs = (None, latest_run)
    else:
        runs = (latest_run,)
    return [row for row in usage_rows if row["prompt"] > 0 and row["main"] and row["run"] in runs]


def _check_coverage(stats, main, alerts, enabled):
    checked = stats.pop("checked_rounds")
    debug = stats.pop("debug_rounds")
    # Provider retries share a round. Missing info logs alone cannot prove failure.
    rounds = sorted({r["round"] for r in main if r["round"] is not None})
    missing = []
    for number in reversed(rounds[-5:]):
        if number in checked:
            break
        missing.append(number)
    stats["missing_recent_rounds"] = len(missing)
    stats["checked_main_rounds"] = len(checked.intersection(rounds))

    def alert(code, message, level="WARN"):
        alerts.append({"level": level, "code": code, "message": message})

    mode = stats["last_mode"]
    if stats["blocked"]:
        alert("request_blocked", "Input guard stopped a request before sending", "CRITICAL")
    if stats["owner_mismatches"]:
        alert("owner_mismatch", "Personal retrieval refused due to snapshot ownership", "CRITICAL")
    if stats["defaults_used"]:
        alert("guard_defaulted", "Invalid limits replaced with defaults")
    if stats["near_limit"]:
        alert("near_limit", "An input estimate reached 90% of the effective limit")
    if stats["bridge_errors"]:
        alert("bridge_error", "At least one local search was unavailable")
    if enabled is False or mode == "disabled":
        alert("hook_disabled", "Retrieval and history folding are disabled")
    elif mode and mode != "active":
        alert("hook_unavailable", "Latest request could not use the configured Hook", "CRITICAL")
    elif missing and (set(missing).intersection(debug) or
                      (len(missing) >= 2 and checked and min(checked) < min(missing))):
        alert("silent_hook_failure", "Recent main rounds lack matching pre-send checks", "CRITICAL")
    elif not stats["request_total"] or missing or not stats["checked_main_rounds"]:
        alert("runtime_unverified", "No matching recent main request evidence, or log coverage is incomplete")


def _extract_indexed_runs(watermarks: dict[str, Any]) -> set[str]:
    runs: set[str] = set()
    for key in ("runs", "run_watermarks", "watermarks"):
        raw = watermarks.get(key)
        if isinstance(raw, dict):
            runs.update(k for k in raw.keys() if isinstance(k, str) and k.strip())
        elif isinstance(raw, list):
            runs.update(k for k in raw if isinstance(k, str) and k.strip())
    return runs


def _run_folder_date(run_id: str) -> str | None:
    match = RUN_ID_RE.fullmatch(run_id)
    if not match:
        return None
    raw = match.group(1)
    return f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}"


def _watermark_date(watermarks: dict[str, Any], key: str) -> str | None:
    val = watermarks.get(key)
    if isinstance(val, str) and ISO_DATE_RE.fullmatch(val.strip()):
        return val.strip()
    return None


def _inspect_index_freshness(store_root: Path | None, disk_runs: list[str], owner=None, corpus=None) -> dict[str, Any]:
    latest_disk_run = disk_runs[-1] if disk_runs else None
    result: dict[str, Any] = {
        "store_configured": store_root is not None,
        "snapshot_present": False,
        "generation": None,
        "chunk_count": 0,
        "message_count": 0,
        "indexed_run_count": 0,
        "folder_date_from": None,
        "folder_date_to": None,
        "latest_indexed_run": None,
        "latest_disk_run": latest_disk_run,
        "lagging_completed_runs": [],
        "current_mtime_iso": None,
        "error": None,
    }
    if store_root is None or not store_root.exists():
        return result
    try:
        snapshot = current_snapshot(store_root, corpus)
    except (ValueError, OSError, json.JSONDecodeError):
        result["error"] = "invalid_snapshot"
        return result
    if snapshot is None:
        return result
    result["snapshot_present"] = True
    result["generation"] = snapshot.generation
    if snapshot.state.get("schema") != 2 or not snapshot.database.is_file():
        result["error"] = "database_unavailable"
        return result
    if not snapshot.matches_owner(owner):
        result["error"] = "owner_mismatch"
        return result
    try:
        result["chunk_count"] = int(snapshot.state.get("chunk_count", 0))
        result["message_count"] = int(snapshot.state.get("message_count", 0))
        with closing(sqlite3.connect(snapshot.database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            meta = db.execute("SELECT size,avg_length FROM corpus LIMIT 1").fetchone()
            if not meta or meta[0] != result["chunk_count"]:
                raise ValueError("index generation mismatch")
            db.execute("SELECT id,item,sources FROM docs LIMIT 0")
            db.execute("SELECT term,id FROM posting LIMIT 0")
            db.execute("SELECT term,n FROM frequency LIMIT 0")
    except (OSError, ValueError, TypeError, sqlite3.Error):
        result["error"] = "database_unavailable"
        return result
    pointer = store_root / CURRENT
    try:
        if pointer.is_file():
            mtime = pointer.stat().st_mtime
            result["current_mtime_iso"] = datetime.fromtimestamp(mtime).astimezone().isoformat(
                timespec="seconds"
            )
    except OSError:
        pass
    try:
        watermarks = snapshot.watermarks()
    except (ValueError, OSError, json.JSONDecodeError):
        result["error"] = "invalid_watermarks"
        return result
    folder_date_from = _watermark_date(watermarks, "folder_date_from") if isinstance(watermarks, dict) else None
    folder_date_to = _watermark_date(watermarks, "folder_date_to") if isinstance(watermarks, dict) else None
    result["folder_date_from"] = folder_date_from
    result["folder_date_to"] = folder_date_to
    indexed_runs = _extract_indexed_runs(watermarks) if isinstance(watermarks, dict) else set()
    result["indexed_run_count"] = len(indexed_runs)
    matching = sorted(r for r in indexed_runs if RUN_ID_RE.fullmatch(r))
    result["latest_indexed_run"] = matching[-1] if matching else (sorted(indexed_runs)[-1] if indexed_runs else None)
    # 排除当前最新/可能仍在运行中的目录，且尊重快照配置的 folder_date_from/folder_date_to 范围。
    completed_disk_runs = disk_runs[:-1] if len(disk_runs) > 1 else []
    lagging: list[str] = []
    for run_id in completed_disk_runs:
        if run_id in indexed_runs:
            continue
        run_day = _run_folder_date(run_id)
        if folder_date_from and run_day and run_day < folder_date_from:
            continue
        if folder_date_to and run_day and run_day > folder_date_to:
            continue
        lagging.append(run_id)
    result["lagging_completed_runs"] = lagging
    return result


def build_health_report(
    *,
    app: Path | None = None,
    config: Path | None = None,
    usage: Path | None = None,
    runs_root: Path | None = None,
    store_root: Path | None = None,
    days: int = DEFAULT_DAYS,
    since: str | None = None,
    until: str | None = None,
    model: str | None = None,
    cache_discount: float = DEFAULT_CACHE_DISCOUNT,
    peak_threshold: int = DEFAULT_PEAK_THRESHOLD,
    now: datetime | None = None,
) -> dict[str, Any]:
    if days < 0:
        raise ValueError("days must be >= 0")
    if not (0.0 <= cache_discount <= 1.0):
        raise ValueError("cache_discount must be within [0, 1]")
    if peak_threshold < 0:
        raise ValueError("peak_threshold must be >= 0")

    since_date = _parse_iso_date(since, "since") if since else None
    until_date = _parse_iso_date(until, "until") if until else None
    if since_date and until_date and since_date > until_date:
        raise ValueError("since date must not be after until date")

    ref_now = now if now is not None else datetime.now().astimezone()
    if since_date is None and days > 0:
        anchor = until_date or ref_now.date()
        since_date = anchor - timedelta(days=days - 1)

    config_path = _resolve_config_path(config)
    cfg_paths = _read_config_paths(config_path)
    effective_runs_root = Path(runs_root) if runs_root is not None else cfg_paths["runs_root"]
    effective_store_root = Path(store_root) if store_root is not None else cfg_paths["store_root"]
    effective_usage_hint = Path(usage) if usage is not None else cfg_paths["usage_path"]

    alerts: list[dict[str, str]] = []

    # 1. Host & Hook 健康检查
    host_info: dict[str, Any] = {
        "app_present": False,
        "version": None,
        "loop_patched": None,
        "hook_present": None,
        "core_modules_present": None,
        "core_modules_shadows_loop": None,
        "effective": None,
        "error": None,
    }
    if app is not None and Path(app).exists():
        host_info["app_present"] = True
        try:
            inspected = inspect_host(Path(app))
            host_info.update(inspected)
        except (ValueError, KeyError, OSError, json.JSONDecodeError) as exc:
            host_info["error"] = type(exc).__name__
            alerts.append({
                "level": "CRITICAL",
                "code": "host_inspect_failed",
                "message": "Failed to inspect host installation or build/core-modules.json",
            })
        else:
            if host_info["core_modules_shadows_loop"]:
                alerts.append({
                    "level": "CRITICAL",
                    "code": "core_modules_shadows_loop",
                    "message": "build/core-modules.json shadows loop.ts; disk patch is inactive",
                })
            if not host_info["effective"]:
                alerts.append({
                    "level": "CRITICAL",
                    "code": "hook_not_effective",
                    "message": "Memory Palace Hook is not effective on host",
                })

    if not host_info["app_present"]:
        alerts.append({"level": "WARN", "code": "host_unverified", "message": "No host installation inspected"})
    if cfg_paths["invalid"]:
        alerts.append({"level": "WARN", "code": "invalid_config", "message": "Invalid or unavailable configuration"})
    disk_runs = _discover_disk_runs(effective_runs_root)
    latest_run = disk_runs[-1] if disk_runs else None
    latest_log = _scan_latest_run_log(effective_runs_root, latest_run)

    # 2. Token 与 Prompt Cache 统计
    usage_path = _resolve_usage_path(effective_usage_hint, effective_runs_root, latest_run)
    usage_present, all_usage_rows, usage_malformed = _read_usage_rows(usage_path)
    main = _latest_main_usage(latest_run, usage_path, all_usage_rows, effective_runs_root)
    latest_run_usage_calls = len(main)
    _check_coverage(latest_log, main, alerts, cfg_paths["enabled"])

    model_filter = model.strip().lower() if isinstance(model, str) and model.strip() else None
    filtered_nonzero: list[dict[str, Any]] = []
    zero_token_calls = 0
    unknown_input_calls = 0
    for row in all_usage_rows:
        if since_date or until_date:
            ts_dt = row["ts"]
            if ts_dt is None:
                continue
            row_day = ts_dt.astimezone(ref_now.tzinfo).date() if ts_dt.tzinfo else ts_dt.date()
            if since_date and row_day < since_date:
                continue
            if until_date and row_day > until_date:
                continue
        if model_filter and row["model"].lower() != model_filter:
            continue
        if not row["input_known"]:
            unknown_input_calls += 1
            continue
        if row["prompt"] <= 0:
            zero_token_calls += 1
            continue
        filtered_nonzero.append(row)

    usage_summary = _aggregate_bucket(filtered_nonzero, cache_discount, peak_threshold)
    by_model_buckets: dict[str, list[dict[str, Any]]] = {}
    for row in filtered_nonzero:
        by_model_buckets.setdefault(row["model"], []).append(row)
    by_model = {
        name: _aggregate_bucket(items, cache_discount, peak_threshold)
        for name, items in sorted(by_model_buckets.items())
    }
    usage_section: dict[str, Any] = {
        "source_present": usage_present,
        "malformed_lines": usage_malformed,
        "zero_token_calls": zero_token_calls, "unknown_input_calls": unknown_input_calls,
        "filter": {
            "days": days,
            "since": since_date.isoformat() if since_date else None,
            "until": until_date.isoformat() if until_date else None,
            "model": model.strip() if isinstance(model, str) and model.strip() else None,
            "cache_discount": cache_discount,
            "peak_threshold": peak_threshold,
        },
        **usage_summary,
        "by_model": by_model,
    }

    # 3. 索引新鲜度检查
    if usage_summary["peak_over_threshold_count"]:
        alerts.append({"level": "CRITICAL", "code": "input_peak",
                       "message": f"Measured input exceeded {peak_threshold} tokens in the selected period"})
    index_section = _inspect_index_freshness(effective_store_root, disk_runs, cfg_paths["owner"], cfg_paths["corpus_root"])
    if index_section["error"]:
        alerts.append({
            "level": "CRITICAL",
            "code": "index_invalid",
            "message": f"Index snapshot check failed: {index_section['error']}",
        })
    elif index_section["store_configured"] and not index_section["snapshot_present"]:
        alerts.append({
            "level": "WARN",
            "code": "index_missing",
            "message": "No CURRENT snapshot found in configured store_root",
        })
    if index_section["lagging_completed_runs"]:
        count = len(index_section["lagging_completed_runs"])
        alerts.append({
            "level": "WARN",
            "code": "index_lagging",
            "message": f"{count} completed run(s) are not yet indexed in snapshot watermarks",
        })

    if any(a["level"] == "CRITICAL" for a in alerts):
        status = "CRITICAL"
    elif any(a["level"] == "WARN" for a in alerts):
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "generated_at": ref_now.isoformat(timespec="seconds"),
        "host": {
            **host_info,
            "latest_run": latest_run,
            "latest_run_usage_calls": latest_run_usage_calls,
            "latest_run_log": latest_log,
        },
        "usage": usage_section,
        "index": index_section,
        "alerts": alerts,
    }


def _format_text(report: dict[str, Any]) -> str:
    lines: list[str] = []
    status = report["status"]
    lines.append(f"[{status}] Coopanion Memory Palace Health Report ({report['generated_at']})")

    host = report["host"]
    latest_log = host["latest_run_log"]
    lines.append("")
    lines.append("== 1. Host & Hook Health ==")
    if host["app_present"]:
        lines.append(
            f"  version={host['version']} disk_effective={host['effective']} "
            f"loop_patched={host['loop_patched']} hook_present={host['hook_present']} "
            f"core_modules_present={host['core_modules_present']} "
            f"core_modules_shadows_loop={host['core_modules_shadows_loop']}"
        )
    else:
        lines.append("  app_present=False (host check skipped)")
    if host["latest_run"]:
        lines.append(
            f"  latest_run={host['latest_run']} usage_calls={host['latest_run_usage_calls']} "
            f"checks={latest_log['request_total']} fold_only={latest_log['fold_only']} "
            f"blocked={latest_log['blocked']} missing_recent={latest_log['missing_recent_rounds']} "
            f"hook={latest_log['hook_total']} (injected={latest_log['hook_injected']}, "
            f"pruneOnly={latest_log['hook_prune_only']}) "
            f"startup_sync={latest_log['startup_sync']} startup_result={latest_log['startup_result']} "
            f"session_guard={latest_log['session_guard']} handoff={latest_log['handoff']}"
        )
        if view := latest_log.get("last_input_estimate"):
            parts = " ".join(f"{k}={v}" for k, v in view["input_parts"].items())
            lines.append(f"  local estimate round={view['round']} total={view['estimated_input']} {parts} "
                         f"compact={view['compacted_tools']}/{view['tool_count']} saved~{view['tool_tokens_saved']}")
        if latest_log["warm_requests"] or latest_log["window_shifts"] or latest_log["lookup_pending"]:
            lines.append(
                f"  shifts={latest_log['window_shifts']} extended_requests={latest_log['warm_requests']} "
                f"estimated_extra={latest_log['carried_tokens']} "
                f"lookup_hints={latest_log['lookup_hints']}/{latest_log['lookup_pending']}"
            )
        if latest_log["feedback_decisions"]:
            lines.append("  follow-up choices (not receipts) " + " ".join(
                f"{k}={v}" for k, v in sorted(latest_log["feedback_decisions"].items())
            ))
        if latest_log.get("recall_reasons"):
            reasons = sorted(latest_log["recall_reasons"].items())
            lines.append("  recall " + " ".join(f"{key}={count}" for key, count in reasons))
    else:
        lines.append("  latest_run=None")

    usage = report["usage"]
    flt = usage["filter"]
    lines.append("")
    lines.append(
        f"== 2. Token & Cache Usage (since={flt['since'] or 'ALL'} until={flt['until'] or 'ALL'} "
        f"model={flt['model'] or 'ALL'} discount={flt['cache_discount']}) =="
    )
    if not usage["source_present"]:
        lines.append("  source_present=False")
    else:
        lines.append(
            f"  calls={usage['calls']} zero_token_calls={usage['zero_token_calls']} "
            f"input_unknown={usage['unknown_input_calls']} cache_unknown={usage['cache_unknown_calls']} "
            f"total_prompt={usage['total_prompt']} avg_prompt={usage['avg_prompt']} "
            f"total_cached={usage['total_cached']} total_uncached={usage['total_uncached']}"
        )
        lines.append(
            f"  cache_hit_rate_pct={usage['cache_hit_rate_pct']}% "
            f"total_eq_10pct={usage['total_eq_10pct']} avg_eq_10pct={usage['avg_eq_10pct']} "
            f"cold_calls={usage['cold_calls']} ({usage['cold_share_pct']}%)"
        )
        lines.append(
            f"  peak_prompt={usage['peak_prompt']} "
            f"peak_over_{flt['peak_threshold']}={usage['peak_over_threshold_count']} "
            f"total_output={usage['total_output']}"
        )
        for model_name, stats in usage["by_model"].items():
            lines.append(
                f"  - model={model_name}: calls={stats['calls']} avg_prompt={stats['avg_prompt']} "
                f"hit={stats['cache_hit_rate_pct']}% avg_eq={stats['avg_eq_10pct']} "
                f"cold={stats['cold_calls']} peak={stats['peak_prompt']} output={stats['total_output']}"
            )

    idx = report["index"]
    lines.append("")
    lines.append("== 3. Index Freshness ==")
    gen_short = idx["generation"][:12] if idx["generation"] else "None"
    lines.append(
        f"  snapshot_present={idx['snapshot_present']} generation={gen_short} "
        f"chunks={idx['chunk_count']} messages={idx['message_count']} "
        f"indexed_runs={idx['indexed_run_count']} current_mtime={idx['current_mtime_iso'] or 'None'}"
    )
    lines.append(
        f"  latest_indexed_run={idx['latest_indexed_run'] or 'None'} "
        f"latest_disk_run={idx['latest_disk_run'] or 'None'} "
        f"lagging_completed_runs={len(idx['lagging_completed_runs'])}"
    )

    if report["alerts"]:
        lines.append("")
        lines.append("== Alerts ==")
        for alert in report["alerts"]:
            lines.append(f"  [{alert['level']}] {alert['code']}: {alert['message']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path, default=Path.home() / "Coopanion")
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--usage", type=Path, default=None)
    parser.add_argument("--runs-root", type=Path, default=None)
    parser.add_argument("--store-root", type=Path, default=None)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    parser.add_argument("--since", type=str, default=None)
    parser.add_argument("--until", type=str, default=None)
    parser.add_argument("--model", type=str, default=None)
    parser.add_argument("--cache-discount", type=float, default=DEFAULT_CACHE_DISCOUNT)
    parser.add_argument("--peak-threshold", type=int, default=DEFAULT_PEAK_THRESHOLD)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    try:
        report = build_health_report(
            app=args.app,
            config=args.config,
            usage=args.usage,
            runs_root=args.runs_root,
            store_root=args.store_root,
            days=args.days,
            since=args.since,
            until=args.until,
            model=args.model,
            cache_discount=args.cache_discount,
            peak_threshold=args.peak_threshold,
        )
    except ValueError as exc:
        print(f"invalid arguments: {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(_format_text(report))
    return 1 if report["status"] == "CRITICAL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
