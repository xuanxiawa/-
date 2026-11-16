"""体检：把踩过的坑写成 8 项自动检查。

规则来自《系统总纲》§8.1（2026-11-06 版）：

| 检查 | 判定 |
|---|---|
| 注入预算 | 总预算 ≠ 各来源配额和 → ❌ |
| 情绪单一来源 | 近 2 小时有假情绪 → ❌；2–24 小时有 → ⚠️ |
| 心情自洽 | 「困」但精力不低 → ❌ |
| 梗库 | 与 memes.db 重复 → ❌；>80% 没用过 → ⚠️ |
| 人格工具名 | 人格里写了未注册的工具 → ❌ |
| 缓存 | 命中率 <50% → ⚠️ |
| 语音后端 | 9880 不通且没进程 → ❌；进程在但端口没起 → ⚠️ |
| DSH cookie | ≥ 8 页（32,768B）→ ❌；6–8 页 → ⚠️（空库基线就是 5 页，不能按 20KB 判） |

运行时机：`/体检` 立刻；重启后 20 秒；每天 04:40 那一档（循环每 10 分钟查一次）。
异常只写日志，不往群里发——除非主人自己发 `/体检`。

说明：2026-11-06 DSH 更新事故后本插件源码丢失，这里按总纲规则重建；
判定口径与原始实现可能略有差异，细节都写进日志，方便对账后微调。
"""
from __future__ import annotations

import asyncio
import importlib.util as _ilu
import io
import json
import os
import re
import socket
import sqlite3
import time
from datetime import datetime

import psutil

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

_BOT = r"D:\AstrBot\bot\data"
_DATA = os.path.join(_BOT, "plugin_data")
_HEART = os.path.join(_DATA, "heart")
_SOUL = os.path.join(_DATA, "dafeiyu_soul")
_MEMES_DB = r"D:\大肥鱼-data\dsh-plugins\dsh-memewiki\data\memes.db"
_DB = os.path.join(_BOT, "data_v4.db")
_GSV_PORT = 9880

# DSH 的登录 cookie 库（坑 13：攒到请求头 16KB 后服务端回 431，DSH 永久打不开）。
# 2026-11-15 实测：几乎空的库就是 5 页 / 20,480 字节（11-14 升级前的备份正是这个大小，里面只有 1 条
# cookie），所以按「页数」判，不按字节数——否则基线会被误报成告警。
# 历史对照：8 页 / 32,768 字节 = 35 条；约 11 页 / 45,056 字节 ≈ 72 条 = 431 线。
_COOKIE = os.path.join(
    os.environ.get("APPDATA", ""), "@deepseek-ai", "dsh-desktop", "Network", "Cookies"
)
_COOKIE_WARN = 24576  # 6 页：开始增长（基线 5 页）
_COOKIE_BAD = 32768  # 8 页：历史危险点
_COOKIE_DEAD = 45056  # 11 页：约 72 条，431 风险区


def _load_budget():
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "astrbot_plugin_dafeiyu_soul",
        "prompt_budget.py",
    )
    spec = _ilu.spec_from_file_location("dafeiyu_prompt_budget", path)
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _read_json(path: str, default=None):
    try:
        with io.open(path, encoding="utf-8-sig") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return default


class Result:
    def __init__(self, name: str, level: str, detail: str):
        self.name, self.level, self.detail = name, level, detail

    @property
    def icon(self) -> str:
        return {"ok": "✅", "warn": "⚠️", "bad": "❌"}[self.level]


