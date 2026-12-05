"""静态聊天读取、格式统一与自然日/超限切片单元测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from memory_palace_p1.ingestion import export_jsonl, load_messages, normalize_message, slice_messages
from memory_palace_p1.models import ChatMessage


class TestIngestion(unittest.TestCase):
    def test_normalize_message_valid_and_missing_timestamp(self) -> None:
        m1 = normalize_message(
            {"timestamp": "2026-11-01 09:15:00+08:00", "speaker": " 林晚 ", "content": " 你好 "},
            index=0,
        )
        self.assertEqual(m1.timestamp, "2026-11-01T09:15:00+08:00")
        self.assertEqual(m1.speaker, "林晚")
        self.assertEqual(m1.content, "你好")

        m2 = normalize_message({"timestamp": "", "speaker": "星澜", "content": "缺失时间允许为空"}, index=1)
        self.assertIsNone(m2.timestamp)

        m3 = normalize_message({"speaker": "星澜", "content": "无时间键也允许为空"}, index=2)
        self.assertIsNone(m3.timestamp)

    def test_normalize_message_invalid_inputs_raise(self) -> None:
        with self.assertRaises(ValueError):
            normalize_message({"timestamp": "not-a-date", "speaker": "林晚", "content": "x"})
        with self.assertRaises(ValueError):
            normalize_message({"timestamp": None, "speaker": "   ", "content": "x"})
        with self.assertRaises(ValueError):
            normalize_message({"timestamp": None, "speaker": "林晚", "content": ""})

    def test_raw_text_to_jsonl_roundtrip(self) -> None:
        raw_lines = [
            "[2026-11-01 09:00:00+08:00] 林晚: 早上好，今天开始整理项目笔记。",
            "[2026-11-01 09:05:00+08:00] 星澜: 好的，我帮你记录重点。",
            "[2026-11-01 14:20:00+08:00] 林晚: 我平时下午工作喜欢喝手冲浅烘咖啡。",
            "星澜: 收到，已经记在偏好里了。",
            "[2026-11-02 10:15:00+08:00] 林晚: 这周三晚上八点固定做项目复盘。",
            "[2026-11-03 16:00:00+08:00] 林晚: 最近改喝茉莉红茶，不再喝咖啡了。",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            raw_path = Path(tmp) / "chat_sample_raw.txt"
            raw_path.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
            msgs = load_messages(raw_path)
            self.assertGreaterEqual(len(msgs), 6)
            self.assertTrue(any(m.timestamp is None for m in msgs))

            exported = export_jsonl(msgs, Path(tmp) / "normalized.jsonl")
            reloaded = load_messages(exported)
            self.assertEqual(len(reloaded), len(msgs))
            for a, b in zip(msgs, reloaded):
                self.assertEqual(a.to_jsonl_dict(), b.to_jsonl_dict())

    def test_slice_messages_by_day_and_char_limit_preserves_order(self) -> None:
        msgs = [
            ChatMessage("2026-11-01T09:00:00+08:00", "林晚", "第一条消息" * 6, 0),
            ChatMessage("2026-11-01T10:00:00+08:00", "星澜", "第二条消息" * 6, 1),
            ChatMessage("2026-11-01T11:00:00+08:00", "林晚", "第三条超长消息" * 20, 2),
            ChatMessage(None, "林晚", "缺失时间消息", 3),
            ChatMessage("2026-11-02T08:00:00+08:00", "林晚", "次日消息", 4),
        ]
        slices = slice_messages(msgs, max_chars=90)
        # 2026-11-01 应被拆为多片，随后 unknown-date，最后 2026-11-02
        self.assertGreaterEqual(len(slices), 4)
        self.assertEqual(slices[0].day, "2026-11-01")
        self.assertEqual(slices[0].part_index, 1)
        self.assertEqual(slices[-2].day, "unknown-date")
        self.assertEqual(slices[-1].day, "2026-11-02")

        # 严格校验不丢消息且顺序完全不变
        flattened = [m for s in slices for m in s.messages]
        self.assertEqual(flattened, msgs)

    def test_bom_fractional_time_and_unterminated_last_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.jsonl"
            path.write_text(
                '{"timestamp":"2026-11-01T09:15:00.123456Z","speaker":"甲","content":"首行"}\n'
                '{"speaker":"乙","content":"末行"}',
                encoding="utf-8-sig",
            )
            messages = load_messages(path)
            self.assertEqual([message.content for message in messages], ["首行", "末行"])
            self.assertEqual(messages[0].timestamp, "2026-11-01T09:15:00.123456+00:00")
            self.assertIsNone(messages[1].timestamp)

    def test_sample_jsonl_integrity(self) -> None:
        records = []
        for day in range(1, 5):
            for idx in range(8):
                ts = None if (day == 4 and idx == 7) else f"2026-11-0{day}T0{idx}:15:00+08:00"
                records.append({
                    "timestamp": ts,
                    "speaker": "林晚" if idx % 2 == 0 else "星澜",
                    "content": f"合成测试消息 day={day} idx={idx}",
                })
        with tempfile.TemporaryDirectory() as tmp:
            sample_path = Path(tmp) / "chat_sample.jsonl"
            sample_path.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
                encoding="utf-8",
            )
            msgs = load_messages(sample_path)
            self.assertGreaterEqual(len(msgs), 30)
            days = {m.timestamp[:10] for m in msgs if m.timestamp}
            self.assertGreaterEqual(len(days), 4)
            self.assertTrue(any(m.timestamp is None for m in msgs))

            # 验证每行只包含标准字段
            for line in sample_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                obj = json.loads(line)
                self.assertEqual(set(obj.keys()), {"timestamp", "speaker", "content"})


if __name__ == "__main__":
    unittest.main()
