"""A.I.R Z：上下文装配器 + 记忆模糊化。

解决两个问题：
  1. 长对话里历史无限增长，注意力被稀释 —— 每次请求重新装配上下文：
     人格(已有 system_prompt) + 长期记忆(由 soul 注入) + 更早对话摘要 + 最近 6 轮（12 条消息）原文
  2. 太旧的记忆要么被硬删、要么原样塞给模型 —— 给快淡忘的记忆加「模糊化」：
     权重掉到 0.1 以下时只给前 26 个字，标成碎片

装配发生在 on_llm_request 的中后段（priority -300）：在 heart / memewiki / shared 等尾部注入之后，
但在 moral(-500) 和 soul 易变段(-900) 之前。它统计到的 token 含已注入的部分，不含 moral / soul 易变段。
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register

# 临时注入块：mark_as_temp 的内容只给模型看，不进对话历史
try:
    from astrbot.core.agent.message import TextPart as _TextPart
except Exception:  # noqa: BLE001
    _TextPart = None

# 临时注入块：mark_as_temp 的内容只给模型看，不进对话历史
try:
    from astrbot.core.agent.message import TextPart as _TextPart
except Exception:  # noqa: BLE001
    _TextPart = None

_DATA = Path(r"D:\AstrBot\bot\data\plugin_data\airz")
_STATE = _DATA / "state.json"
_ARCHIVE = _DATA / "archive.jsonl"
_SOUL_NOTES = Path(r"D:\AstrBot\bot\data\plugin_data\dafeiyu_soul\notes.jsonl")

# ---- 可调参数 ----
MAX_TURNS = 6           # 最近保留多少轮原文（一轮 = 一问一答）
TRIM_BATCH = 8          # 攒够这么多条再一次性裁，减少前缀缓存失效
SUMMARY_CHARS = 600     # 摘要上限（字）
TOKEN_WARN = 10000      # 注入超过这个 token 数就告警
FUZZY_PREFIX = 26       # 模糊记忆只留前几个字
FUZZY_MAX = 4           # 一次最多塞几条碎片
SUMMARY_BATCH = 8       # 攒够几条被挤出去的消息才调一次模型做摘要

# 我们往请求里注入的块的起始标记。AstrBot 会把拼过块的用户消息原样存回历史，
# 下一轮再读回来——不剥掉的话每轮复制一份，历史里 98% 会变成同一段摘要的副本。
_INJECT_MARKS = ("【更早的对话摘要】", "【模糊的记忆碎片】")
SUMMARY_BATCH = 8       # 攒够几条被挤出去的消息才调一次模型做摘要

_HALF_LIFE = {"普通": 30.0, "重要": 90.0, "非常重要": 3650.0}


def _tokens(text: str) -> int:
    """粗估 token：中文约 0.75 token/字，英文数字约 1 token/3.5 字符。"""
    cjk = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    other = len(text) - cjk
    return int(cjk * 0.75 + other / 3.5) + 1


def _text_of(content) -> str:
    """历史里的 content 可能是字符串，也可能是分段列表。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for seg in content:
            if isinstance(seg, dict) and seg.get("type") == "text":
                out.append(str(seg.get("text") or ""))
            elif isinstance(seg, str):
                out.append(seg)
        return "".join(out)
    return str(content or "")


def _clean_context_messages(messages) -> list[dict]:
    """把历史消息投影成 provider 能吃的上下文，跳过工具轮。

    历史里会有「工具轮」：assistant 的 content 是 None（只有 tool_calls），
    后面跟一条 role='tool' 的结果。原样塞回去会报
    「content is required unless role='assistant' and tool_calls is not None」，
    而且投影里没有 tool_call_id 的 tool 消息也会被 API 拒。
    这里只留纯文字轮：role 只留 user / assistant，content 是字符串或
    [{type: text, ...}] 列表，空的一律不收。
    """
    out: list[dict] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").strip().lower()
        if role not in ("user", "assistant"):
            continue
        content = m.get("content")
        if isinstance(content, str):
            if not content.strip():
                continue
            out.append({"role": role, "content": content})
            continue
        if isinstance(content, list):
            parts = [
                p
                for p in content
                if isinstance(p, dict) and str(p.get("text") or "").strip()
            ]
            if parts:
                out.append({"role": role, "content": parts})
    return out


def _strip_injected(text: str) -> str:
    """切掉历史里上一次注入的摘要块，只留用户自己说的话。"""
    cut = len(text)
    for mark in _INJECT_MARKS:
        i = text.find(mark)
        if 0 <= i < cut:
            cut = i
    return text[:cut].rstrip() if cut < len(text) else text


def _strip_content(content):
    """字符串、分段列表都剥一遍；图片等非文本段原样保留。"""
    if isinstance(content, str):
        return _strip_injected(content)
    if isinstance(content, list):
        out = []
        for seg in content:
            if isinstance(seg, dict) and seg.get("type") == "text":
                out.append(
                    {**seg, "text": _strip_injected(str(seg.get("text") or ""))}
                )
            else:
                out.append(seg)
        return out
    return content


