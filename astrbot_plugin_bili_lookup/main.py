"""B 站链接解析：标题 / UP 主 / 时长 / 数据 / 简介 / 热评。

给模型一个 `bili_video_info` 工具，扔一个 B 站链接（含 b23.tv 短链）、
BV 号或 av 号，返回一段人话摘要。只读公开接口，不登录、不下载。
"""
from __future__ import annotations

import asyncio
import re

import requests

from astrbot.api import llm_tool, logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context, Star, register

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
_HEADERS = {
    "User-Agent": _UA,
    "Referer": "https://www.bilibili.com/",
    "Accept": "application/json, text/plain, */*",
}
_TIMEOUT = 10

_BV = re.compile(r"(BV[0-9A-Za-z]{10})")
_AV = re.compile(r"av(\d+)", re.I)
_SHORT = re.compile(r"https?://b23\.tv/[0-9A-Za-z]+", re.I)
_FULL = re.compile(r"https?://(?:www\.|m\.)?bilibili\.com/video/[^\s]+", re.I)


def _resolve(url: str) -> str:
    """把 b23.tv 短链跟到最终地址。"""
    try:
        r = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT, allow_redirects=True)
        return r.url or url
    except Exception:  # noqa: BLE001
        return url


def _pick_target(url: str) -> tuple[str, str] | None:
    """返回 (参数名, 值)，参数名是 bvid 或 aid。"""
    if not url:
        return None
    text = url.strip()
    m = _SHORT.search(text)
    if m:
        text = _resolve(m.group(0))
    m = _BV.search(text)
    if m:
        return "bvid", m.group(1)
    m = _AV.search(text)
    if m:
        return "aid", m.group(1)
    return None


def _fmt_dur(sec: int) -> str:
    sec = int(sec or 0)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _fmt_num(n: int) -> str:
    n = int(n or 0)
    return f"{n / 10000:.1f}万" if n >= 10000 else str(n)


def _get_json(url: str, params: dict) -> dict:
    r = requests.get(url, params=params, headers=_HEADERS, timeout=_TIMEOUT)
    r.raise_for_status()
    return r.json()


def fetch(url: str) -> str:
    target = _pick_target(url)
    if not target:
        return "没从这串东西里认出 BV 号或 av 号，直接把 B 站视频链接发我。"

    key, value = target
    try:
        data = _get_json("https://api.bilibili.com/x/web-interface/view", {key: value})
    except Exception as exc:  # noqa: BLE001
        logger.warning("bili_lookup: 取视频信息失败 %s", exc)
        return f"B 站接口没连上（{exc.__class__.__name__}）。"

    if data.get("code") != 0:
        return f"B 站说没这个视频：{data.get('message') or data.get('code')}"

    d = data.get("data") or {}
    stat = d.get("stat") or {}
    owner = d.get("owner") or {}
    title = d.get("title") or "（无标题）"
    desc = (d.get("desc") or "").strip().replace("\n", " ")[:300]
    duration = _fmt_dur(d.get("duration"))

    lines = [
        f"标题：{title}",
        f"UP主：{owner.get('name', '未知')}｜时长：{duration}｜"
        f"播放：{_fmt_num(stat.get('view'))}｜点赞：{_fmt_num(stat.get('like'))}｜"
        f"弹幕：{_fmt_num(stat.get('danmaku'))}",
        f"简介：{desc or '（无）'}",
    ]

    # 热评：拿前 3 条（按热度）
    try:
        aid = d.get("aid")
        rep = _get_json(
            "https://api.bilibili.com/x/v2/reply",
            {"type": 1, "oid": aid, "sort": 2, "ps": 3, "pn": 1},
        )
        replies = ((rep.get("data") or {}).get("replies") or []) if rep.get("code") == 0 else []
        if replies:
            lines.append("热评：")
            for it in replies[:3]:
                who = ((it.get("member") or {}).get("uname") or "匿名").strip()
                msg = (it.get("content") or {}).get("message") or ""
                msg = msg.replace("\n", " ").strip()
                lines.append(f"- {who}: {msg[:120]}")
    except Exception:  # noqa: BLE001
        logger.info("bili_lookup: 热评没取到", exc_info=True)

    return "\n".join(lines)


@register("bili_lookup", "dafeiyu", "让 AI 能读取 B 站视频的标题、简介、UP 主、热评和弹幕", "1.0.0")
class BiliLookup(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self.config = config or {}

    @llm_tool(name="bili_video_info")
    async def video_info(self, event: AstrMessageEvent, url: str) -> str:
        """读取一个 B 站视频的标题、UP 主、时长、播放数据、简介和热评。
        主人发来 B 站链接（含 b23.tv 短链）、BV 号、av 号时用它。

        Args:
            url(string): B 站视频链接 / BV 号 / av 号
        """
        try:
            return await asyncio.to_thread(fetch, url)
        except Exception as exc:  # noqa: BLE001
            logger.exception("bili_lookup failed")
            return f"解析失败：{exc}"
