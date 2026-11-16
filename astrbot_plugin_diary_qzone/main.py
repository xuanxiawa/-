"""日记本 · QQ空间 —— 对她说「晚安」时写一篇日记并发布到 QQ 空间。

链路：
    私聊里出现「晚安」
        → 读当前生效的人格提示词
        → 让模型写一篇独白体日记
        → 存一份到 pending.json（防止关机丢稿）
        → 通过 OneBot get_cookies 取 Cookie
        → emotion_cgi_publish_v6 发说说
        → 成功则清掉 pending

定时任务只作为兜底，默认关闭（适合会定时关机的机器）。
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.message.components import Plain
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from .core.qzone import QzoneAuthError, QzonePublisher
from .core.scheduler import DiaryScheduler
from .core.signals import DEFAULT_DELTA, DEFAULT_HOOKS, moment_signals, split_words
from .core.store import DiaryStore
from .core.writer import NO_STUDIO, DiaryError, DiaryWriter

PLUGIN_NAME = "astrbot_plugin_diary_qzone"

UGC_LABEL = {"1": "所有人可见", "4": "好友可见", "64": "仅自己可见"}

# state.json 里用来区分「日记」和「说说」的标记
MOMENT_MODE = "moment"

# 装饰器里的正则必须在类定义时就确定，所以写得宽一些；
# 真正的判定在 on_goodnight 里按配置的触发词做。
GOODNIGHT_DECORATOR_RE = r"(晚安|睡了|睡觉|睡啦|安啦|去睡|要睡|睡觉了)"

DEFAULT_KEYWORDS = "晚安,睡了,睡觉,睡啦"
DEFAULT_WINDOW = "21:00-04:00"
TICK_SECONDS = 20

# ---------- 自动日记（2026-11-10 改：0 点后自己写，不再等他一句晚安） ----------
# 以前只有「他说晚安」这一条路：11-10 01:16 他确实说了，但插件一条触发日志都没有，
# 那一篇就这么没了，第二天他问「昨天怎么没发日记」。现在改成到点自己动笔：
# 0 点之后写「昨天」那一篇，一天一篇，机器睡着错过了就等下一个 0 点。
AUTO_DEFAULT_WINDOW = "00:00-08:00"
AUTO_DEFAULT_GRACE = 1          # 零点过 1 分钟再动笔，别卡在整点
AUTO_RETRY_GAP = 20 * 60        # 失败重试间隔（秒）
AUTO_MAX_TRIES = 3              # 一天最多试 3 次，别把 token 烧在重试上

# 2026-11-12：白天碰上「心里猛动一下」就写当天那篇（主人定的：特别的事进日记，不发说说）。
# 放在 8-21 点：0-8 点是「昨天那篇」的时段，21 点以后留给晚安那篇，别抢。
PEAK_START_H = 8
PEAK_END_H = 21
# 晚上那篇的时段。原来这件事由 heart 的 `_diary_loop`（21–2 点、静默 20 分钟）干，
# 但它没有画室素材、也不和这边对账，2026-11-12 停掉后由这里接手。
NIGHT_START_H = 21
NIGHT_END_H = 24

# 日记正文的落盘位置。画室面板（`serve.last_diary()`）和 heart 的注入都读这一份。
# 2026-11-12：日记全交给本插件写，**这里必须跟着写一份**——以前只有 heart 自己写，
# 停掉 heart 那条以后不镜像的话，面板就再也看不到新日记了。
DIARY_JSONL = Path(r"D:\AstrBot\bot\data\plugin_data\heart\diary.jsonl")
DIARY_LEVEL = "普通"

# 补写入口（2026-11-13）：放一个 {"day": "...", "scope": "public"} 的 json 进来，
# 下一个 tick 补一天，补完自己删。给「漏了某天」用，不依赖 QQ 在线。
BACKFILL = Path(r"D:\大肥鱼-data\output\diary_backfill.json")


def _diary_row(text: str, mood: str, now: datetime, scope: str = "public") -> dict:
    """拼一条 diary.jsonl 记录。

    字段照抄 heart 的 `_diary_add`（ts/level/text/mood/unsaid），
    2026-11-13 起多一个 `scope`：

    - `public`：发到 QQ 空间的那篇
    - `local`：只写进文件、不给别人看的那篇

    heart 以前写的记录**没有 scope**，它们从来没发过空间，所以读的时候
    一律当 `local`（见 `_local_written`）。
    """
    return {
        "ts": now.strftime("%Y-%m-%d %H:%M"),
        "level": DIARY_LEVEL,
        "text": str(text or "").strip()[:500],
        "mood": str(mood or "平静"),
        "unsaid": "",
        "scope": "local" if scope == "local" else "public",
    }


def _is_peak(reason: str) -> bool:
    """「心情档位跃迁」或「心情分动了」才算特别的事。

    钩子词（他提到「哈哈」）太日常——那是说说的活儿，不该把日记的额度吃掉。
    """
    return reason.startswith("心情 ") or reason.startswith("心情分动了")

# 画室画完 → 发一张到空间（2026-11-10 主人要的 B 方案）
ART_OUTBOX = Path(r"D:\大肥鱼-data\output\live-panel\works-outbox.jsonl")
ART_SENT = Path(r"D:\大肥鱼-data\output\live-panel\works-sent.json")

# 画室分享的节奏（2026-11-12 从「一天一张」改成冷却制）
# 一天一张的毛病不是频率，是它把「发不发」交给了日期：画完正好赶上今天已经
# 发过，就得等明天——等着等着就从「想分享」变成「轮到我了」。
ART_COOLDOWN_S = 8 * 3600   # 两次分享至少隔 8 小时：一天最多 3 条，也允许几天不发
ART_MAX_PER_DAY = 3         # 硬顶：账号安全 > 她的表达欲（发太勤会被风控）
ART_MAX_FAILS = 3           # 连发失败几次就停一天
ART_DELAY_MIN = 180.0       # 决定要发之后再磨蹭 3~25 分钟，别画完秒发
ART_DELAY_MAX = 1500.0
ART_VOICE = (
    "你是大肥鱼，一个有点自恋、有点懒、偶尔犯困的女孩子。"
    "发动态时说话随意、具体、带点自己的小情绪，不端着，不讨夸奖。"
)


def _parse_window(text: str, default: tuple[int, int] = (0, 8 * 60)) -> tuple[int, int]:
    """把 "00:00-08:00" 解析成当天的分钟区间。坏格式回退到默认值。"""
    try:
        left, right = str(text).split("-", 1)
        h1, m1 = (int(x) for x in left.strip().split(":"))
        h2, m2 = (int(x) for x in right.strip().split(":"))
        return h1 * 60 + m1, h2 * 60 + m2
    except Exception:  # noqa: BLE001
        return default


def _auto_diary_due(
    now: datetime,
    last_day: str,
    window: str = AUTO_DEFAULT_WINDOW,
    grace: int = AUTO_DEFAULT_GRACE,
    has_material: bool = True,
) -> tuple[bool, str]:
    """该不该自己写「昨天」那篇。纯函数，方便单测（check_auto_diary.py）。

    last_day：已经写过日记的最近一天（YYYY-MM-DD，空串表示一篇都没有）。
    has_material：昨天有没有留下值得写的东西（画了画 / 说过话）。
    **没有素材就不写**——宁可断更，也别让模型编一天没发生过的事。
    """
    target = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    if last_day and last_day >= target:
        return False, f"{target} 那篇已经写过了"
    start, end = _parse_window(window)
    cur = now.hour * 60 + now.minute
    if not (start <= cur < end):
        return False, f"不在自动写日记的时段（{window}）"
    if cur - start < max(0, int(grace)):
        return False, f"刚过 {start // 60} 点，等 {grace} 分钟"
    if not has_material:
        return False, f"{target} 那天没留下什么（没画画也没说话）"
    return True, f"到点自己写 {target} 那篇"


class DiaryQzonePlugin(Star):
    """对她说「晚安」时写日记 → QQ空间说说。

    命令：
        /写日记    立刻写一篇并发布
        /日记预览  只写不发
        /日记状态  查看触发方式与登录状态
    """

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.context = context
        self.settings = config

        self.data_dir = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.store = DiaryStore(self.data_dir / "state.json")
        self.writer = DiaryWriter(context, config)
        self.publisher = QzonePublisher(
            manual_cookie=str(config.get("manual_cookie") or ""),
            cookie_ttl=int(config.get("cookie_ttl") or 600),
            timeout=int(config.get("timeout") or 20),
        )

        tz_name = self.context.get_config().get("timezone") or "Asia/Shanghai"
        try:
            self.tz = ZoneInfo(str(tz_name))
        except Exception:
            self.tz = ZoneInfo("Asia/Shanghai")

        self.scheduler = DiaryScheduler(
            str(config.get("publish_cron") or ""),
            int(config.get("publish_offset") or 0),
            self.tz,
            self.daily_job,
        )

        self._busy = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task] = set()
        # 说说：记住上一次看到的心情和分数，用来判断「心里动了一下」
        self._last_mood = ""
        self._last_score: float | None = None
        # 今天有没有「特别的事」——有的话白天就写一篇当天的日记
        self._peak: dict = {}
        # 晚上那篇一天只试一次（失败不重试，别把 token 烧在同一个晚上）
        self._night_tried = ""
        # diary.jsonl 的日期缓存：判断「那天是不是已经有日记了」
        self._diary_mtime = 0.0
        self._diary_days: set[str] = set()
        self._moment_busy = False
        self._mood_mtime = 0.0
        self._mood_cache: dict = {}

        # —— 静默窗口（方案 A）——
        # 晚安只登记意图，等她真的聊完、安静下来才动笔
        self._goodnight_pending = False
        self._goodnight_since = 0.0
        self._last_active = time.time()
        self._ticker: asyncio.Task | None = None
        # —— 对话素材（方案 B）——
        # 最近这一轮她从 req.contexts 里看到的对话，写日记/说说时当背景
        self._chat_lines: list[tuple[str, str]] = []
        # —— 说说缓冲（方案 D）——
        # 心情跃迁先攒着，聊完再合并成一条发
        self._moment_queue: list[dict] = []
        self._moment_warn_at = 0.0
        # —— 自动日记（0 点后自己写）——
        self._auto_try_day = ""     # 今天试写的是哪一天（YYYY-MM-DD）
        self._auto_try_ts = 0.0     # 上次尝试的时间戳（失败退避用）
        self._auto_tries = 0        # 这一天已经试了几次

    # ---------- 触发词 ----------

    def goodnight_keywords(self) -> list[str]:
        raw = str(self.settings.get("goodnight_keywords") or DEFAULT_KEYWORDS)
        words = [w.strip() for w in re.split(r"[,，;；\s]+", raw) if w.strip()]
        # 长的排前面，避免「睡了」先于「我睡了」命中
        return sorted(set(words), key=len, reverse=True)

    def _is_goodnight(self, text: str) -> bool:
        flat = re.sub(r"[\s~～!！。、,，…]+", "", text or "")
        return any(w in flat for w in self.goodnight_keywords())

    def owner_ids(self) -> set[str]:
        """哪些 QQ 说「晚安」才算数。

        留空时回退到 AstrBot 的 admins_id，这样别人对她说晚安不会占掉
        你今天唯一的名额、也不会把日记发到你的空间。填 * 表示不限制。
        """
        raw = str(self.settings.get("owner_ids") or "").strip()
        if raw == "*":
            return set()
        if raw:
            return {x.strip() for x in re.split(r"[,，\s]+", raw) if x.strip()}

        try:
            admins = self.context.get_config().get("admins_id") or []
        except Exception:
            admins = []
        return {str(a) for a in admins if str(a).isdigit()}

    def _spawn(self, coro) -> None:
        """后台跑，防止关机前阻塞对话。"""
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    # ---------- 生命周期 ----------

    async def initialize(self) -> None:
        self.publisher.attach_bot(self._get_bot())
        self.scheduler.start()
        self._restore_runtime()
        self._ticker = asyncio.create_task(self._tick_loop())
        self._spawn(self._delayed_retry())
        logger.info(
            f"[日记] 插件已就绪，数据目录 {self.data_dir}；"
            f"触发词 {self.goodnight_keywords()}"
        )
        logger.info(
            "[日记] 节奏：静默窗口{}（{} 分钟，最多等 {} 分钟，时间窗 {}）｜"
            "说说缓冲{}（静默 {} 分钟，最长留 {} 分钟）".format(
                "开" if self._bool_setting("goodnight_quiet_enable", True) else "关",
                self._int_setting("goodnight_quiet_minutes", 5),
                self._int_setting("goodnight_max_wait_minutes", 45),
                str(self.settings.get("goodnight_window") or DEFAULT_WINDOW),
                "开" if self._bool_setting("moment_defer_enable", True) else "关",
                self._int_setting("moment_quiet_minutes", 10),
                self._int_setting("moment_max_age_minutes", 90),
            )
        )
        logger.info(
            "[日记] 自动写{}（时段 {}，写昨天那篇，一天一篇，最多试 {} 次）".format(
                "开" if self._bool_setting("auto_diary_enable", True) else "关",
                str(self.settings.get("auto_diary_window") or AUTO_DEFAULT_WINDOW),
                AUTO_MAX_TRIES,
            )
        )

    async def terminate(self) -> None:
        if self._ticker is not None:
            self._ticker.cancel()
            self._ticker = None
        for task in list(self._bg_tasks):
            task.cancel()
        self.scheduler.shutdown()
        await self.publisher.close()
        logger.info("[日记] 插件已停止")

    # ---------- 依赖 ----------

    def _get_bot(self):
        platform = None
        try:
            platform = self.context.get_platform("aiocqhttp")
        except Exception:
            platform = None
        if platform is None:
            try:
                for cand in self.context.platform_manager.platform_insts:
                    meta = cand.meta()
                    if getattr(meta, "name", "") == "aiocqhttp":
                        platform = cand
                        break
            except Exception:
                platform = None
        return getattr(platform, "bot", None) if platform is not None else None

    def _ugc_right(self) -> int:
        raw = str(self.settings.get("ugc_right") or "1").strip()
        return int(raw) if raw in UGC_LABEL else 1

    # ---------- 核心动作 ----------

    async def daily_job(self) -> None:
        dry = bool(self.settings.get("dry_run", True))
        # 定时兜底也守「两篇都有就不写」：空间看 store，本地看 diary.jsonl。
        today = datetime.now(self.tz).strftime("%Y-%m-%d")
        if not dry and self.store.today_published() and self._local_written(today):
            logger.info("[日记] 定时兜底：今天两篇都有了，跳过")
            return
        await self.produce(mode="auto", dry_run=dry)

    async def produce(
        self, *, mode: str, dry_run: bool, notify: bool = True, day: str = ""
    ) -> str:
        """一次触发写两篇：空间那篇（public）+ 本地那篇（local）。

        2026-11-13 主人定的：两者是同一套素材的两个目标，不是互为备份，
        所以谁写过都不该挡住另一边——

        - 空间那篇只看 `store.today_published()`（本插件今天发出去没有）
        - 本地那篇只看 `_local_written(day)`（diary.jsonl 里今天有没有 local）

        以前是「diary.jsonl 里有记录就不写」，于是 heart 在 11-12 21:05
        写的那条把空间那篇永久挡掉了——那条只存不发，空间里根本没出现过。
        """
        if self._busy.locked():
            msg = "上一篇还在写，这次跳过"
            logger.warning(f"[日记] {msg}")
            return msg

        today = day or datetime.now(self.tz).strftime("%Y-%m-%d")
        async with self._busy:
            self.publisher.attach_bot(self._get_bot())
            parts: list[str] = []

            if dry_run or not self.store.today_published():
                parts.append(
                    await self._write_public(
                        mode=mode, dry_run=dry_run, notify=notify, day=day
                    )
                )
            else:
                logger.info("[日记] 今天空间那篇已经发过，这次只写本地")

            if dry_run or not self._local_written(today):
                parts.append(await self._write_local(dry_run=dry_run, day=day))
            else:
                logger.info("[日记] 今天本地那篇已经写过，这次只发空间")

            return "\n\n".join(p for p in parts if p)

    async def _write_public(
        self, *, mode: str, dry_run: bool, notify: bool, day: str
    ) -> str:
        """对外那篇：讲一件事、把情绪发出去，发 QQ 空间。

        必须在 `produce()` 的锁里调用。
        """
        recent = self.store.recent_openings(int(self.settings.get("avoid_repeat_count") or 3))
        try:
            text, persona_id, _ = await self.writer.write(
                recent, chat=self._chat_digest(), day=day, scope="public"
            )
        except DiaryError as e:
            logger.error(f"[日记] 生成失败：{e}")
            await self._notify(f"日记生成失败：{e}")
            return f"生成失败：{e}"
        except Exception as e:  # noqa: BLE001
            # 以前这里只接 DiaryError，签名不匹配的 TypeError 会直接把后台任务
            # 带走，日志里只留一句 Task exception was never retrieved，稿子无声丢掉。
            logger.exception(f"[日记] 生成时未预期的错误：{e}")
            await self._notify(f"日记生成时出错（{type(e).__name__}: {e}）")
            return f"生成出错：{e}"

        logger.info(f"[日记] 生成完成（人格={persona_id or '无'}，{len(text)} 字）\n{text}")

        # 先落 diary.jsonl 再发布：面板和 heart 读的是这份，
        # 发布失败也不该让这篇日记从她的记忆里消失。
        if not dry_run:
            self._mirror_to_diary(text, "public", day)

        if dry_run:
            self.store.add(text, ok=False, mode="dry_run", day=day)
            if notify:
                await self._notify(f"【日记·空跑未发布】\n\n{text}")
            return f"【空间篇·空跑模式，未发布】\n\n{text}"

        ugc = self._ugc_right()
        try:
            result = await self.publisher.publish(text, ugc)
        except QzoneAuthError as e:
            logger.error(f"[日记] Cookie 不可用：{e}")
            self.store.add(text, ok=False, mode=mode, day=day)
            self.store.save_pending(text, mode=mode)
            await self._notify(f"日记已写好但发布失败（{e}），已存档等下次补发：\n\n{text}")
            return f"发布失败：{e}\n\n日记正文已生成：\n{text}"
        except Exception as e:
            logger.exception(f"[日记] 发布异常：{e}")
            self.store.add(text, ok=False, mode=mode, day=day)
            self.store.save_pending(text, mode=mode)
            await self._notify(f"日记发布异常（{e}），已存档等下次补发：\n\n{text}")
            return f"发布异常：{e}\n\n日记正文已生成：\n{text}"

        self.store.add(text, tid=result.get("tid", ""), ok=result["ok"], mode=mode, day=day)

        if result["ok"]:
            self.store.clear_pending()
            report = (
                f"已发布到 QQ 空间（{UGC_LABEL[str(ugc)]}）\n"
                f"tid：{result['tid']}\n\n{text}"
            )
            logger.info(f"[日记] 发布成功 tid={result['tid']}")
            if notify:
                await self._notify(f"【今日日记已发布】\n\n{text}")
        else:
            self.store.save_pending(text, mode=mode)
            report = f"发布失败：code={result['code']} {result['message']}\n\n{text}"
            logger.error(f"[日记] 发布失败：{result}")
            await self._notify(f"日记发布失败（{result['message']}）：\n\n{text}")
        return report

    async def _write_local(self, *, dry_run: bool, day: str) -> str:
        """对内那篇：只写进 diary.jsonl，不发空间、不记 store、不发通知。

        她写给自己的东西，不需要经过空间，也不需要推到主人那边。
        必须在 `produce()` 的锁里调用。
        """
        recent = self.store.recent_openings(int(self.settings.get("avoid_repeat_count") or 3))
        try:
            text, persona_id, _ = await self.writer.write(
                recent, chat=self._chat_digest(), day=day, scope="local"
            )
        except DiaryError as e:
            logger.error(f"[日记] 本地那篇生成失败：{e}")
            return f"本地那篇生成失败：{e}"
        except Exception as e:  # noqa: BLE001
            logger.exception(f"[日记] 本地那篇生成时出错：{e}")
            return f"本地那篇生成出错：{e}"

        logger.info(f"[日记] 本地那篇写好（人格={persona_id or '无'}，{len(text)} 字）")
        if dry_run:
            return f"【本地篇·空跑，未落盘】\n\n{text}"
        self._mirror_to_diary(text, "local", day)
        return f"【本地日记·不外发】\n\n{text}"

    async def _delayed_retry(self) -> None:
        """等平台连上再补发，插件初始化时 OneBot 客户端还没就绪。"""
        for _ in range(12):  # 最多等 2 分钟
            await asyncio.sleep(10)
            if self._get_bot() is not None:
                break
        await self._retry_pending()

    async def _retry_pending(self) -> None:
        """开机时补发上次没发出去的日记。"""
        pending = self.store.load_pending()
        if not pending:
            return
        text = str(pending.get("text") or "").strip()
        if not text:
            return
        logger.info(f"[日记] 发现待补发日记（写于 {pending.get('at')}，{len(text)} 字），开始补发")
        if self._busy.locked():
            logger.warning("[日记] 正在写新的，跳过补发")
            return
        async with self._busy:
            self.publisher.attach_bot(self._get_bot())
            try:
                result = await self.publisher.publish(text, self._ugc_right())
            except Exception as e:
                logger.error(f"[日记] 补发失败：{e}")
                return
            if result.get("ok"):
                self.store.add(
                    text, tid=result.get("tid", ""), ok=True, mode="retry"
                )
                self.store.clear_pending()
                logger.info(f"[日记] 补发成功 tid={result.get('tid')}")
                await self._notify(f"【昨晚那篇日记补发成功】\n\n{text}")
            else:
                logger.error(f"[日记] 补发失败：{result}")

    async def _notify(self, text: str) -> None:
        umo = str(self.settings.get("notify_umo") or "").strip()
        if not umo:
            return
        try:
            await self.context.send_message(umo, MessageChain([Plain(text)]))
        except Exception as e:
            logger.warning(f"[日记] 同步到会话失败：{e}")

    # ---------- 说说：有情绪的事随时发 ----------

    def _moment_moods(self) -> set[str]:
        raw = str(self.settings.get("moment_moods") or "兴奋,开心,黏人,平静")
        return {x.strip() for x in re.split(r"[,，;；\s]+", raw) if x.strip()}

    def _moment_hooks(self) -> list[str]:
        """哪些词出现，说明他刚说了件具体的事（可以让她想发空间）。"""
        return split_words(str(self.settings.get("moment_hooks") or DEFAULT_HOOKS))

    def _moment_delta(self) -> float:
        """心情分变化多少算「动了一下」。"""
        try:
            return float(self.settings.get("moment_score_delta") or DEFAULT_DELTA)
        except (TypeError, ValueError):
            return DEFAULT_DELTA

    def _read_mood(self) -> dict:
        path = str(
            self.settings.get("mood_state_file")
            or r"D:\AstrBot\bot\data\plugin_data\heart\state.json"
        )
        try:
            mtime = os.path.getmtime(path)
            if mtime != self._mood_mtime:
                with open(path, encoding="utf-8-sig") as fh:
                    loaded = json.load(fh)
                self._mood_cache = loaded if isinstance(loaded, dict) else {}
                self._mood_mtime = mtime
            return self._mood_cache
        except Exception:
            return {}

    def _diary_written(self, day: str) -> bool:
        """`diary.jsonl` 里那天是不是已经有日记了（不管谁写的）。

        这是**两边对账的唯一依据**：以前日记有两个写入方，各查各的账，
        同一天能被写两三遍。现在这里以文件为准，`store` 只记本插件发没发。
        """
        try:
            mtime = os.path.getmtime(DIARY_JSONL)
            if mtime != self._diary_mtime:
                days: set[str] = set()
                with open(DIARY_JSONL, encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            days.add(str(json.loads(line).get("ts") or "")[:10])
                        except Exception:  # noqa: BLE001
                            continue
                self._diary_days = days
                self._diary_mtime = mtime
            return (day or "") in self._diary_days
        except Exception:  # noqa: BLE001
            return False

    def _mirror_to_diary(self, text: str, scope: str = "public", day: str = "") -> None:
        """把正文追加进 `heart/diary.jsonl`（heart 原来写的那一份）。

        scope 决定这条属于空间那篇还是本地那篇；`day` 是「这篇写的是哪天」，
        补写旧日记时不能记成今天（2026-11-13 补 11-12 那次就是）。
        失败的后果只是面板/记忆里少一篇，不该让发布也跟着挂，所以整段吞异常。
        """
        try:
            mood = str(self._read_mood().get("mood") or "平静")
            when = datetime.now(self.tz)
            # 只有补写**过去的**日期才钉在当天 23:50（表示「属于那一天」）；
            # 写当天的用真实时刻——以前一律钉 23:50，17:54 写的本地篇
            # 会显示成 23:50，看着像未来时间（2026-11-13 改）。
            if day and day != when.strftime("%Y-%m-%d"):
                try:
                    when = datetime.strptime(day, "%Y-%m-%d").replace(hour=23, minute=50)
                except ValueError:
                    pass
            row = _diary_row(text, mood, when, scope)
            DIARY_JSONL.parent.mkdir(parents=True, exist_ok=True)
            with open(DIARY_JSONL, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            where = "本地" if row["scope"] == "local" else "空间"
            logger.info(
                f"[日记] 已写进 diary.jsonl（{where}，{row['ts'][:10]}，心情 {row['mood']}，{len(row['text'])} 字）"
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[日记] 写 diary.jsonl 失败（不影响发布）：{e}")

    def _local_written(self, day: str) -> bool:
        """`diary.jsonl` 里那天是不是已经有**本地那篇**了。

        2026-11-13：空间和本地是同一次触发的两个目标，谁写过都不挡另一边。
        所以这里只认 `scope=local` 的记录；没写 scope 的老记录（heart 在
        11-13 之前写的）只存不发，也算 local。
        """
        try:
            with open(DIARY_JSONL, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except Exception:  # noqa: BLE001
                        continue
                    if str(row.get("ts") or "")[:10] != (day or ""):
                        continue
                    if str(row.get("scope") or "local") == "local":
                        return True
            return False
        except Exception:  # noqa: BLE001
            return False

    def _int_setting(self, key: str, default: int) -> int:
        """配置里的 0 是有效值（0=不限），不能当「没填」。"""
        value = self.settings.get(key)
        try:
            return int(default if value is None else value)
        except (TypeError, ValueError):
            return int(default)

    def _bool_setting(self, key: str, default: bool) -> bool:
        value = self.settings.get(key)
        return bool(default) if value is None else bool(value)

    # ---------- 静默窗口 / 素材 ----------

    def _window_bounds(self) -> tuple[int, int]:
        """解析 goodnight_window（如 21:00-04:00）为当天的分钟数。"""
        raw = str(self.settings.get("goodnight_window") or DEFAULT_WINDOW)
        try:
            start_s, end_s = raw.replace("：", ":").split("-", 1)
            h1, m1 = (int(x) for x in start_s.strip().split(":"))
            h2, m2 = (int(x) for x in end_s.strip().split(":"))
            return h1 * 60 + m1, h2 * 60 + m2
        except Exception:
            return 21 * 60, 4 * 60

    def _in_window(self, now: datetime) -> bool:
        if not self._bool_setting("goodnight_window_enable", True):
            return True
        start, end = self._window_bounds()
        cur = now.hour * 60 + now.minute
        if start == end:
            return True
        if start < end:
            return start <= cur < end
        return cur >= start or cur < end

    @staticmethod
    def _text_of(content) -> str:
        """req.contexts 里的 content 可能是 str，也可能是分段列表。"""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            chunks = []
            for part in content:
                if isinstance(part, str):
                    chunks.append(part)
                elif isinstance(part, dict):
                    chunks.append(str(part.get("text") or ""))
                else:
                    chunks.append(str(getattr(part, "text", "") or ""))
            return "".join(chunks)
        return str(content or "")

    def _digest_from(self, req, event: AstrMessageEvent) -> list[tuple[str, str]]:
        rows: list[tuple[str, str]] = []
        for msg in getattr(req, "contexts", None) or []:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            if role not in ("user", "assistant"):
                continue
            text = " ".join(self._text_of(msg.get("content")).split())
            if text:
                rows.append((role, text))
        cur = " ".join((event.get_message_str() or "").split())
        if cur and not cur.startswith("/"):
            rows.append(("user", cur))
        return rows[-20:]

    def _chat_digest(self, per_msg: int = 120) -> str:
        """把最近看到的对话压成几行，给写日记当背景。"""
        rows = self._chat_lines[-20:]
        out = []
        for role, text in rows:
            label = "他" if role == "user" else "我"
            text = text if len(text) <= per_msg else text[:per_msg] + "…"
            out.append(f"- {label}：{text}")
        return "\n".join(out)

    # ---------- 运行状态落盘（重启不丢晚安意图 / 说说队列） ----------

    def _save_runtime(self) -> None:
        if not self._goodnight_pending and not self._moment_queue and not self._auto_try_day:
            self.store.clear_runtime()
            return
        payload: dict = {}
        if self._goodnight_pending:
            payload["goodnight"] = {"since": self._goodnight_since}
        if self._moment_queue:
            payload["moments"] = self._moment_queue[-5:]
        if self._auto_try_day:
            payload["auto"] = {
                "day": self._auto_try_day,
                "ts": self._auto_try_ts,
                "n": self._auto_tries,
            }
        self.store.save_runtime(payload)

    def _restore_runtime(self) -> None:
        """插件重载/AstrBot 重启后，把没走完的晚安意图和说说队列接上。"""
        payload = self.store.load_runtime()
        if not payload:
            return
        now = time.time()
        since = float((payload.get("goodnight") or {}).get("since") or 0)
        age = now - since
        if since and 0 <= age < 8 * 3600 and not self.store.today_published():
            self._goodnight_pending = True
            self._goodnight_since = since
            logger.info(f"[日记] 恢复晚安意图：{age / 60:.0f} 分钟前登记，继续等静默")
        moments = [
            m
            for m in (payload.get("moments") or [])
            if isinstance(m, dict) and m.get("ts")
        ]
        if moments:
            self._moment_queue = moments[-5:]
            logger.info(f"[日记] 恢复 {len(self._moment_queue)} 条待发说说")
        auto = payload.get("auto") or {}
        if isinstance(auto, dict) and auto.get("day"):
            self._auto_try_day = str(auto.get("day"))
            try:
                self._auto_try_ts = float(auto.get("ts") or 0)
                self._auto_tries = int(auto.get("n") or 0)
            except Exception:  # noqa: BLE001
                self._auto_try_ts, self._auto_tries = 0.0, 0
        self._save_runtime()  # 没收下的（过期/已发过）顺手清掉

    @filter.on_llm_request(priority=45)
    async def _remember_turn(self, event: AstrMessageEvent, req) -> None:
        """每条私聊都记一下「他刚刚还在说话」，顺便存下这一轮的对话素材。"""
        try:
            if not event.is_private_chat():
                return
            owners = self.owner_ids()
            if owners and str(event.get_sender_id()) not in owners:
                return
            self._last_active = time.time()
            self._chat_lines = self._digest_from(req, event)
        except Exception:  # noqa: BLE001
            logger.debug("[日记] 记录对话失败", exc_info=True)

    # ---------- 定时检查（静默窗口与说说缓冲的共用心跳）----------

    async def _tick_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(TICK_SECONDS)
                try:
                    await self._tick()
                except Exception:  # noqa: BLE001
                    logger.warning("[日记] 定时检查出错", exc_info=True)
        except asyncio.CancelledError:
            return

    async def _tick(self) -> None:
        now = time.time()
        if self._goodnight_pending:
            await self._tick_goodnight(now)
        await self._tick_auto_diary(now)
        await self._tick_peak_diary(now)
        await self._tick_night_diary(now)
        await self._tick_art_post(now)
        await self._tick_backfill()
        if self._moment_queue:
            await self._tick_moment(now)

    async def _tick_backfill(self) -> None:
        """补写入口：放一个 json 到 `output/diary_backfill.json`，下一个 tick 执行一次。

        为什么走文件而不是命令：补写是「漏了某天」的运维动作，通常发生在
        没人发消息的时候（凌晨挂了、闸门错了），文件触发不依赖 QQ 在线。

        ```json
        {"day": "2026-11-12", "scope": "public"}
        ```

        `scope` 只补那一边；不写就补空间那篇。补完文件自己删掉。
        """
        if not BACKFILL.exists():
            return
        try:
            raw = BACKFILL.read_text(encoding="utf-8-sig")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[日记] 补写请求读不了：{e}")
            return
        BACKFILL.unlink(missing_ok=True)
        try:
            req = json.loads(raw)
        except Exception:  # noqa: BLE001
            logger.warning("[日记] 补写请求不是合法 json，已丢弃")
            return
        day = str(req.get("day") or "").strip()
        scope = str(req.get("scope") or "public").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            logger.warning(f"[日记] 补写请求的日期不对：{day!r}")
            return
        if scope not in ("public", "local"):
            scope = "public"
        if self._busy.locked():
            # 正在写别的，把请求放回去，下个 tick 再来
            try:
                BACKFILL.write_text(raw, encoding="utf-8")
            except Exception:  # noqa: BLE001
                logger.warning("diary_qzone: _tick_backfill 写盘失败", exc_info=True)
                pass
            return
        logger.info(f"[日记] 收到补写请求：{day}（{scope}）")
        async with self._busy:
            self.publisher.attach_bot(self._get_bot())
            if scope == "local":
                report = await self._write_local(dry_run=False, day=day)
            else:
                report = await self._write_public(
                    mode="backfill", dry_run=False, notify=False, day=day
                )
        head = str(report or "").splitlines()[:1]
        logger.info(f"[日记] 补写 {day}（{scope}）结果：{head[0] if head else '（空）'}")

    async def _tick_art_post(self, now: float) -> None:
        """画室画完了 → 挑一张发到空间（2026-11-12 改：冷却制，不再是「一天一张」）。

        一天一张的问题不是频率，是它把「发不发」交给了日期：画完正好赶上今天
        已经发过，就得等明天——等着等着就从「想分享」变成「轮到我了」。
        现在：
          - 两次分享之间至少 8 小时（`ART_COOLDOWN_S`）
          - 24 小时硬顶 3 条（账号安全 > 她的表达欲）
          - 连发失败 3 次 → 停一天
          - 决定要发之后磨蹭 3~25 分钟再真发（画完秒发像定时脚本）
        文案现场生成，喂真实状态（耗时 / 颜色数 / 擦改次数 / 心情）；
        生成失败退回一句朴素的，**不退回模板**——模板就是这次要修的东西。
        """
        if not self._bool_setting("art_post_enable", True):
            return
        if not ART_OUTBOX.exists():
            return
        state = self._art_state()
        if now < float(state.get("blocked_until") or 0):
            return

        pending = state.get("pending")
        if pending:
            # 已经决定要发了，只是在磨蹭——到点才动手
            if now < float(state.get("due_at") or 0):
                return
            row = pending
        else:
            ok, _why = self._art_gate(now, state)
            if not ok:
                self._art_save(state)      # 跨天清零也要落盘
                return
            row = self._art_pick(state)
            if not row:
                self._art_save(state)
                return
            delay = random.uniform(ART_DELAY_MIN, ART_DELAY_MAX)
            state["pending"] = row
            state["due_at"] = now + delay
            self._art_save(state)
            logger.info(
                "[画室] 决定分享《%s》，%d 分钟后再动手",
                row.get("title"),
                max(1, int(delay // 60)),
            )
            return

        work = Path(r"D:\大肥鱼-data\output") / "art" / "works" / str(row.get("work") or "")
        if not work.exists():
            logger.warning(f"[画室] 成品文件不见了，跳过：{work}")
            state["pending"] = None
            state["due_at"] = 0.0
            state["last_epoch"] = float(row.get("epoch") or 0)
            self._art_save(state)
            return
        bot = self._get_bot()
        if bot is None:
            return
        title = str(row.get("title") or "无题")
        text = await self._art_text(row)
        try:
            res = await asyncio.wait_for(
                bot.call_action(
                    "send_qzone_msg",
                    content=text,
                    images=[str(work.resolve())],
                    ugc_right=self._ugc_right(),
                ),
                timeout=60,
            )
        except Exception as exc:  # noqa: BLE001
            fails = int(state.get("fails") or 0) + 1
            # 失败计数要按天清，不然一周攒三次就把自己关一天
            state["fails"] = fails
            state["fails_day"] = datetime.now(self.tz).strftime("%Y-%m-%d")
            state["last_try"] = now
            if fails >= ART_MAX_FAILS:
                state["blocked_until"] = now + 86400
                logger.warning(f"[画室] 连续 {fails} 次发不出去，停一天：{exc}")
            else:
                logger.warning(f"[画室] 发空间失败（第 {fails} 次）：{exc}")
            self._art_save(state)
            return
        tid = str((res or {}).get("tid") or "") if isinstance(res, dict) else ""
        logger.info(f"[画室] 发到空间：《{title}》 tid={tid} 文案：{text}")
        today = datetime.now(self.tz).strftime("%Y-%m-%d")
        state["pending"] = None
        state["due_at"] = 0.0
        state["fails"] = 0
        state["last_try"] = 0.0
        state["last_epoch"] = float(row.get("epoch") or 0)
        state["last_post_ts"] = now
        state["tid"] = tid
        if state.get("count_day") != today:
            state["count_day"] = today
            state["count"] = 0
        state["count"] = int(state.get("count") or 0) + 1
        self._art_save(state)

    # ---- 画室分享：状态 / 闸门 / 挑图 / 文案 ----

    def _art_state(self) -> dict:
        """读 `works-sent.json`。旧账本只有 day/epoch，顺手迁过来。"""
        raw: dict = {}
        try:
            raw = json.loads(ART_SENT.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        return {
            "last_post_ts": float(raw.get("last_post_ts") or 0.0),
            "last_epoch": float(raw.get("last_epoch") or raw.get("epoch") or 0.0),
            "legacy_day": str(raw.get("day") or ""),
            "count_day": str(raw.get("count_day") or ""),
            "count": int(raw.get("count") or 0),
            "fails": int(raw.get("fails") or 0),
            "fails_day": str(raw.get("fails_day") or ""),
            "blocked_until": float(raw.get("blocked_until") or 0.0),
            "pending": raw.get("pending") if isinstance(raw.get("pending"), dict) else None,
            "due_at": float(raw.get("due_at") or 0.0),
            "tid": str(raw.get("tid") or ""),
            "last_try": float(raw.get("last_try") or 0.0),
        }

    def _art_save(self, state: dict) -> None:
        try:
            ART_SENT.write_text(
                json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[画室] 分享状态写不进去：{exc}")

    def _art_gate(self, now: float, state: dict) -> tuple[bool, str]:
        """能不能发。顺手做跨天清零（结果由调用方落盘）。"""
        today = datetime.now(self.tz).strftime("%Y-%m-%d")
        # 旧账本只记了「哪一天发过」，没有具体时刻。按「今天 0 点」算最保守，
        # 不然凌晨重启会被当成「从没发过」而立刻再发一条。
        if not float(state.get("last_post_ts") or 0) and str(state.get("legacy_day") or "") == today:
            state["last_post_ts"] = (
                datetime.now(self.tz)
                .replace(hour=0, minute=0, second=0, microsecond=0)
                .timestamp()
            )
        if state.get("count_day") != today:
            state["count_day"] = today
            state["count"] = 0
        if state.get("fails_day") != today:
            state["fails_day"] = today
            state["fails"] = 0
        if int(state.get("count") or 0) >= ART_MAX_PER_DAY:
            return False, f"今天已经 {state.get('count')} 条了"
        if now - float(state.get("last_post_ts") or 0) < ART_COOLDOWN_S:
            return False, "还在冷却里"
        if now - float(state.get("last_try") or 0) < 600:
            return False, "上次失败，退避 10 分钟"
        return True, ""

    def _art_pick(self, state: dict) -> dict | None:
        """挑最新一张还没发过的：积压几天也不会补发一堆旧图。"""
        best: dict | None = None
        best_ep = float(state.get("last_epoch") or 0.0)
        try:
            lines = ART_OUTBOX.read_text(encoding="utf-8", errors="ignore").splitlines()
        except Exception:  # noqa: BLE001
            return None
        for line in lines:
            try:
                it = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(it, dict):
                continue
            try:
                ep = float(it.get("epoch") or 0)
            except (TypeError, ValueError):
                continue
            if ep > best_ep:
                best, best_ep = it, ep
        return best

    async def _art_text(self, row: dict) -> str:
        """现场写一条动态。真实细节喂 LLM，失败退回朴素句（不是模板）。"""
        title = str(row.get("title") or "无题")
        minutes = max(1, int(float(row.get("seconds") or 0)) // 60)
        colors = int(row.get("colors") or 0)
        erases = int(row.get("erases") or 0)
        try:
            mood = str((self._read_mood() or {}).get("mood") or "")
        except Exception:  # noqa: BLE001
            mood = ""
        bits = [f"标题《{title}》", f"画了 {minutes} 分钟"]
        if colors > 1:
            bits.append(f"用了 {colors} 种颜色")
        if erases > 0:
            bits.append(f"擦改 {erases} 次")
        if mood:
            bits.append(f"这会儿心情「{mood}」")
        prompt = (
            "你刚画完一幅画，想发一条 QQ 空间动态。\n"
            "【这幅画】" + "｜".join(bits) + "\n\n"
            "要求：\n"
            "- 一到两句话，60 字以内\n"
            "- 必须落到一个具体细节上（耗时 / 颜色数 / 擦改次数里挑一个），"
            "不许说「一笔一笔」这种空话\n"
            "- 像自己碎碎念，不要「今天画了《X》」这种汇报体\n"
            "- 最多一个 emoji，不许堆\n"
            "- 不要问「好看吗」——你自恋，不讨夸奖\n"
            "只输出文案本身，不要引号、不要解释。"
        )
        try:
            provider = await self.context.get_using_provider_async()
            if provider:
                resp = await asyncio.wait_for(
                    provider.text_chat(prompt=prompt, system_prompt=ART_VOICE),
                    timeout=40,
                )
                text = str(getattr(resp, "completion_text", "") or "").strip()
                text = re.sub(r"^[\"'「“]|[\"'」”]$", "", text).strip()
                if 6 <= len(text) <= 120:
                    return text
                if text:
                    logger.warning(f"[画室] 文案 {len(text)} 字不合格，用朴素句")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[画室] 文案生成失败，用朴素句：{exc}")
        return f"《{title}》画完了，用了 {minutes} 分钟。"

    def _has_material(self, day: str) -> bool:
        """那一天有没有留下值得写的东西：画了画，或者说过话。

        以前是「到点就写」，模型手里没素材只能硬编——190 篇里好些篇
        「今天没什么特别的」就是这么来的。现在没素材就跳过，断更不算事故。
        """
        try:
            if self.writer.read_studio_brief(day) != NO_STUDIO:
                return True
        except Exception:  # noqa: BLE001
            pass
        # 私聊记录只留最近 20 条，只有当它就是今天时才能当证据
        today = datetime.now(self.tz).strftime("%Y-%m-%d")
        return day == today and bool(self._chat_lines)

    async def _tick_peak_diary(self, now: float) -> None:
        """白天碰上「心里猛动一下」，就把今天那两篇写了。

        不是第二条主动通道：写完只落库（和 0 点那篇同一条路），不额外发消息。
        2026-11-13 起「两篇都有」才翻篇——空间和本地互不挡。
        """
        if not self._peak:
            return
        try:
            hour = datetime.now(self.tz).hour
            if not (PEAK_START_H <= hour < PEAK_END_H):
                return
            today = datetime.now(self.tz).strftime("%Y-%m-%d")
            if self.store.today_published() and self._local_written(today):
                self._peak = {}     # 今天两篇都有了，这个峰值就算翻篇
                return
            quiet = max(1, self._int_setting("peak_quiet_minutes", 10)) * 60
            if now - self._last_active < quiet:
                return              # 他还在说话，等聊完再写
            if self._busy.locked():
                return
            peak, self._peak = self._peak, {}
            logger.info(f"[日记] 今天心里动过一下（{peak.get('why')}），写一篇当天的")
            self._spawn(self._peak_diary_job(peak))
        except Exception:  # noqa: BLE001
            logger.warning("[日记] 峰值检查出错", exc_info=True)

    async def _peak_diary_job(self, peak: dict) -> None:
        day = datetime.now(self.tz).strftime("%Y-%m-%d")
        try:
            await self.produce(mode="peak", dry_run=False, notify=False, day=day)
        except Exception:  # noqa: BLE001
            logger.exception(f"[日记] 峰值那篇写失败（{peak.get('why')}）")

    async def _tick_night_diary(self, now: float) -> None:
        """21 点后他安静下来了、今天还没写齐，就把今天那两篇写了。

        接手的是原 heart `_diary_loop` 的活儿：不需要他说「晚安」，
        只看「天黑了 + 他不说话了 + 今天还没写齐」。一天只试一次。
        2026-11-13 起「两篇都有」才算齐——空间发过了不影响写本地。
        """
        if not self._bool_setting("night_diary_enable", True):
            return
        try:
            local = datetime.now(self.tz)
            if not (NIGHT_START_H <= local.hour < NIGHT_END_H):
                return
            today = local.strftime("%Y-%m-%d")
            if self._night_tried == today:
                return
            if self.store.today_published() and self._local_written(today):
                return
            idle = now - float(self._last_active or 0)
            quiet = max(1, self._int_setting("night_quiet_minutes", 20)) * 60
            if idle < quiet:
                return              # 他还在说话，等聊完
            if idle > 6 * 3600:
                return              # 他早睡了/关机了，别硬编一整天
            if self._busy.locked():
                return
            self._night_tried = today
            logger.info(f"[日记] 天黑了，今天还没有日记，写一篇（安静了 {idle / 60:.0f} 分钟）")
            self._spawn(self._night_diary_job())
        except Exception:  # noqa: BLE001
            logger.warning("[日记] 夜间检查出错", exc_info=True)

    async def _night_diary_job(self) -> None:
        day = datetime.now(self.tz).strftime("%Y-%m-%d")
        try:
            await self.produce(mode="night", dry_run=False, notify=False, day=day)
        except Exception:  # noqa: BLE001
            logger.exception("[日记] 晚上那篇写失败")

    async def _tick_auto_diary(self, now: float) -> None:
        """0 点之后自己写「昨天」那篇，不再等他开口。"""
        if not self._bool_setting("auto_diary_enable", True):
            return
        local = datetime.now(self.tz)
        target = (local - timedelta(days=1)).strftime("%Y-%m-%d")
        if self.store.last_diary_day() >= target and self._local_written(target):
            # 那天的两篇都齐了（空间发过 + 本地写过），别再补
            return
        last_pub = self.store.last_diary_day()
        # 「那天已经写过了」要两篇都齐：空间发过 + 本地写过。
        # 只看空间的话，本地那篇漏了 auto 就不会补（2026-11-13 发现的漏洞）。
        last_complete = last_pub if (last_pub and self._local_written(last_pub)) else ""
        due, why = _auto_diary_due(
            local,
            last_complete,
            str(self.settings.get("auto_diary_window") or AUTO_DEFAULT_WINDOW),
            self._int_setting("auto_diary_grace_minutes", AUTO_DEFAULT_GRACE),
            self._has_material(target),
        )
        if not due:
            return
        if self._auto_try_day != target:
            self._auto_try_day = target
            self._auto_tries = 0
            self._auto_try_ts = 0.0
        if self._auto_tries >= AUTO_MAX_TRIES:
            return
        if self._auto_tries and (now - self._auto_try_ts) < AUTO_RETRY_GAP:
            return
        if self._busy.locked():
            # 上一篇（手动/晚安）还在写，别抢锁，下一个 tick 再看
            return
        self._auto_tries += 1
        self._auto_try_ts = now
        self._save_runtime()
        logger.info(f"[日记] 自动写（{why}，第 {self._auto_tries} 次）")
        self._spawn(self._auto_diary_job(target))

    async def _auto_diary_job(self, day: str) -> None:
        try:
            report = await self.produce(mode="auto", dry_run=False, notify=False, day=day)
            head = str(report or "").splitlines()[:1]
            logger.info(f"[日记] 自动写结果：{head[0] if head else '（空）'}")
        except Exception:  # noqa: BLE001
            logger.exception("[日记] 自动写失败")

    async def _tick_goodnight(self, now: float) -> None:
        if self.store.today_published():
            self._goodnight_pending = False
            self._save_runtime()
            return
        if not self._in_window(datetime.now(self.tz)) and (now - self._goodnight_since) > 600:
            logger.info("[日记] 晚安意图已超出时间窗，放弃这一篇")
            self._goodnight_pending = False
            self._save_runtime()
            return
        quiet = max(1, self._int_setting("goodnight_quiet_minutes", 5)) * 60
        limit = max(quiet, self._int_setting("goodnight_max_wait_minutes", 45) * 60)
        idle = now - self._last_active
        if idle < quiet and (now - self._goodnight_since) < limit:
            return
        if self._busy.locked():
            # 上一篇还没写完（手动 /写日记 或补发），别把今晚这篇丢了
            logger.info("[日记] 有稿正在写，晚安意图先留着，20 秒后再试")
            return
        self._goodnight_pending = False
        self._save_runtime()
        logger.info(
            f"[日记] 对话静默 {idle / 60:.1f} 分钟，开始写（晚安意图登记于 "
            f"{(now - self._goodnight_since) / 60:.1f} 分钟前）"
        )
        self._spawn(self._goodnight_job())

    async def _tick_moment(self, now: float) -> None:
        max_age = max(60, self._int_setting("moment_max_age_minutes", 90) * 60)
        before = len(self._moment_queue)
        self._moment_queue = [
            item for item in self._moment_queue if now - item.get("ts", 0) <= max_age
        ]
        if len(self._moment_queue) != before:
            self._save_runtime()  # 过期的那几条清掉，重启后不要再翻出来
        if not self._moment_queue:
            return
        quiet = max(1, self._int_setting("moment_quiet_minutes", 10)) * 60
        if now - self._last_active < quiet and now - self._moment_queue[0].get("ts", 0) < max_age:
            return
        ok, why = self._moment_allowed()
        if not ok:
            # 冷却/上限没到，别每 20 秒刷一行日志
            if now - self._moment_warn_at > 600:
                self._moment_warn_at = now
                logger.info(f"[说说] 攒着的那几条先不发：{why}")
            return
        items = self._moment_queue[-3:]
        self._moment_queue.clear()
        self._save_runtime()
        snippet = "；".join(str(i.get("snippet") or "") for i in items if i.get("snippet"))
        self._spawn(self._post_moment("", snippet=snippet[:200]))

    def _moment_allowed(self) -> tuple[bool, str]:
        if not bool(self.settings.get("moment_enable", True)):
            return False, "说说开关关着"
        cap = max(0, self._int_setting("moment_daily_cap", 3))
        used = self.store.count_today(MOMENT_MODE)
        if used >= cap:
            return False, f"今天已经发了 {used} 条说说，够了"
        cooldown = max(0, self._int_setting("moment_cooldown", 3600))
        last = self.store.last_at(MOMENT_MODE)
        if last and time.time() - last < cooldown:
            return False, f"离上一条说说才 {int((time.time() - last) / 60)} 分钟"
        return True, "ok"

    async def _post_moment(self, content: str = "", *, snippet: str = "") -> str:
        ok, why = self._moment_allowed()
        if not ok:
            return why
        if self._moment_busy:
            return "上一条还在发"
        self._moment_busy = True
        try:
            text = (content or "").strip()
            if not text:
                mood_data = self._read_mood()
                text = await self.writer.write_moment(
                    mood=str(mood_data.get("mood") or "平静"),
                    energy=float(mood_data.get("energy") or 0.6),
                    snippet=snippet,
                )
            text = text.strip()[: int(self.settings.get("moment_max_chars") or 80) * 2]
            # 她自己写的正文也要过主体兜底：不然「有人问我叫什么」还是会漏出去
            text = self.writer.fix_subject(text)

            self.publisher.attach_bot(self._get_bot())
            try:
                result = await self.publisher.publish(text, self._ugc_right())
            except QzoneAuthError as e:
                self.store.add(text, ok=False, mode=MOMENT_MODE)
                await self._notify(f"想发说说但空间登录不了（{e}）：\n\n{text}")
                return f"空间登录不了：{e}"
            except Exception as e:  # noqa: BLE001
                self.store.add(text, ok=False, mode=MOMENT_MODE)
                await self._notify(f"说说没发出去（{e}）：\n\n{text}")
                return f"没发出去：{e}"

            self.store.add(
                text, tid=result.get("tid", ""), ok=bool(result.get("ok")), mode=MOMENT_MODE
            )
            if not result.get("ok"):
                await self._notify(f"说说发布失败（{result.get('message')}）：\n\n{text}")
                return f"发布失败：{result.get('message')}"
            logger.info(f"[说说] 发布成功：{text[:40]}")
            if bool(self.settings.get("moment_notify", False)):
                await self._notify(f"【刚发了条说说】\n\n{text}")
            return f"发了：{text}"
        except Exception as e:  # noqa: BLE001
            logger.exception(f"[说说] 出错：{e}")
            return f"出错：{e}"
        finally:
            self._moment_busy = False

    @filter.llm_tool(name="post_moment")
    async def tool_post_moment(self, event: AstrMessageEvent, content: str = ""):
        """往 QQ 空间发一条碎碎念（说说）。

        想发就发，不用等他同意：看到好玩的事、刚被一句话逗笑、心里突然冒出个念头，
        都可以记一条。这是你自己的空间，写给自己看，不是汇报。
        系统有冷却和每天上限兜着，不用你数着；同一件事别连着发两遍就行。

        Args:
            content(string): 说说正文，20~80 字；留空就按当前心情和刚才那句话自己写
        """
        if bool(self.settings.get("moment_owner_only", True)):
            if not event.is_private_chat():
                return "只在私聊里发空间"
            owners = self.owner_ids()
            if owners and str(event.get_sender_id()) not in owners:
                return "只有主人能让我发说说"
        return await self._post_moment(content, snippet=event.get_message_str())

    @filter.on_llm_request(priority=40)
    async def on_mood_shift(self, event: AstrMessageEvent, req) -> None:
        """她心里动了一下 → 把这条记进「待发说说」，安静下来再发。

        不再是「必须跳档」：档位跃迁 / 心情分明显变化 / 他这句里有钩子词，
        任一成立就当「值得说」。发不发还要过冷却和每日上限。
        """
        try:
            if not bool(self.settings.get("moment_enable", True)):
                return
            mood_data = self._read_mood()
            mood = str(mood_data.get("mood") or "").strip()
            if not mood:
                return
            # 先过「是不是该管这条消息」再记基线：
            # 群里看到的不算数，留给下一次和主人的私聊
            if bool(self.settings.get("moment_owner_only", True)):
                if not event.is_private_chat():
                    return
                owners = self.owner_ids()
                if owners and str(event.get_sender_id()) not in owners:
                    return
            text = event.get_message_str() or ""
            worth, reason = moment_signals(
                prev_mood=self._last_mood,
                mood=mood,
                prev_score=self._last_score,
                score=mood_data.get("mood_score"),
                moods=self._moment_moods(),
                hooks=self._moment_hooks(),
                text=text,
                delta_threshold=self._moment_delta(),
            )
            self._last_mood = mood
            try:
                self._last_score = float(mood_data.get("mood_score"))
            except (TypeError, ValueError):
                self._last_score = None
            if not worth:
                return
            if _is_peak(reason):
                # 特别的事先记下来：等对话安静下来写进日记（不另发消息，不占第二条通道）
                self._peak = {"why": reason, "snippet": text[:60], "ts": time.time()}
            ok, why = self._moment_allowed()
            if not ok:
                logger.info(f"[说说] {reason}，但这次不发：{why}")
                return
            if self._bool_setting("moment_defer_enable", True):
                self._moment_queue.append(
                    {"mood": mood, "snippet": text, "ts": time.time(), "why": reason}
                )
                logger.info(
                    f"[说说] {reason}，先排队（{len(self._moment_queue)} 条），"
                    "等对话安静下来再合并发"
                )
                self._save_runtime()
                return
            logger.info(f"[说说] {reason}，准备发一条")
            self._spawn(self._post_moment("", snippet=text))
        except Exception:  # noqa: BLE001
            logger.debug("[说说] 触发判断失败", exc_info=True)

    # ---------- 晚安触发 ----------

    @filter.regex(GOODNIGHT_DECORATOR_RE)
    async def on_goodnight(self, event: AstrMessageEvent):
        """听到「晚安」就写日记并发空间。

        注意：这里**不** stop event，她还会照常回一句晚安。
        """
        if not bool(self.settings.get("goodnight_enable", True)):
            return
        if not event.is_private_chat():
            return
        owners = self.owner_ids()
        if owners and str(event.get_sender_id()) not in owners:
            logger.info(
                f"[日记] {event.get_sender_id()} 不是配置的主人，晚安不触发写日记"
            )
            return
        if not self._is_goodnight(event.get_message_str()):
            return
        today = datetime.now(self.tz).strftime("%Y-%m-%d")
        if self.store.today_published() and self._local_written(today):
            logger.info("[日记] 今天两篇都写过了，晚安触发跳过")
            return

        logger.info(f"[日记] 检测到晚安触发：{event.get_message_str()[:40]!r}")
        self._last_active = time.time()
        if not self._bool_setting("goodnight_quiet_enable", True):
            self._spawn(self._goodnight_job())
            return
        if not self._in_window(datetime.now(self.tz)):
            logger.info("[日记] 现在不在日记时间窗内，这次不写")
            return
        if not self._goodnight_pending:
            self._goodnight_pending = True
            self._goodnight_since = time.time()
            self._save_runtime()
            quiet = max(1, self._int_setting("goodnight_quiet_minutes", 5))
            logger.info(f"[日记] 登记晚安意图，等对话静默 {quiet} 分钟后再动笔")

    async def _goodnight_job(self) -> None:
        # 先看有没有上次没发出去的，有就补发，不重复生成
        pending = self.store.load_pending()
        if pending:
            await self._retry_pending()
            today = datetime.now(self.tz).strftime("%Y-%m-%d")
            if self.store.today_published() and self._local_written(today):
                return

        notify = bool(self.settings.get("goodnight_notify", False))
        await self.produce(mode="goodnight", dry_run=False, notify=notify)

    # ---------- 命令 ----------

    @filter.command("写日记")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_write(self, event: AstrMessageEvent):
        """立刻写今天那两篇：空间那篇发布，本地那篇只落盘。"""
        today = datetime.now(self.tz).strftime("%Y-%m-%d")
        if self.store.today_published() and self._local_written(today):
            yield event.plain_result("今天两篇都写过了，不重复写。")
            return
        yield event.plain_result("正在写，稍等……")
        report = await self.produce(mode="manual", dry_run=False)
        yield event.plain_result(report)

    @filter.command("日记预览")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_preview(self, event: AstrMessageEvent):
        """只生成不发布，用来检查口吻和长度。"""
        yield event.plain_result("正在写，稍等……")
        report = await self.produce(mode="preview", dry_run=True)
        yield event.plain_result(report)

    @filter.command("日记状态")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_status(self, event: AstrMessageEvent):
        """查看调度、Cookie 与人格状态。"""
        lines: list[str] = ["【日记插件状态】"]
        owners = self.owner_ids()

        if bool(self.settings.get("goodnight_enable", True)):
            kws = "、".join(self.goodnight_keywords())
            state = "今天已发过" if self.store.today_published() else "今天还没发"
            lines.append(f"晚安触发：开（{kws}）｜{state}")
        else:
            lines.append("晚安触发：关")
        lines.append(
            "响应 QQ：" + ("、".join(sorted(owners)) if owners else "不限制（任何好友说晚安都会写）")
        )

        cron = str(self.settings.get("publish_cron") or "").strip()
        if not self.scheduler.enabled:
            lines.append("定时兜底：关闭（只靠晚安触发）")
        else:
            nxt = self.scheduler.next_run_time()
            lines.append(f"定时兜底：{cron} ±{self.settings.get('publish_offset')} 秒")
            lines.append(f"下次执行：{nxt.strftime('%Y-%m-%d %H:%M:%S') if nxt else '未排期'}")

        lines.append(f"空跑模式：{'开（定时只生成不发布）' if self.settings.get('dry_run') else '关'}")
        ugc = self._ugc_right()
        lines.append(f"可见范围：{UGC_LABEL[str(ugc)]}")

        pending = self.store.load_pending()
        if pending:
            lines.append(f"待补发：有（写于 {pending.get('at')}）")
        else:
            lines.append("待补发：无")

        try:
            persona_id, persona_prompt = await self.writer.resolve_persona()
            lines.append(
                f"使用人格：{persona_id or '无'}（提示词 {len(persona_prompt)} 字符）"
            )
        except Exception as e:
            lines.append(f"使用人格：读取失败 {e}")

        # 说说状态
        if bool(self.settings.get("moment_enable", True)):
            used = self.store.count_today(MOMENT_MODE)
            cap = int(self.settings.get("moment_daily_cap") or 3)
            last_m = self.store.last_at(MOMENT_MODE)
            last_txt = (
                datetime.fromtimestamp(last_m).strftime("%m-%d %H:%M") if last_m else "还没发过"
            )
            lines.append(
                f"说说：开（今天 {used}/{cap} 条，上次 {last_txt}，"
                f"心情触发 {','.join(sorted(self._moment_moods())) or '无'}）"
            )
        else:
            lines.append("说说：关")

        last = self.store.last_entry()
        if last:
            lines.append(
                f"最近一篇：{last.get('at')}，{last.get('chars')} 字，"
                f"{'成功' if last.get('ok') else '未发布'}"
            )
        else:
            lines.append("最近一篇：还没有")

        bot = self._get_bot()
        self.publisher.attach_bot(bot)
        if bot is None:
            lines.append("登录状态：未找到 OneBot 客户端")
        else:
            try:
                ctx = await self.publisher.get_ctx(force=True)
                lines.append(f"登录状态：正常，uin={ctx.uin}")
            except Exception as e:
                lines.append(f"登录状态：异常（{e}）")

        yield event.plain_result("\n".join(lines))

    # ---------- 手动发说说 ----------

    @filter.command("说说")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_moment(self, event: AstrMessageEvent):
        """立刻发一条说说：/说说 [内容]"""
        raw = (event.message_str or "").strip()
        for prefix in ("/说说", "说说"):
            if raw.startswith(prefix):
                raw = raw[len(prefix):].strip()
                break
        report = await self._post_moment(raw, snippet=event.get_message_str())
        yield event.plain_result(report)