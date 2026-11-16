# 还原说明（2026-10-28 15:10 改的心情逻辑）

改动位置：`main.py` 里的 `_update_mood()`，以及新增的 `PRAISE_WORDS` 常量。

要把心情改回旧版（关键词 + 每条消息回落 5%），把现在的 `_update_mood` 整段替换成下面这段、
并删掉 `PRAISE_WORDS = [...]` 那一行即可：

```python
def _update_mood(s: dict, text: str) -> dict:
    low = (text or "").lower()
    score = float(s.get("mood_score") or 0.6)
    if any(w in low for w in ANGRY_WORDS):
        score -= 0.20
    if any(w in low for w in SAD_WORDS):
        score -= 0.08
    if any(w in low for w in HAPPY_WORDS):
        score += 0.10
    if any(w in low for w in EXCITED_WORDS):
        score += 0.12
    if any(w in low for w in BORED_WORDS):
        score -= 0.05
    if any(w in low for w in CLINGY_WORDS):
        score += 0.05
    if any(w in low for w in TIRED_WORDS):
        score -= 0.04
    score += (0.6 - score) * 0.05  # 慢慢回落到基线
    s["mood_score"] = max(0.02, min(1.0, score))
    s["mood"] = _mood_label(s, low)
    return s
```
