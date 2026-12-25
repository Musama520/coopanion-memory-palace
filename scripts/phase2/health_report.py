"""Read-only health diagnostic for Coopanion host, Hook, usage cache, and Phase 2 index."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from phase2.runtime.snapshot import CURRENT, current_snapshot  # noqa: E402
from scripts.phase2.coopanion import inspect_host  # noqa: E402

RUN_ID_RE = re.compile(r"^r-(\d{8})-(\d{6})-[A-Za-z0-9]+$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DEFAULT_DAYS = 7
DEFAULT_CACHE_DISCOUNT = 0.1
DEFAULT_PEAK_THRESHOLD = 150_000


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
            if isinstance(val, (int, float)):
                return float(val)
            if isinstance(val, str):
                text = val.strip()
                if not text:
                    continue
                try:
                    return float(text)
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


def _read_config_paths(config_path: Path | None) -> dict[str, Path | None]:
    # 仅读取目录路径字段，绝不读取或透出 private_peer 等敏感配置。
    out: dict[str, Path | None] = {"runs_root": None, "store_root": None, "usage_path": None}
    if config_path is None or not config_path.is_file():
        return out
    try:
        data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return out
    if not isinstance(data, dict):
        return out
    for key in ("runs_root", "store_root", "usage_path"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = Path(val)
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
        "log_present": False,
        "hook_total": 0,
        "hook_injected": 0,
        "hook_prune_only": 0,
        "startup_sync": 0,
        "startup_result": 0,
        "session_guard": 0,
        "handoff": 0,
        "malformed_lines": 0,
    }
    if runs_root is None or not latest_run:
        return stats
    log_path = runs_root / latest_run / "log.jsonl"
    if not log_path.is_file():
        return stats
    stats["log_present"] = True
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                text = line.strip()
                if not text:
                    continue
                try:
                    entry = json.loads(text)
                except json.JSONDecodeError:
                    stats["malformed_lines"] += 1
                    continue
                if not isinstance(entry, dict):
                    continue
                event = _first_str((entry,), ("event", "meta.event", "data.event")) or ""
                if event == "memory_palace_hook":
                    stats["hook_total"] += 1
                    injected_chars = _first_number(
                        (entry,), ("data.injectedChars", "injectedChars", "data.injected_chars", "injected_chars")
                    )
                    prune_only = _dig(entry, "data.pruneOnly")
                    if prune_only is None:
                        prune_only = entry.get("pruneOnly")
                    if (injected_chars or 0) > 0:
                        stats["hook_injected"] += 1
                    elif bool(prune_only) or (injected_chars or 0) == 0:
                        stats["hook_prune_only"] += 1
                elif event == "memory_palace_startup_sync":
                    stats["startup_sync"] += 1
                elif event == "memory_palace_startup_result":
                    stats["startup_result"] += 1
                elif event == "memory_palace_session_guard":
                    stats["session_guard"] += 1
                elif event in ("handoff", "context_handoff", "session_handoff"):
                    stats["handoff"] += 1
    except OSError:
        stats["log_present"] = False
    return stats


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

    if prompt is None and (cached is not None or cache_miss is not None):
        prompt = (cached or 0.0) + (cache_miss or 0.0)
    if cached is None and prompt is not None and cache_miss is not None:
        cached = max(0.0, prompt - cache_miss)

    prompt_val = max(0.0, prompt or 0.0)
    cached_val = max(0.0, cached or 0.0)
    if cached_val > prompt_val and prompt_val > 0:
        cached_val = prompt_val
    uncached_val = max(0.0, prompt_val - cached_val)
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
        "run": run_id,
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
            "calls": 0,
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
    total_cached = sum(item["cached"] for item in items)
    total_uncached = sum(item["uncached"] for item in items)
    total_output = sum(item["output"] for item in items)
    total_eq = sum(item["uncached"] + cache_discount * item["cached"] for item in items)
    cold_calls = sum(1 for item in items if (item["cached"] / item["prompt"]) < 0.5)
    peak_prompt = max(item["prompt"] for item in items)
    peak_over = sum(1 for item in items if item["prompt"] > peak_threshold)
    return {
        "calls": calls,
        "total_prompt": int(round(total_prompt)),
        "avg_prompt": round(total_prompt / calls, 1),
        "total_cached": int(round(total_cached)),
        "total_uncached": int(round(total_uncached)),
        "cache_hit_rate_pct": round(100.0 * total_cached / total_prompt, 2) if total_prompt > 0 else 0.0,
        "total_eq_10pct": round(total_eq, 1),
        "avg_eq_10pct": round(total_eq / calls, 1),
        "cold_calls": cold_calls,
        "cold_share_pct": round(100.0 * cold_calls / calls, 2),
        "peak_prompt": int(round(peak_prompt)),
        "peak_over_threshold_count": peak_over,
        "total_output": int(round(total_output)),
    }


def _count_latest_run_usage_calls(
    latest_run: str | None,
    usage_path: Path | None,
    usage_rows: list[dict[str, Any]],
    runs_root: Path | None,
) -> int:
    if not latest_run:
        return 0
    per_run_usage = (runs_root / latest_run / "usage.jsonl") if runs_root is not None else None
    if per_run_usage is not None and per_run_usage.is_file():
        same_file = False
        if usage_path is not None and usage_path.is_file():
            try:
                same_file = usage_path.resolve() == per_run_usage.resolve()
            except OSError:
                same_file = False
        if same_file:
            return sum(1 for r in usage_rows if r["prompt"] > 0 and (r["run"] in (None, latest_run)))
        _, run_rows, _ = _read_usage_rows(per_run_usage)
        return sum(1 for r in run_rows if r["prompt"] > 0 and (r["run"] in (None, latest_run)))
    return sum(1 for r in usage_rows if r["prompt"] > 0 and r["run"] == latest_run)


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


def _inspect_index_freshness(store_root: Path | None, disk_runs: list[str]) -> dict[str, Any]:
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
        snapshot = current_snapshot(store_root)
    except (ValueError, OSError, json.JSONDecodeError):
        result["error"] = "invalid_snapshot"
        return result
    if snapshot is None:
        return result
    result["snapshot_present"] = True
    result["generation"] = snapshot.generation
    result["chunk_count"] = int(snapshot.state.get("chunk_count", 0))
    result["message_count"] = int(snapshot.state.get("message_count", 0))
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

    disk_runs = _discover_disk_runs(effective_runs_root)
    latest_run = disk_runs[-1] if disk_runs else None
    latest_log = _scan_latest_run_log(effective_runs_root, latest_run)

    # 2. Token 与 Prompt Cache 统计
    usage_path = _resolve_usage_path(effective_usage_hint, effective_runs_root, latest_run)
    usage_present, all_usage_rows, usage_malformed = _read_usage_rows(usage_path)
    latest_run_usage_calls = _count_latest_run_usage_calls(
        latest_run, usage_path, all_usage_rows, effective_runs_root
    )

    if latest_run and latest_run_usage_calls > 0 and latest_log["hook_total"] == 0:
        alerts.append({
            "level": "CRITICAL",
            "code": "silent_hook_failure",
            "message": f"Latest run {latest_run} has {latest_run_usage_calls} usage calls but 0 memory_palace_hook events",
        })

    model_filter = model.strip().lower() if isinstance(model, str) and model.strip() else None
    filtered_nonzero: list[dict[str, Any]] = []
    zero_token_calls = 0
    for row in all_usage_rows:
        if since_date or until_date:
            ts_dt = row["ts"]
            if ts_dt is None:
                continue
            row_day = ts_dt.date()
            if since_date and row_day < since_date:
                continue
            if until_date and row_day > until_date:
                continue
        if model_filter and row["model"].lower() != model_filter:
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
        "zero_token_calls": zero_token_calls,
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
    index_section = _inspect_index_freshness(effective_store_root, disk_runs)
    if index_section["error"]:
        alerts.append({
            "level": "WARN",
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
            f"  version={host['version']} effective={host['effective']} "
            f"loop_patched={host['loop_patched']} hook_present={host['hook_present']} "
            f"core_modules_present={host['core_modules_present']} "
            f"core_modules_shadows_loop={host['core_modules_shadows_loop']}"
        )
    else:
        lines.append("  app_present=False (host check skipped)")
    if host["latest_run"]:
        lines.append(
            f"  latest_run={host['latest_run']} usage_calls={host['latest_run_usage_calls']} "
            f"hook={latest_log['hook_total']} (injected={latest_log['hook_injected']}, "
            f"pruneOnly={latest_log['hook_prune_only']}) "
            f"startup_sync={latest_log['startup_sync']} startup_result={latest_log['startup_result']} "
            f"session_guard={latest_log['session_guard']} handoff={latest_log['handoff']}"
        )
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
