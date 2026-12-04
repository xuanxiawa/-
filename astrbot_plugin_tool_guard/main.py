"""工具面守卫（B3 / C-1）：请求期默认拒绝 + 越界审计。

做法：在 `@filter.on_llm_request` 里按 `output/tools/tool-allowlist.json`
过滤 `req.func_tool`——模型看不到工具，就不会调。不改 AstrBot core。

为什么不用 `on_using_llm_tool` 拦：
它是通知型钩子（astr_agent_hooks.py:43 → tool_loop_agent_runner.py:1279），
`call_event_hook` 的返回值被调用方忽略，连 `stop_event()` 也拦不住执行，
所以它只用来记录「越界调用」（万一被别的路径绕过）。

规则（与 allowlist 的 note 一致）：
- QQ 私聊 + sender == admins_id → safe_readonly ∪ owner_only
- 其余 QQ 会话（群聊 / 非主人私聊）→ safe_readonly
- 非 QQ 平台（WebUI 等主人自己的控制台）→ safe_readonly ∪ owner_only
- deny 组任何会话都不给
- 不在三组里的（新装插件工具）一律拒绝；allowlist 读不到时全拒（fail-closed）

审计：`output/logs/tool-guard.jsonl`，只在真的移除了工具时写，同会话同集合 60 秒去重。
allowlist 改完即生效（按 mtime 重读），不用重启。
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register

PLATFORM_ID = "qq_dafeiyu"

_DEFAULT_ALLOWLIST = Path(r"D:\大肥鱼-data\output\tools\tool-allowlist.json")
_DEFAULT_AUDIT = Path(r"D:\大肥鱼-data\output\logs\tool-guard.jsonl")
_OWNER_TTL = 300.0
# 审计日志按大小轮转（2026-12-04 收尾）：单文件 5 MB，保留 .1 ~ .3 三份。
# 不按天切，避免依赖日期格式；文件名始终是 tool-guard.jsonl。
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_KEEP = 3


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


@register(
    "tool_guard",
    "dafeiyu",
    "工具面守卫：群聊/非主人会话只给只读白名单工具，拒绝写审计日志",
    "1.0.0",
)
class ToolGuard(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        cfg = config or {}
        self.allowlist_path = Path(
            str(cfg.get("allowlist_path") or os.environ.get("TOOL_GUARD_ALLOWLIST") or _DEFAULT_ALLOWLIST)
        )
        self.audit_path = Path(
            str(cfg.get("audit_path") or os.environ.get("TOOL_GUARD_AUDIT") or _DEFAULT_AUDIT)
        )
        self._cache_mtime: float = -1.0
        self._cache: dict[str, Any] | None = None
        self._owner_ts: float = 0.0
        self._owner_ids: set[str] = set()
        self._last_audit: dict[tuple, float] = {}
        self._last_err_ts: float = 0.0
        self._rotate_err_ts: float = 0.0
        self._load_warned = False

    # ---------- allowlist ----------

    def _load_allowlist(self) -> dict[str, Any] | None:
        """按 mtime 缓存读取；任何异常返回 None（调用方 fail-closed）。"""
        try:
            mtime = self.allowlist_path.stat().st_mtime
        except OSError as e:
            self._warn_slow(f"tool_guard: allowlist 不存在/不可读：{self.allowlist_path}（{e}）")
            return None
        if mtime == self._cache_mtime and self._cache is not None:
            return self._cache
        try:
            raw = json.loads(self.allowlist_path.read_text(encoding="utf-8"))
            groups = {
                "safe_readonly": set(raw.get("safe_readonly") or []),
                "owner_only": set(raw.get("owner_only") or []),
                "deny": set(raw.get("deny") or []),
            }
            if not groups["safe_readonly"]:
                self._warn_slow("tool_guard: allowlist safe_readonly 为空，全部工具都会被拒")
            self._cache_mtime = mtime
            self._cache = groups
            self._load_warned = False
            logger.info(
                "tool_guard: allowlist 已载入 "
                f"(safe={len(groups['safe_readonly'])} owner={len(groups['owner_only'])} deny={len(groups['deny'])})"
            )
            return groups
        except Exception as e:  # noqa: BLE001
            self._warn_slow(f"tool_guard: allowlist 解析失败，按 fail-closed 全拒：{e}")
            return None

    def _warn_slow(self, msg: str) -> None:
        """错误日志 5 分钟最多一条，防止每轮刷屏。"""
        now = time.time()
        if now - self._last_err_ts >= 300:
            self._last_err_ts = now
            logger.error(msg)

    # ---------- 身份 ----------

    def _owner_ids_cached(self) -> set[str]:
        now = time.time()
        if now - self._owner_ts < _OWNER_TTL and self._owner_ids:
            return self._owner_ids
        ids: set[str] = set()
        try:
            cfg = self.context.get_config()
            for a in cfg.get("admins_id") or []:
                s = str(a).strip()
                if s.isdigit():
                    ids.add(s)
        except Exception:  # noqa: BLE001
            logger.debug("tool_guard: 读 admins_id 失败", exc_info=True)
        self._owner_ids = ids
        self._owner_ts = now
        return ids

    def _allowed(self, event: AstrMessageEvent, groups: dict[str, Any]) -> tuple[set[str], str]:
        """返回 (允许的工具名集合, 判定原因)。"""
        safe: set[str] = groups["safe_readonly"]
        owner: set[str] = groups["owner_only"]
        deny: set[str] = groups["deny"]

        platform = ""
        try:
            platform = event.get_platform_id() or ""
        except Exception:  # noqa: BLE001
            pass

        if platform != PLATFORM_ID:
            return (safe | owner) - deny, "non_qq_platform"

        try:
            is_private = bool(event.is_private_chat())
        except Exception:  # noqa: BLE001
            is_private = False
        sender = ""
        try:
            sender = str(event.get_sender_id() or "")
        except Exception:  # noqa: BLE001
            pass

        if is_private and sender in self._owner_ids_cached():
            return (safe | owner) - deny, "owner_private"
        return safe - deny, "non_owner"

    # ---------- 审计 ----------

    def _audit(
        self,
        event: AstrMessageEvent,
        removed: list[str],
        reason: str,
        kept: int,
    ) -> None:
        if not removed:
            return
        try:
            umo = str(event.unified_msg_origin or "")
        except Exception:  # noqa: BLE001
            umo = ""
        key = (umo, reason, tuple(sorted(removed)))
        now = time.time()
        if now - self._last_audit.get(key, 0.0) < 60:
            return
        self._last_audit[key] = now
        if len(self._last_audit) > 500:
            self._last_audit.clear()

        rec = {
            "ts": _now_iso(),
            "kind": "filter" if reason != "bypass_detected" else "bypass",
            "umo": umo,
            "sender": self._safe(event, "get_sender_id"),
            "platform": self._safe(event, "get_platform_id"),
            "private": self._private(event),
            "owner": reason in ("owner_private", "non_qq_platform"),
            "removed": sorted(removed),
            "kept": kept,
            "reason": reason,
        }
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_audit_log()
            with self.audit_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            logger.debug("tool_guard: 写审计日志失败", exc_info=True)

    def _rotate_audit_log(self) -> None:
        """按大小轮转审计日志：tool-guard.jsonl → .1 → .2 → .3，最旧一份删除。

        轮转失败不影响审计主流程：只 warning（5 分钟最多一次），写入继续。
        """
        try:
            p = self.audit_path
            if not p.exists():
                return
            try:
                size = p.stat().st_size
            except OSError:
                return
            if size < LOG_MAX_BYTES:
                return
            # 超过保留份数的最旧那份先删
            oldest = p.with_name(p.name + f".{LOG_KEEP}")
            if oldest.exists():
                try:
                    oldest.unlink()
                except OSError as e:
                    logger.warning(f"tool_guard: 删除最旧审计日志失败（不影响轮转）：{oldest}（{e}）")
            # 依次后移：.2→.3、.1→.2，当前→.1
            for i in range(LOG_KEEP - 1, 0, -1):
                src = p.with_name(p.name + f".{i}")
                if src.exists():
                    src.replace(p.with_name(p.name + f".{i + 1}"))
            p.replace(p.with_name(p.name + ".1"))
            logger.info(f"tool_guard: 审计日志已轮转（原 {size} 字节 → {p.name}.1）")
        except Exception as e:  # noqa: BLE001
            now = time.time()
            if now - self._rotate_err_ts >= 300:
                self._rotate_err_ts = now
                logger.warning(f"tool_guard: 审计日志轮转失败（不影响审计写入）：{e}")

    @staticmethod
    def _safe(event: AstrMessageEvent, method: str) -> str:
        try:
            return str(getattr(event, method)() or "")
        except Exception:  # noqa: BLE001
            return ""

    @classmethod
    def _private(cls, event: AstrMessageEvent) -> bool:
        try:
            return bool(event.is_private_chat())
        except Exception:  # noqa: BLE001
            return False

    # ---------- 钩子 ----------

    @filter.on_llm_request(priority=-100)
    async def guard(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """请求前把不允许的工具从 schema 里摘掉（默认拒绝）。"""
        try:
            toolset = getattr(req, "func_tool", None)
            if toolset is None:
                return
            groups = self._load_allowlist()
            if groups is None:
                removed = [t.name for t in list(toolset.tools)]
                for name in removed:
                    toolset.remove_tool(name)
                self._audit(event, removed, "allowlist_unreadable", 0)
                return

            allowed, reason = self._allowed(event, groups)
            total = len(toolset.tools)
            removed: list[str] = []
            for tool in list(toolset.tools):
                name = getattr(tool, "name", "")
                if name and name not in allowed:
                    removed.append(name)
                    toolset.remove_tool(name)
            if removed:
                self._audit(event, removed, reason, total - len(removed))
                logger.info(
                    f"tool_guard: {reason} 移除 {len(removed)} 个工具 → {', '.join(sorted(removed))}"
                )
        except Exception:  # noqa: BLE001
            logger.error("tool_guard: on_llm_request 过滤失败", exc_info=True)

    @filter.on_using_llm_tool()
    async def on_tool(self, event: AstrMessageEvent, tool: Any, tool_args: dict | None) -> None:
        """防御纵深：请求期已摘掉的工具若仍被执行，记 bypass（拦不住，只能留痕）。"""
        try:
            groups = self._load_allowlist()
            if groups is None:
                allowed: set[str] = set()
                reason = "allowlist_unreadable"
            else:
                allowed, reason = self._allowed(event, groups)
            name = getattr(tool, "name", "")
            if name and name not in allowed:
                self._audit(event, [name], f"bypass_detected:{reason}", len(allowed))
                logger.warning(f"tool_guard: 越界工具被执行 {name}（{reason}）")
        except Exception:  # noqa: BLE001
            logger.debug("tool_guard: on_using_llm_tool 审计失败", exc_info=True)
