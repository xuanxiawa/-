"""说说触发信号：把「她心里动了一下」拆成几条可测的规则。

为什么单独一个文件
------------------
`main.py` 一 import 就得带 astrbot，改动后只能在真机上试；把判断逻辑放到这里，
就能拿 `output/tools/check_moment_signals.py` 直接跑用例。

三条信号（任一成立就排队，发不发由冷却/每日上限再拦一道）
----------------------------------------------------------
A. 心情档位跃迁到「值得说」的那几档（原规则，保留）；
B. 心情分数这次动得够明显（`moment_score_delta`，默认 0.06）；
C. 他这句里出现「钩子词」（哈哈/好玩/离谱…），说明刚发生了点具体的事。

心情不在 `moment_moods` 里时，一条都不算——这是总闸门。
"""

from __future__ import annotations

import re
from typing import Iterable

DEFAULT_HOOKS = "哈哈,笑死,好玩,离谱,居然,原来,第一次,有意思,绝了,震惊"
DEFAULT_DELTA = 0.06


def split_words(raw: str) -> list[str]:
    """把「兴奋,开心 黏人」这种配置拆成词表；空值返回 []。"""
    return [w.strip() for w in re.split(r"[,，;；\s]+", str(raw or "")) if w.strip()]


def match_hooks(text: str, hooks: Iterable[str]) -> list[str]:
    """返回这句话里命中的钩子词（保持配置顺序，去重）。"""
    body = str(text or "")
    if not body:
        return []
    seen: list[str] = []
    for hook in hooks:
        if hook and hook in body and hook not in seen:
            seen.append(hook)
    return seen


def _score(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def moment_signals(
    *,
    prev_mood: str,
    mood: str,
    prev_score,
    score,
    moods: Iterable[str],
    hooks: Iterable[str],
    text: str,
    delta_threshold: float = DEFAULT_DELTA,
) -> tuple[bool, str]:
    """返回 (要不要排队, 人话原因)。

    prev_mood / prev_score 传空或 None 表示「这一轮之前没有基线」（刚重启），
    这时 A、B 两条信号不成立，只认钩子词。
    """
    mood_set = set(moods)
    cur = str(mood or "").strip()
    if not cur or cur not in mood_set:
        return False, ""

    prev = str(prev_mood or "").strip()
    if prev and prev != cur:
        return True, f"心情 {prev}→{cur}"

    now_score = _score(score)
    old_score = _score(prev_score)
    if now_score is not None and old_score is not None:
        delta = abs(now_score - old_score)
        if delta >= float(delta_threshold):
            return True, f"心情分动了 {delta:.2f}（{old_score:.2f}→{now_score:.2f}）"

    hits = match_hooks(text, hooks)
    if hits:
        return True, f"他提到「{hits[0]}」"

    return False, ""
