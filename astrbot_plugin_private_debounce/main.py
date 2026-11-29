"""私聊连发合并：等他打完再回，而不是看一句回一句；撤回的不回。

做法：
- 第一条私聊进来后，在消息处理阶段先等「安静 QUIET 秒」。
- 这期间又来的消息：只把文字并进缓冲，本人不再触发回复。
- **后到的图**（表情包 / 截图）也算这一轮的一部分：它接替这一轮当发言人，
  前面的文字并进它的 message_str，图和文字一起进模型、一起被描述，
  只回一次——不会出现「文字先到、她先回表情包」这种顺序错乱。
- 但图不一定紧跟文字：同一个发送动作里，NapCat 要先把图下载下来才上报，
  实测能晚 5 秒以上。所以「话看着像没说完」的那一轮，会在安静线之后
  再多等 TAIL_IMAGE_WAIT 秒专门等图，等着它并进来。
- 同一条消息被撤回（friend_recall / group_recall）：从缓冲里删掉；
  全撤了就整轮不回。
- 安静满：把缓冲拼成一段，替换 event.message_str，只生成一次回复。

群聊不合并（多人消息不能拼）。
"""

from __future__ import annotations

import asyncio
import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Reply
from astrbot.api.star import Context, Star, register

PLATFORM_ID = "qq_dafeiyu"
QUIET = 5.0      # 最后一条之后安静多久才回
QUIET_DICTATING = 9.0   # 他在一口气讲一件事时多等一会（见 _dictating）
# 安静线到了、但这轮还没图：再多等这么久，专门等「同一发送动作里的图」。
# 2026-11-14 实测：他一次发「那今晚继续和我说吧」+ 表情包，文字 12:41:27.9 到、
# 图 12:41:33.0 才到（NapCat 下载），差 20 毫秒错过 5 秒安静线，图另起一轮，
# 她对着孤零零一张图回了句「这是跟谁学的 表情包都连起来了」。
TAIL_IMAGE_WAIT = 3.0
DICTATE_WINDOW = 120.0  # 两分钟内连发，算同一次「讲一件事」
MAX_WAIT = 30.0  # 最多等这么久，防止一直连发卡死

# 句末标点：有这些就当他这句说完了
_END_PUNCT = ("。", "！", "？", "!", "?", "…", "~", "～", ".", "）", ")", "」", "”", '"', "'")


def _looks_unfinished(text: str) -> bool:
    """这句话看着像没说完：≥6 字，且结尾没有句末标点。

    2026-11-08 实测：主人连发四句讲剧情（16:25:12/24/31/38），每句间隔 7–12 秒，
    都超过 5 秒安静线，于是她在他讲到「所以主角要一步步」时就接话，
    把没说完的「跑出来」当成新话题又问了一遍。短句（嗯/好/在吗）不算没说完。
    """
    t = (text or "").strip()
    return len(t) >= 6 and not t.endswith(_END_PUNCT)


def _dictating(recent_ts: list[float], text: str, now: float | None = None) -> bool:
    """两分钟内他已经连发 ≥2 条、且这条没句末标点 → 当他在一口气讲一件事。

    recent_ts 要包含当前这条（调用方先 append 再判断）。
    """
    t = time.time() if now is None else float(now)
    recent = [x for x in recent_ts if t - x <= DICTATE_WINDOW]
    return len(recent) >= 2 and _looks_unfinished(text)



def _may_pair_with_image(text: str) -> bool:
    """这句之后很可能还跟着一张图（表情包 / 截图）。

    和 _looks_unfinished 不是一回事：那句判「话没说完」（≥6 字），
    这句判「像随手发的一句配图文案」——「晚安」「睡了」「等我」都算，
    但「嗯」「哦」「？」这种纯反应不算（它们后面很少跟图，别白等）。
    """
    t = (text or "").strip()
    if len(t) < 2:
        return False
    return not t.endswith(_END_PUNCT)


def _raw_get(raw, key: str, default: str = "") -> str:
    """OneBot 的 raw_message 有的版本是 dict，有的是 Event 对象，两种都兜住。"""
    try:
        return str(raw.get(key, default) or default)
    except Exception:  # noqa: BLE001
        try:
            return str(raw[key] or default)
        except Exception:  # noqa: BLE001
            return default


def _notice_type(event: AstrMessageEvent) -> str:
    raw = getattr(event.message_obj, "raw_message", None)
    if not raw:
        return ""
    return _raw_get(raw, "notice_type")


def _images_of(event: AstrMessageEvent) -> list:
    """这条消息里的图（表情包也算）。取不到就当没有，不影响文字合并。"""
    try:
        return [c for c in (event.get_messages() or []) if isinstance(c, Image)]
    except Exception:  # noqa: BLE001
        return []


