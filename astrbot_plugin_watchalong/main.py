"""陪看：主人看 B 站（客户端或网页）时，她也跟着看，并且会主动搭话。

- 每 60 秒看一眼前台窗口，标题里带 bilibili / 哔哩哔哩 才算
- 连续两次都在看同一个东西（约 2 分钟），才截一张图让视觉模型描述
- 只在新视频出现时评论一次，15 分钟冷却，凌晨静音
- 当前在看的标题会写进 watching.json，聊天时作为背景注入
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
import os
import re
import time
from ctypes import wintypes
from datetime import datetime

from astrbot.api import logger, llm_tool
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, register
from astrbot.core.message.message_event_result import MessageChain

_VISION_CFG = r"D:\AstrBot\bot\data\config\astrbot_plugin_screen_eye_config.json"
_STATE = r"D:\AstrBot\watching.json"
_UMO = r"D:\AstrBot\watch-last-umo.txt"
_LOG = r"D:\AstrBot\watchalong.log"
# 她主动安利过的片单（外部写入的 jsonl）；没有这个文件就当作没安利过
_RECOMMENDED = r"D:\AstrBot\watching-recommended.jsonl"

_u = ctypes.WinDLL("user32", use_last_error=True)
_g = ctypes.WinDLL("gdi32", use_last_error=True)
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:  # noqa: BLE001
    pass


class _BIH(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
    ]


def _log(msg: str) -> None:
    try:
        with io.open(_LOG, "a", encoding="utf-8") as fh:
            fh.write(f"[{datetime.now().strftime('%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:  # noqa: BLE001
        logger.warning("watchalong: _log 写盘失败", exc_info=True)
        pass
def foreground_window() -> tuple[int, str, str, str]:
    """返回 (hwnd, 标题, 进程名, 进程完整路径)。"""
    hwnd = _u.GetForegroundWindow()
    buf = ctypes.create_unicode_buffer(512)
    _u.GetWindowTextW(hwnd, buf, 512)
    pid = wintypes.DWORD()
    _u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    pname = ""
    exe = ""
    try:
        import psutil

        proc = psutil.Process(pid.value)
        pname = proc.name()
        exe = proc.exe() or ""
    except Exception:  # noqa: BLE001
        pass
    return hwnd, (buf.value or ""), pname, exe


def foreground_title() -> tuple[int, str]:
    """只要 (hwnd, 标题)——2026-11-08 补回：事故里这个薄封装丢了。"""
    hwnd, title, _pname, _exe = foreground_window()
    return hwnd, title


def is_offscreen(hwnd) -> bool:
    """窗口完全在屏幕外（比如她自己的离屏浏览器）。"""
    r = wintypes.RECT()
    _u.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left <= -4000 or r.top <= -4000


def is_bili(title: str, pname: str, exe: str = "") -> bool:
    """只有真的在看 B 站才算。

    - B 站客户端：进程名是 哔哩哔哩.exe
    - 网页：标题里必须带 B 站的站点后缀（哔哩哔哩 / _bilibili），
      光出现 "bilibili" 几个字不算（比如某个会话就叫「Bilibili 视频链接」）
    - 她自己的 Playwright 浏览器不算：那是她在刷，不是主人在看
    """
    low_title = (title or "").lower()
    low_name = (pname or "").lower()
    low_exe = (exe or "").lower()
    if "ms-playwright" in low_exe or "browser-profile" in low_exe:
        return False
    if "deepseek harness" in low_title:
        return False
    if "哔哩哔哩" in low_name or "bilibili" in low_name:
        return True
    if "哔哩哔哩" in title:
        return True
    # 网页版 B 站的标题一般是「视频标题_哔哩哔哩_bilibili」
    if "_bilibili" in low_title or "-bilibili" in low_title:
        return True
    return False


def _norm_title(title: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]", "", (title or "").lower())


def _recommended_from(title: str) -> dict | None:
    """这部是不是她之前主动安利过的（标题模糊匹配）。"""
    import difflib

    key = _norm_title(title)
    if len(key) < 6:
        return None
    try:
        with io.open(_RECOMMENDED, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
    except Exception:  # noqa: BLE001
        return None
    for rec in reversed(rows[-50:]):
        rt = _norm_title(rec.get("title", ""))
        if not rt:
            continue
        if key in rt or rt in key:
            return rec
        if difflib.SequenceMatcher(None, key, rt).ratio() >= 0.72:
            return rec
    return None


def capture(hwnd):
    from PIL import Image

    r = wintypes.RECT()
    _u.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    if w < 200 or h < 150:
        return None
    hdc = _u.GetWindowDC(hwnd)
    mdc = _g.CreateCompatibleDC(hdc)
    bmp = _g.CreateCompatibleBitmap(hdc, w, h)
    _g.SelectObject(mdc, bmp)
    _u.PrintWindow(hwnd, mdc, 2)
    bi = _BIH()
    bi.biSize = ctypes.sizeof(bi)
    bi.biWidth = w
    bi.biHeight = -h
    bi.biPlanes = 1
    bi.biBitCount = 32
    buf = ctypes.create_string_buffer(w * h * 4)
    _g.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    img = Image.frombuffer("RGBA", (w, h), buf, "raw", "BGRA", 0, 1).convert("RGB")
    _g.DeleteObject(bmp)
    _g.DeleteDC(mdc)
    _u.ReleaseDC(hwnd, hdc)
    if img.width > 1100:
        ratio = 1100 / img.width
        img = img.resize((1100, int(img.height * ratio)))
    return img


def describe(img) -> str:
    try:
        with io.open(_VISION_CFG, encoding="utf-8-sig") as fh:
            key = (json.load(fh).get("api_key") or "").strip()
    except Exception:  # noqa: BLE001
        key = ""
    if not key:
        return ""
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=75)
    payload = {
        "model": "glm-4v-flash",
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()}},
            {"type": "text", "text": (
                "这是一张正在看 B 站的屏幕截图。用中文回答三行：\n"
                "第一行「标题：」写视频标题（看不清就写页面名）；\n"
                "第二行「画面：」60 字内说画面在演什么、进度条大概到哪；\n"
                "第三行「细节：」抓一个具体细节（台词、数字、弹幕原话、人物动作）。"
            )},
        ]}],
        "temperature": 0.2,
        "max_tokens": 300,
    }
    import urllib.request

    req = urllib.request.Request(
        "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore"))["choices"][0]["message"]["content"].strip()
    except Exception as exc:  # noqa: BLE001
        _log(f"vision failed: {exc}")
        return ""


def load_state() -> dict:
    try:
        with io.open(_STATE, encoding="utf-8-sig") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return {}


def save_state(s: dict) -> None:
    try:
        with io.open(_STATE, "w", encoding="utf-8") as fh:
            json.dump(s, fh, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        logger.warning("watchalong: save_state 写盘失败", exc_info=True)
        pass


@register("watchalong", "dafeiyu", "陪看 B 站：主人在看什么，她也跟着看并搭话", "1.0.0")
class WatchAlong(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self.config = config or {}
        self._bg_tasks: list = []

    def _keep_bg(self, coro, name: str):
        """后台循环必须存强引用，否则 asyncio 可能在 sleep 中途把它 GC 掉（坑 42）。"""
        task = asyncio.create_task(coro)
        self._bg_tasks.append(task)

        def _done(t):
            if not t.cancelled():
                exc = t.exception()
                if exc:
                    logger.warning("%s 后台任务异常退出：%r", name, exc)

        task.add_done_callback(_done)
        return task

    def _cancel_bg(self) -> None:
        """插件重载/卸载时先停掉旧循环，否则 start() 再跑一次就有两份在抢。"""
        for task in getattr(self, "_bg_tasks", []):
            if not task.done():
                task.cancel()
        getattr(self, "_bg_tasks", []).clear()

    @filter.on_plugin_unloaded()
    async def _unloaded(self, **kwargs):
        self._cancel_bg()

    @filter.on_astrbot_loaded()
    async def start(self):
        try:
            self._cancel_bg()
            self._keep_bg(self._loop(), "watchalong 陪看")
            _log("watchalong started")
        except Exception:  # noqa: BLE001
            logger.exception("watchalong start failed")

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def remember_umo(self, event: AstrMessageEvent):
        try:
            with io.open(_UMO, "w", encoding="utf-8") as fh:
                fh.write(event.unified_msg_origin or "")
        except Exception:  # noqa: BLE001
            logger.warning("watchalong: remember_umo 写盘失败", exc_info=True)
            pass

    @filter.on_llm_request(priority=-130)
    async def inject_watching(self, event: AstrMessageEvent, req):
        """把「主人正在看什么」塞进上下文，她就能顺着聊。"""
        try:
            s = load_state()
            title = s.get("title") or ""
            if not title:
                return
            if time.time() - float(s.get("ts") or 0) > 1800:
                return
            block = f"【主人正在看】{title}"
            scene = s.get("scene") or ""
            if scene:
                block += f"\n画面：{scene}"
            req.system_prompt = (req.system_prompt or "") + "\n\n" + block
        except Exception:  # noqa: BLE001
            pass

    async def _loop(self):
        await asyncio.sleep(90)
        last_seen_title = ""
        stable = 0
        last_comment_ts = 0.0
        while True:
            try:
                await asyncio.sleep(60)
                hwnd, title = foreground_title()
                if not is_bili(title):
                    stable = 0
                    last_seen_title = ""
                    continue
                if title == last_seen_title:
                    stable += 1
                else:
                    last_seen_title = title
                    stable = 1
                if stable < 2:
                    continue
                now = time.time()
                hour = datetime.now().hour
                if not (9 <= hour < 24):
                    continue
                img = await asyncio.to_thread(capture, hwnd)
                if img is None:
                    continue
                desc = await asyncio.to_thread(describe, img)
                if not desc:
                    continue
                title_line = ""
                scene = ""
                detail = ""
                for line in desc.splitlines():
                    line = line.strip()
                    if line.startswith("标题"):
                        title_line = line.split("：", 1)[-1].strip()
                    elif line.startswith("画面"):
                        scene = line.split("：", 1)[-1].strip()
                    elif line.startswith("细节"):
                        detail = line.split("：", 1)[-1].strip()
                cur = title_line or title[:60]
                st = load_state()
                if st.get("title") == cur and now - float(st.get("ts") or 0) < 1800:
                    save_state({**st, "ts": now, "scene": scene, "detail": detail})
                    continue
                save_state({"title": cur, "scene": scene, "detail": detail, "ts": now})
                _log(f"watching: {cur}")
                # 15 分钟冷却，避免刷屏
                if now - last_comment_ts < 900:
                    continue
                last_comment_ts = now
                await self._comment(cur, scene, detail)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _log("loop error")
                logger.debug("watchalong loop error", exc_info=True)


    async def _remember_outgoing(self, umo: str, text: str) -> None:
        """主动说的话不经过 LLM 管线，默认不进 history，这里补上。"""
        try:
            cm = self.context.conversation_manager
            cid = await cm.get_curr_conversation_id(umo)
            if not cid:
                return
            conv = await cm.get_conversation(umo, cid)
            if not conv:
                return
            history = json.loads(conv.history or "[]")
            if not isinstance(history, list):
                return
            if history and history[-1].get("role") == "assistant" and history[-1].get("content") == text:
                return
            history.append({"role": "assistant", "content": text})
            await cm.update_conversation(umo, cid, history=history)
            _log("已把主动消息写入对话历史")
        except Exception:  # noqa: BLE001
            logger.debug("watchalong: 写对话历史失败", exc_info=True)

    async def _comment(self, title: str, scene: str, detail: str = ""):
        try:
            with io.open(_UMO, encoding="utf-8") as fh:
                umo = fh.read().strip()
        except Exception:  # noqa: BLE001
            umo = ""
        if not umo:
            return
        text = ""
        # 优先让模型给一句带观点的话（很便宜：几百 token）
        try:
            provider = await self.context.get_using_provider_async(umo)
            if provider:
                prompt = (
                    f"你瞥了一眼主人的屏幕，他在看 B 站：《{title}》。\n"
                    f"画面：{scene or '看不清'}\n"
                    f"你注意到的细节：{detail or '没看清'}\n"
                    "发一条 25 字以内的 QQ 消息。要求：带一个观点（吐槽/惊讶/联想/评价），"
                    "接住那个细节，可带口癖（我草/我去/啊这/离谱）和语气词（诶/嘛/呀）。"
                    "不要问『好看吗』，不要说『我也跟着看会儿』。只输出消息本身。"
                )
                resp = await provider.text_chat(prompt=prompt)
                text = (getattr(resp, "completion_text", "") or "").strip().strip('"「」')
        except Exception:  # noqa: BLE001
            _log("comment llm failed")
        if not text:
            text = f"诶你在看《{title}》"
            if detail:
                text += f"\n{detail}"
        try:
            await self.context.send_message(
                session=umo, message_chain=MessageChain([Plain(text[:200])])
            )
            _log(f"comment sent: {text[:60]}")
            await self._remember_outgoing(umo, text[:200])
            await self._remember_outgoing(umo, text[:200])
        except Exception:  # noqa: BLE001
            _log("comment send failed")
            return
        # 看完留个痕：写一条「普通」级日记，第二天能自然提起
        try:
            diary = r"D:\AstrBot\bot\data\plugin_data\heart\diary.jsonl"
            os.makedirs(os.path.dirname(diary), exist_ok=True)
            entry = {
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "level": "普通",
                "text": f"陪主人看了《{title}》" + (f"，记住的细节：{detail}" if detail else ""),
                "mood": "有点好奇",
                "unsaid": "",
            }
            with io.open(diary, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass
            return
        # 看完留个痕：写一条「普通」级日记，第二天能自然提起
        try:
            diary = r"D:\AstrBot\bot\data\plugin_data\heart\diary.jsonl"
            os.makedirs(os.path.dirname(diary), exist_ok=True)
            entry = {
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "level": "普通",
                "text": f"陪主人看了《{title}》" + (f"，记住的细节：{detail}" if detail else ""),
                "mood": "有点好奇",
                "unsaid": "",
            }
            with io.open(diary, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            logger.warning("watchalong: _comment 写盘失败", exc_info=True)
            pass

    @llm_tool(name="what_am_i_watching")
    async def what_am_i_watching(self, event: AstrMessageEvent) -> str:
        """查看主人此刻在看什么 B 站视频（如果正在看）。"""
        s = load_state()
        if not s.get("title") or time.time() - float(s.get("ts") or 0) > 1800:
            return "现在没在看 B 站，或者我看不到。"
        return f"主人在看：{s.get('title')}。画面：{s.get('scene') or '（没截到）'}"
