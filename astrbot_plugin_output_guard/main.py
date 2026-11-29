"""发送前：把模型漏出来的「工具调用」标记和「假图片」标签清掉，能救的顺手真的执行掉。

背景一（工具调用）：有些调用路径下，模型不老老实实走原生函数调用，而是把工具调用当正文写：
    <tool_call>{"name":"render_meme","arguments":"{\\"template\\":\\"举牌\\",...}"}</tool_call>
AstrBot 会把它当普通文字发出去（用户看到一堆 JSON），更糟的是**工具其实没执行**，
于是「答应了要做图，图却没出来」。

背景二（假图片，2026-11-20 加）：模型想配图却没走 send_sticker / render_meme，
直接在正文里写了 HTML 或 markdown 图片标签：
    <img src="https://example.com/placeholder.png" alt="" />
    ![舒服了](https://example.com/placeholder.png)
QQ 不渲染 HTML，这串标签就原样露在聊天框里。本地文件或能下到的 URL 转成真图片发出去，
取不到的（占位域名、失效链接）直接删掉，只留文字。

这个插件在 result 装饰阶段（发送前）做三件事：
  1. 把这些标记从正文里抠掉；
  2. 如果名字在白名单里（做图/发表情这类无副作用或本来就要发东西的工具），
     就解析参数、真的调一次工具——图就发出去了。
  3. 正文里的 <img> / ![](url) 转成真图片组件或删掉。

白名单之外的工具（发说说、改昵称、戳一戳……）只清文字、不补执行：
模型幻觉出一个写操作就去真的执行，风险太大。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from urllib.parse import unquote, urlparse

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star, register

_OPEN = re.compile(r"<\s*tool_call\s*>", re.I)
_CLOSE = re.compile(r"</\s*(?:tool_call|function_call)\s*>", re.I)
_LEFTOVER = re.compile(r"<\s*/?\s*(?:tool_call|function_call)\s*>", re.I)
# DeepSeek 漏出来的内部标记：</｜｜DSML｜｜ invoke> 之类
_DSML = re.compile(r"<[^<>\n]*?DSML[^<>\n]*>", re.I)
# DSML 的调用块开头：<｜｜DSML｜｜ invoke name="render_meme">（也可能叫 tool_call）
_DSML_OPEN = re.compile(
    r"<\s*[^\s<>]*DSML[^\s<>]*\s*(?:invoke|tool_call|tool_calls)\b([^<>]*)>", re.I
)
_DSML_CLOSE = re.compile(
    r"</\s*[^\s<>]*DSML[^\s<>]*\s*(?:invoke|tool_call|tool_calls)\s*>", re.I
)
# <｜｜DSML｜｜ parameter name="template">举牌</｜｜DSML｜｜ parameter>
_DSML_PARAM = re.compile(
    r"<\s*[^\s<>]*DSML[^\s<>]*\s*parameter\b([^<>]*)>(.*?)"
    r"</\s*[^\s<>]*DSML[^\s<>]*\s*parameter\s*>",
    re.I | re.S,
)
_ATTR_NAME = re.compile(r"""name\s*=\s*["']([^"']+)["']""", re.I)
_LOOSE = re.compile(
    r'\n?\s*\{\s*"name"\s*:\s*"[^"]+"\s*,\s*"(?:arguments|args|parameters)"\s*:.*$', re.S
)

# 正文里的「假图片」：HTML <img ...> 或 markdown ![](url)。
# 两种写法的 URL 分别来自 src 属性和括号里，统一在 _iter_fake_images 里取。
_IMG_ANY = re.compile(
    r"<\s*img\b[^>]*>"
    r"|!\[[^\]]*\]\(\s*<?(?P<mdurl>[^)\s>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)",
    re.I,
)
_SRC_ATTR = re.compile(r"""\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)

_MAX_IMAGES = 2  # 一条消息最多转 2 张真图，防一个坏链接把整条卡住
_MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 单张 10MB 上限

# 只补执行这些：要么产出图片直接发给用户，要么本身就是「发东西」
_SALVAGE = {"render_meme", "send_sticker", "save_sticker"}
_MAX_CALLS = 2  # 一条消息最多补执行几次，防手滑


