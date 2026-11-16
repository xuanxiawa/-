"""大肥鱼的画笔：一句话出图。

走云端「OpenAI 兼容」的 images/generations（默认硅基流动），出图后落盘再发进聊天。
不依赖本机显卡——这台是 AMD 核显，跑不动本地 ComfyUI（见坑 45）。

配置见 _conf_schema.json：api_key / base_url / model / size。
没配 key 时不报错刷屏，只在被调用时回一句「还没解锁画笔」。
"""

from __future__ import annotations

import base64
import io
import json
import os
import time

import aiohttp

from astrbot.api import llm_tool, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image
from astrbot.api.star import Context, Star, register
from astrbot.core.message.message_event_result import MessageChain

_OUT = r"D:\AstrBot\bot\data\plugin_data\astrbot_plugin_paint"

# 画幅 → 宽高（都要能被 8 整除，主流服务商都吃这个）
SIZES = {
    "1:1": "1024x1024",
    "3:4": "768x1024",
    "4:3": "1024x768",
    "16:9": "1280x720",
    "9:16": "720x1280",
    "2:3": "832x1216",
    "3:2": "1216x832",
}


class PaintError(RuntimeError):
    pass


def _pick_size(raw: str) -> str:
    t = (raw or "").strip()
    if t in SIZES:
        return SIZES[t]
    if "x" in t.lower() and t.replace("x", "").replace("X", "").isdigit():
        return t.lower()
    return SIZES["1:1"]


# Qwen 系（尤其 Qwen-Image-Edit）只吃它自己的推荐分辨率，喂 1024x1024 也能跑但会糊
QWEN_SIZES = {
    "1:1": "1328x1328",
    "3:4": "1140x1472",
    "4:3": "1472x1140",
    "16:9": "1664x928",
    "9:16": "928x1664",
    "2:3": "1056x1584",
    "3:2": "1584x1056",
}


def _pick_size_for(raw: str, model: str) -> str:
    if model.lower().startswith("qwen/") or "kontext" in model.lower():
        t = (raw or "").strip()
        if t in QWEN_SIZES:
            return QWEN_SIZES[t]
        if "x" in t.lower():
            return t.lower()
        return QWEN_SIZES["1:1"]
    return _pick_size(raw)


def _to_data_url(path: str) -> str:
    with io.open(path, "rb") as fh:
        raw = fh.read()
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


# 设定图是「多视图拼版」：整张喂进去模型会犯迷糊（把鲸尾画成一条鲸、让角色骑上去）。
# 2026-11-09 实测：先切成单人正面那一格再送，半鲸形态才画对。
REF_KINDS = {
    "人形": [("01_人形.png", 4, 0)],
    # 06 是拿定版 Q 版改出来的正经半鲸参考图；02 那张设计稿切片太窄，喂进去会画成糊的一团
    "半鲸": [("06_半鲸_Q版.png", 1, 0), ("02_半鲸.png", 4, 0)],
    "Q版": [("05_Q版_鲸鳍耳.png", 1, 0), ("04_Q版_毛衣.png", 1, 0), ("03_Q版.png", 3, 0)],
}
DEFAULT_REF_KIND = "Q版"


def _ref_for(kind: str) -> str:
    kind = (kind or "").strip()
    key = next((k for k in REF_KINDS if kind == k), None) or next(
        (k for k in REF_KINDS if k in kind or kind in k), DEFAULT_REF_KIND
    )
    picked = None
    for fname, total, idx in REF_KINDS[key]:
        src = os.path.join(_OUT, "ref", fname)
        if os.path.exists(src):
            picked = (src, total, idx)
            break
    if picked is None:
        return ""
    src, total, idx = picked
    dst = os.path.join(_OUT, "ref", f"crop_{key}.png")
    try:
        if os.path.exists(dst) and os.path.getmtime(dst) >= os.path.getmtime(src):
            return dst
    except OSError:
        pass
    try:
        from PIL import Image as _PIL

        im = _PIL.open(src)
        if total == 1:
            im.save(dst)
            return dst
        w = im.width / total
        im.crop((int(w * idx), 0, int(w * (idx + 1)), im.height)).save(dst)
        return dst
    except Exception:  # noqa: BLE001
        return src


