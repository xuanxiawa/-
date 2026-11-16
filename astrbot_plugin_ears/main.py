"""耳朵：录一段电脑正在播放的声音，转写成文字，让她「听见」你在听什么。

实现
----
- 采集：`soundcard` 的 WASAPI loopback（默认扬声器回环），16k 单声道，
  这样录到的是电脑正在放的声音，不是麦克风。
- 转写：本地 `faster_whisper` small 模型（缓存在 `D:\\AstrBot\\voice\\whisper`），
  离线、不上传。
- 入口：`/听 [秒数]`，默认 8 秒，最多 30 秒。

局限：没有接 Shazam，所以只做转写；如果是纯音乐没有歌词，可能会回「没听清」。
"""
from __future__ import annotations

import asyncio
import os
import wave

import numpy as np

from astrbot.api import logger, llm_tool
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

_SR = 16000
_DEFAULT_SECONDS = 8
_MAX_SECONDS = 30
_TMP = os.path.join(os.environ.get("TEMP") or r"C:\Windows\Temp", "dafeiyu_ears")
_WHISPER_ROOT = r"D:\AstrBot\voice\whisper"

_model = None


def _owner() -> str:
    """主人 QQ：和 soul 用同一个来源（heart 记的 umo 最后一段），不另起一份配置。"""
    try:
        with open(r"D:\AstrBot\bot\data\plugin_data\heart\umo.txt", encoding="utf-8") as fh:
            return fh.read().strip().split(":")[-1]
    except Exception:  # noqa: BLE001
        return ""


def _find_local_model() -> str | None:
    """在 HF 缓存目录里找 faster-whisper-small 的快照。"""
    base = os.path.join(_WHISPER_ROOT, "models--Systran--faster-whisper-small", "snapshots")
    try:
        snaps = [os.path.join(base, d) for d in os.listdir(base)]
        snaps = [d for d in snaps if os.path.isfile(os.path.join(d, "model.bin"))]
        return snaps[0] if snaps else None
    except Exception:  # noqa: BLE001
        return None


def _get_model():
    global _model
    if _model is not None:
        return _model
    from faster_whisper import WhisperModel

    local = _find_local_model()
    if local:
        _model = WhisperModel(local, device="cpu", compute_type="int8")
    else:
        _model = WhisperModel("small", device="cpu", compute_type="int8")
    return _model


def _record(seconds: int) -> str:
    """录一段系统回环音频，返回 wav 路径。"""
    import soundcard as sc

    os.makedirs(_TMP, exist_ok=True)
    path = os.path.join(_TMP, "listen.wav")
    speaker = sc.default_speaker()
    mic = sc.get_microphone(id=str(speaker.name), include_loopback=True)
    frames = []
    with mic.recorder(samplerate=_SR, channels=1) as rec:
        # 分块读，避免一次性大内存
        chunk = _SR // 2
        for _ in range(int(seconds * 2)):
            frames.append(rec.record(numframes=chunk))
    data = np.concatenate(frames, axis=0)
    pcm = np.clip(data, -1.0, 1.0)
    pcm = (pcm * 32767).astype(np.int16)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(_SR)
        wf.writeframes(pcm.tobytes())
    return path


def _read_wav(path: str) -> "np.ndarray":
    """把 wav 读成 16k 单声道 float32，绕开 faster-whisper 的 PyAV 解码（版本不兼容）。"""
    with wave.open(path, "rb") as wf:
        raw = wf.readframes(wf.getnframes())
        sr = wf.getframerate()
        ch = wf.getnchannels()
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1)
    if sr != _SR:
        # 简单线性重采样，录音本身就是 16k，正常不会走到这里
        n = int(round(len(data) * _SR / sr))
        data = np.interp(np.linspace(0, len(data) - 1, n), np.arange(len(data)), data).astype(np.float32)
    return data


def _listen(seconds: int) -> str:
    path = _record(seconds)
    audio = _read_wav(path)
    model = _get_model()
    segments, info = model.transcribe(
        audio, language="zh", vad_filter=True, beam_size=1, condition_on_previous_text=False
    )
    text = "".join(seg.text for seg in segments).strip()
    if not text:
        return "我听了，但没听清（可能只有音乐没有人声）。"
    lang = getattr(info, "language", "zh")
    return f"我听到的（{lang}，约 {seconds} 秒）：\n{text}"


@register("ears", "dafeiyu", "录一段电脑正在播放的声音，转写成文字，让 AI 知道你在听什么", "1.0.0")
class Ears(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self.config = config or {}

    @filter.command("听")
    async def cmd_listen(self, event: AstrMessageEvent, seconds: str = ""):
        try:
            n = int(str(seconds).strip() or _DEFAULT_SECONDS)
        except Exception:  # noqa: BLE001
            n = _DEFAULT_SECONDS
        n = max(3, min(_MAX_SECONDS, n))
        try:
            text = await asyncio.to_thread(_listen, n)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ears: 录音/转写失败", exc_info=True)
            text = f"耳朵没打开：{exc}"
        yield event.plain_result(text)

    @llm_tool(name="listen_to_pc")
    async def listen_to_pc(self, event: AstrMessageEvent, seconds: int = _DEFAULT_SECONDS):
        """听电脑此刻正在播放的声音，转成文字，再判断是什么歌 / 什么节目。

        录的是系统扬声器回环，不是麦克风；只对主人开放。

        Args:
            seconds(int): 录几秒，3–30，默认 8
        """
        if str(event.get_sender_id()) != _owner():
            return "只有主人能让我听电脑的声音。"
        try:
            n = max(3, min(_MAX_SECONDS, int(seconds or _DEFAULT_SECONDS)))
        except Exception:  # noqa: BLE001
            n = _DEFAULT_SECONDS
        try:
            return await asyncio.to_thread(_listen, n)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ears: 工具调用录音失败", exc_info=True)
            return f"耳朵没打开：{exc}"
