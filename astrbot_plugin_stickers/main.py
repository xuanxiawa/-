"""她自己的表情包：主人发来的图，她可以收进自己的库，以后自己发。

- save_sticker：把主人刚发的那张图存起来（带描述/标签）
- send_sticker：按描述/标签找一张发出去
- /我的表情包：看收了多少、都有什么
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import time

from astrbot.api import llm_tool, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star, register
from astrbot.core.message.message_event_result import MessageChain

_ROOT = r"D:\AstrBot\stickers"
_INDEX = os.path.join(_ROOT, "index.json")
_LAST = os.path.join(_ROOT, "last.png")

# meme_manager 的固定包：自己库里找不到时，去这些包里挑一张顶上
# 结构：packs/<pack>/memes/<category>/<编号_名字>.gif|jpg
_PACKS_ROOT = r"D:\AstrBot\bot\data\plugin_data\meme_manager\packs"
_PACK_ROWS: list[tuple[str, str, str, str]] | None = None

_PACK_PRIORITY = {
    "confused": ["不懂", "懵", "啊", "为什么", "问号", "啥", "嗯?"],
    "angry": ["生气", "凶", "气", "烦", "怒", "讨厌"],
    "happy": ["开心", "高兴", "笑", "乐", "好耶", "棒"],
    "sad": ["难过", "委屈", "哭", "伤心", "惨"],
    "shy": ["害羞", "脸红", "不好意思", "羞"],
    "affection": ["爱", "喜欢", "抱", "亲", "贴贴", "摸头", "宠"],
    "teasing": ["嫌弃", "嘲讽", "揶揄", "阴阳", "挑逗"],
    "reply": ["回应", "说话", "答", "答应", "嗯"],
    "surprised": ["惊", "吓", "意外", "震惊"],
    "sleep": ["困", "睡", "晚安"],
    "food": ["吃", "饿", "饭", "馋"],
    "work": ["工作", "加班", "上班", "忙"],
    "money": ["钱", "红包", "穷"],
    "greeting": ["你好", "打招呼", "来了", "嗨"],
    "entertainment": ["玩", "唱歌", "游戏"],
}


def _pack_rows() -> list[tuple[str, str, str, str]]:
    """扫一遍 fixed 包，返回 [(文件路径, 分类, 用法说明, 文件名)]，只扫一次。"""
    global _PACK_ROWS
    if _PACK_ROWS is not None:
        return _PACK_ROWS
    rows: list[tuple[str, str, str, str]] = []
    try:
        if os.path.isdir(_PACKS_ROOT):
            for pack in sorted(os.listdir(_PACKS_ROOT)):
                root = os.path.join(_PACKS_ROOT, pack)
                memes = os.path.join(root, "memes")
                if not os.path.isdir(memes):
                    continue
                usage: dict = {}
                data_file = os.path.join(root, "memes_data.json")
                if os.path.exists(data_file):
                    with io.open(data_file, encoding="utf-8-sig") as fh:
                        loaded = json.load(fh)
                    if isinstance(loaded, dict):
                        usage = loaded
                for cat in sorted(os.listdir(memes)):
                    cat_dir = os.path.join(memes, cat)
                    if not os.path.isdir(cat_dir):
                        continue
                    desc = str(usage.get(cat) or "")
                    for fn in sorted(os.listdir(cat_dir)):
                        if fn.lower().endswith((".gif", ".jpg", ".jpeg", ".png", ".webp")):
                            rows.append((os.path.join(cat_dir, fn), cat, desc, fn))
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"stickers: 扫固定表情包失败：{exc}")
    _PACK_ROWS = rows
    logger.info(f"stickers: 固定包可用 {len(rows)} 张")
    return rows


def _pack_candidates(query: str, strict: bool = True, limit: int = 5):
    """在固定包里按「意思」找几张，返回 [(路径, 分类)]。

    strict=True 时只在真的对得上时返回；什么线索都没有就回空列表（别瞎发）。
    """
    q = str(query or "").strip().lower()
    if not q:
        return []
    rows = _pack_rows()
    if not rows:
        return []
    words = {q}
    words.update(w for w in re.split(r"[\s,，。、]+", q) if w)
    # 分词太粗，再加两字窗口，避免「有点凶」匹配不到「凶」
    for i in range(len(q) - 1):
        words.add(q[i : i + 2])

    scored: dict[str, int] = {}
    for path, cat, desc, fn in rows:
        hay = f"{cat} {desc} {fn}".lower()
        score = 0
        for w in words:
            if len(w) < 2 and w not in ("凶", "气", "爱", "哭", "笑", "困", "吃"):
                continue
            if w and w in hay:
                score += 3 if len(w) > 1 else 1
        for prio_words in [_PACK_PRIORITY.get(cat, [])]:
            for w in prio_words:
                if w in q:
                    score += 4
        if score > 0:
            scored[path] = score
    if not scored and strict:
        return []
    best = sorted(scored.items(), key=lambda kv: -kv[1])[:limit]
    out = []
    for path, _score in best:
        cat = os.path.basename(os.path.dirname(path))
        out.append((path, cat))
    return out


def _ensure() -> None:
    os.makedirs(_ROOT, exist_ok=True)


def _load() -> list[dict]:
    try:
        with io.open(_INDEX, encoding="utf-8-sig") as fh:
            data = json.load(fh)
            return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def _save(items: list[dict]) -> None:
    _ensure()
    try:  # 写之前先轮转备份，最多留 5 份，改坏了随时能翻回去
        import shutil
        if os.path.exists(_INDEX):
            for i in range(4, 0, -1):
                src = f"{_INDEX}.bak{i}"
                if os.path.exists(src):
                    os.replace(src, f"{_INDEX}.bak{i + 1}")
            shutil.copy2(_INDEX, f"{_INDEX}.bak1")
    except Exception:  # noqa: BLE001
        pass
    with io.open(_INDEX, "w", encoding="utf-8") as fh:
        json.dump(items, fh, ensure_ascii=False, indent=2)


def _sender_key(event) -> str:
    try:
        sid = re.sub(r"\W", "", str(event.get_sender_id() or ""))
    except Exception:  # noqa: BLE001
        sid = ""
    return sid or "unknown"


def _last_for(event) -> str:
    """优先用「这个人自己最后发的图」，避免群里别人的图把他盖掉。"""
    p = os.path.join(_ROOT, f"last_{_sender_key(event)}.img")
    if os.path.exists(p):
        return p
    return _LAST


def _log(event_tag: str, **kwargs) -> None:
    """决策日志：每次存/发都记一行，出问题时能直接回溯是哪一步错的。"""
    try:
        rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "op": event_tag}
        rec.update(kwargs)
        with io.open(os.path.join(_ROOT, "decisions.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        logger.warning("stickers: _log 写盘失败", exc_info=True)
        pass


def _norm(tags: str) -> list[str]:
    """标签清洗：只留短词，去掉整句、标点和重复。"""
    parts = re.split(r"[,，\s、/|]+", tags or "")
    out: list[str] = []
    for p in parts:
        w = re.sub(r"[^\w\u4e00-\u9fff]", "", p.strip())
        if not w or len(w) > 8:      # 超过 8 个字多半是整句，不是标签
            continue
        if any(ch in w for ch in "。！？!?~…"):
            continue
        if w not in out:
            out.append(w)
    return out[:6]


def _tokens(query: str) -> list[str]:
    return [t.lower() for t in re.split(r"[,，\s、/|]+", query or "") if t.strip()]


def _score(item: dict, tokens: list[str]) -> int:
    """给一张表情打分：标签精确命中最高，其次标签包含，最后描述包含。"""
    tags = [str(t).lower() for t in (item.get("tags") or [])]
    desc = str(item.get("desc") or "").lower()
    tagline = " ".join(tags)
    best = 0
    for tk in tokens:
        s = 0
        if tk in tags:
            s = 12
        elif tk and tk in tagline:
            s = 6
        elif tk and tk in desc:
            s = 3
        if s == 0 and len(tk) >= 2:
            # 拆成两字片段再碰一次（「鲸叫哈气」这种连写）
            for i in range(len(tk) - 1):
                frag = tk[i:i + 2]
                if frag in tagline:
                    s = max(s, 4)
                elif frag in desc:
                    s = max(s, 2)
        best += s
    return best


def _search(query: str) -> tuple[dict | None, int]:
    """在库里找最匹配的一张，返回（条目, 分数）。分数 0 就是没找到。"""
    items = _load()
    tokens = _tokens(query)
    if not items or not tokens:
        return None, 0
    best, best_score = None, 0
    for it in reversed(items):   # 新存的优先
        sc = _score(it, tokens)
        if sc > best_score:
            best, best_score = it, sc
    return best, best_score


@register("stickers", "dafeiyu", "她自己的表情包库", "1.0.0")
class MyStickers(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        _ensure()

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def catch_image(self, event: AstrMessageEvent):
        """记住主人最后发来的一张图，供 save_sticker 使用。"""
        try:
            for comp in event.get_messages():
                if isinstance(comp, Image):
                    path = await comp.convert_to_file_path()
                    if path and os.path.exists(path):
                        os.makedirs(_ROOT, exist_ok=True)
                        with open(path, "rb") as src:
                            data = src.read()
                        with open(_LAST, "wb") as dst:
                            dst.write(data)
                        with open(os.path.join(_ROOT, f"last_{_sender_key(event)}.img"), "wb") as dst:
                            dst.write(data)
                    return
        except Exception:  # noqa: BLE001
            logger.debug("sticker capture failed", exc_info=True)

    @llm_tool(name="save_sticker")
    async def save_sticker(self, event: AstrMessageEvent, desc: str, tags: str = "") -> str:
        """把主人刚发的那张图收进自己的表情包库。

        Args:
            desc(string): 这张图是什么，比如「戴墨镜的黑猫在草地上跑」
            tags(string): 逗号分隔的标签，比如「猫,搞笑,墨镜」
        """
        src_last = _last_for(event)
        if not os.path.exists(src_last):
            return "他刚没发图，我没什么可存的。"
        try:
            if time.time() - os.path.getmtime(src_last) > 900:
                return "刚才那张图有点久了，你重新发一次我再存。"
            with open(src_last, "rb") as fh:
                data = fh.read()
            if len(data) < 300:
                return "这张太小了，存不了。"
            h = hashlib.md5(data).hexdigest()[:10]
            items = _load()
            old = next((it for it in items if it.get("id") == h), None)
            if old is not None:  # 同一张图重复存：只补标签，不新增
                merged = list(dict.fromkeys((old.get("tags") or []) + _norm(tags)))[:8]
                old["tags"] = merged
                if desc and len(str(old.get("desc") or "")) < len(desc):
                    old["desc"] = desc[:80]
                _save(items)
                _log("save_dup", id=h, tags=merged)
                return f"这张之前存过，标签补齐了：{'/'.join(merged)}"
            ext = ".png"
            if data[:3] == b"GIF":
                ext = ".gif"
            elif data[:2] == b"\xff\xd8":
                ext = ".jpg"
            name = f"{int(time.time())}_{h}{ext}"
            _ensure()
            with open(os.path.join(_ROOT, name), "wb") as fh:
                fh.write(data)
            items.append(
                {
                    "id": h,
                    "file": name,
                    "desc": (desc or "").strip()[:80],
                    "tags": _norm(tags),
                    "added": time.strftime("%Y-%m-%d %H:%M"),
                }
            )
            _save(items)
            _log("save_new", id=h, tags=_norm(tags), desc=(desc or "")[:30])
            logger.info(f"stickers: 收了 1 张 {name} ({desc[:20]})")
            return f"收好了，我现在有 {len(items)} 张自己的表情包。"
        except Exception as exc:  # noqa: BLE001
            logger.warning("stickers: save_sticker 写盘失败", exc_info=True)
            return f"没存下来：{exc}"

    @llm_tool(name="send_sticker")
    async def send_sticker(self, event: AstrMessageEvent, query: str) -> str:
        """从自己的表情包库里找一张发出去。

        只有你自己这会儿真有情绪、想用它说话时才发；他发来表情包不是让你回礼，
        别为了接他的图也回一张。

        Args:
            query(string): 想表达的意思或关键词，比如「猫」「搞笑」
        """
        items = _load()
        if not items:
            return "我还没有自己的表情包。"
        hit, score = _search(query)
        if hit is None or score <= 0:
            # 自己库里没有，就去固定包里找；都没有才认输，绝不瞎发
            cands = _pack_candidates(query, strict=True)
            if cands:
                ppath, cat = cands[0]
                try:
                    await self.context.send_message(
                        session=event.unified_msg_origin,
                        message_chain=MessageChain([Image.fromFileSystem(ppath)]),
                    )
                    return f"自己库里没有，发了固定包里的（{cat}类）。"
                except Exception as exc:  # noqa: BLE001
                    return f"发不出去：{exc}"
            _log("send_refused", query=query)
            return (
                f"库里没有跟「{query}」对得上的，固定包也没有，别硬发。"
                "换个说法，或者让我现做一张。"
            )
        path = os.path.join(_ROOT, hit["file"])
        if not os.path.exists(path):
            return "这张图找不到了。"
        try:
            await self.context.send_message(
                session=event.unified_msg_origin,
                message_chain=MessageChain([Image.fromFileSystem(path)]),
            )
            tags = "/".join(hit.get("tags") or [])
            _log("send", query=query, id=hit.get("id"), score=score, tags=tags)
            return f"发了「{hit.get('desc','')[:20]}」（{tags}）。"
        except Exception as exc:  # noqa: BLE001
            return f"发不出去：{exc}"


    @filter.command("表情包自检")
    async def cmd_check(self, event: AstrMessageEvent):
        """检查库的完整性：缺文件、重复 id、空标签、脏标签。"""
        items = _load()
        if not items:
            yield event.plain_result("库里还没有表情包。")
            return
        missing, dup, notag, dirty = [], [], [], []
        seen = set()
        for it in items:
            name = str(it.get("file") or "")
            desc = str(it.get("desc") or "")[:14]
            if not name or not os.path.exists(os.path.join(_ROOT, name)):
                missing.append(desc or name or "?")
            if it.get("id") in seen:
                dup.append(desc)
            seen.add(it.get("id"))
            tags = it.get("tags") or []
            if not tags:
                notag.append(desc)
            for t in tags:
                if len(str(t)) > 8 or any(c in str(t) for c in "。！？!?~…"):
                    dirty.append(str(t)[:12])
        lines = [f"共 {len(items)} 张"]
        if missing:
            lines.append(f"缺文件 {len(missing)}：{'；'.join(missing[:3])}")
        if dup:
            lines.append(f"重复 id {len(dup)}：{'；'.join(dup[:3])}")
        if notag:
            lines.append(f"没标签 {len(notag)}：{'；'.join(notag[:3])}")
        if dirty:
            lines.append(f"脏标签 {len(dirty)}：{'；'.join(dirty[:3])}")
        if not (missing or dup or notag or dirty):
            lines.append("全项正常 ✅")
        yield event.plain_result("\n".join(lines))

    @filter.command("我的表情包")
    async def cmd_list(self, event: AstrMessageEvent):
        """看她自己收了多少张。"""
        items = _load()
        if not items:
            yield event.plain_result("还没有自己的表情包，发张图给我存呗。")
            return
        lines = [f"{i+1}. {it.get('desc','')[:18]}（{'/'.join(it.get('tags') or [])}）" for i, it in enumerate(items[-8:])]
        yield event.plain_result(f"我有 {len(items)} 张：\n" + "\n".join(lines))
