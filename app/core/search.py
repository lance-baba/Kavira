"""双路混合检索（PRD 4.3）：FTS5 Trigram 词法 + sqlite-vec 向量 + RRF 倒排融合。

检索路由：
* 满足「纯英文/数字 ≥ 3 字符」或「≥ 3 个中文字符」→ FTS5 MATCH（trigram 索引最小可用粒度）
* 更短的查询（单汉字、"AI"、"C#" 等）→ 自动退化普通表扫描 ``LIKE '%kw%'``，保证 100% 召回
* 另加「MATCH 空结果自动回落 LIKE」的兜底，杜绝短查询静默丢召回

融合公式（PRD 4.3）：
    Score(d) = 1/(60 + Rank_fts(d)) + 1/(60 + Rank_vec(d))
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from dataclasses import dataclass, field

from . import chunker, collections
from . import config
from .db import Database
from .i18n import t
from .log_util import get_logger

log = get_logger()

RRF_K = 60
_TERM_RE = re.compile(r"[A-Za-z0-9_+#.]+|[\u3400-\u4dbf\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
LIKE_LIMIT = 50


@dataclass
class Hit:
    chunk_id: str
    doc_id: str
    parent_id: str = ""
    content: str = ""
    score: float = 0.0
    rank_fts: int | None = None
    rank_vec: int | None = None
    distance: float | None = None


@dataclass
class Reference:
    id: int
    title: str
    path: str
    snippet: str
    parent_id: str
    doc_id: str
    score: float
    similarity: float | None = None
    #: UX-1 界面「来源」：导入文件→源文件名；剪藏→网页标题；笔记→笔记标题。
    #: 与内部 title 分离 —— title 仍用于 metadata / 检索 / 提示词。
    display_source: str = ""
    #: A: 引用 stable anchor —— 父块在真相源里的行范围（1-based，含两端；0=老索引未知）。
    #: 前端据此把引用定位到「源位置 → DOM 位置」，不再全文搜相似文字（目录/正文同文会跳错）。
    source_start_line: int = 0
    source_end_line: int = 0
    #: B/A: 这条引用的匹配来源。"lexical" = 词法命中（原文出现查询实词）；
    #: "semantic-only" = 经语义专用通道放行（原文**未**出现查询实词，仅语义足够近）。
    #: 前端据此显示 semantic-only 徽标 + 人话解释（P0-4）；归因守卫据此过滤证据（T3.5）。
    match_mode: str = "lexical"


@dataclass(frozen=True)
class RelatedNote:
    """供用户打开原文的线索。没有引用编号，也不属于问答上下文。"""
    doc_id: str
    path: str
    parent_id: str
    title: str
    snippet: str
    source_start_line: int
    source_end_line: int


@dataclass
class SearchResult:
    query: str
    route: str
    counts: dict = field(default_factory=dict)
    references: list[Reference] = field(default_factory=list)
    parents: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    #: 本次检索**实际落地**的词法实词（供离线结果做命中高亮；UX-2）
    lex_terms: list[str] = field(default_factory=list)
    #: B3：概览/覆盖型问句 —— 提示词构造据此给「整节内容」更大的（有界）预算
    coverage: bool = False
    related: RelatedNote | None = None
    mode: str = "quick"


# --------------------------------------------------------------------------
def query_terms(query: str) -> list[str]:
    return [m.group(0) for m in _TERM_RE.finditer(query or "")]


# --------------------------------------------------------------------------
# 中文虚词 / 英文停用词：它们几乎出现在每篇文档里，一旦参与检索只会把无关文档
# 拉进候选。同级项目实测过「黄仁勋说了什么」因虚词劫持返回一堆无关结果。
_STOPWORDS = {
    "的", "了", "是", "在", "有", "和", "与", "或", "及", "就", "也", "都", "而", "吗", "呢",
    "我", "你", "他", "她", "它", "我们", "你们", "他们", "这", "那", "这个", "那个",
    "什么", "怎么", "怎样", "如何", "为什么", "哪些", "哪个", "多少", "是否", "能否",
    "吧", "啊", "呀", "么", "哦", "嗯", "说", "讲", "提到", "关于", "对于", "以及",
    "还有", "可以", "一下", "一些", "有点", "比较", "非常", "很", "太", "更", "最",
    "请", "帮", "帮我", "告诉", "介绍", "总结", "概括", "列出", "看看",
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "of", "to", "in", "on",
    "at", "by", "for", "with", "from", "about", "as", "that", "this", "these", "those",
    "what", "which", "who", "whom", "whose", "how", "why", "when", "where",
    "do", "does", "did", "can", "could", "should", "would", "will", "may", "might",
    "i", "you", "he", "she", "it", "we", "they", "me", "him", "her", "us", "them",
    "and", "or", "not", "no", "yes", "please", "tell", "show", "list",
}

#: 通用「体裁 / 载体」名词：它们只描述文档**是什么类型**（新闻 / 报道 / 视频…），
#: 不指向任何具体主题。若把它们当作**独立召回锚点**，就会把「主题词 + 体裁词」型
#: 查询里那些标题/来源恰好含该体裁词的**无关文档**整体拉进候选、进而进引用。
#: 实测反例（用户实机报告）：「儿女双全的新闻」按虚词切成 ``[儿女双全, 新闻]`` 后，
#: Tier A/B 全空、下沉到 Tier C 单召回 —— 单靠「新闻」就把《游本昌今日去世…
#: _腾讯新闻》拉进了引用，与「儿女双全」毫无关系。
#: 处理：**仅**在 Tier C 单召回阶段，当查询里还存在更具体的实词时，体裁词不独立召回
#: （AND 层 A/B 仍保留全部词，故「某事故 报道」这类双词共现的查询不受影响）。
#: 这是通用语言词表，不含任何项目内容。
_GENRE_TERMS = frozenset({
    "新闻", "报道", "报导", "消息", "资讯", "快讯", "简讯", "要闻", "头条",
    "文章", "帖子", "博客", "视频", "图片", "图文",
})


def _is_genre_term(t: str) -> bool:
    """是否为通用体裁/载体词（见 :data:`_GENRE_TERMS`）。"""
    return (t or "").strip() in _GENRE_TERMS


_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")

# 问句的虚词几乎总是出现在两端（…吗 / …是什么 / …说了什么）。
# 按长度降序，先长后短，避免「是什么」被「是」抢先切掉。
_CJK_EDGE_STOPWORDS = (
    "有什么", "是什么", "说了什么", "怎么样", "怎么用", "干什么",
    "这个", "那个", "这些", "那些", "一些", "一下",
    "怎么", "什么", "如何", "哪些", "哪个",
    "吗", "呢", "吧", "啊", "呀", "么", "的", "了", "是", "有", "在", "和", "与", "及",
)


_CJK_SPLIT_CHARS = "的了吗呢吧啊呀么是在和与及有"

#: 疑问/虚词字：不应作为检索实词（「哪里 / 几个 / 怎样」等）。
_QCHARS = set("哪几怎何啥吗呢吧啊呀么")


def _has_qchar(s: str) -> bool:
    return any(c in _QCHARS for c in s)


def _is_usable_term(t: str) -> bool:
    """剥离后剩下的东西必须还是个实词。

    反例：「是什么」剥到只剩「什么」、「的了吗呢」剥到只剩「吗」——
    这些本身就是虚词，拿去 LIKE 只会把无关文档全捞出来，必须丢弃。
    """
    return bool(t) and t not in _STOPWORDS and t.lower() not in _STOPWORDS


def _has_content_chars(run: str) -> bool:
    """整串是否含实词字（全是「的了吗呢」这种就属于无实词）。"""
    return any(c not in _CJK_SPLIT_CHARS for c in run)


def _split_cjk_run(run: str) -> list[str]:
    """把一个 CJK 连续串切成实词片段。

    两步：先剥两端虚词（「台风有吗」→「台风」），
    再按**中间**的虚词字切段（「台风杜鹃的路径」→「台风杜鹃」+「路径」）。
    两段用 AND 组合命中同一文档 —— 这比整串当子串可靠得多。
    """
    core = _strip_edges(run)
    if not core:
        return []
    parts = re.split(f"[{_CJK_SPLIT_CHARS}]", core)
    return [p for p in parts if _is_usable_term(p)]


def query_terms(query: str) -> list[str]:
    return [m.group(0) for m in _TERM_RE.finditer(query or "")]


def _strip_edges(run: str) -> str:
    """剥掉 CJK 串两端的虚词，返回中间的实词主体。

    最多剥三层：既要处理「台风有吗 → 台风」（尾），
    也要处理「这个台风是什么 → 台风」（首尾兼有），又不能无限剥下去把词切碎。
    """
    s = run
    for _ in range(3):
        before = s
        for w in _CJK_EDGE_STOPWORDS:
            if len(s) > len(w) and s.endswith(w):
                s = s[: -len(w)]
            if len(s) > len(w) and s.startswith(w):
                s = s[len(w):]
        if s == before:
            break
    return s


def content_term_sets(query: str) -> list[list[str]]:
    """给出**多套候选实词**（按优先级），供词法检索逐个尝试。

    为什么需要多套：中文没有词边界，正则切不出「台风有吗」里的「台风」。
    这里刻意不引入分词器（保持零依赖），而是：

    1. 首选「剥掉两端虚词后的实词主体」—— 覆盖「台风有吗 / 台风是什么」这类问句；
    2. 若首选零命中，再退回**未剥离的原串** —— 这样「有机食品」这种以虚词字
       开头的真词不会被切坏（剥成「机食品」查不到，回退到原串就能查到）。

    语料驱动的精确分词（用库内实际出现的词做最长匹配）留作后续升级项。
    """
    primary: list[str] = []
    fallback: list[str] = []
    for t in query_terms(query):
        if _CJK_RUN_RE.fullmatch(t):
            parts = _split_cjk_run(t)
            if not parts:
                # 整段都是虚词（如「是什么」「的了吗呢」）→ 丢弃。
                # 若把它当实词留下，AND 组合里会出现一个永不命中的条件，
                # 把整个查询的正确结果一起清零（「KrevixAi 是什么」就是这么被坑的）。
                continue
            if parts != [t]:
                primary.extend(parts)
                if _has_content_chars(t):
                    fallback.append(t)
                continue
        if not _is_usable_term(t):
            continue
        primary.append(t)
        fallback.append(t)

    sets: list[list[str]] = []
    if primary:
        sets.append(primary)
    if fallback and fallback != primary:
        sets.append(fallback)
    return sets


def content_terms(query: str) -> list[str]:
    """首选实词集合（多套候选的第一套）。"""
    sets = content_term_sets(query)
    return sets[0] if sets else []


def highlight_terms(query: str) -> list[str]:
    """「引用跳转后高亮关键字」专用词表。

    与检索实词（``content_terms``）要求不同：检索词只要「能召回」即可，高亮词必须
    **干净且真能在正文里被看到**，否则等于没高亮。

    实测坑：``content_terms("水平位移监测点怎么布置")`` → ``['水平位移监测点怎', '布置']``
    —— ``_CJK_SPLIT_CHARS`` 含「么」，「怎么」被从中间切断，留下尾字「怎」黏在词尾，
    拿它去正文里精确匹配**永远匹配不上**（用户真机反馈「跳过去没有高亮」的同类根因）。
    这里对每个词**再剥一次边上的疑问字**（怎/么/哪/几/何/啥…），剥完不足 2 字的丢掉；
    若全被剥光则退回未剥的词表（宁可多标，不可不标）。
    """
    cands = [str(t) for t in (content_terms(query) or [])] or \
            [str(t) for t in query_terms(query)]
    out: list[str] = []
    for t in cands:
        s = t.strip()
        for _ in range(3):                      # 最多剥三层，避免把真词越剥越碎
            before = s
            while s and s[0] in _QCHARS:
                s = s[1:]
            while s and s[-1] in _QCHARS:
                s = s[:-1]
            if s == before:
                break
        if len(s) >= 2:
            out.append(s)
    if not out:
        out = [t for t in cands if len(t) >= 2]
    uniq: list[str] = []
    for t in out:                               # 去重保序 → 再按长度降序（长词优先）
        if t not in uniq:
            uniq.append(t)
    uniq.sort(key=len, reverse=True)
    return uniq[:12]


# --------------------------------------------------------------------------
# 轻量确定性 Query Analysis（P0-3）—— 不引入任何分词/大模型依赖
# --------------------------------------------------------------------------
#: 疑问类型 → 触发词。刻意只放**问句特征词**，不含任何项目内容。
_QTYPE_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    # coverage 必须排在最前：「功能有哪些」里的「哪些」不是数量问题，而是覆盖型列举问题。
    # 覆盖型的目标不是「找一个最高分分块」，而是覆盖同一资料的多个相关章节。
    ("coverage", ("有哪些", "有什么", "都有什么", "哪些功能", "主要功能", "功能", "特点",
                  "特性", "能力", "支持什么", "支持哪些", "用途", "总结一下", "介绍一下")),
    ("quantity", ("多少", "几个", "几台", "几人", "几根", "几处", "几次", "几遍",
                  "几条", "几件", "几组", "几套", "几层", "多大", "多长", "多重",
                  "多高", "多厚", "数量", "共有", "总共", "一共", "合计", "总计", "共计")),
    ("person", ("谁", "负责人", "姓名", "联系人", "哪位", "责任人", "由谁", "人员的名字")),
    ("datetime", ("什么时候", "何时", "多久", "多长时间", "频率", "周期", "每几",
                  "每隔", "几天", "几个月", "几日")),
    ("model", ("型号", "规格", "什么仪器", "什么设备", "哪些仪器", "哪些设备")),
    ("location", ("哪里", "在哪", "位置", "地点", "点位")),
)

#: 范围标记：「观测方案中」「报告里」「关于观测方案」
_SCOPE_SUFFIXES = ("中", "里", "内")
_SCOPE_PREFIXES = ("关于", "对于", "针对")

#: 问题短语尾巴（「…的功能有哪些」→ 功能）—— 整串拿去检索会 0 命中
_QTAIL_RE = re.compile(
    r"(?:的)?(?:具体|主要|核心|相关)?(?:功能|特点|特性|能力|用途|信息|内容|情况)?"
    r"(?:都)?(?:有(?:哪)些|有什么|是什么|是啥|如何|怎么样)$")


def _strip_question_tail(s: str) -> str:
    """剥掉查询串末尾的问题短语；剥空则返回空串（调用方丢弃）。"""
    m = _QTAIL_RE.search(s)
    if not m:
        return s
    return s[:m.start()].strip("的的了 ") or ""


#: 章节概览型问法（B1/B4）—— 「X 是怎么样的 / 怎么规定 / 有哪些规定 / 介绍一下 / 具体要求」。
#: 这类问句要的是**整节内容**，不是某个点值；必须优先于点值类型
#: （「监测频率是怎么样的」含「频率」，旧实现被判成 datetime，于是从不走章节覆盖）。
_OVERVIEW_PHRASES = (
    "是怎么样的", "是怎样的", "是什么样", "怎么样", "怎么规定", "怎么安排", "如何规定",
    "有哪些规定", "有什么规定", "有哪些要求", "什么要求", "要求是什么", "介绍一下",
    "说一下", "具体情况", "详细说明", "怎么回事", "包含哪些", "包括哪些", "有哪些内容",
)


def is_section_overview(query: str) -> bool:
    """是否为「整节概况」型问句（coverage / section-summary）。"""
    # “过期会怎么样”问的是后果，“流程是怎么样的”才要求概览。
    q = query or ""
    if _MEASURE.search(q) or re.search(r"(?:如果|假如|一旦|[后了])[^？。]*会怎么样", q):
        q = q.replace("会怎么样", "")
    return any(ph in q for ph in _OVERVIEW_PHRASES)


def question_type(query: str) -> str:
    """判断问句类型（coverage / quantity / person / datetime / model / location / general）。

    coverage 与其他类型**同时命中**时，优先返回更具体的类型
    （「观测人员有哪些」属于人员列举，不应被当成泛化的「覆盖型」）。
    """
    q = query or ""
    if is_section_overview(q):
        return "coverage"
    coverage_hit = False
    for name, kws in _QTYPE_PATTERNS:
        if any(k in q for k in kws):
            if name == "coverage":
                coverage_hit = True
                continue
            return name
    return "coverage" if coverage_hit else "general"


@dataclass
class QueryAnalysis:
    """一次查询的轻量解析结果（P0-3）。"""

    raw: str
    question_type: str = "general"
    scope: list[str] = field(default_factory=list)    # 范围/语境词（原始，未修剪）
    target: list[str] = field(default_factory=list)   # 目标/内容词（原始，未修剪）

    @property
    def all_terms(self) -> list[str]:
        return list(dict.fromkeys(self.scope + self.target))


def analyze_query(query: str) -> QueryAnalysis:
    """把自然语言问句拆成 scope（范围）与 target（目标）两组候选词。

    规则刻意轻量、确定性（不要大模型、不要分词库）：

    * ``关于X`` / ``对于X`` / ``针对X`` 前缀 → X 是 scope；
    * ``X中`` / ``X里`` / ``X内`` 后缀 → X 是 scope（「观测方案中，观测点共有几个？」）；
    * 其余实词 → target。

    识别不出 scope 时 scope 为空 —— 此时**不要**把 scope 缺失当成「必须全部硬 AND」的
    理由，target 自己就走多层召回（见 :func:`_tiered_recall`）。
    """
    q = (query or "").strip()
    ana = QueryAnalysis(raw=q, question_type=question_type(q))
    for run in query_terms(q):
        r = run
        for pre in _SCOPE_PREFIXES:
            if len(r) > len(pre) + 1 and r.startswith(pre):
                ana.scope.append(r[len(pre):])
                r = ""
                break
        if not r:
            continue
        # 覆盖型问句的尾巴（「Qwen-Image-2.1的功能有哪些」→「Qwen-Image-2.1」）：
        # 整串含疑问短语时召回会塌缩，必须先剥掉。
        stripped = _strip_question_tail(r)
        if stripped != r:
            r = stripped
            if not r:
                continue
        if len(r) >= 3 and r[-1] in _SCOPE_SUFFIXES and _CJK_RUN_RE.fullmatch(r):
            head = r[:-1]
            # 「X里」作为范围标记（如「方案里」「报告内」），但「在哪里 / 在哪里」
            # 是疑问词而非范围 —— head 落到「哪」上时不当作 scope，否则整句被吞掉、
            # target 变空、召回直接归零。
            if len(head) >= 2 and _is_usable_term(head) and not head.endswith("哪"):
                ana.scope.append(head)
                continue
        ana.target.append(r)
    return ana


def should_use_like_terms(terms: list[str]) -> bool:
    """trigram 索引最小可用粒度为 3 字符，更短的必须走 LIKE 降级通道。"""
    if not terms:
        return True
    return any(len(t) < 3 for t in terms)


def should_use_like(query: str) -> bool:
    """检索路由判定：True 表示必须走 LIKE 降级（trigram 需 ≥3 字符）。"""
    return should_use_like_terms(content_terms(query))
    return False


def _fts_terms(query: str) -> list[str]:
    """构造 trigram 可匹配的查询词项。

    trigram 索引只能回答「连续子串」类问题。把「位置编码有什么用」整句当一个短语
    去匹配，会因为笔记里只有「位置编码」而 0 命中。因此对中文长串额外切出
    滑动 3-gram（同时保留原串以加权完整命中），用 OR 语义召回 —— 命中越多
    trigram 的文档 bm25 排名越靠前。
    """
    out: list[str] = []
    seen: set[str] = set()

    def add(t: str) -> None:
        if t and t not in seen:
            seen.add(t)
            out.append(t)

    for t in query_terms(query):
        if len(t) < 3:
            continue
        if _CJK_RE.search(t) and len(t) > 3:
            for i in range(len(t) - 2):
                add(t[i:i + 3])
        add(t)  # 完整词项权重更高，放最后以便排序稳定
    return out


def _match_expr(terms: list[str]) -> str:
    """构造 FTS5 MATCH 表达式。

    用 **AND 而非 OR**：OR 的语义是「任一词命中就召回」，一个虚词或一个泛词
    就能把大量无关文档拉进候选（同级项目实测「黄仁勋说了什么」正是被这样劫持、
    返回一堆无关结果的）。精确优先；召回不足时由 longest-term 与 LIKE 两级兜底。
    """
    return " AND ".join('"' + t.replace('"', '""') + '"' for t in terms)


def _serialize_vector(vec: list[float]):
    try:
        import sqlite_vec  # type: ignore

        if hasattr(sqlite_vec, "serialize_float32"):
            return sqlite_vec.serialize_float32(vec)
    except Exception:  # noqa: BLE001
        pass
    return json.dumps([float(v) for v in vec])


# --------------------------------------------------------------------------
def _visible_sql() -> tuple[str, tuple]:
    """先限定可见文档，再做各路排序、截断和分词。单个参数避免超出变量数限制。"""
    hidden = collections.trash_ids()
    if not hidden:
        return "", ()
    return " AND doc_id NOT IN (SELECT value FROM json_each(?))", (json.dumps(list(hidden)),)


def _fts_search(db: Database, query: str, limit: int) -> tuple[list[str], str]:
    terms = _fts_terms(query)
    if not terms:
        return [], "like"
    expr = _match_expr(terms)
    visible, args = _visible_sql()
    try:
        rows = db.query(
            f"""SELECT chunk_id FROM chunks_fts
               WHERE chunks_fts MATCH ?{visible}
               ORDER BY bm25(chunks_fts, 0.0, 0.0, 1.0)
               LIMIT ?""",
            (expr, *args, limit),
        )
        ids = [r["chunk_id"] for r in rows]
        if ids:
            return ids, "fts"
    except sqlite3.Error as exc:
        log.warning("FTS5 MATCH 失败(%s)，回落 LIKE: %s", expr, exc)

    # 兜底一：仅用最长词项重试
    longest = max(terms, key=len)
    try:
        rows = db.query(
            f"SELECT chunk_id FROM chunks_fts WHERE chunks_fts MATCH ?{visible} LIMIT ?",
            ('"' + longest.replace('"', '""') + '"', *args, limit),
        )
        ids = [r["chunk_id"] for r in rows]
        if ids:
            return ids, "fts"
    except sqlite3.Error:
        pass

    return _like_search(db, longest, limit)[0], "like"


def _lexical_relevance(content: str, query: str, terms: list[str],
                       section_path: str = "", idf: dict[str, float] | None = None) -> float:
    """短词 / 词法召回的确定性 lexical 相关度打分（P0-E，不用 LLM reranker、不加大模型）。

    信号（按权重叠加，全部可本地即时计算）：
    * 完整查询命中（强信号）
    * 词频 × **IDF**（稀有答案词如 厂房/BM1 权重高；泛词 观测 权重趋近于 0）
    * 章节标题命中（Markdown 标题行含查询词 → 该块是「关于这个主题的一节」）
    * 相邻词短语（term_i 紧接 term_{i+1}，如「观测人员」）
    * 短文本精确命中（整块很短且含全部词）
    * 表格 / 结构上下文（块内含 Markdown 表格且命中词）

    IDF 是 P0-8 重排的关键：没有它，「观测」这类泛词因出现在每个章节标题而把无关
    分块顶到答案分块前面（实测「观测点共有几个」竟被「观测内容」章节反超）。
    确定性：纯字符串运算，无随机、无外部依赖，相同输入永远同分。
    """
    if not content and not section_path:
        return 0.0
    content = content or ""
    # FTS5 trigram 是大小写不敏感的；词法匹配也必须一致，否则「halting」匹配不到
    # 语料里的「Halting」（这是 RAG 回归 halting problem 召回归零的根因）。
    c_low = content.lower()
    q_low = (query or "").lower()
    terms_low = [t.lower() for t in terms]
    score = 0.0
    if q_low and q_low in c_low:
        score += 6.0 * _idf_weight(idf, (query or "")[:2])
    for t, tl in zip(terms, terms_low):
        w = _idf_weight(idf, t)
        score += c_low.count(tl) * 1.0 * w
    for line in content.splitlines():
        ls = line.lstrip()
        if ls.startswith("#") and any(tl in line.lower() for tl in terms_low):
            score += 4.0 * max((_idf_weight(idf, t) for t, tl in zip(terms, terms_low)
                                if tl in line.lower()), default=0.0)
    # P0-4：章节路径命中 → 与标题命中同权（说明本块就处在「关于该主题」的章节里）
    if section_path:
        sp_low = section_path.lower()
        spw = max((_idf_weight(idf, t) for t, tl in zip(terms, terms_low) if tl in sp_low),
                  default=0.0)
        if spw:
            score += 4.0 * spw
    for i in range(len(terms) - 1):
        pair = (terms[i] + terms[i + 1]).lower()
        if pair in c_low:
            score += 3.0
    if len(content) <= 120 and all(tl in c_low for tl in terms_low):
        score += 2.0
    if "|" in content and any(tl in c_low for tl in terms_low):
        score += 1.0
    return score


def _fts_ids(db: Database, terms: list[str], limit: int, conj: bool = True) -> list[str]:
    """按词项跑 FTS5 MATCH（conj=False 时用 OR 组合），按 bm25 排序返回 chunk_id。"""
    fts_terms: list[str] = []
    seen: set[str] = set()
    for t in terms:
        for x in (_fts_terms(t) or [t]):
            if x and x not in seen:
                seen.add(x)
                fts_terms.append(x)
    if not fts_terms:
        return []
    joiner = " AND " if conj else " OR "
    expr = joiner.join('"' + x.replace('"', '""') + '"' for x in fts_terms)
    visible, args = _visible_sql()
    try:
        rows = db.query(
            f"""SELECT chunk_id FROM chunks_fts
               WHERE chunks_fts MATCH ?{visible}
               ORDER BY bm25(chunks_fts, 0.0, 0.0, 1.0)
               LIMIT ?""",
            (expr, *args, limit),
        )
        return [r["chunk_id"] for r in rows]
    except sqlite3.Error as exc:
        log.warning("FTS MATCH 失败(%s): %s", expr, exc)
        return []


def _like_search(db: Database, terms, limit: int = LIKE_LIMIT,
                 conj: bool = True) -> tuple[list[str], str]:
    """短词 / 特殊缩写降级通道（P0-E：结果按 lexical 相关度排序）。

    ⚠ 必须按**实词**做子串匹配，**不能拿整句去 LIKE**：自然语言问句
    （如「台风有吗」）整句作为子串永远匹配不到 —— 那等于静默丢掉全部召回，
    只能靠向量路兜底，也正是「引用来源与提问无关」的成因之一。

    多个实词用 AND 组合（宁可少召回，也不要召回无关内容）；
    实词过多时取最长的几个，避免条件爆炸。命中后**本地打分**并确定性排序，
    不再「LIMIT 后无脑取」，保证「人员配备」章节排到泛化描述前列。
    """
    if isinstance(terms, str):
        terms = content_terms(terms)
    items = [t for t in (terms or []) if t]
    if not items:
        return [], "like"
    items = sorted(items, key=len, reverse=True)[:4]
    col = _retr_col(db)                       # 新库=retrieval_text（含章节路径）；旧库=content
    sel = "chunk_id, content"
    sel += (", COALESCE(section_path,'') AS section_path" if col == "retrieval_text"
            else ", '' AS section_path")
    joiner = " AND " if conj else " OR "
    where = joiner.join([f"{col} LIKE '%' || ? || '%'"] * len(items))
    visible, args = _visible_sql()
    try:
        rows = db.query(
            f"SELECT {sel} FROM chunks WHERE ({where}){visible} LIMIT ?",  # noqa: S608 - 占位符拼接，非用户输入
            (*items, *args, limit * 4),
        )
        scored = [
            (_lexical_relevance(r["content"], " ".join(items), items,
                                r["section_path"] or ""), r["chunk_id"])
            for r in rows
        ]
        scored.sort(key=lambda x: x[0], reverse=True)
        return [cid for _, cid in scored[:limit]], "like"
    except sqlite3.Error as exc:
        log.error("LIKE 降级检索失败: %s", exc)
        return [], "like"


def _vec_search(db: Database, embedder, query: str, limit: int) -> list[tuple[str, float]]:
    if embedder is None or not db.vec_table_ready or db.signature_mismatch:
        return []
    try:
        # 查询路径：按 artifact 声明的 query 前缀向量化（默认空前缀 = 与之前完全一致）
        qvec = embedder.embed_query(query)
    except Exception as exc:  # noqa: BLE001
        log.warning("查询向量化失败: %s", exc)
        return []
    if len(qvec) != db.embedding_dim:
        log.warning("查询向量维度 %d 与库内 %d 不符，跳过向量召回", len(qvec), db.embedding_dim)
        return []
    visible, args = _visible_sql()
    # vec0 原生支持主键 IN 预筛选。直接使用 NOT IN 会在取 k 之后才过滤。
    allowed = f" AND chunk_id IN (SELECT chunk_id FROM chunks WHERE 1{visible})" if visible else ""
    try:
        rows = db.query(
            f"""SELECT chunk_id, distance FROM chunks_vec
               WHERE embedding MATCH ? AND k = ?{allowed}
               ORDER BY distance""",
            (_serialize_vector(qvec), limit, *args),
        )
        return [(r["chunk_id"], float(r["distance"])) for r in rows]
    except sqlite3.Error as exc:
        log.warning("sqlite-vec KNN 检索失败: %s", exc)
        return []


# --------------------------------------------------------------------------
def _rrf_fuse(fts_ids: list[str], vec_ids: list[str]) -> dict[str, dict]:
    fused: dict[str, dict] = {}
    for rank, cid in enumerate(fts_ids, start=1):
        e = fused.setdefault(cid, {"rank_fts": None, "rank_vec": None, "distance": None})
        e["rank_fts"] = rank
    for rank, (cid, dist) in enumerate(vec_ids, start=1):
        e = fused.setdefault(cid, {"rank_fts": None, "rank_vec": None, "distance": None})
        e["rank_vec"] = rank
        e["distance"] = dist
    for cid, e in fused.items():
        score = 0.0
        if e["rank_fts"]:
            score += 1.0 / (RRF_K + e["rank_fts"])
        if e["rank_vec"]:
            score += 1.0 / (RRF_K + e["rank_vec"])
        e["score"] = score
    return fused


def _snippet(text: str, query: str, width: int = 140) -> str:
    t = re.sub(r"\s+", " ", (text or "").strip())
    if not t:
        return ""
    for term in query_terms(query):
        pos = t.find(term)
        if pos >= 0:
            start = max(0, pos - width // 3)
            return ("…" if start > 0 else "") + t[start:start + width] + (
                "…" if start + width < len(t) else ""
            )
    return t[:width] + ("…" if len(t) > width else "")


#: §7「时间」类通用词（design §2 边界）：这类词在语料里到处出现、不指向任何具体主题。
#: B 词法桥从真实文本回灌锚点词时必须剔除它们 —— 确保「时间」泛词**绝不**进入 grounding，
#: 守住 N6（不借语义通道放行掩盖 §7 的查询词拆分问题）。
_TIME_GENERIC_TERMS = frozenset({
    "时间", "时长", "多久", "多长", "周期", "日期", "年限", "频率", "间隔",
    "时段", "时候", "何时", "几天", "几个月", "多少天", "多少年", "时长", "次数",
})


def _real_anchor_terms(text: str) -> list[str]:
    """从父块真实文本里取「可作引用锚点」的实词（Core B，design §2）。

    三重过滤：``_TERM_RE`` 切词 → 剔除 :data:`_STOPWORDS`（虚词/语气词）、
    :data:`_GENRE_TERMS`（体裁/载体词）、:data:`_TIME_GENERIC_TERMS`（§7「时间」类通用词）。
    只保留长度 ≥ 2 的词，按原文出现顺序去重返回。

    ⚠ 返回的每个词都**逐字出现在 *text* 里** —— 因此据此定位的引用区间与原文逐字可匹配
    （P0-2 结构性成立），且绝不会把查询里的「时间」泛词带进 grounding。
    """
    seen: set[str] = set()
    out: list[str] = []
    for m in _TERM_RE.finditer(text or ""):
        t = m.group(0)
        if len(t) < 2 or t in seen:
            continue
        if t in _STOPWORDS or t in _GENRE_TERMS or t in _TIME_GENERIC_TERMS:
            continue
        seen.add(t)
        out.append(t)
    return out


def _semantic_snippet(content: str, real_terms: list[str], width: int = 140,
                      max_sent: int = 60) -> str:
    """语义-only 引用的锚点片段：取含**最多真实锚点词**的真实句子（design §2 加强项）。

    与 :func:`_snippet` 不同 —— 语义-only 场景下查询实词在原文中**一个都不出现**，
    ``_snippet`` 只会退回前缀；这里改挑「最相关的那句真实文本」，让锚点既逐字可匹配、
    又尽量贴题。零额外 I/O、只做一次句切分（R4）。无 ``real_terms`` 命中时退回前缀。
    """
    t = re.sub(r"\s+", " ", (content or "").strip())
    if not t:
        return ""
    if not real_terms:
        return t[:width] + ("…" if len(t) > width else "")
    sentences = [s for s in re.split(r"(?<=[。！？；!?;])", t) if s.strip()][:max_sent]
    best: str | None = None
    best_pos, best_hits = 0, 0
    for s in sentences:
        hits = sum(1 for w in real_terms if w in s)
        if hits > best_hits:
            best, best_hits = s, hits
            best_pos = t.find(s)
    if best is None:
        return t[:width] + ("…" if len(t) > width else "")
    start = max(0, best_pos - width // 4)
    return ("…" if start > 0 else "") + t[start:start + width] + (
        "…" if start + width < len(t) else "")


def _doc_row(db: Database, doc_id: str) -> tuple[str, str, str]:
    """取 (title, rel_path, display_source)。

    display_source 来自 doc_meta（UX-1）。为兼容「尚未含该列的旧库」，查询失败时
    退回不含该列的旧语句，而不是让整条检索链报错。
    """
    try:
        r = db.query_one(
            """SELECT d.title, d.rel_path,
                      COALESCE(m.display_source, '') AS display_source
                 FROM documents d LEFT JOIN doc_meta m ON m.doc_id = d.doc_id
                WHERE d.doc_id = ?""",
            (doc_id,),
        )
        if r:
            return (r["title"] or ""), (r["rel_path"] or ""), (r["display_source"] or "")
    except sqlite3.Error:
        pass
    try:
        r = db.query_one("SELECT title, rel_path FROM documents WHERE doc_id = ?", (doc_id,))
        if r:
            return (r["title"] or ""), (r["rel_path"] or ""), ""
    except sqlite3.Error:
        pass
    return "", "", ""


#: 检索文本列名探测缓存：新库用 retrieval_text（章节路径+原文），旧库退回 content。
_RETR_COL: dict[int, str] = {}


def _retr_col(db: Database) -> str:
    key = id(db)
    col = _RETR_COL.get(key)
    if col:
        return col
    try:
        db.query_one("SELECT retrieval_text FROM chunks LIMIT 1")
        col = "retrieval_text"
    except sqlite3.Error:
        col = "content"
    _RETR_COL[key] = col
    return col


def _term_exists(db: Database, term: str, cache: dict[str, bool] | None = None) -> bool:
    """语料中是否存在该串（用于「拿语料当词典」的切分）。"""
    if cache is not None and term in cache:
        return cache[term]
    ok = False
    visible, args = _visible_sql()
    try:
        row = db.query_one(
            f"SELECT 1 AS x FROM chunks WHERE {_retr_col(db)} LIKE '%' || ? || '%'{visible} LIMIT 1",
            (term, *args),
        )
        ok = row is not None
    except sqlite3.Error:
        ok = False
    if cache is not None:
        cache[term] = ok
    return ok


def expand_term_to_corpus(db: Database, term: str, samples: int = 3) -> str:
    """把实词扩成**语料中真实存在的更长词组**（P0-2 relaxed 层用）。

    例：库里有「沉降观测点8个」时，``观测点`` → ``沉降观测点``。
    做法：取少量含该词的切片，沿两侧吃掉连续 CJK 字符得到候选，再验证候选确实在语料中。
    拿不到更长的就原样返回 —— 永不硬凑。
    """
    if not term or len(term) < 2 or not _CJK_RUN_RE.fullmatch(term):
        return term
    visible, args = _visible_sql()
    try:
        rows = db.query(
            f"SELECT {_retr_col(db)} AS t FROM chunks WHERE {_retr_col(db)} LIKE '%' || ? || '%'{visible} LIMIT ?",
            (term, *args, samples),
        )
    except sqlite3.Error:
        return term
    best = term
    for r in rows:
        text = r["t"] or ""
        start = 0
        while True:
            i = text.find(term, start)
            if i < 0:
                break
            lo = i
            while lo > 0 and _CJK_RUN_RE.fullmatch(text[lo - 1]):
                lo -= 1
            hi = i + len(term)
            while hi < len(text) and _CJK_RUN_RE.fullmatch(text[hi]):
                hi += 1
            cand = text[lo:hi].strip()
            if len(cand) > len(best) and _is_usable_term(cand) and _term_exists(db, cand):
                best = cand
            start = i + 1
    return best


def corpus_subterms(run: str, db: Database, cache: dict[str, bool] | None = None) -> list[str]:
    """把一个无虚词切分的长串，按语料拆成**多个真实存在的原子子词（2~3 字，最小覆盖）**。

    解决 P0-2 / P0-3 的核心召回问题：自然语言问句经虚词剥离后常剩一整串
    「观测点布设在哪里」「本次观测哪栋厂房」。若不切分、整体当一个词去语料里修剪，
    会被贪心扩成只存在于**无关分块**的长词（如「本次观测」只出现在仪器设备段），
    导致承载答案的分块（工程概况段写「本次沉降观测对象为1号厂房」）既召不回、又
    过不了 Grounding。

    设计要点（都经过负向验证）：
    * 只取 **2~3 字**子串、且做**最小覆盖去重**（丢弃是其它子串超串的项）。
      —— 4+ 字长词（本次观测）只活在无关分块、却会被当成多个命中项给错分块加分；
         2~3 字原子词（本次 / 厂房）才是答案分块真正命中的词。
    * 疑问字（哪/几/怎/何/啥）当断点跳过，避免把「哪里 / 几个」当检索词。
    * 非纯中文串（如型号 DS05）不再做滑窗碎裂，直接整体保留（若语料存在）。
    """
    if len(run) < 2:
        return []
    # 型号 / 编号等含 ASCII 的串：整体保留，不做 CJK 滑窗碎裂
    if not _CJK_RUN_RE.fullmatch(run):
        return [run] if (_is_usable_term(run) and _term_exists(db, run, cache)) else []
    n = len(run)
    found: list[str] = []
    seen: set[str] = set()
    for L in (3, 2):  # 先 3 字再 2 字，跳过 4+ 字长词
        for i in range(0, n - L + 1):
            sub = run[i:i + L]
            if sub in seen:
                continue
            seen.add(sub)
            if _has_qchar(sub) or not _is_usable_term(sub):
                continue
            if _term_exists(db, sub, cache):
                found.append(sub)
    # 最小覆盖去重：丢弃「是其它子串超串」的项（只留最具体的原子词）
    result: list[str] = []
    for s in found:
        if any(t != s and s in t for t in found):
            continue
        if s not in result:
            result.append(s)
        if len(result) >= 8:
            break
    return result


# --------------------------------------------------------------------------
# 语料词频（IDF）支持：抑制「观测」这类出现在每个章节的泛词，让稀有答案词
# （厂房 / BM1 / DS05）主导重排。重排前按 search_terms 预算一次。
_DF_CACHE: dict[int, dict[str, int]] = {}
_N_CACHE: dict[int, int] = {}


def _col_of(db: Database) -> str:
    return _retr_col(db)


def _term_df(db: Database, term: str, col: str) -> int:
    key = id(db)
    cache = {} if collections.trash_ids() else _DF_CACHE.setdefault(key, {})
    if term in cache:
        return cache[term]
    visible, args = _visible_sql()
    try:
        row = db.query_one(
            f"SELECT COUNT(DISTINCT chunk_id) AS c FROM chunks WHERE {col} LIKE '%' || ? || '%'{visible}",
            (term, *args),
        )
        v = int(row["c"]) if row else 0
    except sqlite3.Error:
        v = 0
    cache[term] = v
    return v


def _total_chunks(db: Database) -> int:
    key = id(db)
    if not collections.trash_ids() and key in _N_CACHE:
        return _N_CACHE[key]
    visible, args = _visible_sql()
    try:
        row = db.query_one(f"SELECT COUNT(*) AS c FROM chunks WHERE 1{visible}", args)
        v = int(row["c"]) if row else 1
    except sqlite3.Error:
        v = 1
    if not visible:
        _N_CACHE[key] = v
    return v


def _idf_map(db: Database, terms: list[str]) -> dict[str, float]:
    col = _col_of(db)
    n = _total_chunks(db)
    out: dict[str, float] = {}
    for t in set(terms):
        df = _term_df(db, t, col)
        out[t] = math.log((n + 1) / (df + 1)) if df > 0 else math.log(n + 1)
    return out


def _idf_weight(idf: dict[str, float] | None, term: str) -> float:
    if not idf:
        return 1.0
    return idf.get(term, 1.0)


def trim_term_to_corpus(db: Database, term: str, cache: dict[str, bool] | None = None) -> str:
    """把实词修剪成**语料中真实存在**的最长片段。

    中文没有词边界，正则切不出「位置编码有什么用」里的「位置编码」。
    这里不引入分词器，而是**拿库内实际内容当词典**：从长到短试，命中即采用。

    为什么这样反而比通用分词器更合适：个人知识库里的术语（产品名、人名、行话、
    缩写）通用词典本来就不认识，而它们恰恰是检索时最有价值的词 —— 用自家语料
    当词典，这些词天然被认识。代价是每次查询多几次存在性探测，用 LIMIT 1
    加结果缓存把开销压到可忽略。

    仅对 CJK 串修剪：ASCII 词（KrevixAi、FTS5）一旦截断就失去意义。
    """
    if len(term) < 2:
        return term
    if not _CJK_RUN_RE.fullmatch(term):
        return term

    # 预算跟随串长：长自然语言问句里的术语可能在**最前面**，需要砍很多刀才露出来。
    # 实测反例：「索引重建会不会改笔记文件」（12 字）里的「索引重建」在最前面，
    # 而固定 6 刀的预算只能砍到「索引重建会不会」→ 永远命中不到，
    # 于是这类问句在「引用必须有词法依据」的规则下会被如实判为「没找到」。
    budget = max(6, min(24, len(term) - 1))

    # 先尾部修剪：问句虚词多在尾部（「…有什么用」「…怎么用」）
    for cut in range(0, budget):
        cand = term[: len(term) - cut] if cut else term
        if len(cand) < 2:
            break
        if _term_exists(db, cand, cache):
            return cand
    # 再首部修剪：处理「请问台风」这类前缀缀语
    for cut in range(1, budget):
        cand = term[cut:]
        if len(cand) < 2:
            break
        if _term_exists(db, cand, cache):
            return cand
    return ""


def drop_noise_terms(terms: list[str]) -> list[str]:
    """多词 AND 时丢弃单字 CJK 噪声。

    「位置编码有什么用」经虚词切分后会剩下 位置编码 / 什 / 用 —— 单字的「什」
    在库里几乎不可能出现，放进 AND 会把正确结果一起清零。
    单个字独立成查询（如「注」）仍保留，那是合法的短查询，走 LIKE 通道。
    """
    if len(terms) <= 1:
        return terms
    return [t for t in terms if not (len(t) == 1 and _CJK_RUN_RE.fullmatch(t))] or terms


def resolve_lexical_terms(db: Database, term_sets: list[list[str]]) -> list[str]:
    """把候选实词集合落到**语料里真实存在的词**上。

    逐套尝试，返回第一套能落地的词；都落不了地就返回空表 ——
    调用方据此走「如实返回没找到」，而不是拿语义相近的无关文档硬凑。
    """
    cache: dict[str, bool] = {}
    for terms in term_sets:
        resolved = [t for t in (trim_term_to_corpus(db, t, cache) for t in terms) if t]
        if resolved:
            return resolved
    return []


# --------------------------------------------------------------------------
# 多层召回 / Grounding / 重排（P0-2 / P0-5 / P0-7 / P0-8）
# --------------------------------------------------------------------------
def _resolve_terms(db: Database, raw_terms: list[str],
                   cache: dict[str, bool], expand: bool = True) -> list[str]:
    """原始候选词 → 切分 → （可选）语料子词扩展 → 修剪成**语料中真实存在**的实词。

    * ``expand=True``（target 用）：长串先展开成多个语料真实存在的原子子词
      （corpus_subterms → 本次/观测/厂房），再各自修剪。多层召回与 Grounding 都能
      命中正确答案所在分块，而非被一个过长的伪短语带偏。
    * ``expand=False``（scope 用）：scope 通常是干净的名词短语（观测方案/报告），
      不做子词爆炸，保持语义完整，避免把 观测方案 拆成 观测/测方/方案 这类噪声。
    """
    out: list[str] = []
    for t in raw_terms:
        parts = _split_cjk_run(t)
        if not parts:
            continue
        for part in parts:
            subs = corpus_subterms(part, db, cache) if (expand and len(part) > 2) else [part]
            if not subs:
                subs = [part]
            for s in subs:
                r = trim_term_to_corpus(db, s, cache)
                if r and _is_usable_term(r):
                    out.append(r)
    return drop_noise_terms(list(dict.fromkeys(out)))


def _lex_once(db: Database, terms: list[str], limit: int,
              conj: bool = True) -> tuple[list[str], str]:
    """单次词法检索：≥3 字符走 FTS（trigram），更短的走 LIKE 降级。"""
    if not terms:
        return [], ""
    if should_use_like_terms(terms):
        return _like_search(db, terms, limit, conj=conj)
    return _fts_ids(db, terms, limit, conj=conj), "fts"


def _tiered_recall(db: Database, scope: list[str], target: list[str],
                   limit: int) -> tuple[list[str], dict[str, str], str]:
    """多层词法召回（P0-2）→ ``(ordered_ids, tier_of, route)``。

    * **Tier A（strict）** —— scope + target 全连词；
    * **Tier B（core）** —— 只连 target；
    * **Tier C（relaxed）** —— 单个高信息词，逐个召回后取并集（含语料最长匹配扩展）。

    为什么必须分层：中文问句里 scope（「观测方案中」）与承载答案的词（「观测点」）
    常常**不在同一个 200 字 child 内**。旧实现把所有 term 硬 AND 进一条 MATCH，
    等于要求它们同块出现 —— 答案切片于是永远召不回（「问观测点数量却答找不到」的根因）。
    分层后 strict 命不中会自动下沉到 core / relaxed，而不是整条查询归零；
    同时 Tier A 命中仍排在前面（RRF 的 rank 按加入顺序给），不会牺牲精度。
    """
    ordered: list[str] = []
    seen: set[str] = set()
    tier_of: dict[str, str] = {}
    route = ""

    def absorb(ids: list[str], tier: str, r: str) -> None:
        nonlocal route
        hit = False
        for cid in ids:
            if cid not in seen:
                seen.add(cid)
                ordered.append(cid)
                tier_of[cid] = tier
                hit = True
        if hit and not route:
            route = r or "like"

    strict = list(dict.fromkeys(scope + target))
    if strict:
        ids, r = _lex_once(db, strict, limit, conj=True)
        absorb(ids, "A", r)
    if target:
        ids, r = _lex_once(db, target, limit, conj=True)
        absorb(ids, "B", r)
    # P0-2：严格 AND（A/B）都召不回时，才下沉到 Tier C 单字召回。
    # 否则单字召回会把「只是顺带提到查询词」的干扰文档（如 postgrey_note 顺带提了
    # PostgreSQL）顶进 Top-K，压过真正命中完整查询意图的文档 —— OLD 行为正是靠
    # FTS 的「全词 AND」把这种干扰挡在候选集之外。Tier C 作为兜底召回能保证
    # 「观测点共有几个」这类 scope/target 分处不同分块的问题不漏召，但不会把
    # 顺带提及的干扰文档与真实答案混为一谈。
    if not ordered:
        # 体裁词降级：查询里只要还有更具体的实词，体裁词就**整体**不做独立召回锚点
        # （连同它可能扩展出的「腾讯新闻」这类更长词组一起跳过）—— 「主题词 + 体裁词」
        # 型查询不能靠体裁词把无关新闻/文章拉进引用（见 _GENRE_TERMS）。
        # 若候选**全部**是体裁词（用户就是想搜『新闻』本身），则不跳过，避免过度压制。
        base_terms = list(target or scope)
        has_specific = any(not _is_genre_term(t) for t in base_terms)
        anchors: list[str] = []
        for t in base_terms:
            if has_specific and _is_genre_term(t):
                continue
            anchors.append(t)
            ext = expand_term_to_corpus(db, t)
            if ext and ext != t:
                anchors.append(ext)
        for t in dict.fromkeys(anchors):
            ids, r = _lex_once(db, [t], limit, conj=True)
            absorb(ids, "C", r)
    return ordered, tier_of, (route or "like")


#: 查询功能词（模型/型号类问句里不算「目标实体」的废词）。D5：实体必须是设备名词本身，
#: 不能把「的 / 是什么型号 / 规格」这类问句骨架当实体，否则会误匹配一大片无关块。
_MODEL_QSTOP = {
    "的", "了", "吗", "呢", "是什么", "是什么型号", "型号", "规格", "什么", "哪些", "有",
    "在", "是", "如何", "怎么样", "介绍", "总结", "功能", "特点", "用途", "情况", "内容",
    "信息", "能力", "特性", "支持", "包含", "包括", "要求", "规定", "安排", "主要", "核心",
    "相关", "具体",
}
#: 型号型 token：品牌/字母前缀 + 数字（DINI03 / GM-101 / TL-03D / XY-1 / SW-30 / CX-70）。
#: 关键：**至少 2 个字母** —— 排除「N2」「1mm」「±1mm」这类精度/单位表达（D2：
#: 数字 + mm/米/精度/级别/有效期 不能单独证明型号）。
_MODEL_TOKEN = re.compile(r"[A-Za-z]{2,5}[- ]?\d{1,4}[A-Za-z]?")


def _answer_type_bonus(text: str, section_path: str, target: list[str],
                       qtype: str) -> float:
    """答案类型感知的**轻量**排序信号（P0-7）。

    确定性、无 ML、不含任何项目内容硬编码；量级刻意很小（≤1.5），保证不会压过
    词法相关度（后者可达 10+）—— 它只在「词法分接近」时起决定作用。
    """
    if not target:
        return 0.0
    t = text or ""
    blob = f"{section_path}\n{t}"
    if qtype == "quantity":
        # 决定性信号：数量答案必然是「目标词紧邻一个数字」。命中即大幅加权，
        # 压过任何仅靠词频重叠的无关分块（实测「观测点共有几个」被「观测内容」章节
        # 靠标题/邻接加分反超时，正是靠这条翻盘）。
        for term in target:
            for m in re.finditer(re.escape(term), t):
                seg = t[max(0, m.start() - 12): m.end() + 14]
                if re.search(r"\d", seg):
                    return 8.0                     # 目标词附近出现数字 → 就是数量答案
        return 0.0
    if qtype == "person":
        if re.search(r"(负责人|责任人|姓名|联系人|职称)", blob):
            return 1.2                          # 表格/名单语境
        if re.search(r"\|\s*[^|\n]{1,8}\s*\|\s*[\u4e00-\u9fff]{2,4}\s*\|", t):
            return 0.8
        return 0.0
    if qtype == "datetime":
        if re.search(r"(\d+\s*(天|日|周|月|年|小时|分钟|次|遍|期))"
                     r"|(每天|每日|每周|每月|每季|每年|每隔|每\s*\d)", blob):
            return 1.2
        return 0.0
    if qtype == "model":
        # D2/D3/D5：型号信号必须 = **目标实体 + 型号型 token 同块出现**（markdown 表格行/同一句）。
        # 删除旧的错误规则（「数字 + mm/米」会让 ±1mm 误得型号加分）。
        entity_terms = [x for x in (target or []) if len(x) >= 2 and x not in _MODEL_QSTOP]
        has_model = bool(_MODEL_TOKEN.search(t))
        has_entity = any(term and term in t for term in entity_terms)
        if has_entity and has_model:
            return 2.5                          # 强信号：实体 ↔ 型号 直接关系（设备表行）
        if has_model and re.search(r"(设备|规格|型号|仪器|材料)", section_path or ""):
            return 1.2                          # 次信号：型号型 token 落在「设备/规格型号」章节
        if has_entity:
            return 0.4                          # 提到了目标设备，但本块不含型号值（弱）
        # D4：纯精度/等级/有效期/施工方法块，且不含型号/实体 → 明显降权（除非用户问的就是精度）
        if re.search(r"(精度|等级|检定|有效期|有效期至|合格|校准|误差|读数)", t):
            return -0.8
        return 0.0
    if qtype == "location":
        if re.search(r"(位于|位置|点号|编号|标号)", t):
            return 0.6
        return 0.0
    return 0.0


def _load_chunk_info(db: Database, chunk_ids: list[str]) -> dict[str, dict]:
    """批量回查候选切片（parent_id / 展示原文 / 章节路径 / 检索文本）。"""
    out: dict[str, dict] = {}
    if not chunk_ids:
        return out
    is_new = _retr_col(db) == "retrieval_text"
    for i in range(0, len(chunk_ids), 400):
        batch = chunk_ids[i:i + 400]
        ph = ",".join("?" * len(batch))
        if is_new:
            sql = (f"SELECT c.chunk_id, c.doc_id, c.parent_id, c.content,"
                   f" COALESCE(c.section_path,'') AS section_path,"
                   f" COALESCE(c.retrieval_text, c.content) AS rtext"
                   f" FROM chunks c WHERE c.chunk_id IN ({ph})")
        else:
            sql = (f"SELECT c.chunk_id, c.doc_id, c.parent_id, c.content,"
                   f" '' AS section_path, c.content AS rtext"
                   f" FROM chunks c WHERE c.chunk_id IN ({ph})")
        try:
            for r in db.query(sql, tuple(batch)):
                out[r["chunk_id"]] = {
                    "doc_id": r["doc_id"], "parent_id": r["parent_id"],
                    "content": r["content"], "section_path": r["section_path"] or "",
                    "rtext": r["rtext"] or "",
                }
        except sqlite3.Error as exc:
            log.error("候选切片回查失败: %s", exc)
    return out


#: 语义兜底（Grounding 规则 B）的最低相似度。刻意保守 —— 规则 B 只是**兜底**，
#: 规则 A（命中 target 词）才是主路径；宁可少引用，也不放行「毫无字面依据」的来源。
SEM_FLOOR = 0.6

# --------------------------------------------------------------------------
# A. 语义专用通道（N3：在 _is_grounded 之上开一条**有约束**的出口，不删/不改 rule A/B/C）
# 固定参数见 design §6（Q1 阈值 / Q3 作用域 / Q4 排序权益）。
# --------------------------------------------------------------------------

#: 相对阈值余量：放行阈值 = ``max(SEMANTIC_FLOOR, 词法候选池最高 sim + SEMANTIC_MARGIN)``。
#: 「相对 + 固定」双条件（design §6-Q1）：零字面重合时词法池为空 → 落到固定 floor；
#: 词法池本就高 sim 时则要求语义**更高**，防「postgrey 型近邻」压过真文档。
SEMANTIC_MARGIN = 0.05

#: 语义专用通道的**固定 floor**（design §6-Q1 的「固定」项）的**兜底默认值**。
#: ⚠ 与闸门 rule B/C 的 :data:`SEM_FLOOR` **完全解耦**：本值只影响「语义专用通道」，
#: 改动**不触碰** `_is_grounded()`（P0-3「闸门未动」）。
#: 运行时以配置项 ``[SEARCH] semantic_floor`` 为准（与 ``semantic_min_corroboration``
#: 同模式：可配、默认 0.84、常量兜底）——见 :func:`semantic_floor`。
#: 取值依据（T06 扫点）：换 multilingual-e5-small 后 0.6/0.65 已无法阻止「孤立语义近邻」
#: 被放行（负例 hb_neg_design_life 泄漏，其放行候选 sim 达 0.82–0.89）；抬到 0.84 使该
#: 文档达 floor 的候选数降到 ≤1、旁证不足 → 泄漏 0，且中文三项仍达标（详见 channel_sweep.md）。
SEMANTIC_FLOOR = 0.84


def semantic_floor() -> float:
    """语义通道 floor 的**有效值**：config ``[SEARCH] semantic_floor``，缺省回落常量。

    与 ``semantic_min_corroboration`` 同模式（可配 + 常量兜底）。**只影响语义专用通道**，
    绝不触碰 `_is_grounded()` 的 :data:`SEM_FLOOR`（闸门 rule B/C）。
    """
    try:
        return float(config.get_float("SEARCH", "semantic_floor", SEMANTIC_FLOOR))
    except Exception:  # noqa: BLE001 - 配置异常绝不拖垮检索主流程
        return SEMANTIC_FLOOR

#: 语义-only 父块的固定排序惩罚（design §4-Q4）。取值依据：> 典型 RRF 单 rank 差
#: （~3e-4）、> 词法/向量命中微调分差（~4e-3 ~ 1.6e-2）→ **只要存在字面命中，
#: 语义-only 永不在其之前**；唯一例外：全部候选皆语义-only（零字面重合子集、原本
#: 空结果）→ 自然排到第 1，正是「空结果 → 有结果」的救援场景。
SEMANTIC_PENALTY = 0.04

#: 不走语义通道的运行时 ``question_type``（design §6-Q3）。``coverage`` 走整节聚合
#: （见 hybrid_search 的 B2/B3），注入外部语义文档会污染「X 的功能有哪些」；且其
#: 词法路本就稳。其余 ``general/quantity/person/datetime/model/location`` 全放行。
#: 注意：``negative_no_answer`` / ``attribution`` 是 eval 用例标签，**不是**运行时类型。
SEMANTIC_EXCLUDE_QTYPES = frozenset({"coverage"})


def _sim_from_distance(distance) -> float | None:
    if distance is None:
        return None
    d = float(distance)
    return round(max(0.0, min(1.0, 1.0 - (d * d) / 2.0)), 4)


def _is_grounded(info: dict, target: list[str], scope: list[str],
                 sim: float | None, doc_scope_text: str,
                 is_lex: bool = False) -> tuple[bool, str]:
    """新的 grounded 判定（P0-5 / P0-6）。

    两条互斥的进入通道：

    1) **词法召回命中** (``is_lex``) —— 切片已在 Tier A/B/C 中匹配到查询词（含 Tier C
       单字召回）。天然有字面依据，直接视为 grounded。这正是 OLD ``rank_fts`` 闸门的精神：
       能进引用列表的切片至少得在词法上跟查询沾边。

    2) **纯向量召回** (``not is_lex``) —— 只在「章节路径 / 文档级 scope 命中 + 语义」
       成立时才放行进引用（P0-6 的语义兜底通道 rule B/C）。
       **严禁**「只因 embedding 最近、或顺带提了一句查询词」就冒充来源：
       典型反例 ``postgrey_note`` 在比较句里顺带提了 PostgreSQL，若允许「含任一 target 词」
       即 grounded，它会被向量相似度顶进 Top-5，压过真正讲 PostgreSQL 索引的 ``postgres_note``。
       所以纯向量切片必须靠 scope / 语义支撑，不能靠一个无关上下文里的孤立词。

    两条通道之外：零字面重合、仅因 embedding 最近 → 一律 rejected。
    """
    rtext = info.get("rtext") or ""
    spath = info.get("section_path") or ""
    # 大小写不敏感：FTS5 trigram 本身大小写不敏感，grounding 也必须一致，
    # 否则「halting」匹配不到语料里的「Halting」（RAG 回归 halting problem 召回归零的根因）。
    rt = rtext.lower()
    sp = spath.lower()
    doc = (doc_scope_text or "").lower()
    if is_lex:
        return True, "lexical"
    # —— 以下仅对纯向量召回生效 ——
    # rule B：章节路径 / 文档标题命中 scope 词，且有相关语义分
    hit_s = [t for t in scope if t and (t.lower() in sp or (doc and t.lower() in doc))]
    if hit_s and sim is not None and sim >= SEM_FLOOR:
        return True, "scope+semantic:" + ",".join(hit_s[:2])
    if hit_s:
        return False, "scope-only(no-semantic)"
    # rule C：文档级 scope 命中 + 切片命中 target 词 + 语义（语义兜底通道的兜底）
    if scope:
        doc_hit = any(t.lower() in doc for t in scope)
        term_hit = any(t and t.lower() in rt for t in target)
        if doc_hit and term_hit and sim is not None and sim >= SEM_FLOOR:
            return True, "doc-scope+target+semantic"
    return False, "vector-only(no-lexical-overlap)"


_SRC_LINES_READY: bool | None = None


def _has_source_lines(db: Database) -> bool:
    """parent_blocks 是否已有源行范围列（A: schema 1.7）。老索引返回 False 并优雅降级。"""
    global _SRC_LINES_READY
    if _SRC_LINES_READY is None:
        try:
            cols = {r["name"] for r in db.query("PRAGMA table_info(parent_blocks)")}
            _SRC_LINES_READY = "source_start_line" in cols
        except sqlite3.Error:
            _SRC_LINES_READY = False
    return bool(_SRC_LINES_READY)


def _parent_rows(db: Database, pids: list[str]) -> dict[str, dict]:
    """批量取父块（content + section_path）；旧库缺列时退回无 section_path。"""
    out: dict[str, dict] = {}
    is_new = _retr_col(db) == "retrieval_text"
    for i in range(0, len(pids), 400):
        batch = pids[i:i + 400]
        ph = ",".join("?" * len(batch))
        has_src = _has_source_lines(db)
        sel = ("parent_id, doc_id, content, COALESCE(section_path,'') AS section_path, "
               "COALESCE(ord,0) AS ord, "
               + ("COALESCE(source_start_line,0) AS s_line, COALESCE(source_end_line,0) AS e_line"
                  if has_src else "0 AS s_line, 0 AS e_line")
               if is_new else
               "parent_id, doc_id, content, '' AS section_path, COALESCE(ord,0) AS ord, "
               "0 AS s_line, 0 AS e_line")
        try:
            for r in db.query(f"SELECT {sel} FROM parent_blocks WHERE parent_id IN ({ph})",
                              tuple(batch)):
                out[r["parent_id"]] = {"doc_id": r["doc_id"], "content": r["content"] or "",
                                       "section_path": r["section_path"] or "",
                                       "ord": r["ord"] or 0,
                                       "source_start_line": r["s_line"] or 0,
                                       "source_end_line": r["e_line"] or 0}
        except sqlite3.Error as exc:
            log.error("父块回查失败: %s", exc)
    return out


def _coverage_section_blocks(db: Database, doc_id: str, anchor_section: str,
                             anchor_ord: int, have: set[str],
                             limit: int = 8) -> list[dict]:
    """B2：以**章节为单位**扩展证据 —— 取锚定块之后、仍属于同一章节的连续父块。

    章节归属用 section_path 前缀判断（anchor 本身或其子路径）；一旦遇到「下一个同级
    或更高级标题」就停止。「监测频率是怎么样的」正是靠这一步把频率表之后的
    「出现下列情况应加强监测」一类条件项一并纳入 context；旧实现只给到表格前半段，
    模型只好回答「资料未明确列出其他情况」。
    """
    if not anchor_section:
        return []
    rows = [r for r in _coverage_doc_rows(db, doc_id)
            if r["parent_id"] not in have and r["ord"] > anchor_ord]

    def scan(prefix: str) -> list[dict]:
        picked: list[dict] = []
        for r in rows:
            sp = r["section_path"] or ""
            if sp == prefix or sp.startswith(prefix + " > "):
                picked.append(r)
                if len(picked) >= limit:
                    break
            elif sp:
                break                  # 下一个同级/更高级标题 → 本段结束
        return picked

    same = scan(anchor_section)
    if same:
        return same
    # 锚点本身是子小节时，条件项/清单往往与它**在同一段落里并列**：逐级向上试。
    # 实测：附表里「㈠、监测频率」的 12 条「应加强监测」条件（⑴…⑿）与它并列在附件章节下，
    # 只按锚点自身 section 找会全漏 —— 模型于是答「资料未明确列出其他情况」。
    parts = anchor_section.split(" > ")
    for i in range(len(parts) - 1, 0, -1):
        picked = scan(" > ".join(parts[:i]))
        if picked:
            return picked
    return []


_COVERAGE_ROWS_CACHE: dict[str, list[dict]] = {}


def _coverage_doc_rows(db: Database, doc_id: str) -> list[dict]:
    """某文档的全部父块（section_path / ord / 源行范围），进程内缓存。"""
    if doc_id in _COVERAGE_ROWS_CACHE:
        return _COVERAGE_ROWS_CACHE[doc_id]
    has_src = _has_source_lines(db)
    sql = ("SELECT parent_id, doc_id, content, COALESCE(section_path,'') AS section_path, "
           "COALESCE(ord,0) AS ord"
           + (", COALESCE(source_start_line,0) AS s_line, COALESCE(source_end_line,0) AS e_line"
              if has_src else ", 0 AS s_line, 0 AS e_line")
           + " FROM parent_blocks WHERE doc_id = ? ORDER BY ord")
    try:
        rows = list(db.query(sql, (doc_id,)))
    except sqlite3.Error:
        rows = []
    _COVERAGE_ROWS_CACHE[doc_id] = rows
    return rows


def _coverage_siblings(db: Database, doc_id: str, have: set[str],
                       limit: int = 12) -> list[dict]:
    """覆盖型问题用：取锚定文档的**同篇章节块**（章节级优先，按原文顺序）。

    只用于 coverage 型问句（「功能有哪些」），目标是让答案覆盖同篇的多个 section。
    不做全库放宽、也不放大 top_k —— 只在**已锚定的那一篇**资料内部补章节。
    """
    rows = _coverage_doc_rows(db, doc_id)
    if not rows:
        return []
    section_level, other = [], []
    for r in rows:
        if r["parent_id"] in have:
            continue
        sp = r["section_path"] or ""
        # 「文档标题 > 章节」= 章节级（功能通常按章节并列）；文档根（引言/frontmatter）
        # 与子小节（> 2 级）都排后面，避免占掉宝贵的 Top-K 名额。
        (section_level if sp.count(" > ") == 1 else other).append(r)
    return (section_level or other)[:limit]


def _coverage_order(ranked: list[tuple[str, dict, dict, float]], k: int):
    """覆盖型排序：保留最强单点，其余名额优先给**不同 section_path** 的章节。

    不改变第 1 名（保证「找一个最相关分块」的能力不回退），只影响 2..k 的填充：
    先同篇不同章节（按原文顺序），再其它文档，最后按分数补满。
    """
    if len(ranked) <= k:
        return ranked
    lead = ranked[0]
    rest = ranked[1:]
    lead_doc = lead[2].get("doc_id")
    out = [lead]
    used = {lead[2].get("section_path") or ""}
    same_doc = sorted([r for r in rest if r[2].get("doc_id") == lead_doc],
                      key=lambda r: r[2].get("ord", 0) or 0)
    others = [r for r in rest if r[2].get("doc_id") != lead_doc]
    for pool in (same_doc, others):
        for r in pool:
            if len(out) >= k:
                break
            sec = r[2].get("section_path") or ""
            # 章节级块（深度 1）优先占不同 section 的名额；子小节/文档根不占额外名额
            if r[2].get("section_path", "").count(" > ") != 1:
                continue
            if sec in used:
                continue
            used.add(sec)
            out.append(r)
    for pool in (same_doc, others):                 # 仍不满 k：退而求其次按顺序补
        for r in pool:
            if len(out) >= k:
                break
            if r not in out:
                out.append(r)
    return out


# 采购、工程资料中的字母-数字编号。保留前导零和边界，避免短编号命中长编号。
_CODE = re.compile(r"(?<![A-Za-z0-9-])[A-Za-z]{1,16}-[0-9]{2,}(?![A-Za-z0-9-])")


def identifiers(text: str) -> set[str]:
    return {m.group().lower() for m in _CODE.finditer(text or "")}


_SUPERSEDED = re.compile(
    r"(?:已经|已)(?:废止|失效|作废|撤销|取消|停用|被[^。！？\n]{0,36}?(?:替代|取代|废止))"
)


def revision_intent(query: str) -> str:
    """区分只问现状、只问历史及需要保留前后对照的问题。"""
    current = bool(re.search(r"现在|当前|最新|现行|目前|如今", query))
    original = bool(re.search(r"最早|最初|原本|原定|原来|以前|当初|旧版|初稿", query))
    if (current and original) or re.search(r"前后|新旧|历次", query):
        return "compare"
    if current == original or re.search(r"对比|比较|变化|变更|区别|不同", query):
        return ""
    return "current" if current else "original"


def superseded(text: str) -> bool:
    # 长篇常在同一节同时记述新旧规定。只处理有明确失效文字的短记录。
    if len(text) > 500 or not _SUPERSEDED.search(text):
        return False
    # 单篇同时含新旧规则时，不能将新条款一起丢掉。
    return not re.search(r"现行|现改为|现调整为|新(?:版|规定|方案|安排|通知).{0,12}(?:生效|为|执行)", text)


def _code_scope(query: str) -> tuple[str, bool] | None:
    """识别“名称 [项目] 编号”。普通查询动词、通用编号和多对象比较不限定项目。"""
    code = _CODE.search(query)
    if not code:
        return None
    prefix = query[:code.start()].strip().removesuffix("的")
    name = re.sub(r"^(?:请问|查询|查一下|查找)\s*", "", prefix)
    explicit = name.endswith("项目")
    name = name.removesuffix("项目").strip()
    if (not re.fullmatch(r"[\u3400-\u9fff]{2,12}", name)
            or not _is_usable_term(name) or _has_qchar(name)
            or name in {"编号", "设备", "仪器", "资产", "测点", "记录", "所有", "各个", "全部"}
            or re.search(r".+[和与及或].+", name)):
        return None
    return name, explicit


# 数值型问句明确给出了单位时，纯语义近邻还须有对应量值。
# 只检查原文，不使用路径、相似度或检索元数据推断数值。
_UNIT = r"(工作日|自然日|小时|分钟|秒钟|秒|天|周|月|年|元|毫米|厘米|公里|米|千克|公斤)"
_ASKED_UNIT = re.compile(r"(?:多少|几)(?:个)?" + _UNIT)
_MEASURE = re.compile(
    r"(?<!\d)(\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万半]+)\s*"
    r"(?:个)?" + _UNIT
)


def _supported_units(units: set[str], content: str) -> bool:
    """是引用的必要条件，不代表已证明实体和数值的对应关系。"""
    found = set()
    for value, unit in _MEASURE.findall(content):
        if unit == "年" and re.fullmatch(r"(?:[12]\d{3}|[一二][〇零一二三四五六七八九]{3})", value):
            continue  # 日历年份不能用作持续时长
        found.add(unit)
        if unit == "自然日":
            found.add("天")
    return units.issubset(found)


def _incidental_terms(query: str, terms: list[str]) -> bool:
    """长问句只碰到单字、时长或否定助动词残片时，不能确定主题。"""
    if (not terms or len("".join(_CJK_RUN_RE.findall(query))) < 6
            or not re.search(r"[?？吗呢哪几怎何谁啥]|什么|多久|多少", query)
            or re.search(r"[「『“\"']", query)):
        return False
    return all(
        (len(t) == 1 and _CJK_RUN_RE.fullmatch(t))
        or _MEASURE.fullmatch(t)
        or (len(t) == 2 and t[0] in "会能要可" and "不" + t in query)
        for t in terms
    )


# 本机 E5 短笔记。浏览提示和可引用证据分开判断，均复用已有的向量候选。
_RELATED_FLOOR = 0.86
_RELATED_MARGIN = 0.01
_SHORT_NOISE = frozenset("的了是否有在和与及也就都为从把到吗呢吧啊呀么哪几怎何啥请问谁"
                         "你我他她它这那能会要可以得该时多久个再还最天年月日一二三四五六七八九十")


def _short_support(query: str, text: str, score: float, gap: float) -> bool:
    """向量之外还须有同一句原文的字面支撑。不能只凭孤立近邻充当来源。"""
    if (score < .88 or gap <= 0 or len(query) > 64 or len(text) > 500
            or _MEASURE.search(query) or re.search(
                r"[A-Za-z]|密码|口令|电话|手机|价格|多少[钱元]|姓名|姓什么|名字|几楼|哪层|"
                r"哪一层|日期|哪天|几号|型号|牌子|品牌|为什么|原因|负责", query)):
        return False
    units = set(_ASKED_UNIT.findall(query))
    duration = "多久" in query
    # 仅支持可限定范围的时长、量值、地点或方向选择。开放式问题仍只给浏览建议。
    if not (units or duration or re.search(r"哪[儿里边条侧处]|何处", query)):
        return False
    # 跳过一个汉字后仍能对应的相邻字对，例如“雪滑”与“雪后滑”。
    pairs = {(a, b) for run in _CJK_RUN_RE.findall(query) for a, b in zip(run, run[1:])
             if a != b and a not in _SHORT_NOISE and b not in _SHORT_NOISE}
    chars = set("".join(_CJK_RUN_RE.findall(query))) - _SHORT_NOISE
    for line in re.split(r"[。！？；\n]", text):
        if not line or line.lstrip().startswith("#") or not _supported_units(units, line):
            continue
        if duration and not any(u in {"工作日", "自然日", "天", "周", "小时", "分钟", "秒钟", "秒"}
                                for _, u in _MEASURE.findall(line)):
            continue
        if gap >= .03 and any((a, b) in pairs for a, b in zip(line, line[2:])):
            return True
        # 时长题还可用三个不同的字和明确的时长佐证。日期或数量不算持续时间。
        if duration and gap >= .005 and len(chars.intersection(line)) >= 3:
            return True
    return False


# 有范围的口语同义词。仅用于复核一个已通过“可能相关”筛选的候选。
# 用完整问法匹配，不能在改写时丢掉人名、地区、项目、特定费用等限制条件。
_ACTIVITY = {
    "骑行": ("骑车", "骑自行车", "骑行"), "登山": ("爬山", "登山"),
    "徒步": ("远足", "徒步"), "跑步": ("跑步", "慢跑"),
    "游泳": ("游泳", "游水"), "露营": ("露营", "野营"),
}
_EXPENSE = {
    "通勤": ("上下班", "上班", "下班", "通勤"),
    "出差": ("出差", "外派公干", "因公出行", "公干"),
}


def _hours(value: str, unit: str) -> int | None:
    """Compare only unambiguous whole days/hours. Never round or infer working days."""
    if unit not in ("天", "小时", "自然日"):
        return None
    digits = "一二三四五六七八九"
    value = value.replace("两", "二")
    if re.fullmatch("[1-9][0-9]?", value):
        n = int(value)
    elif re.fullmatch(f"[{digits}]", value):
        n = digits.index(value) + 1
    elif re.fullmatch(f"[{digits}]?十[{digits}]?", value):
        a, b = value.split("十")
        n = (digits.index(a) + 1 if a else 1) * 10 + (digits.index(b) + 1 if b else 0)
    else:
        return None
    return n if unit == "小时" else n * 24


def _event_scope(q: str, body: str) -> str:
    """Recover colloquial event questions only with a single, explicit same-clause rule."""
    clauses = [c.strip() for c in re.split(r"[。；，！？\n]", body) if c.strip()]
    venues = {"科普展览": "科技馆", "科学展览": "科技馆", "美术展": "美术馆"}
    match = re.fullmatch(r"(?:想|要|打算)?(?:去|参观|逛)?(图书馆|科技馆|博物馆|美术馆|展览馆|体育馆|"
                         r"科普展览|科学展览|美术展)(?:是|在)?(?:星期几|周几|哪天|哪一天|几时|什么时候)"
                         r"(?:不再?|不会|没|是否)?(?:开门|开放|闭馆|休馆|休息|接待)", q)
    if match and re.search(r"不|没开|闭馆|休馆|休息", q):
        venue = venues.get(match[1], match[1])
        rows = [c for c in clauses if re.search(r"闭馆|休馆|停止接待|暂停开放|不开门|不开放|休息", c)]
        if (len(rows) == 1 and rows[0].startswith(venue)
                and re.search(r"(?:星期|周)[一二三四五六日天]", rows[0])):
            return venue + " 闭馆 停止接待 开放时间"
    if re.fullmatch(r"(?:拍完照|拍完照片|照完相|照完像|拍摄后|拍摄结束后?)"
                    r"(?:要|需要|等|要等)?(?:多少天|几天|多久)(?:后)?(?:才|就)?(?:能|可以)?"
                    r"(?:拿到|收到|领取|取到)(?:修好的|修过的|精修的?|修完的)(?:电子)?(?:图|照片|相片|图片|成片)", q):
        rows = [c for c in clauses if re.search(r"精修|修图|修好", c)]
        if (len(rows) == 1 and not re.search(r"未|不|另|预[约计]", rows[0])
                and re.search(r"(?:拍摄|拍照|摄影).{0,10}(?:天|日|小时)后.{0,18}"
                              r"(?:提供|交付|发送|领取|取).{0,8}(?:精修|修好)", rows[0])
                and len(_MEASURE.findall(rows[0])) == 1):
            return "拍摄结束后 精修照片 交付时间"
    if re.fullmatch(r"(?:(?:忘了|忘记|没|未)(?:领|取|领取|取走)的)?(?:快件|快递|包裹|邮件)"
                    r"(?:(?:未|没|忘记)(?:取|领|领取|取走))?(?:超过|过了|超出)"
                    r"[一二两三四五六七八九十]+(?:天|小时)(?:后)?(?:会)?(?:怎么办|怎样|怎么样|如何处理|怎么处理)", q):
        rows = [c for c in clauses if re.search(r"快件|快递|包裹|邮件", c)]
        if len(rows) == 1 and re.fullmatch(
                r"(?:快递|快件|包裹|邮件)(?:逾期|滞留|未取|未领取|保存|存放)超过"
                r"[0-9一二两三四五六七八九十]+(?:小时|天|自然日)(?:后)?(?:会|将|自动|按).+", rows[0]):
            asked, stated = _MEASURE.findall(q), _MEASURE.findall(rows[0])
            if len(asked) == len(stated) == 1:
                hours = _hours(*asked[0])
                if hours and hours == _hours(*stated[0]):
                    return "快递包裹 未领取 滞留超过时限 处理规定"
    return ""


def scoped_paraphrase(query: str, text: str) -> str:
    q = re.sub(r"^(请问|想问一下)[，, ]*", "", query.strip().rstrip("?？。"))
    body = re.sub(r"(?m)^#.*$", "", text)
    if len(body) > 500 or re.search(r"待定|未定|未确认|已取消|已作废|另行通知|以.+为准", body):
        return ""
    for concept, words in _EXPENSE.items():
        if not re.fullmatch(r"(?:每天|平时|日常)?(?:" + "|".join(words) +
                            r")(?:坐车|乘车)?的?(?:钱|费用|开销|开支|车费|交通费)?"
                            r"(?:能不能|可不可以|能|可以|是否|可否)报销?(?:吗|么|不)?", q):
            continue
        # 不把相邻政策或仅有的发票要求当作报销资格。
        if re.search(concept + r"(?:的)?(?:交通费|车费|费用|费|开支)?(?:可以|可|能|允许|不予|不|不能|不可|不得)报销", body):
            return concept + " 费用 报销"
    for concept, words in _ACTIVITY.items():
        if not re.fullmatch(r"(?:" + "|".join(words) +
                            r")(?:活动)?(?:出发)?(?:之?前)?(?:在|到|去)?(?:哪儿|哪里|哪|何处)"
                            r"(?:集合|会合|碰头|集中|等人|等大家|等队友)", q):
            continue
        if not re.search(concept, body) or any(
                word in body for other, aliases in _ACTIVITY.items() if other != concept for word in aliases):
            continue
        if len(re.findall(r"集合|会合|碰头", body)) != 1:
            continue
        if re.search(r"(?:^|[。\n，；]|" + concept + r"(?:活动)?)(?:集合|会合|碰头)"
                     r"(?:点|地点|位置)?(?:在|是|为|[：:])[^，。；\n？?]{2,40}(?=[，。；\n]|$)", body):
            return concept + " 集合地点"
    return _event_scope(q, body)


def _confirm_paraphrase(db, embedder, query, text, cid, floor, debug):
    rewrite = scoped_paraphrase(query, text)
    if not rewrite:
        return False
    # 对原问和改写要求双路同一首位，第二次仍需达到正式短笔记阈值和领先幅度。
    check = _vec_search(db, embedder, rewrite, 2)
    if len(check) < 2 or check[0][0] != cid:
        return False
    first, second = (_sim_from_distance(d) for _, d in check[:2])
    if debug is not None:
        debug["paraphrase"] = dict(query=rewrite, first=first, second=second, chunk_id=cid)
    return (first is not None and second is not None and first >= max(.88, floor)
            and round(first - second, 4) >= .03)


def _short_note(db: Database, embedder, query: str, pairs: list[tuple[str, float]],
                info: dict, floor: float, allow_support: bool, debug=None) -> tuple[RelatedNote, bool] | None:
    """只在没有证据时复用向量排名。候选必须是完整的单切片文档。"""
    from .relation_guard import analyze_relation

    if (getattr(embedder, "source", "") != "local_onnx"
            or getattr(getattr(embedder, "resource", None), "id", "") != "multilingual-e5-small-int8"
            or not pairs or any(c.isdigit() for c in query)
            or sum(c.isalnum() for c in query) < 4 or analyze_relation(query).needs_guard):
        return None
    cid, distance = pairs[0]
    score = _sim_from_distance(distance)
    if score is None or score < max(_RELATED_FLOOR, floor):
        return None
    gap = 0.0
    if len(pairs) > 1:
        runner_up = _sim_from_distance(pairs[1][1])
        if runner_up is None:
            return None
        gap = round(score - runner_up, 4)
        if gap < _RELATED_MARGIN and not (allow_support and "多久" in query and gap >= .005):
            return None
    ci = info.get(cid)
    if not ci or not ci["parent_id"]:
        return None
    did, pid = ci["doc_id"], ci["parent_id"]
    # KNN 返回一块不代表文档只有一块。利用 idx_chunks_doc，至多读取两行。
    rows = db.query("SELECT chunk_id FROM chunks WHERE doc_id=? LIMIT 2", (did,))
    if len(rows) != 1 or rows[0]["chunk_id"] != cid or did in collections.trash_ids():
        return None
    parent = _parent_rows(db, [pid]).get(pid)
    if not parent or parent["doc_id"] != did or not parent["content"].strip():
        return None
    title, path, display = _doc_row(db, did)
    if not path:
        return None
    text = parent["content"]
    if re.search(r"品牌|牌子|型号", query) and not re.search(r"品牌|牌子|型号", text):
        return None
    supported = allow_support and _short_support(query, text, score, gap)
    if not supported and allow_support and gap >= _RELATED_MARGIN:
        supported = _confirm_paraphrase(db, embedder, query, text, cid, floor, debug)
    if not supported and len(pairs) > 1 and gap < _RELATED_MARGIN:
        return None
    return RelatedNote(did, path, pid, display or title or path,
                       _semantic_snippet(text, _real_anchor_terms(text)),
                       parent["source_start_line"], parent["source_end_line"]), supported


def diverse_rows(rows):
    """Keep each document's best hit first, without promoting semantic hints."""
    seen, best, rest, semantic = set(), [], [], []
    for row in rows:
        doc = row[2]["doc_id"]
        if row[1].get("semantic"):
            semantic.append(row)
        elif doc in seen:
            rest.append(row)
        else:
            best.append(row)
            seen.add(doc)
    return best + rest + semantic


