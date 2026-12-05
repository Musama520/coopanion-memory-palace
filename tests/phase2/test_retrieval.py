import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from memory_palace_p1.retrieval import MemoryRetriever
from memory_palace_p1.retrieval.tokenizer import analyze_query
from memory_palace_p1.store.core_store import CoreMemoryStore
from phase2.eval.scorer import score_eval


REPO = Path(__file__).resolve().parents[2]
META = "phase2_index_meta.json"
RESULT_KEYS = {
    "query_id", "query", "top1", "top2", "top3", "relevance_score", "accepted", "latency_ms",
    "injection_chars", "source_refs", "gate_reason", "injected_context", "llm_api_calls", "embedding_api_calls",
}
OFFLINE_CLI = """
from contextlib import ExitStack
from importlib import import_module
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path.cwd() / 'src'))
with ExitStack() as stack:
    for target in ('urllib.request.urlopen', 'http.client.HTTPConnection.request',
                   'socket.create_connection', 'socket.socket.connect', 'socket.getaddrinfo'):
        stack.enter_context(patch(target, side_effect=AssertionError('unexpected network call')))
    module_name, pending_dir, *args = sys.argv[1:]
    module = import_module('scripts.phase2.' + module_name)
    if module_name == 'build_index':
        module.PENDING_ROOT = Path(pending_dir)
    raise SystemExit(module.main(args))
"""


def write_rows(path, rows):
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def read_rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def chunk(number, text, runs=("r-synthetic-a",), date="2026-11-21"):
    refs = [{"msg_uid": f"msg-{number}-{position}", "run_id": run, "source_file": f"{run}/events.jsonl",
             "source_line": number + position, "call_id": None} for position, run in enumerate(runs)]
    return {"chunk_id": f"source-chunk-{number}", "session_id": f"session-{number}", "run_ids": list(runs),
            "local_dates": [date], "channels": ["console"], "start_ts_utc": f"{date}T01:00:00Z",
            "end_ts_utc": f"{date}T01:02:00Z", "turn_count": 1,
            "msg_uids": [ref["msg_uid"] for ref in refs], "source_refs": refs,
            "text": f"[{date} 09:00] 用户: {text}"}


class SyntheticFiles(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=REPO)
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)


