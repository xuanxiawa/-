"""长期档案（profile）：关于「他这个人」的稳定事实。

为什么单独一层
--------------
`soul` 里原来只有三档：notes（今天的小事，会衰减、按条数淘汰）、
durable（重要，但仍是「一件事」）、memes（梗）。
实测 16 天记了 326 条、每天 20 条，平均 15.9 字，其中 46% 不足 14 字——
「洗完澡要吹头」「准备睡觉」这种流水占了召回名额，而「他在哪上班、
讨厌什么、在意谁」这种真正该常驻的事实反而被挤在后面。

所以拆出这一层：**不衰减、不淘汰、同 key 覆盖**，常驻进 system prompt 前缀。

纯函数，不 import astrbot，方便离线单测（见 output/tools/check_profile_store.py）。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

# 档案条目上限：再多就不是「这个人是谁」，而是又变成流水账了
MAX_ITEMS = 12
MAX_VALUE = 48          # 单条值最长，超了截断（不让人写整段小作文）
MAX_KEY = 8

# 常用 key（不强制，写错就归到「其他」）——按这个顺序渲染，读起来稳定
KEYS = ("工作", "城市", "作息", "喜好", "讨厌", "在意的人", "雷区", "健康", "宠物", "游戏", "计划")


def empty() -> dict:
    return {"version": 1, "updated": 0.0, "items": []}


def _norm_key(key: str) -> str:
    k = (key or "").strip()[:MAX_KEY]
    return k or "其他"


def _norm_value(value: str) -> str:
    v = (value or "").strip().replace("\n", " ")
    return v[:MAX_VALUE]


def load(path: Path) -> dict:
    """读档案；文件不存在或坏了都返回空档案，绝不抛异常。"""
    try:
        raw = json.loads(Path(path).read_text("utf-8"))
    except FileNotFoundError:
        return empty()
    except Exception:  # noqa: BLE001
        return empty()
    if not isinstance(raw, dict):
        return empty()
    items = []
    for it in raw.get("items") or []:
        if not isinstance(it, dict):
            continue
        k, v = _norm_key(it.get("k") or ""), _norm_value(it.get("v") or "")
        if v:
            items.append({"k": k, "v": v, "added": float(it.get("added") or 0)})
    return {"version": int(raw.get("version") or 1), "updated": float(raw.get("updated") or 0), "items": items[:MAX_ITEMS]}


def save(path: Path, data: dict) -> None:
    """先写临时文件再换名：写一半断电也不会把旧档案弄坏。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, p)


def upsert(data: dict, key: str, value: str, now: float | None = None) -> tuple[dict, str]:
    """按 key 写入一条档案；同 key 已存在就合并，不做新条目。

    返回 (data, 说明)。说明给工具直接回给模型，让她知道是新增还是合并。
    """
    k, v = _norm_key(key), _norm_value(value)
    if not v:
        return data, "空的，没记。"
    now = time.time() if now is None else float(now)
    items = data.setdefault("items", [])
    for it in items:
        if it.get("k") == k:
            old = str(it.get("v") or "")
            if v in old:
                return data, f"「{k}」已经有了，没重复记。"
            merged = _norm_value(f"{old}、{v}" if old else v)
            it["v"] = merged
            data["updated"] = now
            return data, f"「{k}」合并了，现在是：{merged}"
    items.append({"k": k, "v": v, "added": now})
    # 超上限先挤掉最早的「其他」类，再挤最早的
    if len(items) > MAX_ITEMS:
        idx = next((i for i, it in enumerate(items) if it.get("k") == "其他"), 0)
        items.pop(idx)
    data["updated"] = now
    return data, f"记进档案了：{k}｜{v}"


def _order(item: dict) -> tuple:
    k = str(item.get("k") or "")
    return (KEYS.index(k) if k in KEYS else len(KEYS), k)


def render(data: dict, limit: int = 380) -> str:
    """渲染成注入文本；空档案返回空串（不占预算）。"""
    items = [it for it in (data.get("items") or []) if str(it.get("v") or "").strip()]
    if not items:
        return ""
    items.sort(key=_order)
    head = "【关于他的长期档案】（他本人的事，不是别人的；聊天时自然带出来，别一条条背）"
    lines = [head]
    for it in items:
        line = f"- {it.get('k')}：{it.get('v')}"
        if sum(len(x) + 1 for x in lines) + len(line) > limit:
            break
        lines.append(line)
    return "\n".join(lines)
