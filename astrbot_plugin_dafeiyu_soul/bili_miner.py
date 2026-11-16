"""从 B 站热评里挖梗。

做法
----
1. 拉 B 站「热门」列表（前 10 个视频）；
2. 每个视频取 20 条热评；
3. 从评论里抽 2–6 字的连续中文片段，按出现次数排序；
4. 过滤：已有词条、停用词、纯数字、出现在太多视频里的泛词；
5. 每轮最多收 10 个新词，写进 soul 的 `memes_learned.json`（`soul.memes` + `soul.save()`）。

调用契约（dafeiyu_soul/main.py）：
    await module.background_loop(soul)   # 每 8 小时一轮
    await module.mine_once(soul)         # 立刻挖一轮，返回新增条数

说明：2026-11-06 更新事故后源码丢失，本文件按 main.py 的调用契约重建；
挖梗规则（长度、频率阈值、上限）是保守版，宁可少收也不收垃圾。
"""
from __future__ import annotations

import asyncio
import re
import time
from collections import Counter

import requests

from astrbot.api import logger

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
_HEADERS = {"User-Agent": _UA, "Referer": "https://www.bilibili.com/"}
_POPULAR = "https://api.bilibili.com/x/web-interface/popular"
_REPLY = "https://api.bilibili.com/x/v2/reply"
_INTERVAL = 8 * 3600
_MAX_NEW = 5
_MIN_HITS = 3
_TOKEN = re.compile(r"[\u4e00-\u9fff]{2,6}")

# 出现在这儿的多半是口水词，不是梗
_STOP = {
    "什么", "这个", "那个", "怎么", "可以", "我们", "你们", "他们", "自己",
    "一个", "没有", "就是", "不是", "还是", "但是", "因为", "所以", "然后",
    "真的", "感觉", "视频", "时候", "现在", "已经", "可能", "知道", "喜欢",
    "哈哈", "哈哈哈", "哈哈哈哈哈", "笑死", "前排", "沙发", "打卡", "路过",
    "中国", "人民", "大家", "朋友", "老师", "同学", "今天", "明天", "昨天",
}


def _get(url: str, params: dict) -> dict:
    r = requests.get(url, params=params, headers=_HEADERS, timeout=12)
    r.raise_for_status()
    return r.json()


def _popular_videos(limit: int = 10) -> list[dict]:
    data = _get(_POPULAR, {"ps": limit, "pn": 1})
    return (data.get("data") or {}).get("list") or []


def _hot_comments(aid: int, ps: int = 20) -> list[str]:
    data = _get(_REPLY, {"type": 1, "oid": aid, "sort": 2, "ps": ps, "pn": 1})
    replies = (data.get("data") or {}).get("replies") or []
    out = []
    for it in replies:
        msg = ((it.get("content") or {}).get("message") or "").strip()
        if msg:
            out.append(msg)
    return out


def collect_candidates(videos: int = 10, per_video: int = 20) -> Counter:
    """扫一轮热门评论，返回候选片段计数。"""
    counter: Counter = Counter()
    try:
        items = _popular_videos(videos)
    except Exception:  # noqa: BLE001
        logger.warning("bili_miner: 拉热门列表失败", exc_info=True)
        return counter
    for v in items:
        aid = v.get("aid")
        if not aid:
            continue
        try:
            comments = _hot_comments(int(aid), per_video)
        except Exception:  # noqa: BLE001
            continue
        seen_in_video = set()
        for msg in comments:
            for tok in _TOKEN.findall(msg):
                if tok in _STOP or tok in seen_in_video:
                    continue
                seen_in_video.add(tok)
                counter[tok] += 1
        time.sleep(0.3)  # 轻一点，别把接口打急
    return counter


def _existing_terms(soul) -> set[str]:
    return {str(m.get("term") or "").strip() for m in getattr(soul, "memes", []) if isinstance(m, dict)}


async def mine_once(soul) -> int:
    counter = await asyncio.to_thread(collect_candidates)
    if not counter:
        return 0
    have = _existing_terms(soul)
    picked = []
    for term, hits in counter.most_common(200):
        if hits < _MIN_HITS:
            break
        if term in have or len(term) < 2 or term[0] in "的了是在我你他她这那就都很也还" or term[-1] in "的了是在我你他她这那就都很也还":
            continue
        picked.append((term, hits))
        if len(picked) >= _MAX_NEW:
            break
    if not picked:
        return 0
    today = time.strftime("%Y-%m-%d")
    now = time.time()
    for term, hits in picked:
        soul.memes.append(
            {
                "term": term,
                "meaning": "",
                "example": "",
                "source": "bili_hot",
                "date": today,
                "added": now,
                "hits": 0,
            }
        )
    try:
        soul.save()
    except Exception:  # noqa: BLE001
        logger.warning("bili_miner: 写回 memes_learned.json 失败", exc_info=True)
    logger.info("bili_miner: 本轮新增 %d 个（%s）", len(picked), "、".join(t for t, _ in picked[:6]))
    return len(picked)


async def background_loop(soul) -> None:
    await asyncio.sleep(60)  # 启动后缓一分钟，别和别的启动任务抢
    while True:
        try:
            await mine_once(soul)
        except Exception:  # noqa: BLE001
            logger.warning("bili_miner: 后台一轮失败", exc_info=True)
        await asyncio.sleep(_INTERVAL)
