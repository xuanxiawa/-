"""外部程序 → QQ 通知桥。

计划任务/脚本把一句话写进 D:\\AstrBot\\agent-notify\\*.txt，本插件轮询后
用 context.send_message 发到主人私聊。

文件格式：
  纯文本  → 原样发送
  JSON    → {"text": "...", "umo": "..."}（umo 省略时用 heart 记住的私聊 umo）

发送成功删除；失败改名 .failed，不无限重试。日志：D:\\AstrBot\\agent-notify.log

来源：2026-11-22 大扫除需要「清理报告推 QQ」，现无对应能力，按 watchdog 的
后台循环模式新写一个独立插件，不动任何现有插件。
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import time

from astrbot.api import logger
from astrbot.api.event import filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, register
from astrbot.core.message.message_event_result import MessageChain

_QUEUE = r"D:\AstrBot\agent-notify"
_UMO_FALLBACK = r"D:\AstrBot\bot\data\plugin_data\heart\umo.txt"
_LOG = r"D:\AstrBot\agent-notify.log"


def _log(msg: str) -> None:
    try:
        with io.open(_LOG, "a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:  # noqa: BLE001
        pass


def _default_umo() -> str:
    try:
        with io.open(_UMO_FALLBACK, encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:  # noqa: BLE001
        return ""


@register("agent_notify", "dafeiyu", "外部程序 → QQ 通知桥", "1.0.0")
class AgentNotify(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self.config = config or {}
        self._bg: list = []

    def _keep_bg(self, coro, name: str):
        """后台循环存强引用，否则 asyncio 可能在 sleep 中途 GC（坑 42）。"""
        task = asyncio.create_task(coro)
        self._bg.append(task)

        def _done(t):
            if not t.cancelled():
                exc = t.exception()
                if exc:
                    logger.warning("%s 后台任务异常退出：%r", name, exc)

        task.add_done_callback(_done)
        return task

    def _cancel_bg(self) -> None:
        for task in getattr(self, "_bg", []):
            if not task.done():
                task.cancel()
        getattr(self, "_bg", []).clear()

    @filter.on_plugin_unloaded()
    async def _unloaded(self, **kwargs):
        self._cancel_bg()

    @filter.on_astrbot_loaded()
    async def start(self):
        try:
            self._cancel_bg()
            os.makedirs(_QUEUE, exist_ok=True)
            self._keep_bg(self._loop(), "agent_notify 桥")
        except Exception:  # noqa: BLE001
            logger.exception("agent_notify start failed")

    async def _loop(self):
        await asyncio.sleep(20)
        _log("agent_notify started")
        while True:
            try:
                await asyncio.sleep(5)
                await self._drain()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.debug("agent_notify loop error", exc_info=True)

    async def _drain(self):
        if not os.path.isdir(_QUEUE):
            return
        for name in sorted(os.listdir(_QUEUE)):
            if not name.lower().endswith(".txt"):
                continue
            path = os.path.join(_QUEUE, name)
            try:
                with io.open(path, encoding="utf-8") as fh:
                    raw = fh.read().strip()
            except OSError:
                continue
            if not raw:
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue

            text, umo = raw, ""
            if raw.startswith("{"):
                try:
                    j = json.loads(raw)
                    text = str(j.get("text") or "")
                    umo = str(j.get("umo") or "")
                except Exception:  # noqa: BLE001
                    pass
            if not umo:
                umo = _default_umo()
            if not text:
                self._fail(path, "内容为空")
                continue
            if not umo:
                self._fail(path, "没有 umo（主人还没在私聊里说过话）")
                continue
            try:
                await self.context.send_message(
                    session=umo, message_chain=MessageChain([Plain(text)])
                )
            except Exception as exc:  # noqa: BLE001
                self._fail(path, f"发送失败: {exc!r}")
                continue
            try:
                os.remove(path)
            except OSError:
                pass
            _log(f"已发送 {name} -> {text[:60]}")

    def _fail(self, path: str, reason: str) -> None:
        _log(f"{os.path.basename(path)} {reason}")
        try:
            os.replace(path, path + ".failed")
        except OSError:
            pass