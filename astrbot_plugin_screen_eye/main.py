"""屏幕的眼睛：截图 + 视觉模型看懂，回一段人话。

配置（`data/config/astrbot_plugin_screen_eye_config.json`）：

    api_key    智谱开放平台的 key
    model      视觉模型，默认 glm-4.6v
    max_width  截图缩放后的最大宽度，默认 1600
    prompt     给视觉模型的固定指令

两条入口：
- `/看屏幕 [问题]`：直接截图回答；
- `look_screen` 工具：主人随口问「你看我屏幕在干嘛」时由模型自己调。
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os

import requests

from astrbot.api import llm_tool, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

_CONFIG_FILE = r"D:\AstrBot\bot\data\config\astrbot_plugin_screen_eye_config.json"
_API_URL = "https://open.bigmodel.cn/api/paas/v4/chat/completions"

_DEFAULTS = {
    "api_key": "",
    "model": "glm-4.6v",
    "max_width": 1600,
    "prompt": (
        "这是用户当前电脑屏幕的截图。请用中文简要说明：这是什么界面/软件、"
        "用户在做什么、屏幕上的关键信息（标题、主要文字、报错等）。"
        "只抓重点，不要逐字转录，150 字以内。"
    ),
}


def _load_config(raw: dict | None) -> dict:
    cfg = dict(_DEFAULTS)
    try:
        with io.open(_CONFIG_FILE, encoding="utf-8-sig") as fh:
            cfg.update(json.load(fh) or {})
    except Exception:  # noqa: BLE001
        pass
    if raw:
        for k in _DEFAULTS:
            if raw.get(k):
                cfg[k] = raw[k]
    return cfg


def _grab_png(max_width: int) -> bytes:
    from PIL import ImageGrab  # 延迟导入，避免无显示器环境 import 失败

    img = ImageGrab.grab(all_screens=True)
    if max_width and img.width > max_width:
        ratio = max_width / float(img.width)
        img = img.resize((max_width, max(1, int(img.height * ratio))))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _ask(cfg: dict, image: bytes, question: str) -> str:
    key = (cfg.get("api_key") or "").strip()
    if not key:
        return "还没配 api_key（data/config/astrbot_plugin_screen_eye_config.json）。"
    prompt = (cfg.get("prompt") or "").strip()
    if question:
        prompt = f"{prompt}\n\n主人还额外问：{question}"
    payload = {
        "model": cfg.get("model") or "glm-4.6v",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/jpeg;base64,"
                            + base64.b64encode(image).decode("ascii")
                        },
                    },
                    {"type": "text", "text": prompt},
                ],
            }
        ],
        "temperature": 0.3,
    }
    r = requests.post(
        _API_URL,
        json=payload,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        timeout=90,
    )
    if r.status_code != 200:
        return f"视觉接口报错 {r.status_code}：{r.text[:200]}"
    data = r.json()
    try:
        return data["choices"][0]["message"]["content"].strip()
    except Exception:  # noqa: BLE001
        return f"视觉接口返回看不懂：{str(data)[:200]}"


@register("screen_eye", "dafeiyu", "让 AI 截取用户当前屏幕并用视觉模型看懂，可以在聊天里问它“你看我屏幕在干嘛”", "1.0.0")
class ScreenEye(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self.cfg = _load_config(config)

    def _look(self, question: str) -> str:
        try:
            img = _grab_png(int(self.cfg.get("max_width") or 1600))
        except Exception as exc:  # noqa: BLE001
            logger.warning("screen_eye: 截图失败", exc_info=True)
            return f"截图失败：{exc}"
        try:
            return _ask(self.cfg, img, question)
        except Exception as exc:  # noqa: BLE001
            logger.warning("screen_eye: 视觉调用失败", exc_info=True)
            return f"看图失败：{exc}"

    @filter.command("看屏幕")
    async def cmd_look(self, event: AstrMessageEvent, question: str = ""):
        text = await asyncio.to_thread(self._look, question.strip())
        logger.info("screen_eye: 看屏幕 %d 字", len(text))
        yield event.plain_result(text)

    @llm_tool(name="look_at_screen")
    async def look_screen(self, event: AstrMessageEvent, question: str = "") -> str:
        """看一眼主人现在的电脑屏幕，用视觉模型看懂后回答。主人问「你看我屏幕在干嘛」「屏幕上是什么」时用它。

        Args:
            question(string): 主人具体想问什么，没有就留空
        """
        return await asyncio.to_thread(self._look, (question or "").strip())
