import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

from memory_palace_p1.models import RetrievedMemory
from memory_palace_p1.store.core_store import CoreMemoryStore


REPO = Path(__file__).resolve().parents[2]
if __package__ == "phase2":
    # Full discovery imports tests/phase2 as phase2 before loading these tests.
    sys.modules[__package__].__path__.append(str(REPO / "phase2"))

from phase2.runtime.context_filter import (
    build_pointer_index,
    context_bounds,
    filter_hits,
    replace_historical_context,
)


BRIDGE = REPO / "phase2" / "runtime" / "search_bridge.py"
TOGGLE = REPO / "scripts" / "phase2" / "toggle_rag.py"
PATCH = REPO / "patches" / "coopanion-context-hook.patch"
QUERY = "aurorasync timeout retry backoff configuration"
OFFLINE_BRIDGE = """
from contextlib import ExitStack
import runpy
import sys
from unittest.mock import patch

with ExitStack() as stack:
    for target in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo',
                   'socket.create_connection', 'urllib.request.urlopen',
                   'http.client.HTTPConnection.request'):
        stack.enter_context(patch(target, side_effect=AssertionError('unexpected network call')))
    runpy.run_path(sys.argv[1], run_name='__main__')
"""


def message(role, text, **context):
    return {"item": {"type": "message", "role": role, "content": [{"text": text}]},
            "context": context}


def tool(kind, call_id, **fields):
    return {"item": {"type": kind, "call_id": call_id, **fields}, "context": {}}


class SyntheticStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="mp-p2-04-python-")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.store = self.work / "index"
        self.meta = self.store / "phase2_index_meta.json"
        corpus = self.work / "corpus"
        corpus.mkdir()
        self.messages = corpus / "messages.jsonl"
        store = CoreMemoryStore(self.store)
        records = {}
        for i in range(1, 17):
            mid, uid, run = f"chunk-{i:04}", f"uid-{i}", "r-now" if i < 3 else "r-past"
            ref = {"msg_uid": uid, "run_id": run, "source_file": f"{run}/events.jsonl",
                   "source_line": i, "call_id": "call-2" if i == 2 else None}
            records[mid] = {"chunk_id": f"source-{i}", "msg_uids": [uid], "run_ids": [run], "source_refs": [ref]}
            # Keep the matching terms below the Phase 1 ubiquitous-term threshold.
            title = QUERY if i <= 4 else "unrelated woodland observation"
            store.create(memory_id=mid, title=title, updated_at="2026-01-01T00:00:00Z",
                         content=f"{title} " + "historical evidence " * 120,
                         source_slices=[uid], dedup_key=f"source-{i}")
        self.meta.write_text(json.dumps({"backend": "phase1", "chunk_count": len(records), "memories": records}),
                             encoding="utf-8")
        self.messages.write_text(json.dumps({"msg_uid": "uid-1", "source_cursor": 0}) + "\n"
                                 + json.dumps({"msg_uid": "uid-2", "call_id": "alias-2"}) + "\n",
                                 encoding="utf-8")
        # Publish the same synthetic items and pointer aliases used by the filter tests.
        from phase2.runtime.snapshot import new_snapshot
        snap = new_snapshot(self.store, corpus, {"runs": {}, "message_count": 16, "chunk_count": 16})
        (snap.index / self.meta.name).write_bytes(self.meta.read_bytes())
        (snap.data / self.messages.name).write_bytes(self.messages.read_bytes())
        snap.publish(store.list_all(), None)

    def run_python(self, command, *, payload=None, extra_env=None):
        env = {key: value for key, value in os.environ.items() if key.upper() != "PYTHONPATH"}
        env["LOCALAPPDATA"] = str(self.work / "fake-localappdata")
        env.update(extra_env or {})
        result = subprocess.run([sys.executable, "-B", *map(str, command)], cwd=self.work, env=env, input=payload,
                                text=True, encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def bridge(self, *, offline=False, bad_json=False, **fields):
        request = {"query": QUERY, "store_root": str(self.store), **fields}
        args = ["-c", OFFLINE_BRIDGE, BRIDGE] if offline else [BRIDGE]
        return self.run_python(args, payload="{" if bad_json else json.dumps(request))

    def test_exact_source_uid_filter_and_pointer_join(self):
        index = build_pointer_index(self.meta)
        first = index.memories["chunk-0001"]
        self.assertEqual(first.cursors, {"0"})
        self.assertEqual(index.memories["chunk-0002"].call_ids, {"call-2", "alias-2"})
        self.assertEqual(first.source_refs[0]["msg_uid"], "uid-1")
        hits = tuple(RetrievedMemory(mid, QUERY, "", "identical", 10.0, 1.0, 1.0)
                     for mid in list(index.memories)[:4])
        result = filter_hits(hits, index, current_window_msg_uids={"uid-3"},
                             current_window_cursors={"0"}, current_window_call_ids={"call-2"},
                             current_run_id="r-past")
        self.assertEqual(result.mode, "exact_pointers")
        self.assertEqual(result.excluded_msg_uids, {"uid-1", "uid-2", "uid-3"})
        self.assertEqual(result.retrieved_msg_uids, {"uid-4"})
        self.assertEqual(result.retrieved_msg_uids.intersection({"uid-3"}), set())
        self.assertEqual(result.excluded_overlap_count, 3)

    def test_bridge_exact_filter_budget_and_offline_execution(self):
        result = self.bridge(offline=True, current_window_msg_uids=["uid-1"],
                             current_window_call_ids=["alias-2"], top_k=1)
        self.assertTrue(result["accepted"], result)
        self.assertFalse(result["fail_open"])
        self.assertEqual(result["dedup_mode"], "exact_pointers")
        self.assertEqual(result["hit_memory_ids"], ["chunk-0003"])
        self.assertEqual(result["retrieved_msg_uids"], ["uid-3"])
        self.assertEqual(result["excluded_overlap_count"], 2)
        self.assertGreaterEqual(result["relevance_score"], 6.0)
        self.assertEqual(result["injected_chars"], len(result["injected_text"]))
        self.assertGreater(result["injected_chars"], 1000)
        self.assertLessEqual(result["injected_chars"], 1500)
        self.assertEqual((result["llm_api_calls"], result["embedding_api_calls"]), (0, 0))

    def test_bridge_cursor_run_fallback_and_relevance_gate(self):
        cursor = self.bridge(current_window_cursors=["0"], current_run_id="r-past",
                             corpus_messages_path=str(self.messages))
        self.assertTrue(cursor["accepted"], cursor)
        self.assertEqual(cursor["hit_memory_ids"], ["chunk-0002"])
        fallback = self.bridge(current_run_id="r-now", max_injection_chars=500)
        self.assertTrue(fallback["accepted"], fallback)
        self.assertEqual(fallback["dedup_mode"], "run_fallback")
        self.assertEqual(fallback["excluded_overlap_count"], 2)
        self.assertEqual(fallback["hit_memory_ids"], ["chunk-0003"])
        self.assertLessEqual(fallback["injected_chars"], 500)
        low = self.bridge(current_run_id="r-now", relevance_threshold=1e9)
        self.assertEqual(low["reason"], "below_relevance_threshold")
        self.assertTrue(low["fail_open"])
        self.assertEqual(low["injected_text"], "")

    def test_bridge_conversational_entity_penetration_and_chitchat_rejection(self):
        from phase2.runtime.snapshot import new_snapshot

        conv_work = self.work / "conv-gate"
        conv_store = conv_work / "index"
        conv_corpus = conv_work / "corpus"
        conv_corpus.mkdir(parents=True)
        store = CoreMemoryStore(conv_store)
        records = {}
        docs = [
            ("琥珀工坊清迈手工滤杯", "琥珀工坊在清迈老城北门定做手工陶瓷滤杯，釉色选了雾蓝色。"),
            ("日常闲聊记录一", "今天好累啊想摸摸头休息一下，晚上早点睡觉。"),
            ("日常闲聊记录二", "晚安呀哈哈在干嘛呢，刚吃完午饭有点困。"),
            ("日常闲聊记录三", "今天天气不错，出门散步买了一杯冰水。"),
            ("日常闲聊记录四", "最近有点忙，周末想在家打游戏放松。"),
            ("日常闲聊记录五", "刚刚看了一会儿视频，准备去洗漱休息。"),
            ("日常闲聊记录六", "中午吃了面条，下午继续看书做题。"),
            ("日常闲聊记录七", "晚上风挺大的，出门记得带一件外套。"),
            ("日常闲聊记录八", "今天地铁人好多，回到家已经很晚了。"),
            ("日常闲聊记录九", "明天上午有课，定好闹钟别睡过头。"),
            ("日常闲聊记录十", "周末整理了一下桌面和文件夹，清爽多了。"),
            ("日常闲聊记录十一", "喝了杯热茶感觉舒服不少，继续加油。"),
        ]
        for i, (title, body) in enumerate(docs, 1):
            mid, uid = f"chunk-{i:04}", f"conv-uid-{i}"
            ref = {"msg_uid": uid, "run_id": "r-past", "source_file": "r-past/events.jsonl",
                   "source_line": i, "call_id": None}
            records[mid] = {"chunk_id": f"conv-source-{i}", "msg_uids": [uid],
                            "run_ids": ["r-past"], "source_refs": [ref]}
            store.create(memory_id=mid, title=title, updated_at="2026-01-01T00:00:00Z",
                         content=body, source_slices=[uid], dedup_key=f"conv-source-{i}")
        meta = conv_store / "phase2_index_meta.json"
        meta.write_text(json.dumps({"backend": "phase1", "chunk_count": len(records), "memories": records},
                                   ensure_ascii=False), encoding="utf-8")
        messages = conv_corpus / "messages.jsonl"
        messages.write_text("".join(json.dumps({"msg_uid": f"conv-uid-{i}", "source_cursor": i}) + "\n"
                                    for i in range(1, len(docs) + 1)), encoding="utf-8")
        snap = new_snapshot(conv_store, conv_corpus, {"runs": {}, "message_count": len(docs), "chunk_count": len(docs)})
        (snap.index / meta.name).write_bytes(meta.read_bytes())
        (snap.data / messages.name).write_bytes(messages.read_bytes())
        snap.publish(store.list_all(), None)

        for query in (
            "你觉得琥珀工坊那个手工陶瓷滤杯怎么样啊？",
            "我在清迈老城北门定做的手工陶瓷滤杯釉色是啥呢？",
        ):
            with self.subTest(positive_query=query):
                res = self.bridge(query=query, store_root=str(conv_store), current_run_id="r-live")
                self.assertTrue(res["accepted"], res)
                self.assertEqual(res["hit_memory_ids"], ["chunk-0001"])
                self.assertIn("雾蓝色", res["injected_text"])

        for chitchat in ("我今天好累啊", "摸摸头", "你晚安呀", "在干嘛", "滤杯"):
            with self.subTest(negative_query=chitchat):
                # Lower threshold so candidates reach the intent gate and prove chitchat is still blocked.
                res = self.bridge(
                    query=chitchat, store_root=str(conv_store), current_run_id="r-live", relevance_threshold=1.0
                )
                self.assertFalse(res["accepted"], res)
                self.assertEqual(res["reason"], "insufficient_retrieval_intent")

    def test_bridge_refusal_and_errors_return_empty_json_response(self):
        cases = [
            ({}, True, "missing_source_pointers"),
            ({"store_root": str(self.work / "missing")}, False, "missing_store"),
            ({"bad_json": True}, False, "invalid_json"),
            ({"current_run_id": "r-now", "max_injection_chars": 1}, False, "bridge_error"),
        ]
        for fields, ok, reason in cases:
            with self.subTest(reason=reason):
                result = self.bridge(**fields)
                self.assertEqual(result["ok"], ok)
                self.assertTrue(result["fail_open"])
                self.assertFalse(result["accepted"])
                self.assertEqual((result["injected_text"], result["injected_chars"]), ("", 0))
                self.assertEqual(result["reason"], reason)
                if ok:
                    self.assertEqual(result["dedup_mode"], "refused_no_pointers")
        self.assertFalse((self.work / "missing").exists())

    def test_toggle_default_on_off_status_and_preserve_settings(self):
        config = self.work / "settings" / "hook-settings.json"

        def toggle(*args):
            return self.run_python([TOGGLE, "--config", config, *args])

        defaults = toggle("--status")
        self.assertFalse(defaults["enabled"])
        self.assertEqual(defaults["max_injection_chars"], 1500)
        self.assertEqual(defaults["recent_window_turns"], 10)
        self.assertEqual(defaults["prune_chunk_size"], 6)
        self.assertTrue(defaults["always_prune"])
        self.assertEqual(Path(defaults["repo_root"]), REPO)
        self.assertEqual(defaults["store_root"],
                         str(self.work / "fake-localappdata" / "Memory-Palace-Lite" / "phase2" / "index"))
        self.assertFalse(config.exists())
        self.assertFalse(toggle("--off")["enabled"])
        config.write_text(json.dumps({"timeout_ms": 2400, "custom": ["preserve"]}), encoding="utf-8")
        self.assertTrue(toggle("--on", "--max-chars", "700")["enabled"])
        off = toggle("--off")
        self.assertFalse(off["enabled"])
        self.assertEqual((off["timeout_ms"], off["max_injection_chars"], off["custom"]), (2400, 700, ["preserve"]))
        self.assertEqual(toggle("--status"), json.loads(config.read_text(encoding="utf-8")))
        self.assertEqual(list(config.parent.iterdir()), [config])


class ContextReplacementTests(unittest.TestCase):
    @staticmethod
    def _event_turns(count: int):
        turns = []
        for idx in range(count):
            call_id = f"evf_{idx}"
            turns.append([
                message("user", f"[system] 1 new event #{idx}"),
                tool("function_call", call_id, name="external_event_frame"),
                tool("function_call_output", call_id),
                message("assistant", f"answer-{idx} " + ("detail " * 20)),
            ])
        return turns

    def test_completed_turns_are_replaced_and_recent_pairs_retained(self):
        prefix = [message("system", "system"), message("developer", "developer"),
                  message("user", "opening", head=True), message("assistant", "welcome", head=True)]
        old = [message("user", "question"), tool("function_call", "old"),
               tool("function_call_output", "old"), message("assistant", "long answer " * 100)]
        recent = [message("user", "current"), tool("function_call", "recent"),
                  tool("function_call_output", "recent"), tool("function_call", "pending")]
        records = prefix + old + recent
        before = copy.deepcopy(records)
        result = replace_historical_context(
            records, "bounded evidence", recent_window_turns=1, prune_chunk_size=1
        )
        self.assertEqual(result[:len(prefix)], prefix)
        self.assertEqual(result[-len(recent):], recent)
        ephemeral = result[len(prefix)]
        self.assertEqual(ephemeral["context"], {"ephemeral": True})
        self.assertEqual(ephemeral["item"]["role"], "user")
        self.assertEqual(ephemeral["item"]["content"][0]["text"], "bounded evidence")
        self.assertLess(len(json.dumps(result)), len(json.dumps(records)))
        self.assertEqual(records, before)
        for item, original in zip(result[-len(recent):], recent, strict=True):
            self.assertIs(item, original)

    def test_postfix_injection_places_memory_after_retained_history_and_before_latest_turn(self):
        prefix = [message("system", "system"), message("user", "opening", head=True)]
        turns = self._event_turns(16)
        # 最新一轮处于工具续调中间（还未结束），后置注入必须停在最新一轮起点之前
        latest_turn = [
            message("user", "[system] 1 new event #16"),
            tool("function_call", "evf_16", name="external_event_frame"),
            tool("function_call_output", "evf_16"),
            tool("function_call", "grep_1", name="grep_files"),
            tool("function_call_output", "grep_1"),
        ]
        records = prefix + [r for t in turns for r in t] + latest_turn
        result = replace_historical_context(records, "RAG memory", recent_window_turns=10, prune_chunk_size=6)
        # 17 轮 -> drop 6 轮（turns[0:6]），保留 turns[6:16]（10 轮） + RAG + latest_turn
        retained_middle = [r for t in turns[6:] for r in t]
        expected_prefix = prefix + retained_middle
        self.assertEqual(result[:len(expected_prefix)], expected_prefix)
        injected = result[len(expected_prefix)]
        self.assertEqual(injected["context"], {"ephemeral": True})
        self.assertEqual(injected["item"]["role"], "user")
        self.assertEqual(injected["item"]["content"][0]["text"], "RAG memory")
        self.assertEqual(result[len(expected_prefix) + 1:], latest_turn)

    def test_boundary_moves_before_crossing_pair_and_older_orphan(self):
        system = message("system", "notice")
        oldest = [message("user", "oldest"), message("assistant", "answer")]
        kept = [message("user", "before pair"), tool("function_call", "cross"),
                message("user", "current"), tool("function_call_output", "cross")]
        for records in (kept, [*kept[:1], tool("function_call_output", "orphan"), *kept[1:]]):
            with self.subTest(orphan=len(records) > len(kept)):
                result = replace_historical_context(
                    [system, *oldest, *records], "RAG", recent_window_turns=1, prune_chunk_size=1
                )
                # current 处于 cross 工具对内部，因此裁剪边界与后置注入点都必须停在 before pair 之前
                self.assertEqual(result[2:], records)
                self.assertEqual(result[1]["context"], {"ephemeral": True})
        # Unfinished responses and orphan outputs must stay even outside the requested window.
        mixed = [SimpleNamespace(item=SimpleNamespace(type="message", role="user"), context={}),
                 tool("function_call", "never-returned"), message("user", "current")]
        result = replace_historical_context(
            [system, *oldest, *mixed], "RAG", recent_window_turns=1, prune_chunk_size=1
        )
        # mixed[0:2] 保留在注入之前，RAG 后置注入在 current 之前，oldest 被裁剪
        self.assertEqual(result[1:3], mixed[:2])
        self.assertEqual(result[3]["context"], {"ephemeral": True})
        self.assertEqual(result[4:], mixed[2:])

    def test_chunk_boundary_moves_before_crossing_tool_pair(self):
        system = message("system", "notice")
        turn0 = [message("user", "t0"), message("assistant", "a0")]
        turn1 = [message("user", "t1"), tool("function_call", "cross_chunk")]
        turn2 = [message("user", "t2"), tool("function_call_output", "cross_chunk"), message("assistant", "a2")]
        turn3 = [message("user", "t3")]
        records = [system, *turn0, *turn1, *turn2, *turn3]
        result = replace_historical_context(records, "RAG", recent_window_turns=2, prune_chunk_size=2)
        # 目标裁 2 轮（turn0+turn1），但 turn2 起点在 cross_chunk 内部，因此只裁 turn0，完整保留 turn1+turn2 后再后置注入
        self.assertEqual(result[:1], [system])
        self.assertEqual(result[1:1 + len(turn1) + len(turn2)], [*turn1, *turn2])
        self.assertEqual(result[1 + len(turn1) + len(turn2)]["context"], {"ephemeral": True})
        self.assertEqual(result[1 + len(turn1) + len(turn2) + 1:], turn3)

    def test_chunked_pruning_step_and_multi_turn_prefix_byte_consistency(self):
        prefix = [message("system", "system"), message("developer", "persona")]
        all_turns = self._event_turns(23)
        # 10~15 轮不裁剪（drop=0），16 轮成批裁掉 6 轮，16~21 轮连续 6 轮保持同一裁剪起点，22 轮推进到裁掉 12 轮
        prefix_slices = {}
        for total in range(10, 23):
            records = prefix + [r for t in all_turns[:total] for r in t]
            bounds = context_bounds(records, recent_window_turns=10, prune_chunk_size=6)
            self.assertIsNotNone(bounds)
            rag_text = f"RAG-for-turn-{total}"
            result = replace_historical_context(
                records, rag_text, recent_window_turns=10, prune_chunk_size=6
            )
            pruned_records = bounds.end - bounds.start
            if total < 16:
                self.assertEqual(pruned_records, 0)
            elif total < 22:
                self.assertEqual(pruned_records, 6 * 4)
            else:
                self.assertEqual(pruned_records, 12 * 4)
            # 找到注入位置，提取其前的稳定历史前缀
            ephemeral_idx = next(i for i, r in enumerate(result) if r["context"].get("ephemeral"))
            self.assertEqual(result[ephemeral_idx + 1:], all_turns[total - 1])
            prefix_slices[total] = [json.dumps(r, sort_keys=True) for r in result[:ephemeral_idx]]

        # 校验第 16~21 轮（连续 6 轮）相邻两轮前缀字节级严格递增包含（老前缀 100% 完全一致）
        for total in range(17, 22):
            prev_prefix = prefix_slices[total - 1]
            curr_prefix = prefix_slices[total]
            self.assertEqual(curr_prefix[:len(prev_prefix)], prev_prefix)

    def test_always_prune_toggle_decouples_pruning_from_rag_hits(self):
        prefix = [message("system", "system")]
        turns = self._event_turns(17)
        records = prefix + [r for t in turns for r in t]
        # 未命中 RAG（accepted=False / fail_open=True / 空文本）：
        # always_prune=True 应执行同等分块裁剪且不注入记忆
        pruned_only = replace_historical_context(
            records, "", recent_window_turns=10, prune_chunk_size=6, always_prune=True,
            accepted=False, fail_open=True,
        )
        expected = prefix + [r for t in turns[6:] for r in t]
        self.assertEqual(pruned_only, expected)
        self.assertFalse(any(r["context"].get("ephemeral") for r in pruned_only))
        # 与同轮命中 RAG 时在最新一轮之前的前缀字节级完全一致
        with_rag = replace_historical_context(
            records, "RAG evidence", recent_window_turns=10, prune_chunk_size=6, always_prune=True,
        )
        ephemeral_idx = next(i for i, r in enumerate(with_rag) if r["context"].get("ephemeral"))
        self.assertEqual(pruned_only[:ephemeral_idx], with_rag[:ephemeral_idx])
        # always_prune=False 回退返回原始对象引用
        self.assertIs(
            replace_historical_context(
                records, "", recent_window_turns=10, prune_chunk_size=6, always_prune=False,
                accepted=False, fail_open=True,
            ),
            records,
        )
        # enabled=False 即使 always_prune=True 也必须原样返回
        self.assertIs(
            replace_historical_context(
                records, "RAG evidence", recent_window_turns=10, prune_chunk_size=6,
                always_prune=True, enabled=False,
            ),
            records,
        )

    def test_event_frame_is_a_turn_and_default_keeps_ten_to_fifteen_recent_turns(self):
        turns = []
        for cursor in range(16):
            call_id = f"evf_{cursor}"
            turns.append([tool("function_call", call_id, name="external_event_frame"),
                          tool("function_call_output", call_id),
                          message("assistant", f"answer-{cursor}")])
        records_15 = [record for turn in turns[:15] for record in turn]
        result_15 = replace_historical_context(records_15, "RAG")
        # 15 轮不触发裁剪，RAG 后置注入在第 15 轮（最后 3 条记录）之前
        self.assertEqual(result_15[:-4], records_15[:-3])
        self.assertEqual(result_15[-4]["context"], {"ephemeral": True})
        self.assertEqual(result_15[-3:], records_15[-3:])

        records_16 = [record for turn in turns for record in turn]
        result_16 = replace_historical_context(records_16, "RAG")
        # 16 轮一次性裁掉最老 6 轮（6*3=18 条），保留 turns[6:15] + RAG + turns[15]
        self.assertEqual(result_16[:-4], records_16[18:-3])
        self.assertEqual(result_16[-4]["context"], {"ephemeral": True})
        self.assertEqual(result_16[-3:], records_16[-3:])

    def test_fail_open_identity_and_request_only_insertion(self):
        records = [message("system", "system"), message("user", "current")]
        for options in ({"enabled": False}, {"fail_open": True}, {"accepted": False},
                        {"dedup_mode": "refused_no_pointers"}, {"max_injection_chars": 2}):
            with self.subTest(options=options):
                self.assertIs(replace_historical_context(records, "RAG", **options), records)
        self.assertIs(replace_historical_context(records, "🟢" * 80, max_injection_chars=120), records)
        result = replace_historical_context(records, "RAG")
        self.assertIs(result[0], records[0])
        self.assertIs(result[-1], records[-1])
        self.assertEqual(result[1]["context"], {"ephemeral": True})


class PatchScopeTests(unittest.TestCase):
    def test_patch_has_only_the_requested_files_and_loop_hunk_ranges(self):
        patch = PATCH.read_text(encoding="utf-8")
        headers = re.findall(r"^diff --git a/(\S+) b/(\S+)$", patch, re.M)
        wanted = {"src/core/loop.ts", "src/core/memory_palace_hook.ts", "src/core/memory_palace_hook.test.ts"}
        self.assertEqual(len(headers), 3)
        self.assertEqual(set(headers), {(path, path) for path in wanted})
        self.assertIn("+++ b/src/core/loop.ts", patch)
        loop = re.split(r"^diff --git ", patch, flags=re.M)[1]
        ranges = re.findall(r"^@@ -(\d+),(\d+) \+\d+,\d+ @@", loop, re.M)
        self.assertEqual(ranges, [("72", "6"), ("1186", "6"), ("1292", "16"), ("1432", "6"), ("1472", "7")])
        # Only observe the call choices. Never dispatch, change, or replay them.
        self.assertEqual(loop.count("const memorySearch: MemorySearch = {};"), 1)
        self.assertEqual(loop.count("memorySearch.tool?.name === call.name"), 1)
        self.assertNotIn("this.toolDefs.push", loop)
        observation = loop[loop.index("@@ -1432,6"):loop.index("@@ -1472,7")]
        self.assertEqual([line for line in observation.splitlines() if line.startswith(("+", "-"))], [
            "+      observeMemoryPalaceResponse(mpAudit, { round: roundNo, calls, meters, incomplete: !!incomplete, log });"
        ])
        # Only the invocation gets the host reader. The session format is unchanged.
        self.assertEqual(loop.count("store: this.d.store"), 1)
        self.assertNotIn("markMemoryPeer", patch)
        self.assertNotIn("senderKey", loop)


if __name__ == "__main__":
    unittest.main()
