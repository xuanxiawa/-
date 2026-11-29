"""被戳一戳时的反应：先让她自己说，连戳再由短反应兜底。

AstrBot 会把 OneBot 的 notice/poke 转成带 Poke 分量的消息事件，
所以这里按分量判断，不依赖消息文本。

2026-11-17：原来只从固定池抽一句（「？」「嗯？」），主人觉得像复读机。
现在冷却期外的第一次戳交给 LLM（`event.request_llm`，走人格/心情/历史），
冷却内的连戳仍用短反应——真人被连着戳也是先「？」再说话。
"""

from __future__ import annotations

import io
import json
import os
import random
import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Poke
from astrbot.api.star import Context, Star, register

_SOUL = r"D:\AstrBot\bot\data\plugin_data\heart\state.json"
_RECENT = r"D:\AstrBot\bot\data\plugin_data\heart\recent.jsonl"
_UMO = r"D:\AstrBot\bot\data\plugin_data\heart\umo.txt"

# 让她自己说的节奏：冷却内连戳用固定短反应兜底
LLM_COOLDOWN = 25.0   # 秒
LLM_DAILY_MAX = 60    # 每天最多让她自己回几次，防止被连戳烧钱
# 这段会原样进对话历史，所以写成「他做了什么」，不要写指令
LLM_PROMPT = "（他戳了戳你，没说话）"

# 按心情分组的话术（走不了 LLM 时的兜底，以及连戳时的短反应）
_REPLIES = {
    "兴奋": ["哇！你戳我！", "来啦来啦", "戳我干嘛呀哈哈"],
    "开心": ["诶嘿 戳我干嘛", "被你戳到啦", "我在这儿呢 怎么啦", "嘿嘿 在呐在呐"],
    "平静": ["？", "怎么了嘛", "在呢 戳我干嘛", "嗯？找我呀"],
    "无聊": ["嗯……", "哦 戳吧", "干什么呀"],
    "闷闷的": ["……嗯？", "怎么了", "我听着呢"],
    "有点难过": ["别戳了 我有点闷", "……干嘛"],
    "委屈": ["……你戳我干嘛", "干嘛呀"],
    "生气": ["干嘛", "别戳"],
    "困": ["唔……", "困……", "别闹 想睡"],
    "黏人": ["在呢在呢", "戳我我就来啦", "怎么啦 想我了？"],
}


def _mood() -> str:
    try:
        with io.open(_SOUL, encoding="utf-8-sig") as fh:
            return json.load(fh).get("mood") or "平静"
    except Exception:  # noqa: BLE001
        return "平静"


def _append_recent(text: str) -> None:
    try:
        os.makedirs(os.path.dirname(_RECENT), exist_ok=True)
        with io.open(_RECENT, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), "role": "他（戳了戳你）", "text": text}, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        logger.warning("poke: _append_recent 写盘失败", exc_info=True)
        pass


