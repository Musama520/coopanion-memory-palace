"""Synthetic unit and CLI tests for scripts/phase2/health_report.py."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from scripts.phase2.health_report import build_health_report

REPO = Path(__file__).resolve().parents[2]
PATCH = REPO / "patches/coopanion-context-hook.patch"
COOPANION_CLI = REPO / "scripts/phase2/coopanion.py"
HEALTH_CLI = REPO / "scripts/phase2/health_report.py"
INDEX_CLI = REPO / "scripts/phase2/incremental_index.py"

RUN_1 = "r-20260501-090000-aa01"
RUN_2 = "r-20260502-090000-bb02"
RUN_3 = "r-20260503-090000-cc03"


def _make_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf8")


def _build_synthetic_host(base: Path, *, apply_patch: bool = True, core_modules_shadows: bool = False) -> Path:
    app = base / "app"
    backup = base / "backup"
    core = app / "resources/app/build/cortico/src/core"
    core.mkdir(parents=True, exist_ok=True)
    (app / "resources/app/package.json").write_text(
        json.dumps({"name": "coopanion", "version": "0.2.30"}), encoding="utf8"
    )
    context = core.parent / "protocol/open-responses/context.ts"
    context.parent.mkdir(parents=True, exist_ok=True)
    context.write_text(
        "export function message() {}\nexport function withText() {}\nexport function itemText() {}\n",
        encoding="utf8",
    )
    (core / "markers.ts").write_text(
        "export const EVENT_FRAME_HEADER_RE = /a/;\nexport const eventFrameHeader = () => '';\n",
        encoding="utf8",
    )
    source = PATCH.read_text(encoding="utf8").split("diff --git ")[1]
    clean = "// upstream shift\n" + "\n".join(
        line[1:] for line in source.splitlines()[4:] if line.startswith((" ", "-"))
    ) + "\n"
    (core / "loop.ts").write_text(clean, encoding="utf8")
    if apply_patch:
        proc = subprocess.run(
            [sys.executable, "-B", str(COOPANION_CLI), "--app", str(app), "--backup-dir", str(backup), "--apply"],
            capture_output=True, text=True, encoding="utf8", timeout=20,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr + proc.stdout)
    if core_modules_shadows:
        cm = app / "resources/app/build/core-modules.json"
        cm.write_text(
            json.dumps({"packages": {}, "sources": {"build/cortico/src/core/loop.ts": "shadow"}}),
            encoding="utf8",
        )
    return app


def _build_snapshot(
    runs_root: Path,
    corpus: Path,
    store_root: Path,
    *,
    exclude_run: str | None = None,
    folder_date_from: str | None = None,
    folder_date_to: str | None = None,
) -> None:
    cmd = [
        sys.executable, "-B", str(INDEX_CLI),
        "--runs-root", str(runs_root),
        "--corpus", str(corpus),
        "--store-root", str(store_root),
    ]
    if folder_date_from:
        cmd.extend(["--folder-date-from", folder_date_from])
    if folder_date_to:
        cmd.extend(["--folder-date-to", folder_date_to])
    if exclude_run:
        cmd.extend(["--exclude-run", exclude_run])
    env = dict(os.environ, PYTHONPATH=f"src{os.pathsep}.")
    proc = subprocess.run(cmd, cwd=REPO, env=env, capture_output=True, text=True, encoding="utf8", timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr + proc.stdout)


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONPATH=f"src{os.pathsep}.")
    return subprocess.run(
        [sys.executable, "-B", str(HEALTH_CLI), *args],
        cwd=REPO, env=env, capture_output=True, text=True, encoding="utf8", timeout=30,
    )


class HealthReportTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="mp-health-"))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.runs = self.base / "runs"
        self.corpus = self.base / "corpus"
        self.store = self.base / "index"
        self.runs.mkdir()

    def test_healthy_state_exits_zero_with_ok_banner(self):
        app = _build_synthetic_host(self.base, apply_patch=True, core_modules_shadows=False)
        (self.runs / RUN_1).mkdir()
        (self.runs / RUN_2).mkdir()
        _make_jsonl(self.runs / RUN_2 / "log.jsonl", [
            {"event": "memory_palace_startup_sync", "data": {"code": "spawned"}},
            {"event": "memory_palace_startup_result", "data": {"code": "up_to_date"}},
            {"event": "memory_palace_hook", "data": {"injectedChars": 120, "prunedRecords": 6}},
            {"event": "memory_palace_hook", "data": {"injectedChars": 0, "pruneOnly": True, "prunedRecords": 6}},
            {"event": "memory_palace_session_guard", "data": {"nativeRecords": 510}},
            {"event": "handoff", "data": {}},
        ])
        usage_path = self.base / "usage.jsonl"
        _make_jsonl(usage_path, [
            {
                "ts": "2026-05-02T10:00:00Z", "run": RUN_2, "model": "model-a",
                "promptTokens": 10000, "cacheHitTokens": 8000, "cacheMissTokens": 2000, "completionTokens": 300,
            },
        ])
        _build_snapshot(self.runs, self.corpus, self.store, exclude_run=RUN_2)

        proc = _run_cli([
            "--app", str(app), "--runs-root", str(self.runs), "--store-root", str(self.store),
            "--usage", str(usage_path), "--days", "0",
        ])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("[OK]", proc.stdout)
        self.assertIn("effective=True", proc.stdout)
        self.assertIn("hook=2 (injected=1, pruneOnly=1)", proc.stdout)
        self.assertIn("startup_sync=1 startup_result=1 session_guard=1 handoff=1", proc.stdout)

    def test_shadowed_core_modules_returns_critical_exit_one(self):
        app = _build_synthetic_host(self.base, apply_patch=True, core_modules_shadows=True)
        proc = _run_cli(["--app", str(app), "--json"])
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], "CRITICAL")
        codes = {a["code"] for a in data["alerts"]}
        self.assertIn("core_modules_shadows_loop", codes)
        self.assertIn("hook_not_effective", codes)

    def test_silent_hook_failure_in_latest_run_exits_one(self):
        app = _build_synthetic_host(self.base, apply_patch=True, core_modules_shadows=False)
        (self.runs / RUN_1).mkdir()
        _make_jsonl(self.runs / RUN_1 / "log.jsonl", [
            {"event": "other_event", "data": {}},
        ])
        # Central usage.jsonl with run field.
        usage_path = self.base / "usage.jsonl"
        _make_jsonl(usage_path, [
            {"ts": "2026-05-01T10:00:00Z", "run": RUN_1, "model": "model-a", "promptTokens": 5000, "cacheHitTokens": 0},
        ])
        proc = _run_cli([
            "--app", str(app), "--runs-root", str(self.runs), "--usage", str(usage_path), "--days", "0", "--json",
        ])
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        data = json.loads(proc.stdout)
        self.assertIn("silent_hook_failure", {a["code"] for a in data["alerts"]})
        self.assertEqual(data["host"]["latest_run_usage_calls"], 1)
        self.assertEqual(data["host"]["latest_run_log"]["hook_total"], 0)

        # Per-run usage.jsonl without run field also triggers silent failure detection.
        _make_jsonl(self.runs / RUN_1 / "usage.jsonl", [
            {"ts": "2026-05-01T10:05:00Z", "model": "model-a", "inputTokens": 4000, "cachedTokens": 1000},
            {"ts": "2026-05-01T10:06:00Z", "model": "model-a", "inputTokens": 0, "cachedTokens": 0},
        ])
        report = build_health_report(app=app, runs_root=self.runs, days=0)
        self.assertEqual(report["status"], "CRITICAL")
        self.assertEqual(report["host"]["latest_run_usage_calls"], 1)

    def test_token_eq10_cold_peak_date_and_model_filtering(self):
        usage_path = self.base / "usage.jsonl"
        _make_jsonl(usage_path, [
            # Out of date range (too early)
            {"ts": "2026-04-30T23:59:59Z", "model": "model-a", "promptTokens": 99999, "cacheHitTokens": 0},
            # Zero-token retry (must be excluded from calls/averages and counted separately)
            {"ts": "2026-05-01T08:00:00Z", "model": "model-a", "promptTokens": 0, "cacheHitTokens": 0},
            # Coopanion v2 top-level fields (warm: 80% hit)
            {
                "ts": "2026-05-01T10:00:00Z", "model": "model-a",
                "promptTokens": 100000, "cacheHitTokens": 80000, "cacheMissTokens": 20000, "completionTokens": 500,
            },
            # Coopanion v2 attempt.meters fields (cold: 10% hit, over peak threshold 150000)
            {
                "ts": "2026-05-02T12:00:00Z", "model": "model-b",
                "attempt": {"meters": {"input": 200000, "cachedInput": 20000, "output": 800}},
            },
            # Fallback alias fields (warm: 50% hit -> NOT cold since hit_rate < 0.5)
            {
                "ts": "2026-05-03T15:00:00Z", "model": "model-a",
                "inputTokens": 50000, "cachedTokens": 25000, "outputTokens": 200,
            },
            # Out of date range (too late)
            {"ts": "2026-05-04T00:00:00Z", "model": "model-a", "promptTokens": 123456, "cacheHitTokens": 0},
        ])

        report = build_health_report(
            usage=usage_path,
            since="2026-05-01",
            until="2026-05-03",
            cache_discount=0.1,
            peak_threshold=150000,
            now=datetime(2026, 5, 10, tzinfo=timezone.utc),
        )
        u = report["usage"]
        self.assertEqual(u["calls"], 3)
        self.assertEqual(u["zero_token_calls"], 1)
        self.assertEqual(u["total_prompt"], 350000)
        self.assertEqual(u["avg_prompt"], round(350000 / 3, 1))
        self.assertEqual(u["total_cached"], 125000)
        self.assertEqual(u["total_uncached"], 225000)
        self.assertEqual(u["cache_hit_rate_pct"], round(100 * 125000 / 350000, 2))
        # Eq_10pct = 225000 + 0.1 * 125000 = 237500.0
        self.assertEqual(u["total_eq_10pct"], 237500.0)
        self.assertEqual(u["avg_eq_10pct"], round(237500.0 / 3, 1))
        self.assertEqual(u["cold_calls"], 1)
        self.assertEqual(u["cold_share_pct"], round(100 / 3, 2))
        self.assertEqual(u["peak_prompt"], 200000)
        self.assertEqual(u["peak_over_threshold_count"], 1)
        self.assertEqual(u["total_output"], 1500)
        self.assertEqual(set(u["by_model"].keys()), {"model-a", "model-b"})
        self.assertEqual(u["by_model"]["model-a"]["calls"], 2)
        self.assertEqual(u["by_model"]["model-b"]["calls"], 1)

        # Model filter narrows to model-a only.
        filtered = build_health_report(
            usage=usage_path, since="2026-05-01", until="2026-05-03", model="MODEL-A"
        )
        self.assertEqual(filtered["usage"]["calls"], 2)
        self.assertEqual(filtered["usage"]["zero_token_calls"], 1)
        self.assertEqual(filtered["usage"]["cold_calls"], 0)
        self.assertEqual(filtered["usage"]["total_prompt"], 150000)

        # --days filtering uses the reference date window.
        days_report = build_health_report(
            usage=usage_path, days=2, now=datetime(2026, 5, 4, 12, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(days_report["usage"]["calls"], 2)  # 2026-05-03 and 2026-05-04

    def test_snapshot_freshness_and_lagging_completed_runs(self):
        for rid in (RUN_1, RUN_2):
            (self.runs / rid).mkdir()
        _make_jsonl(self.runs / RUN_1 / "events.jsonl", [
            {"ts": "2026-05-01T09:01:00Z", "type": "qq.message", "source": "qqbot",
             "text": "synthetic message one", "origin": "external", "senderKey": "private:fixture"},
        ])
        _build_snapshot(self.runs, self.corpus, self.store, exclude_run=RUN_2)

        # Add RUN_3 after the snapshot so RUN_2 is now a completed run missing from watermarks,
        # while RUN_3 is latest_disk_run and must NOT be counted as lagging.
        (self.runs / RUN_3).mkdir()
        report = build_health_report(runs_root=self.runs, store_root=self.store, days=0)
        idx = report["index"]
        self.assertTrue(idx["snapshot_present"])
        self.assertIsNotNone(idx["generation"])
        self.assertEqual(idx["message_count"], 1)
        self.assertGreaterEqual(idx["chunk_count"], 1)
        self.assertEqual(idx["indexed_run_count"], 1)
        self.assertEqual(idx["latest_indexed_run"], RUN_1)
        self.assertEqual(idx["latest_disk_run"], RUN_3)
        self.assertEqual(idx["lagging_completed_runs"], [RUN_2])
        self.assertIsNotNone(idx["current_mtime_iso"])
        self.assertEqual(report["status"], "WARN")
        self.assertEqual(report["alerts"][0]["code"], "index_lagging")

    def test_lagging_completed_runs_respects_snapshot_folder_date_range(self):
        run_old = "r-20260420-090000-0001"
        run_future = "r-20260510-090000-0004"
        for rid in (run_old, RUN_1, RUN_2):
            (self.runs / rid).mkdir()
        _make_jsonl(self.runs / RUN_1 / "events.jsonl", [
            {"ts": "2026-05-01T09:01:00Z", "type": "qq.message", "source": "qqbot",
             "text": "synthetic message in range", "origin": "external", "senderKey": "private:fixture"},
        ])
        _build_snapshot(
            self.runs, self.corpus, self.store,
            folder_date_from="2026-05-01",
            folder_date_to="2026-05-05",
            exclude_run=RUN_2,
        )
        # Add RUN_3 (in range) and run_future (> folder_date_to) after snapshot so RUN_2 and RUN_3
        # are unindexed in-range completed runs while run_old (< folder_date_from) is ignored.
        (self.runs / RUN_3).mkdir()
        (self.runs / run_future).mkdir()
        report = build_health_report(runs_root=self.runs, store_root=self.store, days=0)
        idx = report["index"]
        self.assertEqual(idx["folder_date_from"], "2026-05-01")
        self.assertEqual(idx["folder_date_to"], "2026-05-05")
        self.assertEqual(idx["latest_disk_run"], run_future)
        self.assertNotIn(run_old, idx["lagging_completed_runs"])
        self.assertEqual(idx["lagging_completed_runs"], [RUN_2, RUN_3])

        # Also verify a run strictly after folder_date_to (when not latest_disk_run) is excluded.
        run_latest = "r-20260512-090000-0005"
        (self.runs / run_latest).mkdir()
        report_after = build_health_report(runs_root=self.runs, store_root=self.store, days=0)
        self.assertNotIn(run_future, report_after["index"]["lagging_completed_runs"])
        self.assertEqual(report_after["index"]["lagging_completed_runs"], [RUN_2, RUN_3])

    def test_json_output_validity_and_privacy_excludes_private_peer_and_raw_chat(self):
        sentinel_peer = "private:SENTINEL_PEER_987654"
        sentinel_chat = "SENTINEL_RAW_CHAT_CONTENT_DO_NOT_LEAK"
        app = _build_synthetic_host(self.base, apply_patch=True, core_modules_shadows=False)
        (self.runs / RUN_1).mkdir()
        _make_jsonl(self.runs / RUN_1 / "log.jsonl", [
            {"event": "memory_palace_hook", "message": sentinel_chat,
             "data": {"injectedChars": 50, "text": sentinel_chat}},
        ])
        cfg = self.base / "hook-settings.json"
        cfg.write_text(json.dumps({
            "enabled": True,
            "private_peer": sentinel_peer,
            "runs_root": str(self.runs),
            "store_root": str(self.store),
        }), encoding="utf8")

        json_proc = _run_cli(["--app", str(app), "--config", str(cfg), "--json"])
        self.assertEqual(json_proc.returncode, 0, json_proc.stderr + json_proc.stdout)
        parsed = json.loads(json_proc.stdout)
        self.assertIn("host", parsed)
        self.assertIn("usage", parsed)
        self.assertIn("index", parsed)
        self.assertNotIn("private_peer", json_proc.stdout)
        self.assertNotIn(sentinel_peer, json_proc.stdout)
        self.assertNotIn(sentinel_chat, json_proc.stdout)

        text_proc = _run_cli(["--app", str(app), "--config", str(cfg)])
        self.assertEqual(text_proc.returncode, 0, text_proc.stderr + text_proc.stdout)
        self.assertNotIn("private_peer", text_proc.stdout)
        self.assertNotIn(sentinel_peer, text_proc.stdout)
        self.assertNotIn(sentinel_chat, text_proc.stdout)

    def test_invalid_cli_args_exit_code_two(self):
        for bad_args in (
            ["--days", "-1"],
            ["--since", "2026-02-30"],
            ["--since", "2026-05-10", "--until", "2026-05-01"],
            ["--cache-discount", "1.5"],
            ["--peak-threshold", "-5"],
        ):
            proc = _run_cli(bad_args)
            self.assertEqual(proc.returncode, 2, f"{bad_args}: {proc.stdout} {proc.stderr}")


if __name__ == "__main__":
    unittest.main()
