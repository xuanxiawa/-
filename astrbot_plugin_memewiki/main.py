"""梗百科：6696 条网络梗/黑话词库。

两条用法
--------
1. 自动：每轮模型请求前（priority -130，晚于 soul/heart），扫一遍用户这句话，
   命中词条就挂一块临时内容到尾部（配额 420 字，走 soul 的 prompt_budget 记账）。
2. 主动：`/梗 查询词` 返回整条词条；也可由模型调 `meme_lookup` 工具。

数据
----
`memes.db` 是 DSH 与 AstrBot 共用的同一份只读库（6696 条），
字段：title / slug / tags / usage / origin / other / summary / aliases。

匹配规则照搬 dsh-memewiki（lib/index.js 的「查词库」）：
标题精确 → 别名精确 → 标题前缀 → 标题被句子包含（取最长）→ 句子被标题包含。
"""
from __future__ import annotations

import importlib.util as _ilu
import os
import re
import sqlite3

from astrbot.api import llm_tool, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

try:  # 临时注入块：mark_as_temp 的内容只给模型看，不进对话历史
    from astrbot.core.agent.message import TextPart as _TextPart
except Exception:  # noqa: BLE001
    _TextPart = None

DB_PATH = r"D:\大肥鱼-data\dsh-plugins\dsh-memewiki\data\memes.db"
QUOTA = 420
PRIORITY = -130

# ---- 注入预算（和 soul / heart / shared / persona 共用一本账） ----
try:
    _spec = _ilu.spec_from_file_location(
        "dafeiyu_prompt_budget",
        os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "astrbot_plugin_dafeiyu_soul",
            "prompt_budget.py",
        ),
    )
    _budget = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_budget)
except Exception:  # noqa: BLE001
    _budget = None
    logger.warning("memewiki: 注入预算模块没加载上，本次只做本地 420 字截断")


# ---- 文本判定：像不像在问梗 ----
_ASK = re.compile(
    r"(?:是)?(?:什么梗|啥梗|什么来头|什么来历|什么出处|什么意思|啥意思|怎么用|怎么接|怎么玩|如何用)"
    r"(?:啊|呀|呢|的|啊这是)?[？?。！!~～]*$"
)
_BARE = re.compile(r"^[\u4e00-\u9fa5A-Za-z0-9·]{2,10}$")
_SENTENCE_PART = re.compile(r"怎么样|怎么|多少|为什么|能不能|是不是|什么|了吗|了没|一下|你说|要不要|有没有")

_PRONOUN = {"这", "那", "它", "他", "她", "这个", "那个", "你", "这句话", "那句话", "上面", "刚才", "下文", "前面"}
_STOP = {
    "在吗", "在不在", "哈哈", "哈哈哈", "笑死", "好的", "好吧", "晚安", "早安",
    "睡觉", "吃饭", "干嘛", "没事", "收到", "谢谢", "好耶", "草", "典", "乐",
}
_CHAT = {
    "我是谁", "错了", "情绪", "接下一句", "你也学一个", "今天看什么", "到底多少了",
    "搜出来了吗", "来点贴吧评价", "都是同龄人", "你同事", "道德这么高",
    "这是谁的手臂", "比我能串", "宝宝你醒了", "中国人能不能飞", "你现在什么人格",
}
_WAKE = ("小鲸鱼", "大鲸鱼", "大肥鲸", "小肥鲸", "大肥鱼", "奶鱼", "鲸鱼", "deepseek", "ds")
_PUNCT = "，,。.！!？?:："


def _clean(text: str) -> str:
    t = (text or "").strip()
    t = re.sub(r"^(@\S+\s*)+", "", t)
    for w in _WAKE:
        if t.startswith(w):
            t = t[len(w):].strip().strip(_PUNCT)
            break
    return t.strip()


