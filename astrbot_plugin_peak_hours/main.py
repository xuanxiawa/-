"""峰谷调光器：token 高峰时段，降低群里主动接话的概率。

为什么
------
群聊增强（astrbot_plugin_group_chat_plus）默认 `initial_probability = 0.9`：
群里每来一条普通消息，九成会先进\"读空气\"决策 AI，再决定回不回。
DeepSeek 从 2026-08 起按峰谷计价：工作日 9:00-12:00、14:00-18:00 是峰价
（约为闲时的 2 倍），其余时间和周末全天是闲时。

这个插件不碰消息链，只在时钟跨进/跨出峰段时，改群聊增强实例上的两个开关：
- `initial_probability`：峰时 0.18，闲时还原成插件配置里的原值
- `frequency_adjuster_enabled`：峰时暂停（它每 3 分钟自己调一次 LLM，
  还会把概率往回调），闲时恢复

@、关键词（\"风铃\"）本来就绕过概率闸门；私聊走另一套流程，也不受影响。

\"被回复\"要单独补
----------------
群聊增强的 `is_at_message` 只认 At 组件，不认 Reply 组件。有人引用她的话时，
消息仍会按 0.18 的概率被筛掉。所以峰时给实例的 `_check_probability` 套一层：
`Reply.sender_id == 自己` 就直接放行；退出峰段时把这层摘掉。

回滚
----
- `/峰谷 off`：立刻还原并停用（本次运行内）
- 停用插件 / 重启 AstrBot：`terminate` 会还原概率和频率调整器
- 面板把 `dry_run` 打开：只观察不生效
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Reply
from astrbot.api.star import Context, Star, register

TARGET_PLUGIN = "astrbot_plugin_group_chat_plus"

DEFAULTS: dict[str, Any] = {
    "peak_windows": "09:00-12:00,14:00-18:00",
    "weekdays_only": True,
    "peak_probability": 0.18,
    "disable_frequency_adjuster": True,
    "cap_boosts": True,
    "always_reply_when_quoted": True,
    "skip_dates": "",
    "tick_seconds": 30,
    "dry_run": False,
}


# ---------------------------------------------------------------- 小工具


def _as_bool(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on", "开", "是")


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def parse_hhmm(text: str) -> int:
    """'9:05' / '09：05' → 一天中的分钟数。"""
    s = str(text).strip().replace("：", ":")
    parts = s.split(":")
    if len(parts) == 1:
        hour, minute = parts[0], "0"
    else:
        hour, minute = parts[0], parts[1]
    h, m = int(hour), int(minute)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"时间超出范围: {text}")
    return h * 60 + m


def parse_windows(text: Any) -> list[tuple[int, int]]:
    """'09:00-12:00,14:00-18:00' → [(540, 720), (840, 1080)]。"""
    raw = str(text or "")
    for sep in ("；", ";", "，", "、"):
        raw = raw.replace(sep, ",")
    for dash in ("－", "—", "–", "~", "～"):
        raw = raw.replace(dash, "-")
    for dash in ("－", "—", "–", "~", "～"):
        raw = raw.replace(dash, "-")
    windows: list[tuple[int, int]] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" not in part:
            logger.warning(f"[peak_hours] 时间段格式不对，跳过: {part}")
            continue
        try:
            start_text, end_text = part.split("-", 1)
            start, end = parse_hhmm(start_text), parse_hhmm(end_text)
        except (ValueError, TypeError) as exc:
            logger.warning(f"[peak_hours] 时间段解析失败，跳过: {part}（{exc}）")
            continue
        if start == end:
            logger.warning(f"[peak_hours] 起止时间相同，跳过: {part}")
            continue
        windows.append((start, end))
    return windows


def in_window(minutes: int, start: int, end: int) -> bool:
    if start < end:
        return start <= minutes < end
    # 跨天，例如 23:00-02:00
    return minutes >= start or minutes < end


def is_peak_time(
    now: datetime,
    windows: list[tuple[int, int]],
    weekdays_only: bool,
    skip_dates: set[str],
) -> bool:
    if not windows:
        return False
    if skip_dates and now.strftime("%Y-%m-%d") in skip_dates:
        return False
    if weekdays_only and now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return any(in_window(minutes, start, end) for start, end in windows)


def next_switch(
    now: datetime,
    windows: list[tuple[int, int]],
    weekdays_only: bool,
    skip_dates: set[str],
    lookahead_days: int = 8,
) -> tuple[datetime, str] | None:
    """下一次峰/闲切换的时间，给 /峰谷 显示用。"""
    if not windows:
        return None
    current = is_peak_time(now, windows, weekdays_only, skip_dates)
    probe = now.replace(second=0, microsecond=0)
    for _ in range(lookahead_days * 24 * 60):
        probe += timedelta(minutes=1)
        if is_peak_time(probe, windows, weekdays_only, skip_dates) != current:
            return probe, ("off" if current else "peak")
    return None


def _resolve_data_dir() -> Path:
    """优先用 AstrBot 自己的 plugin_data；跑在别的 cwd 时退回固定路径。"""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

        candidate = Path(get_astrbot_plugin_data_path())
        # 真实运行目录下应该有 heart（其他插件在用）；没有说明 cwd 不对
        if (candidate / "heart").is_dir():
            return candidate / "peak_hours"
    except Exception:  # noqa: BLE001
        pass
    return Path(r"D:\AstrBot\bot\data\plugin_data\peak_hours")


def _windows_text(windows: list[tuple[int, int]]) -> str:
    def fmt(m: int) -> str:
        return f"{m // 60:02d}:{m % 60:02d}"

    return "、".join(f"{fmt(s)}-{fmt(e)}" for s, e in windows) or "（未配置）"


# ---------------------------------------------------------------- 插件


@register(
    "peak_hours",
    "dafeiyu",
    "token 高峰时段降低群聊主动接话概率；@、引用回复、关键词照常，私聊不动",
    "1.0.1",
)
class PeakHours(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        cfg = config or {}

        self.windows = parse_windows(cfg.get("peak_windows", DEFAULTS["peak_windows"]))
        self.weekdays_only = _as_bool(cfg.get("weekdays_only"), True)
        self.peak_probability = _clamp01(
            _as_float(cfg.get("peak_probability"), DEFAULTS["peak_probability"])
        )
        self.disable_freq = _as_bool(cfg.get("disable_frequency_adjuster"), True)
        self.cap_boosts = _as_bool(cfg.get("cap_boosts"), True)
        self.quote_guard_on = _as_bool(cfg.get("always_reply_when_quoted"), True)
        self.skip_dates = {
            d.strip()
            for d in str(cfg.get("skip_dates") or "").replace("，", ",").split(",")
            if d.strip()
        }
        self.tick_seconds = max(10, _as_int(cfg.get("tick_seconds"), 30))
        self.dry_run = _as_bool(cfg.get("dry_run"), False)

        self._task: asyncio.Task | None = None
        self._enabled = True           # /峰谷 on|off
        self._phase: str | None = None  # "peak" / "off"
        self._attached: Any = None      # 当前群聊增强实例
        self._baseline_instance: Any = None
        self._baseline_data: dict[str, Any] | None = None
        self._guard_instance: Any = None
        self._guard_original: Any = None
        self._guard_patched: Any = None
        self._quote_forces = 0
        self._missing_logged = False
        self._warned_missing: set[str] = set()
        self._guard_warned = False
        self._last_error_log = 0.0
        self._data_dir = _resolve_data_dir()

    # ------------------------------------------------ 生命周期

    async def initialize(self) -> None:
        if not self.windows:
            logger.warning("[peak_hours] 没有可用的高峰时间段，插件不会改任何东西")
        logger.info(
            "[peak_hours] 已加载：峰段 %s%s；峰时概率 %.2f；频率调整器 %s；概率封顶 %s；dry_run=%s",
            _windows_text(self.windows),
            "（仅工作日）" if self.weekdays_only else "",
            self.peak_probability,
            "峰时暂停" if self.disable_freq else "不动",
            "开" if self.cap_boosts else "关",
            self.dry_run,
        )
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="peak_hours")

    async def terminate(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                logger.debug("[peak_hours] 停止循环时出错", exc_info=True)
        self._restore(self._attached)

    # ------------------------------------------------ 主循环

    async def _loop(self) -> None:
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                now = time.time()
                if now - self._last_error_log > 300:
                    self._last_error_log = now
                    logger.exception("[peak_hours] 检查失败，稍后重试")
            # 还没接上群聊增强时加快重试，避免启动顺序导致峰段前几分钟空转
            delay = self.tick_seconds if self._attached is not None else 5
            await asyncio.sleep(delay)

    def _now(self) -> datetime:
        return datetime.now()

    def _find_gcp(self) -> Any:
        try:
            metadata = self.context.get_registered_star(TARGET_PLUGIN)
        except Exception:  # noqa: BLE001
            return None
        if metadata is None or not getattr(metadata, "activated", True):
            return None
        instance = getattr(metadata, "star_cls", None)
        if instance is None or isinstance(instance, type):
            return None
        return instance

    async def _tick(self) -> None:
        instance = self._find_gcp()
        if instance is None:
            if not self._missing_logged:
                self._missing_logged = True
                logger.info("[peak_hours] 还没找到群聊增强，先待机")
            return
        if self._missing_logged:
            self._missing_logged = False

        if instance is not self._attached:
            self._remove_guard(self._attached)
            self._attached = instance
            self._phase = None
            logger.info(
                "[peak_hours] 已接上群聊增强（当前概率 %.2f）",
                _as_float(getattr(instance, "initial_probability", -1.0), -1.0),
            )

        now = self._now()
        peak = self._enabled and is_peak_time(
            now, self.windows, self.weekdays_only, self.skip_dates
        )
        want = "peak" if peak else "off"

        if want == self._phase:
            # 峰段里每 30 秒重设一次：万一 gcp 被重载 / 配置被改，能自愈。
            # 空跑态下则反向还原，避免从"生效"切到"空跑"时把 0.18 留在场上。
            if want == "peak":
                if self.dry_run:
                    self._apply_off_attrs(instance)
                else:
                    self._apply_peak_attrs(instance)
            return

        if want == "peak":
            self._enter_peak(instance, now)
        else:
            self._leave_peak(instance, now)

    # ------------------------------------------------ 生效 / 还原

    def _baseline_for(self, instance: Any) -> dict[str, Any]:
        """记下群聊增强原本的样子。优先信插件配置，配置里没有才读实例。"""
        if instance is self._baseline_instance and self._baseline_data is not None:
            return self._baseline_data

        cfg: dict[str, Any] = {}
        try:
            metadata = self.context.get_registered_star(TARGET_PLUGIN)
            cfg = getattr(metadata, "config", None) or {}
        except Exception:  # noqa: BLE001
            cfg = {}

        def pick(name: str, live: Any) -> Any:
            if name in cfg:
                return cfg.get(name)
            return getattr(instance, name, live)

        prob = _clamp01(_as_float(pick("initial_probability", 0.9), 0.9))
        freq = _as_bool(pick("enable_frequency_adjuster", True), True)
        hard = _as_bool(pick("enable_probability_hard_limit", False), False)
        hard_min = _clamp01(_as_float(pick("probability_min_limit", 0.05), 0.05))
        hard_max = _clamp01(_as_float(pick("probability_max_limit", 0.8), 0.8))

        self._baseline_instance = instance
        self._baseline_data = {
            "prob": prob,
            "freq": freq,
            "hard": hard,
            "hard_min": hard_min,
            "hard_max": hard_max,
        }
        return self._baseline_data

    def _set_attr(self, instance: Any, name: str, value: Any) -> bool:
        if not hasattr(instance, name):
            if name not in self._warned_missing:
                self._warned_missing.add(name)
                logger.warning("[peak_hours] 群聊增强没有属性 %s，跳过", name)
            return False
        try:
            if getattr(instance, name) != value:
                setattr(instance, name, value)
            return True
        except Exception:  # noqa: BLE001
            logger.warning("[peak_hours] 设置 %s 失败", name, exc_info=True)
            return False

    def _apply_peak_attrs(self, instance: Any) -> None:
        base = self._baseline_for(instance)
        self._set_attr(instance, "initial_probability", self.peak_probability)
        if self.disable_freq:
            self._set_attr(instance, "frequency_adjuster_enabled", False)

        # 群聊增强在"回复后"会把概率抬到 after_reply_probability（0.7，180 秒），
        # 兴趣话题再 +0.35。只改 initial_probability 会被这些加成顶回去，
        # 所以峰时给它一个最终概率的硬上限，把所有加成一起压住。
        # @ / 引用 / 关键词都不走 _check_probability，不受这个上限影响。
        if self.cap_boosts:
            cap = self.peak_probability
            floor = 0.0
            if base["hard"]:
                cap = min(cap, base["hard_max"])
                floor = min(base["hard_min"], cap)
            self._set_attr(instance, "enable_probability_hard_limit", True)
            self._set_attr(instance, "probability_min_limit", floor)
            self._set_attr(instance, "probability_max_limit", cap)

        if self.quote_guard_on:
            self._install_guard(instance)
        else:
            self._remove_guard(instance)

    def _apply_off_attrs(self, instance: Any) -> None:
        base = self._baseline_for(instance)
        self._set_attr(instance, "initial_probability", base["prob"])
        if self.disable_freq:
            self._set_attr(instance, "frequency_adjuster_enabled", base["freq"])
        if self.cap_boosts:
            self._set_attr(instance, "enable_probability_hard_limit", base["hard"])
            self._set_attr(instance, "probability_min_limit", base["hard_min"])
            self._set_attr(instance, "probability_max_limit", base["hard_max"])
        self._remove_guard(instance)

    def _enter_peak(self, instance: Any, now: datetime) -> None:
        base = self._baseline_for(instance)
        self._phase = "peak"
        if not self.dry_run:
            self._apply_peak_attrs(instance)
        self._audit(
            {
                "ev": "peak",
                "prob": self.peak_probability,
                "base": base["prob"],
                "dry_run": self.dry_run,
            }
        )
        logger.info(
            "[peak_hours] 进入高峰 %s：群聊概率 %.2f → %.2f%s",
            now.strftime("%m-%d %H:%M"),
            base["prob"],
            self.peak_probability,
            "（空跑，未生效）" if self.dry_run else "",
        )

    def _leave_peak(self, instance: Any, now: datetime) -> None:
        was = self._phase
        self._phase = "off"
        base = self._baseline_for(instance)
        # 真的从峰段退出来时一定要还原（哪怕中途切了空跑，之前也可能已经生效过）；
        # 启动兜底时若本来就是空跑，则不动用户的设置。
        if was == "peak" or not self.dry_run:
            self._apply_off_attrs(instance)

        if was == "peak":
            self._audit(
                {
                    "ev": "off",
                    "prob": base["prob"],
                    "dry_run": self.dry_run,
                }
            )
            logger.info(
                "[peak_hours] 离开高峰 %s：群聊概率还原为 %.2f%s",
                now.strftime("%m-%d %H:%M"),
                base["prob"],
                "（空跑，未生效）" if self.dry_run else "",
            )
        else:
            # 启动时兜底：上一次进程可能是在峰段被直接关掉的
            logger.debug("[peak_hours] 启动兜底：概率按基线 %.2f 还原", base["prob"])

    def _restore(self, instance: Any) -> None:
        if instance is None:
            return
        try:
            self._apply_off_attrs(instance)
            logger.info("[peak_hours] 已还原群聊增强的概率、上限与频率调整器")
        except Exception:  # noqa: BLE001
            logger.warning("[peak_hours] 还原失败", exc_info=True)

    # ------------------------------------------------ 引用回复保护

    def _install_guard(self, instance: Any) -> None:
        if self._guard_instance is instance and self._guard_patched is not None:
            return
        if self._guard_instance is not None and self._guard_instance is not instance:
            self._remove_guard(self._guard_instance)
        original = getattr(instance, "_check_probability", None)
        if not callable(original):
            if not self._guard_warned:
                self._guard_warned = True
                logger.warning(
                    "[peak_hours] 群聊增强没有 _check_probability，引用回复保护没装上；"
                    "高峰时引用她的话也可能被概率筛掉"
                )
            return

        plugin = self

        async def patched(*args: Any, **kwargs: Any) -> Any:
            try:
                event = kwargs.get("event")
                if event is None:
                    # 不硬绑 AstrMessageEvent 类型：谁有这两个方法就当事件用，
                    # 群聊增强换适配器/换版本时也不会因为 isinstance 失败而失效
                    for arg in args:
                        if hasattr(arg, "get_group_id") and hasattr(
                            arg, "get_self_id"
                        ):
                            event = arg
                            break
                if event is not None and plugin._is_reply_to_bot(event):
                    plugin._quote_forces += 1
                    logger.debug("[peak_hours] 引用回复，直接放行")
                    return True
            except Exception:  # noqa: BLE001
                logger.debug("[peak_hours] 引用检测出错，交回原逻辑", exc_info=True)
            return await original(*args, **kwargs)

        try:
            instance._check_probability = patched
            self._guard_instance = instance
            self._guard_original = original
            self._guard_patched = patched
        except Exception:  # noqa: BLE001
            logger.warning("[peak_hours] 挂引用回复保护失败", exc_info=True)

    def _remove_guard(self, instance: Any) -> None:
        if instance is None or self._guard_instance is not instance:
            return
        original, patched = self._guard_original, self._guard_patched
        self._guard_instance = None
        self._guard_original = None
        self._guard_patched = None
        try:
            if getattr(instance, "_check_probability", None) is patched:
                instance._check_probability = original
        except Exception:  # noqa: BLE001
            logger.debug("[peak_hours] 摘引用回复保护失败", exc_info=True)

    @staticmethod
    def _is_reply_to_bot(event: AstrMessageEvent) -> bool:
        try:
            if not event.get_group_id():
                return False
            bot_id = str(event.get_self_id() or "")
            if not bot_id:
                return False
            messages = event.get_messages() or []
        except Exception:  # noqa: BLE001
            return False

        for component in messages:
            try:
                if isinstance(component, Reply):
                    if str(getattr(component, "sender_id", "") or "") == bot_id:
                        return True
            except Exception:  # noqa: BLE001
                continue
        return False

    # ------------------------------------------------ 命令

    @filter.command("峰谷")
    async def peak_cmd(self, event: AstrMessageEvent):
        """看当前档位；/峰谷 off 或 /峰谷 on 临时开关。"""
        if not event.is_admin():
            yield event.plain_result("这个只有管理员能调。")
            return

        arg = self._command_arg(event)
        if arg in ("off", "关", "关闭", "停"):
            self._enabled = False
            instance = self._find_gcp()
            if instance is not None:
                self._leave_peak(instance, self._now())
            yield event.plain_result("峰谷调光器：已关闭，概率和频率调整器都还原了。")
            return
        if arg in ("on", "开", "开启", "恢复"):
            self._enabled = True
            await self._tick()
            yield event.plain_result("峰谷调光器：已开启，按当前时间重新判断。")
            return
        yield event.plain_result(self._status_text())

    @staticmethod
    def _command_arg(event: AstrMessageEvent) -> str:
        raw = (event.get_message_str() or "").strip()
        if raw.startswith("/"):
            raw = raw[1:].strip()
        lowered = raw.lower()
        for name in ("峰谷", "peak"):
            if lowered.startswith(name):
                return raw[len(name) :].strip().lower()
        return ""

    def _status_text(self) -> str:
        now = self._now()
        peak = is_peak_time(now, self.windows, self.weekdays_only, self.skip_dates)
        instance = self._find_gcp()
        base = self._baseline_for(instance) if instance is not None else None

        lines = [
            "峰谷调光器：%s%s" % ("开启" if self._enabled else "已关闭", "（空跑）" if self.dry_run else ""),
            "现在：%s（%s）" % ("高峰档" if peak else "常态", now.strftime("%m-%d %H:%M")),
        ]
        if instance is None or base is None:
            lines.append("群聊增强：还没加载")
        else:
            lines.append(
                "群聊概率：%.2f（基线 %.2f，峰时 %.2f）"
                % (
                    _as_float(getattr(instance, "initial_probability", base["prob"]), base["prob"]),
                    base["prob"],
                    self.peak_probability,
                )
            )
            lines.append(
                "频率调整器：%s"
                % (
                    "照常"
                    if getattr(instance, "frequency_adjuster_enabled", True)
                    else "暂停"
                )
            )
            if getattr(instance, "enable_probability_hard_limit", False):
                lines.append(
                    "概率封顶：%.2f（回复后 0.7、兴趣 +0.35 都顶不上去）"
                    % _as_float(getattr(instance, "probability_max_limit", 0.0), 0.0)
                )
            else:
                lines.append("概率封顶：关")
            lines.append(
                "引用回复保护：%s（本次启动已放行 %d 条）"
                % (
                    "开" if self.quote_guard_on else "关",
                    self._quote_forces,
                )
            )

        upcoming = next_switch(
            now, self.windows, self.weekdays_only, self.skip_dates
        )
        if upcoming is not None:
            when, phase = upcoming
            lines.append(
                "下次切换：%s → %s"
                % (when.strftime("%m-%d %H:%M"), "高峰" if phase == "peak" else "常态")
            )
        lines.append(
            "峰段：%s%s"
            % (_windows_text(self.windows), "（仅工作日）" if self.weekdays_only else "")
        )
        if self.dry_run:
            lines.append("空跑模式：只记日志，不改实际概率")
        return "\n".join(lines)

    # ------------------------------------------------ 审计

    def _audit(self, row: dict[str, Any]) -> None:
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            path = self._data_dir / "audit.jsonl"
            payload = {"ts": round(time.time(), 3), **row}
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
            if path.stat().st_size > 300_000:
                lines = path.read_text("utf-8").splitlines()[-1000:]
                path.write_text("\n".join(lines) + "\n", "utf-8")
        except Exception:  # noqa: BLE001
            logger.warning("peak_hours: _audit 写盘失败", exc_info=True)
            pass
