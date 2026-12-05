"""Obsidian Markdown 存储实现：以独立记忆条目为单元，支持按 ID 定位与原地更新。"""

from __future__ import annotations

import json
from pathlib import Path
import re

from ..models import MemoryItem

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _validate_memory_id(memory_id: str) -> str:
    if not _ID_RE.fullmatch(memory_id):
        raise ValueError(f"非法 memory_id: {memory_id!r}")
    return memory_id


def _render_frontmatter(data: dict[str, object]) -> str:
    lines = ["---"]
    for key, value in data.items():
        # 使用合法 JSON 标量/数组（同时是严格 YAML 1.2 子集），避免转义与解析歧义
        lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    lines.append("---")
    return "\n".join(lines)


def _parse_frontmatter(raw_text: str) -> tuple[dict[str, object], str]:
    lines = raw_text.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        raise ValueError("Markdown 缺少 YAML Frontmatter 起始标记")
    end_idx = -1
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx < 0:
        raise ValueError("Markdown 缺少 YAML Frontmatter 结束标记")

    meta: dict[str, object] = {}
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in line:
            raise ValueError(f"Frontmatter 行格式无效: {line!r}")
        k, v = line.split(":", 1)
        key = k.strip()
        val_str = v.strip()
        try:
            meta[key] = json.loads(val_str)
        except ValueError:
            meta[key] = val_str
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return meta, body


def _extract_body_content(body: str) -> str:
    """从 Markdown 正文中剥离一级标题与末尾元信息段，还原独立记忆正文。"""
    lines = body.splitlines()
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx < len(lines) and lines[idx].startswith("# "):
        idx += 1
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    content_lines: list[str] = []
    for line in lines[idx:]:
        if line.strip() == "## 来源切片":
            break
        content_lines.append(line)
    return "\n".join(content_lines).strip()


class ObsidianVaultStorage:
    """Obsidian Markdown 存储层。

    目录结构：
      <vault_dir>/
        Index.md
        memories/
          <memory_id>.md
    """

    def __init__(self, vault_dir: str | Path):
        self.vault_dir = Path(vault_dir)
        self.memories_dir = self.vault_dir / "memories"
        self.index_path = self.vault_dir / "Index.md"

    def ensure_dirs(self) -> None:
        self.memories_dir.mkdir(parents=True, exist_ok=True)

    def item_path(self, memory_id: str) -> Path:
        safe_id = _validate_memory_id(memory_id)
        return self.memories_dir / f"{safe_id}.md"

    def render_item_markdown(self, item: MemoryItem) -> str:
        _validate_memory_id(item.memory_id)
        frontmatter = _render_frontmatter(
            {
                "memory_id": item.memory_id,
                "title": item.title,
                "updated_at": item.updated_at,
                "version": item.version,
                "dedup_key": item.dedup_key,
                "tags": list(item.tags),
                "source_slices": list(item.source_slices),
            }
        )
        source_block = (
            "\n".join(f"- `{s}`" for s in item.source_slices)
            if item.source_slices
            else "- （无记录）"
        )
        return (
            f"{frontmatter}\n\n"
            f"# {item.title}\n\n"
            f"{item.content.strip()}\n\n"
            f"## 来源切片\n\n"
            f"{source_block}\n"
        )

    def save_item(self, item: MemoryItem) -> Path:
        self.ensure_dirs()
        target = self.item_path(item.memory_id)
        target.write_text(self.render_item_markdown(item), encoding="utf-8")
        return target

    def load_item(self, memory_id: str) -> MemoryItem | None:
        path = self.item_path(memory_id)
        if not path.is_file():
            return None
        return self._parse_file(path)

    def load_all(self) -> list[MemoryItem]:
        if not self.memories_dir.is_dir():
            return []
        items: list[MemoryItem] = []
        for path in sorted(self.memories_dir.glob("*.md")):
            items.append(self._parse_file(path))
        return items

    def delete_item(self, memory_id: str) -> bool:
        path = self.item_path(memory_id)
        if path.is_file():
            path.unlink()
            return True
        return False

    def write_index(self, items: list[MemoryItem]) -> Path:
        self.ensure_dirs()
        lines = [
            "---",
            'title: "Memory Palace 核心记忆索引"',
            f"memory_count: {len(items)}",
            "---",
            "",
            "# Memory Palace 核心记忆库索引",
            "",
            f"当前共有 **{len(items)}** 条独立记忆条目（每条可按 `memory_id` 精确定位与更新）。",
            "",
            "| ID | 标题 | 更新时间 | 版本 | 标签 |",
            "| --- | --- | --- | ---: | --- |",
        ]
        for item in sorted(items, key=lambda x: x.memory_id):
            wiki_link = f"[[memories/{item.memory_id}\\|{item.title}]]"
            tags_str = ", ".join(f"`{t}`" for t in item.tags) if item.tags else "-"
            lines.append(
                f"| `{item.memory_id}` | {wiki_link} | `{item.updated_at}` | v{item.version} | {tags_str} |"
            )
        lines.append("")
        self.index_path.write_text("\n".join(lines), encoding="utf-8")
        return self.index_path

    def _parse_file(self, path: Path) -> MemoryItem:
        raw = path.read_text(encoding="utf-8")
        meta, body = _parse_frontmatter(raw)
        memory_id = str(meta.get("memory_id") or path.stem)
        title = str(meta.get("title") or memory_id)
        updated_at = str(meta.get("updated_at") or "")
        version = int(meta.get("version") or 1)
        dedup_key = str(meta.get("dedup_key") or "")
        tags_raw = meta.get("tags")
        tags = [str(t) for t in tags_raw] if isinstance(tags_raw, list) else []
        slices_raw = meta.get("source_slices")
        source_slices = [str(s) for s in slices_raw] if isinstance(slices_raw, list) else []
        content = _extract_body_content(body)
        return MemoryItem(
            memory_id=memory_id,
            title=title,
            updated_at=updated_at,
            content=content,
            tags=tags,
            source_slices=source_slices,
            version=version,
            dedup_key=dedup_key,
        )
