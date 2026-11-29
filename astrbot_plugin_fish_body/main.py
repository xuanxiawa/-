"""大肥鱼身体 · 生理模块（AstrBot 插件）

来源：QQ 群「大肥鱼插件交流群」的 经期插件.zip（原作者：小玖），2026-11-21 按本机规矩改造后安装。
- 数据路径改用 get_astrbot_plugin_data_path()（原写死 /AstrBot/data/plugin_data）
- 心情注入关闭（归 heart 插件管，它才是情绪唯一来源）
- 经期开始日不再自动等于安装日：/身体周期 YYYY-MM-DD 设置，没设就不注入经期状态

给鱼一套会衰减的身体状态：饱食度 / 精力 / 膀胱 / 正餐配额 / 生理周期 / 痛感。
状态跨阈值时注入系统提示词，让她**按人格卡**表现出来，而不是报数值。

2026-11-21 P2（主人拍板「保留生理、砍重叠」）：
- 精力不再自己算：唯一来源是 heart 的 state.json.energy（0-1 → 0-100），
  自动睡着也看 heart 的困线，全系统只剩一套精力。
- 心情字段整个删掉（heart 有十轴情绪，本插件再存一个 mood 就是第二套）。
- 注入走 soul 的 prompt_budget.offer（配额 body=120），不再直接拼 system_prompt。
- /吃饭 顺手往 soul 记一条记忆，让她自己「知道」吃了什么。

命令：
  /身体          看当前状态
  /身体周期      设置经期开始日（如 /身体周期 2026-11-15）
  /吃饭 [吃了什么] 吃一顿（饱食度回升，占正餐配额，并记进记忆）；
                 可以带吃了什么（/吃饭 鱼丸汤），记忆里就写「我刚吃了鱼丸汤」
  /睡觉          去睡觉（只记录睡眠状态；是否回消息由人格/别的插件决定，本插件不拦）
  /上厕所        清空膀胱
  /身体重置      恢复初始状态（管理员）
"""

import asyncio
import importlib.util
import json
import random
import time
from datetime import datetime, timedelta
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.utils.astrbot_path import (
    get_astrbot_plugin_data_path,
    get_astrbot_plugin_path,
)

PLUGIN_ID = "astrbot_plugin_fish_body"
# 2026-11-21 安装改造：原插件写死 Path("/AstrBot/data/plugin_data")，本机实际在
# D:\AstrBot\bot\data\plugin_data —— 改用 AstrBot 官方 API，跟着运行环境走。
DATA_DIR = Path(get_astrbot_plugin_data_path()) / PLUGIN_ID
STATE_FILE = DATA_DIR / "state.json"
# 精力唯一来源：heart 的状态文件（只读，不改它）
HEART_STATE = Path(get_astrbot_plugin_data_path()) / "heart" / "state.json"