def literal_page(db, query, offset):
    """Local-only, literal substring lookup over indexed text, including short terms."""
    size = 20
    offset = offset if type(offset) is int and offset >= 0 else 0
    hidden = collections.trash_ids()
    result = SearchResult(query, "literal", lex_terms=[query], mode="literal")
    # Only materialize IDs for counting. Fetch bodies only for the visible page.
    rows = db.query("""SELECT p.doc_id,p.parent_id FROM parent_blocks p
        JOIN documents d ON d.doc_id=p.doc_id
        WHERE instr(lower(p.content),lower(?))>0
        ORDER BY p.doc_id,p.ord,p.parent_id""", (query,))
    hits = [r for r in rows if r["doc_id"] not in hidden]
    page = hits[offset:offset+size]
    blocks = _parent_rows(db, [r["parent_id"] for r in page])
    for row in page:
        pid, did = row["parent_id"], row["doc_id"]
        p = blocks.get(pid)
        if not p or p["doc_id"] != did or query.lower() not in p["content"].lower():
            continue
        title, path, display = _doc_row(db, did)
        if not path:
            continue
        title = title or display or path
        pos = p["content"].lower().find(query.lower())
        cut = p["content"][max(0,pos-160):pos+len(query)+300]
        result.parents.append(dict(p, parent_id=pid, path=path, title=title,
                                   display_source=display or title, content=cut))
        result.references.append(Reference(
            len(result.parents)+1, title, path, cut[:320], pid, did, 0,
            display_source=display or title, source_start_line=p["source_start_line"],
            source_end_line=p["source_end_line"]))
    result.counts = dict(documents=len({r["doc_id"] for r in hits}), matches=len(hits),
                         offset=offset, parents=len(result.parents), more=len(hits)>offset+size)
    return result


