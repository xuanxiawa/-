"""LLM 用量记账：把每次调用（含缓存命中）落到 output/logs/llm-usage.jsonl。

为什么需要它：AstrBot 自带的 `provider_stats` 只在标准 agent 阶段写，
QQ 私聊被 group_chat_plus 接管、说说/日记是插件直接调 provider，
这两条路都不写，dashboard 里的命中率会冻住（2026-11-10 14:00 之后就这样）。
"""

from __future__ import annotations

import sys

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

_TOOLS = r"D:\大肥鱼-data\output\tools"
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)
try:
    import usage as usage_mod  # noqa: E402
except Exception:  # noqa: BLE001
    usage_mod = None


@register("usage", "dafeiyu", "LLM 用量记账：缓存命中率 / token / 费用", "1.0.0")
class UsageLogger(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)

    async def initialize(self) -> None:
        logger.info(
            "[用量] 记账已开：每次 LLM 返回都会记一条（含缓存命中），"
            "文件 output\\logs\\llm-usage.jsonl"
        )

    @filter.on_llm_response()
    async def on_response(self, event: AstrMessageEvent, resp):
        try:
            if usage_mod is None:
                return
            if getattr(resp, "is_chunk", False):
                return
            usage = getattr(resp, "usage", None)
            if usage is None:
                return
            model = ""
            try:
                model = str(getattr(resp, "model", "") or "")
            except Exception:  # noqa: BLE001
                model = ""
            usage_mod.record(
                usage,
                source="chat",
                model=model,
                umo=event.unified_msg_origin if event is not None else "",
            )
        except Exception:  # noqa: BLE001
            logger.debug("[用量] 记一笔失败", exc_info=True)