def _in_code_block(text: str, pos: int) -> bool:
    """这段是不是在 ``` 代码块里（在讲代码/讲格式的时候别动手）。"""
    try:
        return text.count("```", 0, pos) % 2 == 1
    except Exception:  # noqa: BLE001
        return False


def _norm_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        for _ in range(2):  # 常见是双重编码："{\"text\": ...}"
            try:
                raw = json.loads(raw)
            except Exception:  # noqa: BLE001
                return {}
            if isinstance(raw, dict):
                return raw
        return {}
    return {}


def _extract(text: str) -> tuple[str, list[tuple[str, dict]]]:
    """抠掉工具调用标记，返回（清理后的正文, [(工具名, 参数)]）。"""
    calls: list[tuple[str, dict]] = []
    spans: list[tuple[int, int]] = []
    decoder = json.JSONDecoder()

    for m in _OPEN.finditer(text):
        start = m.start()
        if _in_code_block(text, start):
            continue
        rest = text[m.end():]
        brace = rest.find("{")
        if brace < 0:
            spans.append((start, m.end()))  # 只有开始标签，标签本身也删掉
            continue
        try:
            obj, end = decoder.raw_decode(rest, brace)
        except Exception:  # noqa: BLE001
            spans.append((start, m.end()))
            continue
        end_abs = m.end() + end
        # 后面可能跟着 </tool_call>，也可能是一串 DSML 残片
        tail = text[end_abs:end_abs + 300]
        cut = end_abs
        cm = _CLOSE.search(tail)
        if cm:
            cut = end_abs + cm.end()
        else:
            dm = _DSML.search(tail)
            if dm and dm.start() < 40:
                cut = end_abs + dm.end()
        spans.append((start, cut))

        if isinstance(obj, dict) and isinstance(obj.get("name"), str):
            args = _norm_args(
                obj.get("arguments", obj.get("args", obj.get("parameters", {})))
            )
            calls.append((obj["name"], args))

    # 没有标签、只有裸 JSON 行的情况（先把已经抠掉的位置糊成空格，避免重复命中）
    masked = list(text)
    for a, b in spans:
        for i in range(a, b):
            masked[i] = " "
    masked = "".join(masked)
    m = _LOOSE.search(masked)
    if m and not _in_code_block(text, m.start()):
        pos = m.start()
        while pos < len(text) and text[pos] in " \t\r\n":
            pos += 1
        try:
            obj, end = decoder.raw_decode(text, pos)
        except Exception:  # noqa: BLE001
            obj, end = None, 0
        if isinstance(obj, dict) and isinstance(obj.get("name"), str):
            args = _norm_args(
                obj.get("arguments", obj.get("args", obj.get("parameters", {})))
            )
            calls.append((obj["name"], args))
            spans.append((pos, pos + end))

    # DSML 形态（DeepSeek 的另一种漏法）：标签里带 name，参数可能是 JSON 体，
    # 也可能是 <｜｜DSML｜｜ parameter name="x">值</...>。
    for m in _DSML_OPEN.finditer(text):
        start = m.start()
        name_m = _ATTR_NAME.search(m.group(1) or "")
        if not name_m:
            continue
        name = (name_m.group(1) or "").strip()
        if not name:
            continue
        body_start = m.end()
        cm = _DSML_CLOSE.search(text, body_start)
        body_end = cm.start() if cm else min(len(text), body_start + 4000)
        body = text[body_start:body_end]

        args: dict = {}
        brace = body.find("{")
        if brace >= 0:
            try:
                obj, _ = decoder.raw_decode(body, brace)
                if isinstance(obj, dict):
                    # 兼容 {"name":..,"arguments":"<json 字符串>"} 这种套娃
                    raw_args = obj.get(
                        "arguments", obj.get("args", obj.get("parameters", obj))
                    )
                    args = _norm_args(raw_args)
                    name = str(obj.get("name") or name)
            except Exception:  # noqa: BLE001
                args = {}
        if not args:
            for pm in _DSML_PARAM.finditer(body):
                km = _ATTR_NAME.search(pm.group(1) or "")
                if km:
                    args[km.group(1)] = pm.group(2).strip()

        calls.append((name, args))
        spans.append((start, cm.end() if cm else body_end))

    if not spans:
        return text, []

    # 去重（同一句里重复写的调一次就够）
    uniq: list[tuple[str, dict]] = []
    seen = set()
    for name, args in calls:
        key = (name, json.dumps(args, ensure_ascii=False, sort_keys=True))
        if key in seen:
            continue
        seen.add(key)
        uniq.append((name, args))
    calls = uniq

    spans.sort()
    out, cursor = [], 0
    for a, b in spans:
        if a < cursor:  # 重叠就并起来
            cursor = max(cursor, b)
            continue
        out.append(text[cursor:a])
        cursor = b
    out.append(text[cursor:])
    cleaned = "".join(out)

    # 兜底：标签残片、DSML 残片、多余空行
    cleaned = _LEFTOVER.sub("", cleaned)
    cleaned = _DSML.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, calls


