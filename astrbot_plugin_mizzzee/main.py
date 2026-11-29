"""谜姬工作间 · 风铃这半边。

链路：风铃（AstrBot）→ 本地 HTTP → DSH 的 dsh-mizzzee 插件 → 设备（现在还是 mock）。

为什么绕 DSH 而不是自己连蓝牙：
  曲线引擎、安全护栏、当前状态只有一份。DSH 里我调工具、风铃在 QQ 里调工具，
  动的是同一台设备、同一条曲线——她改了强度我下一轮能看到，我起了头她可以接着改。
  BLE 设备一般只允许一个连接，所以只有一个「主人」，就是 DSH 插件。

安全：护栏全在 DSH 侧（默认 30 秒自动停、强度上限 60%、单次最长 120 秒），
风铃侧只是转发命令，改不了护栏。她只能开、停、看状态。
"""

from __future__ import annotations

import asyncio
import json
import socket
import urllib.error
import urllib.request

from astrbot.api import logger, llm_tool
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context, Star, register

DEFAULT_PORT = 50645
PORT_SCAN = range(50600, 50700)


def _http(method: str, path: str, body: dict | None = None, timeout: float = 3.0) -> dict:
    """本地 HTTP 调用。同步实现，外面用 asyncio.to_thread 包。"""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        "http://127.0.0.1:%d%s" % (DEFAULT_PORT, path),
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_any_port(method: str, path: str, body: dict | None = None) -> dict:
    """先试默认端口；DSH 端口可能随启动变化，失败就扫 50600-50700 找 /dsh-mizzzee/api/state。"""
    try:
        return _http(method, path, body)
    except Exception:  # noqa: BLE001
        pass
    for port in PORT_SCAN:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.08):
                pass
        except OSError:
            continue
        try:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
            req = urllib.request.Request(
                "http://127.0.0.1:%d%s" % (port, path),
                data=data,
                method=method,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            # 确认是谜姬工作间，不是别的服务
            if isinstance(payload, dict) and "safety" in payload:
                globals()["_PORT"] = port
                return payload
        except Exception:  # noqa: BLE001
            continue
    raise ConnectionError("找不到 DSH 的谜姬工作间（50645 / 50600-50700 都没接上）")


@register("astrbot_plugin_mizzzee", "大肥鱼", "让风铃能控制谜姬：开曲线、设强度、急停", "0.1.0")
class MizzZeeStar(Star):
    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context, config)
        self.settings = config or {}

    async def _call(self, body: dict) -> dict:
        return await asyncio.to_thread(_http_any_port, "POST", "/dsh-mizzzee/api/action", body)

    async def _state(self) -> dict:
        return await asyncio.to_thread(_http_any_port, "GET", "/dsh-mizzzee/api/state")

    @llm_tool(name="mizzzee_start")
    async def mizzzee_start_tool(
        self,
        event: AstrMessageEvent,
        preset: str = "breath",
        duration_seconds: int = 30,
        max_intensity: int = 40,
    ) -> str:
        """启动谜姬的一条强度曲线。这是主人的私密设备，**只在他明确说要、或者你确定他此刻想要的时候才用**；不确定就先问他。

        Args:
            preset(string): 曲线：breath=呼吸 / wave=波浪 / pulse=心跳 / ramp=渐强
            duration_seconds(number): 时长（秒），默认 30，最长 120，到时间自动停
            max_intensity(number): 峰值强度（%），默认 40，最高 60
        """
        key = (preset or "breath").strip().lower()
        if key not in ("breath", "wave", "pulse", "ramp"):
            return "没有这条曲线：%s（可用：呼吸 breath / 波浪 wave / 心跳 pulse / 渐强 ramp）" % key
        try:
            dur = max(1, min(int(duration_seconds or 30), 120))
            peak = max(1, min(int(max_intensity or 40), 60))
            st = await self._call(
                {"type": "start", "preset": key, "durationSeconds": dur, "maxIntensity": peak}
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("mizzzee_start 失败: %s", exc)
            return "谜姬那边连不上（DSH 工作间没开？）。先不开了。"
        return "开了「%s」：峰值 %d%%，%d 秒后自动停。（现在是模拟后端，不会真的震）" % (
            st.get("presetLabel") or key,
            peak,
            dur,
        )

    @llm_tool(name="mizzzee_set")
    async def mizzzee_set_tool(self, event: AstrMessageEvent, intensity: int = 30, seconds: int = 30) -> str:
        """直接设一个固定强度，N 秒后自动停。只在他明确要求时用。

        Args:
            intensity(number): 强度（%），0–60，0 表示停
            seconds(number): 持续秒数，1–120，默认 30
        """
        try:
            lvl = max(0, min(int(intensity or 0), 60))
            dur = max(1, min(int(seconds or 30), 120))
            st = await self._call({"type": "set", "intensity": lvl, "seconds": dur})
        except Exception as exc:  # noqa: BLE001
            logger.warning("mizzzee_set 失败: %s", exc)
            return "谜姬那边连不上（DSH 工作间没开？）。"
        if lvl == 0:
            return "停了。"
        return "设到 %d%%，%d 秒后自动停。（模拟后端）" % (lvl, dur)

    @llm_tool(name="mizzzee_stop")
    async def mizzzee_stop_tool(self, event: AstrMessageEvent) -> str:
        """立即把谜姬强度归零并停止（急停）。他说停、你觉得不对、任何不确定的时候，先调这个。"""
        try:
            await self._call({"type": "stop"})
        except Exception as exc:  # noqa: BLE001
            logger.warning("mizzzee_stop 失败: %s", exc)
            return "停不下来：DSH 工作间没响应。你手动去 DSH 那个面板按停止。"
        return "已停，强度归零。"

    @llm_tool(name="mizzzee_status")
    async def mizzzee_status_tool(self, event: AstrMessageEvent) -> str:
        """看谜姬现在什么状态：连着没、强度多少、在跑哪条曲线、还剩几秒。"""
        try:
            st = await self._state()
        except Exception as exc:  # noqa: BLE001
            logger.warning("mizzzee_status 失败: %s", exc)
            return "谜姬那边连不上（DSH 工作间没开？）。"
        if not st.get("running"):
            return "现在停着。护栏：上限 %s%%，单次最长 %s 秒。" % (
                st.get("safety", {}).get("maxIntensityPercent", 60),
                st.get("safety", {}).get("maxDurationSeconds", 120),
            )
        return "在跑「%s」，强度 %s%%，还剩 %s 秒。" % (
            st.get("presetLabel", "?"),
            st.get("intensity", 0),
            st.get("remaining", 0),
        )