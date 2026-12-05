"""记忆提取与压缩引擎：支持真实 LLM（OpenAI-Compatible）与离线确定性模式。"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from typing import Any, Protocol

from ..models import ChatMessage, MemoryItem, MessageSlice
from .prompts import EXTRACTION_SYSTEM_PROMPT


class JSONLLMProtocol(Protocol):
    def complete_json(self, system_prompt: str, user_payload: dict[str, Any], call_id: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class ExtractionOp:
    """单条记忆写入/更新决策。"""

    action: str  # "create" | "update" | "skip"
    memory_id: str | None
    dedup_key: str
    title: str
    content: str
    tags: tuple[str, ...] = ()
    source_slice: str = ""
    timestamp: str = ""


# 纯寒暄/闲聊/确认噪声模式（离线模式用于压缩过滤）
_NOISE_PATTERNS = (
    re.compile(r"^(早安|早上好|上午好|下午好|晚安|午安|你好|哈喽|嗨|在吗|嗯嗯?|好的?|行|明白|收到|了解|谢谢|多谢|哈哈+|呵呵|ok|okay)[！!。.~～…\s]*$", re.IGNORECASE),
    re.compile(r"^(今天天气|天气真|今天有点小雨|下雨了|好热|好冷|先去忙|我去吃饭|一会聊|回聊|拜拜|再见)"),
)

# 纯元话语/开场引导（仅宣布“开始记/开始做”，不含可落库的实体属性值）
_META_OPENER_PATTERNS = (
    re.compile(r"(先把|先将).{0,10}(确定的事情|已确定的|安排|要点).{0,4}(记下来|记一下|理一下)"),
    re.compile(r"^(今天|现在|接下来)开始(写|做|看|处理).{0,12}[。！!]?$"),
)

# 纯未定/待定声明（陈述“还没定/还在商量”，不应作为已定事实落库或覆盖已有事实）
_UNDECIDED_PATTERNS = (
    re.compile(r"(还没定|还未定|尚未确定|暂未确定|暂时没定|还在商量|还在讨论|待定|没确定|不确定)"),
)

# 明确更正/更新信号词
_UPDATE_MARKERS = (
    "更正", "改成", "改为", "改喝", "改用", "改到", "换成", "换到", "调整为", "调整到",
    "现在不", "不再", "已经不", "从下周起改为", "最新决定", "更新一下",
)

# 记忆主题规则（用于跨轮稳定归并与更正；不匹配预置主题的开放域事实将各自独立成条）
_TOPIC_RULES: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("pet_info", "宠物信息", ("生活", "宠物"), ("橘猫", "布偶", "柯基", "柴犬", "养了一只", "宠物", "猫粮", "小猫", "小狗")),
    ("reading_media", "阅读与影音清单", ("兴趣", "书单"), ("在读", "书单", "这本书", "读完", "推荐了《", "推荐一本", "纪录片", "播客", "小说")),
    ("travel_plan", "出行与出差计划", ("计划", "出行"), ("出差", "计划去", "打算去", "旅行", "机票", "徒步", "露营", "门票")),
    ("drink_preference", "饮品偏好", ("偏好", "饮食"), ("咖啡", "红茶", "绿茶", "乌龙", "拿铁", "美式", "奶茶", "饮料", "饮品", "手冲", "抹茶", "豆浆")),
    ("food_preference", "饮食偏好", ("偏好", "饮食"), ("忌口", "不吃", "爱吃", "最喜欢吃", "口味", "素食", "香菜", "太辣", "早餐", "晚餐")),
    ("schedule_routine", "固定日程与作息", ("日程", "习惯"), ("复盘", "例会", "每周", "作息", "睡觉", "早起", "熬夜", "日程", "固定时间")),
    ("project_convention", "项目与技术约定", ("项目", "约定"), ("项目代号", "项目约定", "技术栈", "后端约定", "知识条目", "标准库", "架构梳理", "接口", "协议", "Python", "Obsidian", "Markdown", "SQLite")),
    ("location_work", "工作与居住地点", ("事实", "地点"), ("常驻", "住在", "搬到", "远程办公", "办公室", "通勤", "居住")),
    ("contact_people", "人物与协作关系", ("人物", "关系"), ("搭档", "同事", "朋友", "队友", "导师", "一起负责")),
)

# 领域无关的通用中文事实陈述谓词与结构线索（避免窄领域白名单导致开放域事实漏记）
_FACT_CUES = (
    # 偏好与习惯
    "喜欢", "偏好", "习惯", "不吃", "忌口", "通常", "一直", "固定", "统一",
    # 决策、设定与选择
    "决定", "约定", "选", "定在", "定为", "定成", "设为", "设置为", "采用", "使用",
    "更正", "改为", "改成", "换成", "调整到", "调整为",
    # 位置、归档与容器存放
    "收进", "放进", "放在", "存进", "存在", "存放", "归档", "放到", "地点", "位置", "地址", "文件夹", "目录",
    # 分工、身份、属性与计划
    "负责", "名字叫", "养了", "常驻", "住在", "在读", "书单", "计划", "打算", "准备", "每周", "每天", "截止",
)

# 通用事实结构正则（覆盖“把X放/收/存进Y”、“X用/选Y”、“由X负责”等开放领域句式）
_GENERAL_FACT_PATTERNS = (
    re.compile(r"把.{1,20}(收进|放进|放在|存进|存在|放到|装进|留在).{1,20}"),
    re.compile(r".{2,16}的.{1,10}(选|定在|定为|用|是|由).{1,20}"),
    re.compile(r"由.{1,12}负责"),
)

# 剥离口语/元备注开场前缀（便于压缩正文与提炼干净标题）
_LEADING_FILLER_RE = re.compile(
    r"^(对了|顺便说一下|顺便提一句|补充一下|补充一条[^：:]*|补一条[^：:]*|提醒一下|麻烦记一下|帮我记住|记录一下|另外)[，,：:\s]*"
)

# 时间/场景从句前缀（仅用于标题提炼，不删正文）
_TITLE_CLAUSE_PREFIX_RE = re.compile(
    r"^(为了[^，,]{2,14}[，,]\s*|今天[^，,]{2,14}时[，,]\s*|最近[，,\s]*|平时[，,\s]*)"
)


def _is_question_only(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    if stripped.endswith(("?", "？")) and not any(m in stripped for m in _UPDATE_MARKERS):
        if len(stripped) <= 60:
            return True
    return False


def _is_noise(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) < 6:
        return True
    for pat in _NOISE_PATTERNS:
        if pat.search(stripped):
            return True
    return False


def _is_meta_or_undecided(text: str) -> bool:
    stripped = text.strip()
    for pat in _META_OPENER_PATTERNS:
        if pat.search(stripped):
            return True
    for pat in _UNDECIDED_PATTERNS:
        if pat.search(stripped):
            return True
    return False


def _build_open_domain_title_and_key(raw_content: str) -> tuple[str, str, tuple[str, ...]]:
    """为开放域事实生成干净简短标题与跨进程确定性 SHA-1 主题键。"""
    cleaned = _LEADING_FILLER_RE.sub("", raw_content.strip())
    core = _TITLE_CLAUSE_PREFIX_RE.sub("", cleaned).strip()
    # 取第一句核心陈述作为标题来源
    first_clause = re.split(r"[。！？!?；;]", core)[0].strip() or core
    compact_for_title = re.sub(r"\s+", "", first_clause)
    if len(compact_for_title) > 18:
        title = compact_for_title[:18] + "…"
    else:
        title = compact_for_title or "对话事实记录"

    norm_key = re.sub(r"[^\w\u4e00-\u9fff]+", "", first_clause).lower()[:24]
    digest = hashlib.sha1(norm_key.encode("utf-8")).hexdigest()[:10]
    return f"fact_{digest}", title, ("事实",)


def _classify_topic(text: str) -> tuple[str, str, tuple[str, ...]]:
    lowered = text.lower()
    for dedup_key, title, tags, keywords in _TOPIC_RULES:
        for kw in keywords:
            if kw.lower() in lowered:
                return dedup_key, title, tags
    return _build_open_domain_title_and_key(text)


def _compress_sentence(speaker: str, content: str) -> str:
    cleaned = re.sub(r"\s+", " ", content).strip()
    cleaned = _LEADING_FILLER_RE.sub("", cleaned).strip()
    if speaker and speaker not in cleaned[:8]:
        return f"{speaker}：{cleaned}"
    return cleaned


class MemoryExtractor:
    """记忆提取与压缩器。

    - 提供 `llm_client` 时，使用 `live_llm` 模式调用真实 OpenAI-Compatible 模型。
    - 未提供 `llm_client` 时，使用 `local_deterministic` 模式执行零依赖确定性提取与更正合并。
    """

    def __init__(self, llm_client: JSONLLMProtocol | None = None):
        self.llm_client = llm_client
        self.provider_mode = "live_llm" if llm_client is not None else "local_deterministic"

    def extract(
        self,
        msg_slice: MessageSlice,
        existing_memories: list[MemoryItem],
    ) -> list[ExtractionOp]:
        if self.llm_client is not None:
            return self._extract_via_llm(msg_slice, existing_memories)
        return self._extract_deterministic(msg_slice, existing_memories)

    def _extract_via_llm(
        self,
        msg_slice: MessageSlice,
        existing_memories: list[MemoryItem],
    ) -> list[ExtractionOp]:
        assert self.llm_client is not None
        payload = {
            "slice_id": msg_slice.slice_id,
            "day": msg_slice.day,
            "messages": [m.to_jsonl_dict() for m in msg_slice.messages],
            "existing_memories": [
                {
                    "memory_id": item.memory_id,
                    "dedup_key": item.dedup_key,
                    "title": item.title,
                    "content": item.content,
                    "updated_at": item.updated_at,
                }
                for item in existing_memories
            ],
        }
        raw = self.llm_client.complete_json(
            EXTRACTION_SYSTEM_PROMPT,
            payload,
            call_id=f"extract_{msg_slice.slice_id.replace('#', '_')}",
        )
        ops_raw = raw.get("operations")
        if not isinstance(ops_raw, list):
            raise ValueError("LLM 提取输出缺少 operations 数组")
        existing_ids = {item.memory_id for item in existing_memories}
        slice_ts = self._latest_timestamp(msg_slice)
        ops: list[ExtractionOp] = []
        for entry in ops_raw:
            if not isinstance(entry, dict):
                continue
            action = str(entry.get("action", "skip")).strip().lower()
            if action not in ("create", "update", "skip") or action == "skip":
                continue
            mem_id = entry.get("memory_id")
            if action == "update" and mem_id not in existing_ids:
                action = "create"
                mem_id = None
            title = str(entry.get("title", "")).strip()[:40]
            content = str(entry.get("content", "")).strip()[:400]
            dedup_key = str(entry.get("dedup_key", "")).strip()[:64]
            if not title or not content:
                continue
            tags_raw = entry.get("tags") or []
            tags = tuple(str(t).strip() for t in tags_raw if str(t).strip())[:5]
            ops.append(
                ExtractionOp(
                    action=action,
                    memory_id=str(mem_id) if mem_id else None,
                    dedup_key=dedup_key or f"llm_{len(ops) + 1}",
                    title=title,
                    content=content,
                    tags=tags,
                    source_slice=msg_slice.slice_id,
                    timestamp=slice_ts,
                )
            )
        return ops

    def _extract_deterministic(
        self,
        msg_slice: MessageSlice,
        existing_memories: list[MemoryItem],
    ) -> list[ExtractionOp]:
        """离线确定性压缩：去噪、过滤未定声明、支持开放域独立提取与已知主题更正合并。"""
        by_dedup: dict[str, MemoryItem] = {
            item.dedup_key: item for item in existing_memories if item.dedup_key
        }
        grouped: dict[str, dict[str, Any]] = {}

        for msg in msg_slice.messages:
            if not self._is_candidate_message(msg):
                continue
            dedup_key, title, tags = _classify_topic(msg.content)
            is_update = any(marker in msg.content for marker in _UPDATE_MARKERS)
            compressed = _compress_sentence(msg.speaker, msg.content)
            ts = msg.timestamp or (f"{msg_slice.day}T00:00:00+08:00" if msg_slice.day != "unknown-date" else "")

            slot = grouped.get(dedup_key)
            if slot is None:
                grouped[dedup_key] = {
                    "title": title,
                    "tags": list(tags),
                    "facts": [compressed],
                    "is_update": is_update,
                    "timestamp": ts,
                }
            else:
                if is_update:
                    slot["facts"] = [compressed]
                    slot["is_update"] = True
                elif compressed not in slot["facts"]:
                    slot["facts"].append(compressed)
                if ts:
                    slot["timestamp"] = ts

        ops: list[ExtractionOp] = []
        default_ts = self._latest_timestamp(msg_slice)
        for dedup_key, slot in grouped.items():
            facts = slot["facts"]
            combined_content = "；".join(facts)
            existing = by_dedup.get(dedup_key)
            if existing is not None:
                if combined_content == existing.content or combined_content in existing.content:
                    continue
                if slot["is_update"]:
                    new_content = f"最新更新：{combined_content}"
                else:
                    new_content = f"{existing.content}；{combined_content}"
                ops.append(
                    ExtractionOp(
                        action="update",
                        memory_id=existing.memory_id,
                        dedup_key=dedup_key,
                        title=existing.title,
                        content=new_content[:400],
                        tags=tuple(dict.fromkeys([*existing.tags, *slot["tags"]])),
                        source_slice=msg_slice.slice_id,
                        timestamp=slot["timestamp"] or default_ts,
                    )
                )
            else:
                ops.append(
                    ExtractionOp(
                        action="create",
                        memory_id=None,
                        dedup_key=dedup_key,
                        title=slot["title"],
                        content=combined_content[:400],
                        tags=tuple(slot["tags"]),
                        source_slice=msg_slice.slice_id,
                        timestamp=slot["timestamp"] or default_ts,
                    )
                )
        return ops

    def _is_candidate_message(self, msg: ChatMessage) -> bool:
        content = msg.content.strip()
        if _is_noise(content) or _is_question_only(content) or _is_meta_or_undecided(content):
            return False
        # 过滤对方纯附和、复述确认与社交夸奖，避免复述覆盖或污染主事实
        if re.match(r"^(好的|收到|明白|没问题|已记录|已同步|我记下|了解|哈喽|嗨)[，,！!。\s]", content):
            return False
        if any(
            ack in content
            for ack in ("已记录", "已同步到", "帮你记", "帮您记", "我记下", "听起来好可爱", "确实很自由", "经典好书", "分工很清晰")
        ):
            return False
        if any(cue in content for cue in _FACT_CUES):
            return True
        if any(pat.search(content) for pat in _GENERAL_FACT_PATTERNS):
            return True
        lowered = content.lower()
        for _, _, _, keywords in _TOPIC_RULES:
            if any(kw.lower() in lowered for kw in keywords) and len(content) >= 12:
                return True
        return False

    @staticmethod
    def _latest_timestamp(msg_slice: MessageSlice) -> str:
        for msg in reversed(msg_slice.messages):
            if msg.timestamp:
                return msg.timestamp
        if msg_slice.day and msg_slice.day != "unknown-date":
            return f"{msg_slice.day}T23:59:59+08:00"
        return "2026-12-02T00:00:00+08:00"