def _img_src(tag: str) -> str:
    """从 <img ...> 标签里取 src。"""
    m = _SRC_ATTR.search(tag or "")
    if not m:
        return ""
    return (m.group(1) or m.group(2) or m.group(3) or "").strip()


def _local_image_path(url: str) -> str | None:
    """把 file:// 或本地绝对路径转成 Windows 路径；不是本地路径就返回 None。"""
    if not url:
        return None
    u = url.strip().strip("<>")
    if u.lower().startswith("file://"):
        try:
            parsed = urlparse(u)
            path = parsed.path or ""
            if parsed.netloc and parsed.netloc.lower() not in ("", "localhost"):
                path = f"//{parsed.netloc}{path}"
            if re.match(r"^/[A-Za-z]:", path):  # /D:/xxx → D:/xxx
                path = path[1:]
            if not path:
                return None
            return unquote(path).replace("/", os.sep)
        except Exception:  # noqa: BLE001
            return None
    if re.match(r"^[A-Za-z]:[\\/]", u) or u.startswith("\\\\"):
        return u
    if u.startswith("/") and os.path.isfile(u):
        return u
    return None


async def _download(url: str) -> bytes | None:
    """下载一张图；非图片、太大、超时、非 2xx 都返回 None。"""
    try:
        import httpx  # 跟着 AstrBot 带进来，缺了也不影响别的功能
    except Exception:  # noqa: BLE001
        return None
    try:
        async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code >= 400:
                    return None
                ctype = (resp.headers.get("content-type") or "").lower()
                if ctype and not ctype.startswith("image/"):
                    return None
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > _MAX_IMAGE_BYTES:
                        return None
                return bytes(buf) or None
    except Exception:  # noqa: BLE001
        return None


async def _resolve_image(url: str) -> Image | None:
    """把一个 URL/路径变成能发的 Image 组件；取不到就 None。"""
    u = (url or "").strip()
    if not u:
        return None
    try:
        low = u.lower()
        if low.startswith("data:image/"):
            _, _, payload = u.partition(",")
            payload = payload.strip()
            if not payload or len(payload) > _MAX_IMAGE_BYTES:
                return None
            return Image.fromBase64(payload)
        local = _local_image_path(u)
        if local:
            return Image.fromFileSystem(local) if os.path.isfile(local) else None
        if low.startswith("http://") or low.startswith("https://"):
            data = await _download(u)
            return Image.fromBytes(data) if data else None
        return None
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"output_guard: 图片解析失败 {u[:80]}: {exc}")
        return None


async def _materialize_images(text: str, convert: bool = True) -> tuple[list, int, int]:
    """把正文里的 <img> / ![](url) 换成真图片组件。

    返回 (组件列表, 转成真图的数量, 删掉的假标签数量)。
    组件列表为空表示「这段没有可处理的图片标签」，调用方保留原文。
    convert 保持原文本组件的转义设置，重建 Plain 时别把它改掉。
    """
    parts: list = []
    pos = 0
    made = dropped = 0
    for m in _IMG_ANY.finditer(text):
        if _in_code_block(text, m.start()):
            continue
        seg = text[pos:m.start()]
        if seg.strip():
            parts.append(Plain(seg, convert=convert))
        pos = m.end()
        if made >= _MAX_IMAGES:
            dropped += 1  # 超过上限的标签也删掉，别再露出去
            continue
        url = (m.group("mdurl") or "").strip() or _img_src(m.group(0))
        img = await _resolve_image(url)
        if img is not None:
            parts.append(img)
            made += 1
        else:
            dropped += 1
    if not made and not dropped:
        return [], 0, 0
    tail = text[pos:]
    if tail.strip():
        parts.append(Plain(tail, convert=convert))
    return parts, made, dropped