class RetrievalTests(SyntheticFiles):
    def setUp(self):
        super().setUp()
        self.corpus = self.work / "corpus"
        self.index = self.work / "index"
        self.questions = self.work / "questions.jsonl"
        self.gold = self.work / "gold.private.jsonl"
        (self.corpus / "chunks").mkdir(parents=True)
        self.chunks_file = self.corpus / "chunks" / "chunks.jsonl"
        self.chunks = [
            chunk(1, "aurorasync timeout is 73 seconds and retries use backoff"),
            chunk(2, "cedar rollout pilot was disabled pending review"),
            chunk(3, "cedar rollout approved staged deployment after review", date="2026-11-22"),
            chunk(4, "琥珀渲染输出为300dpi，校色已经完成"),
            chunk(5, "sundial handoff moved delivery from Monday to Friday", ("r-synthetic-a", "r-synthetic-b")),
            chunk(6, "longrecord payload " + "filler text " * 400),
            chunk(7, "wren calibration configured the pressure sensor"),
            chunk(8, "larch archive backup uses encrypted storage"),
        ]
        write_rows(self.chunks_file, self.chunks)

    def cli(self, script, *args, offline=False, code=0):
        env = {key: value for key, value in os.environ.items() if key.upper() != "PYTHONPATH"}
        if offline:
            command = [sys.executable, "-B", "-c", OFFLINE_CLI, script, str(self.work / "pending")]
        else:
            command = [sys.executable, "-B", str(REPO / "scripts" / "phase2" / f"{script}.py")]
        result = subprocess.run([*command, *map(str, args)], cwd=REPO, env=env, check=False,
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def build(self, *args, **kwargs):
        return self.cli("build_index", "--corpus", self.corpus, "--store-root", self.index, *args, **kwargs)

    def run_questions(self, name="results.jsonl", *args, **kwargs):
        out = self.work / name
        self.cli("run_eval", "--questions", self.questions, "--store-root", self.index,
                 "--out", out, *args, **kwargs)
        return out

    def test_conversational_clauses_recall_multiturn_chunks(self):
        cases = [
            ("我们之前聊过明孝陵石象路，后来那条缓坡步行替代路径最后是怎么走的？",
             "source-chunk-9", "沿缓坡步道绕行"),
            ("相关情况，我们后来到珠海第一个早上早饭吃的是什么？",
             "source-chunk-10", "虾饺"),
        ]
        write_rows(self.chunks_file, [
            *self.chunks,
            {**chunk(9, "明孝陵石象路临时封闭。\n[2026-11-21 09:01] 助手: 沿缓坡步道绕行。"),
             "turn_count": 2},
            {**chunk(10, "珠海早上有雨。\n[2026-11-21 09:01] 助手: 早饭点了虾饺。"),
             "turn_count": 2},
        ])
        write_rows(self.questions, [{"query_id": str(i), "query": query}
                                    for i, (query, _, _) in enumerate(cases)])
        self.build()
        for row, (query, chunk_id, evidence) in zip(read_rows(self.run_questions()), cases, strict=True):
            with self.subTest(query=query):
                self.assertTrue(row["accepted"], row["gate_reason"])
                hits = [row[rank] for rank in ("top1", "top2", "top3") if row[rank]]
                self.assertIn(chunk_id, [hit["chunk_id"] for hit in hits])
                self.assertIn(evidence, row["injected_context"])

    def test_conversational_reference_verbs_leave_topic_as_subject(self):
        pet = chunk(9, "风铃是一款完全本地跑的开源 Windows AI 桌宠。")
        fare = chunk(10, "海湾周末游机票价格是1800元。")
        write_rows(self.chunks_file, [pet, fare])
        self.build()
        memories = CoreMemoryStore(self.index).list_all()
        retriever = MemoryRetriever()

        for prefix in ("之前提到的", "上次聊到的", "之前讨论过的"):
            query = f"{prefix}那个完全本地跑的开源 Windows AI 桌宠叫什么？"
            with self.subTest(query=query):
                result = retriever.retrieve(query, memories)
                self.assertFalse(result.no_match, result.gate_reason)
                self.assertEqual(result.hits[0].content, pet["text"])
                analysis = analyze_query(query)
                self.assertEqual(tuple(analysis.facets[i].raw for i in analysis.entity_facet_indices),
                                 ("完全本地跑",))

        for separator in ("", "的"):
            query = f"之前聊到的冰岛极光旅行{separator}机票价格是多少？"
            with self.subTest(query=query):
                result = retriever.retrieve(query, memories)
                self.assertTrue(result.no_match, result.hits)
                self.assertEqual(result.gate_reason, "missing_subject_entity")
                analysis = analyze_query(query)
                self.assertEqual(tuple(analysis.facets[i].raw for i in analysis.entity_facet_indices),
                                 ("冰岛极光旅行",))

    def test_quantity_clauses_with_aggregate_prefixes(self):
        cases = [
            ("环湾自驾一共多少公里、要开几个小时？", "source-chunk-9", "一千四百公里"),
            ("海岸自驾一共多少公里、要开几个小时？", "source-chunk-10", "十九个小时"),
            ("石桥摆渡总共多少分钟？", "source-chunk-11", "四十五分钟"),
        ]
        write_rows(self.chunks_file, [
            *self.chunks,
            chunk(9, "环湾自驾全程一千四百公里，耗时十九个小时。"),
            chunk(10, "海岸自驾实际耗时十九个小时。"),
            chunk(11, "石桥摆渡用时四十五分钟。"),
        ])
        write_rows(self.questions, [{"query_id": str(i), "query": query}
                                    for i, (query, _, _) in enumerate(cases)])
        self.build()
        for row, (query, chunk_id, evidence) in zip(read_rows(self.run_questions()), cases, strict=True):
            with self.subTest(query=query):
                self.assertTrue(row["accepted"], row["gate_reason"])
                self.assertEqual(row["top1"]["chunk_id"], chunk_id)
                self.assertIn(evidence, row["injected_context"])

    def test_quantity_focus_keeps_actions_and_full_units(self):
        cases = {
            "海风画册要印多少本？": ("印", "本"),
            "海风画册的印刷预算是多少钱？": ("钱",),
            "周五夜跑一共有多少人参加？": ("人",),
            "一共多少公里、要开几个小时？": ("公里", "开", "小时"),
            "总共多少分钟？": ("分钟",),
        }
        for query, tokens in cases.items():
            with self.subTest(query=query):
                self.assertEqual(analyze_query(query).qty_focus_tokens, tokens)

    def test_attribute_equivalents_require_literal_and_subject_evidence(self):
        queries = [
            "冰岛极光旅行的机票价格和酒店名称是什么？",
            "日语 N1 考试报名费和考场城市是哪里？",
            "赤湾邮展的城市是哪里？",
            "沙丘风筝的颜色是什么？",
            "雪原微缩摄影的分辨率是什么？",
            "相关情况，颜色是什么？",
            "星帆专列的全程前排选座价格是什么？",
            "星帆专列的定制座椅外罩颜色是什么？",
            "星帆专列的发车时间是什么？",
        ]
        write_rows(self.chunks_file, [
            *self.chunks,
            chunk(9, "星帆专列停靠南京，纪念徽章1800元，车厢涂成蓝色。"),
        ])
        write_rows(self.questions, [{"query_id": str(i), "query": query}
                                    for i, query in enumerate(queries)])
        self.build()
        memories = CoreMemoryStore(self.index).list_all()
        retriever = MemoryRetriever()
        for row, query in zip(read_rows(self.run_questions()), queries, strict=True):
            with self.subTest(query=query):
                result = retriever.retrieve(query, memories)
                self.assertTrue(result.no_match, result.hits)
                self.assertEqual(result.hits, ())
                self.assertEqual((row["accepted"], row["injection_chars"]), (False, 0))
                if query == "赤湾邮展的城市是哪里？":
                    self.assertEqual(row["gate_reason"], "missing_subject_entity")

    def test_end_to_end_direct_clis_and_blocked_network(self):
        cases = [
            ("aurorasync timeout", "exact_param", {"expected_memory_ids": ["chunk-0001"]}),
            ("cedar rollout pilot", "decision_evolution", {"expected_chunk_ids": ["source-chunk-2"]}),
            ("cedar rollout approved", "decision_evolution", {"expected_evidence_all": ["approved", "staged"]}),
            ("琥珀渲染分辨率", "fuzzy_semantic", {"expected_evidence_any": ["300DPI"]}),
            ("sundial handoff Friday", "temporal_cross_run", {"expected_source_files": ["r-synthetic-b/events.jsonl:6"]}),
            ("longrecord payload", "exact_param", {"expected_msg_uids": ["msg-6-0"]}),
            ("wren calibration", "exact_param", {"expected_source_files": ["r-synthetic-a/events.jsonl:7"]}),
            ("larch archive backup", "exact_param", {"expected_evidence_all": ["encrypted storage"]}),
            ("quantum zeppelin kangaroo", "negative", {}),
            ("aurorasync crocodile", "negative", {}),
        ]
        write_rows(self.questions, [{"query_id": str(i), "query": query, "category": category}
                                    for i, (query, category, _) in enumerate(cases)])
        self.build("--backend", "phase1")
        self.assertFalse(self.gold.exists())
        predictions = self.run_questions()
        rows = read_rows(predictions)
        self.assertEqual(len(rows), len(cases))
        for row in rows:
            self.assertEqual(row.keys(), RESULT_KEYS)
            self.assertIsInstance(row["latency_ms"], float)
            self.assertIsInstance(row["relevance_score"], float)
            self.assertEqual(row["injection_chars"], len(row["injected_context"]))
            self.assertLessEqual(row["injection_chars"], 1500)
            self.assertEqual((row["llm_api_calls"], row["embedding_api_calls"]), (0, 0))
        self.assertEqual(rows[4]["source_refs"], self.chunks[4]["source_refs"])
        self.assertGreater(rows[5]["injection_chars"], 1400)
        self.assertTrue(rows[5]["injected_context"].endswith("..."))
        for row in rows[-2:]:
            self.assertEqual((row["accepted"], row["injection_chars"], row["injected_context"], row["source_refs"]),
                             (False, 0, "", []))
            self.assertIsNone(row["top1"])
        files = sorted((self.index / "memories").glob("*.md"))
        self.assertEqual([file.stem for file in files], [f"chunk-{i:04d}" for i in range(1, 9)])
        note = files[0].read_text(encoding="utf-8")
        for value in ("aurorasync timeout", "2026-11-21T01:02:00Z", "msg-1-0", "source-chunk-1", '"phase2"'):
            self.assertIn(value, note)
        self.assertIn("memory_count: 8", (self.index / "Index.md").read_text(encoding="utf-8"))
        meta = read_json(self.index / META)
        self.assertEqual((meta["chunk_count"], meta["chunk_turns"], meta["backend"]), (8, 3, "phase1"))
        for i, source in enumerate(self.chunks, 1):
            self.assertEqual(meta["memories"][f"chunk-{i:04d}"],
                             {key: value for key, value in source.items() if key != "text"})

        write_rows(self.gold, [{"query_id": str(i), "category": category,
                                "expected_accept": category != "negative", **criteria}
                               for i, (_, category, criteria) in enumerate(cases)])
        report = self.work / "score-report.json"
        self.cli("score_eval", "--pred", predictions, "--gold", self.gold, "--out", report)
        metrics = read_json(report)
        self.assertTrue(metrics["passed"], metrics["details"])
        self.assertEqual((metrics["positive_hit_at_3"], metrics["negative_refused"], metrics["false_positives"]),
                         (8, 2, 0))

        offline_index = self.work / "offline-index"
        self.cli("build_index", "--corpus", self.corpus, "--store-root", offline_index, offline=True)
        offline_predictions = self.work / "offline.jsonl"
        self.cli("run_eval", "--questions", self.questions, "--store-root", offline_index,
                 "--out", offline_predictions, offline=True)
        offline_report = self.work / "offline-score.json"
        self.cli("score_eval", "--pred", offline_predictions, "--gold", self.gold,
                 "--out", offline_report, offline=True)
        self.assertTrue(read_json(offline_report)["passed"])
        self.assertEqual((read_json(offline_report)["llm_api_calls"],
                          read_json(offline_report)["embedding_api_calls"]), (0, 0))

    def test_reset_archives_owned_artifacts_and_preserves_neighbors(self):
        (self.corpus / "chunks" / "manifest.json").write_text('{"chunk_turns": 5}', encoding="utf-8")
        self.build()
        neighbor = self.work / "outside.txt"
        neighbor.write_text("outside", encoding="utf-8")
        sibling = self.index / "keep.txt"
        sibling.write_text("inside", encoding="utf-8")
        unrelated = self.index / "memories" / "keep.md"
        unrelated.write_text("untouched", encoding="utf-8")
        self.build("--reset-phase2-only", offline=True, code=2)
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "untouched")
        unrelated.rename(sibling.with_name("keep.md"))
        self.assertFalse((self.work / "pending").exists())
        replacement = chunk(99, "replacement record")
        write_rows(self.chunks_file, [replacement, {**chunk(100, "invalid record"), "end_ts_utc": ""}])
        self.build("--reset-phase2-only", offline=True, code=2)
        self.assertEqual(read_json(self.index / META)["chunk_count"], 8)
        self.assertFalse((self.work / "pending").exists())
        write_rows(self.chunks_file, [replacement])
        self.build(code=2)
        self.build("--reset-phase2-only", offline=True)
        self.assertEqual([file.name for file in (self.index / "memories").iterdir()], ["chunk-0001.md"])
        self.assertEqual(neighbor.read_text(encoding="utf-8"), "outside")
        self.assertEqual(sibling.read_text(encoding="utf-8"), "inside")
        self.assertEqual(read_rows(self.chunks_file), [replacement])
        self.assertEqual(read_json(self.index / META)["chunk_turns"], 5)
        batch, = (self.work / "pending").iterdir()
        self.assertEqual(read_json(batch / META)["chunk_count"], 8)
        self.assertEqual({Path(row["original_path"]).name for row in read_json(batch / "manifest.json")},
                         {"memories", "Index.md", META})
        self.assertTrue((batch / "memories" / "chunk-0008.md").is_file())

    def test_unsafe_store_unknown_backend_and_blind_input(self):
        self.build("--backend", "unknown", code=2)
        self.assertFalse(self.index.exists())
        self.cli("build_index", "--corpus", self.corpus, "--store-root", REPO / "src",
                 "--reset-phase2-only", code=2)
        self.cli("build_index", "--corpus", self.corpus, "--store-root", self.corpus,
                 "--reset-phase2-only", code=2)
        self.index.mkdir()
        (self.index / "Index.md").write_text("unmarked", encoding="utf-8")
        self.build("--reset-phase2-only", offline=True, code=2)
        self.assertEqual((self.index / "Index.md").read_text(encoding="utf-8"), "unmarked")
        self.index = self.work / "fresh-index"
        self.build()
        write_rows(self.questions, [{"query_id": "x", "query": "aurorasync", "expected_accept": True}])
        self.assertFalse(self.run_questions(code=2).exists())

    def test_threshold_is_inclusive_and_excludes_weak_hits(self):
        write_rows(self.questions, [{"query_id": "x", "query": "cedar rollout"}])
        self.build()
        baseline, = read_rows(self.run_questions())
        threshold = baseline["relevance_score"]
        self.assertGreater(threshold, baseline["top2"]["score"])
        equal, = read_rows(self.run_questions("equal.jsonl", "--relevance-threshold", threshold, "--max-chars", 120))
        self.assertTrue(equal["accepted"])
        self.assertIsNone(equal["top2"])
        self.assertEqual(equal["source_refs"], baseline["top1"]["source_refs"])
        self.assertLessEqual(equal["injection_chars"], 120)
        above, = read_rows(self.run_questions("above.jsonl", "--relevance-threshold", threshold + 0.001))
        self.assertEqual((above["accepted"], above["injection_chars"], above["injected_context"]), (False, 0, ""))
        self.assertEqual(above["gate_reason"], "below_relevance_threshold")
        self.assertEqual(above["relevance_score"], threshold)
        limited, = read_rows(self.run_questions("limited.jsonl", "--top-k", 1))
        self.assertEqual((limited["top1"], limited["top2"], limited["top3"]), (baseline["top1"], None, None))

    def test_empty_index_has_metadata_index_and_refuses(self):
        write_rows(self.chunks_file, [])
        write_rows(self.questions, [{"query_id": "x", "query": "timeout"}])
        self.build()
        self.assertEqual(read_json(self.index / META)["memories"], {})
        self.assertIn("memory_count: 0", (self.index / "Index.md").read_text(encoding="utf-8"))
        row, = read_rows(self.run_questions())
        self.assertEqual((row["accepted"], row["injection_chars"], row["relevance_score"]), (False, 0, 0.0))