@register("poke", "dafeiyu", "被戳一戳会回应", "1.0.0")
class PokeBack(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self._llm_ts: dict[str, float] = {}
        self._llm_day: dict[str, str] = {}
        self._llm_n: dict[str, int] = {}

    def _is_poke(self, event: AstrMessageEvent) -> bool:
        try:
            for comp in event.get_messages():
                if comp.type == "poke" or isinstance(comp, Poke):
                    return True
        except Exception:  # noqa: BLE001
            pass
        return False

    async def _remember_exchange(self, umo: str, bot_line: str) -> None:
        """固定话术不经过 LLM 管线，不补进历史的话，下一句她就接不上了。

        走 LLM 的分支由框架自己写历史，**不要**再调这个，否则就是重复写。
        """
        try:
            cm = self.context.conversation_manager
            cid = await cm.get_curr_conversation_id(umo)
            if not cid:
                return
            conv = await cm.get_conversation(umo, cid)
            if not conv:
                return
            history = json.loads(conv.history or "[]")
            if not isinstance(history, list):
                return
            history.append({"role": "user", "content": "（戳了戳你）"})
            history.append({"role": "assistant", "content": bot_line})
            await cm.update_conversation(umo, cid, history=history)
        except Exception:  # noqa: BLE001
            logger.debug("poke: 写对话历史失败", exc_info=True)

    def _poke_target(self, event: AstrMessageEvent) -> str:
        """这次戳一戳戳的是谁（OneBot 的 target_id）。"""
        try:
            for comp in event.get_messages():
                if comp.type == "poke" or isinstance(comp, Poke):
                    return str(getattr(comp, "id", "") or "")
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _use_llm(self, umo: str) -> bool:
        """冷却外、且今天没超上限，才让她自己说。"""
        now = time.time()
        if now - self._llm_ts.get(umo, 0.0) < LLM_COOLDOWN:
            return False
        day = time.strftime("%Y-%m-%d")
        if self._llm_day.get(umo) != day:
            self._llm_day[umo] = day
            self._llm_n[umo] = 0
        return self._llm_n.get(umo, 0) < LLM_DAILY_MAX

    def _llm_spent(self, umo: str) -> None:
        self._llm_ts[umo] = time.time()
        self._llm_n[umo] = self._llm_n.get(umo, 0) + 1

    async def _poke_back(self, event: AstrMessageEvent, uid: str, in_group: bool) -> None:
        try:
            kwargs = {"user_id": int(uid)}
            gid = event.get_group_id()
            if gid:
                kwargs["group_id"] = int(gid)
            await event.bot.call_action("send_poke", **kwargs)
        except Exception:  # noqa: BLE001
            logger.debug("poke back failed", exc_info=True)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_poke(self, event: AstrMessageEvent):
        if not self._is_poke(event):
            return
        # 戳的不是我就别插嘴（群里别人互相戳很常见）
        target = self._poke_target(event)
        me = str(event.get_self_id() or "")
        if target and me and target != me:
            return
        uid = str(event.get_sender_id())
        try:
            with io.open(_UMO, encoding="utf-8") as fh:
                owner = (fh.read().strip() or "").split(":")[-1]
        except Exception:  # noqa: BLE001
            owner = ""
        in_group = bool(event.get_group_id())
        # 私聊只回应主人；群里谁戳她都会应一句
        if not in_group and owner and uid != owner:
            return
        umo = event.unified_msg_origin

        # ① 冷却外：交给她自己说（人格 / 心情 / 历史都由框架带）
        if self._use_llm(umo):
            try:
                cm = self.context.conversation_manager
                cid = await cm.get_curr_conversation_id(umo)
                conv = await cm.get_conversation(umo, cid) if cid else None
                if conv is not None:
                    self._llm_spent(umo)
                    _append_recent("他戳了你一下，你想自己回一句")
                    if random.random() < 0.5 and (not in_group or uid == owner):
                        await self._poke_back(event, uid, in_group)
                    logger.info(f"poke: 被 {uid} 戳了，交给 LLM 自己说")
                    yield event.request_llm(prompt=LLM_PROMPT, conversation=conv)
                    event.stop_event()
                    return
            except Exception:  # noqa: BLE001
                logger.warning("poke: 交给 LLM 失败，回落到固定话术", exc_info=True)

        # ② 冷却内 / 拿不到会话：固定短反应兜底
        mood = _mood()
        line = random.choice(_REPLIES.get(mood, _REPLIES["平静"]))
        _append_recent(f"戳了戳你（你回了：{line}）")
        logger.info(f"poke: 被 {uid} 戳了，回：{line}")

        # 一半概率戳回去；群里只对主人回戳，别去惹别人
        if random.random() < 0.5 and (not in_group or uid == owner):
            await self._poke_back(event, uid, in_group)

        await self._remember_exchange(umo, line)
        yield event.plain_result(line)
        event.stop_event()

