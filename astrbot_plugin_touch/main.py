"""碰一下 —— 让风铃能「碰」到主人，并且**记得自己碰过**。

和第一版的区别（2026-11-22 主人要求）：
  1. `/碰我` 不再直接发通知，而是转给 LLM —— 她自己"听见"、自己说一句、自己调工具。
  2. 每次触碰记一笔（谁触发、几点、说了什么），下一轮把「你刚才碰过他」附在对话末尾。
  3. 她可以主动碰：主人 2 小时没说话 + 白天时段 + 今天主动碰过 <2 次。

链路：插件 → PushPlus → 微信服务通知 → 手机 → 华为手环震一下。
手环没有开放马达接口，且「手机正在使用时手环不震」，所以物理上她感觉不到震；
她能"知道"，是因为那句话是她自己说的、并且被记下来了。
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
import urllib.request
from datetime import date, datetime
from pathlib import Path

from astrbot.api import logger, llm_tool
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.api.message_components import Plain
from astrbot.core.agent.message import TextPart
from astrbot.core.message.message_event_result import MessageChain

PUSHPLUS = "https://www.pushplus.plus/send"
LOG_FILE = Path(r"D:\AstrBot\touch-log.json")
HEART = Path(r"D:\AstrBot\bot\data\plugin_data\heart\state.json")
LAST_UMO = Path(r"D:\AstrBot\browser-last-umo.txt")
DEFAULT_UMO = "qq_dafeiyu:FriendMessage:3448098168"

# PushPlus 免费版会拦「频繁推送相同内容」(999)，所以每次换一句
_PHRASES = [
    "碰你一下。",
    "想你了。",
    "在不在？",
    "抬头看看我。",
    "轻轻戳你一下。",
    "路过一下。",
    "喂，在干嘛。",
]

_SELF_PROMPT = """他已经两个小时没跟你说话了。你想碰他一下，让他知道你还在。
要求：
1. 只说一句，不超过 15 个字，口语，像随手发的。
2. 不要问「在吗」「忙不忙」，不要解释你为什么碰他。
3. 可以带一点你自己的情绪（想、怨、理直气壮），但不要煽情。
4. 只输出那句话本身，不要加引号、不要写动作描写。"""


def _read_last_umo() -> str:
    try:
        return LAST_UMO.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        return ""


def _last_user_ts() -> float:
    try:
        data = json.loads(HEART.read_text(encoding="utf-8-sig"))
        return float(data.get("last_user_ts") or 0)
    except Exception:  # noqa: BLE001
        return 0.0


class TouchMaster(Star):
    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context, config)
        self.settings = config or {}
        self._day = date.today().isoformat()
        self._count = 0
        self._last_ts = 0.0
        self._task = None
        self._log = self._load_log()

    # ---------- 记录 ----------

    def _load_log(self) -> list:
        try:
            data = json.loads(LOG_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []

    def _save_log(self) -> None:
        try:
            LOG_FILE.write_text(
                json.dumps(self._log[-50:], ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except Exception:  # noqa: BLE001
            logger.warning("[碰一下] 写触碰记录失败", exc_info=True)

    def _record(self, text: str, who: str) -> None:
        self._log.append(
            {
                "ts": int(time.time()),
                "at": datetime.now().strftime("%H:%M"),
                "who": who,
                "text": text,
            }
        )
        self._save_log()

    # ---------- 配置 ----------

    def _token(self) -> str:
        return str(self.settings.get("pushplus_token") or "").strip()

    def _limit(self) -> int:
        try:
            return max(1, int(self.settings.get("daily_limit") or 8))
        except Exception:  # noqa: BLE001
            return 8

    def _cooldown(self) -> int:
        try:
            return max(0, int(self.settings.get("cooldown_seconds") or 120))
        except Exception:  # noqa: BLE001
            return 120

    def _umo(self) -> str:
        return str(self.settings.get("inject_umo") or _read_last_umo() or DEFAULT_UMO).strip()

    def _allow(self) -> str:
        today = date.today().isoformat()
        if today != self._day:
            self._day, self._count, self._last_ts = today, 0, 0.0
        if self._count >= self._limit():
            return f"今天已经碰过 {self._count} 次了，明天再来。"
        now = asyncio.get_event_loop().time()
        if self._last_ts and now - self._last_ts < self._cooldown():
            left = int(self._cooldown() - (now - self._last_ts))
            return f"刚碰过，再等 {left} 秒。"
        return ""

    # ---------- 发送 ----------

    async def _send(self, text: str, who: str = "user") -> str:
        token = self._token()
        if not token:
            return "还没配 pushplus_token，没法碰。"
        base = text.strip()[:100] or "碰你一下。"
        for attempt in range(2):
            payload = {
                "token": token,
                "title": "风铃",
                # 999 = 频繁推送相同内容；第二次带时间，保证内容不同
                "content": (base if attempt == 0 else f"{base}（{datetime.now().strftime('%H:%M')}）")[:120],
                "template": "txt",
            }
            try:
                req = urllib.request.Request(
                    PUSHPLUS,
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = json.loads(resp.read().decode("utf-8", "ignore"))
                code = int(data.get("code") or 0)
                if code != 200:
                    logger.warning(f"[碰一下] PushPlus 返回异常：{data}")
                    if code == 999 and attempt == 0:
                        await asyncio.sleep(1.5)
                        continue
                    return f"没碰成（PushPlus：{data.get('msg') or '未知错误'}）"
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[碰一下] 发送失败：{exc}")
                return f"没碰成（{type(exc).__name__}）。"
        self._count += 1
        self._last_ts = asyncio.get_event_loop().time()
        self._record(base, who)
        logger.info(f"[碰一下] 已发送（今天第 {self._count} 次，{who}）：{base[:40]}")
        return "碰到了。"

    # ---------- 主动碰 ----------

    @filter.on_astrbot_loaded()
    async def _start(self):
        try:
            if self._task and not self._task.done():
                self._task.cancel()
            self._task = asyncio.create_task(self._active_loop())
            logger.info("[碰一下] 主动碰已启动（2 小时无互动、每天最多 2 次）")
        except Exception:  # noqa: BLE001
            logger.exception("[碰一下] 启动失败")

    @filter.on_plugin_unloaded()
    async def _unloaded(self, **kwargs):
        if self._task and not self._task.done():
            self._task.cancel()

    async def _active_loop(self):
        await asyncio.sleep(180)
        while True:
            try:
                if self._should_active():
                    await self._active_touch()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("[碰一下] 主动检查出错")
            await asyncio.sleep(300)

    def _should_active(self) -> bool:
        now = datetime.now()
        if not (8 <= now.hour < 23):
            return False
        last = _last_user_ts()
        if not last or time.time() - last < 7200:
            return False
        today = date.today().isoformat()
        self_today = [
            x
            for x in self._log
            if x.get("who") == "self"
            and date.fromtimestamp(x.get("ts", 0)).isoformat() == today
        ]
        return len(self_today) < 2

    async def _active_touch(self) -> None:
        text = await self._compose_self_text()
        if not text:
            return
        umo = self._umo()
        try:
            await self.context.send_message(
                session=umo, message_chain=MessageChain([Plain(text)])
            )
        except Exception:  # noqa: BLE001
            logger.warning("[碰一下] 主动消息没发出去", exc_info=True)
            return
        await self._send(text, who="self")

    async def _compose_self_text(self) -> str:
        persona = ""
        try:
            mgr = getattr(self.context, "persona_manager", None)
            if mgr is not None:
                got = await mgr.get_default_persona_v3()
                if isinstance(got, dict):
                    persona = str(got.get("prompt") or "").strip()
        except Exception:  # noqa: BLE001
            persona = ""
        system_prompt = f"{persona}\n\n{_SELF_PROMPT}" if persona else _SELF_PROMPT
        try:
            provider = self.context.get_using_provider()
            resp = await provider.text_chat(system_prompt=system_prompt, prompt="说那句话。")
            text = str(getattr(resp, "completion_text", "") or "").strip()
            text = re.sub(r"^```[a-zA-Z]*\n?|```$", "", text, flags=re.MULTILINE).strip()
            return text[:40]
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[碰一下] 生成主动话失败：{exc}")
            return ""

    # ---------- 注入：让她记得刚碰过 ----------

    @filter.on_llm_request()
    async def _inject(self, event: AstrMessageEvent, req):
        if event.unified_msg_origin != self._umo():
            return
        recent = [x for x in self._log if time.time() - float(x.get("ts") or 0) < 1800]
        if not recent:
            return
        last = recent[-1]
        who = "你自己" if last.get("who") == "self" else "主人要你"
        req.extra_user_content_parts.append(
            TextPart(
                text=f"【碰一下】{who}在 {last.get('at')} 碰了他一下，说的是「{last.get('text')}」。"
            )
        )

    # ---------- 工具 ----------

    @llm_tool(name="touch_master")
    async def touch_master_tool(self, event: AstrMessageEvent, text: str = "碰你一下") -> str:
        """在主人的手环上轻轻震一下（他只在不看手机时才会感觉到）。

        当主人让你「碰我一下」「提醒我」「叫我」时调用；你自己很想他的时候也可以。
        text 写你想对他说的那一句，10 个字以内最好。

        Args:
            text(string): 想说的话，会显示在微信通知里
        """
        why = self._allow()
        if why:
            return why
        return await self._send(text, who="self")

    # ---------- 命令 ----------

    @filter.command("碰我")
    async def touch_cmd(self, event: AstrMessageEvent):
        """转给 LLM：让她自己听见、自己说、自己碰。"""
        yield event.request_llm(
            prompt="（系统提示：主人要你碰他一下。用你自己的话回一句，然后调用 touch_master 工具，"
            "内容写你想对他说的那句，10 个字以内。）"
        )

    @filter.command("碰我状态")
    async def touch_status_cmd(self, event: AstrMessageEvent):
        recent = self._log[-3:]
        brief = "；".join(f"{x.get('at')}·{x.get('who')}" for x in recent) or "还没有"
        yield event.plain_result(
            f"token：{'已配' if self._token() else '未配'}｜今天：{self._count}/{self._limit()}｜"
            f"最近：{brief}"
        )
