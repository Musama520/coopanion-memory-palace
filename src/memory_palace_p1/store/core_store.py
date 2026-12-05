"""核心记忆库：独立条目管理、按 ID 精确定位更新与 Obsidian Markdown 同步。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re

from ..extraction.extractor import ExtractionOp
from ..models import MemoryItem
from ..storage.obsidian import ObsidianVaultStorage

_SEQ_RE = re.compile(r"^mem-(\d+)$")


def _now_iso() -> str:
    return datetime.now(timezone(offset=__import__("datetime").timedelta(hours=8))).isoformat(timespec="seconds")


class CoreMemoryStore:
    """以 Obsidian Markdown 独立记忆条目为事实载体的轻量核心记忆库。"""

    def __init__(self, vault_dir: str | Path):
        self.storage = ObsidianVaultStorage(vault_dir)
        self._items: dict[str, MemoryItem] = {}
        self._by_dedup: dict[str, str] = {}
        self.reload()

    def reload(self) -> None:
        self._items.clear()
        self._by_dedup.clear()
        for item in self.storage.load_all():
            self._items[item.memory_id] = item
            if item.dedup_key:
                self._by_dedup[item.dedup_key] = item.memory_id

    def _next_id(self) -> str:
        max_num = 0
        for mid in self._items:
            m = _SEQ_RE.match(mid)
            if m:
                max_num = max(max_num, int(m.group(1)))
        return f"mem-{max_num + 1:03d}"

    def list_all(self) -> list[MemoryItem]:
        return [self._items[k] for k in sorted(self._items)]

    def get(self, memory_id: str) -> MemoryItem | None:
        return self._items.get(memory_id)

    def find_by_dedup_key(self, dedup_key: str) -> MemoryItem | None:
        mid = self._by_dedup.get(dedup_key)
        return self._items.get(mid) if mid else None

    def create(
        self,
        *,
        title: str,
        content: str,
        updated_at: str | None = None,
        tags: list[str] | tuple[str, ...] = (),
        source_slices: list[str] | tuple[str, ...] = (),
        dedup_key: str = "",
        memory_id: str | None = None,
    ) -> MemoryItem:
        mid = memory_id or self._next_id()
        if mid in self._items:
            raise ValueError(f"memory_id 已存在: {mid}")
        item = MemoryItem(
            memory_id=mid,
            title=title.strip(),
            updated_at=updated_at or _now_iso(),
            content=content.strip(),
            tags=list(dict.fromkeys(t.strip() for t in tags if t.strip())),
            source_slices=list(dict.fromkeys(s.strip() for s in source_slices if s.strip())),
            version=1,
            dedup_key=dedup_key.strip(),
        )
        self._items[mid] = item
        if item.dedup_key:
            self._by_dedup[item.dedup_key] = mid
        self.storage.save_item(item)
        self.storage.write_index(self.list_all())
        return item

    def update(
        self,
        memory_id: str,
        *,
        title: str | None = None,
        content: str | None = None,
        updated_at: str | None = None,
        tags: list[str] | tuple[str, ...] | None = None,
        add_source_slice: str | None = None,
        dedup_key: str | None = None,
    ) -> MemoryItem:
        existing = self._items.get(memory_id)
        if existing is None:
            raise KeyError(f"未找到记忆条目: {memory_id}")
        old_dedup = existing.dedup_key
        new_slices = list(existing.source_slices)
        if add_source_slice and add_source_slice not in new_slices:
            new_slices.append(add_source_slice)
        new_tags = (
            list(dict.fromkeys(t.strip() for t in tags if t.strip()))
            if tags is not None
            else list(existing.tags)
        )
        updated = MemoryItem(
            memory_id=existing.memory_id,
            title=(title.strip() if title is not None else existing.title),
            updated_at=updated_at or _now_iso(),
            content=(content.strip() if content is not None else existing.content),
            tags=new_tags,
            source_slices=new_slices,
            version=existing.version + 1,
            dedup_key=(dedup_key.strip() if dedup_key is not None else existing.dedup_key),
        )
        self._items[memory_id] = updated
        if old_dedup and old_dedup != updated.dedup_key and self._by_dedup.get(old_dedup) == memory_id:
            self._by_dedup.pop(old_dedup, None)
        if updated.dedup_key:
            self._by_dedup[updated.dedup_key] = memory_id
        self.storage.save_item(updated)
        self.storage.write_index(self.list_all())
        return updated

    def apply_operation(self, op: ExtractionOp) -> dict[str, object]:
        """应用单条记忆提取决策（支持按 ID 或 dedup_key 定位更新）。"""
        if op.action == "skip":
            return {"action": "skip", "memory_id": op.memory_id}
        target_id = op.memory_id
        if target_id is None and op.dedup_key:
            found = self.find_by_dedup_key(op.dedup_key)
            if found is not None:
                target_id = found.memory_id

        if target_id and target_id in self._items:
            item = self.update(
                target_id,
                title=op.title,
                content=op.content,
                updated_at=op.timestamp or _now_iso(),
                tags=op.tags,
                add_source_slice=op.source_slice,
                dedup_key=op.dedup_key,
            )
            return {
                "action": "updated",
                "memory_id": item.memory_id,
                "version": item.version,
                "title": item.title,
            }

        item = self.create(
            title=op.title,
            content=op.content,
            updated_at=op.timestamp or _now_iso(),
            tags=op.tags,
            source_slices=[op.source_slice] if op.source_slice else [],
            dedup_key=op.dedup_key,
        )
        return {
            "action": "created",
            "memory_id": item.memory_id,
            "version": item.version,
            "title": item.title,
        }
