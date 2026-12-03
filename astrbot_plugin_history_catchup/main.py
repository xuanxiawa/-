"""上线补历史（B2）：NapCat 掉线期间他发的私聊，重连后补进会话上下文。

背景（坑 57）：OneBot 不补发离线私聊——NapCat 一掉线，那几十秒里他发的话
永远进不了 AstrBot，她也永远不知道自己漏了什么。2026-12-03 实测：掉线窗口
里的消息在 NapCat 本地库里躺着（`get_friend_msg_history` 能拉出来），所以
可以事后补进上下文。

做法：
- 直连 NapCat WebUI 的调试 API（127.0.0.1:6099，只读），拉最近联系人 → 取
  最近 50 条历史；**不写任何 NapCat 配置、不重启**。
- 水位：本插件上次补到的消息时间（state.json），第一次运行时从会话历史里的
  `Current datetime:` 推；再按 message_id + 会话里已有文本去重。
- 只把缺口里**他发的**消息追加进当前会话历史，前缀 `[补录 HH:MM]`；
  **不调用 LLM、不发送任何消息**。
- 触发：AstrBot 启动后 60 秒；以及每条主人私聊进来时（20 秒防抖）。

依据：`D:\\大肥鱼-data\\output\\调研\\SurfCore\\probe-history-20261203.md`
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

try:  # 与 airz 同款：拿不到就退化成拼 system_prompt
    from astrbot.core.agent.message import TextPart as _TextPart
except Exception:  # noqa: BLE001
    _TextPart = None

PLATFORM_ID = "qq_dafeiyu"
OWNER_ID = "3448098168"      # 白名单：只补主人的私聊
BOT_ID = "1758623728"        # 风铃号（她自己的消息不进补录）

# NapCat WebUI（本机固定端口，配置在 D:\AstrBot\NapCat\napcat\config\webui.json）。
# 这是 NapCat 的配置路径，不是用户数据；换机器/换端口时改这两行。
NAP_CAT_WEBUI = "http://127.0.0.1:6099"
NAP_CAT_WEBUI_CFG = Path(r"D:\AstrBot\NapCat\napcat\config\webui.json")

_CRED = ""
_CRED_EXPIRES = 0.0
_ADAPTER = ""

MAX_CATCHUP = 50             # 一次最多补 50 条（任务书要求）
TOLERANCE_S = 5.0            # 水位容差
MIN_INTERVAL_S = 1.0         # 同一秒内的连发只拉一次
RECENT_OK_S = 600.0          # 最近一次补录成功在 10 分钟内，可直接推进水位
STARTUP_DELAY_S = 60.0
FIRST_RUN_WINDOW_S = 1800.0  # 第一次跑、又没有会话时间可推时，只看最近 30 分钟

_DATETIME_RE = re.compile(r"Current datetime:\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2})")


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _http_post_json(url: str, payload: dict, headers: dict | None = None) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hdrs = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - 本机 127.0.0.1
        return json.loads(resp.read().decode("utf-8"))


def _napcat_call(action: str, params: dict) -> dict:
    """走 NapCat WebUI 调试 API 调一个 OneBot action（同步，放到线程里跑）。

    Credential 1 小时有效，缓存 50 分钟；debug 适配器名也缓存——否则每条私聊
    都登录一次，会撞 WebUI 的 loginRate=10/min。
    """
    now = time.time()
    global _CRED_EXPIRES, _CRED, _ADAPTER
    if not _CRED or now >= _CRED_EXPIRES:
        token = json.loads(NAP_CAT_WEBUI_CFG.read_text(encoding="utf-8"))["token"]
        login = _http_post_json(
            f"{NAP_CAT_WEBUI}/api/auth/login",
            {"hash": _sha256_hex(token + ".napcat")},
        )
        if login.get("code") != 0:
            raise RuntimeError(f"NapCat WebUI 登录失败: {login.get('message')}")
        _CRED = login["data"]["Credential"]
        _CRED_EXPIRES = now + 3000
        _ADAPTER = ""
    auth = {"Authorization": f"Bearer {_CRED}"}
    if not _ADAPTER:
        created = _http_post_json(f"{NAP_CAT_WEBUI}/api/Debug/create", {}, auth)
        if created.get("code") != 0:
            raise RuntimeError(f"NapCat Debug create 失败: {created.get('message')}")
        _ADAPTER = created["data"]["adapterName"]
    resp = _http_post_json(
        f"{NAP_CAT_WEBUI}/api/Debug/call/{_ADAPTER}",
        {"action": action, "params": params},
        auth,
    )
    if resp.get("code") != 0:
        raise RuntimeError(f"NapCat {action} 失败: {resp.get('message')}")
    return resp


def _msg_text(msg: dict) -> str:
    """把 OneBot 消息段拍成一行文字（图/语音用占位，够模型理解上下文）。"""
    out: list[str] = []
    for seg in msg.get("message") or []:
        seg_type = seg.get("type")
        data = seg.get("data") or {}
        if seg_type == "text":
            out.append(str(data.get("text") or ""))
        elif seg_type == "image":
            out.append("[图片]")
        elif seg_type == "record":
            out.append("[语音]")
        elif seg_type == "face":
            out.append("[表情]")
        elif seg_type == "reply":
            out.append("[引用]")
        elif seg_type == "file":
            out.append("[文件]")
        elif seg_type == "at":
            out.append(f"@{data.get('qq') or ''}")
        else:
            out.append(f"[{seg_type}]")
    return "".join(out).strip()


def _raw_text(content) -> str:
    """把 content 里所有 text 段直接拼起来（含 <system_reminder> 这类注入块）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(item.get("text") or "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        )
    return ""


def _content_text(content) -> str:
    """会话历史里 content 可能是字符串，也可能是 [{type:text,text:...}] 列表。

    系统注入块（`<system_reminder>` / `<image_caption>`）单独成段，丢掉不算正文。
    """
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "text":
                continue
            text = str(item.get("text") or "")
            if text.lstrip().startswith("<"):
                continue
            parts.append(text)
        return "".join(parts).strip()
    return ""


@register(
    "history_catchup",
    "dafeiyu",
    "上线补历史：NapCat 掉线期间的私聊，重连后补进上下文，不触发回复",
    "1.0.0",
)
class HistoryCatchup(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self._dir = Path(get_astrbot_plugin_data_path()) / "history_catchup"
        self._dir.mkdir(parents=True, exist_ok=True)
        self._state_file = self._dir / "state.json"
        self._audit_file = self._dir / "catchup.jsonl"
        self._lock = asyncio.Lock()
        self._last_run = 0.0
        self._last_ok = 0.0
        self._tasks: list[asyncio.Task] = []

    # ---------- 生命周期 ----------
    @filter.on_astrbot_loaded()
    async def on_loaded(self):
        task = asyncio.create_task(self._startup_catchup())
        self._tasks.append(task)

    async def _startup_catchup(self):
        await asyncio.sleep(STARTUP_DELAY_S)
        try:
            await self._catchup("startup")
        except Exception:  # noqa: BLE001
            logger.warning("catchup: 启动补录失败", exc_info=True)

    # ---------- 说明：这一轮上下文里有 [补录] 时，告诉她那是真的 ----------
    # 2026-12-03 实测：补录进历史后，她仍说「翻不到 / 你发的我没收到」——模型把
    # `[补录 22:08]` 当成系统注记，而不是他说过的话。这里每轮临时补一句说明
    # （mark_as_temp，不进历史、不动 system prompt 前缀缓存）。
    @filter.on_llm_request(priority=-250)
    async def explain_catchup(self, event: AstrMessageEvent, req: ProviderRequest):
        try:
            if event.get_group_id():
                return
            texts = [
                _raw_text(m.get("content"))
                for m in (req.contexts or [])[-16:]
                if isinstance(m, dict) and m.get("role") == "user"
            ]
            if not any("[补录 " in t for t in texts):
                return
            note = (
                "【补录说明】历史里标着 [补录 HH:MM] 的消息，是你掉线/离线期间他发来的原话"
                "（你当时没收到，刚补进上下文）。当成他确实说过的话正常回应，"
                "别再说「没收到」「翻不到」，也别让他重发。"
            )
            if _TextPart is not None:
                req.extra_user_content_parts.append(_TextPart(text=note).mark_as_temp())
            else:
                req.system_prompt = (req.system_prompt or "") + "\n\n" + note
            logger.debug("catchup: 已注入补录说明")
        except Exception:  # noqa: BLE001
            logger.debug("catchup: 注入补录说明失败", exc_info=True)

    # ---------- 触发：每条主人私聊前 ----------
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE, priority=150)
    async def on_private_message(self, event: AstrMessageEvent):
        try:
            if event.get_platform_id() != PLATFORM_ID:
                return
            if str(event.get_sender_id()) != OWNER_ID:
                return
            event_ts = float(
                getattr(event.message_obj, "timestamp", 0)
                or getattr(event, "created_at", 0)
                or 0
            )
            mid = str(getattr(event.message_obj, "message_id", "") or "")
            # 在线收到的消息，id 先记账：同一串连发里前一条还没写进会话时，
            # 文本去重会漏（2026-12-03 22:38 实测），靠 id 才拦得住。
            self._note_seen(mid)
            now = time.time()
            if now - self._last_run >= MIN_INTERVAL_S:
                ok = await self._catchup(
                    "private_message",
                    umo=event.unified_msg_origin,
                    trigger_id=mid,
                    trigger_ts=event_ts,
                )
                if ok:
                    self._last_ok = now
            elif now - self._last_ok <= RECENT_OK_S and event_ts > 0:
                # 刚补过、这条是正常在线收到的：把水位推到它。
                # 不推的话，下一轮补录会把「已经在线收到并回复过」的消息当成缺口
                # 再补一遍（2026-12-03 22:31 实测：3 条 22:30 的消息被重复补进）。
                self._advance_watermark(event_ts)
        except Exception:  # noqa: BLE001 - 补录失败不许影响正常回复
            logger.debug("catchup: 私聊补录失败", exc_info=True)

    def _note_seen(self, mid: str) -> None:
        """把在线收到的 message_id 记进 seen_ids，补录时按 id 跳过。"""
        if not mid:
            return
        state = self._load_state()
        seen = [str(x) for x in (state.get("seen_ids") or [])]
        if mid in seen:
            return
        seen.append(mid)
        state["version"] = 1
        state["seen_ids"] = seen[-500:]
        self._save_state(state)

    def _advance_watermark(self, ts: float) -> None:
        """把水位推到 ts（只进不退），用于正常在线收到的消息。"""
        if ts <= 0:
            return
        state = self._load_state()
        if float(state.get("watermark") or 0.0) >= ts:
            return
        state["version"] = 1
        state["watermark"] = ts
        self._save_state(state)

    # ---------- 主流程 ----------
    async def _catchup(
        self,
        reason: str,
        umo: str | None = None,
        trigger_id: str = "",
        trigger_ts: float = 0.0,
    ) -> bool:
        async with self._lock:
            self._last_run = time.time()
            umo = umo or f"{PLATFORM_ID}:FriendMessage:{OWNER_ID}"
            state = self._load_state()

            recent = await asyncio.to_thread(
                _napcat_call, "get_recent_contact", {"count": 20}
            )
            contacts = (recent.get("data") or {}).get("data") or []
            contact = next(
                (c for c in contacts if str(c.get("peerUin")) == OWNER_ID), None
            )
            anchor = str(contact.get("msgId") or "") if contact else ""
            if not anchor:
                logger.info("catchup: 最近联系人里没有主人，跳过（%s）", reason)
                return False

            hist = await asyncio.to_thread(
                _napcat_call,
                "get_friend_msg_history",
                {
                    "user_id": OWNER_ID,
                    "message_seq": anchor,
                    "count": MAX_CATCHUP,
                    "reverse_order": True,
                },
            )
            messages = ((hist.get("data") or {}).get("data") or {}).get("messages") or []
            if not messages:
                return False

            newest_ts = max(float(m.get("time") or 0) for m in messages)
            conv_texts = await self._conversation_texts(umo)

            watermark = float(state.get("watermark") or 0.0)
            if watermark <= 0:
                watermark = (
                    await self._conversation_watermark(umo)
                    or time.time() - FIRST_RUN_WINDOW_S
                )

            seen = set(str(x) for x in (state.get("seen_ids") or []))
            candidates: list[tuple[float, str, str]] = []
            for msg in messages:
                mid = str(msg.get("message_id") or "")
                sender = str((msg.get("sender") or {}).get("user_id") or "")
                ts = float(msg.get("time") or 0)
                if sender == BOT_ID:
                    continue
                if mid and (mid in seen or mid == trigger_id):
                    continue
                if ts <= watermark - TOLERANCE_S:
                    continue
                text = _msg_text(msg)
                if not text or text.startswith("/"):
                    continue
                if any(text in existing for existing in conv_texts):
                    continue
                candidates.append((ts, mid, text))

            candidates.sort(key=lambda x: x[0])
            candidates = candidates[-MAX_CATCHUP:]

            wrote = 0
            if candidates:
                wrote = await self._append_to_history(umo, candidates)

            state["version"] = 1
            # 水位要同时盖住「拉到的最新一条」和「触发本次补录的那条」（后者可能
            # 还没写进本地库，但它是在线收到的，绝不能再被当成缺口补一遍）
            state["watermark"] = max(
                float(state.get("watermark") or 0.0), newest_ts, trigger_ts
            )
            state["seen_ids"] = (
                list(state.get("seen_ids") or []) + [c[1] for c in candidates if c[1]]
            )[-500:]
            state["last_run"] = time.time()
            self._save_state(state)

            record = {
                "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                "reason": reason,
                "umo": umo,
                "anchor": anchor,
                "watermark": watermark,
                "fetched": len(messages),
                "candidates": len(candidates),
                "wrote": wrote,
                "ids": [c[1] for c in candidates],
                "texts": [c[2] for c in candidates],
            }
            self._audit(record)
            if candidates:
                logger.info(
                    "catchup: %s 补进 %d 条（候选 %d，拉取 %d）",
                    reason, wrote, len(candidates), len(messages),
                )
            else:
                logger.debug(
                    "catchup: %s 无缺口（拉取 %d，水位 %.0f）", reason, len(messages), watermark
                )
            return True

    async def _conversation_texts(self, umo: str) -> list[str]:
        """当前会话历史里已有的用户消息文本（用来防重复补录）。"""
        history = await self._load_history(umo)
        texts: list[str] = []
        for item in history[-40:]:
            if item.get("role") != "user":
                continue
            text = _content_text(item.get("content"))
            if text:
                texts.append(text)
        return texts

    async def _conversation_watermark(self, umo: str) -> float | None:
        """从会话历史里的 `Current datetime:` 推「她最后一次看到消息」的时间。"""
        history = await self._load_history(umo)
        latest: float | None = None
        for item in history[-40:]:
            text = _raw_text(item.get("content"))
            for raw in _DATETIME_RE.findall(text):
                try:
                    ts = datetime.strptime(raw, "%Y-%m-%d %H:%M").timestamp()
                except ValueError:
                    continue
                latest = ts if latest is None else max(latest, ts)
        return latest

    async def _load_history(self, umo: str) -> list[dict]:
        try:
            cm = self.context.conversation_manager
            cid = await cm.get_curr_conversation_id(umo)
            if not cid:
                return []
            conv = await cm.get_conversation(umo, cid)
            return json.loads(conv.history or "[]") if conv else []
        except Exception:  # noqa: BLE001
            return []

    async def _append_to_history(
        self, umo: str, candidates: list[tuple[float, str, str]]
    ) -> int:
        cm = self.context.conversation_manager
        cid = await cm.get_curr_conversation_id(umo)
        if not cid:
            logger.info("catchup: 会话还没有 conversation，跳过写入（%s）", umo)
            return 0
        conv = await cm.get_conversation(umo, cid)
        history = json.loads(conv.history or "[]") if conv else []
        for ts, _mid, text in candidates:
            hhmm = datetime.fromtimestamp(ts).strftime("%H:%M")
            history.append(
                {
                    "role": "user",
                    "content": [{"type": "text", "text": f"[补录 {hhmm}] {text}"}],
                }
            )
        await cm.update_conversation(umo, cid, history=history)
        return len(candidates)

    # ---------- 状态 / 审计 ----------
    def _load_state(self) -> dict:
        try:
            return json.loads(self._state_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _save_state(self, state: dict) -> None:
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._state_file)

    def _audit(self, record: dict) -> None:
        try:
            with self._audit_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            logger.debug("catchup: 写审计失败", exc_info=True)