def _quote_text(event: AstrMessageEvent) -> str:
    """这条消息引用了谁、说了什么，转成一句放进合并文本。

    2026-11-23：合并只拼 message_str，引用组件（Reply）会被丢掉——她只看到
    「风铃真厉害」，不知道在夸什么，回「哈？我干啥了我」。合并前先把引用摘出来。
    """
    try:
        for c in event.get_messages() or []:
            if isinstance(c, Reply):
                who = (getattr(c, "sender_nickname", "") or "").strip() or "对方"
                body = (getattr(c, "message_str", "") or "").strip() or "（内容取不到）"
                return f"[引用 {who}：{body}]"
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _texts_of(buf: dict) -> list[str]:
    return [it["text"] for it in buf.get("items") or [] if it.get("text")]


def _merged_texts(buf: dict) -> list[str]:
    """图接手这一轮时用的文字列表：原 owner 那条的引用（如果有）排在最前。

    2026-11-23：文字那条带着引用、后面又来张图，图接了这一轮，原来的
    Reply 组件跟着被 stop 的事件一起没了 → 把引用摘出来跟过来。
    """
    texts = _texts_of(buf)
    quote = buf.get("owner_quote_text")
    if quote:
        texts = [quote] + texts
    return texts


@register(
    "private_debounce",
    "dafeiyu",
    "私聊连发合并：等他打完两句再一起想、一起回；撤回的不回",
    "1.2.0",
)
class PrivateDebounce(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self._buf: dict[str, dict] = {}
        self._seen: dict[str, list[float]] = {}

    # ---------- 撤回 ----------
    @filter.event_message_type(filter.EventMessageType.ALL, priority=110)
    async def on_recall(self, event: AstrMessageEvent):
        try:
            if event.get_platform_id() != PLATFORM_ID:
                return
            ntype = _notice_type(event)
            if ntype not in ("friend_recall", "group_recall"):
                return
            raw = event.message_obj.raw_message
            mid = _raw_get(raw, "message_id")
            umo = event.unified_msg_origin
            buf = self._buf.get(umo)
            if not buf or not mid:
                return
            before = len(buf["items"])
            buf["items"] = [it for it in buf["items"] if str(it.get("id")) != mid]
            if len(buf["items"]) == before:
                return
            logger.info(
                f"debounce: 撤回一条，剩 {len(buf['items'])} 条"
                f"（{len(buf['items']) or '全部'}）"
            )
            if not buf["items"]:
                buf["cancelled"] = True
        except Exception:  # noqa: BLE001
            logger.debug("debounce: 处理撤回失败", exc_info=True)

    # ---------- 等安静 ----------
    async def _wait_quiet(self, buf: dict, owner: AstrMessageEvent, quiet: float = QUIET) -> None:
        """等这一轮安静下来；被撤回、被别人接手、或超时都直接返回。"""
        while True:
            if buf.get("cancelled") or not buf["items"]:
                return
            if buf.get("owner") is not owner:  # 这一轮已经被后来的消息接手
                return
            remain = quiet - (time.time() - float(buf["last"]))
            if remain <= 0:
                return
            if time.time() - float(buf["start"]) > MAX_WAIT:
                return
            await asyncio.sleep(min(0.25, max(0.05, remain)))

    # ---------- 多等一小会等图 ----------
    async def _wait_tail_for_image(self, buf: dict, owner: AstrMessageEvent) -> None:
        """安静线到了、这轮还没图：再多等 TAIL_IMAGE_WAIT 秒，专门等图并进来。

        等图，或者被撤回。被图接手时 buf["owner"] 会被换掉，这里立刻返回，
        让文字这一轮在 finally 里知道「自己已经交棒了」，不再单独回。
        """
        deadline = time.time() + TAIL_IMAGE_WAIT
        while time.time() < deadline:
            if buf.get("owner") is not owner:  # 图接手了这一轮
                return
            if buf.get("cancelled") or not buf["items"]:
                return
            await asyncio.sleep(0.1)

    # ---------- 后到的图接手这一轮 ----------
    async def _take_over(
        self, event: AstrMessageEvent, buf: dict, umo: str, mid: str, extra_text: str = ""
    ) -> bool:
        """让后到的图当这一轮的发言人：文字并进来，图和文字一起看。

        Returns:
            True 表示这一轮已经由它处理（回话或静默吞掉），调用方直接返回。
        """
        buf["owner"] = event
        buf["last"] = time.time()
        buf["items"].append({"id": mid, "text": extra_text})
        words = _merged_texts(buf)
        event.message_str = "\n".join(words).strip()
        await self._wait_quiet(buf, event)
        if buf.get("owner") is not event:
            # 又被更晚的一条接手了（比如连发两张图）
            event.call_llm = True
            event.stop_event()
            return True
        if buf.get("cancelled") or not buf["items"]:
            event.call_llm = True
            event.stop_event()
            if self._buf.get(umo) is buf:
                self._buf.pop(umo, None)
            logger.info("debounce: 消息被撤回 / 清空，这轮不回")
            return True
        words = _merged_texts(buf)
        event.message_str = "\n".join(words).strip()
        if self._buf.get(umo) is buf:
            self._buf.pop(umo, None)
        event.set_extra("_think_pause_done", True)
        logger.info(
            f"debounce: 后到的图接替这一轮（前面 {len(words)} 条文字 + 图），只回一次"
        )
        return True

    # ---------- 收集 / 等待 ----------
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE, priority=100)
    async def collect(self, event: AstrMessageEvent):
        try:
            if event.get_platform_id() != PLATFORM_ID:
                return
            text = (event.message_str or "").strip()
            if text.startswith("/"):
                return
            images = _images_of(event)
            quote = _quote_text(event)
            # 2026-11-23：引用也算内容，且合并时要把引用拼进文本——
            # 只拼 message_str 的话，后到那条的 Reply 组件会被 stop_event 丢掉，
            # owner 的消息链里没有引用，她就不知道在回哪句（12:11 那次「哈？我干啥了我」）。
            merge_text = f"{quote}\n{text}".strip() if quote else text
            if not merge_text and not images:
                # 以前这里直接 return，消息石沉大海、日志一个字都没有（2026-11-13 审查发现：
                # 19:20 那几条空消息就是这么消失的）。至少留一行证据。
                logger.info(
                    "debounce: 空消息（无文本无图片），跳过 %s",
                    event.unified_msg_origin,
                )
                return
            umo = event.unified_msg_origin
            mid = str(getattr(event.message_obj, "message_id", "") or "")
            buf = self._buf.get(umo)

            # 前面还有没发出去的话，而这条是图：交给这张图接手这一轮，
            # 文字并进来、图跟文字一起看，只回一次。
            if buf is not None and images and not text:
                if await self._take_over(event, buf, umo, mid, merge_text):
                    return
                buf = self._buf.get(umo)

            # 不是本轮的第一条：并进去，自己不再回
            if buf is not None:
                buf["items"].append({"id": mid, "text": merge_text})
                buf["last"] = time.time()
                event.call_llm = True
                event.stop_event()
                logger.info(f"debounce: 并进上一条（本轮第 {len(buf['items'])} 条）")
                return

            buf = {
                "items": [{"id": mid, "text": text}],
                "last": time.time(),
                "start": time.time(),
                "cancelled": False,
                "owner": event,
                # 第一条就带引用：message_obj 里的 Reply 还在，交给 core 原生解析，
                # 别把引用再拼一遍（会和 <Quoted Message> 重复）。但图接手时要跟过去。
                "owner_quote": bool(quote),
                "owner_quote_text": quote,
            }
            self._buf[umo] = buf
            # 他这条是不是「一口气讲一件事」里的一句
            now = time.time()
            seen = self._seen.setdefault(umo, [])
            seen.append(now)
            if len(seen) > 20:
                del seen[:-20]
            dictating = _dictating(seen, text, now)
            try:
                await self._wait_quiet(buf, event, QUIET_DICTATING if dictating else QUIET)
                # 安静到了，但这轮还没有图：他可能是「文字 + 图」一起发的，
                # 图还在 NapCat 那边下载。再等一小会，让它并进这一轮。
                _last_text = (_texts_of(buf) or [""])[-1]
                if (
                    buf.get("owner") is event
                    and not buf.get("cancelled")
                    and not dictating  # 已经在「一口气讲一件事」里等过 9 秒了，别叠加
                    and not _images_of(event)
                    and _may_pair_with_image(_last_text)
                ):
                    await self._wait_tail_for_image(buf, event)
                texts = _texts_of(buf)
            finally:
                # 被别人接手时，缓冲留给它收尾，别在这里删
                if buf.get("owner") is event and self._buf.get(umo) is buf:
                    self._buf.pop(umo, None)

            if buf.get("owner") is not event:
                event.call_llm = True
                event.stop_event()
                logger.info("debounce: 这一轮交给后到的图，文字不单独回")
                return

            if not buf["items"]:
                event.call_llm = True
                event.stop_event()
                logger.info("debounce: 消息被撤回 / 清空，这轮不回")
                return

            merged = "\n".join(texts).strip()
            if not merged and not _images_of(event):
                if buf.get("owner_quote"):
                    # 只有一条纯引用、没有正文：不吞，交回 core 的原生引用解析，
                    # 它会 get_msg 拉原文再拼 <Quoted Message>。
                    logger.info("debounce: 纯引用，交给 core 处理")
                    return
                event.call_llm = True
                event.stop_event()
                logger.info("debounce: 这轮没有可回的内容")
                return

            if merged:
                event.message_str = merged
            event.set_extra("_think_pause_done", True)
            logger.info(
                f"debounce: 合并 {len(texts)} 条文字，共 {len(merged)} 字，"
                f"{len(_images_of(event))} 张图，开始生成"
            )
        except Exception:  # noqa: BLE001
            logger.debug("debounce: 合并失败", exc_info=True)
