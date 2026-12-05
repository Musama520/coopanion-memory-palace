"""Obsidian Markdown 存储与核心记忆库定位更新单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from memory_palace_p1.models import MemoryItem
from memory_palace_p1.storage import ObsidianVaultStorage
from memory_palace_p1.store import CoreMemoryStore


class TestObsidianStorageAndStore(unittest.TestCase):
    def test_markdown_roundtrip_and_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = ObsidianVaultStorage(tmp)
            item = MemoryItem(
                memory_id="mem-001",
                title="饮品偏好",
                updated_at="2026-11-01T10:00:00+08:00",
                content="林晚平时下午工作时喜欢喝手冲浅烘咖啡。",
                tags=["偏好", "饮食"],
                source_slices=["2026-11-01#p1"],
                version=1,
                dedup_key="drink_preference",
            )
            saved_path = storage.save_item(item)
            self.assertTrue(saved_path.is_file())
            self.assertEqual(saved_path.name, "mem-001.md")

            loaded = storage.load_item("mem-001")
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.memory_id, "mem-001")
            self.assertEqual(loaded.title, "饮品偏好")
            self.assertEqual(loaded.updated_at, "2026-11-01T10:00:00+08:00")
            self.assertEqual(loaded.content, item.content)
            self.assertEqual(loaded.tags, ["偏好", "饮食"])
            self.assertEqual(loaded.source_slices, ["2026-11-01#p1"])
            self.assertEqual(loaded.version, 1)

            index_path = storage.write_index([item])
            index_text = index_path.read_text(encoding="utf-8")
            self.assertIn("[[memories/mem-001\\|饮品偏好]]", index_text)
            self.assertIn("mem-001", index_text)

    def test_invalid_memory_id_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = ObsidianVaultStorage(tmp)
            with self.assertRaises(ValueError):
                storage.item_path("../escape")

    def test_store_locate_and_update_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = CoreMemoryStore(tmp)
            created = store.create(
                title="饮品偏好",
                content="喜欢桂花乌龙茶",
                updated_at="2026-11-01T09:00:00+08:00",
                tags=["偏好"],
                source_slices=["2026-11-01#p1"],
                dedup_key="drink_preference",
            )
            self.assertEqual(created.memory_id, "mem-001")
            self.assertEqual(created.version, 1)

            updated = store.update(
                "mem-001",
                content="最新更新：改喝茉莉红茶，不再喝桂花乌龙茶",
                updated_at="2026-11-03T14:00:00+08:00",
                add_source_slice="2026-11-03#p1",
            )
            self.assertEqual(updated.memory_id, "mem-001")
            self.assertEqual(updated.version, 2)
            self.assertEqual(updated.source_slices, ["2026-11-01#p1", "2026-11-03#p1"])

            # 重新从磁盘 Vault 加载，验证持久化定位与更新真实落地
            reloaded = CoreMemoryStore(tmp)
            item = reloaded.get("mem-001")
            self.assertIsNotNone(item)
            assert item is not None
            self.assertEqual(item.version, 2)
            self.assertIn("茉莉红茶", item.content)
            self.assertEqual(len(reloaded.list_all()), 1)


if __name__ == "__main__":
    unittest.main()
