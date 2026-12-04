# -*- coding: utf-8 -*-
"""B4 收尾状态机（SurfCore 改造 · 2026-12-03）

一句话：一段对话自然结束时记一笔「收在这儿」，冷却期里不硬接；下次开口时
把「上次说到哪」带进 prompt。

设计约束（见 output\\调研\\SurfCore\\执行任务书-提示词.md §5 与交接单 §4）：
- 状态只存一份：plugin_data\\astrbot_plugin_group_chat_plus\\closure_state.json
- key 沿用插件现有 chat_key：{platform}_{group|private}_{id}
- 不调 LLM，纯规则判定；问句/求助一律不收尾
- 私聊只记录 + 注入，不做「不回」（主人 2026-12-03 定）

状态结构：
{
  "version": 1,
  "conversations": {
    "aiocqhttp_group_315556878": {
      "closed_at": 1796309000.0,
      "cooldown_until": 1796310200.0,
      "resume_hint": "上次聊到：……",
      "reason": "farewell",
      "last_user_text": "晚安"
    }
  }
}
"""

import asyncio
import json
import os
import re
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

STATE_DIR = os.path.join(
    get_astrbot_plugin_data_path(), "astrbot_plugin_group_chat_plus"
)
STATE_FILE = os.path.join(STATE_DIR, "closure_state.json")

# 显式结束语：命中即「强信号」
_FAREWELL_PATTERNS = [
    r"晚安",
    r"早睡",
    r"去睡",
    r"睡觉去",
    r"先睡",
    r"睡了(?:$|[，,。！!~…\s])",
    r"睡吧",
    r"拜拜",
    r"再见",
    r"先这样",
    r"先撤",
    r"我撤了",
    r"下了(?:$|[，,。！!~…\s])",
    r"我去忙",
    r"忙去了",
    r"回头聊",
    r"明天见",
    r"不聊了",
    r"(?<!\d)886(?!\d)",
    r"(?<!\d)88(?!\d)",
    r"安啦",
    r"安了",
    r"撤了",
]
_FAREWELL_RE = re.compile("|".join(_FAREWELL_PATTERNS))

# 提问 / 求助：命中即禁止收尾（也用于冷却期 reopen）
_QUESTION_WORDS = [
    "?",
    "？",
    "怎么",
    "为什么",
    "为啥",
    "什么",
    "啥",
    "如何",
    "几点",
    "多少",
    "哪",
    "谁",
    "能不能",
    "可不可以",
    "会不会",
    "要不要",
    "是不是",
    "有没有",
    "帮我",
    "麻烦你",
    "麻烦帮",
    "请问",
    "问一下",
    "问下",
    "告诉我",
    "你觉得呢",
]
_QUESTION_TAIL_RE = re.compile(r"[吗呢]\s*[。.…~～!！]*$")

# 从 message_str 里剥掉时间/昵称前缀
_PREFIX_RE = re.compile(r"^\[[^\]]{0,40}\]\s*")
_NAME_PREFIX_RE = re.compile(r"^[^:：\[\]]{1,24}\(ID:\d+\)[:：]\s*")
# 历史里常见的平台标记：[At:123|你] / [引用消息(...)] / [图片] / [语音] 等
_MARK_RE = re.compile(
    r"\[(?:At:[^\]]*|引用消息[^\]]*|图片[^\]]*|语音[^\]]*|文件[^\]]*|表情[^\]]*|补录[^\]]*)\]"
)