def _load_state() -> dict:
    try:
        return json.loads(_STATE.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_state(d: dict) -> None:
    try:
        _DATA.mkdir(parents=True, exist_ok=True)
        _STATE.write_text(json.dumps(d, ensure_ascii=False, indent=2), "utf-8")
    except Exception:  # noqa: BLE001
        logger.warning("airz: 保存状态失败", exc_info=True)


def _note_weight(n: dict) -> float:
    now = time.time()
    base = float(n.get("w") or 1.0)
    last = float(n.get("last_hit") or n.get("ts") or now)
    hl = _HALF_LIFE.get(str(n.get("level") or "普通"), 30.0)
    age_days = max(0.0, (now - last) / 86400.0)
    return base * (0.5 ** (age_days / hl))


def _archive(messages: list) -> bool:
    """压缩前把原文存进「全量本」。只搬不删，翻旧账靠它。"""
    try:
        _DATA.mkdir(parents=True, exist_ok=True)
        now = time.time()
        with open(_ARCHIVE, "a", encoding="utf-8") as fh:
            for m in messages:
                if not isinstance(m, dict):
                    continue
                fh.write(
                    json.dumps(
                        {"ts": now, "role": m.get("role"), "content": m.get("content")},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        return True
    except Exception:  # noqa: BLE001
        logger.warning("airz: 归档写入失败", exc_info=True)
        return False


def _fuzzy_notes(limit: int = FUZZY_MAX) -> list[str]:
    """挑出「快忘了但还没删」的记忆，只给开头几个字。"""
    try:
        rows = [
            json.loads(line)
            for line in _SOUL_NOTES.read_text("utf-8").splitlines()
            if line.strip()
        ]
    except Exception:  # noqa: BLE001
        return []
    picked = []
    for n in rows:
        w = _note_weight(n)
        if not (0.02 <= w < 0.1):
            continue
        text = str(n.get("text") or "").strip()
        if len(text) <= FUZZY_PREFIX:
            continue
        picked.append((w, text))
    picked.sort(key=lambda x: x[0], reverse=True)
    return [f"{t[:FUZZY_PREFIX]}…" for _, t in picked[:limit]]


@register(
    "airz",
    "dafeiyu",
    "A.I.R Z 上下文装配器：摘要压缩 + 最近 6 轮（12 条） + 记忆模糊化 + 提示词体积审计",
    "1.0.0",
)
class Airz(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)

    # 优先级 -300：在 heart(-140) / memewiki(-130) / shared(-110) 之后，
    # 但在 moral(-500) 和 soul 易变段(-900) 之前，能统计到前者的注入
    @filter.on_llm_request(priority=-300)
    async def assemble(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        try:
            if event.get_group_id():
                return  # 群聊由 group_chat_plus 管上下文，这里不插手
            umo = event.unified_msg_origin
            got = await self._load(umo, str(event.get_sender_id()))
            if not got:
                return
            cid, history = got
            state = _load_state()
            if state.get("cid") != cid:
                state = {"cid": cid, "watermark": 0, "summary": ""}

            keep = MAX_TURNS * 2
            watermark = int(state.get("watermark") or 0)
            summary = str(state.get("summary") or "")
            if watermark > len(history):
                # 历史被压短了（压缩后管线只存了窗口内的）：水位归零，但摘要必须留着
                watermark = 0
                state.update({"watermark": 0})
                _save_state(state)

            # 超过 12 轮：先把要丢的原文归档，再压成摘要
            if len(history) - watermark > keep:
                old = history[watermark: len(history) - keep]
                if old and _archive(old):
                    summary = await self._summarize(summary, old, umo)
                    watermark = len(history) - keep
                    state.update({"watermark": watermark, "summary": summary})
                    _save_state(state)
                    logger.info(
                        f"airz: 归档并压缩 {len(old)} 条旧对话 -> 摘要 {len(summary)} 字"
                    )
                elif old:
                    logger.warning("airz: 归档失败，这次不压缩（不能只删不存）")

            # 重新装配：摘要进 system_prompt，原文只留最近 6 轮（12 条消息）
            recent = history[watermark:]
            # 原来的上下文里可能有文件解析结果这类 system 消息，别弄丢
            keep_sys = [
                m for m in (req.contexts or [])
                if isinstance(m, dict) and m.get("role") == "system"
            ]
            req.contexts = keep_sys + _clean_context_messages(recent)
            add = []
            if summary:
                add.append(f"【更早的对话摘要】\n{summary[:SUMMARY_CHARS]}")
            fuzzy = [x for x in _fuzzy_notes() if x[:8] not in (req.system_prompt or "")]
            if fuzzy:
                add.append(
                    "【模糊的记忆碎片】（记不太清了，别当成确定的事）\n"
                    + "\n".join(f"- {x}" for x in fuzzy)
                )
            if add:
                # 摘要每更新一次就变，放 system_prompt 会打断前缀缓存 → 挪到用户消息末尾；
                # mark_as_temp 保证只跟着这一次请求，不写进对话历史。
                block = "\n\n".join(add)
                if _TextPart is not None:
                    req.extra_user_content_parts.append(
                        _TextPart(text=block).mark_as_temp()
                    )
                else:
                    base = req.prompt if isinstance(req.prompt, str) else ""
                    req.prompt = f"{base}\n\n{block}" if base else block

            self._audit(req, len(recent))
        except Exception:  # noqa: BLE001
            logger.warning("airz: 装配上下文失败", exc_info=True)

    # ---------- 内部 ----------
    def _audit(self, req: ProviderRequest, n_msgs: int) -> None:
        sys_tokens = _tokens(req.system_prompt or "")
        ctx_tokens = sum(
            _tokens(_text_of(m.get("content"))) for m in (req.contexts or [])
        )
        prompt_tokens = _tokens(req.prompt) if isinstance(req.prompt, str) else 0
        prompt_tokens += sum(
            _tokens(getattr(p, "text", "") or "")
            for p in (getattr(req, "extra_user_content_parts", None) or [])
        )
        prompt_tokens += sum(
            _tokens(getattr(p, "text", "") or "")
            for p in (getattr(req, "extra_user_content_parts", None) or [])
        )
        total = sys_tokens + ctx_tokens + prompt_tokens
        if total > TOKEN_WARN:
            logger.warning(
                f"警告：上下文过胖，注意力被稀释！"
                f"合计约 {total} token（系统提示 {sys_tokens} + 历史 {ctx_tokens}"
                f" + 本轮 {prompt_tokens}），阈值 {TOKEN_WARN}。"
            )
        else:
            logger.debug(
                f"airz: 上下文约 {total} token（系统 {sys_tokens} + "
                f"{n_msgs} 条历史 {ctx_tokens} + 本轮 {prompt_tokens}）"
            )

    async def _load(self, umo: str, sender: str):
        cm = self.context.conversation_manager
        cid = await cm.get_curr_conversation_id(umo)
        if not cid:
            return None
        conv = await cm.get_conversation(umo, cid)
        if not conv:
            return None
        try:
            history = json.loads(conv.history or "[]")
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(history, list):
            return None
        return cid, history

    async def _summarize(self, old_summary: str, messages: list, umo: str = "") -> str:
        lines = []
        for m in messages:
            m_role = str(m.get("role") or "").strip().lower()
            if m_role not in ("user", "assistant"):
                continue  # 工具轮不参与摘要，免得把工具返回抄进去
            role = "他" if m_role == "user" else "我"
            # 先剥掉我们自己的注入块，免得摘要里再摘要、越滚越虚
            text = _strip_injected(_text_of(m.get("content"))).strip()
            if text:
                lines.append(f"{role}：{text[:200]}")
        chat = "\n".join(lines)[-4000:]
        if not chat:
            return old_summary
        prompt = (
            "把下面这段更早的对话压成摘要。要求：\n"
            "1. 保留发生了什么、他的状态和情绪、约定、没说完的事；\n"
            "2. 用「他」和「我」，别用「用户」「机器人」；\n"
            "3. 不超过 400 字，不用列表，不评论。\n"
        )
        if old_summary:
            prompt += f"\n已经有一段更早的摘要：\n{old_summary[:600]}\n\n把新旧合并成一段。\n"
        prompt += f"\n对话：\n{chat}"
        try:
            provider = await self.context.get_using_provider_async()
            if not provider:
                return old_summary
            resp = await provider.text_chat(prompt=prompt)
            text = (getattr(resp, "completion_text", "") or "").strip()
            return text[:SUMMARY_CHARS] or old_summary
        except Exception:  # noqa: BLE001
            logger.debug("airz: 摘要失败", exc_info=True)
            return old_summary

    # ---------- 看看现在装配成什么样 ----------
    @filter.command("上下文")
    async def ctx_cmd(self, event: AstrMessageEvent):
        """看当前上下文装配情况。"""
        umo = event.unified_msg_origin
        got = await self._load(umo, str(event.get_sender_id()))
        if not got:
            yield event.plain_result("还没有对话记录。")
            return
        cid, history = got
        state = _load_state()
        if state.get("cid") != cid:
            state = {"summary": "", "buffer": []}
        keep = MAX_TURNS * 2
        recent = history[-keep:]
        buf = state.get("buffer") or []
        fuzzy = _fuzzy_notes()
        yield event.plain_result(
            f"总历史 {len(history)} 条\n"
            f"装配：摘要 {len(state.get('summary') or '')} 字 + 最近 {len(recent)} 条"
            f"（上限 {keep}）\n"
            f"待摘要 {len(buf)} 条（攒到 {SUMMARY_BATCH} 条自动压）\n"
            f"模糊碎片 {len(fuzzy)} 条\n"
            f"归档本：{_ARCHIVE.name}"
        )
