"""零依赖中文 Bigram + 英文/数字词元化、查询停用词清洗与主体/目标属性焦点分析。

复用了旧版 memory-palace-lite/memory_library/tokens.py 的 NFKC + 汉字 Bigram 思路，
并新增通用语义块（Facet）拆分与疑问属性焦点识别，用于区分“主题命中”与“目标属性命中”。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

HAN_CHAR = r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]"
CHUNKS_RE = re.compile(rf"{HAN_CHAR}+|(?:(?!{HAN_CHAR})[^\W_])+")
HAN_RUN_RE = re.compile(rf"{HAN_CHAR}+")

# 仅在解析“用户查询”时剥离的中文疑问/口语功能短语
# 注意：严禁把易充当双字实词字根的单字（如“对/校对”、“会/例会”、“中/中心”、“下/下午”）放入无边界 replace！
_QUERY_STOP_PHRASES: tuple[str, ...] = (
    "你知道吗", "还记得吗", "能告诉我", "帮我查一下", "帮我看看", "请问一下", "有没有提过",
    "有没有说过", "是否提过", "是否说过", "什么时候", "什么地方", "什么东西", "什么内容",
    "什么约定", "什么习惯", "什么情况", "是什么", "有哪些", "在哪里", "在哪儿", "怎么样",
    "告诉我", "记得吗", "有没有", "会不会", "是不是", "能不能", "请问", "关于", "目前",
    "现在", "最近", "一般", "通常", "具体", "到底", "一下", "大家", "什么", "哪些",
    "哪个", "哪里", "哪儿", "哪本", "哪家", "怎么", "多少", "几岁", "几天", "多高",
    "多大", "多重", "多久", "多长", "是否", "如何", "为何", "为什么", "是谁", "谁是",
    "以及", "或者", "还是", "方式", "东西", "地方", "时候", "定了", "时用", "家里",
    "放在", "去哪", "对什么", "需要", "一共", "吗", "呢", "呀", "啊", "吧", "的", "了", "谁",
    "之前", "后来", "之后", "最后", "然后", "并且", "已经", "其实", "里面", "上面", "下面",
    "那个", "这个", "那条", "这条", "我们", "你们", "他们", "自己", "没有", "发生了", "发生",
    "引起的", "一个", "哪款", "几个", "什么原因", "怎么处理", "叫什么", "第一个", "总共", "聊过",
    "之前提到过", "之前聊到过", "之前推荐过", "之前讨论过",
    "之前提到", "之前聊到", "之前推荐", "之前讨论",
    "提到过", "聊到过", "谈到过", "讨论过", "推荐过", "谈过",
    "提到", "聊到", "说到", "谈到", "讲到", "问到", "讨论", "当时", "那次", "那时", "上次",
    "当时推荐过", "那次推荐过", "那时推荐过", "上次推荐过",
    "当时推荐", "那次推荐", "那时推荐", "上次推荐",
    "最喜欢", "喜欢",
    "？", "?",
)
_QUERY_STOP_RE = re.compile(
    "|".join(re.escape(p) for p in sorted(_QUERY_STOP_PHRASES, key=len, reverse=True))
    # 清理口语中的“推荐”，保留“谁推荐”和“推荐算法”中的实义词。
    + r"|(?<!谁)推荐(?=的|[，,、：:\s]|$)"
    # 省略“的”时，在票价疑问前保留主体与属性的切分边界。
    + r"|(?=[机车船门]票价格是?多少)"
)

# 常见英文停用词
_EN_STOP_WORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "do", "does", "did",
    "what", "where", "when", "who", "why", "how", "which", "in", "on", "at",
    "to", "for", "of", "with", "about", "any", "has", "have", "had",
})

# 低信息量双字通用动词与虚词（用于检索权重降噪，避免仅凭“喜欢/使用”命中无关负样本）
LOW_SIGNAL_TERMS = frozenset({
    "喜欢", "偏好", "习惯", "使用", "知道", "记得", "提过", "说过", "记录",
    "信息", "情况", "方面", "问题", "相关", "内容", "主要", "平时", "经常",
    "通常", "现在", "目前", "最近", "以后", "之后", "之前", "已经", "比较",
    "最喜", "名字", "什么", "哪些", "哪里", "怎么", "多少", "是否", "时候",
    "调整", "最新", "固定", "约定了", "约定", "家里", "大家",
    "后来", "最后", "然后", "并且", "其实", "那个", "这个", "那条", "这条",
    "我们", "你们", "他们", "自己", "没有", "发生", "原因", "变化", "里面", "上面", "下面",
    "相关情况", "相关信息",
})

# 高区分度单字实体白名单（仅允许具体实体/动作单字做受控补充召回）
ENTITY_HAN_CHARS = frozenset("猫狗茶酒咖书车房票病药钱喝饮印")

# 通用数值表达检测（用于数量/金额/度量/年龄/时长问句的证据校验）
NUMERIC_EVIDENCE_RE = re.compile(r"\d+|[一二两三四五六七八九十百千万半]")

# 通用颜色词检测（用于颜色问句的属性证据校验）
COLOR_EVIDENCE_RE = re.compile(r"[蓝红绿黄黑白灰紫粉橙棕青金银]色|雾蓝|深蓝|浅蓝|米白|藏青|墨绿")

# 通用位置/容器介词或动作检测（用于“放在哪里/在哪里”问句的属性证据校验）
LOCATION_EVIDENCE_RE = re.compile(r"(定在|住在|常驻|收进|放进|放在|存进|存在|存放|位于|在[^，。]{1,10}(门|区|市|盒|箱|柜|室|馆|店|路|街|村|镇|文件夹|目录))")

# 领域无关的常见属性等价表达（如中文“分辨率”与通用度量单位“dpi/像素”、金额与“元/块/预算”）
ATTRIBUTE_EQUIVALENTS: dict[str, tuple[str, ...]] = {
    "分辨率": ("dpi", "ppi", "像素"),
    "颜色": ("色", "蓝", "红", "绿", "黄", "黑", "白", "灰", "紫", "粉", "橙"),
    "金钱": ("元", "块", "预算", "价格", "费用", "人民币"),
    "价格": ("元", "块", "钱", "费用", "门票"),
    "钱": ("元", "块", "价格", "费用", "预算"),
    "饮品": ("茶", "咖啡", "奶茶", "拿铁", "美式", "乌龙", "红茶", "绿茶", "豆浆"),
    "改喝": ("茶", "咖啡", "喝"),
    "办公": ("工作", "办公", "远程", "通勤"),
    "城市": ("杭州", "上海", "北京", "深圳", "成都", "苏州", "南京", "市", "区"),
    "存储": ("存放", "存进", "保存", "markdown", "obsidian"),
    "格式": ("markdown", "jsonl", "json", "obsidian", "文件"),
    "技术": ("python", "标准库", "框架", "后端", "前端"),
    "书单": ("书", "读", "《"),
}

# 数量/度量问句检测正则，同时抽取紧邻“多少/几”的动词与量词焦点
_QTY_INTENT_RE = re.compile(
    r"(?P<verb>[\u4e00-\u9fff])?(?P<qword>多少|几|多高|多大|多重|多久|多长)"
    r"(?:个(?=小时))?"
    r"(?P<unit>公里|千米|小时|分钟|块钱|美元|人数|个人|个月|周年|[个本天岁次人元块份张只条家位页斤克米度钱])?"
)
_COLOR_INTENT_RE = re.compile(r"(什么颜色|哪种颜色|颜色)")
_LOCATION_INTENT_RE = re.compile(r"(哪里|哪儿|哪个城市|什么地方|放在哪|去哪)")
_PERSON_INTENT_RE = re.compile(r"(谁负责|谁是|是谁|哪位|谁推荐|由谁)")

# 数量问句中的纯功能前导字（不能当作目标动作词，如“是/有/去/在/要”）
_NON_ACTION_VERBS = frozenset("是有去在要会能为的了着过还又都也就共总计约大差剩多近满")


@dataclass(frozen=True)
class QueryFacet:
    """查询中的一个连续语义块（避免一个长实体拆出多个 Bigram 淹没后面的属性块）。"""

    raw: str
    terms: tuple[str, ...]
    salient_chars: tuple[str, ...]
    is_low_signal: bool = False


@dataclass(frozen=True)
class QueryAnalysis:
    """结构化查询分析结果：区分实体主体块、目标属性块与疑问类型证据期望。"""

    query: str
    intent: str  # "QUANTITY" | "COLOR" | "LOCATION" | "PERSON" | "GENERAL"
    all_terms: tuple[str, ...]
    facets: tuple[QueryFacet, ...]
    entity_facet_indices: tuple[int, ...]
    target_facet_indices: tuple[int, ...]
    qty_focus_tokens: tuple[str, ...]  # 如“印多少本”中的 ("印", "本")、“多少钱”中的 ("钱",)
    require_numeric: bool = False


def normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(ch)
    )


def tokenize_document(text: str) -> list[str]:
    """对文档正文/标题生成可索引词元（汉字 Bigram + 英文/数字词）。"""
    tokens: list[str] = []
    for chunk in CHUNKS_RE.findall(normalize_text(text)):
        if HAN_RUN_RE.fullmatch(chunk):
            if len(chunk) == 1:
                tokens.append(chunk)
            else:
                tokens.extend(chunk[i : i + 2] for i in range(len(chunk) - 1))
        else:
            if chunk not in _EN_STOP_WORDS:
                tokens.append(chunk)
    return tokens


def extract_salient_chars(text: str) -> list[str]:
    """仅提取高区分度单字实体，用于解决中文单字实体（如“猫”↔“橘猫”、“茶”↔“红茶”）无法 Bigram 对齐的问题。"""
    chars: list[str] = []
    for ch in normalize_text(text):
        if ch in ENTITY_HAN_CHARS:
            chars.append(ch)
    return list(dict.fromkeys(chars))


def tokenize_query(query: str) -> list[str]:
    """对用户自然语言问题清洗疑问虚词后生成去重查询词元。"""
    cleaned = _QUERY_STOP_RE.sub(" ", normalize_text(query))
    raw_tokens = tokenize_document(cleaned)
    deduped = list(dict.fromkeys(raw_tokens))
    if not deduped:
        deduped = list(dict.fromkeys(tokenize_document(query)))
    return deduped


def analyze_query(query: str) -> QueryAnalysis:
    """将自然语言查询解析为语义块（Facets）、实体/属性角色与疑问意图。"""
    norm = normalize_text(query).strip()

    # 1. 识别疑问类型与数量焦点（如“印多少本”-> verb='印', unit='本'）
    intent = "GENERAL"
    qty_focus: list[str] = []
    require_numeric = False

    qty_matches = list(_QTY_INTENT_RE.finditer(norm))
    if qty_matches:
        intent = "QUANTITY"
        require_numeric = True
        for qty_match in qty_matches:
            verb = qty_match.group("verb")
            unit = qty_match.group("unit")
            if verb and verb not in _NON_ACTION_VERBS:
                qty_focus.append(verb)
            if unit:
                qty_focus.append(unit)
    elif _COLOR_INTENT_RE.search(norm):
        intent = "COLOR"
    elif _LOCATION_INTENT_RE.search(norm):
        intent = "LOCATION"
    elif _PERSON_INTENT_RE.search(norm):
        intent = "PERSON"

    # 2. 按功能停用短语切分为连续语义块（Facets），同时保留块序
    cleaned = _QUERY_STOP_RE.sub(" ", norm)

    raw_chunks = CHUNKS_RE.findall(cleaned)
    facets: list[QueryFacet] = []
    all_terms: list[str] = []

    for chunk in raw_chunks:
        if chunk in _EN_STOP_WORDS:
            continue
        # 若单字不在白名单且不是数量焦点字，跳过纯残留虚字（如“叫”、“放”可由位置意图或单字保留处理）
        c_terms = tuple(dict.fromkeys(tokenize_document(chunk)))
        c_chars = tuple(extract_salient_chars(chunk))
        if len(chunk) == 1 and HAN_RUN_RE.fullmatch(chunk):
            if chunk not in ENTITY_HAN_CHARS and chunk not in qty_focus:
                continue
        is_low = not c_chars and (chunk in LOW_SIGNAL_TERMS or all(t in LOW_SIGNAL_TERMS for t in c_terms))
        facets.append(QueryFacet(raw=chunk, terms=c_terms, salient_chars=c_chars, is_low_signal=is_low))
        for t in c_terms:
            if t not in all_terms:
                all_terms.append(t)

    # 若数量焦点含动作/量词字（如“印”、“本”、“钱”），确保作为独立目标块纳入
    existing_raws = {f.raw for f in facets}
    for tok in qty_focus:
        if tok not in existing_raws and not any(tok in f.raw for f in facets):
            facets.append(
                QueryFacet(
                    raw=tok,
                    terms=(tok,),
                    salient_chars=(tok,) if tok in ENTITY_HAN_CHARS else (),
                    is_low_signal=False,
                )
            )
            if tok not in all_terms:
                all_terms.append(tok)

    if not all_terms:
        all_terms = tokenize_query(query)

    # 3. 识别“主体块” vs “目标属性块”（仅当存在 2 个以上高信号实义块时启用）
    #    - 典型“A 的 B”（如“潮汐手册的封面/校对”、“阿岚的自行车品牌”）或“A 要/用/对 B”（如“潮汐手册要印多少本”）
    #    - 特殊语序“谁负责 A 的 B”：负责 + 校对 都是目标属性，A 是主体
    high_indices = [i for i, f in enumerate(facets) if not f.is_low_signal]
    entity_indices: list[int] = []
    target_indices: list[int] = []

    if len(high_indices) >= 2:
        if intent == "PERSON" and any(facets[i].raw in ("负责", "推荐") for i in high_indices):
            # “谁负责潮汐手册的校对？”-> 目标块包含“负责”和最后的属性块“校对”，中间的“潮汐手册”是主体
            for i in high_indices:
                if facets[i].raw in ("负责", "推荐") or i == high_indices[-1]:
                    target_indices.append(i)
                else:
                    entity_indices.append(i)
        elif facets[high_indices[0]].raw not in qty_focus:
            # 默认中文话题-评论语序：首个高信号块为主体/话题（Topic），后续高信号块为询问目标属性/谓词（Focus）
            entity_indices.append(high_indices[0])
            target_indices.extend(high_indices[1:])

    return QueryAnalysis(
        query=query.strip(),
        intent=intent,
        all_terms=tuple(all_terms),
        facets=tuple(facets),
        entity_facet_indices=tuple(entity_indices),
        target_facet_indices=tuple(target_indices),
        qty_focus_tokens=tuple(dict.fromkeys(qty_focus)),
        require_numeric=require_numeric,
    )


def estimate_tokens(text: str) -> int:
    """保守估算中英文混合文本 Token 数（中文约 1 字 ≈ 1 token，ASCII 约 4 字符 ≈ 1 token）。"""
    if not text:
        return 0
    han_count = len(re.findall(HAN_CHAR, text))
    other_count = max(0, len(text) - han_count)
    return max(1, han_count + (other_count + 3) // 4)