def _load_prompt_budget():
    """把 soul 的 prompt_budget 模块按路径加载进来（注入要上账，不能绕开预算）。"""
    try:
        p = (
            Path(get_astrbot_plugin_path())
            / "astrbot_plugin_dafeiyu_soul"
            / "prompt_budget.py"
        )
        spec = importlib.util.spec_from_file_location("dafeiyu_prompt_budget", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[身体] 注入预算模块加载失败，回退直拼（会绕过 4920 上限）: {e}")
        return None


_PB = _load_prompt_budget()


def _heart_energy():
    """heart 的精力（0-1）；读不到返回 None（宁可不报，也不自己编一套）。"""
    try:
        d = json.loads(HEART_STATE.read_text(encoding="utf-8"))
        return max(0.0, min(1.0, float(d.get("energy"))))
    except Exception:
        return None

DEFAULTS = {
    "enable": True,
    "private_only": True,
    "inject_mode": "threshold",      # threshold | always | off
    "inject_cooldown_min": 30,
    "hunger_decay_per_h": 3.2,       # 每小时掉多少饱食度
    "bladder_gain_per_h": 5.5,       # 每小时涨多少尿意
    "sleep_at_energy": 0.08,         # heart 精力低于这个值就自动睡着（0-1）
    "meal_limit": 3,
    "cycle_len": 28,
    "period_len": 5,
    "bladder_away_min": 4,           # 去洗手间静默几分钟
    "sleep_hours": 7,                # 一次睡多久
}

INIT = {
    "hunger": 85.0,
    "bladder": 20.0,
    "meals": 0,
    "meal_day": "",
    "cycle_start": "",
    "cycle_len": 28,
    "period_len": 5,
    "pain_manual": -1.0,             # -1 表示不手动覆盖
    "sleeping_until": "",
    "away_until": "",
    "last_tick": "",
    "last_inject": "",
}


def _now() -> datetime:
    return datetime.now()


def _parse(s: str):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _clean_food(raw: str) -> str:
    """把 `/吃饭 鱼丸汤（两碗）` 后面那串净成一句短的吃了什么。

    2026-11-22 A（主人拍板）：她「吃什么」在系统里原本没有来源——/吃饭 只记饱食度数字，
    对话抽取又把「你的午饭是鱼丸汤」写成「主人今天的午饭是鱼丸汤」，
    两条拼起来得不到「我吃了什么」。让命令自己带内容，零猜测、不跟主人的饭串台。
    """
    s = " ".join(str(raw or "").split())          # 折叠所有空白/换行
    s = s.strip(" \t\"'“”‘’《》「」")            # 去掉两端引号书名号，别写进记忆里
    return s[:20]                                  # 最多 20 字，防一句长文塞进来


def _cfg(cfg, key):
    try:
        v = cfg.get(key)
        return DEFAULTS[key] if v is None else v
    except Exception:
        return DEFAULTS[key]


@register(PLUGIN_ID, "小玖（群分享）", "大肥鱼身体：饱食/精力/尿意/周期/痛感，跨阈值注入人格表现", "1.0.1", "")
class FishBody(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config or {}
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.state = self._load()
        self._task = None
        try:
            self._task = asyncio.create_task(self._loop())
            logger.info("[身体] 已启动")
        except Exception as e:
            logger.warning(f"[身体] 启动失败: {e}")

    # ---------------- 状态读写 ----------------
    def _load(self) -> dict:
        try:
            if STATE_FILE.exists():
                d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                s = dict(INIT)
                s.update(d or {})
                # 2026-11-21 P2：旧版本存过 energy / mood（两套数值冗余），读回来直接丢掉
                s.pop("energy", None)
                s.pop("mood", None)
                return s
        except Exception as e:
            logger.warning(f"[身体] 读取状态失败，用初始值: {e}")
        s = dict(INIT)
        # 2026-11-21：不再自动把「今天」当经期第 1 天——由主人 /身体周期 YYYY-MM-DD 设置，
        # 没设置就不注入经期状态（原插件一装就假经期）。
        if not s.get("last_tick"):
            s["last_tick"] = _fmt(_now())
        if not s.get("meal_day"):
            s["meal_day"] = _now().strftime("%Y-%m-%d")
        return s

    def _save(self) -> None:
        try:
            STATE_FILE.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:
            logger.warning(f"[身体] 写状态失败: {e}")

    # ---------------- 衰减 ----------------
    def _tick(self) -> None:
        now = _now()
        last = _parse(self.state.get("last_tick", "")) or now
        hours = max(0.0, (now - last).total_seconds() / 3600.0)
        if hours <= 0:
            return

        sleeping_until = _parse(self.state.get("sleeping_until", ""))
        sleeping = bool(sleeping_until and now < sleeping_until)

        # 精力归 heart（2026-11-21 P2）：这里不再自己算，只读它的 energy（0-1）
        e01 = _heart_energy()

        if sleeping:
            self.state["hunger"] = max(0.0, self.state["hunger"] - _cfg(self.config, "hunger_decay_per_h") * hours * 0.5)
            self.state["bladder"] = min(100.0, self.state["bladder"] + _cfg(self.config, "bladder_gain_per_h") * hours * 0.3)
        else:
            self.state["hunger"] = max(0.0, self.state["hunger"] - _cfg(self.config, "hunger_decay_per_h") * hours)
            self.state["bladder"] = min(100.0, self.state["bladder"] + _cfg(self.config, "bladder_gain_per_h") * hours)

        # 正餐配额按天归零
        today = now.strftime("%Y-%m-%d")
        if self.state.get("meal_day") != today:
            self.state["meal_day"] = today
            self.state["meals"] = 0

        # 自动睡着：困不困看 heart 的精力（≤ sleep_at_energy）
        if not sleeping and e01 is not None and e01 <= float(_cfg(self.config, "sleep_at_energy")):
            self.state["sleeping_until"] = _fmt(now + timedelta(hours=float(_cfg(self.config, "sleep_hours"))))
            logger.info("[身体] heart 精力过低，自动睡着")

        # 憋不住：自动去洗手间
        if self.state["bladder"] >= 82:
            self.state["bladder"] = 0.0
            self.state["away_until"] = _fmt(now + timedelta(minutes=float(_cfg(self.config, "bladder_away_min"))))
            logger.info("[身体] 膀胱满，去洗手间")

        self.state["last_tick"] = _fmt(now)
        self._save()

    # ---------------- 派生状态 ----------------
    def _cycle(self):
        try:
            start = datetime.strptime(self.state.get("cycle_start", ""), "%Y-%m-%d").date()
        except Exception:
            return 0, False
        length = int(self.state.get("cycle_len") or _cfg(self.config, "cycle_len"))
        period = int(self.state.get("period_len") or _cfg(self.config, "period_len"))
        day = ((_now().date() - start).days % max(1, length)) + 1
        return day, day <= period

    def _pain(self):
        manual = float(self.state.get("pain_manual", -1))
        if manual >= 0:
            return manual
        day, in_period = self._cycle()
        if not in_period:
            return 0.0
        if day <= 2:
            return 62.0
        if day <= 3:
            return 40.0
        return 22.0

    def _sleeping(self):
        until = _parse(self.state.get("sleeping_until", ""))
        return bool(until and _now() < until)

    def _away(self):
        until = _parse(self.state.get("away_until", ""))
        return bool(until and _now() < until)

    # ---------------- 注入 ----------------
    def _urgent(self):
        """当前需要注入的紧急状态（按严重度）。"""
        tags = []
        h = self.state["hunger"]
        e01 = _heart_energy()
        e = None if e01 is None else e01 * 100.0
        b = self.state["bladder"]
        day, in_period = self._cycle()
        pain = self._pain()
        meals = int(self.state.get("meals", 0))
        limit = int(_cfg(self.config, "meal_limit"))

        if h < 18:
            tags.append("饿到发晕")
        elif h < 35:
            tags.append("很饿")
        elif h < 55:
            tags.append("有点饿")

        if e is None:
            pass  # heart 读不到精力，就不报困（不自己编一套）
        elif self._sleeping():
            tags.append("正在睡觉（困得睁不开眼）")
        elif e < 15:
            tags.append("困到快撑不住")
        elif e < 30:
            tags.append("很困")

        if self._away():
            tags.append("刚从洗手间回来")
        elif b >= 70:
            tags.append("憋着尿，坐不住")
        elif b >= 50:
            tags.append("有点想上厕所")

        if in_period:
            if pain >= 55:
                tags.append(f"经期第{day}天，肚子疼得厉害")
            elif pain >= 30:
                tags.append(f"经期第{day}天，小腹坠疼")
            else:
                tags.append(f"经期第{day}天")

        if meals >= limit:
            tags.append("今天正餐吃满了，再吃就撑了")

        return tags

    def _inject_text(self):
        tags = self._urgent()
        if not tags:
            return ""
        return (
            "【你此刻的身体】" + "·".join(tags) + "。\n"
            "这是你真实的身体感受，请按你的人格自然表现出来："
            "不要报数值、不要说'系统''模块'、不要解释这行字的存在；"
            "该抱怨就抱怨，该撒娇就撒娇，该没力气就没力气。"
        )

    # 2026-11-25：严重状态无视冷却——饿到发晕 / 憋不住 / 困到撑不住 / 经期疼得厉害，
    # 这些不能因为「距上次注入不到 30 分钟」就让她一无所知（那天她说"不饿"，饱食度其实 4.0）。
    # 文本在同一个 tag 组合下是稳定的，所以每轮注入不破缓存前缀。
    _SEVERE_TAGS = ("饿到发晕", "憋着尿", "困到快撑不住", "疼得厉害")

    def _should_inject(self) -> bool:
        mode = str(_cfg(self.config, "inject_mode") or "threshold")
        if mode == "off":
            return False
        tags = self._urgent()
        if not tags:
            return False
        if mode == "always":
            return True
        # threshold：严重状态每轮都注；普通状态攒冷却，不反复刷
        if any(any(s in t for s in self._SEVERE_TAGS) for t in tags):
            return True
        last = _parse(self.state.get("last_inject", ""))
        cd = float(_cfg(self.config, "inject_cooldown_min"))
        if last and (_now() - last).total_seconds() < cd * 60:
            return False
        return True

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        try:
            if not _cfg(self.config, "enable"):
                return
            if _cfg(self.config, "private_only") and not event.is_private_chat():
                return
            self._tick()
            if not self._should_inject():
                return
            text = self._inject_text()
            if not text:
                return
            if _PB is not None:
                # 2026-11-21 P2：上账再拼，守 4920 总预算（以前直接拼，等于偷偷超预算）
                text = _PB.offer(req, "body", text, quota=_PB.QUOTAS.get("body", 120))
            if not text:
                return
            # 2026-11-28：身体状态是间歇注入的（有冷却），拼进 system prompt 会
            # 让缓存前缀整段作废 → 改挂用户消息尾部、不进历史。
            try:
                from astrbot.core.agent.message import TextPart as _TP
            except Exception:  # noqa: BLE001
                _TP = None
            if _TP is not None:
                req.extra_user_content_parts.append(_TP(text=text).mark_as_temp())
            else:
                req.system_prompt = (req.system_prompt or "") + "\n\n" + text
            self.state["last_inject"] = _fmt(_now())
            self._save()
        except Exception as e:
            logger.warning(f"[身体] 注入失败: {e}")

    # ---------------- 后台刷新 ----------------
    async def _loop(self):
        await asyncio.sleep(60)
        while True:
            try:
                self._tick()
            except Exception as e:
                logger.warning(f"[身体] 定时刷新异常: {e}")
            await asyncio.sleep(600)

    def terminate(self):
        if self._task:
            self._task.cancel()

    # ---------------- 命令 ----------------
    def _report(self) -> str:
        self._tick()
        h = self.state["hunger"]
        e01 = _heart_energy()
        b = self.state["bladder"]
        day, in_period = self._cycle()
        pain = self._pain()
        meals = int(self.state.get("meals", 0))
        limit = int(_cfg(self.config, "meal_limit"))

        def bar(v, n=10):
            k = int(round(max(0.0, min(100.0, v)) / 100.0 * n))
            return "█" * k + "░" * (n - k)

        e_line = (
            f"精　力 {e01 * 100:5.1f}  {bar(e01 * 100)}"
            if e01 is not None
            else "精　力    —  （heart 状态读不到）"
        )
        lines = [
            f"饱食度 {h:5.1f}  {bar(h)}",
            e_line,
            f"膀　胱 {b:5.1f}  {bar(b)}",
            f"正　餐 {meals}/{limit} 顿",
        ]
        if not self.state.get("cycle_start"):
            lines.append("经　期 未设置（发 /身体周期 2026-11-15 设置开始日）")
        elif in_period:
            lines.append(f"经　期 第 {day} 天 · 痛感 {pain:.0f}")
        else:
            lines.append(f"经　期 未在期中（周期第 {day} 天）")
        if self._sleeping():
            lines.append(f"状　态 睡觉中（到 {self.state.get('sleeping_until')}）")
        elif self._away():
            lines.append(f"状　态 洗手间（到 {self.state.get('away_until')}）")
        else:
            lines.append("状　态 醒着")
        tags = self._urgent()
        if tags:
            lines.append("")
            lines.append("此刻：" + "·".join(tags))
        return "\n".join(lines)

    @filter.command("身体")
    async def cmd_body(self, event: AstrMessageEvent):
        yield event.plain_result(self._report())

    @filter.command("身体周期")
    async def cmd_cycle_start(self, event: AstrMessageEvent, date: str = ""):
        """设置经期开始日：/身体周期 2026-11-15（不设置就不注入经期状态）。"""
        date = (date or "").strip()
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except Exception:  # noqa: BLE001
            yield event.plain_result("格式要这样：/身体周期 2026-11-15")
            return
        self.state["cycle_start"] = date
        self._save()
        day, in_period = self._cycle()
        yield event.plain_result(
            f"经期开始日已设为 {date}（今天周期第 {day} 天{'，在经期' if in_period else ''}）"
        )

    @filter.command("吃饭")
    async def cmd_eat(self, event: AstrMessageEvent, food: GreedyStr):
        # 2026-11-22 A：支持 /吃饭 鱼丸汤 —— 记忆里直接写「我刚吃了鱼丸汤」，
        # 不再只留一句「吃了一顿（饱食度 87）」让她不知道自己吃了啥。
        # GreedyStr：把「鱼丸汤 两碗」整句接住，不按空格切碎；不带参数时是空串。
        food = _clean_food(food)
        self._tick()
        meals = int(self.state.get("meals", 0))
        limit = int(_cfg(self.config, "meal_limit"))
        if meals >= limit:
            yield event.plain_result(f"今天已经吃了 {meals} 顿，再吃要撑了。")
            return
        gain = random.uniform(28, 38)
        self.state["hunger"] = min(100.0, self.state["hunger"] + gain)
        self.state["meals"] = meals + 1
        self._save()
        remembered = self._remember_meal(self.state["meals"], food)
        suffix = "，已记进记忆" if remembered else ""
        label = f"吃了{food}" if food else "吃了一顿"
        yield event.plain_result(
            f"{label}，饱食度 +{gain:.0f}（现在 {self.state['hunger']:.0f}）"
            f"· 今日 {self.state['meals']}/{limit}{suffix}"
        )

    def _remember_meal(self, meals: int, food: str = "") -> bool:
        """把「吃了」写进 soul 的记忆，她才知道——命令回执进不了她的上下文。

        2026-11-22 A：带 food 时写「我刚吃了鱼丸汤」，这条的记忆归属就是她自己，
        不再需要靠时间窗去别的记忆里猜（猜出来多半是主人的饭）。
        """
        try:
            meta = self.context.get_registered_star("astrbot_plugin_dafeiyu_soul")
            soul_inst = getattr(meta, "star_cls", None) if meta else None
            soul = getattr(soul_inst, "soul", None) if soul_inst else None
            if soul is None:
                logger.info("[身体] soul 未就绪，这顿饭不写记忆")
                return False
            what = f"我刚吃了{food}" if food else "我刚吃了一顿"
            note = (
                f"{_now():%m-%d %H:%M} {what}"
                f"（现在饱食度 {self.state['hunger']:.0f}，今天第 {meals} 顿）"
            )
            item = soul.add_note(
                note, level="普通", src={"kind": "body", "text": "/吃饭", "ts": time.time()}
            )
            if item is None:
                return False
            soul.save()
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[身体] 吃饭写记忆失败: {e}")
            return False

    @filter.command("睡觉")
    async def cmd_sleep(self, event: AstrMessageEvent):
        # 2026-11-21：原 docstring 说「期间不回消息」，代码没实现（只记录状态）。
        # 这里如实保留状态记录；回不回消息由人格/别的插件决定，本插件不拦。
        self._tick()
        hours = float(_cfg(self.config, "sleep_hours"))
        self.state["sleeping_until"] = _fmt(_now() + timedelta(hours=hours))
        self._save()
        yield event.plain_result(f"去睡了，{hours:.0f} 小时后再叫醒她。")

    @filter.command("上厕所")
    async def cmd_pee(self, event: AstrMessageEvent):
        self._tick()
        self.state["bladder"] = 0.0
        self.state["away_until"] = _fmt(_now() + timedelta(minutes=float(_cfg(self.config, "bladder_away_min"))))
        self._save()
        yield event.plain_result("清空了，刚回来。")

    @filter.command("身体重置")
    async def cmd_reset(self, event: AstrMessageEvent):
        if not event.is_admin():
            yield event.plain_result("只有管理员能重置。")
            return
        s = dict(INIT)
        s["cycle_start"] = ""  # 2026-11-21：重置后也不猜经期，等主人设
        s["last_tick"] = _fmt(_now())
        self.state = s
        self._save()
        yield event.plain_result("身体状态已重置。")
