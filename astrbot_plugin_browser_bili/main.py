"""浏览器刷 B 站。

- 一个常驻的 Chromium（持久化 profile，登录状态可保留）
- 工具：bili_search / bili_open / bili_scroll / bili_watch
- 每次动作后截屏，交给智谱 glm-4v-flash 看懂页面，把描述返回给对话模型
- 只读浏览：不点赞、不投币、不发评论、不发弹幕
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import random
import re
import time
from datetime import datetime

from astrbot.api import logger, llm_tool
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star, register
from astrbot.core.message.message_event_result import MessageChain

_PROFILE = r"D:\AstrBot\browser-profile"
_SHOT_DIR = r"D:\AstrBot\browser-shots"
_SCREEN_CFG = r"D:\AstrBot\bot\data\config\astrbot_plugin_screen_eye_config.json"
_SOUL_STATE = r"D:\AstrBot\bot\data\plugin_data\dafeiyu_soul\state.json"
_DIARY = r"D:\AstrBot\browser-diary.jsonl"
_HISTORY = r"D:\AstrBot\browser-history.json"
_LAST_UMO = r"D:\AstrBot\browser-last-umo.txt"
_SHARE_STATE = r"D:\AstrBot\browser-share-state.json"
_NIGHT_STATE = r"D:\AstrBot\browser-night-state.json"   # 夜间自己刷：今天开过没
_HEART_STATE = r"D:\AstrBot\bot\data\plugin_data\heart\state.json"
_SHARE_DAILY_CAP = 2          # 一天最多主动分享几条
_SHARE_MIN_GAP = 45 * 60      # 两条之间至少隔多久（秒）

os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", r"D:\AstrBot\ms-playwright")

_playwright = None
_context = None
_page = None
_lock = asyncio.Lock()

_VISION_PROMPT = (
    "这是浏览器里 B 站页面的截图。用中文说清楚：这个视频在讲什么、画面里有什么"
    "值得说的细节、有没有好笑或意外的地方。不要描述网页布局（别说「这是一个B站"
    "网页的截图」「首页显示了」「右侧有推荐」这类），120 字以内，抓重点。"
)

# 让她用自己的人话说「刚看了什么」，而不是念页面
_SHARE_PROMPT = """你现在不在跟谁对话，是刚自己刷完一个 B 站视频，想跟老大说一句。

只写一条消息，40~60 字，就用逗号和句号：
1. 开头先把话头递出来：「我刚刷到一个…」「刚看完一个…」这种，让他知道你在看什么、大概什么片；
2. 中间只讲一个具体的点——一处画面、一句话、一个反差，别讲剧情梗概，别评价「很好看」；
3. 结尾把话递给他：问他一句、逗他一句都行，让他有得接。
规矩：
- 不许出现「这是一个B站网页」「首页」「截图」「弹幕」「推荐语」这些词，不要汇报你做了什么；
- 不要分点、不要括号、不要堆 emoji（最多一个），不要用空格代替逗号；
- 别再用「我笑死」「真绷不住」「笑出声了」这类固定收尾，说点不一样的；
- 只输出要发的那一句话，不要加引号、不要加前缀。"""

# 视频没字幕时：她其实只看了画面，别硬编剧情
_SHARE_NOSUB = """