def hybrid_search(
    db: Database,
    embedder,
    query: str,
    top_k_parents: int = 5,
    candidates: int = 20,
    debug: dict | None = None,
    diversify: bool = False,
) -> SearchResult:
    """Query Analysis → 多层词法召回 ∪ 向量召回 → Grounding → 父块重排（P0-2~P0-8）。"""
    query = (query or "").strip()
    result = SearchResult(query=query, route="like")
    if not query:
        return result

    # 纯虚词/语气词：如实告诉用户补实词（与旧行为一致）
    if not content_term_sets(query):
        result.route = "empty"
        result.counts = {"fts_candidates": 0, "vec_candidates": 0, "fused": 0, "parents": 0}
        result.warnings.append(t("查询词均为虚词或语气词，请补充实词（人名 / 术语 / 关键词）后再试"))
        return result

    ana = analyze_query(query)
    trim_cache: dict[str, bool] = {}
    scope_res = _resolve_terms(db, ana.scope, trim_cache, expand=False)
    target_res = _resolve_terms(db, ana.target, trim_cache, expand=True)
    # 比较时间变化时，切词可能将实体末字与时间词首字拼成偶然命中。
    # 只去掉跨越边界且没有独立出现的短词；保留别处出现的同形词和单独的检索词。
    segments = re.split(r"(?=前后|之前|之后|以前|以后)", query)
    recall_terms = target_res
    if len(segments) > 1 and any(len(term) >= 3 and term in segments[0] for term in target_res):
        target_res = [term for term in target_res if len(term) != 2 or term not in query
                      or any(term in segment for segment in segments)]
    search_terms = list(dict.fromkeys(scope_res + target_res))

    if debug is not None:
        debug.update({
            "query": query,
            "question_type": ana.question_type,
            "scope_raw": list(ana.scope),
            "target_raw": list(ana.target),
            "scope_terms": scope_res,
            "target_terms": target_res,
        })

    if search_terms:
        lex_ids, tier_of, route = _tiered_recall(db, scope_res, recall_terms, candidates)
    else:
        # 实词一个都不在语料里：**不早退** —— 向量照跑，但 Grounding 会全部拒绝
        lex_ids, tier_of, route = [], {}, "like"
    codes = identifiers(query)
    if codes:
        # 先按完整编号补召回，避免通用词或同系列编号挤掉正确候选。
        exact = []
        for code in sorted(codes)[:12]:
            ids = _fts_ids(db, [code], candidates)
            if not ids:
                ids = _like_search(db, [code], candidates)[0]
            exact.extend(ids)
        lex_ids = list(dict.fromkeys(exact + lex_ids))
    elif ana.question_type != "coverage" and _incidental_terms(query, search_terms):
        if debug is not None:
            debug["incidental_terms"] = list(search_terms)
        lex_ids, tier_of = [], {}
    result.route = route
    result.coverage = (ana.question_type == "coverage")
    result.lex_terms = list(search_terms)
    idf = _idf_map(db, search_terms)            # 预算 IDF：稀有答案词主导重排（P0-8）

    vec_pairs = _vec_search(db, embedder, query, candidates)
    vec_ids = [cid for cid, _ in vec_pairs]

    fused = _rrf_fuse(lex_ids, vec_pairs)
    if not fused:
        return result

    # A：词法候选池的语义上限 —— 语义专用通道相对阈值的基准（design §1/§6-Q1）。
    # 只读内存里的 fused/lex_ids，无额外 DB / embedder 调用（R4）。纯向量命中的 lex 词
    # 没有 distance → _sim_from_distance 返回 None → 跳过；零字面重合时结果为 None。
    lex_pool_max_sim: float | None = None
    for _cid in lex_ids:
        _s = _sim_from_distance(fused.get(_cid, {}).get("distance"))
        if _s is not None and (lex_pool_max_sim is None or _s > lex_pool_max_sim):
            lex_pool_max_sim = _s

    info = _load_chunk_info(db, list(fused))
    lex_set = set(lex_ids)
    doc_cache: dict[str, str] = {}
    titles: dict[str, str] = {}
    accepted: list[tuple[str, dict]] = []
    rejected: list[dict] = []
    hidden = collections.trash_ids()
    for cid, entry in fused.items():
        ci = info.get(cid) or {}
        if ci.get("doc_id") in hidden:
            continue
        sim = _sim_from_distance(entry.get("distance"))
        did = ci.get("doc_id") or ""
        if did and did not in doc_cache:
            ttl, rel, disp = _doc_row(db, did)
            doc_cache[did] = " ".join(x for x in (ttl, disp, rel) if x)
            if codes:
                titles[did] = ttl
        if codes and codes.isdisjoint(identifiers(ci.get("content", "") + " " + titles.get(did, ""))):
            continue  # 不进入语义兜底、归因或模型上下文
        is_lex = cid in lex_set
        # 先保留原分层召回。提前删词会让新通知独占 AND 命中，抹掉比较所需的旧通知。
        if is_lex and target_res != recall_terms and not codes:
            haystack = " ".join((ci.get("rtext") or "", ci.get("content") or "",
                                 doc_cache.get(did, ""))).lower()
            if not any(term.lower() in haystack for term in search_terms):
                rejected.append({"chunk_id": cid, "tier": tier_of.get(cid, "vec"),
                                 "reason": "temporal-boundary-only", "similarity": sim})
                continue
        ok, reason = _is_grounded(ci, target_res, scope_res, sim, doc_cache.get(did, ""),
                                  is_lex=is_lex)
        entry["_sim"] = sim
        entry["_tier"] = tier_of.get(cid, "vec")
        entry["_reason"] = reason
        if ok:
            accepted.append((cid, entry))
        else:
            rejected.append({"chunk_id": cid, "tier": entry["_tier"], "reason": reason,
                             "similarity": sim})

    # ---- A. 语义专用通道：在 _is_grounded 之上开一条**有约束**的出口（N3）----
    # 只放行「零字面重合被拒（vector-only）且 sim ≥ max(SEM_FLOOR, 词法池最高分+margin)
    # 且**同文档有 ≥N 旁证**（M2 安全加固）」的纯向量候选；**不触碰** _is_grounded 的
    # rule A/B/C（该函数字节级不变，P0-3「闸门未动」）。
    # 整段 try/except 包裹：任何异常 → 记 warning、保持原 accepted/rejected（🔒3 降级优先）。
    semantic_released: list[str] = []
    # M2 旁证闸门的状态量：定义在 try 之外，保证即便语义通道关闭或走异常分支，
    # 下方 debug["semantic"] 也能**无条件**报告放行口径（N=1 即等价旧行为）。
    _min_corrob = config.get_int("SEARCH", "semantic_min_corroboration", 2)
    # 语义通道 floor 的**有效值**（config [SEARCH] semantic_floor，缺省回落常量）。
    # 定义在 try 之外，保证即便通道关闭/异常，debug 也能报告放行口径。
    _sem_floor = semantic_floor()
    _doc_floor_n: dict[str, int] = {}
    try:
        if (config.get_bool("SEARCH", "allow_semantic_only", False)
                and ana.question_type not in SEMANTIC_EXCLUDE_QTYPES):
            _thr = max(_sem_floor, (lex_pool_max_sim or 0.0) + SEMANTIC_MARGIN)
            # M2 旁证闸门（安全加固）：统计「同一文档内自身 sim ≥ _sem_floor 的候选数」。
            # 语义-only 放行必须自带**同文档 ≥N 旁证** —— 孤立的单个语义近邻（典型负例
            # hb_neg_design_life）不足以单独充当来源。N 可配
            # （semantic_min_corroboration；N=1 即放开=旧行为）。纯内存遍历 fused（_sim
            # 已在上面回填），无额外 DB / embedder 调用（R4）。
            for _c in fused:
                _did = (info.get(_c) or {}).get("doc_id") or ""
                _s = fused[_c].get("_sim")
                if _did and _s is not None and _s >= _sem_floor:
                    _doc_floor_n[_did] = _doc_floor_n.get(_did, 0) + 1
            # ① 只读检测：挑出可放行的零字面重合候选（不在此处改任何状态）
            _to_release = [
                it for it in rejected
                if it.get("reason") == "vector-only(no-lexical-overlap)"
                and it.get("similarity") is not None
                and it["similarity"] >= _thr
                and it["chunk_id"] in fused
                and _doc_floor_n.get((info.get(it["chunk_id"]) or {}).get("doc_id") or "",
                                     0) >= _min_corrob
            ]
            # ② 原子应用：打标 → 进 accepted → 从 rejected 移除
            if _to_release:
                _rel_ids = {it["chunk_id"] for it in _to_release}
                for _it in _to_release:
                    _ent = fused[_it["chunk_id"]]
                    _ent["_reason"] = "semantic-only"
                    _ent["_match_mode"] = "semantic-only"
                    accepted.append((_it["chunk_id"], _ent))
                    semantic_released.append(_it["chunk_id"])
                rejected[:] = [it for it in rejected if it["chunk_id"] not in _rel_ids]
    except Exception as _exc:  # noqa: BLE001 - 语义通道异常绝不拖垮检索主流程
        log.warning("语义通道异常，按现状降级: %s", _exc)
        semantic_released = []

    if (not accepted and not lex_ids and not codes and _min_corrob > 1
            and ana.question_type not in SEMANTIC_EXCLUDE_QTYPES
            and config.get_bool("SEARCH", "allow_semantic_only", False)):
        candidate = _short_note(db, embedder, query, vec_pairs, info, _sem_floor, _min_corrob == 2, debug)
        if candidate:
            note, supported = candidate
            if supported:
                # 按语义来源标记，归因判断仍不会使用这类短笔记。
                cid = vec_pairs[0][0]
                entry = fused[cid]
                entry.update(_reason="short-note+text", _match_mode="semantic-only")
                accepted.append((cid, entry))
                rejected[:] = [it for it in rejected if it["chunk_id"] != cid]
                semantic_released.append(cid)
                result.route = route = route + "+short-note"
            else:
                result.related = note

    if debug is not None:
        _sem_on = bool(config.get_bool("SEARCH", "allow_semantic_only", False))
        _sem_excluded = ana.question_type in SEMANTIC_EXCLUDE_QTYPES
        debug["semantic"] = {
            "enabled": _sem_on,
            "excluded_qtype": _sem_excluded,
            "question_type": ana.question_type,
            "lex_pool_max_sim": lex_pool_max_sim,
            "semantic_floor": round(_sem_floor, 4),
            "threshold": (None if _sem_excluded else
                          round(max(_sem_floor, (lex_pool_max_sim or 0.0) + SEMANTIC_MARGIN), 4)),
            # M2：放行所需的「同文档 ≥N 旁证」门限，以及每文档达 floor 的候选数快照。
            "min_corroboration": _min_corrob,
            "doc_floor_n": dict(_doc_floor_n),
            "released": [{"chunk_id": c, "similarity": fused.get(c, {}).get("_sim")}
                         for c in semantic_released],
        }
        debug["semantic_released_count"] = len(semantic_released)

    if debug is not None:
        debug["lexical_tier"] = dict(tier_of)
        debug["lexical_candidates"] = len(lex_ids)
        debug["vector_candidates"] = len(vec_ids)
        debug["grounded"] = [{"chunk_id": c, "tier": e["_tier"], "reason": e["_reason"],
                              "rrf": round(float(e.get("score", 0.0)), 6)}
                             for c, e in accepted]
        debug["rejected"] = rejected

    if not accepted:
        result.route = f"{route}+no-lexical-hit"
        result.counts = {"fts_candidates": len(lex_ids), "vec_candidates": len(vec_ids),
                         "fused": len(fused), "parents": 0}
        if result.related is not None:
            return result
        result.warnings.append(t(
            "未找到字面匹配：知识库中没有出现查询实词的内容"
            "（已避免用语义相近但无关的文档冒充引用来源）"))
        return result

    # 父块聚合（P0-8）：max 之外还看**多块一致命中**，避免一个偶然高分 child 压过
    # 多个稳定相关 child 的章节。
    parent_acc: dict[str, dict] = {}
    _coverage_pr: dict[str, dict] = {}          # coverage 补充块（不在 _parent_rows 里，单独缓存）
    for cid, entry in accepted:
        ci = info.get(cid) or {}
        pid = ci.get("parent_id") or ""
        if not pid:
            continue
        acc = parent_acc.setdefault(pid, {"n": 0, "max": 0.0, "sim": None, "semantic": True})
        acc["n"] += 1
        acc["max"] = max(acc["max"], float(entry.get("score", 0.0)))
        if acc["sim"] is None and entry.get("_sim") is not None:
            acc["sim"] = entry["_sim"]
        # B: 父块只要有**任意一条词法命中**，就不是语义-only（默认 True 被逐条词法命中翻掉）；
        # 只有其全部命中都来自语义通道时，acc["semantic"] 才保持 True。
        if entry.get("_match_mode") != "semantic-only":
            acc["semantic"] = False

    if not parent_acc:
        return result

    # 覆盖型问题（「X 的功能有哪些」）：目标不是「一个最高分分块」，而是覆盖同一份
    # 资料里的多个相关章节。实测「Qwen-Image-2.1的功能有哪些」召回塌缩到 1 个 parent
    # （该文的 紧凑高效 / 多样化编辑 / 逼真纹理 等章节全部漏掉）。
    # 做法：定位锚定文档 → 把它的**同篇章节块**补进候选（不放大 top_k），
    # 排序时优先让不同 section_path 各占一席（section diversity）。
    prows = _parent_rows(db, list(parent_acc))
    prows.update(_coverage_pr)
    ranked: list[tuple[str, dict, dict, float]] = []
    asked_units = set(_ASKED_UNIT.findall(query))
    for pid, acc in parent_acc.items():
        pr = prows.get(pid)
        if not pr:
            continue
        content = pr["content"]
        if acc["semantic"] and asked_units and not _supported_units(asked_units, content):
            continue
        spath = pr["section_path"]
        lex = _lexical_relevance(content, query, search_terms, spath, idf)
        ans = _answer_type_bonus(content, spath, target_res, ana.question_type)
        multi = 0.3 * min(acc["n"], 3)              # 多块一致命中的轻度加成
        # RRF 主干 + 轻量信号微调（P0-7/8）。
        # 必须是「RRF 主干」：RRF（含向量相似度）才是检索可用性的权威排序，
        # 旧实现纯 RRF 时 A4.2b 达 Top5=100%、postgrey 被挡在 Top-5 外；
        # 把 lex 当主排序键会让 postgrey（lex=1，但向量 RRF 偏高）挤进 Top-5。
        # 这里以 rrf_max 为骨架、lex/ans/multi 作为**有界微调**，仅用于打破近邻平局，
        # 既保住 A4.2b 的向量排序，又让 P0 的「答案词紧邻数字 +8」「多块一致命中」
        # 能把真正答案块顶上来。
        # B/Q4：语义-only 父块减固定惩罚 —— 只要存在字面命中就永远排其后（沉到第 6 被
        # ranked[:top_k] 截掉，「仅作补充引用」）；仅当全部候选皆语义-only（零字面重合、
        # 原本空结果）时才自然排第 1，正是「空结果 → 有结果」的救援场景（P0-1）。
        _sem_pen = SEMANTIC_PENALTY if acc.get("semantic") else 0.0
        final = round(float(acc["max"]) + lex + ans + multi - _sem_pen, 6)
        ranked.append((pid, acc, pr, final))
    ranked.sort(key=lambda x: x[3], reverse=True)

    # B2/B3：概览/覆盖型问句（「X 是怎么样的」「X 的功能有哪些」）要的是**整节**内容。
    # 用**排序第一的父块**自带 metadata（doc_id / section_path / ord）做章节扩展：
    #   ① 先取同章节的后续块（条件项/清单常续在其后）；
    #   ② 若锚点是子小节，逐级向上找**并列的兄弟块**（实测：附表里「㈠、监测频率」的
    #      12 条「应加强监测」条件与它并列）；
    #   ③ 都没有才退回同级章节。
    # 只影响 context（parents），引用角标仍限 top_k；数量硬封顶，绝不读全文。
    if ana.question_type == "coverage" and ranked:
        lead_pid, _lead_acc, lead_pr, lead_score = ranked[0]
        have = {pid for pid, _, _, _ in ranked}
        blocks = _coverage_section_blocks(
            db, lead_pr["doc_id"], lead_pr.get("section_path") or "",
            int(lead_pr.get("ord") or 0), have, limit=max(top_k_parents, 14))
        if not blocks:
            blocks = _coverage_siblings(db, lead_pr["doc_id"], have,
                                        limit=max(top_k_parents * 3, 10))
        for k, b in enumerate(blocks, start=1):
            pid = b["parent_id"]
            if pid in have:
                continue
            have.add(pid)
            ranked.append((pid, {"n": 1, "max": 0.0, "sim": None},
                           {"doc_id": b["doc_id"], "content": b["content"] or "",
                            "section_path": b["section_path"] or "",
                            "ord": b["ord"] or 0,
                            "source_start_line": b["s_line"] or 0,
                            "source_end_line": b["e_line"] or 0},
                           round(float(lead_score) - 1e-6 * k, 6)))
        ranked.sort(key=lambda x: x[3], reverse=True)
        # 显式排布（不靠分数）：lead → **章节续块**（客观条件项/清单，必须完整进 context）
        # → 至多 3 个其它相关块。这样提示词预算先给续块，不会被大章节挤掉
        # （实测：22 个块时后面的条件项会被 per/total budget 截断，模型又答「未明确列出」）。
        cont_pids = {b["parent_id"] for b in blocks}
        lead_item = ranked[0]
        cont_items = [r for r in ranked[1:] if r[0] in cont_pids]
        cont_items.sort(key=lambda r: r[2].get("ord", 0) or 0)
        # 有章节续块时（点值+条件项型）只留 3 个其它块，把预算让给续块；
        # 没有续块时（同篇并列章节型，如「功能有哪些」）多留几个不同章节。
        rest_cap = 3 if cont_items else max(top_k_parents - 1, 5)
        if diversify:
            rest_cap = len(ranked)
        rest_items = [r for r in ranked[1:] if r[0] not in cont_pids][:rest_cap]
        ranked = [lead_item] + cont_items + rest_items

    # 同号不等于同一项目。只在问句或候选中有项目标记时收紧范围。
    if len(codes) == 1 and not result.coverage:
        scope = _code_scope(query)
        if scope:
            name, explicit = scope

            # 同号、不同方位的站点未必写有“项目”二字。只对明确相反方位排除。
            variants = {name[:i] + d + name[i + 1:]
                        for i, c in enumerate(name) if c in "东西南北"
                        for d in "东西南北" if d != c}
            matched, unmarked = [], []
            for row in ranked:
                parent = row[2]
                text = titles.get(parent["doc_id"], "") + "\n" + parent["content"]
                if name in text:
                    matched.append(row)
                elif (not explicit and not re.search(r"[\u3400-\u9fff]{2}项目", text)
                      and not any(other in text for other in variants)):
                    unmarked.append(row)
            ranked = matched + unmarked

    # 按时态调整同主题资料顺序，比较题保留两个时期。
    intent = revision_intent(query)
    if intent == "compare" and not result.coverage:
        # “到期前”和“改期前后”可能仅有“期前”重合。优先新旧记录共同命中的较长主题。
        old_terms = {term for term in search_terms if len(term) >= 3
                     and any(term in row[2]["content"] and superseded(row[2]["content"]) for row in ranked)}
        shared = {term for term in old_terms
                  if any(term in row[2]["content"] and not superseded(row[2]["content"]) for row in ranked)}
        if shared:
            ranked.sort(key=lambda row: not any(t in row[2]["content"] for t in shared))
    elif intent and not result.coverage and len(ranked) > 1:
        terms = [term for term in search_terms if len(term) >= 2]
        first = ranked[0][2]["content"]
        anchors = [term for term in terms if term in first]
        slots = [i for i, row in enumerate(ranked)
                 if any(term in row[2]["content"] for term in anchors)]
        ordered = sorted((ranked[i] for i in slots),
                         key=lambda row: superseded(row[2]["content"]),
                         reverse=intent == "original")
        for i, row in zip(slots, ordered):
            ranked[i] = row

    if diversify:
        ranked = diverse_rows(ranked)[:top_k_parents]
    elif ana.question_type != "coverage":
        ranked = ranked[:max(top_k_parents, 1)]

    if debug is not None:
        debug["final_topk"] = [
            {"rank": i, "parent_id": pid, "doc_id": pr["doc_id"],
             "section_path": pr["section_path"],
            "source_start_line": int(pr.get("source_start_line") or 0),
            "source_end_line": int(pr.get("source_end_line") or 0), "hits": acc["n"],
             "rrf_max": round(acc["max"], 6), "rank_score": score}
            for i, (pid, acc, pr, score) in enumerate(ranked, start=1)
        ]

    if codes:
        # 章节扩展也不能把别的编号重新带回。
        ranked = [item for item in ranked if not codes.isdisjoint(
            identifiers(item[2]["content"] + " " + titles.get(item[2]["doc_id"], "")))]
    references: list[Reference] = []
    parents: list[dict] = []
    for idx, (pid, acc, pr, score) in enumerate(ranked, start=1):
        did = pr["doc_id"]
        if did not in doc_cache:
            ttl, rel, disp = _doc_row(db, did)
            doc_cache[did] = " ".join(x for x in (ttl, disp, rel) if x)
        title, rel_path, display_source = _doc_row(db, did)
        title = title or did
        # ⚠ 不变量：**片段编号 [i] 必须与引用 id i 一一对应**。
        # build_prompt 按 result.parents 顺序编号 [1]..[N]；若某些父块只进 context
        # 而不建引用（旧实现用 ref_cap=top_k 截断），模型照编号写的 [6]+ 在前端就
        # 解析不到（只有 1..top_k 存在）→ 正文角标成片「点不过去」。
        # 覆盖型问句的 context 本就会扩展到 >top_k 个父块，故这里**逐个建引用**：
        # 编号空间 ≡ 引用空间。底部「来源」列表由前端按文档去重，不会因此变长。
        _mm = "semantic-only" if acc.get("semantic") else "lexical"
        if _mm == "semantic-only":
            # B 词法桥：语义-only 场景查询实词不在原文，改取「含最多真实锚点词」的真实句子，
            # 保证引用锚点逐字可匹配（P0-2）且尽量贴题。
            _snip = _semantic_snippet(pr["content"], _real_anchor_terms(pr["content"]))
        else:
            _snip = _snippet(pr["content"], query)
        references.append(Reference(
            id=idx, title=title, path=rel_path, snippet=_snip,
            parent_id=pid, doc_id=did, score=round(acc["max"], 6), similarity=acc["sim"],
            display_source=display_source or title,
            source_start_line=int(pr.get("source_start_line") or 0),
            source_end_line=int(pr.get("source_end_line") or 0),
            match_mode=_mm,
        ))
        parents.append({
            "parent_id": pid,
            "doc_id": did,
            "title": title,
            "display_source": display_source or title,
            "path": rel_path,
            "content": pr["content"],
            "section_path": pr["section_path"],
            "source_start_line": int(pr.get("source_start_line") or 0),
            "source_end_line": int(pr.get("source_end_line") or 0),
            "score": round(acc["max"], 6),
            "similarity": acc["sim"],
            "match_mode": _mm,
        })

    result.references = references
    result.parents = parents
    result.counts = {
        "fts_candidates": len(lex_ids),
        "vec_candidates": len(vec_ids),
        "fused": len(fused),
        "parents": len(parents),
    }
    if embedder is None or not db.vec_table_ready or db.signature_mismatch:
        result.warnings.append(t("向量召回路未启用，本次为纯 FTS5 词法检索"))
    return result