class ClosureManager:
    """收尾状态机的读写与判定（全静态/类方法，无实例状态）。"""

    enabled = True
    cooldown_seconds = 20 * 60
    ttl_seconds = 24 * 3600

    _lock = None
    _cache = None  # {key: entry} 进程内镜像，写后失效

    # ---------- 配置 ----------

    @classmethod
    def configure(cls, enabled=True, cooldown_minutes=20, ttl_hours=24):
        cls.enabled = bool(enabled)
        cls.cooldown_seconds = max(60, int(cooldown_minutes) * 60)
        cls.ttl_seconds = max(600, int(ttl_hours) * 3600)

    @classmethod
    def _get_lock(cls):
        if cls._lock is None:
            cls._lock = asyncio.Lock()
        return cls._lock

    # ---------- 持久化 ----------

    @classmethod
    def _load_raw(cls):
        try:
            if not os.path.exists(STATE_FILE):
                return {"version": 1, "conversations": {}}
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {"version": 1, "conversations": {}}
            if not isinstance(data.get("conversations"), dict):
                data["conversations"] = {}
            data.setdefault("version", 1)
            return data
        except Exception as e:
            logger.warning(f"[收尾状态机] 读取状态文件失败，按空状态处理: {e}")
            return {"version": 1, "conversations": {}}

    @classmethod
    def _save_raw(cls, data):
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, STATE_FILE)
        except Exception as e:
            logger.warning(f"[收尾状态机] 写入状态文件失败: {e}")

    @classmethod
    def _purge_expired(cls, data, now=None):
        now = now or time.time()
        conv = data.get("conversations") or {}
        dead = [
            k
            for k, v in conv.items()
            if not isinstance(v, dict)
            or now - float(v.get("closed_at", 0) or 0) > cls.ttl_seconds
        ]
        for k in dead:
            conv.pop(k, None)
        return bool(dead)

    # ---------- 查询 ----------

    @classmethod
    async def get_entry(cls, chat_key):
        """返回未过 TTL 的收盘条目；没有则 None。"""
        if not chat_key:
            return None
        async with cls._get_lock():
            data = cls._load_raw()
            if cls._purge_expired(data):
                cls._save_raw(data)
            entry = (data.get("conversations") or {}).get(chat_key)
            return dict(entry) if isinstance(entry, dict) else None

    @classmethod
    async def is_closed(cls, chat_key):
        """是否仍在收盘冷却期内（冷却到期后不再拦消息，但 hint 还能用）。"""
        entry = await cls.get_entry(chat_key)
        if not entry:
            return False
        try:
            return time.time() < float(entry.get("cooldown_until", 0) or 0)
        except Exception:
            return False

    @classmethod
    def is_closed_now(cls, chat_key):
        """同步版 is_closed，给主动对话后台循环这类不便 await 的地方用。"""
        if not chat_key:
            return False
        try:
            entry = (cls._load_raw().get("conversations") or {}).get(chat_key)
            if not isinstance(entry, dict):
                return False
            return time.time() < float(entry.get("cooldown_until", 0) or 0)
        except Exception:
            return False

    @classmethod
    async def get_hint(cls, chat_key):
        """返回可直接塞进 prompt 的「上次说到哪」块；没有则空串。"""
        entry = await cls.get_entry(chat_key)
        if not entry:
            return ""
        hint = str(entry.get("resume_hint") or "").strip()
        if not hint:
            return ""
        return (
            "【上次说到哪】（这是你们上一次聊天的落点，不是他在让你复述，"
            "接着往下聊时自然带出来就行，别当成任务清单念）\n" + hint
        )

    @classmethod
    async def is_recently_closed(cls, chat_key, within=10):
        entry = await cls.get_entry(chat_key)
        if not entry:
            return False
        try:
            return time.time() - float(entry.get("closed_at", 0) or 0) < within
        except Exception:
            return False

    # ---------- 写入 ----------

    @classmethod
    async def close(cls, chat_key, hint="", reason="farewell", last_user_text=""):
        if not chat_key:
            return None
        now = time.time()
        entry = {
            "closed_at": now,
            "cooldown_until": now + cls.cooldown_seconds,
            "resume_hint": str(hint or "").strip()[:600],
            "reason": str(reason or "")[:60],
            "last_user_text": str(last_user_text or "")[:200],
        }
        async with cls._get_lock():
            data = cls._load_raw()
            cls._purge_expired(data, now)
            data.setdefault("conversations", {})[chat_key] = entry
            cls._save_raw(data)
        return entry

    @classmethod
    async def reopen(cls, chat_key, reason="new_message"):
        if not chat_key:
            return False
        async with cls._get_lock():
            data = cls._load_raw()
            conv = data.get("conversations") or {}
            if chat_key not in conv:
                return False
            conv.pop(chat_key, None)
            cls._save_raw(data)
        logger.info(f"[收尾状态机] {chat_key} reopen（{reason}）")
        return True

    # ---------- 判定 ----------

    @staticmethod
    def is_explicit_farewell(text):
        t = (text or "").strip()
        if not t:
            return False
        # 链接 / 分享卡片不是对话，避免 URL 里的数字串撞上「88/886」
        if "http://" in t or "https://" in t:
            return False
        # 太长的一段话里夹个「晚安」不算收尾，避免误伤
        if len(t) > 120:
            return False
        return bool(_FAREWELL_RE.search(t))

    @staticmethod
    def is_question_or_request(text):
        t = (text or "").strip()
        if not t:
            return False
        if any(w in t for w in _QUESTION_WORDS):
            return True
        return bool(_QUESTION_TAIL_RE.search(t))

    @classmethod
    def should_close(cls, text):
        if not cls.enabled:
            return False
        return cls.is_explicit_farewell(text) and not cls.is_question_or_request(text)

    # ---------- resume_hint ----------

    @staticmethod
    def _clean_line(text):
        t = str(text or "").strip()
        t = _PREFIX_RE.sub("", t)
        t = _NAME_PREFIX_RE.sub("", t)
        t = _MARK_RE.sub("", t)
        t = re.sub(r"\s+", " ", t).strip()
        if len(t) > 46:
            t = t[:45] + "…"
        return t

    @classmethod
    def build_hint(cls, messages, self_id="", current_text=""):
        """从最近历史里截 2~3 句人话，压成一句「上次聊到」。"""
        lines = []
        try:
            for msg in messages or []:
                raw = getattr(msg, "message_str", None)
                if raw is None and isinstance(msg, dict):
                    raw = msg.get("message_str") or msg.get("content")
                line = cls._clean_line(raw)
                if not line:
                    continue
                lines.append(line)
        except Exception as e:
            logger.warning(f"[收尾状态机] 生成 resume_hint 失败: {e}")
        cur = cls._clean_line(current_text)
        if cur and (not lines or lines[-1] != cur):
            lines.append(cur)
        picked = [x for x in lines if x][-3:]
        if not picked:
            return ""
        return "上次聊到：" + " ｜ ".join(picked)