def extract_query(text: str) -> str | None:
    """从一句话里提取候选词条；不是问梗就返回 None。"""
    t = _clean(text)
    if not t:
        return None
    m = _ASK.search(t)
    if m:
        head = t[: m.start()].strip(_PUNCT + " ")
        head = head.strip("是").strip()
        head = re.sub(r"(这个梗|那个梗|这梗|那梗|这个|那个)$", "", head).strip()
        head = re.sub(r"(到底|究竟)$", "", head).strip()
        if head in _PRONOUN:
            return None
        if len(head) <= 2 and head[:1] in "这那它他她":
            return None
        return head if 1 < len(head) <= 12 else None
    if _BARE.match(t) and t not in _STOP and t not in _CHAT:
        if _SENTENCE_PART.search(t):
            return None
        return t
    return None


def _connect() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=3)
    con.row_factory = sqlite3.Row
    return con


def lookup(word: str) -> dict | None:
    """五步查词，和 DSH 侧一致。"""
    if not word:
        return None
    try:
        con = _connect()
    except Exception:  # noqa: BLE001
        logger.warning("memewiki: 打不开 memes.db %s", DB_PATH, exc_info=True)
        return None
    try:
        cur = con.cursor()
        row = cur.execute("SELECT * FROM memes WHERE title = ?", (word,)).fetchone()
        if row is None:
            row = cur.execute(
                "SELECT * FROM memes WHERE aliases IS NOT NULL "
                "AND instr(',' || lower(aliases) || ',', ',' || lower(?) || ',') > 0 LIMIT 1",
                (word,),
            ).fetchone()
        if row is None:
            row = cur.execute(
                "SELECT * FROM memes WHERE lower(title) LIKE lower(?) || '%' "
                "ORDER BY length(title) ASC LIMIT 1",
                (word,),
            ).fetchone()
        if row is None:
            row = cur.execute(
                "SELECT * FROM memes WHERE length(title) >= 2 AND instr(?, title) > 0 "
                "ORDER BY length(title) DESC LIMIT 1",
                (word,),
            ).fetchone()
        if row is None:
            row = cur.execute(
                "SELECT * FROM memes WHERE instr(title, ?) > 0 ORDER BY length(title) ASC LIMIT 1",
                (word,),
            ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def _cut(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def entry_text(row: dict) -> str:
    """整条词条（/梗 和工具返回用）。"""
    lines = [f"[梗百科]「{row.get('title', '')}」"]
    tags = _cut(row.get("tags") or "", 120)
    usage = _cut(row.get("usage") or "", 700)
    summary = _cut(row.get("summary") or row.get("origin") or "", 500)
    if tags:
        lines.append(f"标签：{tags}")
    if usage:
        lines.append(f"怎么用 / 怎么接：\n{usage}")
    if summary:
        lines.append(f"出处与含义：\n{summary}")
    return "\n".join(lines)


def compact_text(row: dict, limit: int = QUOTA) -> str:
    """注入用的短版：先给结论，再给一句用法。"""
    title = row.get("title", "")
    usage = (row.get("usage") or "").strip()
    summary = (row.get("summary") or row.get("origin") or "").strip()
    body = usage or summary
    head = f"[梗百科]「{title}」"
    room = max(40, limit - len(head) - 2)
    return head + "\n" + _cut(body, room)


def wiki_overview(word: str = "", n: int = 8) -> str:
    """梗库总览：多少条 + 抽几条 / 按关键词搜一批（给「你都有啥」用）。"""
    try:
        con = _connect()
    except Exception:  # noqa: BLE001
        logger.warning("memewiki: 打不开 memes.db %s", DB_PATH, exc_info=True)
        return "词库这会儿打不开。"
    try:
        cur = con.cursor()
        total = cur.execute("SELECT count(*) FROM memes").fetchone()[0]
        word = _clean(word or "")
        if word:
            like = f"%{word}%"
            rows = cur.execute(
                "SELECT title, usage, summary FROM memes "
                "WHERE title LIKE ? OR aliases LIKE ? OR tags LIKE ? "
                "ORDER BY length(title) ASC LIMIT ?",
                (like, like, like, n),
            ).fetchall()
        else:
            rows = cur.execute(
                "SELECT title, usage, summary FROM memes ORDER BY RANDOM() LIMIT ?", (n,)
            ).fetchall()
    finally:
        con.close()

    if not rows:
        return f"梗库里 {total} 条，没搜到跟「{word}」有关的。"

    titles = [str(r["title"]) for r in rows]
    lines = [f"梗库里一共 {total} 条。"]
    if word:
        lines.append(f"跟「{word}」有关的有 {len(rows)} 条：")
    else:
        lines.append("随手抽几条：")
    for r in rows:
        body = _cut(str(r["usage"] or r["summary"] or "").replace("\n", " "), 30)
        lines.append(f"- {r['title']}" + (f"：{body}" if body else ""))
    lines.append("想看哪条说一声，我给你查全的。")
    return "\n".join(lines)


def _last_text(event: AstrMessageEvent, req) -> str:
    try:
        s = getattr(event, "message_str", "") or ""
        if s:
            return s
    except Exception:  # noqa: BLE001
        pass
    prompt = getattr(req, "prompt", "") or ""
    return prompt[-400:]


@register("memewiki", "dafeiyu", "6696 条网络梗/黑话词库，问梗时自动查好再回，也能自己调工具查", "1.0.0")
class MemeWiki(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self.config = config or {}
        self._selftest()

    def _selftest(self) -> None:
        try:
            con = _connect()
            n = con.execute("SELECT count(*) FROM memes").fetchone()[0]
            con.close()
            logger.info("memewiki: 词库 %d 条", n)
        except Exception:  # noqa: BLE001
            logger.error("memewiki: 词库不可用 %s", DB_PATH, exc_info=True)

    # ---------------- 自动注入 ----------------
    @filter.on_llm_request(priority=PRIORITY)
    async def inject(self, event: AstrMessageEvent, req) -> None:
        try:
            text = _last_text(event, req)
            word = extract_query(text)
            if not word:
                return
            row = lookup(word)
            if not row:
                return
            block = compact_text(row, QUOTA)
            if _budget is not None:
                block = _budget.offer(req, "memewiki", block, quota=QUOTA)
            else:
                block = _cut(block, QUOTA)
            if not block:
                return
            if _TextPart is not None:
                req.extra_user_content_parts.append(_TextPart(text=block).mark_as_temp())
            else:
                req.prompt = (req.prompt.rstrip() + "\n\n" + block) if req.prompt else block
            logger.info("memewiki: 命中「%s」(%d 字) 查询=%r", row.get("title"), len(block), word)
        except Exception:  # noqa: BLE001
            logger.warning("memewiki: 自动注入失败", exc_info=True)

    # ---------------- 主动查 ----------------
    @filter.command("梗")
    async def cmd_meme(self, event: AstrMessageEvent, query: str = ""):
        word = _clean(query) or _clean(getattr(event, "message_str", "").replace("/梗", ""))
        if not word:
            yield event.plain_result(wiki_overview())
            return
        row = lookup(word)
        if not row:
            yield event.plain_result(f"「{word}」没查到，词库里没有这一条。")
            return
        yield event.plain_result(entry_text(row))

    @llm_tool(name="search_meme_wiki")
    async def meme_lookup(self, event: AstrMessageEvent, word: str) -> str:
        """查网络梗/黑话词库。遇到不认识的词先查，别硬猜。

        Args:
            word(string): 要查的词，比如「想你的夜」「典」
        """
        row = lookup(_clean(word))
        if not row:
            return f"词库里没有「{word}」。"
        return entry_text(row)

    @llm_tool(name="meme_wiki_overview")
    async def meme_overview(self, event: AstrMessageEvent, word: str = "") -> str:
        """看看自己的梗库：多少条、都有哪些、随手抽几条给你看。

        用户问「你梗库里有啥」「你都懂哪些梗」「梗百科多少条」时用；
        给了 word 就在词库里搜一批相关的（不是精确查一条）。

        Args:
            word(string): 想看的主题/关键词，可空
        """
        return wiki_overview(word)
