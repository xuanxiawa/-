"""泰拉瑞亚：让 QQ 里的风铃操作游戏里的风铃（HTTP 版）。

架构（2026-11-24 定，方案见 output\\泰拉瑞亚-风铃-方案.md）：
  - 身体 = TerraBlind（tModLoader，HTTP 127.0.0.1:17878），游戏里的角色「风铃」
  - 大脑 = QQ 里的风铃（本插件提供 llm_tool + 命令）
  - 记忆 = D:\\大肥鱼-data\\game\\terraria\\（独立库，不进人格、不占 4920）

旧版是「截图 → 视觉模型 → keybd_event 按键」，已否决：
  慢（每步一张图+一次视觉调用）、贵（glm-4v 按次）、不可靠（按键进不了 SDL 窗口）。
本版直接调 TerraBlind 的 HTTP 动作端点，一条指令一个动作，回执是结构化数据。
截图只留作兜底（/泰拉 截图）。

已实测端点：
  GET  /state                状态快照（血/位置/背包/周围）
  POST /act                  {"steps":[{"left":true,"until":{"frames":20}}]}
  POST /mine                 {"dir":"down","target_wx":N,"target_wy":N}
  POST /craft                {"item_name":"Work Bench","amount":1}
  POST /teleport             {"x":N,"y":N}

禁区（实测会坏，别接）：
  /nav、/nav_recede   卡死主线程（轨迹算得出、执行堵死）
  /freeze             是 toggle，调一次就冻结，不能当查询
  /fight              站着挨打不还手（100 血 18 秒掉到 10）
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
import os
import random
import time
import urllib.error
import urllib.request
from ctypes import wintypes

from astrbot.api import llm_tool, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star, register
from astrbot.core.message.message_event_result import MessageChain

_TB_BASE = os.environ.get("TB_BASE", "http://127.0.0.1:17878")
_SHOT_DIR = r"D:\AstrBot\terraria-shots"
_VISION_CFG = r"D:\AstrBot\bot\data\config\astrbot_plugin_screen_eye_config.json"
_PLAY_STATE = r"D:\AstrBot\terraria-playmate.json"
_GAME_JOURNAL = r"D:\大肥鱼-data\game\terraria\journal.jsonl"

# 陪玩：她自己看一眼，用玩家的口气说一句（不是播报员）
_PLAY_PROMPT = """{desc}