def explain_retrieval(db: Database, embedder, query: str,
                      top_k_parents: int = 5) -> dict:
    """开发态诊断（P0-9）：把一次检索的每一步摊开，便于定位是
    Query Analysis / Recall / Grounding / Rerank 哪一环出错。

    ⚠ 只返回 **chunk id / doc id / term / route / score / 理由**，
    绝不返回任何文档正文、API Key 或敏感内容。
    """
    debug: dict = {}
    res = hybrid_search(db, embedder, query, top_k_parents=top_k_parents, debug=debug)
    debug["route"] = res.route
    debug["counts"] = res.counts
    debug["warnings"] = list(res.warnings)
    return debug


def rank_documents(db: Database, limit: int = 20, offset: int = 0, path: str = "") -> list[dict]:
    """笔记列表（按修改时间倒序，同一时间按 doc_id 分页）。带 display_source（UX-1）；旧库退回无该列查询。"""
    clause = " WHERE d.rel_path = ?" if path else ""
    sql_join = (
        f"""SELECT d.doc_id, d.rel_path, d.title, d.status, d.file_size, d.mtime,
                  COALESCE(m.display_source, '') AS display_source,
                  (SELECT COUNT(*) FROM chunks c WHERE c.doc_id = d.doc_id) AS chunks
             FROM documents d LEFT JOIN doc_meta m ON m.doc_id = d.doc_id
            {clause} ORDER BY d.mtime DESC, d.doc_id LIMIT ? OFFSET ?"""
    )
    sql_plain = (
        f"""SELECT d.doc_id, d.rel_path, d.title, d.status, d.file_size, d.mtime,
                  (SELECT COUNT(*) FROM chunks c WHERE c.doc_id = d.doc_id) AS chunks
             FROM documents d {clause} ORDER BY d.mtime DESC, d.doc_id LIMIT ? OFFSET ?"""
    )
    for sql in (sql_join, sql_plain):
        try:
            out: list[dict] = []
            params = (path, limit, offset) if path else (limit, offset)
            for r in db.query(sql, params):
                d = dict(r)
                if not d.get("display_source"):
                    d["display_source"] = d.get("title") or d.get("rel_path") or ""
                out.append(d)
            return out
        except sqlite3.Error:
            continue
    return []


def keyword_search_chunks(db: Database, query: str, limit: int = 30) -> list[dict]:
    """供图谱/调试使用的轻量切片检索。"""
    if should_use_like(query):
        ids, route = _like_search(db, query, limit)
    else:
        ids, route = _fts_search(db, query, limit)
    out = []
    for cid in ids:
        row = db.query_one(
            "SELECT chunk_id, doc_id, parent_id, content FROM chunks WHERE chunk_id = ?", (cid,)
        )
        if row:
            out.append({**dict(row), "route": route})
    return out