class ScoringTests(SyntheticFiles):
    hit = {"memory_id": "chunk-0007", "chunk_id": "chunk-source", "msg_uids": ["message-id"],
           "content": "alpha beta", "source_refs": [{"source_file": "run/events.jsonl", "source_line": 7}]}

    def prediction(self, i, **kwargs):
        return {"query_id": str(i), "accepted": True, "top1": self.hit, "top2": None, "top3": None,
                "latency_ms": 25.0, "injection_chars": 42, "llm_api_calls": 0, "embedding_api_calls": 0, **kwargs}

    def score_rows(self, preds, gold, **kwargs):
        pred = self.work / "pred.jsonl"
        key = self.work / "gold.private.jsonl"
        write_rows(pred, preds)
        write_rows(key, gold)
        report = self.work / f"report-{len(list(self.work.glob('report-*.json')))}.json"
        return score_eval(pred, key, report, **kwargs)

    def test_strict_evidence_and_hit_at_3(self):
        unrelated = {**self.hit, "memory_id": "wrong", "content": "beta"}
        tests = [
            ({"expected_memory_ids": ["wrong-id"], "expected_evidence_any": ["alpha"]}, {}, False),
            ({"expected_source_files": ["run\\events.jsonl:7"]}, {}, True),
            ({"expected_source_files": ["run/events.jsonl:8"]}, {}, False),
            ({"expected_msg_uids": ["message-id"], "expected_evidence_all": ["alpha", "missing"]}, {}, False),
            ({"expected_chunk_ids": ["chunk-source"]}, {"top1": None, "top3": self.hit}, True),
            ({"expected_memory_ids": ["chunk-0007"]}, {"accepted": False}, False),
            ({"expected_evidence_all": ["alpha", "beta"]}, {"top1": {**self.hit, "content": "alpha"},
                                                              "top2": unrelated}, False),
            ({"expected_evidence_any": ["ALPHA"], "expected_evidence_all": ["beta"]}, {}, True),
            ({}, {}, False),
        ]
        preds = [self.prediction(i, **overrides) for i, (_, overrides, _) in enumerate(tests)]
        gold = [{"query_id": str(i), "expected_accept": True, **criteria}
                for i, (criteria, _, _) in enumerate(tests)]
        report = self.score_rows(preds, gold)
        self.assertEqual([detail["hit_at_3"] for detail in report["details"]], [case[2] for case in tests])
        self.assertEqual(report["details"][4]["matching_rank"], 3)
        self.assertFalse(report["passed"])

    def test_gates_at_boundaries_and_false_positives(self):
        gold = [{"query_id": str(i), "expected_accept": True, "expected_memory_ids": ["chunk-0007"]}
                for i in range(8)] + [{"query_id": "8", "expected_accept": False}]
        preds = [self.prediction(0, top1=None, injection_chars=1500, latency_ms=500.0),
                 *(self.prediction(i) for i in range(1, 8)),
                 self.prediction(8, accepted=False, injection_chars=0, top1=None)]
        report = self.score_rows(preds, gold)
        self.assertEqual((report["positive_hit_at_3"], report["negative_refused"], report["false_positives"]), (7, 1, 0))
        self.assertEqual((report["latency_ms_p50"], report["latency_ms_p95"], report["latency_ms_max"]), (25, 500, 500))
        self.assertTrue(report["passed"])
        cases = [
            (1, {"top1": None}, "positive_hit_at_3", 6),
            (8, {"accepted": True}, "false_positives", 1),
            (8, {"injection_chars": 1}, "false_positives", 1),
            (0, {"injection_chars": 1501}, "injection_budget_passed", False),
            (0, {"latency_ms": 500.01}, "latency_p95_passed", False),
            (1, {"llm_api_calls": 1}, "llm_api_calls", 1),
            (1, {"embedding_api_calls": 1}, "embedding_api_calls", 1),
        ]
        for index, overrides, metric, value in cases:
            with self.subTest(overrides=overrides):
                changed = preds.copy()
                changed[index] = {**changed[index], **overrides}
                report = self.score_rows(changed, gold)
                self.assertEqual(report[metric], value)
                self.assertFalse(report["passed"])

        self.assertTrue(self.score_rows(preds[1:], gold[1:])["passed"])
        self.assertFalse(self.score_rows(preds[:7], gold[:7])["passed"])
        self.assertFalse(self.score_rows(preds[-1:], gold[-1:])["passed"])
        with self.assertRaisesRegex(ValueError, "same query IDs"):
            self.score_rows(preds[1:], gold)
