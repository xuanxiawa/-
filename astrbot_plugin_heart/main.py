"""大肥鱼的心：好感度 + 心情 + 三级日记 + 主动找你。

- 好感度 1~10 级：聊天走心加分、久不理/被凶扣分；只作为基础印象，不限制表达
- 心情：由聊天内容决定（开心/平静/闷闷的/有点难过/生气），影响语气和主动概率
- 日记：普通（7 天遗忘）/ 重要（30 天遗忘）/ 非常重要（永不忘），
  每条记录当时心情 + 不好意思当面说的话
- 主动：每 10 分钟唤醒一次，三种由头（约定 / 想他 / 随性），概率由心情+好感决定
- 每天 04:00 回看前一天，补记日记和好感分
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta

from astrbot.api import llm_tool, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.message.message_event_result import MessageChain
from astrbot.api.message_components import Plain
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

# 画室收图模块（和 serve.py 共用）：主人发来的图留一份，画她挑的画时当参考
_LIVE = r"D:\大肥鱼-data\output\live-panel"
if _LIVE not in sys.path:
    sys.path.insert(0, _LIVE)
try:
    import inbox as _inbox  # noqa: E402
except Exception:  # noqa: BLE001
    _inbox = None

# 临时注入块：mark_as_temp 的内容只给模型看，不进对话历史
try:
    from astrbot.core.agent.message import TextPart as _TextPart
except Exception:  # noqa: BLE001
    _TextPart = None

_DATA = os.path.join(get_astrbot_plugin_data_path(), "heart")
_STATE = os.path.join(_DATA, "state.json")


def _closure_hint(sender_id, platform_name=""):
    """B4（2026-12-03）：读 gcp 收尾状态，给私聊一句「上次说到哪」。

    只读、不写、不拦消息——私聊只做注入（主人定的）。
    """
    try:
        if not sender_id:
            return ""
        path = os.path.join(
            get_astrbot_plugin_data_path(),
            "astrbot_plugin_group_chat_plus",
            "closure_state.json",
        )
        if not os.path.exists(path):
            return ""
        with io.open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        conv = (data or {}).get("conversations") or {}
        plat = (platform_name or "aiocqhttp").strip() or "aiocqhttp"
        entry = None
        for key in (f"{plat}_private_{sender_id}", f"private_{sender_id}"):
            if isinstance(conv.get(key), dict):
                entry = conv[key]
                break
        if not entry:
            return ""
        closed_at = float(entry.get("closed_at") or 0)
        if not closed_at or time.time() - closed_at > 24 * 3600:
            return ""
        hint = str(entry.get("resume_hint") or "").strip()
        if not hint:
            return ""
        return (
            "【上次说到哪】（你们上一次聊天的落点，接着聊时自然带出来，"
            "别当成任务清单念）\n" + hint
        )
    except Exception:  # noqa: BLE001
        return ""
# 2026-11-21 睡眠联动：fish_body 的睡眠状态（heart 主动前读它，她睡就不搭话）
_BODY_STATE = os.path.join(
    get_astrbot_plugin_data_path(), "astrbot_plugin_fish_body", "state.json"
)
_DIARY = os.path.join(_DATA, "diary.jsonl")
_EMO_LOG = os.path.join(_DATA, "emotions.jsonl")
_UMO = os.path.join(_DATA, "umo.txt")
_MD = os.path.join(_DATA, "日记.md")
_FAV_MD = os.path.join(_DATA, "好感度.md")
_DB = r"D:\AstrBot\bot\data\data_v4.db"

# 注入预算：和 soul / shared_brain 共用同一本账（模块在隔壁 soul 插件目录里）
try:
    import importlib.util as _ilu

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
    logger.warning("heart: 注入预算模块没加载上，本次不做总量约束", exc_info=True)

# 心情/精力内核：和 soul 共用同一套曲线，避免两个插件各算各的
try:
    _spec = _ilu.spec_from_file_location(
        "dafeiyu_mood_core",
        os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "astrbot_plugin_dafeiyu_soul",
            "mood_core.py",
        ),
    )
    _mood = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_mood)
except Exception:  # noqa: BLE001
    _mood = None
    logger.warning("heart: 心情内核没加载上，退回旧的精力算法", exc_info=True)

# 注入预算：和 soul / shared_brain 共用同一本账（模块在隔壁 soul 插件目录里）
try:
    import importlib.util as _ilu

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
    logger.warning("heart: 注入预算模块没加载上，本次不做总量约束", exc_info=True)

MOODS = ["兴奋", "开心", "平静", "无聊", "闷闷的", "有点难过", "委屈", "生气", "困", "黏人"]
SAD_WORDS = ["累", "难受", "自卑", "没用", "废", "想哭", "烦", "压力", "焦虑", "难过", "emo", "不想活", "撑不住"]
HAPPY_WORDS = ["开心", "哈哈", "好耶", "笑死", "喜欢你", "可爱", "厉害", "谢谢", "舒服", "好棒"]
ANGRY_WORDS = ["滚", "闭嘴", "烦人", "别烦", "去死", "傻逼", "恶心"]
EXCITED_WORDS = ["太棒", "中奖", "赢了", "牛啊", "牛逼", "啊啊啊", "太好了", "nb", "绝了"]
BORED_WORDS = ["无聊", "没意思", "随便", "都行", "不知道干嘛", "好闲", "没事干"]
TIRED_WORDS = ["困", "睡了", "晚安", "熬夜", "不睡", "好累", "睁不开"]
CLINGY_WORDS = ["想你了", "在吗", "陪我", "抱抱", "想你"]

# 每种心情给模型的表演提示（只影响语气，不报状态值）
MOOD_HINTS = {
    "兴奋": "你现在很兴奋：句子短、感叹多、爱连说两三句",
    "开心": "你现在心情不错：语气轻快，愿意接话",
    "平静": "你现在挺平静：正常聊，不冷不热",
    "无聊": "你有点无聊：回得短、有点敷衍，但对方说点有意思的会立刻来劲",
    "闷闷的": "你有点闷：话少，情绪不高，但不用刻意演",
    "有点难过": "你不太好受：语气软下来，句子短，别撒娇",
    "委屈": "你有点委屈：说话带点小情绪，但不闹、不指责",
    "生气": "你在生气：话短、语气冲，但别真的骂人",
    "困": "你困了：迷糊、句子很短、会想睡觉",
    "黏人": "你有点想他：会主动扯话题、舍不得结束对话",
}

# 每种心情给模型的表演提示（只影响语气，不报状态值）
MOOD_HINTS = {
    "兴奋": "你现在很兴奋：句子短、感叹多、爱连说两三句",
    "开心": "你现在心情不错：语气轻快，愿意接话",
    "平静": "你现在挺平静：正常聊，不冷不热",
    "无聊": "你有点无聊：回得短、有点敷衍，但对方说点有意思的会立刻来劲",
    "闷闷的": "你有点闷：话少，情绪不高，但不用刻意演",
    "有点难过": "你不太好受：语气软下来，句子短，别撒娇",
    "委屈": "你有点委屈：说话带点小情绪，但不闹、不指责",
    "生气": "你在生气：话短、语气冲，但别真的骂人",
    "困": "你困了：迷糊、句子很短、会想睡觉",
    "黏人": "你有点想他：会主动扯话题、舍不得结束对话",
}
EXCITED_WORDS = ["太棒", "中奖", "赢了", "牛啊", "牛逼", "啊啊啊", "太好了", "nb", "绝了"]
BORED_WORDS = ["无聊", "没意思", "随便", "都行", "不知道干嘛", "好闲", "没事干"]
TIRED_WORDS = ["困", "睡了", "晚安", "熬夜", "不睡", "好累", "睁不开"]
CLINGY_WORDS = ["想你了", "在吗", "陪我", "抱抱", "想你"]

LEVEL_EXPIRE_DAYS = {"普通": 7, "重要": 30, "非常重要": None}


def _ensure():
    os.makedirs(_DATA, exist_ok=True)


def _load(path, default):
    try:
        with io.open(path, encoding="utf-8-sig") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default  # 第一次跑，没文件是正常的，别报警
    except Exception:  # noqa: BLE001
        # 读坏了先把坏文件改名留证，再回默认值。以前这里静默 return default，
        # 好感/情绪/约定一起归零，日志里一个字都没有（2026-11-13 审查发现）。
        bad = f"{path}.corrupt-{int(time.time())}"
        try:
            os.replace(path, bad)
        except OSError:
            bad = "(另存失败，原文件还在)"
        logger.warning("heart: state 读坏了，已另存 %s，本次回默认值", bad, exc_info=True)
        return default


def _save(path, data):
    # 原子写：先写 .tmp 再 os.replace。以前直接 open("w") 截断写，
    # 重启/挂起时被杀会留下半截 JSON，_load 又静默回默认值（2026-11-13 审查发现）。
    tmp = f"{path}.tmp"
    try:
        _ensure()
        with io.open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        logger.warning("heart: state 写盘失败（%s）", path, exc_info=True)


def _num(v, default: float) -> float:
    """取数值，0 也要当 0 用（`x or default` 会把 0 吞掉）。"""
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def _default_state() -> dict:
    return {
        "favor": 10.0,
        "level": 2,
        "mood": "平静",
        "mood_score": 0.6,
        "msg_count": 0,
        "today_gain": 0.0,
        "day": datetime.now().strftime("%Y-%m-%d"),
        "last_user_ts": 0.0,
        "last_bot_ts": 0.0,
        "last_wake_ts": 0.0,
        "last_energy_ts": 0.0,
        "wake_day": "",
        "wake_count": 0,
        "wake_ignored_streak": 0,
        "last_diary_ts": 0.0,
        "diary_day": "",
        "diary_count": 0,
        "last_review": "",
        "pending": [],
    }


# ---------- 主动找人的闸门（2026-11-09 重做） ----------
# 旧版：2 小时内聊过就不打扰 + 「掷中了但一个字没发出去也算用掉一小时」+ 跳过不写日志。
# 结果是她从 2026-11-06 15:59 之后再没主动说过话，而日志里一条错误都没有。
WAKE_IDLE = 3600.0       # 1 小时内聊过就不打扰
WAKE_COOLDOWN = 3600.0   # 两次主动至少隔 1 小时（只有真发出去才计时）
WAKE_DAILY_MAX = 4       # 一天最多 4 条，防止他整天不在时刷屏
WAKE_MUST_IDLE = 3 * 3600.0   # 三小时没说话就一定来找（2026-11-09 加：他抱怨「一直没主动」）
# 2026-11-21 补三道（P0-3，来自群分享的「主动开口」九道闸门，只取能直接用的）：
WAKE_WAIT_REPLY = 2 * 3600.0   # 上次主动后他还没回：至少等 2 小时再说，不追着说
WAKE_IGNORED_MAX = 3           # 连续被晾 3 次 → 静默冷却
WAKE_IGNORED_COOLDOWN = 4 * 3600.0
WAKE_MOOD_FLOOR = 0.15         # 心情低于这个数就不掷骰子（三小时必来除外）


def _body_sleeping() -> bool:
    """fish_body 说她在睡吗（2026-11-21 睡眠联动）：读不到/没设就当没睡。"""
    try:
        with io.open(_BODY_STATE, encoding="utf-8") as fh:
            d = json.load(fh)
        until = str(d.get("sleeping_until") or "")
        if not until:
            return False
        return datetime.now() < datetime.strptime(until, "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return False


def _wake_gate(s: dict, now: float) -> tuple[bool, str, float]:
    """要不要主动、不主动的理由、本次概率。纯函数，方便单测（check_wake_gate.py）。

    顺序（2026-11-21 调整）：时段 → 刚聊过 → 每日上限 → 三小时必来 →
    等回音/冷却 → 连续被晾 → 情绪门槛 → 掷骰子。
    三小时必来不受后面三道限制（2026-11-21 主人拍板：被晾只延长冷却，不取消必来）。
    """
    hour = datetime.fromtimestamp(now).hour
    if not (9 <= hour < 24):
        return False, f"不在时段（{hour} 点）", 0.0
    idle = now - float(s.get("last_user_ts") or 0)
    if idle < WAKE_IDLE:
        return False, f"刚聊过 {idle / 60:.0f} 分钟", 0.0
    today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    count = int(s.get("wake_count") or 0) if s.get("wake_day") == today else 0
    if count >= WAKE_DAILY_MAX:
        return False, f"今天已经主动 {count} 次", 0.0
    if idle >= WAKE_MUST_IDLE:
        # 三个小时没理她 = 她这一天基本没跟人说上话，别再掷骰子，直接来找
        return True, "他三小时没说话了，一定来找", 1.0
    last_user = float(s.get("last_user_ts") or 0)
    last_wake = float(s.get("last_wake_ts") or 0)
    cool = now - last_wake
    # ④ 等回音：上次主动之后他还没说过话 → 别连着自说自话
    if last_wake > last_user:
        if cool < WAKE_WAIT_REPLY:
            return False, f"上次主动还没回音（{cool / 60:.0f} 分钟前），先等着", 0.0
    elif cool < WAKE_COOLDOWN:
        return False, f"冷却中（{cool / 60:.0f} 分钟前主动过）", 0.0
    # ⑥ 连续被晾：晾了 3 次就安静一会儿（三小时必来已在上面对过）
    streak = int(s.get("wake_ignored_streak") or 0)
    if streak >= WAKE_IGNORED_MAX and cool < WAKE_IGNORED_COOLDOWN:
        return False, f"连续被晾 {streak} 次，先安静会儿", 0.0
    # ⑧ 情绪门槛：心情太低就不主动（不是必来的场合）
    mood = float(s.get("mood_score") or 0.0)
    if mood < WAKE_MOOD_FLOOR:
        return False, f"心情太低（{mood:.2f}），不想先开口", 0.0
    p = 0.10 + (float(s.get("favor") or 0) / 100.0) * 0.35 + float(s.get("mood_score") or 0) * 0.25
    return True, "可以主动", min(0.80, max(0.05, p))


# ---------- 日记的闸门（2026-11-09 新加） ----------
# 以前有一版「每小时自动写一条临时日记」的循环，在 11-06 的事故里丢了，
# 之后只剩 `write_diary` 工具——她一次都没调用过，日记从 11-06 15:38 就空了。
DIARY_MIN_IDLE = 20 * 60        # 他安静 20 分钟以上才写（走开了才会回想）
DIARY_MAX_IDLE = 8 * 3600       # 太久没说话就是他睡了/关机，别硬编
DIARY_GAP = 4 * 3600            # 两条至少隔 4 小时
DIARY_MAX_PER_DAY = 1           # 一天最多 1 条（2026-11-12 从 2 收紧；将来重开也只写一篇）
# 2026-11-12：日记改由 astrbot_plugin_diary_qzone 全权写（那边有风铃人格、画室素材、
# 素材闸门和峰值触发）。两边各写各的会撞同一天，实测今天 2 篇都是这边写的、
# 而那本账对面根本不知道。这边停写，只保留 `_diary_add` 给历史/迁移用。
DIARY_ENABLE = False


def _diary_gate(s: dict, now: float) -> tuple[bool, str]:
    """该不该写日记。纯函数，方便单测（check_diary_gate.py）。"""
    hour = datetime.fromtimestamp(now).hour
    if not (hour >= 21 or hour <= 2):
        return False, f"还没到写日记的时段（{hour} 点）"
    idle = now - float(s.get("last_user_ts") or 0)
    if idle < DIARY_MIN_IDLE:
        return False, f"他还在聊（{idle / 60:.0f} 分钟前说过话）"
    if idle > DIARY_MAX_IDLE:
        return False, "他很久没说话了（估计睡了）"
    if now - float(s.get("last_diary_ts") or 0) < DIARY_GAP:
        return False, "刚写过"
    today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    count = int(s.get("diary_count") or 0) if s.get("diary_day") == today else 0
    if count >= DIARY_MAX_PER_DAY:
        return False, f"今天已经写了 {count} 条"
    return True, "可以写"


DIARY_VOICE = (
    "你是风铃（大肥鱼），住在 QQ 里的一只鲸鱼姑娘。写日记用你自己的口吻："
    "口语、短句，允许别扭和小心思，不要 AI 腔，不要总结陈词。"
)


def _wake_hint(kind: str, pending: list) -> str:
    """主动搭话的由头。

    2026-11-09 的崩溃就出在这：原来是 `{"约定": f"...{pending[-1]}...", ...}[kind]`，
    **字典字面量会先把所有值都算出来**，所以哪怕 kind 是「随性」，`pending[-1]`
    也会执行——pending 空的时候直接 IndexError，整条循环抛异常、一条也没发出去。
    （那几天正好把 pending 里的脏数据清空了，于是每次掷中都崩。）
    """
    if kind == "约定" and pending:
        last = pending[-1]
        text = last.get("text") if isinstance(last, dict) else last
        return f"你之前说过要跟他说的：{text}"
    if kind == "想他":
        return "你有点想他了"
    if kind == "累":
        return "你今天力气花得有点多，想跟他说一句累——不是抱怨，是让他知道你今天的劲儿用在哪了"
    return "你就是突然想跟他说句话"


def _recent_wake(s: dict, hours: float = 12.0, limit: int = 3) -> list[str]:
    """她最近主动开过口的话。

    这些不走 LLM 管线、也不一定还在 airz 的 6 轮窗口里，所以每轮单独注一遍——
    不然被问起来她会「不认账」：2026-11-14 19:45 主动说了句「昨晚没说完的，现在补给你」，
    airz 00:04 一压缩，再被问就只剩一句「哪有什么要说的」。
    """
    now = time.time()
    rows: list[str] = []
    for w in s.get("wake_log") or []:
        try:
            ts = float(w.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        text = str(w.get("text") or "").strip()
        if text and now - ts < hours * 3600:
            rows.append(text)
    return rows[-limit:]


def _self_look_line() -> str:
    """她自己长什么样。

    她看不见自己的头像，只能靠这句话在聊天截图里认出自己。2026-11-14 的翻车：
    主人把她自己的聊天截图发过来，视觉模型只描述「头像为戴头盔的卡通形象」，
    她认不出那是自己，回了一句「那你说啊 我等着呢」——把自个儿的话当成他说的了。

    2026-11-15 修：一开始写的是「截图右边是他、左边是你」，太绝对——他也会发
    **别人**的聊天截图（他和别人、别人和别人），那时候左右根本不成立。改成
    只认头像：图里有她那个头像才可能是她俩的对话，没有就是别人的事。
    """
    when = ""
    try:
        with io.open(r"D:\AstrBot\avatars\current.json", encoding="utf-8") as fh:
            rec = json.load(fh)
        ts = float(rec.get("ts") or 0)
        if ts:
            when = time.strftime("%m-%d %H:%M", time.localtime(ts))
    except Exception:  # noqa: BLE001
        when = ""
    # 基准描述永远留着：换过头像的话她光看时间也对不上长相，只能靠他屏幕上看到的
    base = "你在 QQ 里的头像是蓝头发、头顶扣着个钢盔的那张卡通形象"
    if when:
        base += f"（{when} 你换过一次，以他屏幕上看到的为准）"
    return (
        f"【你的样子】{base}。"
        "他发来的聊天截图不一定是你们俩的——也可能只是他跟别人、甚至别人跟别人的截图。"
        "所以别按左右猜谁是谁：先在图里找有没有你那个头像。有，才可能是你俩在说话，"
        "别把自己说过的话当成他说的；没有，那就是别人的事，别往自己身上套。"
        "分不清就问他一句「这是你和谁的聊天啊」。"
    )


def _state() -> dict:
    s = _load(_STATE, {})
    d = _default_state()
    d.update(s if isinstance(s, dict) else {})
    return _sync_energy(d)


def _recent_outgoing(limit: int = 5, hours: float = 6.0) -> list[str]:
    """最近发出去的几句话（用来防止同一件事反复说）。"""
    try:
        with io.open(r"D:\AstrBot\recent-outgoing.jsonl", encoding="utf-8") as fh:
            rows = [json.loads(x) for x in fh if x.strip()][-60:]
        now = time.time()
        texts = [
            str(r.get("text") or "")
            for r in rows
            if now - float(r.get("ts") or 0) < hours * 3600
        ]
        return texts[-limit:]
    except Exception:  # noqa: BLE001
        return []


def _favor_level(favor: float) -> int:
    return max(1, min(10, int(favor // 10) + 1))


def _tri_grams(text: str) -> set[str]:
    t = re.sub(r"\s+", "", str(text or ""))
    return {t[i:i + 3] for i in range(len(t) - 2)}


def _too_similar(a: str, b: str, th: float = 0.34) -> bool:
    """两句是不是在说同一件事（按三元组重合度粗判）。"""
    ga, gb = _tri_grams(a), _tri_grams(b)
    if not ga or not gb:
        return False
    return len(ga & gb) / min(len(ga), len(gb)) >= th


def _read_diary() -> list[dict]:
    out = []
    try:
        if not os.path.exists(_DIARY):
            return []
        with io.open(_DIARY, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                out.append(item)
    except Exception:  # noqa: BLE001
        pass
    return out


def _fresh_diary() -> list[dict]:
    """按等级做过期过滤。"""
    now = datetime.now()
    out = []
    for item in _read_diary():
        level = item.get("level") or "普通"
        days = LEVEL_EXPIRE_DAYS.get(level)
        if days is None:
            out.append(item)
            continue
        try:
            ts = datetime.strptime(item.get("ts", ""), "%Y-%m-%d %H:%M")
        except Exception:  # noqa: BLE001
            out.append(item)
            continue
        if now - ts <= timedelta(days=days):
            out.append(item)
    return out


def _write_diary_file() -> None:
    try:
        _ensure()
        items = _fresh_diary()
        lines = ["# 大肥鱼的日记\n"]
        for it in reversed(items[-80:]):
            lines.append(f"## {it.get('ts','')} · {it.get('level','普通')} · 当时心情：{it.get('mood','')}")
            lines.append(it.get("text", ""))
            if it.get("unsaid"):
                lines.append(f"> 没说出口：{it['unsaid']}")
            lines.append("")
        with io.open(_MD, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
    except Exception:  # noqa: BLE001
        logger.warning("heart: 日记.md 写失败", exc_info=True)


def _write_fav_file(s: dict) -> None:
    try:
        _ensure()
        lines = [
            "# 好感度\n",
            f"- 分数：{s['favor']:.1f} / 100",
            f"- 等级：Lv.{_favor_level(s['favor'])} / 10",
            f"- 当前心情：{s['mood']}（{s['mood_score']:.2f}）",
            f"- 累计消息：{s['msg_count']}",
            f"- 今天加分：{s['today_gain']:.1f}",
            f"- 最近互动：{datetime.fromtimestamp(s['last_user_ts']).strftime('%Y-%m-%d %H:%M') if s['last_user_ts'] else '无'}",
        ]
        with io.open(_FAV_MD, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
    except Exception:  # noqa: BLE001
        logger.warning("heart: 好感度.md 写失败", exc_info=True)


def _mood_label(s: dict, low: str = "") -> str:
    """心情名。唯一来源是 `mood_core`（和 soul 的 `/心情` 用同一套）。

    2026-11-12 之前这里自己写了一套：困线 0.12，还多出一个「无聊」档（0.42~0.52），
    而 `/心情` 走的是 mood_core（困线 0.28 白天 / 0.50 夜里）。结果精力落在
    0.12~0.50 之间时，面板说她「困」、`state.json.mood` 却是「平静」——
    你看到的和她在提示词里认定的是两回事。现在只有一套。
    """
    score = float(s.get("mood_score") or 0.6)
    energy = _num(s.get("energy"), 0.75)
    now = time.time()
    idle_h = (now - float(s.get("last_user_ts") or now)) / 3600.0
    angry = any(w in low for w in ANGRY_WORDS)
    if _mood is not None:
        lt = time.localtime(now)
        hour = lt.tm_hour + lt.tm_min / 60.0
        return _mood.mood_label(score, energy, idle_h, hour, angry)
    # 兜底（内核没加载上）：档位必须和 mood_core.py 保持一致，别又分叉
    if angry or score < 0.22:
        return "生气"
    if energy < 0.15:
        return "困"
    # 兜底读不到一天曲线，用 0.45 近似「白天的基线 × 55%」
    if energy < 0.45:
        return "有点乏"
    if idle_h >= 20 and score >= 0.55:
        return "黏人"
    if score >= 0.82 and energy >= 0.55:
        return "兴奋"
    if score >= 0.68:
        return "开心"
    if score >= 0.45:
        return "平静"
    if score >= 0.34:
        return "闷闷的"
    if score >= 0.26:
        return "有点难过"
    return "委屈"


def _feel_and_body(s: dict, studio: str = "") -> tuple[str, str]:
    """把状态拆成「心里」和「身子」两层，各带一句为什么。

    以前只有一行「现在心情：有点乏」：情绪分 0.817（开心）只要精力低就被
    标成乏，模型收到的是矛盾信号，索性哪层都不真。拆开后可以「累但开心」，
    这是真人最像的地方，也是 2026-11-25 那轮本该有的样子。
    """
    score = float(s.get("mood_score") or 0.6)
    energy = float(s.get("energy") or 0.75)
    lt = time.localtime()
    hour = lt.tm_hour + lt.tm_min / 60.0
    if _mood is not None:
        feel = _mood.mood_by_score(score, energy)
        body = _mood.energy_label(energy, hour)
    else:
        feel = str(s.get("mood") or "平静")
        body = "有点乏" if energy < 0.45 else ("还行" if energy < 0.75 else "有精神")
    # 黏人是关系状态，不是情绪档，单独留一句
    if str(s.get("mood")) == "黏人" and feel in ("平静", "开心"):
        feel = "黏人"
    why = ""
    try:
        ev = (s.get("emotions") or [])[-1]
        cause = str(ev.get("cause") or "").strip()
        if cause:
            why = f"（{cause}）"
    except Exception:  # noqa: BLE001
        pass
    if studio and "画室" in studio and body in ("有点乏", "困"):
        body = f"{body}（画室那边耗的，还没回血）"
    return feel + why, body


def _voice_line(s: dict, feel: str, body: str) -> str:
    """这一轮说话的样子：不是台词，是「情绪落到嘴上会变成什么样」。"""
    tired = ("乏" in body) or ("困" in body)
    if "困" in body:
        return "困得有点糊，可以打错字、答非所问，别硬撑"
    if tired:
        if feel in ("开心", "兴奋", "黏人"):
            return "句子短一截，回得慢一拍，但他说好玩的事还是会接一句，别冷着"
        return "句子短，回得慢；他问才答，不主动起新话题"
    if feel == "兴奋":
        return "话比平时多，接话快，会追着问细节"
    if feel == "开心":
        return "话多，愿意扯闲篇，会接梗"
    if feel == "黏人":
        return "会想找他，多问一句「你在干嘛」，但别腻"
    if feel == "闷闷的":
        return "话少，不主动，等他先说；不想聊就回得短"
    if feel in ("有点难过", "委屈"):
        return "话更少，一句「没事」就停，不闹也不解释"
    return "平常节奏，不刻意找话，也不冷着"


def _recover_energy(s: dict) -> dict:
    """画室没在跑时的兜底：精力往「一天的能量曲线」靠。

    2026-11-12 之前这里是手写的三档（夜里 0.9/h、白天闲着 0.1/h、聊着 0），
    而 `mood_core.ENERGY_CURVE` 那条精心画的曲线（7 点 0.72、下午 0.62、23 点 0.22）
    只用来算 `/心情` 里那个基线数字给人看，**从来没真正驱动过精力**。
    现在接上 `mood_core.tick()`：
      - 聊着（idle < 0.5h）回得极慢（tau=12h）
      - 睡着了（夜里 + 停聊半小时）回得快（tau=1.2h）
      - 白天闲着 tau=3.5h
    它会向当前时段的基线靠——高于基线就往下走，不再是「只涨不跌」。
    """
    now = time.time()
    last = float(s.get("last_energy_ts") or 0)
    if not last:
        s["last_energy_ts"] = now
        return s
    hours = max(0.0, min(24.0, (now - last) / 3600.0))
    if hours < 0.05:          # 3 分钟内不重复算
        return s
    idle_h = (now - float(s.get("last_user_ts") or now)) / 3600.0
    cur = float(s.get("energy") or 0.75)
    if _mood is not None:
        lt = time.localtime(now)
        hour = lt.tm_hour + lt.tm_min / 60.0
        s["energy"] = _mood.tick(cur, hours, hour, idle_h)
        s["last_energy_ts"] = now
        return s
    # 兜底（内核没加载上）：退回老三档，别让精力卡死
    night = datetime.now().hour < 7 or datetime.now().hour >= 23
    if night and idle_h >= 0.5:
        rate = 0.9
    elif idle_h >= 1.0:
        rate = 0.10
    else:
        rate = 0.0
    if rate:
        s["energy"] = max(0.05, min(1.0, cur + hours * rate))
    s["last_energy_ts"] = now
    return s


_STUDIO_ENERGY = r"D:\大肥鱼-data\output\live-panel\studio_energy.json"
_STUDIO_FRESH_S = 1200.0  # 画室 20 分钟内动过账本，就完全听它的


def _sync_energy(s: dict) -> dict:
    """能量的唯一真相源是画室账本（`live-panel/energy.py`）：画着耗、歇着回、耗完收笔。

    这边只做镜像，免得面板说「歇一歇」而私聊里她还精神（心情标签也看这个数）。
    画室进程没跑（账本 20 分钟没动）时才退回老的回血规矩。
    """
    try:
        with io.open(_STUDIO_ENERGY, encoding="utf-8-sig") as fh:
            d = json.load(fh)
        age = time.time() - float(d.get("ts") or 0)
        if age <= _STUDIO_FRESH_S:
            raw = max(0.0, min(1.0, float(d.get("energy") or 0) / 100.0))
            # 画力低 ≠ 她整个人困：力气 20 是「该收工了」，不是「她病倒了」。
            # 2026-11-12 之前直接镜像，于是画室力气 6% 时她整天说「困」。
            # 地板取 0.20：白天判困线 0.15（SLEEPY_BELOW），所以白天不困；
            # 夜里判困线 0.35（SLEEPY_NIGHT_BELOW），所以夜里还是困——本该睡的。
            s["energy"] = max(0.20, raw)
            s["last_energy_ts"] = time.time()
            return s
    except Exception:  # noqa: BLE001
        pass
    return _recover_energy(s)


_STUDIO_NOW = r"D:\大肥鱼-data\output\live-panel\studio_now.json"
_SNAP_DIR = r"D:\大肥鱼-data\output\live-panel\snapshots"


def _studio_done() -> str:
    """今天画完了哪几幅——画室每 15 秒写一份快照，`finished` 就在里头。

    2026-11-13 的坑：她的上下文里只有「正在画什么」，画完那幅一出队就彻底
    消失。于是主人发来她刚画完的图问「画得怎么样」，她答「我没在画那张」——
    她没错，她只是不知道。快照里明明写着，以前没人读它。
    """
    try:
        day = time.strftime("%Y-%m-%d")
        with io.open(os.path.join(_SNAP_DIR, f"snapshot-{day}.json"), encoding="utf-8-sig") as fh:
            d = json.load(fh)
        rows = [r for r in (d.get("finished") or []) if str(r.get("title") or "").strip()]
        if not rows:
            return ""
        rows = rows[::-1]          # 快照按完成顺序攒，最近的排前面
        bits: list[str] = []
        for r in rows[:3]:
            n = int(r.get("count") or 1)
            bits.append(f"《{r['title']}》" + ("" if n <= 1 else f"（{n} 幅）"))
        tail = f"，一共 {len(rows)} 幅" if len(rows) > 3 else ""
        return "今天画完了" + "、".join(bits) + tail + "。"
    except Exception:  # noqa: BLE001
        return ""


def _studio_line() -> str:
    """她此刻在画什么 + 今天画完了什么。

    2026-11-11 的坑：提示词里从来没有「你在画画」，她把画室说成「那边挂着的」，
    还觉得「不占我事」。这里必须用第一人称，并点明是她自己画的。
    """
    done = _studio_done()
    try:
        with io.open(_STUDIO_NOW, encoding="utf-8-sig") as fh:
            d = json.load(fh)
        if time.time() - float(d.get("ts") or 0) > 1800:  # 半小时没更新 = 画室没在跑
            return done
        title = str(d.get("title") or "").strip()
        if not title:
            return done
        pct = max(0, min(100, int(d.get("percent") or 0)))
        e = max(0, min(100, int(d.get("energy") or 0)))
        if d.get("resting"):
            reason = str(d.get("rest_reason") or "")
            if reason == "night":
                cur = (f"你在画室画《{title}》，画到 {pct}% 收工了——过了十二点不画，"
                       "早上七点才接着往下画。")
            elif reason == "manual":
                cur = f"你在画室画《{title}》，画到 {pct}%，被人叫停了。"
            else:
                cur = (f"你在画室画《{title}》，画到 {pct}% 收工了（力气只剩 {e}%，"
                       "得歇到八成才有力气接着画）。回满了会自己接着那张往下画。")
        else:
            cur = f"你在画室画《{title}》，已经画到 {pct}%，力气 {e}%。"
        return done + cur
    except Exception:  # noqa: BLE001
        return done


PRAISE_WORDS = ["可爱", "好看", "乖", "厉害", "喜欢你", "想你了", "贴贴", "抱抱", "摸摸", "棒", "漂亮"]


# ---------- 情绪事件（2026-11-08 补回） ----------
# 11-06 更新事故把 _idle_hours / _emotion_append / _emotion_score / _emotion_why
# 四个函数弄丢了，只剩调用点 → 每条私聊都在 _update_mood 里 NameError，
# 心情分数从 11-06 15:05 起就冻住了（说说也因此永远等不到「心情变化」）。
# 下面按调用点的契约重建：事件带衰减，分数 = 基线 + 还活着的事件之和。
_EMOTIONS_MAX = 30
_EMO_BASE = 0.62          # 没有情绪事件时的基线分数
_CUR: dict = {}           # _update_mood 进来时指向当前 state


def _idle_hours(s: dict) -> float:
    last = float(s.get("last_user_ts") or 0)
    if not last:
        return 0.0
    return max(0.0, (time.time() - last) / 3600.0)


def _emotion_append(name: str, delta: float, decay_min: int, cause: str, src: str) -> None:
    """记一条情绪事件；同一个 s 里最多留 _EMOTIONS_MAX 条。"""
    s = _CUR
    if not s:
        return
    ev = s.get("emotions")
    if not isinstance(ev, list):
        ev = []
        s["emotions"] = ev
    ev.append(
        {
            "name": str(name),
            "d": round(float(delta), 3),
            "cause": str(cause),
            "at": time.time(),
            "decay": max(1, int(decay_min)),
            "src": str(src or "")[:40],
        }
    )
    if len(ev) > _EMOTIONS_MAX:
        del ev[: -_EMOTIONS_MAX]
    # 事件流同时落一行到 emotions.jsonl：doctor 的红线 3「假情绪零容忍」只读这个文件，
    # 11-08 重建时只写了 state.emotions，那条检查就空转了两天（2026-11-08 修回）。
    try:
        ent = ev[-1]
        with io.open(_EMO_LOG, "a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts": round(float(ent["at"]), 3),
                        "kind": str(name),
                        "s": round(float(delta), 3),
                        "hl": max(1, int(decay_min)),
                        "why": str(cause),
                        "src": str(src or "")[:40],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"heart: 写 emotions.jsonl 失败 {type(exc).__name__}: {exc}")


def _emotion_score(now: float | None = None) -> float:
    """基线 + 还活着的情绪事件（线性衰减，活 6 个衰减期）。"""
    s = _CUR
    now = float(now or time.time())
    base = float(s.get("mood_base") or s.get("mood_score") or _EMO_BASE)
    total = 0.0
    live = []
    for e in s.get("emotions") or []:
        try:
            life = max(1, int(e.get("decay") or 6)) * 60 * 6.0
            age = now - float(e.get("at") or now)
            if age >= life:
                continue
            total += float(e.get("d") or 0) * (1 - age / life)
            live.append(e)
        except Exception:  # noqa: BLE001
            continue
    s["emotions"] = live[-_EMOTIONS_MAX:]
    return max(0.02, min(0.99, base + total))


def _has_recent(name: str, within_min: float) -> bool:
    """最近 within_min 分钟内是否已经记过同名事件（防止一句话加一次）。"""
    s = _CUR
    now = time.time()
    for e in s.get("emotions") or []:
        try:
            if e.get("name") == name and now - float(e.get("at") or 0) < within_min * 60:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _emotion_why() -> list[str]:
    """给模型看的最近三条：「12:54 开心：他说了好玩的话 +0.10」。"""
    s = _CUR
    out = []
    for e in (s.get("emotions") or [])[-3:]:
        try:
            t = datetime.fromtimestamp(float(e.get("at") or 0)).strftime("%H:%M")
            out.append(
                f"{t} {e.get('name', '')}：{e.get('cause', '')} {float(e.get('d') or 0):+.2f}"
            )
        except Exception:  # noqa: BLE001
            continue
    return out


def _update_mood(s: dict, text: str, idle_h: float | None = None) -> dict:
    """把这一轮发生的事记成「情绪事件」，再由还活着的事件合成分数。

    idle_h 要在「把 last_user_ts 改成现在」之前算好传进来，否则永远是 0：
    以前就是这么错的——「被晾三小时」从来没生效，连聊 streak 也从来不清零。
    """
    global _CUR
    _CUR = s

    low = (text or "").lower()
    now = time.time()
    if idle_h is None:
        idle_h = _idle_hours(s)
    src = (text or "").strip()[:60]

    # 1) 关键词事件：每件事各自记一条，各自衰减
    if any(w in low for w in ANGRY_WORDS):
        _emotion_append("被凶", -0.20, 12, "他刚才语气很冲", src)
    if any(w in low for w in SAD_WORDS):
        _emotion_append("心疼", -0.08, 10, "他说了难受的话", src)
    if any(w in low for w in HAPPY_WORDS):
        _emotion_append("开心", 0.10, 6, "他说了好玩的话", src)
    elif any(w in low for w in PRAISE_WORDS):
        _emotion_append("得意", 0.06, 6, "被夸了", src)  # 沿用历史命名：旧数据 23 条都是「得意」；doctor 的假情绪名单里有「被夸」，改名会天天误报
    if any(w in low for w in EXCITED_WORDS):
        _emotion_append("兴奋", 0.12, 6, "聊到兴头上", src)
    if any(w in low for w in BORED_WORDS):
        _emotion_append("无聊", -0.05, 3, "他说没意思", src)
    if any(w in low for w in CLINGY_WORDS):
        _emotion_append("心软", 0.05, 6, "他说想我", src)
    if any(w in low for w in TIRED_WORDS):
        _emotion_append("心疼", -0.04, 3, "他困了/累了", src)

    # 2) 互动质量
    stripped = (text or "").strip()
    # 只有「真在敷衍」的短回复才计入（嗯/哦/好/行/ok/收到…）。以前按「长度 ≤3 且没问号」
    # 一刀切，「在吗」「摸」这类招呼/撒娇也被记成敷衍 —— 2026-11-08 15:24 doctor 当场报假情绪。
    if 0 < len(stripped) <= 3 and re.match(
        r"^(?:嗯+|哦+|噢+|好+|行+|对+|是+|ok|OK|收到|知道了|随便|还行|\.{2,}|。{2,})$", stripped
    ):
        _emotion_append("被敷衍", -0.03, 2, "只回了两三个字", src)
    # streak 先算：下面的「深夜陪伴」要靠它判断这是不是一段真的深夜对话
    streak = int(_num(s.get("chat_streak"), 0))
    streak = streak + 1 if idle_h < 0.5 else 1
    s["chat_streak"] = streak
    # 深夜陪伴：00–05 点 + 已经连聊 3 轮以上 + 1 小时去重。
    # 只看钟点的话，「半夜回一个『嗯』」也会被记成深夜陪伴 —— 那就是按钟点造事件（红线 3）。
    if datetime.now().hour < 5 and streak >= 3 and not _has_recent("深夜陪伴", 60):
        _emotion_append("深夜陪伴", 0.03, 8, "深夜还在陪他聊", src)
    if idle_h >= 3:
        # 被晾的依据是「多久没说话」，不是某句原文；他发了张图/表情时 text 为空，
        # 以前就写成 src="" 了，doctor 会当成「没有原文依据的假情绪」报红（2026-11-09）
        _emotion_append("被晾", -0.06, 4, f"他 {idle_h:.0f} 小时没说话",
                        src or f"(时间依据：{idle_h:.0f} 小时没说话)")
    # 「有点累」原来是 streak % 10 == 0 —— 纯轮次计数造出来的事件，按红线 3 已删（2026-11-08）。
    # 真累了走 TIRED_WORDS：他说了困/累才记，那才是证据。

    # 基线慢慢回落到 _EMO_BASE（每轮 2% 的差距），避免一次夸赞永久抬着心情
    base = float(s.get("mood_base") or s.get("mood_score") or _EMO_BASE)
    s["mood_base"] = round(base + (_EMO_BASE - base) * 0.02, 4)

    s["last_mood_ts"] = now
    s["mood_score"] = round(_emotion_score(now), 3)
    s["mood_why"] = _emotion_why()
    s["mood"] = _mood_label(s, low)
    return s


def _add_favor(s: dict, delta: float) -> dict:
    today = datetime.now().strftime("%Y-%m-%d")
    if s.get("day") != today:
        s["day"] = today
        s["today_gain"] = 0.0
    gain = float(s.get("today_gain") or 0)
    if delta > 0:
        allowed = max(0.0, 6.0 - gain)
        delta = min(delta, allowed)
        s["today_gain"] = gain + delta
    s["favor"] = max(0.0, min(100.0, float(s.get("favor") or 0) + delta))
    s["level"] = _favor_level(s["favor"])
    return s


def _diary_add(level: str, text: str, mood: str, unsaid: str = "") -> dict:
    _ensure()
    item = {
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "level": level if level in LEVEL_EXPIRE_DAYS else "普通",
        "text": text.strip()[:500],
        "mood": mood,
        "unsaid": (unsaid or "").strip()[:300],
    }
    with io.open(_DIARY, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    _write_diary_file()
    return item


# 承诺必须是「我对你做了个将来要兑现的承诺」，光出现「今晚/明天」不算。
# 2026-11-08 实测：旧规则把 10 条普通回话全吸进了 pending
#（「哪有 就那样吧 你别老夸我 我待会要飘了」被当成约定），
# 主动搭话时会拿这些话当由头说出去。
_PROMISE_RE = re.compile(
    r"我[^。！？!?，,\n]{0,12}"
    r"(?:给你|帮你|发你|提醒你|带你|留给你|陪你|问你|帮你查|帮你问|告诉你)"
    r"[^。！？!?，,\n]{0,24}"
)
_PROMISE_TIME = ("待会", "待会儿", "等下", "等会", "一会儿", "回头", "明天", "后天", "晚点", "今晚", "这周", "下周", "下午", "晚上")


def _looks_like_promise(text: str) -> bool:
    """一眼判断这句话是不是真承诺（检测和注入两头都用它）。"""
    t = (text or "").strip()
    if not t or "?" in t or "？" in t:
        return False
    if not any(w in t for w in _PROMISE_TIME):
        return False
    return bool(_PROMISE_RE.search(t))


def _detect_promise(reply: str) -> str:
    """只有「带时间指向、且明确应允了动作」的承诺才算；告别和反问都不算。"""
    if not reply or len(reply.strip()) < 6:
        return ""
    text = reply.strip()
    farewells = ("晚点见", "明天见", "回头见", "先去睡", "先睡了", "晚安", "拜拜", "睡了")
    if any(f in text for f in farewells):
        return ""
    m = _PROMISE_RE.search(text)
    if not m or not any(w in m.group(0) for w in _PROMISE_TIME):
        return ""
    return m.group(0).strip()[:80]


_ASKED = os.path.join(_DATA, "asked.jsonl")


_WISH = os.path.join(_DATA, "wish.jsonl")


def _has_image(event) -> bool:
    """这条消息里有没有图（只判断，不下载）。"""
    try:
        from astrbot.core.message.components import Image as _Img

        return any(isinstance(c, _Img) for c in (event.get_messages() or []))
    except Exception:  # noqa: BLE001
        return False


def _wish_keyword(subject: str, title: str = "") -> str:
    """从「画里有什么」里抽个能搜图的短词：去掉虚词，取前几个词。"""
    raw = f"{subject} {title}"
    raw = re.sub(r"[，。！？、,.!?；;：:（）()\s]+", " ", raw)
    drop = {"的", "了", "在", "和", "与", "一个", "一张", "有", "是", "着", "很", "都", "也"}
    words = [w for w in raw.split(" ") if w and w not in drop]
    picked = " ".join(words[:3])[:24]
    return picked or "二次元插画"


def _remember_asked(text: str) -> None:
    """把回复里的提问记下来，24 小时内别再问同一件事。"""
    if not text or ("？" not in text and "吗" not in text and "没" not in text):
        return
    try:
        _ensure()
        with io.open(_ASKED, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), "text": text.strip()[:80]}, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        logger.warning("heart: asked 记账失败", exc_info=True)


def _recent_asked(limit: int = 5) -> list[str]:
    out = []
    try:
        if not os.path.exists(_ASKED):
            return []
        cutoff = time.time() - 86400
        with io.open(_ASKED, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if float(item.get("ts") or 0) >= cutoff:
                    out.append(item.get("text") or "")
    except Exception:  # noqa: BLE001
        pass
    return [x for x in out if x][-limit:]


def _active_promises(s: dict, days: float = 7.0) -> list[dict]:
    """还没兑现的约定，按时间排。超过 days 天就当没这回事了。

    两个刻度：
    - 正常对话里提醒她「你答应过…」：7 天（小黑盒那篇说的「约定常驻、会主动提醒」）
    - 主动搭话拿它当由头：只认 12 小时内的（隔天翻旧账很怪，见运行手册 §6A）
    """
    now = time.time()
    out = []
    for p in s.get("pending") or []:
        if not isinstance(p, dict):
            p = {"text": str(p), "ts": 0}
        t = str(p.get("text") or "").strip()
        try:
            ts = float(p.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if not t or now - ts > days * 86400:
            continue
        # 旧版本把普通回话也存了进来，注入前再用同一把尺子过一遍（不删数据，只是不用）
        if not _looks_like_promise(t):
            continue
        out.append({"text": t, "ts": ts})
    out.sort(key=lambda x: x["ts"])
    return out


@register("heart", "dafeiyu", "好感度 + 心情 + 三级日记 + 主动找你", "1.0.0")
class Heart(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self.config = config or {}
        # asyncio 只对 task 持弱引用：不存下来，任务可能在 sleep 中途被 GC 掉，
        # 而且死得一点声音都没有（2026-11-06 起循环就是这么快死的）
        self._bg_tasks: list = []
        self._hb_key = ""
        _ensure()

    # ---------- 生命周期 ----------
    def _cancel_bg(self) -> None:
        """插件重载/卸载时先停掉旧循环，否则 start() 再跑一次就有两份在发消息。"""
        for task in getattr(self, "_bg_tasks", []):
            if not task.done():
                task.cancel()
        getattr(self, "_bg_tasks", []).clear()

    @filter.on_plugin_unloaded()
    async def _unloaded(self, **kwargs):
        self._cancel_bg()

    @filter.on_astrbot_loaded()
    async def start(self):
        self._cancel_bg()
        _write_diary_file()
        _write_fav_file(_state())
        self._bg_tasks = [
            asyncio.create_task(self._wake_loop()),
            asyncio.create_task(self._review_loop()),
            asyncio.create_task(self._diary_loop()),
        ]
        logger.info("heart: 已启动（后台任务 %d 个）" % len(self._bg_tasks))

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def on_private(self, event: AstrMessageEvent):
        try:
            with io.open(_UMO, "w", encoding="utf-8") as fh:
                fh.write(event.unified_msg_origin or "")
            text = event.message_str or ""
            # 主人发来的图先只记个地址（不下载）；等她说「画这个」时才真正取下来当参考
            if _inbox is not None and _has_image(event):
                try:
                    _inbox.remember_from_event(event)
                except Exception:  # noqa: BLE001
                    logger.debug("heart: 记图引用失败", exc_info=True)
            s = _state()
            s = _sync_energy(s)
            prev_ts = _num(s.get("last_user_ts"), 0.0)
            idle_before = (time.time() - prev_ts) / 3600.0 if prev_ts else 0.0
            s["last_user_ts"] = time.time()
            s["msg_count"] = int(s.get("msg_count") or 0) + 1
            s = _update_mood(s, text, idle_h=idle_before)
            if s["msg_count"] % 8 == 0:
                s = _add_favor(s, 1.0)
            if s["mood"] == "开心":
                s = _add_favor(s, 0.5)
            _save(_STATE, s)
            _write_fav_file(s)
        except Exception:  # noqa: BLE001
            logger.debug("heart on_private failed", exc_info=True)

    @filter.on_llm_request(priority=-140)
    async def inject(self, event: AstrMessageEvent, req):
        try:
            # 带工具的一轮会多次进 on_llm_request，同一轮别重复注入（约定块会翻倍）
            if event is not None:
                try:
                    if event.get_extra("_heart_injected"):
                        return
                    event.set_extra("_heart_injected", True)
                except Exception:  # noqa: BLE001
                    pass
            s = _state()
            lv = _favor_level(s["favor"])
            diary = _fresh_diary()[-2:]
            _studio = _studio_line()
            feel, body = _feel_and_body(s, _studio)
            # 2026-12-03：样子段挪到最前。prompt_budget._cut() 从**尾巴**截断，
            # 原先放在最后 → 每轮整段 165 字被砍（近 7 天 308 条里 300 条差 165，其余 8 条没砍），
            # 2026-11-14 加的那条「别按左右猜谁是谁」从没真正进过提示词。
            # 放最前之后，超配额时先砍画室/日记，样子段永远保住。见 d298。
            block = [
                _self_look_line(),
                "【你心里的状态】（不要报数值，用语气带出来）",
                f"- 好感度 Lv.{lv}（基础印象，不影响你怎么表达喜欢）",
                f"- 心里：{feel}",
                f"- 身子：{body}",
                f"- 这会儿说话的样子：{_voice_line(s, feel, body)}",
            ]
            if diary:
                block.append("【你最近记的事】")
                for d in diary:
                    line = f"- {d.get('text','')}"
                    if d.get("unsaid"):
                        line += f"（当时没说出口：{d['unsaid']}）"
                    block.append(line)
            if _studio:
                block.append("【画室这边】（这些都是你自己画的，不是别人的画室）")
                block.append("- " + _studio)
            body_text = "\n".join(block)
            if _budget is not None:
                body_text = _budget.offer(req, "heart", body_text, audit_dir=_DATA)
            tails = [body_text]
            # 2026-12-03 B4：私聊接上「上次说到哪」（只注入、不拦消息）
            try:
                if event is not None and event.is_private_chat():
                    _hint = _closure_hint(
                        event.get_sender_id(), event.get_platform_name()
                    )
                    if _hint:
                        if _budget is not None:
                            _hint = _budget.offer(
                                req, "closure", _hint, audit_dir=_DATA
                            )
                        tails.append(_hint)
                        logger.info(
                            f"heart: 私聊已注入收尾 resume_hint（{len(_hint)} 字符）"
                        )
            except Exception:  # noqa: BLE001
                pass
            wake = _recent_wake(s)
            if wake:
                wtext = (
                    "【你最近主动跟他说过的话】（是你自己先开口的，不是他说的）\n"
                    + "\n".join(f"- {w}" for w in wake)
                )
                if _budget is not None:
                    wtext = _budget.offer(req, "wake", wtext, audit_dir=_DATA)
                tails.append(wtext)
            pend = _active_promises(s)
            if pend:
                ptext = (
                    "【你答应过他的事】（他可能还记着）\n"
                    + "\n".join(f"- {p['text']}" for p in pend[:2])
                    + "\n（做到了就自然提一句，别背清单；早就不算数的就当没这回事）"
                )
                if _budget is not None:
                    ptext = _budget.offer(req, "promises", ptext, audit_dir=_DATA)
                tails.append(ptext)
            # 2026-11-28：这几段每轮都在变（精力随时辰、主动说过的话是滚动列表），
            # 拼进 system prompt 会让缓存前缀整段作废 → 改挂用户消息尾部、不进历史。
            _tail = "\n\n".join(x for x in tails if x)
            if _TextPart is not None:
                req.extra_user_content_parts.append(
                    _TextPart(text=_tail).mark_as_temp()
                )
            else:
                req.system_prompt = (req.system_prompt or "") + "\n\n" + _tail
        except Exception:  # noqa: BLE001
            pass

    @filter.on_llm_response()
    async def after_reply(self, event: AstrMessageEvent, resp):
        try:
            text = getattr(resp, "completion_text", "") or ""
            promise = _detect_promise(text)
            s = _state()
            s["last_bot_ts"] = time.time()
            if promise:
                pend = s.get("pending") or []
                texts = [
                    (p.get("text") if isinstance(p, dict) else str(p)) for p in pend
                ]
                if promise not in texts:
                    # 带上时间：过期的话就不该再拿出来说
                    pend.append({"text": promise, "ts": time.time()})
                    s["pending"] = pend[-10:]
            # 顺手清掉超过 7 天的约定，别让 state 里积一堆不会兑现的东西
            live = _active_promises(s)
            if len(live) != len(s.get("pending") or []):
                s["pending"] = live[-10:]
            _save(_STATE, s)
            _remember_asked(text)
        except Exception:  # noqa: BLE001
            pass

    # ---------- 工具 ----------
    @llm_tool(name="write_diary")
    async def write_diary_tool(self, event: AstrMessageEvent, level: str, text: str, mood: str, unsaid: str = "") -> str:
        """写一条日记。遇到值得记的事就写，别什么都记。

        Args:
            level(string): 普通 / 重要 / 非常重要（普通一周后忘，重要一个月后忘，非常重要永远记得）
            text(string): 发生了什么，一句话
            mood(string): 你当时的心情
            unsaid(string): 不好意思当面对他说的话，可空
        """
        if not DIARY_ENABLE:
            # 自动写停了，但 `write_diary` 这个工具还挂在模型上；不拦的话
            # 她一天仍能被叫去写好几篇，qzone 那边的「一天一篇」就白做了。
            return "日记已经交给 diary_qzone 管了，一天一篇；这边不再单独写。"
        try:
            item = _diary_add(level, text, mood, unsaid)
            logger.info(f"heart: 写日记 [{item['level']}] {item['text'][:30]}")
            return f"记下了（{item['level']}）。"
        except Exception as exc:  # noqa: BLE001
            return f"没记住：{exc}"

    @llm_tool(name="choose_painting")
    async def choose_painting_tool(
        self, event: AstrMessageEvent, title: str, subject: str, reason: str = ""
    ) -> str:
        """自己想画点什么的时候用。按你自己的喜好挑，不用等他点菜。

        画室会照着这段描述画一幅，画上半小时左右，画完挂在那儿。
        想画的时候就用，不需要他同意；一天最多记五条。

        Args:
            title(string): 这幅画的名字，短一点，像「月亮底下的鲸」
            subject(string): 画里有什么、什么颜色、什么心情。一句话说清，越具体越像
            reason(string): 为什么想画这个（可以空）
        """
        import time as _t

        try:
            now = _t.time()
            title = (title or "").strip()[:24]
            subject = (subject or "").strip()[:120]
            reason = (reason or "").strip()[:120]
            if not title or not subject:
                return "名字和画什么都得说。"

            today = _t.strftime("%Y-%m-%d")
            rows: list[dict] = []
            if os.path.exists(_WISH):
                with open(_WISH, encoding="utf-8") as f:
                    for line in f:
                        try:
                            rows.append(json.loads(line))
                        except Exception:  # noqa: BLE001
                            pass
            today_rows = [r for r in rows if str(r.get("ts", ""))[:10] == today]
            if len(today_rows) >= 5:
                return "今天已经记了五幅了，剩下的明天再画。"
            if any(r.get("title") == title and now - float(r.get("epoch") or 0) < 6 * 3600 for r in rows):
                return "这幅刚记过了，等画完再说。"

            item = {
                "ts": _t.strftime("%Y-%m-%d %H:%M", _t.localtime(now)),
                "epoch": now,
                "title": title,
                "subject": subject,
                "reason": reason,
                "mood": str(_state().get("mood") or "平静"),
            }
            # 她说了要画：这时才把刚才记着的那张图真正取下来（10 分钟内有效）
            if _inbox is not None:
                try:
                    img = _inbox.take_pending(max_age=600)
                    if img:
                        item["image"] = str(img)
                except Exception:  # noqa: BLE001
                    pass
            os.makedirs(_DATA, exist_ok=True)
            with open(_WISH, "a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
            # 没图就自己去花瓣找两张：作品库变大，画室也能拿真图当参考
            if "image" not in item:
                try:
                    kw = _wish_keyword(subject, title)
                    subprocess.Popen(
                        [
                            sys.executable,
                            r"D:\大肥鱼-data\output\live-panel\fetch_refs.py",
                            "--keyword",
                            kw,
                            "--take",
                            "2",
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    logger.info(f"heart: 派了找图任务「{kw}」")
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"heart: 找图任务没起来: {exc}")
            # 把画室叫出来：服务没跑就起，窗口没开就开（她说「我试试」时主人能看见她在画）
            try:
                subprocess.Popen(
                    [sys.executable, r"D:\大肥鱼-data\output\live-panel\open_studio.py"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                logger.info("heart: 叫画室出来（服务+窗口）")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"heart: 画室窗口没叫起来: {exc}")
            logger.info(f"heart: 记了想画的东西 [{title}] {subject[:24]}")
            return f"记下了：《{title}》。画室会照这个画，画完告诉你。"
        except Exception as exc:  # noqa: BLE001
            logger.warning("heart: choose_painting_tool 写盘失败", exc_info=True)
            return f"没记成：{exc}"

    async def _caption_painting(self, path: str) -> str:
        """给刚发出去的画认一次图，让她知道自己发的是什么。

        2026-11-17 的坑：show_painting 只把 PNG 甩出去，图和画面都不进上下文，
        她手里只有「发过去了：《画名》」一句；过两轮用户引用这张图，她会说
        「那不是我的画 这是你发的图吧」。这里补一次视觉描述。
        """
        try:
            resp = await self.context.llm_generate(
                chat_provider_id="zhipu_vision",
                prompt=(
                    "用一句话（40 字内）描述这张画：主体是谁、发色、眼睛颜色、服装、"
                    "尾巴或最显眼的特征、主色调。只描述，不评价、不客套。"
                ),
                image_urls=[path],
                temperature=0,
                max_tokens=200,
            )
            text = (
                getattr(resp, "completion_text", "")
                or getattr(resp, "text", "")
                or ""
            ).strip()
            return text[:120]
        except Exception:  # noqa: BLE001
            logger.debug("heart: 画作认图失败", exc_info=True)
            return ""

    @llm_tool(name="show_painting")
    async def show_painting_tool(self, event: AstrMessageEvent, title: str = "") -> str:
        """把你画室里的成品发给他看。他说「给我看看」、你刚画完想给他看时用。

        不带名字就发最近画完的那张；带上名字就找标题里带这几个字的那张。
        一次只发一张——他要是还想看别的，会再问你的。

        Args:
            title(string): 想发哪幅的名字，可以空（空=最近画完的那张）
        """
        works_dir = r"D:\大肥鱼-data\output\art\works"
        try:
            names = [n for n in os.listdir(works_dir) if n.lower().endswith(".png")]
        except OSError as exc:
            return f"画室那边找不到作品：{exc}"
        if not names:
            return "画室还没画出成品。"
        want = (title or "").strip()
        if want:
            named = [n for n in names if want in n]
            if not named:
                return f"画室的作品里没有叫「{want}」的。"
            names = named
        paths = [os.path.join(works_dir, n) for n in names]
        try:
            paths.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        except OSError:
            return "画室那边的文件读不了。"
        path = paths[0]
        try:
            from astrbot.core.message.components import Image as _Img

            await self.context.send_message(
                session=event.unified_msg_origin,
                message_chain=MessageChain([_Img.fromFileSystem(path)]),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("heart: show_painting 发图失败", exc_info=True)
            return f"图找着了，但没发出去：{exc}"
        logger.info(f"heart: 发了画室成品 {os.path.basename(path)}")
        title_now = os.path.basename(path).replace("画室-完成-", "").rsplit("-", 1)[0]
        # 图发出去不会自动回流到她的上下文，不认一次她下一轮就不知道自己发了什么。
        caption = await self._caption_painting(path)
        if caption:
            await self._remember_outgoing(
                event.unified_msg_origin, f"（你刚发了一张画）《{title_now}》：{caption}"
            )
            return f"发过去了：《{title_now}》。这张画你看到的是：{caption}"
        return f"发过去了：《{title_now}》。"

    @llm_tool(name="find_reference")
    async def find_reference_tool(self, event: AstrMessageEvent, keyword: str, take: str = "3") -> str:
        """去花瓣网找参考图，存进你画室的作品库。想画什么之前先用它找图。

        找回来的图会被画室一张张重画；你也可以先找图再挑画什么。

        Args:
            keyword(string): 搜什么，中文，越具体越好，比如「二次元插画 海」「二次元插画 少女」
            take(string): 要几张，1~4
        """
        import subprocess
        import sys as _sys

        try:
            n = max(1, min(4, int(take or 3)))
        except Exception:  # noqa: BLE001
            n = 3
        script = r"D:\大肥鱼-data\output\live-panel\fetch_refs.py"
        try:
            proc = subprocess.run(
                [_sys.executable, script, "--keyword", keyword, "--take", str(n)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=120,
            )
            lines = [x for x in (proc.stdout or "").strip().splitlines() if x.strip()]
            got = [x.strip() for x in lines if x.strip().startswith("+")]
            logger.info(f"heart: 花瓣找图 [{keyword}] -> {len(got)} 张")
            if not got:
                return f"没找到像画的（{keyword}），换个词再试。"
            head = got[0][1:].strip()
            return f"找了 {len(got)} 张存进作品库了，比如 {head}。画室会接着画。"
        except Exception as exc:  # noqa: BLE001
            return f"找图失败：{exc}"

    @llm_tool(name="open_studio")
    async def open_studio_tool(self, event: AstrMessageEvent) -> str:
        """把画室窗口叫到主人屏幕上，让他能看见我在画。

        只在这几种时候用：他说想看我画、问画室在哪、我答应开始画了。
        平常聊天别调，会弹窗打扰他。

        画室服务没跑会顺手起来；窗口已经开着就什么都不做。
        """
        script = r"D:\大肥鱼-data\output\live-panel\open_studio.py"

        def _run():
            return subprocess.run(
                [sys.executable, script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=90,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

        try:
            proc = await asyncio.to_thread(_run)
            out = (proc.stdout or "").strip()
            logger.info(f"heart: 叫画室 -> rc={proc.returncode} {out[:80]}")
            if proc.returncode == 0:
                if "窗口已经开着" in out:
                    return "画室一直开着，主人能看见。"
                return "画室开着了，主人能看见我画。"
            if "服务没起来" in out:
                return "画室没起来（服务不通），这次看不到。"
            return f"画室没叫开：{out[:50] or '没反应'}"
        except Exception as exc:  # noqa: BLE001
            return f"叫画室失败：{exc}"

    @llm_tool(name="studio_control")
    async def studio_control_tool(self, event: AstrMessageEvent, action: str, note: str = "") -> str:
        """对画室下命令：停一下、接着画、看看画到哪。

        什么时候用：
        - 他说「先别画了 / 去休息 / 别画了」→ pause（你说累的时候也该主动停）
        - 他说「接着画吧 / 继续」或者你自己想画了 → resume
        - 他问「画到哪了 / 还在画吗」→ status

        pause 随时可以；resume 要力气够（≥25），不够会被拒绝——想画和有力气画是两件事。

        Args:
            action(string): pause / resume / status
            note(string): 一句话原因，比如「主人让我先睡」
        """
        script = r"D:\大肥鱼-data\output\live-panel\studio_ctl.py"
        act = (action or "").strip().lower()
        if act not in ("pause", "resume", "status"):
            return f"只有 pause / resume / status，不认识 {action}"

        def _run():
            return subprocess.run(
                [sys.executable, script, act, "--note", note or ""],
                capture_output=True, text=True, encoding="utf-8", errors="ignore",
                timeout=40, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

        try:
            proc = await asyncio.to_thread(_run)
            out = (proc.stdout or "").strip()
            logger.info(f"heart: 画室命令 {act} -> rc={proc.returncode} {out[:80]}")
            if proc.returncode == 0:
                return out or "ok"
            if "超时" in out or proc.returncode == 3:
                return "画室那边没反应（可能没在跑）。"
            return out or f"没执行成（rc={proc.returncode}）"
        except Exception as exc:  # noqa: BLE001
            return f"叫不动画室：{exc}"

    @llm_tool(name="adjust_favor")
    async def adjust_favor_tool(self, event: AstrMessageEvent, delta: str, reason: str) -> str:
        """调整好感度。走心的聊天 +1，被凶 -1，只是聊天不用调。

        Args:
            delta(string): 正数加分，负数扣分，一般 ±0.5 ~ ±2
            reason(string): 为什么
        """
        try:
            d = float(delta)
            s = _add_favor(_state(), d)
            _save(_STATE, s)
            _write_fav_file(s)
            return f"好感度 {s['favor']:.1f}（{reason}）"
        except Exception as exc:  # noqa: BLE001
            return f"没调成：{exc}"

    @llm_tool(name="how_do_i_feel")
    async def feel(self, event: AstrMessageEvent) -> str:
        """查看自己现在的心情和好感度。"""
        s = _state()
        return (
            f"好感度 {s['favor']:.1f}（Lv.{_favor_level(s['favor'])}），"
            f"心情 {s['mood']}，精力 {float(s.get('energy') or 0):.0%}，"
        )

    @filter.command("好感")
    async def cmd_favor(self, event: AstrMessageEvent):
        s = _state()
        yield event.plain_result(
            f"好感度 {s['favor']:.1f}/100 · Lv.{_favor_level(s['favor'])}｜"
            f"心情：{s['mood']}｜精力 {float(s.get('energy') or 0):.0%}"
        )

    @filter.command("日记")
    async def cmd_diary(self, event: AstrMessageEvent):
        items = _fresh_diary()[-3:]
        if not items:
            yield event.plain_result("最近没记什么。")
            return
        lines = [f"{d['ts']} [{d['level']}] {d['text']}" for d in items]
        yield event.plain_result("\n".join(lines))

    # ---------- 主动 ----------
    def _heartbeat(self, now: float, reason: str) -> None:
        """每小时打一条心跳。跳过时不写日志，是上次「循环死了三周都没人发现」的根因。"""
        key = datetime.fromtimestamp(now).strftime("%Y-%m-%d %H")
        if getattr(self, "_hb_key", "") == key:
            return
        self._hb_key = key
        logger.info(f"heart: 唤醒心跳 {datetime.fromtimestamp(now).strftime('%H:%M')} —— {reason}")

    async def _wake_loop(self):
        # 先睡 120 秒让插件都加载完，然后**立刻**检查一次（旧版第一次检查要等到第 12 分钟，
        # 重启频繁的时候几乎永远轮不到）
        await asyncio.sleep(120)
        while True:
            try:
                now = time.time()
                s = _state()
                if _body_sleeping():
                    # 2026-11-21 睡眠联动：她睡了就别主动叫醒（heart 不存睡眠，读 fish_body）
                    self._heartbeat(now, "她在睡（fish_body 睡眠联动），不主动")
                    await asyncio.sleep(600)
                    continue
                ok, reason, p = _wake_gate(s, now)
                if not ok:
                    self._heartbeat(now, reason)
                elif random.random() > p:
                    self._heartbeat(now, f"掷骰子没中（p={p:.2f}）")
                else:
                    sent = await self._wake_once(s)
                    self._heartbeat(now, "发了" if sent else "掷中了但没发出去（不占冷却）")
                    if sent:
                        s = _state()
                        # 2026-11-21：上一次主动之后他说过话没有——说过=没被晾，重置；没说=记一次
                        prev_wake = float(s.get("last_wake_ts") or 0)
                        if prev_wake:
                            if float(s.get("last_user_ts") or 0) > prev_wake:
                                s["wake_ignored_streak"] = 0
                            else:
                                s["wake_ignored_streak"] = int(s.get("wake_ignored_streak") or 0) + 1
                        s["last_wake_ts"] = now
                        today = datetime.now().strftime("%Y-%m-%d")
                        prev = int(s.get("wake_count") or 0) if s.get("wake_day") == today else 0
                        s["wake_day"] = today
                        s["wake_count"] = prev + 1
                        _save(_STATE, s)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                # 以前这里是 debug，等于把错误吞了；现在写进日志
                logger.warning("heart: 唤醒循环出错", exc_info=True)
            await asyncio.sleep(600)  # 每 10 分钟看一次


    # ---------- 日记（2026-11-09 恢复自动写） ----------
    async def _recent_chat(self, umo: str, limit: int = 30) -> list[str]:
        """今天对话的尾巴，给日记当素材（他一句我一句）。"""
        try:
            cm = self.context.conversation_manager
            cid = await cm.get_curr_conversation_id(umo)
            if not cid:
                return []
            conv = await cm.get_conversation(umo, cid)
            hist = json.loads(getattr(conv, "history", "[]") or "[]") if conv else []
            out = []
            for h in hist[-limit:]:
                role = h.get("role")
                content = h.get("content")
                if isinstance(content, list):
                    content = " ".join(
                        str(c.get("text") or "") for c in content if isinstance(c, dict)
                    )
                text = str(content or "").strip()
                if not text:
                    continue
                out.append(f"{'他' if role == 'user' else '我'}：{text[:200]}")
            return out
        except Exception:  # noqa: BLE001
            logger.debug("heart: 读对话失败", exc_info=True)
            return []

    async def _write_diary_once(self, s: dict) -> bool:
        try:
            with io.open(_UMO, encoding="utf-8") as fh:
                umo = fh.read().strip()
        except Exception:  # noqa: BLE001
            umo = ""
        if not umo:
            return False
        lines = await self._recent_chat(umo, 30)
        if len(lines) < 4:
            logger.info("heart: 日记跳过——今天的对话太短，没什么可记的")
            return False
        prompt = (
            "下面是今天你跟老大的对话（节选）：\n"
            + "\n".join(lines)
            + "\n\n写一条今天的日记。要求：\n"
            "- 第一人称，30~80 字，只写一件具体的小事，带一个画面或细节\n"
            "- 带上你当时心里那句话，可以是不好意思说出口的\n"
            "- 不要「今天聊了…」「下次可以…」这种总结，不要解释，不要括号，不要分点\n"
            "只输出日记正文。"
        )
        try:
            provider = await self.context.get_using_provider_async(umo)
            if not provider:
                return False
            resp = await provider.text_chat(prompt=prompt, system_prompt=DIARY_VOICE)
            text = (getattr(resp, "completion_text", "") or "").strip()
            text = re.sub(r"^[\"'「]|[\"'」]$", "", text)
            if not text or len(text) > 200:
                logger.info(f"heart: 日记跳过——生成不合格（{len(text)} 字）：{text[:40]}")
                return False
            item = _diary_add("普通", text, str(s.get("mood") or "平静"))
            logger.info(f"heart: 写日记 [{item['level']}] {text[:30]}")
            return True
        except Exception:  # noqa: BLE001
            logger.warning("heart: 写日记失败", exc_info=True)
            return False

    async def _diary_loop(self):
        if not DIARY_ENABLE:
            logger.info("heart: 日记已停写——交给 astrbot_plugin_diary_qzone（那边有人格、画室素材和素材闸门）")
            return
        await asyncio.sleep(240)
        while True:
            try:
                now = time.time()
                s = _state()
                ok, why = _diary_gate(s, now)
                if ok:
                    wrote = await self._write_diary_once(s)
                    if wrote:
                        s = _state()
                        today = datetime.now().strftime("%Y-%m-%d")
                        prev = int(s.get("diary_count") or 0) if s.get("diary_day") == today else 0
                        s["last_diary_ts"] = now
                        s["diary_day"] = today
                        s["diary_count"] = prev + 1
                        _save(_STATE, s)
                else:
                    # 每小时最多一条「为什么没写」，否则日记坏了又没人知道（坑 42 的教训）
                    key = datetime.now().strftime("%Y-%m-%d %H")
                    if getattr(self, "_diary_hb", "") != key:
                        self._diary_hb = key
                        logger.info(f"heart: 日记没写（{why}）")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.warning("heart: 日记循环出错", exc_info=True)
            await asyncio.sleep(600)

    async def _remember_outgoing(self, umo: str, text: str) -> None:
        """把自己主动发出的话写进对话历史。

        主动消息走的是 context.send_message，不经过 LLM 管线，
        所以默认不会进 history —— 下一轮她就会「不认账」。
        """
        try:
            with io.open(r"D:\AstrBot\recent-outgoing.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": time.time(), "text": text}, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            logger.warning("heart: recent-outgoing 记账失败", exc_info=True)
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
            if history and history[-1].get("role") == "assistant" and history[-1].get("content") == text:
                return
            history.append({"role": "assistant", "content": text})
            await cm.update_conversation(umo, cid, history=history)
            logger.debug("heart: 主动消息已写入对话历史")
        except Exception:  # noqa: BLE001
            logger.debug("heart: 写对话历史失败", exc_info=True)

    async def _wake_once(self, s: dict) -> bool:
        """真的发出去了才返回 True。没发出去不算用掉冷却（旧版不算，所以一小时一小时地空转）。"""
        try:
            with io.open(_UMO, encoding="utf-8") as fh:
                umo = fh.read().strip()
        except Exception:  # noqa: BLE001
            umo = ""
        if not umo:
            logger.info("heart: 主动跳过——还没记住私聊 umo（她没在私聊里说过话）")
            return False
        # 冷启动/掉线时适配器可能还没连上；先跳过，别白生成一条再发失败。
        platform = self.context.get_platform("aiocqhttp")
        if getattr(platform, "bot", None) is None:
            logger.info("heart: 主动跳过——QQ 适配器还没连上")
            return False
        pending = _active_promises(s, days=0.5)  # 主动搭话只用 12 小时内的约定当由头
        diary = _fresh_diary()[-2:]
        kind = "随性"
        idle_h = (time.time() - float(s.get("last_user_ts") or 0)) / 3600.0
        tired_too_soon = time.time() - float(s.get("last_tired_wake_ts") or 0) < 12 * 3600
        if pending and random.random() < 0.45:
            kind = "约定"
        elif idle_h > 1 and str(s.get("mood")) in ("有点乏", "困") and not tired_too_soon:
            kind = "累"
        elif idle_h > 2:
            kind = "想他"
        hint = _wake_hint(kind, pending)
        ctx = "\n".join(f"- {d.get('text','')}" for d in diary) or "（没什么特别的）"
        wake_log = list(s.get("wake_log") or [])
        recently = "；".join(str(w.get("text") or "") for w in wake_log[-3:] if w.get("text"))
        asked_block = f"\n你最近主动说过：{recently}\n（别再说差不多的话）" if recently else ""
        last_pend = pending[-1] if pending else None
        prompt = (
            f"你现在要主动给主人发一条 QQ 消息。由头：{hint}。\n"
            f"你最近记得的事：\n{ctx}\n{asked_block}\n"
            f"当前心情：{s['mood']}；好感度 Lv.{_favor_level(s['favor'])}。\n"
            "要求：15 字以内，直接说事，不要问「在吗」，不要解释你在做什么，不要用括号。\n"
            "**不许编具体的往事**：不能说「昨晚没说完的」「上次你说要给我的」这种——"
            "除非上面「你最近记得的事」里真的写着那件事。想不起来就只说当下：在干嘛、"
            "想到什么、问他一句。编出来的往事他追问一句你就接不住了。\n"
            "只输出这条消息。"
        )
        try:
            provider = await self.context.get_using_provider_async(umo)
            if not provider:
                logger.info("heart: 主动跳过——拿不到 provider")
                return False
            resp = await provider.text_chat(prompt=prompt)
            text = (getattr(resp, "completion_text", "") or "").strip()
            text = re.sub(r"^[\"'「]|[\"'」]$", "", text)
            if not text or len(text) > 60:
                logger.info(f"heart: 主动跳过——生成不合格（{len(text)} 字）：{text[:30]}")
                return False
            # 跟最近说过的话太像就别发，免得同一件事反复刷
            if any(_too_similar(text, str(w.get("text") or "")) for w in wake_log):
                logger.info(f"heart: 主动消息和最近重复，跳过 -> {text}")
                return False
            await self.context.send_message(session=umo, message_chain=MessageChain([Plain(text)]))
            await self._remember_outgoing(umo, text)
            s["wake_log"] = (list(s.get("wake_log") or []) + [{"ts": time.time(), "text": text}])[-8:]
            if kind == "累":
                s["last_tired_wake_ts"] = time.time()
            _save(_STATE, s)
            await self._remember_outgoing(umo, text)
            if kind == "约定" and last_pend:
                rest = []
                for p in s.get("pending") or []:
                    t = p.get("text") if isinstance(p, dict) else str(p)
                    if t == last_pend["text"]:
                        continue
                    rest.append(p)
                s["pending"] = rest[-10:]
                _save(_STATE, s)
            logger.info(f"heart: 主动[{kind}] -> {text}")
            return True
        except Exception:  # noqa: BLE001
            logger.warning("heart: 主动发送失败", exc_info=True)
            return False

    # ---------- 每天 04:00 复盘 ----------
    async def _review_loop(self):
        await asyncio.sleep(180)
        while True:
            try:
                now = datetime.now()
                today = now.strftime("%Y-%m-%d")
                s = _state()
                if now.hour == 4 and s.get("last_review") != today:
                    s["last_review"] = today
                    _save(_STATE, s)
                    self._bg_tasks.append(asyncio.create_task(self._review(today)))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.warning("heart: 复盘循环出错", exc_info=True)
            await asyncio.sleep(60)

    async def _review(self, day: str) -> None:
        try:
            # 长时间没聊天 → 扣一点好感（每天最多扣 1.5）
            st = _state()
            idle_h = (time.time() - float(st.get("last_user_ts") or 0)) / 3600.0
            if idle_h > 36:
                st = _add_favor(st, -1.5)
                _save(_STATE, st)
                _write_fav_file(st)
                logger.info(f"heart: 已 {idle_h:.0f} 小时没聊，好感 -1.5")

            import sqlite3

            con = sqlite3.connect(_DB)
            cur = con.cursor()
            cur.execute(
                "SELECT content FROM conversations WHERE platform_id='qq_dafeiyu' ORDER BY updated_at DESC LIMIT 3"
            )
            rows = cur.fetchall()
            con.close()
            if not rows:
                return
            # 取最近对话里的纯文本
            texts = []
            for (content,) in rows:
                try:
                    msgs = json.loads(content)
                except Exception:  # noqa: BLE001
                    continue
                for m in msgs[-40:]:
                    c = m.get("content")
                    if isinstance(c, list):
                        c = " ".join(str(x.get("text", "")) for x in c if isinstance(x, dict))
                    if c:
                        texts.append(str(c)[:200])
            if not texts:
                return
            blob = "\n".join(texts)[-6000:]
            # 2026-11-13：这段原来还会顺手写 1~3 条日记进 `heart/diary.jsonl`，
            # 写进行没有 scope——diary_qzone 的 `_local_written()` 把无 scope 当本地篇，
            # 于是凌晨 4 点一成功，当天的本地日记就永远不会再写。日记已全交给
            # diary_qzone，这里只留好感分。
            prompt = (
                "下面是主人和你的聊天记录。判断这段对话该不该加好感分，"
                "给出 -2 ~ +2 的数字。\n"
                '严格输出 JSON：{"fav": 1}\n\n'
                + blob
            )
            provider = await self.context.get_using_provider_async()
            if not provider:
                return
            resp = await provider.text_chat(prompt=prompt, system_prompt="你只输出 JSON。")
            raw = (getattr(resp, "completion_text", "") or "").strip()
            raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
            data = json.loads(raw)
            fav = float(data.get("fav") or 0)
            if fav:
                s = _add_favor(_state(), fav)
                _save(_STATE, s)
                _write_fav_file(s)
            logger.info(f"heart: 04:00 复盘完成 fav={fav}")
        except Exception:  # noqa: BLE001
            logger.debug("heart review failed", exc_info=True)