@register(
    "output_guard",
    "dafeiyu",
    "发送前清掉模型漏出来的工具调用标记和假图片标签，能救的顺手真的执行",
    "1.2.0",
)
class OutputGuard(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self._seq = 0

    # 优先级放最后，保证在别的装饰器（meme_manager 等）改完之后再清
    @filter.on_decorating_result(priority=-1000)
    async def clean(self, event: AstrMessageEvent):
        try:
            res = event.get_result()
            if res is None or not res.chain:
                return

            all_calls: list[tuple[str, dict]] = []
            changed = False
            made = dropped = 0
            kept: list = []

            for comp in res.chain:
                text = getattr(comp, "text", None)
                if not isinstance(text, str) or not text:
                    kept.append(comp)
                    continue

                new, calls = _extract(text)
                if new != text:
                    changed = True
                all_calls.extend(calls)
                if not new.strip():
                    continue  # 整段都是标记，这条不用发了

                parts, made_n, dropped_n = await _materialize_images(
                    new, convert=getattr(comp, "convert", True)
                )
                if parts:
                    kept.extend(parts)  # 文字段与图片按原顺序排好
                    made += made_n
                    dropped += dropped_n
                    changed = True
                else:
                    if new != text:
                        try:
                            comp.text = new
                        except Exception:  # noqa: BLE001
                            pass
                    kept.append(comp)

            if changed:
                try:
                    res.chain = kept
                except Exception:  # noqa: BLE001
                    pass

            did = await self._salvage_all(event, all_calls)
            if changed or did or made or dropped:
                logger.info(
                    f"output_guard: 清掉 {len(all_calls)} 个漏出来的工具调用标记，"
                    f"补执行 {did} 个；图片标签转真图 {made} 张、删掉 {dropped} 个"
                )
        except Exception:  # noqa: BLE001
            logger.warning("output_guard: 清理失败", exc_info=True)

    async def _salvage_all(
        self, event: AstrMessageEvent, calls: list[tuple[str, dict]]
    ) -> int:
        done, seen = 0, set()
        for name, args in calls:
            if done >= _MAX_CALLS:
                break
            if name not in _SALVAGE:
                logger.info(f"output_guard: {name} 不在白名单，只清文字不补执行")
                continue
            key = (name, json.dumps(args, ensure_ascii=False, sort_keys=True))
            if key in seen:
                continue
            seen.add(key)
            if await self._run_tool(event, name, args):
                done += 1
        return done

    async def _run_tool(self, event: AstrMessageEvent, name: str, args: dict) -> bool:
        try:
            self._seq += 1
            mgr = self.context.get_llm_tool_manager()
            tool = mgr.get_func(name)
            if tool is None:
                logger.warning(f"output_guard: 正文里写了 {name}，但工具没注册，跳过")
                return False
            ctx = None
            try:
                from astrbot.core.astr_agent_context import (
                    AgentContextWrapper,
                    AstrAgentContext,
                )

                ctx = AgentContextWrapper(
                    context=AstrAgentContext(context=self.context, event=event)
                )
            except Exception:  # noqa: BLE001
                ctx = None

            if ctx is not None:
                await tool.call(ctx, **(args or {}))
                return True

            handler = getattr(tool, "handler", None)
            if handler is None:
                logger.warning(f"output_guard: {name} 没有可调用的 handler，跳过")
                return False
            ret = handler(event, **(args or {}))
            if hasattr(ret, "__aiter__"):  # async generator
                async for _ in ret:
                    pass
            elif asyncio.iscoroutine(ret):
                await ret
            return True
        except Exception:  # noqa: BLE001
            logger.exception(f"output_guard: 补执行 {name} 失败")
            return False
