"""双闸门记忆检索与上下文注入单元测试（含负样本缺失识别验证）。"""

from __future__ import annotations

import unittest

from memory_palace_p1.injection import ContextInjector
from memory_palace_p1.models import MemoryItem
from memory_palace_p1.retrieval import MemoryRetriever


def _sample_memories() -> list[MemoryItem]:
    return [
        MemoryItem(
            memory_id="mem-001",
            title="饮品偏好",
            updated_at="2026-11-03T10:00:00+08:00",
            content="最新更新：林晚现在改喝茉莉红茶，不再喝手冲浅烘咖啡。",
            tags=["偏好", "饮食"],
            source_slices=["2026-11-01#p1", "2026-11-03#p1"],
            version=2,
            dedup_key="drink_preference",
        ),
        MemoryItem(
            memory_id="mem-002",
            title="固定日程与作息",
            updated_at="2026-11-02T20:00:00+08:00",
            content="林晚约定每周三晚上八点固定做项目复盘，平时晚上十一点半睡觉。",
            tags=["日程", "习惯"],
            source_slices=["2026-11-02#p1"],
            version=1,
            dedup_key="schedule_routine",
        ),
        MemoryItem(
            memory_id="mem-003",
            title="宠物信息",
            updated_at="2026-11-02T12:00:00+08:00",
            content="林晚家里养了一只三岁的橘猫，名字叫栗子，喜欢晒太阳。",
            tags=["生活", "宠物"],
            source_slices=["2026-11-02#p1"],
            version=1,
            dedup_key="pet_info",
        ),
        MemoryItem(
            memory_id="mem-004",
            title="项目与技术约定",
            updated_at="2026-11-04T15:00:00+08:00",
            content="林晚负责的新项目代号叫北极星，后端约定统一使用 Python 3.12 标准库。",
            tags=["项目", "约定"],
            source_slices=["2026-11-04#p1"],
            version=1,
            dedup_key="project_convention",
        ),
    ]


class TestRetrievalAndInjection(unittest.TestCase):
    def setUp(self) -> None:
        self.memories = _sample_memories()
        self.retriever = MemoryRetriever()
        self.injector = ContextInjector(default_max_chars=500)

    def test_positive_queries_recall_expected_memories(self) -> None:
        r1 = self.retriever.retrieve("林晚现在喜欢喝什么饮品？", self.memories)
        self.assertFalse(r1.no_match)
        self.assertEqual(r1.hits[0].memory_id, "mem-001")

        r2 = self.retriever.retrieve("林晚家的橘猫叫什么名字？", self.memories)
        self.assertFalse(r2.no_match)
        self.assertEqual(r2.hits[0].memory_id, "mem-003")

        r3 = self.retriever.retrieve("北极星项目约定用什么后端技术？", self.memories)
        self.assertFalse(r3.no_match)
        self.assertEqual(r3.hits[0].memory_id, "mem-004")

    def test_negative_queries_return_no_match_even_with_shared_subject_name(self) -> None:
        negative_questions = [
            "林晚对什么食物过敏？",
            "林晚的车牌号是多少？",
            "林晚去过欧洲哪些国家旅游？",
            "林晚最喜欢哪个前端框架？",
        ]
        for q in negative_questions:
            with self.subTest(question=q):
                res = self.retriever.retrieve(q, self.memories)
                self.assertTrue(res.no_match, f"负样本误召回: {q} -> {res.hits}")
                self.assertEqual(res.hits, ())

    def test_same_entity_missing_attribute_is_rejected(self) -> None:
        """同实体存在其他属性记忆，但目标询问属性缺失时必须拒识，禁止张冠李戴。"""
        items = [
            MemoryItem(
                memory_id="mem-001",
                title="海风画册封面配色",
                updated_at="2026-05-01T10:00:00+08:00",
                content="顾宁：海风画册的封面选了青灰色，内页用米白纸。",
                tags=["事实"],
                source_slices=["2026-05-01#p1"],
            ),
            MemoryItem(
                memory_id="mem-002",
                title="海风画册排版分工",
                updated_at="2026-05-01T11:00:00+08:00",
                content="顾宁：海风画册的排版由周衡负责，我负责摄影。",
                tags=["事实"],
                source_slices=["2026-05-01#p1"],
            ),
            MemoryItem(
                memory_id="mem-003",
                title="周五夜跑集合地点",
                updated_at="2026-05-02T09:00:00+08:00",
                content="顾宁：周五夜跑集合地点定在东湖绿道南入口。",
                tags=["事实"],
                source_slices=["2026-05-02#p1"],
            ),
            MemoryItem(
                memory_id="mem-004",
                title="底片扫描分辨率",
                updated_at="2026-05-02T15:00:00+08:00",
                content="顾宁：为了保留颗粒感，底片扫描固定用一千二百 DPI。",
                tags=["事实"],
                source_slices=["2026-05-02#p1"],
            ),
        ]

        # 同实体正样本：应精准命中对应属性且不混入另一属性
        r_cover = self.retriever.retrieve("海风画册的封面选了什么颜色？", items)
        self.assertFalse(r_cover.no_match)
        self.assertEqual([h.memory_id for h in r_cover.hits], ["mem-001"])

        r_layout = self.retriever.retrieve("谁负责海风画册的排版？", items)
        self.assertFalse(r_layout.no_match)
        self.assertEqual([h.memory_id for h in r_layout.hits], ["mem-002"])

        r_dpi = self.retriever.retrieve("底片扫描时用多高的分辨率？", items)
        self.assertFalse(r_dpi.no_match)
        self.assertEqual([h.memory_id for h in r_dpi.hits], ["mem-004"])

        # 同实体缺失属性负样本：实体均存在，但询问的数量/人数/价格属性全部缺失 -> 必须拒识
        same_entity_negatives = [
            "海风画册要印多少本？",
            "海风画册的印刷预算是多少钱？",
            "周五夜跑一共有多少人参加？",
        ]
        for q in same_entity_negatives:
            with self.subTest(question=q):
                res = self.retriever.retrieve(q, items)
                self.assertTrue(res.no_match, f"同实体缺失属性误召回: {q} -> {res.hits}")
                self.assertEqual(res.hits, ())

    def test_context_injection_length_budget_and_missing_guard(self) -> None:
        neg = self.retriever.retrieve("林晚对海鲜过敏吗？", self.memories)
        neg_bundle = self.injector.build("林晚对海鲜过敏吗？", neg)
        self.assertTrue(neg_bundle.memory_missing)
        self.assertEqual(neg_bundle.included_memory_ids, ())
        self.assertEqual(neg_bundle.injected_chars, len(neg_bundle.context_text))
        self.assertGreater(neg_bundle.injected_tokens_est, 0)
        self.assertIn("严禁猜测或编造", neg_bundle.context_text)

        pos = self.retriever.retrieve("林晚的橘猫叫什么？", self.memories)
        small_bundle = self.injector.build("林晚的橘猫叫什么？", pos, max_chars=160)
        self.assertFalse(small_bundle.memory_missing)
        self.assertLessEqual(small_bundle.injected_chars, 160)
        self.assertEqual(small_bundle.injected_chars, len(small_bundle.context_text))
        self.assertIn("mem-003", small_bundle.included_memory_ids)


if __name__ == "__main__":
    unittest.main()
