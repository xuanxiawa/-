"""轻量状态存储。

- `state.json`：只记日期、开头片段和 tid，不保存日记全文（防重复用）。
- `pending.json`：写完但没发出去的那一篇，等下次补发；发出去就删。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from astrbot.api import logger

MAX_ENTRIES = 90
PENDING_MAX_AGE_HOURS = 36


class DiaryStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.pending_path = path.with_name("pending.json")
        self.runtime_path = path.with_name("runtime.json")
        self.data: dict = {"entries": []}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("entries"), list):
                self.data = loaded
        except Exception as e:
            logger.warning(f"读取日记状态文件失败，将重新开始：{e}")
            self.data = {"entries": []}

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
        except Exception as e:
            logger.warning(f"写入日记状态文件失败：{e}")

    # ---------- 查询 ----------

    def recent_openings(self, n: int) -> list[str]:
        n = max(0, int(n))
        if not n:
            return []
        entries = self.data.get("entries") or []
        return [str(e.get("head") or "") for e in entries[-n:] if e.get("head")]

    def last_entry(self) -> dict | None:
        entries = self.data.get("entries") or []
        return entries[-1] if entries else None

    def today_count(self) -> int:
        today = datetime.now().strftime("%Y-%m-%d")
        return sum(1 for e in (self.data.get("entries") or []) if e.get("date") == today)

    # ---------- 写入 ----------

    def add(
        self,
        text: str,
        *,
        tid: str = "",
        ok: bool = False,
        mode: str = "auto",
        day: str = "",
    ) -> None:
        entries = self.data.setdefault("entries", [])
        head = text.strip().replace("\n", " ")[:60]
        entries.append(
            {
                "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                # day 是「这篇写的是哪天」。0 点后自动写的是昨天那篇，不能记成今天，
                # 否则第二天 0 点会以为昨天没写、又写一遍。
                "date": day or datetime.now().strftime("%Y-%m-%d"),
                "chars": len(text.strip()),
                "head": head,
                "tid": tid,
                "ok": bool(ok),
                "mode": mode,
            }
        )
        if len(entries) > MAX_ENTRIES:
            del entries[: len(entries) - MAX_ENTRIES]
        self.save()

    def last_diary_day(self) -> str:
        """最近一次「成功发出去的日记」写的是哪天（YYYY-MM-DD）；说说不算。"""
        days = [
            str(e.get("date") or "")
            for e in (self.data.get("entries") or [])
            if e.get("ok") and str(e.get("mode") or "") != "moment"
        ]
        days = [d for d in days if d]
        return max(days) if days else ""

    def today_published(self) -> bool:
        """今天是否发过『日记』。

        说说（mode=moment）不算——否则只要白天发过一条碎碎念，
        晚上的晚安日记就会被当成「今天已经发过」而跳过。
        """
        today = datetime.now().strftime("%Y-%m-%d")
        return any(
            e.get("date") == today
            and e.get("ok")
            and str(e.get("mode") or "") != "moment"
            for e in (self.data.get("entries") or [])
        )

    # ---------- 按类型统计（说说用） ----------

    def count_today(self, mode: str) -> int:
        today = datetime.now().strftime("%Y-%m-%d")
        return sum(
            1
            for e in (self.data.get("entries") or [])
            if e.get("date") == today and e.get("mode") == mode and e.get("ok")
        )

    def last_at(self, mode: str) -> float:
        """该类型最近一次的 unix 时间戳；没有返回 0。"""
        stamps: list[float] = []
        for e in self.data.get("entries") or []:
            if e.get("mode") != mode:
                continue
            try:
                stamps.append(
                    datetime.strptime(str(e.get("at")), "%Y-%m-%d %H:%M:%S").timestamp()
                )
            except Exception:
                continue
        return max(stamps) if stamps else 0.0

    # ---------- 运行状态（晚安意图 / 说说队列，重启不丢） ----------

    def load_runtime(self) -> dict:
        if not self.runtime_path.exists():
            return {}
        try:
            payload = json.loads(self.runtime_path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(f"读取运行状态失败，忽略：{e}")
            return {}
        return payload if isinstance(payload, dict) else {}

    def save_runtime(self, payload: dict) -> None:
        try:
            self.runtime_path.parent.mkdir(parents=True, exist_ok=True)
            self.runtime_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except Exception as e:
            logger.warning(f"写入运行状态失败：{e}")

    def clear_runtime(self) -> None:
        try:
            if self.runtime_path.exists():
                self.runtime_path.unlink()
        except Exception as e:
            logger.warning(f"删除运行状态失败：{e}")

    # ---------- 待补发 ----------

    def save_pending(self, text: str, *, mode: str = "auto") -> None:
        """记下一篇没发出去的日记，等下次补发。"""
        try:
            self.pending_path.parent.mkdir(parents=True, exist_ok=True)
            self.pending_path.write_text(
                json.dumps(
                    {
                        "text": text,
                        "mode": mode,
                        "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    },
                    ensure_ascii=False,
                    indent=1,
                ),
                encoding="utf-8",
            )
        except Exception as e:
            logger.warning(f"写入待补发日记失败：{e}")

    def load_pending(self) -> dict | None:
        """读取待补发日记；超过 36 小时视为过期，直接丢弃。"""
        if not self.pending_path.exists():
            return None
        try:
            payload = json.loads(self.pending_path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(f"读取待补发日记失败：{e}")
            self.clear_pending()
            return None

        if not isinstance(payload, dict) or not str(payload.get("text") or "").strip():
            self.clear_pending()
            return None

        try:
            at = datetime.strptime(str(payload.get("at")), "%Y-%m-%d %H:%M:%S")
        except Exception:
            return payload

        age_hours = (datetime.now() - at).total_seconds() / 3600
        if age_hours > PENDING_MAX_AGE_HOURS:
            logger.warning(
                f"[日记] 待补发日记已过期 {age_hours:.1f} 小时，丢弃（{len(str(payload.get('text'))) } 字）"
            )
            self.clear_pending()
            return None
        return payload

    def clear_pending(self) -> None:
        try:
            if self.pending_path.exists():
                self.pending_path.unlink()
        except Exception as e:
            logger.warning(f"删除待补发日记失败：{e}")
