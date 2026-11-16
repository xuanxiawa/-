"""两个合成后端：本地 GPT-SoVITS（克隆音色）与 edge-tts（现成的网音，兜底）。

GPT-SoVITS 那套参数、语言白名单、开头吞字的补救都是从 MaiBot 的
gpt-sovits-voice-plugin 搬过来的，只是把它的多音色/多语言路由砍成
「一套参考音频 + 语言守卫」，够风铃一个人用。
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import urllib.parse
from typing import Any

import aiohttp
from astrbot.api import logger

from . import textkit

MAX_AUDIO_BYTES = 32 * 1024 * 1024


class TTSError(RuntimeError):
    pass


class GSVEngine:
    """GPT-SoVITS api_v2（默认 http://127.0.0.1:9880）。"""

    def __init__(self, conf: dict[str, Any]) -> None:
        self.conf = conf or {}
        self.api_base = str(self.conf.get("api_base") or "http://127.0.0.1:9880").rstrip("/")
        self.timeout = float(self.conf.get("timeout") or 60)
        self._session: aiohttp.ClientSession | None = None
        self._gpt_loaded: str | None = None
        self._sovits_loaded: str | None = None
        self._lock = asyncio.Lock()

    # ── 配置自检 ──────────────────────────────────────────────────
    def missing(self) -> list[str]:
        miss: list[str] = []
        if not str(self.conf.get("refer_wav") or "").strip():
            miss.append("gsv.refer_wav（参考音频）")
        if not str(self.conf.get("prompt_text") or "").strip():
            miss.append("gsv.prompt_text（参考音频里说的那句原话，必须逐字一致）")
        ref = str(self.conf.get("refer_wav") or "").strip()
        if ref and "127.0.0.1" in self.api_base and not os.path.exists(ref):
            miss.append(f"gsv.refer_wav 路径不存在：{ref}")
        return miss

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout),
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _switch_weights(self, session: aiohttp.ClientSession) -> None:
        gpt = str(self.conf.get("gpt_weights") or "").strip()
        sovits = str(self.conf.get("sovits_weights") or "").strip()
        if gpt and gpt != self._gpt_loaded:
            url = f"{self.api_base}/set_gpt_weights?" + urllib.parse.urlencode({"weights_path": gpt})
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise TTSError(f"切 GPT 权重失败 {resp.status}: {(await resp.text())[:150]}")
            self._gpt_loaded = gpt
        if sovits and sovits != self._sovits_loaded:
            url = f"{self.api_base}/set_sovits_weights?" + urllib.parse.urlencode({"weights_path": sovits})
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise TTSError(f"切 SoVITS 权重失败 {resp.status}: {(await resp.text())[:150]}")
            self._sovits_loaded = sovits

    async def synthesize(self, text: str) -> bytes:
        miss = self.missing()
        if miss:
            raise TTSError("GPT-SoVITS 配置还不完整，缺：" + "、".join(miss))

        lang = str(self.conf.get("text_lang") or "auto").strip() or "auto"
        if lang == "auto":
            lang = textkit.detect_language(text)
        if lang not in textkit.SUPPORTED_LANGS:
            if textkit.is_readable_as_zh(text):
                logger.warning(f"[voice] 语言 {lang} 底模不支持，改用 zh 硬读")
                lang = "zh"
            else:
                raise TTSError(f"底模不支持语言 {lang}，且用中文读不出来，跳过")

        payload = {
            "text": text,
            "text_lang": lang,
            "ref_audio_path": str(self.conf.get("refer_wav") or ""),
            "prompt_text": str(self.conf.get("prompt_text") or ""),
            "prompt_lang": str(self.conf.get("prompt_lang") or "zh"),
            "speed_factor": float(self.conf.get("speed") or 1.0),
            "fragment_interval": float(self.conf.get("fragment_interval") or 0.0),
            "text_split_method": str(self.conf.get("split_method") or "cut0"),
            "min_chunk_length": int(self.conf.get("min_chunk_length") or 16),
            "overlap_length": int(self.conf.get("overlap_length") or 0),
            "top_k": int(self.conf.get("top_k") or 15),
            "top_p": float(self.conf.get("top_p") or 1.0),
            "temperature": float(self.conf.get("temperature") or 1.0),
            "media_type": "wav",
        }

        session = await self._get_session()
        async with self._lock:
            await self._switch_weights(session)
            url = f"{self.api_base}/tts"
            logger.info(f"[voice] GPT-SoVITS 合成 lang={lang} len={len(text)}")
            try:
                async with session.post(url, json=payload) as resp:
                    if resp.status != 200:
                        body = (await resp.text())[:200]
                        raise TTSError(f"GPT-SoVITS 返回 {resp.status}: {body}")
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        total += len(chunk)
                        if total > MAX_AUDIO_BYTES:
                            raise TTSError("音频响应过大，已中断")
                        chunks.append(chunk)
            except aiohttp.ClientConnectorError as exc:
                raise TTSError(f"连不上 GPT-SoVITS（{self.api_base}）：{exc}") from exc
            except asyncio.TimeoutError as exc:
                raise TTSError(f"GPT-SoVITS 合成超时（{self.timeout}s）") from exc

        data = b"".join(chunks)
        ok, detail = textkit.is_valid_audio(data)
        if not ok:
            raise TTSError(f"合成结果异常：{detail}")

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, textkit.trim_leading_silence, data)


class EdgeEngine:
    """edge-tts：免费、快、不挑机器，但音色不是克隆出来的。"""

    def __init__(self, conf: dict[str, Any]) -> None:
        self.conf = conf or {}
        self.voice = str(self.conf.get("voice") or "zh-CN-XiaoyiNeural")
        self.rate = str(self.conf.get("rate") or "")
        self.volume = str(self.conf.get("volume") or "")
        self.pitch = str(self.conf.get("pitch") or "")
        self.ffmpeg = str(self.conf.get("ffmpeg") or "ffmpeg")

    async def close(self) -> None:
        return None

    async def synthesize(self, text: str) -> bytes:
        import edge_tts

        kwargs: dict[str, Any] = {"voice": self.voice}
        if self.rate:
            kwargs["rate"] = self.rate
        if self.volume:
            kwargs["volume"] = self.volume
        if self.pitch:
            kwargs["pitch"] = self.pitch

        mp3 = os.path.join(tempfile.gettempdir(), f"fengling_edge_{os.getpid()}_{abs(hash(text)) % 10**8}.mp3")
        wav = mp3[:-4] + ".wav"
        try:
            await edge_tts.Communicate(text, **kwargs).save(mp3)
            proc = await asyncio.create_subprocess_exec(
                self.ffmpeg, "-y", "-i", mp3, "-ar", "24000", "-ac", "1", wav,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            code = await proc.wait()
            if code != 0 or not os.path.exists(wav):
                raise TTSError(f"ffmpeg 转码失败（exit {code}）")
            with open(wav, "rb") as fh:
                return fh.read()
        except TTSError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TTSError(f"edge-tts 合成失败：{exc}") from exc
        finally:
            for path in (mp3, wav):
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except OSError:
                    pass


def build_engine(conf: dict[str, Any]) -> GSVEngine | EdgeEngine:
    kind = str((conf or {}).get("engine") or "gsv").strip().lower()
    if kind == "edge":
        return EdgeEngine((conf or {}).get("edge") or {})
    return GSVEngine((conf or {}).get("gsv") or {})


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)