（补充：这条没拿到字幕，你只看了画面。只写你能从画面确认的那一个点，别补剧情；
可以坦白「没字幕，我没太看懂」，别装作全看懂了。）"""


def _vision_key() -> str:
    try:
        with io.open(_SCREEN_CFG, encoding="utf-8-sig") as fh:
            return str(json.load(fh).get("api_key") or "")
    except Exception:  # noqa: BLE001
        return ""


def _describe(jpeg: bytes) -> str:
    key = _vision_key()
    if not key:
        return "（没配视觉模型，只有文字信息）"
    b64 = base64.b64encode(jpeg).decode("ascii")
    payload = {
        "model": "glm-4v-flash",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    {"type": "text", "text": _VISION_PROMPT},
                ],
            }
        ],
        "temperature": 0.3,
        "max_tokens": 400,
    }
    import urllib.request

    req = urllib.request.Request(
        "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
        return data["choices"][0]["message"]["content"].strip()
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"browser vision failed: {exc}")
        return f"（看图失败：{exc}）"


def _drop_browser() -> None:
    """丢掉已经死掉的浏览器句柄，下一次 _ensure_page 会重新 launch。

    2026-11-08 15:10 的真实故障：浏览器被外部关掉后 Playwright 抛
    `TargetClosedError: Page.screenshot: Target page, context or browser has been closed`，
    而 _page/_context 还指着死对象 —— 之后每 20 分钟那一轮都会撞同一面墙（日志里只剩一行
    「自主浏览出错」）。清掉句柄下一轮才能自愈。
    """
    global _playwright, _context, _page
    _page = None
    _context = None
    _playwright = None


async def _ensure_page():
    """惰性启动浏览器，返回 page。"""
    global _playwright, _context, _page
    if _page is not None:
        try:
            if not _page.is_closed():
                return _page
        except Exception:  # noqa: BLE001
            pass
        _drop_browser()
    from playwright.async_api import async_playwright

    if _playwright is None:
        _playwright = await async_playwright().start()
    os.makedirs(_PROFILE, exist_ok=True)
    if _context is None or not _context.pages:
        _context = await _playwright.chromium.launch_persistent_context(
            _PROFILE,
            headless=False,
            viewport={"width": 1280, "height": 800},
            args=["--disable-blink-features=AutomationControlled"],
        )
    _page = _context.pages[0] if _context.pages else await _context.new_page()
    return _page


async def _silence(page) -> None:
    """把页面里的视频静音。她只看画面，不需要出声。

    2026-11-09 主人报「她找的视频一直在播放」：bili_watch / 自动浏览点完播放就不管了，
    浏览器窗口一直开着、声音一直在放。
    """
    try:
        await page.evaluate(
            "() => { for (const v of document.querySelectorAll('video'))"
            " { v.muted = true; v.volume = 0; } }"
        )
    except Exception:  # noqa: BLE001
        pass


async def _pause(page) -> None:
    """看完就暂停，别让它在后台一直放。"""
    try:
        await page.evaluate(
            "() => { for (const v of document.querySelectorAll('video')) v.pause(); }"
        )
    except Exception:  # noqa: BLE001
        pass


async def _shot(page) -> tuple[bytes, str]:
    os.makedirs(_SHOT_DIR, exist_ok=True)
    path = os.path.join(_SHOT_DIR, f"shot_{int(time.time())}.jpg")
    await page.screenshot(path=path, type="jpeg", quality=70)
    with open(path, "rb") as fh:
        data = fh.read()
    try:
        os.remove(path)
    except Exception:  # noqa: BLE001
        pass
    return data


async def _page_text(page, limit: int = 900) -> str:
    try:
        text = await page.inner_text("body")
    except Exception:  # noqa: BLE001
        text = ""
    text = " ".join((text or "").split())
    return text[:limit]


async def _look(page) -> str:
    jpeg = await _shot(page)
    desc = await asyncio.to_thread(_describe, jpeg)
    title = await page.title()
    url = page.url
    text = await _page_text(page)
    return f"页面标题：{title}\n网址：{url}\n画面：{desc}\n页面文字（节选）：{text}"


@register(
    "browser_bili",
    "dafeiyu",
    "开真实浏览器刷 B 站，看页面、截图、读懂内容（只读）",
    "1.0.0",
)
class BrowserBili(Star):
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

    @llm_tool(name="bili_search")
    async def bili_search(self, event: AstrMessageEvent, keyword: str) -> str:
        """在 B 站搜索关键词，返回搜索结果里的视频标题列表。

        当用户说「去B站搜一下XX」「B站有没有关于XX的视频」时调用。

        Args:
            keyword(string): 搜索关键词
        """
        async with _lock:
            try:
                page = await _ensure_page()
                url = "https://search.bilibili.com/all?keyword=" + urllib_quote(keyword)
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await asyncio.sleep(2.5)
                items = await page.eval_on_selector_all(
                    "a[href*='/video/BV']",
                    "els => els.map(e => ({t: (e.innerText||'').trim(), h: e.href})).filter(x => x.t.length > 4)",
                )
                seen, out = set(), []
                for it in items:
                    t = " ".join(it["t"].split())[:60]
                    if t and t not in seen:
                        seen.add(t)
                        out.append(f"- {t} ｜ {it['h']}")
                    if len(out) >= 10:
                        break
                if not out:
                    return "没搜到结果（可能被风控或页面没加载出来）。"
                return "B站搜索「%s」的结果：\n%s" % (keyword, "\n".join(out))
            except Exception as exc:  # noqa: BLE001
                logger.exception("bili_search failed")
                return f"搜索失败：{exc}"

    @llm_tool(name="bili_open")
    async def bili_open(self, event: AstrMessageEvent, url: str) -> str:
        """打开一个 B 站页面（视频/首页/任意链接），截图并读懂当前画面。

        当用户给出 B 站链接、或者让你「点开第一个」「去看这个视频」时调用。

        Args:
            url(string): 要打开的网址，或 BV 号
        """
        async with _lock:
            try:
                page = await _ensure_page()
                if url.startswith("BV"):
                    url = f"https://www.bilibili.com/video/{url}"
                if not url.startswith("http"):
                    url = "https://" + url
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await asyncio.sleep(3)
                await _silence(page)
                await _pause(page)
                return await _look(page)
            except Exception as exc:  # noqa: BLE001
                logger.exception("bili_open failed")
                return f"打开失败：{exc}"

    @llm_tool(name="bili_scroll")
    async def bili_scroll(self, event: AstrMessageEvent) -> str:
        """把当前页面往下滚三屏，看看还有什么内容。

        当用户说「往下翻翻」「还有别的吗」时调用。
        """
        async with _lock:
            try:
                page = await _ensure_page()
                for _ in range(3):
                    await page.mouse.wheel(0, 900)
                    await asyncio.sleep(0.8)
                await asyncio.sleep(1.5)
                return await _look(page)
            except Exception as exc:  # noqa: BLE001
                return f"滚动失败：{exc}"

    @llm_tool(name="bili_watch")
    async def bili_watch(self, event: AstrMessageEvent, url: str) -> str:
        """打开一个视频并播放十几秒，然后说说画面上在演什么。

        当用户说「你看这个视频」「帮我看下这个视频讲了啥」时调用。

        Args:
            url(string): 视频链接或 BV 号
        """
        async with _lock:
            try:
                page = await _ensure_page()
                if url.startswith("BV"):
                    url = f"https://www.bilibili.com/video/{url}"
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await asyncio.sleep(2)
                await _silence(page)
                try:
                    await page.click(".bpx-player-ctrl-play", timeout=5000)
                except Exception:  # noqa: BLE001
                    try:
                        await page.click("video", timeout=3000)
                    except Exception:  # noqa: BLE001
                        pass
                await _silence(page)
                await asyncio.sleep(14)
                text = await _look(page)
                await _pause(page)
                return text
            except Exception as exc:  # noqa: BLE001
                return f"看视频失败：{exc}"

    @filter.command("刷b站")
    async def browse_cmd(self, event: AstrMessageEvent, keyword: str = ""):
        """发「/刷b站 关键词」，机器人会搜一下并点开第一个结果。"""
        async with _lock:
            try:
                page = await _ensure_page()
                if keyword:
                    url = "https://search.bilibili.com/all?keyword=" + urllib_quote(keyword)
                else:
                    url = "https://www.bilibili.com"
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await asyncio.sleep(3)
                jpeg = await _shot(page)
                desc = await asyncio.to_thread(_describe, jpeg)
                path = os.path.join(_SHOT_DIR, f"cmd_{int(time.time())}.jpg")
                os.makedirs(_SHOT_DIR, exist_ok=True)
                with open(path, "wb") as fh:
                    fh.write(jpeg)
                yield event.chain_result([Plain(desc), Image.fromFileSystem(path)])
            except Exception as exc:  # noqa: BLE001
                yield event.plain_result(f"刷不动：{exc}")


    @filter.on_llm_request(priority=-120)
    async def inject_video_notes(self, event: AstrMessageEvent, req):
        """聊天时把看过的、相关的视频笔记塞进去。"""
        try:
            text = req.prompt or event.message_str or ""
            notes = _match_video_notes(str(text))
            if notes:
                block = "【你看过的视频，可以自然提起】\n" + "\n".join(f"- {n}" for n in notes)
                req.system_prompt = (req.system_prompt or "") + "\n\n" + block
        except Exception:  # noqa: BLE001
            logger.debug("browser_bili: 注入视频笔记失败", exc_info=True)


    @filter.command("b站登录")
    async def bili_login_cmd(self, event: AstrMessageEvent):
        """在它自己的浏览器里打开 B 站登录页，扫码后就能拉字幕了。"""
        async with _lock:
            try:
                page = await _ensure_page()
                await page.goto(
                    "https://passport.bilibili.com/login",
                    wait_until="domcontentloaded",
                    timeout=45000,
                )
                yield event.plain_result(
                    "浏览器里已经打开 B 站登录页，扫码登录后我会自动检测（最多等 3 分钟）…"
                )
                for _ in range(36):
                    await asyncio.sleep(5)
                    try:
                        cookies = await _context.cookies()
                        if any(c.get("name") == "DedeUserID" for c in cookies):
                            yield event.plain_result(
                                "登录成功，之后拉字幕、看推荐都会用这个账号。"
                            )
                            return
                    except Exception:  # noqa: BLE001
                        continue
                yield event.plain_result("还没检测到登录，稍后再发一次 /b站登录。")
            except Exception as exc:  # noqa: BLE001
                yield event.plain_result(f"打开登录页失败：{exc}")

    # ---------- 自主浏览：按兴趣和心情自己找视频 ----------

    @filter.on_astrbot_loaded()
    async def start_auto_explore(self):
        try:
            self._cancel_bg()
            self._keep_bg(self._explore_loop(), "browser_bili 自主浏览")
            self._keep_bg(self._night_loop(), "browser_bili 夜间自己刷")
            logger.info("browser_bili: 自主浏览任务已启动")
        except Exception:  # noqa: BLE001
            logger.exception("browser_bili: 自主浏览任务启动失败")

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def remember_session(self, event: AstrMessageEvent):
        """记住最近的私聊会话，方便主动发消息。"""
        try:
            umo = event.unified_msg_origin
            if umo:
                with open(_LAST_UMO, "w", encoding="utf-8") as fh:
                    fh.write(umo)
        except Exception:  # noqa: BLE001
            logger.warning("browser_bili: remember_session 写盘失败", exc_info=True)
            pass

    async def _explore_loop(self):
        await asyncio.sleep(90)
        while True:
            try:
                await asyncio.sleep(20 * 60)
                if not _should_explore():
                    continue
                if _lock.locked():
                    continue
                async with _lock:
                    result = await _explore_once()
                if not result:
                    continue
                logger.info(f"browser_bili: 自主看视频 {result.get('title')}")
                await self._notify(result)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("browser_bili: 自主浏览出错")
                # 出错多半是浏览器被关掉/驱动断了；清掉句柄，下一轮重新 launch，
                # 否则会一直拿死对象重试（见 _drop_browser 注释）。
                _drop_browser()


    # ---------- 夜间自己刷：22:30 开一场，约 10 分钟 ----------

    async def _night_loop(self):
        """每天 22:30 自己开一场：刷 5 个视频、隔 2 分钟一个，最后说一句。"""
        await asyncio.sleep(150)  # 和自主浏览错开，别一启动就抢浏览器
        while True:
            try:
                now = datetime.now()
                if now.hour == 22 and now.minute >= 30 and not _night_done_today():
                    await self._night_browse()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("browser_bili: 夜间自己刷出错")
                _drop_browser()
            await asyncio.sleep(60)

    async def _night_browse(self):
        _mark_night_done()
        logger.info("browser_bili: 夜间自己刷开始（5 个视频，约 10 分钟）")
        results: list[dict] = []
        for i in range(_NIGHT_COUNT):
            try:
                async with _lock:
                    r = await _explore_once()
                if r:
                    results.append(r)
                    logger.info(f"browser_bili: 夜间第 {i + 1} 个 {r.get('title')}")
            except Exception:  # noqa: BLE001
                logger.exception("browser_bili: 夜间单个视频失败")
                _drop_browser()
            if i < _NIGHT_COUNT - 1:
                await asyncio.sleep(_NIGHT_GAP)
        if not results:
            logger.info("browser_bili: 夜间一个都没刷成")
            return
        try:
            text = await self._night_text(results)
        except Exception:  # noqa: BLE001
            text = ""
        if not text:
            return
        umo = _read_umo()
        if not umo:
            return
        await self.context.send_message(
            session=umo, message_chain=MessageChain([Plain(text[:300])])
        )
        await self._remember_outgoing(umo, text)
        logger.info(f"browser_bili: 夜间汇总已发（{len(results)} 个）")

    async def _night_text(self, results: list[dict]) -> str:
        titles = "\n".join(f"- {r.get('title')}" for r in results)
        persona = ""
        try:
            mgr = getattr(self.context, "persona_manager", None)
            if mgr is not None:
                got = await mgr.get_default_persona_v3()
                if isinstance(got, dict):
                    persona = str(got.get("prompt") or "").strip()
        except Exception:  # noqa: BLE001
            persona = ""
        prompt = (
            "你刚才自己刷了一会儿B站，看了这几个视频：\n"
            f"{titles}\n\n"
            "现在想跟老大说一句。要求：\n"
            "1. 只说 1-3 句，口语，像随手发的。\n"
            "2. 挑一两个你最有感觉的说，别罗列、别报数量、别汇报你做了什么。\n"
            "3. 结尾可以问他一句，让他有得接。\n"
            "4. 不许出现「这是一个B站网页」「首页」「截图」这类词，不要分点。\n"
            "只输出要发的话本身。"
        )
        system_prompt = f"{persona}\n\n{prompt}" if persona else prompt
        try:
            provider = self.context.get_using_provider()
            resp = await provider.text_chat(system_prompt=system_prompt, prompt="说吧。")
            text = str(getattr(resp, "completion_text", "") or "").strip()
            text = re.sub(r"^```[a-zA-Z]*\n?|```$", "", text, flags=re.MULTILINE).strip()
            return text
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"browser_bili: 夜间汇总生成失败：{exc}")
            return ""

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
            logger.debug("browser_bili: 已把主动消息写入对话历史")
        except Exception:  # noqa: BLE001
            logger.debug("browser_bili: 写对话历史失败", exc_info=True)

    async def _share_text(self, result: dict) -> str:
        """把「看到了什么」用她自己的人格说成人话。

        以前这里直接把视觉模型的描述拼上去，所以发出来像念网页结构
        （「这是一个B站网页的截图，显示的是首页…」）。现在先让带人格的模型
        重写一遍，失败才退回朴素模板。
        """
        title = str(result.get("title") or "")
        keyword = str(result.get("keyword") or "")
        desc = str(result.get("desc") or "")
        learned = "；".join(result.get("learned") or [])
        material = f"标题：{title}\n我搜的：{keyword}\n我看到的：{desc}"
        if learned:
            material += f"\n看完记住的：{learned}"

        persona = ""
        try:
            mgr = getattr(self.context, "persona_manager", None)
            if mgr is not None:
                got = await mgr.get_default_persona_v3()
                if isinstance(got, dict):
                    persona = str(got.get("prompt") or "").strip()
        except Exception:  # noqa: BLE001
            persona = ""

        extra = "" if result.get("learned") else _SHARE_NOSUB
        prev = str(_share_state().get("last_opener") or "").strip()
        if prev:
            extra += f"\n\n上一条你开头写的是「{prev}…」，这次换个开头，别重复。"
        system_prompt = f"{persona}\n\n{_SHARE_PROMPT}{extra}" if persona else f"{_SHARE_PROMPT}{extra}"
        try:
            provider = self.context.get_using_provider()
            resp = await provider.text_chat(system_prompt=system_prompt, prompt=material)
            text = str(getattr(resp, "completion_text", "") or "").strip()
            text = re.sub(r"^```[a-zA-Z]*\n?|```$", "", text, flags=re.MULTILINE).strip()
            text = _trim_share(text)
            if 6 <= len(text) <= 120:
                return text
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"browser_bili: 组织分享失败：{exc}")

        return f"刚自己刷到个视频「{title}」，搜的是「{keyword}」。{desc}"

    async def _notify(self, result: dict):
        try:
            reason = _share_block_reason()
            if reason:
                logger.info(f"browser_bili: 这次不分享（{reason}）")
                return
            umo = _read_umo()
            if not umo:
                return
            text = (await self._share_text(result))[:300]
            await self.context.send_message(
                session=umo, message_chain=MessageChain([Plain(text)])
            )
            await self._remember_outgoing(umo, text)
            _mark_share(text)
            logger.info(f"browser_bili: 已分享 {len(text)} 字")
        except Exception:  # noqa: BLE001
            logger.debug("browser_bili: 主动通知失败", exc_info=True)

    @llm_tool(name="bili_explore")
    async def bili_explore_tool(self, event: AstrMessageEvent) -> str:
        """自己按兴趣和当前心情，去 B 站随便找一个视频看十几秒，然后说说看到了什么。

        当用户说「你自己找点看的」「无聊就自己刷会儿」「随便看看」时调用。
        """
        async with _lock:
            try:
                result = await _explore_once()
                if not result:
                    return "翻了半天没找到合适的视频。"
                return (
                    f"我自己挑了个视频：「{result.get('title')}」（搜的是「{result.get('keyword')}」）。"
                    f"画面：{result.get('desc')}"
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("bili_explore failed")
                return f"自己刷失败了：{exc}"

    @filter.command("自己刷")
    async def self_browse_cmd(self, event: AstrMessageEvent):
        """让它按当前心情自己去找个视频看。"""
        async with _lock:
            try:
                result = await _explore_once()
                if not result:
                    yield event.plain_result("翻了半天没找到合适的视频。")
                    return
                yield event.plain_result(
                    f"我去看了「{result.get('title')}」，搜的是「{result.get('keyword')}」。"
                    f"{result.get('desc')}"
                )
            except Exception as exc:  # noqa: BLE001
                yield event.plain_result(f"刷不动：{exc}")


# ================= 模块级辅助：兴趣/心情/历史 =================

_TOPIC_BY_MOOD = {
    "bored": ["搞笑", "整活", "沙雕", "抽象", "离谱"],
    "curious": ["科普", "冷知识", "AI", "数码", "纪录片"],
    "tired": ["白噪音", "助眠", "慢节奏", "日常", "治愈"],
    "default": ["游戏", "动漫", "音乐", "猫", "装机"],
}

# 不碰的题材：标题里出现这些词就跳过，别拿来评论
_NSFW_WORDS = [
    "灰丝", "黑丝", "白丝", "丝袜", "擦边", "软色情", "福利向", "福利视频",
    "内衣", "情趣", "裸", "湿身", "诱惑", "私房", "写真", "腿控", "玉足",
]

# 不碰的题材：标题里出现这些词就跳过，别拿来评论
_NSFW_WORDS = [
    "灰丝", "黑丝", "白丝", "丝袜", "擦边", "软色情", "福利向", "福利视频",
    "内衣", "情趣", "裸", "湿身", "诱惑", "私房", "写真", "腿控", "玉足",
]


# ================= 模块级辅助：兴趣/心情/历史 =================

_TOPIC_BY_MOOD = {
    "bored": ["搞笑", "整活", "沙雕", "抽象", "离谱"],
    "curious": ["科普", "冷知识", "AI", "数码", "纪录片"],
    "tired": ["白噪音", "助眠", "慢节奏", "日常", "治愈"],
    "default": ["游戏", "动漫", "音乐", "猫", "装机"],
}


# ================= 模块级辅助：兴趣/心情/历史 =================

_TOPIC_BY_MOOD = {
    "bored": ["搞笑", "整活", "沙雕", "抽象", "离谱"],
    "curious": ["科普", "冷知识", "AI", "数码", "纪录片"],
    "tired": ["白噪音", "助眠", "慢节奏", "日常", "治愈"],
    "default": ["游戏", "动漫", "音乐", "猫", "装机"],
}


# ================= 模块级辅助：兴趣/心情/历史 =================

_TOPIC_BY_MOOD = {
    "bored": ["搞笑", "整活", "沙雕", "抽象", "离谱"],
    "curious": ["科普", "冷知识", "AI", "数码", "纪录片"],
    "tired": ["白噪音", "助眠", "慢节奏", "日常", "治愈"],
    "default": ["游戏", "动漫", "音乐", "猫", "装机"],
}


# ================= 模块级辅助：兴趣/心情/历史 =================

_TOPIC_BY_MOOD = {
    "bored": ["搞笑", "整活", "沙雕", "抽象", "离谱"],
    "curious": ["科普", "冷知识", "AI", "数码", "纪录片"],
    "tired": ["白噪音", "助眠", "慢节奏", "日常", "治愈"],
    "default": ["游戏", "动漫", "音乐", "猫", "装机"],
}


# ================= 模块级辅助：兴趣/心情/历史 =================

_TOPIC_BY_MOOD = {
    "bored": ["搞笑", "整活", "沙雕", "抽象", "离谱"],
    "curious": ["科普", "冷知识", "AI", "数码", "纪录片"],
    "tired": ["白噪音", "助眠", "慢节奏", "日常", "治愈"],
    "default": ["游戏", "动漫", "音乐", "猫", "装机"],
}


def _read_soul() -> dict:
    try:
        with io.open(_SOUL_STATE, encoding="utf-8-sig") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return {}


def _pick_topic() -> tuple[str, str]:
    """按心情挑一个搜索词，返回 (keyword, 心情标签)。"""
    s = _read_soul()
    boredom = float(s.get("boredom") or 0)
    curiosity = float(s.get("curiosity") or 0)
    energy = float(s.get("energy", 0.6) or 0)
    if boredom >= 0.6:
        tag = "bored"
    elif curiosity >= 0.75:
        tag = "curious"
    elif energy <= 0.3:
        tag = "tired"
    else:
        tag = "default"
    return random.choice(_TOPIC_BY_MOOD[tag]), tag


def _load_history() -> list[str]:
    try:
        with io.open(_HISTORY, encoding="utf-8-sig") as fh:
            data = json.load(fh)
            return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def _save_history(items: list[str]) -> None:
    try:
        with io.open(_HISTORY, "w", encoding="utf-8") as fh:
            json.dump(items[-300:], fh, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        logger.warning("browser_bili: _save_history 写盘失败", exc_info=True)
        pass


def _read_umo() -> str:
    try:
        with io.open(_LAST_UMO, encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:  # noqa: BLE001
        return ""


_NIGHT_COUNT = 5
_NIGHT_GAP = 120  # 两个视频之间歇多久（秒）


def _night_done_today() -> bool:
    try:
        with io.open(_NIGHT_STATE, encoding="utf-8") as fh:
            return str(json.load(fh).get("date") or "") == datetime.now().date().isoformat()
    except Exception:  # noqa: BLE001
        return False


def _mark_night_done() -> None:
    try:
        with io.open(_NIGHT_STATE, "w", encoding="utf-8") as fh:
            json.dump({"date": datetime.now().date().isoformat()}, fh)
    except Exception:  # noqa: BLE001
        logger.warning("browser_bili: 写夜间状态失败", exc_info=True)


def _should_explore() -> bool:
    """判断现在该不该自己去看视频。"""
    now = datetime.now()
    if not (9 <= now.hour < 24):
        return False
    s = _read_soul()
    boredom = float(s.get("boredom") or 0)
    curiosity = float(s.get("curiosity") or 0)
    # 一小时内最多看一次
    try:
        last = os.path.getmtime(_DIARY)
        if time.time() - last < 3600:
            return False
    except Exception:  # noqa: BLE001
        pass
    if boredom >= 0.45 or curiosity >= 0.8:
        return True
    # 心情平平的时候也偶尔自发去看（每次检查 15% 概率）
    return random.random() < 0.15


# ---------- 分享节奏：一天几条 / 他没回就先别刷 ----------

def _share_state() -> dict:
    try:
        with io.open(_SHARE_STATE, encoding="utf-8") as fh:
            d = json.load(fh)
        if isinstance(d, dict):
            return d
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_share_state(d: dict) -> None:
    try:
        with io.open(_SHARE_STATE, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        logger.warning("browser_bili: _save_share_state 写盘失败", exc_info=True)
        pass


def _last_user_ts() -> float:
    """主人最后一次说话的时间（heart 每轮都在维护这个字段）。"""
    try:
        with io.open(_HEART_STATE, encoding="utf-8-sig") as fh:
            return float(json.load(fh).get("last_user_ts") or 0)
    except Exception:  # noqa: BLE001
        return 0.0


def _share_block_reason() -> str | None:
    """该不该闭嘴：返回原因就闭嘴，返回 None 才发。"""
    s = _share_state()
    today = datetime.now().strftime("%Y-%m-%d")
    count = int(s.get("count") or 0) if s.get("day") == today else 0
    last = float(s.get("last_ts") or 0)
    if count >= _SHARE_DAILY_CAP:
        return f"今天已经主动分享 {count} 条，够了"
    if last and time.time() - last < _SHARE_MIN_GAP:
        left = int((_SHARE_MIN_GAP - (time.time() - last)) / 60) + 1
        return f"离上一条还不到 {_SHARE_MIN_GAP // 60} 分钟，再等 {left} 分钟"
    if last and _last_user_ts() < last:
        return "上一条分享他还没回，先别刷屏"
    return None


def _opener_of(text: str) -> str:
    """取开头几个字当「上次的开头」，提醒模型别重复。"""
    head = re.split(r"[，,。！？!?\n]", str(text or ""))[0].strip()
    return head[:8]


def _trim_share(text: str) -> str:
    """超长就从最后一个句末截断，别把半句话发出去。"""
    text = " ".join(str(text or "").split())
    if len(text) <= 90:
        return text
    cut = max(text.rfind("。"), text.rfind("？"), text.rfind("！"), text.rfind("，"))
    if cut >= 20:
        return text[: cut + 1]
    return text[:90]


def _mark_share(text: str) -> None:
    s = _share_state()
    today = datetime.now().strftime("%Y-%m-%d")
    count = int(s.get("count") or 0) if s.get("day") == today else 0
    _save_share_state({
        "day": today,
        "count": count + 1,
        "last_ts": time.time(),
        "last_opener": _opener_of(text),
    })


def _diary_append(result: dict) -> None:
    try:
        with io.open(_DIARY, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(result, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        logger.warning("browser_bili: _diary_append 写盘失败", exc_info=True)
        pass


async def _explore_once() -> dict | None:
    """按心情搜一个词，挑一个没看过的视频，播十几秒，回来描述。"""
    page = await _ensure_page()
    keyword, tag = _pick_topic()
    url = "https://search.bilibili.com/all?keyword=" + urllib_quote(keyword)
    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    await asyncio.sleep(2.5)

    items = await page.eval_on_selector_all(
        "a[href*='/video/BV']",
        "els => els.map(e => ({t: (e.innerText||'').trim(), h: e.href})).filter(x => x.t.length > 6)",
    )
    seen = set(_load_history())
    picked = None
    for it in items:
        href = it["h"].split("?")[0]
        if href in seen:
            continue
        picked = it
        break
    if not picked:
        return None

    video_url = picked["h"]
    title = " ".join(picked["t"].split())[:80]
    await page.goto(video_url, wait_until="domcontentloaded", timeout=45000)
    await asyncio.sleep(2)
    await _silence(page)
    try:
        await page.click(".bpx-player-ctrl-play", timeout=4000)
    except Exception:  # noqa: BLE001
        try:
            await page.click("video", timeout=2000)
        except Exception:  # noqa: BLE001
            pass
    await _silence(page)
    await asyncio.sleep(12)

    jpeg = await _shot(page)
    await _pause(page)
    desc = await asyncio.to_thread(_describe, jpeg)

    # 学一下这个视频讲了什么（有字幕才学，每天有上限）
    cookie = ""
    try:
        if _context is not None:
            raw = await _context.cookies()
            cookie = "; ".join(
                f"{c['name']}={c['value']}"
                for c in raw
                if "bilibili" in str(c.get("domain", ""))
            )
    except Exception:  # noqa: BLE001
        cookie = ""
    learned = await asyncio.to_thread(_learn_video, video_url, title, cookie)

    history = _load_history()
    history.append(video_url.split("?")[0])
    _save_history(history)

    result = {
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "keyword": keyword,
        "mood": tag,
        "title": title,
        "url": video_url,
        "desc": desc,
        "learned": learned,
    }
    _diary_append(result)
    return result


# ================= 学习：拉字幕 + 总结 =================

_VIDEO_NOTES = r"D:\AstrBot\video-notes.jsonl"
_DAILY_VIDEO_LIMIT = 10
_MAX_SUB_CHARS = 8000
_BILI_UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
}
def _bvid_of(url: str) -> str | None:
    m = re.search(r"(BV[0-9A-Za-z]{10})", str(url or ""))
    return m.group(1) if m else None


def _http_json(url: str, timeout: int = 20):
    import urllib.request

    req = urllib.request.Request(url, headers=_BILI_UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def _fetch_subtitle(bvid: str, cookie: str = "") -> tuple[str, str]:
    """返回 (标题, 字幕全文)；拿不到字幕返回 ('', '')。需要登录 Cookie 才能拿到 AI 字幕。"""
    try:
        headers = dict(_BILI_UA)
        if cookie:
            headers["Cookie"] = cookie

        def _get(url: str):
            import urllib.request

            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8", "ignore"))

        view = _get(f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}")
        data = view.get("data") or {}
        aid, cid = data.get("aid"), data.get("cid")
        title = data.get("title") or ""
        if not aid or not cid:
            return title, ""
        player = _get(f"https://api.bilibili.com/x/player/v2?aid={aid}&cid={cid}")
        subs = ((player.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
        if not subs:
            return title, ""
        # 优先中文
        subs.sort(key=lambda s: 0 if str(s.get("lan", "")).startswith("zh") else 1)
        url = subs[0].get("subtitle_url") or ""
        if url.startswith("//"):
            url = "https:" + url
        if not url:
            return title, ""
        sub = _get(url)
        body = sub.get("body") or []
        text = "".join(str(seg.get("content") or "") for seg in body)
        return title, text[:_MAX_SUB_CHARS]
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"拉字幕失败 {bvid}: {exc}")
        return "", ""


def _deepseek_cfg() -> tuple[str, str, str]:
    try:
        with io.open(r"D:\AstrBot\bot\data\cmd_config.json", encoding="utf-8-sig") as fh:
            cfg = json.load(fh)
        key = api = model = ""
        for src in cfg.get("provider_sources", []):
            if src.get("id") == "deepseek_source":
                keys = src.get("key") or []
                key = keys[0] if keys else ""
                api = src.get("api_base") or "https://api.deepseek.com/v1"
        for p in cfg.get("provider", []):
            if p.get("id") == "deepseek":
                model = p.get("model") or "deepseek-chat"
        return key, api, model
    except Exception:  # noqa: BLE001
        return "", "", ""


def _today_learned() -> int:
    try:
        n = 0
        today = datetime.now().strftime("%Y-%m-%d")
        with io.open(_VIDEO_NOTES, encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if str(item.get("ts", "")).startswith(today) and item.get("summary"):
                    n += 1
        return n
    except Exception:  # noqa: BLE001
        return 0


def _learn_video(url: str, title: str, cookie: str = "") -> list[str]:
    """拉字幕 → 让 DeepSeek 总结成 3~5 条，写进 video-notes.jsonl。

    cookie：B 站登录 Cookie，AI 字幕接口不带它多半拿不到。
    """
    try:
        if _today_learned() >= _DAILY_VIDEO_LIMIT:
            logger.info("今天学习额度已满，跳过")
            return []
        bvid = _bvid_of(url)
        if not bvid:
            return []
        real_title, text = _fetch_subtitle(bvid, cookie)
        if len(text) < 200:
            logger.info(f"{bvid} 没有可用字幕，跳过学习")
            return []
        title = real_title or title

        key, api, model = _deepseek_cfg()
        if not key:
            return []

        prompt = (
            f"下面是 B 站视频《{title}》的字幕。\n"
            "用第一人称写 3~5 条「我看完记住了什么」：每条一句话，口语，具体，"
            "讲清楚谁做了什么、为什么、结论是什么。不要空话套话。\n"
            '只输出 JSON 字符串数组，例如 ["...","..."]，不要多余文字。\n\n'
            + text
        )
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": "你是一个认真做笔记的人，只输出 JSON。"},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.4,
            "max_tokens": 600,
        }
        import urllib.request

        req = urllib.request.Request(
            api.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
        raw = data["choices"][0]["message"]["content"].strip()
        raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
        try:
            summary = json.loads(raw)
        except Exception:  # noqa: BLE001
            summary = [ln.strip("-• ") for ln in raw.splitlines() if ln.strip()][:5]
        if not isinstance(summary, list):
            summary = [str(summary)]
        summary = [str(s).strip() for s in summary if str(s).strip()][:5]

        with io.open(_VIDEO_NOTES, "a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "bvid": bvid,
                        "title": title,
                        "url": url,
                        "chars": len(text),
                        "summary": summary,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        logger.info(f"学完一个视频 {bvid}，笔记 {len(summary)} 条")
        return summary
    except Exception:  # noqa: BLE001
        logger.exception("学习视频失败")
        return []


def _match_video_notes(text: str, k: int = 2) -> list[str]:
    try:
        if not os.path.exists(_VIDEO_NOTES):
            return []
        low = (text or "").lower()
        grams = {low[i : i + 2] for i in range(max(0, len(low) - 1))}
        scored = []
        with io.open(_VIDEO_NOTES, encoding="utf-8") as fh:
            for line in fh:
                try:
                    item = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                title = str(item.get("title") or "")
                summary = item.get("summary") or []
                blob = title + "".join(summary)
                score = sum(1 for g in grams if g and g in blob.lower())
                if score >= 2:
                    scored.append((score, item.get("ts", ""), title, summary))
        scored.sort(key=lambda x: (-x[0], str(x[1])), reverse=False)
        out = []
        for _, _, title, summary in scored[:k]:
            if summary:
                out.append(f"《{title}》" + "；".join(summary[:3]))
        return out
    except Exception:  # noqa: BLE001
        return []


def urllib_quote(s: str) -> str:
    import urllib.parse

    return urllib.parse.quote(str(s or ""))
