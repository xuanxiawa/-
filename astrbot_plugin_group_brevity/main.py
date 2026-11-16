"""群聊里别刷屏：一次回复只发一条。

AstrBot 的分段回复会把「一个气泡一句话」的回复拆成好几条发——私聊里像真人，
群里就是刷屏。这里在发送前做最后一刀（只对群聊、只对模型回复生效）：

- 把所有文字段并成一条：换行和 。！~… 换成逗号，问号保留（所以最多两三句）；
- 超过 MAX_CHARS 就从逗号处截断，补省略号；
- 图片、@、引用这些非文字段保持原位，不动。

规矩同时写进了人格（「群里例外」）和 group_chat_plus 的 reply_ai_extra_prompt；
这层只是兜底，模型没照做的时候也不会一次发四五条。
"""

from __future__ import annotations

import re

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, register

MAX_CHARS = 90
# 这些本来会被分段回复切开，先换成逗号，让整段留在一条里
_PUNCT = re.compile(r"[\n\r。！!~～…]+")


def _is_text(comp) -> bool:
    return isinstance(comp, Plain) and isinstance(getattr(comp, "text", None), str)


@register(
    "group_brevity",
    "dafeiyu",
    "群聊里把一次回复并成一条，最多两三句，别刷屏",
    "1.0.0",
)
class GroupBrevity(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)

    @filter.on_decorating_result(priority=-900)
    async def merge_reply(self, event: AstrMessageEvent):
        try:
            # AstrMessageEvent 只有 get_group_id()，没有 is_group_message()
            # （2026-11-07 修：原来这里调错方法，每条群消息都 AttributeError，
            #   只留一行“合并失败”，等于这层兜底从来没生效过）
            if not event.get_group_id():
                return
            res = event.get_result()
            if res is None or not res.chain:
                return
            try:
                if not res.is_llm_result():
                    return
            except Exception:  # noqa: BLE001
                pass

            texts = [c.text.strip() for c in res.chain if _is_text(c) and c.text.strip()]
            if not texts:
                return

            merged = "，".join(texts)
            merged = _PUNCT.sub("，", merged)
            merged = re.sub(r"[，,]{2,}", "，", merged).strip("，, ")
            merged = re.sub(r"，\s*([？?])", r"\1", merged)
            if len(merged) > MAX_CHARS:
                cut = merged[:MAX_CHARS]
                pos = max(cut.rfind("，"), cut.rfind(","))
                if pos >= 30:
                    cut = cut[:pos]
                merged = cut.rstrip("，, ") + "…"
            if not merged:
                return

            new_chain: list = []
            placed = False
            for comp in res.chain:
                if _is_text(comp) and comp.text.strip():
                    if not placed:
                        new_chain.append(Plain(merged))
                        placed = True
                    continue
                new_chain.append(comp)
            if not placed:
                return

            res.chain = new_chain
            logger.info(
                f"group_brevity: 群聊回复 {len(texts)} 段 "
                f"{sum(len(t) for t in texts)} 字 → 1 条 {len(merged)} 字"
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"group_brevity: 合并失败：{type(e).__name__}: {e}")
