"""日子感 —— 每天结算一次「今天」，让风铃知道自己过了一天。

数据来源（全部只读，不写别人的数据）：
  - observe_life 的 today_brief.txt：主人在电脑上做了什么
  - heart 的 state.json：她自己的情绪与精力
  - fish_body 的 state.json：饿 / 困 / 身体
  - 天气：wttr.in（免 key，失败就跳过）

三个出口：
  1. 写 output/live-panel/life-state.json（机器用）+ life-today.md（人看）
  2. 每轮把「今天」附在用户消息末尾的附加块（不占 4920 注入预算，破不了缓存前缀）
  3. `/今天` 随时查看
"""

from __future__ import annotations

import asyncio
import json
import urllib.request
from datetime import date, datetime
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.agent.message import TextPart

PLUGIN_NAME = "astrbot_plugin_life_days"

BRIEF = Path(r"D:\AstrBot\bot\data\plugin_data\astrbot_plugin_observe_life\today_brief.txt")
HEART = Path(r"D:\AstrBot\bot\data\plugin_data\heart\state.json")
BODY = Path(r"D:\AstrBot\bot\data\plugin_data\astrbot_plugin_fish_body\state.json")
OUT_DIR = Path(r"D:\大肥鱼-data\output\live-panel")
STATE_FILE = OUT_DIR / "life-state.json"
MD_FILE = OUT_DIR / "life-today.md"

DEFAULT_UMO = "qq_dafeiyu:FriendMessage:3448098168"


def _read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return {}


def _read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        return ""


def _weather() -> str:
    """wttr.in：免 key、无需注册；失败返回空串，不阻塞结算。"""
    try:
        url = "https://wttr.in/?format=%l:+%c+%t&lang=zh"
        req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.read().decode("utf-8", "ignore").strip()[:40]
    except Exception:  # noqa: BLE001
        return ""


def _mood_word(heart: dict) -> str:
    if heart.get("mood"):
        return str(heart["mood"])
    inner = heart.get("inner") or {}
    if isinstance(inner, dict):
        for k in ("mood_word", "tier_cause", "tierCause"):
            if inner.get(k):
                return str(inner[k])
    return "平平"


def _energy_pct(heart: dict) -> str:
    try:
        return f"{round(float(heart.get('energy')) * 100)}%"
    except Exception:  # noqa: BLE001
        return "—"


def _body_line(body: dict) -> str:
    bits = []
    for key, label in (("hunger", "饿"), ("bladder", "想上厕所"), ("pain_manual", "不舒服")):
        try:
            v = float(body.get(key))
            if v >= 0.7:
                bits.append(label)
        except Exception:  # noqa: BLE001
            pass
    return "、".join(bits)


class LifeDays(Star):
    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context, config)
        self.settings = config or {}
        self._task = None
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        self._state = _read_json(STATE_FILE)

    def _umo(self) -> str:
        return str(self.settings.get("inject_umo") or DEFAULT_UMO).strip()

    @filter.on_astrbot_loaded()
    async def _start(self):
        try:
            if self._task and not self._task.done():
                self._task.cancel()
            self._task = asyncio.create_task(self._loop())
            logger.info("[日子] 已启动：每天 23:00 结算一次")
        except Exception:  # noqa: BLE001
            logger.exception("[日子] 启动失败")

    @filter.on_plugin_unloaded()
    async def _unloaded(self, **kwargs):
        if self._task and not self._task.done():
            self._task.cancel()

    async def _loop(self):
        await asyncio.sleep(180)  # 启动后别抢资源
        while True:
            try:
                now = datetime.now()
                today = date.today().isoformat()
                if now.hour >= 23 and self._state.get("date") != today:
                    await self._settle()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("[日子] 结算出错")
            await asyncio.sleep(300)

    async def _settle(self) -> dict:
        today = date.today().isoformat()
        brief = _read_text(BRIEF)
        heart = _read_json(HEART)
        body = _read_json(BODY)
        weather = await asyncio.to_thread(_weather)

        brief_short = " ".join(brief.split())
        if len(brief_short) > 160:
            brief_short = brief_short[:160].rstrip() + "…"

        state = {
            "date": today,
            "weather": weather,
            "user_brief": brief_short,
            "mood": _mood_word(heart),
            "energy": heart.get("energy"),
            "body": _body_line(body),
            "settled_at": datetime.now().strftime("%H:%M:%S"),
        }
        state["line"] = self._compose(state)

        try:
            STATE_FILE.write_text(
                json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            MD_FILE.write_text(
                f"# 今天 · {today}\n\n{state['line']}\n\n"
                f"---\n\n- 天气：{weather or '—'}\n- 情绪：{state['mood']}\n"
                f"- 精力：{_energy_pct(heart)}\n- 身体：{state['body'] or '正常'}\n"
                f"- 主人：{brief or '（今天没有观测数据）'}\n",
                encoding="utf-8",
            )
        except Exception:  # noqa: BLE001
            logger.exception("[日子] 写盘失败")
        self._state = state
        logger.info(f"[日子] 已结算 {today}：{state['line']}")
        return state

    def _compose(self, state: dict) -> str:
        day = state["date"][5:].replace("-", "月") + "日"
        head = f"今天 {day}"
        if state.get("weather"):
            head += f"，{state['weather']}"
        parts = [head + "。"]
        if state.get("user_brief"):
            parts.append(f"你：{state['user_brief']}")
        her = f"她今天{state.get('mood') or '平平'}"
        parts.append(her + "。")
        if state.get("body"):
            parts.append(f"身上：{state['body']}。")
        return "".join(parts)

    @filter.on_llm_request()
    async def _inject(self, event: AstrMessageEvent, req):
        st = self._state or {}
        if st.get("date") != date.today().isoformat():
            return
        if event.unified_msg_origin != self._umo():
            return
        line = str(st.get("line") or "").strip()
        if not line:
            return
        req.extra_user_content_parts.append(TextPart(text=f"【今天】{line}"))

    @filter.command("今天")
    async def today_cmd(self, event: AstrMessageEvent):
        """看今天结算出来的样子。"""
        st = self._state or {}
        if st.get("date") != date.today().isoformat():
            yield event.plain_result("今天还没结算（每天 23:00 结算一次）。")
            return
        yield event.plain_result(st.get("line") or "今天还没结算。")
