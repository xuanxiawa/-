"""定时兜底：按 cron 表达式在指定时区触发 `daily_job`。

为什么需要
----------
晚安触发是主路径（主人说「晚安」才写日记）。定时只是兜底：万一晚上没聊到，
到了 cron 时间如果今天还没写，就自动补一篇。

约定
----
- `publish_cron` 留空 = 关闭（默认，因为电脑 23:00 关机，定时多半跑不到）。
- 支持 5 段（分 时 日 月 周）和 6 段（秒 分 时 日 月 周）两种写法。
- 每次触发时间在 ±`publish_offset` 秒内随机浮动，避免每天同一秒。

实现说明
--------
2026-11-06 更新事故后源码丢失，这里按 main.py 的调用契约重建：
`DiaryScheduler(cron, offset, tz, job)` + `.enabled` / `.start()` / `.shutdown()` /
`.next_run_time()`。
"""
from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

try:
    from zoneinfo import ZoneInfo
except Exception:  # noqa: BLE001
    ZoneInfo = None  # type: ignore


def _parse_field(expr: str, lo: int, hi: int) -> set[int]:
    """解析一段 cron 字段：支持 *、*/n、a-b、a-b/n、列表。"""
    values: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            step = max(1, int(step_s))
        if part in ("*", "?"):
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            start, end = int(a), int(b)
        else:
            start = end = int(part)
        for v in range(start, end + 1, step):
            if lo <= v <= hi:
                values.add(v)
    return values


class DiaryScheduler:
    def __init__(self, cron: str, offset_seconds: int, tz: Any, job: Callable[[], Any]):
        self.cron = (cron or "").strip()
        self.offset = max(0, int(offset_seconds or 0))
        self.tz = tz
        self.job = job
        self._task: Optional[asyncio.Task] = None
        self._fields: Optional[tuple[set[int], ...]] = None
        if self.cron:
            try:
                self._fields = self._compile(self.cron)
            except Exception:  # noqa: BLE001
                self._fields = None
                self.cron = ""

    # ---------------- cron ----------------
    @staticmethod
    def _compile(cron: str) -> tuple[set[int], set[int], set[int], set[int], set[int], set[int]]:
        parts = cron.split()
        if len(parts) == 5:
            sec, minute, hour, dom, month, dow = "0", *parts
        elif len(parts) == 6:
            sec, minute, hour, dom, month, dow = parts
        else:
            raise ValueError(f"cron 段数不对：{cron}")
        return (
            _parse_field(sec, 0, 59),
            _parse_field(minute, 0, 59),
            _parse_field(hour, 0, 23),
            _parse_field(dom, 1, 31),
            _parse_field(month, 1, 12),
            _parse_field(dow, 0, 6),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.cron) and self._fields is not None

    def next_run_time(self, now: Optional[datetime] = None) -> Optional[datetime]:
        if not self.enabled:
            return None
        secs, minutes, hours, doms, months, dows = self._fields  # type: ignore[misc]
        cur = (now or datetime.now(self.tz)).astimezone(self.tz).replace(microsecond=0)
        # 按分钟扫，命中后再取当天这个分钟里最小的秒；最多往后找 400 天
        probe = cur.replace(second=0)
        for _ in range(400 * 24 * 60):
            if (
                probe.month in months
                and probe.day in doms
                and (probe.weekday() + 1) % 7 in dows
                and probe.hour in hours
                and probe.minute in minutes
            ):
                for s in sorted(secs):
                    cand = probe.replace(second=s)
                    if cand >= cur:
                        return cand
            probe += timedelta(minutes=1)
        return None

    # ---------------- 生命周期 ----------------
    def start(self) -> None:
        if not self.enabled:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._task = loop.create_task(self._loop(), name="diary-scheduler")

    def shutdown(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    async def _loop(self) -> None:
        while True:
            nxt = self.next_run_time()
            if nxt is None:
                return
            jitter = random.randint(-self.offset, self.offset) if self.offset else 0
            fire_at = nxt + timedelta(seconds=jitter)
            delay = max(1.0, (fire_at - datetime.now(self.tz)).total_seconds())
            await asyncio.sleep(delay)
            try:
                res = self.job()
                if asyncio.iscoroutine(res):
                    await res
            except Exception:  # noqa: BLE001
                import logging

                logging.getLogger(__name__).warning("日记定时兜底执行失败", exc_info=True)