@register("paint", "dafeiyu", "一句话出图：云端文生图，画完发到聊天里", "0.1.0")
class Paint(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self.config = config or {}
        os.makedirs(_OUT, exist_ok=True)

    # ---------- 内部 ----------
    def _cfg(self, key: str, default: str) -> str:
        v = self.config.get(key, default)
        return str(v if v is not None else default).strip() or default

    def _api_key(self) -> str:
        return str(self.config.get("api_key") or "").strip()

    def _default_ref(self, kind: str = DEFAULT_REF_KIND) -> str:
        """设定图，且已经切成单人正面那一格。kind：人形 / 半鲸 / Q版。"""
        got = _ref_for(kind)
        if got:
            return got
        return self._cfg("character_ref", os.path.join(_OUT, "ref", "01_人形.png"))

    async def _generate(self, prompt: str, size: str, ref_path: str = "") -> str:
        key = self._api_key()
        if not key:
            raise PaintError("没有 api_key：先去服务商后台领一个，填进插件配置里")
        base = self._cfg("base_url", "https://api.siliconflow.cn/v1").rstrip("/")
        use_ref = bool(ref_path) and os.path.exists(ref_path)
        if use_ref:
            # 拿设定图当参考：必须换成吃图的模型，Kolors 这条线不接 image
            model = self._cfg("character_model", "Qwen/Qwen-Image-Edit")
            size = _pick_size_for(size, model)
        else:
            model = self._cfg("model", "Kwai-Kolors/Kolors")
            size = _pick_size_for(size, model)
        payload = {
            "model": model,
            "prompt": prompt,
            "image_size": size,
            "batch_size": 1,
            "num_inference_steps": int(self.config.get("steps") or 25),
            "guidance_scale": float(self.config.get("cfg_scale") or 7.5),
        }
        if use_ref:
            payload["image"] = _to_data_url(ref_path)
        # 2026-11-09：Qwen 系支持 negative_prompt；不加的话「1girl, solo」会被画成两个一模一样的人
        if model.lower().startswith(("qwen/", "tongyi-")):
            neg = self._cfg("negative", "")
            if neg:
                payload["negative_prompt"] = neg
        timeout = aiohttp.ClientTimeout(total=int(self.config.get("timeout") or 180))
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        async with aiohttp.ClientSession(timeout=timeout) as sess:
            async with sess.post(f"{base}/images/generations", json=payload, headers=headers) as r:
                body = await r.text()
                if r.status != 200:
                    raise PaintError(f"服务商返回 {r.status}：{body[:200]}")
            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                raise PaintError(f"返回不是 JSON：{body[:120]}")
            items = data.get("images") or data.get("data") or []
            if not items:
                raise PaintError(f"没有拿到图：{body[:160]}")
            item = items[0]
            if isinstance(item, str):
                item = {"url": item}
            if item.get("b64_json"):
                raw = base64.b64decode(item["b64_json"])
            elif item.get("url"):
                async with sess.get(item["url"]) as rg:
                    if rg.status != 200:
                        raise PaintError(f"下载图片失败：HTTP {rg.status}")
                    raw = await rg.read()
            else:
                raise PaintError("返回里既没有 url 也没有 b64_json")

        out = os.path.join(_OUT, f"{int(time.time())}_{abs(hash(prompt)) % 10000:04d}.png")
        with io.open(out, "wb") as fh:
            fh.write(raw)
        logger.info(f"[paint] {model} {size} ref={bool(ref_path)} -> {out} ({len(raw) // 1024} KB) prompt={prompt[:60]}")
        return out

    async def _send(self, event: AstrMessageEvent, path: str) -> None:
        await self.context.send_message(
            session=event.unified_msg_origin,
            message_chain=MessageChain([Image.fromFileSystem(path)]),
        )

    # ---------- 工具 ----------
    @llm_tool(name="draw_picture")
    async def draw_picture(
        self,
        event: AstrMessageEvent,
        prompt: str,
        size: str = "1:1",
        as_self: bool = False,
        ref_kind: str = DEFAULT_REF_KIND,
    ) -> str:
        """画一张图发给他。他自己说「画个…」「来张…」时用。

        Args:
            prompt(string): 画面描述，中文就行。写清楚主体、动作、环境、光线、风格，比如「趴在雨天窗台上，窗外霓虹，水彩」
            size(string): 画幅，1:1 / 3:4 / 4:3 / 16:9 / 9:16，默认 1:1
            as_self(bool): 画「你自己」时传 true——会拿她的角色设定图当参考，长相和服装才稳。画别的东西别传
            ref_kind(string): as_self 为 true 时选哪套设定：人形（默认）/ 半鲸（有鲸尾的半人半鲸形态）/ Q版（二头身）
        """
        text = (prompt or "").strip()
        if not text:
            return "没说要画什么。"
        ref = ""
        if as_self:
            ref = self._default_ref(ref_kind)
            # 2026-11-09：她自己画过一次「夜晚海边」的，出来又黑又糊、身形还崩了。
            # 参考图模式下再补一句亮度和完整度，别让她把画面压成剪影。
            text = (
                "保持参考图里这个女孩的长相、发型、服装和配色，把她画成："
                + text
                + "。画面明亮清晰，人物完整清楚，不要黑暗、不要剪影"
            )
        px = _pick_size_for(size, self._cfg("character_model", "Qwen/Qwen-Image-Edit") if as_self else self._cfg("model", "Kwai-Kolors/Kolors"))
        try:
            path = await self._generate(text[:600], size, ref)
        except PaintError as exc:
            return f"画不出来：{exc}"
        except Exception as exc:  # noqa: BLE001
            logger.warning("[paint] 出图异常", exc_info=True)
            return f"画到一半出错了：{type(exc).__name__}"
        try:
            await self._send(event, path)
            return f"画好了（{px}）。"
        except Exception as exc:  # noqa: BLE001
            return f"画出来了但发不出去：{exc}"

    # ---------- 手动命令 ----------
    @filter.command("画")
    async def cmd_draw(self, event: AstrMessageEvent):
        raw = (event.message_str or "").strip()
        prompt = raw[1:].strip() if raw.startswith("画") else raw
        if not prompt:
            yield event.plain_result("用法：/画 一只在雪地里的柴犬，逆光")
            return
        try:
            path = await self._generate(prompt[:600], SIZES["1:1"])
        except PaintError as exc:
            yield event.plain_result(f"画不出来：{exc}")
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("[paint] 出图异常", exc_info=True)
            yield event.plain_result(f"画到一半出错了：{type(exc).__name__}")
            return
        yield event.image_result(path)

    @filter.command("画我")
    async def cmd_draw_self(self, event: AstrMessageEvent):
        raw = (event.message_str or "").strip()
        prompt = raw[3:].strip() if raw.startswith("画我") else raw
        if not prompt:
            prompt = "站在雨天的窗边，蓝色雾光，水彩"
        ref = self._default_ref()
        text = "保持参考图里这个女孩的长相、发型、服装和配色，把她画成：" + prompt
        try:
            path = await self._generate(text[:600], "3:4", ref)
        except PaintError as exc:
            yield event.plain_result(f"画不出来：{exc}")
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("[paint] 出图异常", exc_info=True)
            yield event.plain_result(f"画到一半出错了：{type(exc).__name__}")
            return
        yield event.image_result(path)