@register("doctor", "dafeiyu", "把踩过的坑写成检查：注入预算恒等式 / 假情绪 / 心情自洽 / 梗库重复 / 人格工具名 / 缓存 / 语音后端 / DSH cookie", "1.1.0")
class Doctor(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self.config = config or {}
        self._last_daily = ""
        self._task: asyncio.Task | None = None

    # ------------------------------------------------ 生命周期
    async def initialize(self) -> None:
        self._task = asyncio.create_task(self._schedule(), name="doctor-schedule")
        logger.info("doctor: 体检调度已启动（启动后 20 秒 + 每天 04:40）")

    async def terminate(self) -> None:
        if self._task:
            self._task.cancel()

    async def _schedule(self) -> None:
        await asyncio.sleep(20)
        await self._run_and_log("启动")
        while True:
            await asyncio.sleep(600)
            now = datetime.now()
            if now.hour == 4 and 40 <= now.minute <= 49:
                stamp = now.strftime("%Y-%m-%d")
                if stamp != self._last_daily:
                    self._last_daily = stamp
                    await self._run_and_log("04:40")

    async def _run_and_log(self, tag: str) -> None:
        try:
            results = await asyncio.to_thread(self.check_all)
            bad = [r for r in results if r.level != "ok"]
            if not bad:
                logger.info("体检(%s)：全绿", tag)
            else:
                logger.warning("体检(%s)：%d 项异常", tag, len(bad))
                for r in bad:
                    logger.warning("  %s %s：%s", r.icon, r.name, r.detail)
        except Exception:  # noqa: BLE001
            logger.exception("体检(%s) 跑挂了", tag)

    # ------------------------------------------------ 检查项
    def check_all(self) -> list[Result]:
        checks = [
            self.check_budget,
            self.check_fake_emotion,
            self.check_mood,
            self.check_memes,
            self.check_persona_tools,
            self.check_cache,
            self.check_voice,
            self.check_dsh_cookie,
        ]
        out: list[Result] = []
        for fn in checks:
            try:
                out.append(fn())
            except Exception as exc:  # noqa: BLE001
                out.append(Result(getattr(fn, "__name__", "未知"), "warn", f"检查本身报错：{exc}"))
        return out

    def check_budget(self) -> Result:
        b = _load_budget()
        quotas = dict(getattr(b, "QUOTAS", {}))
        total = int(getattr(b, "TOTAL_BUDGET", 0))
        s = sum(int(v) for v in quotas.values())
        detail = " + ".join(f"{k}:{v}" for k, v in quotas.items()) + f" = {s} / 总预算 {total}"
        return Result("注入预算", "ok" if s == total else "bad", detail)

    # 红线 3（2026-11-08 改按「证据」判，不再按名字一锅端）：
    # 每条事件都必须能回答「他这句话 / 这段互动里有什么」。
    # 「有点累」是 streak % 10 纯计数造的事件，已从 heart 删掉，再出现就是回潮。
    _RETIRED_KINDS = {"有点累"}
    _NIGHT_KIND = "深夜陪伴"
    # 这几类事件的依据是「时间」（多久没说话），本来就没有聊天原文
    _TIME_KINDS = {"被晾", "深夜陪伴"}

    def check_fake_emotion(self) -> Result:
        path = os.path.join(_HEART, "emotions.jsonl")
        now = time.time()
        try:
            with io.open(path, encoding="utf-8") as fh:
                lines = fh.readlines()[-800:]
        except Exception:  # noqa: BLE001
            return Result("情绪单一来源", "warn", "读不到 emotions.jsonl")
        recent = []
        retired = 0
        nights = []
        for line in lines:
            try:
                ev = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            try:
                ts = float(ev.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            kind = str(ev.get("kind") or "")
            age = now - ts
            if age <= 7200:
                recent.append(ev)
            if age <= 86400 and kind in self._RETIRED_KINDS:
                retired += 1
            if age <= 86400 and kind == self._NIGHT_KIND:
                nights.append(ts)
        no_src = [
            e
            for e in recent
            if not str(e.get("src") or "").strip()
            and str(e.get("kind") or "") not in self._TIME_KINDS
        ]
        nights.sort()
        dup_night = any(b - a < 3600 for a, b in zip(nights, nights[1:]))
        if no_src:
            return Result("情绪单一来源", "bad", f"近 2 小时 {len(no_src)} 条事件没有原文依据")
        if retired:
            return Result("情绪单一来源", "bad", f"近 24 小时 {retired} 条已退役的计数型事件（有点累）")
        if dup_night:
            return Result("情绪单一来源", "bad", "深夜陪伴 1 小时内出现了两次")
        return Result("情绪单一来源", "ok", f"近 2 小时 {len(recent)} 条事件都有原文依据")

    def check_mood(self) -> Result:
        st = _read_json(os.path.join(_HEART, "state.json"), {}) or {}
        mood = str(st.get("mood") or "")
        energy = float(st.get("energy") or 0.0)
        inner = st.get("inner") or {}
        tier = inner.get("tier")
        # 《系统维护手册》§二.3
        if isinstance(tier, (int, float)) and tier <= 1 and mood in ("开心", "兴奋", "黏人"):
            return Result("心情自洽", "bad", f"tier={tier} 不该是「{mood}」")
        if isinstance(tier, (int, float)) and tier >= 5 and mood in ("委屈", "难过"):
            return Result("心情自洽", "bad", f"tier={tier} 不该是「{mood}」")
        if "困" in mood and energy > 0.5:
            return Result("心情自洽", "bad", f"mood={mood} 但 energy={energy:.2f}")
        return Result("心情自洽", "ok", f"mood={mood} energy={energy:.2f} tier={tier}")

    def check_memes(self) -> Result:
        learned = _read_json(os.path.join(_SOUL, "memes_learned.json"), []) or []
        if not isinstance(learned, list):
            return Result("梗库", "warn", "memes_learned.json 结构不对")
        terms = [str(x.get("term") or "").strip().lower() for x in learned if isinstance(x, dict)]
        terms = [t for t in terms if t]
        dup = 0
        try:
            con = sqlite3.connect(f"file:{_MEMES_DB}?mode=ro", uri=True, timeout=3)
            cur = con.cursor()
            for t in terms:
                if cur.execute("select 1 from memes where lower(title)=? limit 1", (t,)).fetchone():
                    dup += 1
            con.close()
        except Exception:  # noqa: BLE001
            return Result("梗库", "warn", "打不开 memes.db，跳过查重")
        unused = sum(1 for x in learned if isinstance(x, dict) and int(x.get("hits") or 0) == 0)
        ratio = unused / max(1, len(learned))
        if dup:
            return Result("梗库", "bad", f"{len(terms)} 条里有 {dup} 条和 memes.db 重复")
        if ratio > 0.8:
            return Result("梗库", "warn", f"{unused}/{len(learned)} 条从没用过（{ratio:.0%}）")
        return Result("梗库", "ok", f"{len(learned)} 条，未重复，未用 {unused} 条")

    def check_persona_tools(self) -> Result:
        prompt = ""
        try:
            con = sqlite3.connect(f"file:{_DB}?mode=ro", uri=True, timeout=3)
            cur = con.cursor()
            row = cur.execute(
                "select system_prompt from personas order by length(system_prompt) desc limit 1"
            ).fetchone()
            prompt = (row[0] if row else "") or ""
            con.close()
        except Exception:  # noqa: BLE001
            return Result("人格工具名", "warn", "读不到人格提示词")
        try:
            mgr = self.context.get_llm_tool_manager()
            tools = mgr.get_full_tool_set()
            names = {getattr(t, "name", "") for t in tools}
        except Exception:  # noqa: BLE001
            names = set()
        mentioned = set(re.findall(r"`([a-z][a-z0-9_]{3,})`", prompt))
        mentioned |= {t for t in re.findall(r"\b([a-z][a-z0-9]*_[a-z0-9_]+)\b", prompt)}
        candidates = {t for t in mentioned if "_" in t}
        missing = sorted(t for t in candidates if names and t not in names)
        if not names:
            return Result("人格工具名", "warn", "拿不到已注册工具列表")
        if missing:
            return Result("人格工具名", "bad", "人格提到但没注册：" + "、".join(missing[:6]))
        return Result("人格工具名", "ok", f"人格提到 {len(candidates)} 个工具，均已注册")

    def check_cache(self) -> Result:
        try:
            con = sqlite3.connect(f"file:{_DB}?mode=ro", uri=True, timeout=3)
            cur = con.cursor()
            rows = cur.execute(
                "select token_input_other, token_input_cached from provider_stats "
                "where status='completed' order by id desc limit 200"
            ).fetchall()
            con.close()
        except Exception:  # noqa: BLE001
            return Result("缓存", "warn", "读不到 provider_stats")
        other = sum(int(r[0] or 0) for r in rows)
        cached = sum(int(r[1] or 0) for r in rows)
        total = other + cached
        if total <= 0:
            return Result("缓存", "warn", "最近 200 次没有可用的 token 统计")
        rate = cached / total
        level = "ok" if rate >= 0.5 else "warn"
        return Result("缓存", level, f"近 200 次命中率 {rate:.0%}（cached {cached} / {total}）")

    def check_voice(self) -> Result:
        up = False
        try:
            with socket.create_connection(("127.0.0.1", _GSV_PORT), timeout=1.5):
                up = True
        except Exception:  # noqa: BLE001
            up = False
        proc = False
        for p in psutil.process_iter(["name", "cmdline"]):
            try:
                cl = " ".join(p.info.get("cmdline") or [])
                if "api_v2" in cl or ("python" in (p.info.get("name") or "").lower() and "gpt-sovits" in cl.lower()):
                    proc = True
                    break
            except Exception:  # noqa: BLE001
                continue
        if up:
            return Result("语音后端", "ok", f"9880 在监听")
        if proc:
            return Result("语音后端", "warn", "GSV 进程在，但 9880 还没起来（冷启动约 1 分钟）")
        return Result("语音后端", "bad", "9880 不通，GSV 进程也不在")

    def check_dsh_cookie(self) -> Result:
        # 只读文件大小；DSH 运行中文件被它独占锁住，读不了内容，但元数据（大小）可以。
        try:
            size = os.path.getsize(_COOKIE)
        except Exception:  # noqa: BLE001
            return Result("DSH cookie", "ok", "没有 DSH cookie 文件（未安装或已清）")
        pages = (size + 4095) // 4096
        detail = f"{pages} 页 / {size} 字节"
        if size >= _COOKIE_DEAD:
            return Result("DSH cookie", "bad", detail + "，已到 431 风险区；彻底退出 DSH 后清")
        if size >= _COOKIE_BAD:
            return Result("DSH cookie", "bad", detail + "，到历史危险点；下次退出 DSH 时清")
        if size >= _COOKIE_WARN:
            return Result("DSH cookie", "warn", detail + "，开始增长（基线 5 页）")
        return Result("DSH cookie", "ok", detail + "，基线 5 页")

    # ------------------------------------------------ 命令
    # AstrBot 的唤醒阶段：群聊会把 wake_prefix（"/"）剥掉，私聊分支不剥。
    # 所以私聊发 "/体检" 时 message_str 仍是 "/体检"，只注册 "体检" 匹配不上，
    # 消息会掉进 LLM 变成闲聊。这里把带斜杠的写法也注册一份。
    @filter.command("体检")
    async def cmd_check(self, event: AstrMessageEvent):
        async for r in self._check_reply(event):
            yield r

    @filter.command("/体检")
    async def cmd_check_slash(self, event: AstrMessageEvent):
        async for r in self._check_reply(event):
            yield r

    async def _check_reply(self, event: AstrMessageEvent):
        results = await asyncio.to_thread(self.check_all)
        bad = [r for r in results if r.level != "ok"]
        if not bad:
            yield event.plain_result(f"体检：全绿 ✅ {len(results)}/{len(results)}")
            return
        lines = [f"体检：{len(bad)} 项异常（共 {len(results)} 项）", ""]
        for r in results:
            lines.append(f"{r.icon} {r.name}：{r.detail}")
        yield event.plain_result("\n".join(lines))
