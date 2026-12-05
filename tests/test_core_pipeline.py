"""核心管线、离线提取更正与 OpenAI-Compatible HTTP 适配器（Mock Server）单元测试。"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import tempfile
import threading
import unittest
from pathlib import Path

from memory_palace_p1.extraction import OpenAICompatibleConfig, OpenAICompatibleLLMClient
from memory_palace_p1.models import ChatMessage, MessageSlice
from memory_palace_p1.pipeline import MemoryPalacePipeline


class _MockOpenAIHandler(BaseHTTPRequestHandler):
    responses: list[dict] = []

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        _ = self.rfile.read(length)
        payload = self.responses.pop(0)
        body = json.dumps(
            {
                "id": "chatcmpl-mock",
                "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


class TestCorePipeline(unittest.TestCase):
    def test_deterministic_extract_update_and_answer_flow(self) -> None:
        slices = [
            MessageSlice(
                slice_id="2026-11-01#p1",
                day="2026-11-01",
                part_index=1,
                messages=(
                    ChatMessage("2026-11-01T08:00:00+08:00", "林晚", "早安！", 0),
                    ChatMessage("2026-11-01T09:10:00+08:00", "林晚", "我下午工作习惯喝手冲浅烘咖啡。", 1),
                    ChatMessage("2026-11-01T09:11:00+08:00", "星澜", "好的，我记下来了。", 2),
                    ChatMessage("2026-11-01T18:30:00+08:00", "林晚", "我们约定每周三晚上八点固定做项目复盘。", 3),
                ),
                char_count=120,
            ),
            MessageSlice(
                slice_id="2026-11-03#p1",
                day="2026-11-03",
                part_index=1,
                messages=(
                    ChatMessage("2026-11-03T14:20:00+08:00", "林晚", "更正一下，最近胃不舒服，现在改喝茉莉红茶，不再喝手冲咖啡了。", 4),
                ),
                char_count=60,
            ),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            logs = Path(tmp) / "logs"
            pipe = MemoryPalacePipeline(vault)
            summary = pipe.ingest_slices(slices)

            self.assertEqual(summary["provider_mode"], "local_deterministic")
            self.assertEqual(summary["created"], 2)
            self.assertEqual(summary["updated"], 1)
            self.assertEqual(summary["total_memories"], 2)

            drink = pipe.store.find_by_dedup_key("drink_preference")
            self.assertIsNotNone(drink)
            assert drink is not None
            self.assertEqual(drink.version, 2)
            self.assertIn("茉莉红茶", drink.content)

            pos = pipe.answer("林晚现在喝什么茶饮？")
            self.assertFalse(pos.no_match)
            self.assertIn("茉莉红茶", pos.answer)
            self.assertEqual(pos.used_memory_ids, (drink.memory_id,))

            neg = pipe.answer("林晚对花生过敏吗？")
            self.assertTrue(neg.no_match)
            self.assertEqual(neg.used_memory_ids, ())
            self.assertIn("没有", neg.answer)

            json_log, md_log = pipe.save_run_log(logs)
            self.assertTrue(json_log.is_file())
            self.assertTrue(md_log.is_file())

    def test_open_domain_extraction_and_undecided_filtering(self) -> None:
        """验证开放域具体事实（选色/集合地点/容器存放/参数/目录）不漏记，且未定声明不入库。"""
        slices = [
            MessageSlice(
                slice_id="2026-05-01#p1",
                day="2026-05-01",
                part_index=1,
                messages=(
                    ChatMessage("2026-05-01T09:00:00+08:00", "顾宁", "这周我要做海风画册，先把已经确定的事情记下来。", 0),
                    ChatMessage("2026-05-01T09:05:00+08:00", "顾宁", "海风画册的封面我选青灰色，正文用炭黑就好。", 1),
                    ChatMessage("2026-05-01T09:06:00+08:00", "江白", "收到，封面和正文分开记。", 2),
                    ChatMessage("2026-05-01T12:10:00+08:00", "顾宁", "周五夜跑集合地点定在东湖绿道南入口。", 3),
                    ChatMessage("2026-05-01T12:12:00+08:00", "顾宁", "人数还没定，先只记集合地点。", 4),
                    ChatMessage("2026-05-01T15:00:00+08:00", "顾宁", "今天整理胶片时，我把黑白底片收进了金属铁盒。", 5),
                    ChatMessage("2026-05-01T16:20:00+08:00", "顾宁", "海风画册的排版由周衡负责，我负责摄影。", 6),
                    ChatMessage("2026-05-01T17:00:00+08:00", "顾宁", "雨天备选路线还在商量。", 7),
                ),
                char_count=260,
            ),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            pipe = MemoryPalacePipeline(Path(tmp) / "vault")
            summary = pipe.ingest_slices(slices)
            # 应提取 4 条已定具体事实（封面配色、集合地点、金属铁盒、排版分工），排除开场白/确认/未定声明
            self.assertEqual(summary["total_memories"], 4)

            ans_color = pipe.answer("海风画册的封面定了什么颜色？")
            self.assertFalse(ans_color.no_match)
            self.assertIn("青灰", ans_color.answer)

            ans_place = pipe.answer("周五大家去哪里集合夜跑？")
            self.assertFalse(ans_place.no_match)
            self.assertIn("东湖绿道南入口", ans_place.answer)

            ans_box = pipe.answer("黑白底片放在哪里？")
            self.assertFalse(ans_box.no_match)
            self.assertIn("金属铁盒", ans_box.answer)

            ans_missing_qty = pipe.answer("海风画册要印多少本？")
            self.assertTrue(ans_missing_qty.no_match)
            self.assertEqual(ans_missing_qty.used_memory_ids, ())
            self.assertIn("没有", ans_missing_qty.answer)

    def test_injection_budget_enforced_for_offline_and_llm_payload(self) -> None:
        """验证超预算截断的尾部正文既不会进入注入上下文，也不会泄漏进 LLM 请求或离线回答。"""

        class _CapturingLLM:
            def __init__(self) -> None:
                self.captured_payloads: list[dict] = []

            def complete_json(self, system_prompt: str, user_payload: dict, call_id: str) -> dict:
                self.captured_payloads.append(user_payload)
                return {
                    "answer": f"模型仅见上下文：{user_payload['injected_context']}",
                    "used_memory_ids": list(user_payload.get("allowed_memory_ids", [])),
                }

        long_body = (
            "蓝港试验室的备份盘放在二楼北侧干燥柜里，每次封箱前先核对湿度计数值并登记日期，"
            "同时在标签背面注明操作人姓名，最后一条内部编号记作配额73。"
        )
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            pipe_offline = MemoryPalacePipeline(vault)
            pipe_offline.store.create(
                title="备份盘存放与编号",
                content=long_body,
                updated_at="2026-06-01T10:00:00+08:00",
                tags=["事实"],
                source_slices=["2026-06-01#p1"],
            )

            # 1. 离线模式：预算 120 字符，截断尾部“配额73”，回答绝不能出现“配额73”
            ans_off = pipe_offline.answer("备份盘的内部编号和存放位置是什么？", max_context_chars=120)
            self.assertLessEqual(ans_off.injected_chars, 120)
            self.assertNotIn("配额73", ans_off.context_text)
            self.assertNotIn("配额73", ans_off.answer)

            # 2. LLM 模式：请求 payload 不得再附带第二份完整 retrieved_memories 正文，且绝不含“配额73”
            capturer = _CapturingLLM()
            pipe_llm = MemoryPalacePipeline(vault, llm_client=capturer)
            ans_llm = pipe_llm.answer("备份盘的内部编号和存放位置是什么？", max_context_chars=120)
            self.assertEqual(len(capturer.captured_payloads), 1)
            sent = capturer.captured_payloads[0]
            self.assertNotIn("retrieved_memories", sent)
            self.assertEqual(sent["injected_context"], ans_llm.context_text)
            self.assertEqual(sent["allowed_memory_ids"], ["mem-001"])
            self.assertNotIn("配额73", json.dumps(sent, ensure_ascii=False))
            self.assertNotIn("配额73", ans_llm.answer)

            # 3. 极端过长标题导致正文 0 字符进入预算时，离线模式应拒答而非回读未注入原文
            vault2 = Path(tmp) / "vault2"
            pipe_tight = MemoryPalacePipeline(vault2)
            pipe_tight.store.create(
                title="非常非常非常非常非常非常非常非常非常非常非常非常非常非常长的标题用来彻底占满一百二十字符窄预算空间",
                content="核心尾部配额73不应泄漏。",
                updated_at="2026-06-01T10:00:00+08:00",
            )
            ans_tight = pipe_tight.answer("核心尾部配额是什么？", max_context_chars=120)
            self.assertLessEqual(ans_tight.injected_chars, 120)
            self.assertNotIn("配额73", ans_tight.context_text)
            self.assertNotIn("配额73", ans_tight.answer)
            self.assertEqual(ans_tight.used_memory_ids, ())
            self.assertIn("没有", ans_tight.answer)

    def test_openai_compatible_client_and_redacted_trace(self) -> None:
        _MockOpenAIHandler.responses = [
            {
                "operations": [
                    {
                        "action": "create",
                        "memory_id": None,
                        "dedup_key": "pet_info",
                        "title": "宠物橘猫",
                        "content": "林晚养了一只叫栗子的橘猫。",
                        "tags": ["宠物"],
                    }
                ]
            },
            {
                "answer": "根据记录，林晚养了一只名叫栗子的橘猫。",
                "used_memory_ids": ["mem-001"],
            },
        ]
        server = HTTPServer(("127.0.0.1", 0), _MockOpenAIHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                trace_dir = Path(tmp) / "traces"
                cfg = OpenAICompatibleConfig(
                    base_url=f"http://127.0.0.1:{port}/v1",
                    model="mock-qwen",
                    api_key="sk-secret-do-not-leak-123456",
                )
                client = OpenAICompatibleLLMClient(cfg, trace_dir=trace_dir)
                pipe = MemoryPalacePipeline(Path(tmp) / "vault", llm_client=client)
                self.assertEqual(pipe.provider_mode, "live_llm")

                ms = MessageSlice(
                    slice_id="2026-11-01#p1",
                    day="2026-11-01",
                    part_index=1,
                    messages=(ChatMessage("2026-11-01T12:00:00+08:00", "林晚", "我养了一只叫栗子的橘猫。", 0),),
                    char_count=30,
                )
                pipe.ingest_slices([ms])
                ans = pipe.answer("林晚的猫叫什么？", call_id="q_pet")
                self.assertEqual(ans.provider_mode, "live_llm")
                self.assertIn("栗子", ans.answer)
                self.assertEqual(ans.used_memory_ids, ("mem-001",))

                trace_files = list(trace_dir.glob("*.json"))
                self.assertEqual(len(trace_files), 2)
                for tf in trace_files:
                    raw = tf.read_text(encoding="utf-8")
                    self.assertNotIn("sk-secret-do-not-leak-123456", raw)
                    self.assertNotIn("Authorization", raw)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