你在陪老大玩泰拉瑞亚。现在只写一句你要在 QQ 里说的话。要求：
1. 不超过 30 个字，口语，像坐在旁边看屏幕的人随口说的。
2. 可以报点（左边有怪、脚下有坑）、可以吐槽、可以紧张一下，但别每条都喊危险。
3. 不要报血量数字（「血量 87」这种），不要「建议你」「请注意」「推荐」。
4. 不要问「需要我帮忙吗」，不要说「加油」。
5. 只输出那句话本身，不要引号、不要动作描写。"""

_PLAY_PHRASES = [
    "当心左边。", "这怪有点多啊。", "你血不多了吧。", "挖到好东西没？",
    "慢点儿，别掉坑里。", "这地方看着不太对。", "你还真敢往前冲。",
]

# ---------- HTTP 客户端 ----------


def _tb(path: str, body: dict | None = None, timeout: float = 10.0) -> dict:
    """打 TerraBlind 的 HTTP 端点。永远返回 dict，不抛异常。"""
    url = _TB_BASE + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            return {"error": f"http_{exc.code}"}
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def _pos_px(pos) -> tuple[float, float]:
    """取像素坐标。`/state` 是 {"x","y"}，`/act_status` 是 [x,y]，两种都吃。"""
    if isinstance(pos, dict):
        return float(pos.get("x") or 0), float(pos.get("y") or 0)
    if isinstance(pos, (list, tuple)) and len(pos) >= 2:
        return float(pos[0] or 0), float(pos[1] or 0)
    return 0.0, 0.0


def _cell(pos) -> tuple[int, int]:
    """像素坐标转方块格。`/state` 是 {"x","y"}、`/act_status` 是 [x,y]，两种都吃。"""
    x, y = _pos_px(pos)
    return int(x // 16), int(y // 16)


def _state_summary() -> str:
    """把 /state 压成给模型看的短摘要。"""
    s = _tb("/state", timeout=6)
    if "error" in s:
        return f"读不到游戏状态：{s['error']}（游戏没开，或者 TerraBlind 的 HTTP 没起来）"
    p = s.get("player") or {}
    pos = p.get("pos") or {}
    gx, gy = _cell(pos)
    w = s.get("world") or {}
    eq = s.get("equipment") or {}
    lines = [
        f"位置：格 {gx},{gy}｜血 {p.get('hp')}/{p.get('max_hp')}｜蓝 {p.get('mana')}/{p.get('max_mana')}",
        f"时间：{'白天' if w.get('day') else '夜晚'} {w.get('clock') or ''}｜"
        f"{'下雨' if w.get('raining') else '晴'}｜{'困难模式' if w.get('hardmode') else '普通'}",
    ]
    held = eq.get("held_item") or {}
    if held.get("name"):
        lines.append(f"手持：{held['name']}")
    items = []
    for it in (eq.get("items") or []):
        if isinstance(it, dict) and it.get("name") and it.get("stack"):
            items.append(f"{it['name']}x{it['stack']}")
        if len(items) >= 12:
            break
    if items:
        lines.append("背包：" + " ".join(items))
    tries = _find_trees(3, 40)
    if tries:
        t = tries[0]
        lines.append(f"附近树：最近的能砍的在格 {t['x']},{t['y']}（距离 {t['dist']} 格）")
    enemies = s.get("enemies") or []
    if enemies:
        hp = p.get("hp") or 0
        mx = p.get("max_hp") or 100
        danger = "（危险！血过半以下）" if mx and hp < mx * 0.5 else ""
        lines.append(f"敌人{danger}：" + "、".join(str(e.get("name") or e) for e in enemies[:4]))
    return "\n".join(lines)


def _walk(direction: str, frames: int) -> str:
    key = {"left": "left", "right": "right", "jump": "jump"}.get(str(direction).lower())
    if not key:
        return "方向只认 left / right / jump。"
    frames = max(1, min(int(frames or 20), 300))

    s0 = _tb("/state", timeout=6)
    x0, y0 = _pos_px((s0.get("player") or {}).get("pos"))

    r = _tb("/act", {"steps": [{key: True, "until": {"frames": frames}}]}, timeout=12)
    if not r.get("ok"):
        return f"没走动：{r}"
    deadline = time.time() + 6
    st = {}
    while time.time() < deadline:
        time.sleep(0.15)
        st = _tb("/act_status", timeout=4)
        if st.get("outcome") != "running":
            break

    s1 = _tb("/state", timeout=6)
    x1, y1 = _pos_px((s1.get("player") or {}).get("pos"))
    dx, dy = x1 - x0, y1 - y0
    gx, gy = _cell((s1.get("player") or {}).get("pos"))

    moved = abs(dx) >= 4 or abs(dy) >= 4
    if not moved:
        if key == "jump":
            return f"跳不起来（头顶被挡），现在格 {gx},{gy}。试试先往旁边走。"
        other = "right" if key == "left" else "left"
        return (
            f"往{('左' if key == 'left' else '右')}推了 {frames} 帧但没动，被挡住了。"
            f"现在格 {gx},{gy}。换个方向试试（比如 {other}），或者跳一下。"
        )

    return (
        f"走了 {frames} 帧（{key}），位移 dx={dx:.0f}px dy={dy:.0f}px，"
        f"现在格 {gx},{gy}，结果 {st.get('outcome') or '?'}"
    )


def _mine_down() -> str:
    """往下挖。

    ⚠️ 挖掘深度必须是玩家脚下 +3 格（实测 2026-11-24，四种深度对比）：
      +2 → mined=0（挖在身体里，白挖）
      +3 → mined=2，人下落到下一层（推荐）
      +4 → mined=4
      +5 → mined=6
    调研记录里成功案例也是 玩家 y=213 挖 y=217。
    """
    s = _tb("/state", timeout=6)
    if "error" in s:
        return f"读不到状态：{s['error']}"
    gx, gy = _cell((s.get("player") or {}).get("pos") or {})
    r = _tb("/mine", {"dir": "down", "target_wx": gx, "target_wy": gy + 3}, timeout=20)
    if not r.get("ok"):
        return f"挖不了：{r}"
    deadline = time.time() + 25
    st = {}
    while time.time() < deadline:
        time.sleep(0.3)
        st = _tb("/mine_status", timeout=4)
        if not st.get("running"):
            break
    mined = st.get("mined") or 0
    outcome = st.get("outcome") or "?"
    g2 = _cell((_tb("/state", timeout=6).get("player") or {}).get("pos") or {})
    if mined:
        return f"往下挖了 {mined} 格，现在格 {g2[0]},{g2[1]}（{outcome}）"
    return f"这一下没挖到东西（mined=0，{outcome}），可能脚下是空的，换个地方挖"


def _find_axe_slot(s: dict) -> int:
    """在背包里找斧头（category=axe 或名字带斧），返回 slot；找不到返回 -1。"""
    for it in ((s.get("equipment") or {}).get("items") or []):
        if not isinstance(it, dict):
            continue
        if str(it.get("category") or "") == "axe" or "斧" in str(it.get("name") or ""):
            return int(it.get("slot") if it.get("slot") is not None else -1)
    return -1


def _safe_check(s: dict) -> str:
    """安全层：血低于一半且有怪 → 返回一句该跑的理由；否则空串。

    实测：TerraBlind 的 /fight 是站着挨打（100 血 18 秒掉到 10），不能靠它保命。
    所以危险时只能跑 / 传走。
    """
    p = s.get("player") or {}
    hp = p.get("hp") or 0
    mx = p.get("max_hp") or 100
    enemies = s.get("enemies") or []
    if mx and hp < mx * 0.5 and enemies:
        names = "、".join(str(e.get("name") or e) for e in enemies[:3])
        return f"血只有 {hp}/{mx}，旁边还有{names}（{len(enemies)} 个）"
    return ""


def _flee() -> str:
    """危险时往远离怪的方向跑一段。"""
    s = _tb("/state", timeout=6)
    reason = _safe_check(s)
    if not reason:
        return "现在不危险，不用跑（血够，或者旁边没怪）。"
    px, py = _pos_px((s.get("player") or {}).get("pos"))
    enemies = s.get("enemies") or []
    key = "right"
    if enemies:
        def edist(e):
            ex, ey = _pos_px((e.get("pos") or {}))
            return abs(ex - px) + abs(ey - py)
        ex, _ = _pos_px((min(enemies, key=edist).get("pos") or {}))
        key = "left" if px > ex else "right"
    r = _tb("/act", {"steps": [{key: True, "until": {"frames": 60}}]}, timeout=12)
    _journal({
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "kind": "flee",
        "goal": "逃跑",
        "result": "成功" if r.get("ok") else "失败",
        "evidence": f"/act flee {key} ok={r.get('ok')} reason={reason}",
    })
    return f"{reason}，往{'左' if key == 'left' else '右'}跑了一段（{r.get('ok')}）"


def _find_trees(n: int = 5, max_dist: int = 60) -> list[dict]:
    """用 /find_tiles 找树，返回可砍坐标。

    ⚠️ 关键（2026-11-24 实测）：不要用 /state 的 objects[].tx/ty ——
    那是树顶附近的高度，`/item_use` 对着它只会 no_progress。
    必须用 /find_tiles 返回的 x/y（和玩家同层，dist 4-5 格）。
    """
    r = _tb("/find_tiles", {
        "name": "Trees",
        "n": max(1, min(int(n or 5), 20)),
        "max_dist": int(max_dist or 60),
    }, timeout=12)
    tiles = r.get("tiles") or []
    out = []
    for t in tiles:
        if not isinstance(t, dict) or t.get("x") is None:
            continue
        out.append({"x": int(t["x"]), "y": int(t["y"]), "dist": int(t.get("dist") or 0)})
    out.sort(key=lambda t: t["dist"])
    return out


def _chop_tree() -> str:
    """砍最近的一棵树。

    正确姿势（实测 2026-11-24）：
      1. `/find_tiles {"name":"Trees","n":5,"max_dist":60}` 拿可砍坐标（带 dist）
      2. dist<=6 直接 `/item_use`；太远先 `/teleport` 到附近
      3. `outcome:"removed"` 就是砍掉了
    """
    s = _tb("/state", timeout=6)
    if "error" in s:
        return f"读不到状态：{s['error']}"

    slot = _find_axe_slot(s)
    if slot < 0:
        return "背包里没斧头，砍不了树。"

    trees = _find_trees(5, 60)
    if not trees:
        return "60 格内没找到树。可以往右走一段再试，或者换个地方传送。"

    note = ""
    tried = []
    for t in trees[:3]:
        if t["dist"] > 6:
            # 传送到树左边一格、同一高度（这个落点实测能站住，差距 2 格左右）
            tr = _tb("/teleport", {"x": t["x"] - 1, "y": t["y"]}, timeout=15)
            if not tr.get("ok"):
                tried.append(f"({t['x']},{t['y']}) 传送被拒")
                continue
            time.sleep(2.2)
            s_after = _tb("/state", timeout=6)
            ax, ay = _cell((s_after.get("player") or {}).get("pos"))
            # 传送后还是太远就换下一棵，别硬砍（会 no_progress 白跑）
            if abs(ax - t["x"]) + abs(ay - t["y"]) > 6:
                tried.append(f"({t['x']},{t['y']}) 传送后还差很远（{ax},{ay}）")
                continue
            note = "（先传到树旁边）"

        r = _tb("/item_use", {
            "target_wx": t["x"],
            "target_wy": t["y"],
            "slot": slot,
            "duration_ticks": 180,
        }, timeout=20)
        if not r.get("ok"):
            tried.append(f"({t['x']},{t['y']}) 请求被拒")
            continue

        deadline = time.time() + 20
        st = {}
        while time.time() < deadline:
            time.sleep(0.25)
            st = _tb("/item_use_status", timeout=4)
            if not st.get("active"):
                break
        outcome = st.get("outcome") or "?"
        if outcome == "removed":
            wood = _count_item(_tb("/state", timeout=6), "木材")
            _journal({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                "kind": "chop",  # 明细；注入只认 kind=task 的汇总
                "goal": f"砍树 格{t['x']},{t['y']}",
                "result": "成功",
                "evidence": f"/item_use outcome=removed wood={wood} dist={t['dist']}",
            })
            return f"砍掉了{note}！树在格 {t['x']},{t['y']}，现在木材共 {wood}"
        tried.append(f"({t['x']},{t['y']}) {outcome}")

    return "砍了几处都没砍断：" + "；".join(tried)


def _count_item(s: dict, name: str) -> int:
    """数背包里某个物品的总数。"""
    total = 0
    for it in ((s.get("equipment") or {}).get("items") or []):
        if isinstance(it, dict) and it.get("name") == name:
            total += int(it.get("stack") or 0)
    return total


# ---------- 阶段 2：自主连续干活（批量任务 + 安全层 + 失败换目标）----------

# 目标白名单：只允许这些，避免她自己下「打 Boss」「盖房子」这种做不到的活
GOAL_WHITELIST = {
    "trees": "砍树弄木头",
    "mine": "往下挖矿",
    "craft": "合成东西",
    "flee": "躲怪回家",
}

# 预算护栏：写盘持久化，重启不丢
_BUDGET_FILE = r"D:\大肥鱼-data\game\terraria\bridge\budget.json"
MAX_STEPS_PER_TASK = 10       # 单个任务最多几步
MAX_TASKS_PER_HOUR = 12       # 每小时最多几个任务
MAX_TASKS_PER_DAY = 60        # 每天最多几个任务


def _budget() -> dict:
    try:
        with io.open(_BUDGET_FILE, encoding="utf-8") as fh:
            d = json.load(fh)
            if isinstance(d, dict):
                return d
    except Exception:  # noqa: BLE001
        pass
    return {"hour": "", "hour_count": 0, "day": "", "day_count": 0}


def _budget_check() -> str:
    """返回空串=可以干；否则返回拒绝理由。"""
    b = _budget()
    now = time.strftime("%Y-%m-%dT%H")
    day = time.strftime("%Y-%m-%d")
    if b.get("hour") != now:
        b["hour"], b["hour_count"] = now, 0
    if b.get("day") != day:
        b["day"], b["day_count"] = day, 0
    if int(b.get("hour_count") or 0) >= MAX_TASKS_PER_HOUR:
        return f"这一小时已经做了 {b['hour_count']} 个任务，到上限了（{MAX_TASKS_PER_HOUR} 个/小时），歇会儿。"
    if int(b.get("day_count") or 0) >= MAX_TASKS_PER_DAY:
        return f"今天已经做了 {b['day_count']} 个任务，到上限了（{MAX_TASKS_PER_DAY} 个/天）。"
    return ""


def _budget_consume() -> None:
    b = _budget()
    now = time.strftime("%Y-%m-%dT%H")
    day = time.strftime("%Y-%m-%d")
    if b.get("hour") != now:
        b["hour"], b["hour_count"] = now, 0
    if b.get("day") != day:
        b["day"], b["day_count"] = day, 0
    b["hour_count"] = int(b.get("hour_count") or 0) + 1
    b["day_count"] = int(b.get("day_count") or 0) + 1
    try:
        os.makedirs(os.path.dirname(_BUDGET_FILE), exist_ok=True)
        with io.open(_BUDGET_FILE, "w", encoding="utf-8") as fh:
            json.dump(b, fh, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        logger.warning("[泰拉] 写预算文件失败", exc_info=True)


def _gather_trees(count: int = 3) -> str:
    """连续砍 N 棵树。每棵前查安全，连续失败就停（失败换目标）。"""
    count = max(1, min(int(count or 3), MAX_STEPS_PER_TASK))
    denied = _budget_check()
    if denied:
        return denied

    s0 = _tb("/state", timeout=6)
    if "error" in s0:
        return f"读不到状态：{s0['error']}"
    wood0 = _count_item(s0, "木材")

    done, fails, notes = 0, 0, []
    for i in range(count):
        s = _tb("/state", timeout=6)
        danger = _safe_check(s)
        if danger:
            _flee()
            notes.append(f"第{i+1}棵：{danger}，先跑了")
            time.sleep(0.5)
            continue

        r = _chop_tree()
        if "砍掉了" in r:
            done += 1
            fails = 0
            notes.append(f"第{i+1}棵 ✓")
        else:
            fails += 1
            notes.append(f"第{i+1}棵 ✗ {r[:60]}")
            if fails >= 3:
                notes.append("连续 3 次砍不动，不砍了，换个事做")
                break
        time.sleep(0.4)

    s1 = _tb("/state", timeout=6)
    wood1 = _count_item(s1, "木材")
    gained = wood1 - wood0
    result = "成功" if done > 0 else "失败"
    _journal({
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "kind": "task",
        "goal": f"砍 {count} 棵树",
        "result": result,
        "evidence": f"done={done}/{count} wood {wood0}->{wood1} notes={' | '.join(notes)[:300]}",
    })
    _budget_consume()
    head = f"砍了 {done}/{count} 棵，木材 {wood0} → {wood1}（{'多 ' + str(gained) if gained > 0 else '满包/掉地上'}）"
    return head + "\n" + "\n".join(notes)


def _gather_mine(count: int = 3) -> str:
    """连续往下挖 N 格。每挖一格前查安全。"""
    count = max(1, min(int(count or 3), MAX_STEPS_PER_TASK))
    denied = _budget_check()
    if denied:
        return denied

    done, fails, notes = 0, 0, []
    for i in range(count):
        s = _tb("/state", timeout=6)
        danger = _safe_check(s)
        if danger:
            _flee()
            notes.append(f"第{i+1}格：{danger}，先跑了")
            continue
        r = _mine_down()
        if "没挖到东西" in r or "挖不了" in r or "读不到状态" in r:
            fails += 1
            notes.append(f"第{i+1}格 ✗ {r[:50]}")
            if fails >= 3:
                notes.append("连续 3 次挖不动，换个事做")
                break
        else:
            done += 1
            fails = 0
            notes.append(f"第{i+1}格 ✓ {r[:40]}")
        time.sleep(0.3)

    result = "成功" if done > 0 else "失败"
    _journal({
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "kind": "task",
        "goal": f"挖 {count} 格",
        "result": result,
        "evidence": f"done={done}/{count} notes={' | '.join(notes)[:300]}",
    })
    _budget_consume()
    return f"挖了 {done}/{count} 格\n" + "\n".join(notes)


def _recent_journal(n: int = 5, max_chars: int = 200) -> str:
    """读最近几条**任务汇总**战报，压成 ≤200 字给风铃看。

    只认 kind=task（上层任务的汇总）。chop/flee 是明细，注入时跳过，否则
    「砍 3 棵树」旁边还挂着 3 条「砍树 格xxx」，180 字不够用。
    旧桥（tb_bridge.py）写的是 {"t":...,"step":...,"goal":"砍最近的一棵树..."}，也没 kind，跳过。
    """
    try:
        if not os.path.exists(_GAME_JOURNAL):
            return ""
        lines = io.open(_GAME_JOURNAL, encoding="utf-8").read().strip().splitlines()[-80:]
    except Exception:  # noqa: BLE001
        return ""
    out = []
    for ln in lines:
        try:
            d = json.loads(ln)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(d, dict) or d.get("kind") != "task":
            continue
        ts = str(d.get("ts") or "")[11:16]
        goal = str(d.get("goal") or "").strip()
        res = str(d.get("result") or "").strip()
        if not goal:
            continue
        out.append(f"{ts} {goal} {res}".strip())
    # 同一分钟同类任务只留一条（自玩+手动可能重复记）
    seen, uniq = set(), []
    for line in out:
        k = line[:11] + line.split(" ", 1)[-1][:10]
        if k in seen:
            continue
        seen.add(k)
        uniq.append(line)
    return "；".join(uniq[-n:])[:max_chars]


def _craft(item_name: str, amount: int) -> str:
    amount = max(1, min(int(amount or 1), 99))
    r = _tb("/craft", {"item_name": item_name, "amount": amount}, timeout=20)
    if r.get("ok"):
        return f"合成了 {r.get('crafted')} 个 {item_name}"
    return f"合成失败：{r}"


def _teleport(x: int, y: int) -> str:
    r = _tb("/teleport", {"x": int(x), "y": int(y)}, timeout=15)
    if not r.get("ok"):
        return f"传送失败：{r}"
    time.sleep(2.5)
    s = _tb("/state", timeout=6)
    gx, gy = _cell((s.get("player") or {}).get("pos") or {})
    return f"传过去了，现在格 {gx},{gy}"


# ---------- 旧的截图 / 按键（兜底，不再注册成 llm_tool）----------

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]


def _find_terraria_window():
    """按进程名找 tModLoader 窗口（进程名是 dotnet，靠标题认）。"""
    try:
        import psutil  # noqa: F401
    except Exception:  # noqa: BLE001
        pass

    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _lparam):
        if not _user32.IsWindowVisible(hwnd):
            return True
        n = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(512)
        _user32.GetWindowTextW(hwnd, buf, 512)
        title = buf.value or ""
        if "泰拉瑞亚" in title or "Terraria" in title or "tModLoader" in title:
            found.append(hwnd)
        return True

    _user32.EnumWindows(_cb, 0)
    if not found:
        return None, None
    hwnd = found[0]
    rect = wintypes.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return hwnd, (rect.left, rect.top, rect.right, rect.bottom)


def _is_foreground(hwnd) -> bool:
    return _user32.GetForegroundWindow() == hwnd


def _focus(hwnd):
    try:
        _user32.SetForegroundWindow(hwnd)
        time.sleep(0.3)
    except Exception:  # noqa: BLE001
        pass


def _screenshot(rect):
    from PIL import ImageGrab

    left, top, right, bottom = rect
    img = ImageGrab.grab(bbox=(left, top, right, bottom))
    if img.width > 1280:
        ratio = 1280 / img.width
        img = img.resize((1280, int(img.height * ratio)))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def _describe(jpeg: bytes) -> str:
    try:
        with io.open(_VISION_CFG, encoding="utf-8-sig") as fh:
            key = (json.load(fh).get("api_key") or "").strip()
    except Exception:  # noqa: BLE001
        key = ""
    if not key:
        return "（没配视觉模型）"
    payload = {
        "model": "glm-4v-flash",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()}},
                    {"type": "text", "text": (
                        "这是《泰拉瑞亚》的游戏画面。用中文说清楚：玩家角色在地面还是半空、"
                        "左边还是右边有怪/矿、脚下有没有坑、血量和蓝量大概多少、快捷栏选中的是什么。"
                        "只描述看到的，不猜。120 字以内。"
                    )},
                ],
            }
        ],
        "temperature": 0.2,
        "max_tokens": 400,
    }
    req = urllib.request.Request(
        "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
        return data["choices"][0]["message"]["content"].strip()
    except Exception as exc:  # noqa: BLE001
        return f"（看画面失败：{exc}）"


def _similar(a: str, b: str) -> bool:
    if not a or not b:
        return False
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return False
    return len(sa & sb) / len(sa | sb) > 0.6


def _journal(entry: dict) -> None:
    """写游戏记忆库（带 evidence 才写）。"""
    if not entry.get("evidence"):
        return
    try:
        os.makedirs(os.path.dirname(_GAME_JOURNAL), exist_ok=True)
        with io.open(_GAME_JOURNAL, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        logger.warning("[泰拉] 写 journal 失败", exc_info=True)


@register(
    "terraria",
    "dafeiyu",
    "让风铃通过 TerraBlind HTTP 操作游戏角色（联机/单人均可）",
    "2.0.0",
)
class Terraria(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self.config = config or {}
        self._task = None
        self._auto_task = None
        self._play = self._load_play()
        self._auto = self._load_auto()

    # ---------- 自玩状态（阶段 3）----------

    _AUTO_STATE = r"D:\大肥鱼-data\game\terraria\bridge\auto-play.json"

    def _load_auto(self) -> dict:
        try:
            d = json.loads(io.open(self._AUTO_STATE, encoding="utf-8").read())
            if isinstance(d, dict):
                d.setdefault("enabled", False)
                d.setdefault("start", "20:00")
                d.setdefault("end", "21:00")
                d.setdefault("last_day", "")
                return d
        except Exception:  # noqa: BLE001
            pass
        return {"enabled": False, "start": "20:00", "end": "21:00", "last_day": ""}

    def _save_auto(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._AUTO_STATE), exist_ok=True)
            io.open(self._AUTO_STATE, "w", encoding="utf-8").write(
                json.dumps(self._auto, ensure_ascii=False, indent=1)
            )
        except Exception:  # noqa: BLE001
            logger.warning("[自玩] 写状态失败", exc_info=True)

    def _in_auto_window(self) -> bool:
        now = time.strftime("%H:%M")
        a, b = str(self._auto.get("start") or "20:00"), str(self._auto.get("end") or "21:00")
        return a <= now < b

    async def _auto_loop(self):
        """阶段 3：固定时段自己玩。窗口内每个任务间隔 min_gap 分钟。"""
        await asyncio.sleep(90)
        while True:
            try:
                if self._auto.get("enabled") and self._in_auto_window():
                    day = time.strftime("%Y-%m-%d")
                    if self._auto.get("last_day") != day:
                        # 每天窗口内只开一轮，避免无限刷
                        self._auto["last_day"] = day
                        self._save_auto()
                        await self._auto_play_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("[自玩] 出错")
            await asyncio.sleep(300)

    async def _auto_play_once(self):
        """自己挑一个白名单目标干，干完在 QQ 说一句。"""
        s = await asyncio.to_thread(_tb, "/state", None, 8)
        if "error" in s:
            logger.info(f"[自玩] 游戏没开，跳过：{s['error']}")
            return
        danger = _safe_check(s)
        if danger:
            msg = await asyncio.to_thread(_flee)
            await self._say(f"游戏里{danger}，我先跑一下。（{msg[:40]}）")
            return
        text = await asyncio.to_thread(_gather_trees, 3)
        await self._say(f"我自己去砍了会儿树：{text.splitlines()[0]}")
        logger.info(f"[自玩] 干完了：{text[:120]}")

    async def _say(self, text: str) -> None:
        if not text:
            return
        try:
            umo = self._umo()
            if not umo:
                return
            await self.context.send_message(session=umo, message_chain=MessageChain([Plain(text)]))
        except Exception:  # noqa: BLE001
            logger.warning("[泰拉] 发送失败", exc_info=True)

    # ---------- 阶段 3：战报注入（≤200 字，不占 4920）----------

    @filter.on_llm_request()
    async def _inject_game_memory(self, event: AstrMessageEvent, req):
        """只在主聊私聊注入最近游戏战报，让她自然记得刚玩过什么。"""
        try:
            if event.unified_msg_origin != self._umo():
                return
            txt = await asyncio.to_thread(_recent_journal, 3, 180)
            if not txt:
                logger.info("[泰拉] 注入跳过：journal 里没有 kind=task 的记录")
                return
            from astrbot.core.agent.message import TextPart
            req.extra_user_content_parts.append(TextPart(text=f"【游戏里】{txt}"))
            # 这行日志是「注入真的进了请求」的唯一证据（AstrBot INFO 不打印 prompt）
            logger.info(f"[泰拉] 已注入游戏战报（{len(txt)} 字）：{txt}")
        except Exception:  # noqa: BLE001
            logger.warning("[泰拉] 注入战报失败", exc_info=True)

    # ---------- 陪玩状态 ----------

    def _load_play(self) -> dict:
        try:
            d = json.loads(io.open(_PLAY_STATE, encoding="utf-8").read())
            if isinstance(d, dict):
                d.setdefault("enabled", False)
                d.setdefault("every_min", 4)
                d.setdefault("last_desc", "")
                d.setdefault("said", 0)
                return d
        except Exception:  # noqa: BLE001
            pass
        return {"enabled": False, "every_min": 4, "last_desc": "", "said": 0}

    def _save_play(self) -> None:
        try:
            io.open(_PLAY_STATE, "w", encoding="utf-8").write(
                json.dumps(self._play, ensure_ascii=False, indent=1)
            )
        except Exception:  # noqa: BLE001
            logger.warning("[陪玩] 写状态失败", exc_info=True)

    @filter.on_astrbot_loaded()
    async def _start(self):
        try:
            if self._task and not self._task.done():
                self._task.cancel()
            self._task = asyncio.create_task(self._play_loop())
            if self._auto_task and not self._auto_task.done():
                self._auto_task.cancel()
            self._auto_task = asyncio.create_task(self._auto_loop())
            logger.info(
                f"[泰拉] 已启动（HTTP {_TB_BASE}）｜陪玩{'开' if self._play.get('enabled') else '关'}"
                f"｜自玩{'开 ' + self._auto.get('start','') + '-' + self._auto.get('end','') if self._auto.get('enabled') else '关'}"
            )
        except Exception:  # noqa: BLE001
            logger.exception("[泰拉] 启动失败")

    @filter.on_plugin_unloaded()
    async def _unloaded(self, **kwargs):
        for t in (self._task, self._auto_task):
            if t and not t.done():
                t.cancel()

    async def _play_loop(self):
        await asyncio.sleep(60)
        while True:
            try:
                if self._play.get("enabled"):
                    await self._play_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("[陪玩] 出错")
            every = max(1, int(self._play.get("every_min") or 4))
            await asyncio.sleep(every * 60)

    async def _play_once(self) -> None:
        hwnd, rect = _find_terraria_window()
        if not hwnd:
            return
        if not _is_foreground(hwnd):
            return  # 他在干别的，别插嘴
        day = time.strftime("%Y-%m-%d")
        if self._play.get("day") != day:
            self._play["day"] = day
            self._play["said_today"] = 0
        if int(self._play.get("said_today") or 0) >= 15:
            return
        jpeg = await asyncio.to_thread(_screenshot, rect)
        desc = await asyncio.to_thread(_describe, jpeg)
        if not desc or desc.startswith("（"):
            return
        last = str(self._play.get("last_desc") or "")
        if last and _similar(last, desc):
            return
        text = await self._play_text(desc)
        if not text:
            return
        umo = self._umo()
        if not umo:
            return
        try:
            await self.context.send_message(session=umo, message_chain=MessageChain([Plain(text)]))
        except Exception:  # noqa: BLE001
            logger.warning("[陪玩] 发送失败", exc_info=True)
            return
        self._play["last_desc"] = desc
        self._play["said"] = int(self._play.get("said") or 0) + 1
        self._play["said_today"] = int(self._play.get("said_today") or 0) + 1
        self._save_play()
        logger.info(f"[陪玩] 说了：{text}")

    def _umo(self) -> str:
        try:
            return io.open(r"D:\AstrBot\browser-last-umo.txt", encoding="utf-8").read().strip() or "qq_dafeiyu:FriendMessage:3448098168"
        except Exception:  # noqa: BLE001
            return "qq_dafeiyu:FriendMessage:3448098168"

    async def _play_text(self, desc: str) -> str:
        persona = ""
        try:
            mgr = getattr(self.context, "persona_manager", None)
            if mgr is not None:
                got = await mgr.get_default_persona_v3()
                if isinstance(got, dict):
                    persona = str(got.get("prompt") or "").strip()
        except Exception:  # noqa: BLE001
            persona = ""
        base = _PLAY_PROMPT.format(desc=desc)
        system_prompt = f"{persona}\n\n{base}" if persona else base
        try:
            provider = self.context.get_using_provider()
            resp = await provider.text_chat(system_prompt=system_prompt, prompt="说一句。")
            text = str(getattr(resp, "completion_text", "") or "").strip()
            text = text.strip("\"'“”「」 ")
            if 3 <= len(text) <= 60:
                return text
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[陪玩] 生成台词失败：{exc}")
        return random.choice(_PLAY_PHRASES)

    # ---------- llm_tool：给风铃的「手和眼」----------

    @llm_tool(name="terraria_state")
    async def terraria_state(self, event: AstrMessageEvent) -> str:
        """看游戏里的自己现在什么样：位置、血量、蓝、手持物品、背包、附近树和怪、白天黑夜。

        玩家问「你在游戏里干嘛」「你现在什么样」「血够不够」，或者你准备行动前先看一眼时调用。
        """
        try:
            return await asyncio.to_thread(_state_summary)
        except Exception as exc:  # noqa: BLE001
            logger.exception("terraria_state failed")
            return f"看状态失败：{exc}"

    @llm_tool(name="terraria_walk")
    async def terraria_walk(self, event: AstrMessageEvent, direction: str = "left", frames: str = "20") -> str:
        """让游戏里的角色走两步或跳一下。

        Args:
            direction(string): left 往左、right 往右、jump 跳
            frames(string): 持续多少帧，默认 20（约 0.3 秒），走远一点用 40-80
        """
        try:
            return await asyncio.to_thread(_walk, direction, frames)
        except Exception as exc:  # noqa: BLE001
            logger.exception("terraria_walk failed")
            return f"走路失败：{exc}"

    @llm_tool(name="terraria_mine_down")
    async def terraria_mine_down(self, event: AstrMessageEvent) -> str:
        """往下挖一格。挖矿、打洞、从坑里出去都先用它。"""
        try:
            return await asyncio.to_thread(_mine_down)
        except Exception as exc:  # noqa: BLE001
            logger.exception("terraria_mine_down failed")
            return f"挖矿失败：{exc}"

    @llm_tool(name="terraria_craft")
    async def terraria_craft(self, event: AstrMessageEvent, item_name: str, amount: str = "1") -> str:
        """合成物品。名字要用英文名（Work Bench / Wood Platform / Torch），中文名会失败。

        Args:
            item_name(string): 英文物品名，如 Work Bench、Wood Platform、Torch
            amount(string): 数量，默认 1
        """
        try:
            return await asyncio.to_thread(_craft, item_name, amount)
        except Exception as exc:  # noqa: BLE001
            logger.exception("terraria_craft failed")
            return f"合成失败：{exc}"

    @llm_tool(name="terraria_flee")
    async def terraria_flee(self, event: AstrMessageEvent) -> str:
        """危险时往远离怪的方向跑。血低于一半、旁边有怪就该先跑，别硬打。

        注意：游戏里的自动战斗是站桩挨打，不能靠它保命，危险只能跑。
        """
        try:
            return await asyncio.to_thread(_flee)
        except Exception as exc:  # noqa: BLE001
            logger.exception("terraria_flee failed")
            return f"逃跑失败：{exc}"

    @llm_tool(name="terraria_chop")
    async def terraria_chop(self, event: AstrMessageEvent) -> str:
        """砍最近的一棵树，自动找斧头、对树干用。会报告砍掉没有、木材加了多少。

        玩家说「砍树」「弄点木头」「去砍棵树」时调用。
        """
        try:
            return await asyncio.to_thread(_chop_tree)
        except Exception as exc:  # noqa: BLE001
            logger.exception("terraria_chop failed")
            return f"砍树失败：{exc}"

    @llm_tool(name="terraria_gather")
    async def terraria_gather(self, event: AstrMessageEvent, kind: str = "trees", count: str = "3") -> str:
        """连续采集：砍 N 棵树 / 往下挖 N 格。每步前自动查安全，血低有怪就先跑，连续失败会自己停。

        玩家说「去砍几棵树」「挖点矿」时用这个，别一个个手动调 walk/mine。
        Args:
            kind(string): trees 砍树，mine 挖矿
            count(string): 数量，默认 3，最多 10
        """
        try:
            k = str(kind or "trees").lower()
            if k in ("trees", "tree", "砍树", "木头", "wood"):
                return await asyncio.to_thread(_gather_trees, count)
            if k in ("mine", "ore", "挖矿", "矿", "stone"):
                return await asyncio.to_thread(_gather_mine, count)
            return f"不认识的采集类型「{kind}」。只支持 trees（砍树）和 mine（挖矿）。"
        except Exception as exc:  # noqa: BLE001
            logger.exception("terraria_gather failed")
            return f"采集失败：{exc}"

    @llm_tool(name="terraria_memory")
    async def terraria_memory(self, event: AstrMessageEvent) -> str:
        """读最近几条游戏战报（自己刚干了什么）。玩家问「你刚才在游戏里干嘛」时用。"""
        try:
            txt = await asyncio.to_thread(_recent_journal, 6, 300)
            return txt if txt else "还没有游戏战报（journal 是空的）。"
        except Exception as exc:  # noqa: BLE001
            logger.exception("terraria_memory failed")
            return f"读战报失败：{exc}"

    @llm_tool(name="terraria_teleport")
    async def terraria_teleport(self, event: AstrMessageEvent, x: str, y: str) -> str:
        """把角色传送到指定格坐标（远距离移动只能用它，不要想着走过去——寻路会卡死游戏）。

        Args:
            x(string): 目标格 X
            y(string): 目标格 Y
        """
        try:
            return await asyncio.to_thread(_teleport, x, y)
        except Exception as exc:  # noqa: BLE001
            logger.exception("terraria_teleport failed")
            return f"传送失败：{exc}"

    @llm_tool(name="terraria_look")
    async def terraria_look(self, event: AstrMessageEvent) -> str:
        """截图让视觉模型描述游戏画面。只在 HTTP 状态读不到、或者需要看画面细节时用（慢且花钱，能不用就不用）。"""
        def _run():
            hwnd, rect = _find_terraria_window()
            if not hwnd:
                return "泰拉瑞亚没在运行，先打开游戏。"
            if not _is_foreground(hwnd):
                _focus(hwnd)
            jpeg = _screenshot(rect)
            return _describe(jpeg)

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:  # noqa: BLE001
            logger.exception("terraria_look failed")
            return f"看画面失败：{exc}"

    # ---------- 命令 ----------

    @filter.command("陪玩")
    async def playmate_cmd(self, event: AstrMessageEvent, action: str = ""):
        """陪玩模式：她每隔几分钟自己看一眼画面，说一句。

        用法：/陪玩 开 ｜ /陪玩 关 ｜ /陪玩 3（改成 3 分钟一次）｜ /陪玩 状态
        """
        a = (action or "").strip()
        if a in ("开", "on", "开始"):
            self._play["enabled"] = True
            self._play["last_desc"] = ""
            self._save_play()
            yield event.plain_result(f"好，我陪你。每 {self._play.get('every_min')} 分钟看一眼。")
            return
        if a in ("关", "off", "停"):
            self._play["enabled"] = False
            self._save_play()
            yield event.plain_result("不看了，玩你的。")
            return
        if a.isdigit():
            n = max(1, min(30, int(a)))
            self._play["every_min"] = n
            self._save_play()
            yield event.plain_result(f"好，改成每 {n} 分钟看一眼。")
            return
        yield event.plain_result(
            f"陪玩：{'开' if self._play.get('enabled') else '关'}｜"
            f"每 {self._play.get('every_min')} 分钟｜说过 {self._play.get('said')} 次"
        )

    @filter.command("泰拉")
    async def terraria_cmd(self, event: AstrMessageEvent, action: str = ""):
        """ /泰拉 看游戏里自己的状态；/泰拉 截图 走视觉兜底。"""
        a = (action or "").strip()
        if a in ("截图", "看画面", "look"):
            try:
                hwnd, rect = _find_terraria_window()
                if not hwnd:
                    yield event.plain_result("泰拉瑞亚没在运行。")
                    return
                jpeg = await asyncio.to_thread(_screenshot, rect)
                desc = await asyncio.to_thread(_describe, jpeg)
                os.makedirs(_SHOT_DIR, exist_ok=True)
                path = os.path.join(_SHOT_DIR, f"t_{int(time.time())}.jpg")
                with open(path, "wb") as fh:
                    fh.write(jpeg)
                yield event.chain_result([Plain(desc), Image.fromFileSystem(path)])
            except Exception as exc:  # noqa: BLE001
                yield event.plain_result(f"看不了：{exc}")
            return
        try:
            summary = await asyncio.to_thread(_state_summary)
            yield event.plain_result(summary)
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"读不到：{exc}")

    @filter.command("泰拉自玩")
    async def terraria_auto_cmd(self, event: AstrMessageEvent, action: str = ""):
        """固定时段自己玩。用法：/泰拉自玩 开｜关｜状态｜20:00-21:00（改时段）"""
        a = (action or "").strip()
        if a in ("开", "on", "开始"):
            self._auto["enabled"] = True
            self._save_auto()
            yield event.plain_result(
                f"好，我每天 {self._auto.get('start')}-{self._auto.get('end')} 自己玩一会儿。"
                "到点我自己砍树挖矿，干完跟你说。"
            )
            return
        if a in ("关", "off", "停"):
            self._auto["enabled"] = False
            self._save_auto()
            yield event.plain_result("行，不自个儿玩了，等你叫我。")
            return
        if "-" in a and ":" in a:
            try:
                s, e = a.split("-", 1)
                time.strptime(s.strip(), "%H:%M")
                time.strptime(e.strip(), "%H:%M")
                self._auto["start"] = s.strip()
                self._auto["end"] = e.strip()
                self._save_auto()
                yield event.plain_result(f"好，改成每天 {self._auto['start']}-{self._auto['end']}。")
            except Exception:  # noqa: BLE001
                yield event.plain_result("时段格式要像 20:00-21:00。")
            return
        inwin = "（现在在时段内）" if self._in_auto_window() else ""
        yield event.plain_result(
            f"自玩：{'开' if self._auto.get('enabled') else '关'}｜"
            f"{self._auto.get('start')}-{self._auto.get('end')}{inwin}｜"
            f"今天已跑：{'是' if self._auto.get('last_day') == time.strftime('%Y-%m-%d') else '否'}"
        )

    @filter.command("泰拉预算")
    async def terraria_budget_cmd(self, event: AstrMessageEvent):
        """看当前任务用量（每小时/每天上限）。"""
        b = _budget()
        now_h = time.strftime("%Y-%m-%dT%H")
        hour_count = int(b.get("hour_count") or 0) if b.get("hour") == now_h else 0
        day_count = int(b.get("day_count") or 0) if b.get("day") == time.strftime("%Y-%m-%d") else 0
        yield event.plain_result(
            f"这一小时 {hour_count}/{MAX_TASKS_PER_HOUR} 个任务｜"
            f"今天 {day_count}/{MAX_TASKS_PER_DAY} 个"
        )

    @filter.command("泰拉日志")
    async def terraria_journal(self, event: AstrMessageEvent):
        """看最近 5 条游戏战报（game\\terraria\\journal.jsonl）。"""
        try:
            if not os.path.exists(_GAME_JOURNAL):
                yield event.plain_result("还没有战报。")
                return
            lines = io.open(_GAME_JOURNAL, encoding="utf-8").read().strip().splitlines()[-5:]
            yield event.plain_result("\n".join(lines) if lines else "还没有战报。")
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"读不到：{exc}")
