"""文本与音频的小工具（移植自 MaiBot 的 gpt-sovits-voice-plugin）。

- clean_text / ensure_sentence_end：合成前把会让 GPT-SoVITS 报 400 的不可见字符清掉，
  并补上句末标点，避免最后一个字被吞。
- detect_language：假名优先，其次粤语字，再判断汉字占比（中日共用汉字，纯按比例会误判）。
- trim_leading_silence：裁净弱起音后补 500ms 静音，播放链路才不会把首字声母截掉。
- is_valid_audio：GPT-SoVITS 在参考音频和提示文本对不上时会返回“结构完整但静音”的 wav，
  只看字节大小发现不了，这里按 RMS 和时长拦。
"""

from __future__ import annotations

import io
import re
import struct
import wave
from array import array

# ─── 字符集 ──────────────────────────────────────────────────────────
_KANA = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u30fc]")
_KOREAN = re.compile(r"[\uac00-\ud7af\u1100-\u11ff]")
_HAN = re.compile(r"[\u4e00-\u9fff]")
_LATIN = re.compile(r"[a-zA-Z]")
_YUE_CHARS = frozenset("唔咁咗哋佢乜嘢咩嘅嗰嚟攰冇睇喺啱㗎冚嬲啲嗮嘞喎囉係傾俾搵揾掟攞瞓")
_SCRIPT = {
    "ru": re.compile(r"[\u0400-\u04ff]"),
    "th": re.compile(r"[\u0e00-\u0e7f]"),
    "ar": re.compile(r"[\u0600-\u06ff]"),
    "hi": re.compile(r"[\u0900-\u097f]"),
    "el": re.compile(r"[\u0370-\u03ff]"),
}

# 零宽字符 / BOM / 方向标记 / 控制符。日语音素化会 print 出来，
# 遇到 GBK 编不了的字符，GPT-SoVITS 直接 400。
_INVISIBLE = re.compile(
    r"[\u200b\u200c\u200e\u200f\u202a-\u202e\ufeff\u00ad\u2060-\u206f"
    r"\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f]"
)
_SPACES = re.compile(r"[ \t\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+")
_SENTENCE_END = frozenset("。！？!?…,.、；;:：~～）)】」』》〉\"'”’")

# 不适合念出来的内容：代码块、网址、表格、列表、HTML、Markdown 链接
SKIP_PATTERNS = (
    r"```",
    r"https?://\S+",
    r"\|\s*[-\w]+\s*\|",
    r"^\s*[-*+]\s+\S",
    r"^\s*\d+\.\s+\S",
    r"</?[a-zA-Z][^>]*>",
    r"\[[^\]]*\]\([^)]*\)",
)
_SKIP = tuple(re.compile(p, re.MULTILINE) for p in SKIP_PATTERNS)

# GPT-SoVITS v2 及以上底模的语言白名单（俄法德西泰阿印希全不支持，韩语在 Windows 上必崩）
SUPPORTED_LANGS = {"zh", "en", "ja", "yue"}

MIN_AUDIO_SECONDS = 0.5
MIN_AUDIO_RMS = 100.0


def clean_text(text: str) -> str:
    if not text:
        return ""
    out = _INVISIBLE.sub("", text)
    out = _SPACES.sub(" ", out)
    return out.strip()


def ensure_sentence_end(text: str) -> str:
    s = (text or "").rstrip()
    if not s:
        return ""
    if s[-1] in _SENTENCE_END:
        return s
    return s + "。"


def detect_language(text: str, fallback: str = "zh") -> str:
    s = text or ""
    if _KANA.search(s):
        return "ja"
    if _KOREAN.search(s):
        return "ko"
    if any(ch in _YUE_CHARS for ch in s):
        return "yue"
    for lang, pat in _SCRIPT.items():
        if pat.search(s):
            return lang
    han = len(_HAN.findall(s))
    latin = len(_LATIN.findall(s))
    if han == 0 and latin > 0:
        return "en"
    if han > 0 and han / max(1, han + latin) > 0.3:
        return "zh"
    if latin > 0:
        return "en"
    return fallback


def is_readable_as_zh(text: str) -> bool:
    """拉丁/汉字文本能用中文模型硬读；西里尔、谚文之类读不出来。"""
    return not any(pat.search(text or "") for pat in _SCRIPT.values()) and not _KOREAN.search(text or "")


def text_is_speakable(text: str, min_chars: int, max_chars: int) -> tuple[bool, str]:
    content = (text or "").strip()
    if not content:
        return False, "空文本"
    effective = len(re.sub(r"\s+", "", content))
    if effective < min_chars:
        return False, f"太短（{effective} < {min_chars}）"
    if effective > max_chars:
        return False, f"太长（{effective} > {max_chars}）"
    for pat in _SKIP:
        if pat.search(content):
            return False, f"命中不念规则 {pat.pattern!r}"
    return True, "ok"


# ─── 音频后处理 ──────────────────────────────────────────────────────
_ONSET_RATIO = 0.08
_LEAD_PAD_SECONDS = 0.15
_LEAD_FADE_SECONDS = 0.012
_MAX_LEAD_TRIM_SECONDS = 1.5


def trim_leading_silence(data: bytes) -> bytes:
    """裁掉合成结果开头那 80~140ms 前导静音和紧随的弱起音，再补一小段静音。

    2026-11-13 改：原来补 500ms、淡入 3ms。500ms 意味着每条语音在 QQ 里
    都要先静半秒才出声（实测 3.88s 的音频被撑成 4.23s），听起来就是「卡」；
    3ms 淡入等于硬起音，弱声母会被切出一声「咔」。现在补 150ms、淡入 12ms，
    阈值也从峰值 15% 降到 8%——轻声开口的字不会被当成静音裁掉。
    """
    if not data:
        return data
    try:
        with wave.open(io.BytesIO(data), "rb") as source:
            params = source.getparams()
            raw = source.readframes(source.getnframes())
    except (wave.Error, EOFError, struct.error):
        return data

    width = params.sampwidth
    channels = params.nchannels or 1
    rate = params.framerate or 1
    if not raw or width not in (2, 4):
        return data

    samples = array("h" if width == 2 else "i")
    samples.frombytes(raw[: len(raw) // width * width])
    if not samples:
        return data

    peak = max(abs(v) for v in samples) or 1
    threshold = peak * _ONSET_RATIO
    frame_count = len(samples) // channels
    onset = frame_count
    for index in range(frame_count):
        if abs(samples[index * channels]) > threshold:
            onset = index
            break

    if onset >= frame_count or onset / rate > _MAX_LEAD_TRIM_SECONDS:
        return data

    body = array(samples.typecode, samples[onset * channels :])

    fade = min(int(rate * _LEAD_FADE_SECONDS), len(body) // channels)
    for index in range(fade):
        gain = index / fade if fade else 1.0
        base = index * channels
        for channel in range(channels):
            body[base + channel] = int(body[base + channel] * gain)

    head = array(samples.typecode, [0] * (int(rate * _LEAD_PAD_SECONDS) * channels))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as target:
        target.setnchannels(params.nchannels)
        target.setsampwidth(params.sampwidth)
        target.setframerate(params.framerate)
        target.writeframes((head + body).tobytes())
    return buffer.getvalue()


def normalize_peak(data: bytes, target_dbfs: float = -1.5, max_gain: float = 3.0) -> bytes:
    """把整条语音的峰值拉到目标电平，只放大不压缩。

    2026-11-13 加：合成结果普遍偏小（实测峰值 -4.6dBFS、RMS -21dBFS），QQ 上
    得先把音量开大才听得清；一开大，底噪和「沙」的感觉就跟着上来。把峰值拉到
    -1.5dBFS、RMS 提到 -17 左右，正常音量下就听得清。

    峰值本来够响（增益 <1.02）就原样返回；上限 `max_gain` 防止把接近静音的
    结果放大成一片噪声。
    """
    if not data:
        return data
    try:
        with wave.open(io.BytesIO(data), "rb") as source:
            params = source.getparams()
            raw = source.readframes(source.getnframes())
    except (wave.Error, EOFError, struct.error):
        return data
    if params.sampwidth not in (2, 4):
        return data
    samples = array("h" if params.sampwidth == 2 else "i")
    samples.frombytes(raw[: len(raw) // params.sampwidth * params.sampwidth])
    if not samples:
        return data
    peak = max(abs(v) for v in samples)
    if peak <= 0:
        return data
    full = 32767 if params.sampwidth == 2 else 2147483647
    target = full * (10 ** (target_dbfs / 20.0))
    gain = min(max_gain, float(target) / peak)
    if gain <= 1.02:
        return data
    top = full - 1
    for index, value in enumerate(samples):
        scaled = int(value * gain)
        samples[index] = top if scaled > top else (-full if scaled < -full else scaled)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as target_wav:
        target_wav.setnchannels(params.nchannels)
        target_wav.setsampwidth(params.sampwidth)
        target_wav.setframerate(params.framerate)
        target_wav.writeframes(samples.tobytes())
    return buffer.getvalue()


def _rms(samples: "array", channels: int) -> float | None:
    if not samples:
        return None
    total = 0
    count = 0
    step = max(1, channels)
    for index in range(0, len(samples), step):
        value = samples[index]
        total += value * value
        count += 1
    if not count:
        return None
    return (total / count) ** 0.5


def is_valid_audio(data: bytes) -> tuple[bool, str]:
    if not data or len(data) < 100:
        return False, f"数据过短（{len(data or b'')} 字节）"
    try:
        with wave.open(io.BytesIO(data), "rb") as source:
            frames = source.getnframes()
            rate = source.framerate or 24000
            channels = source.nchannels or 1
            width = source.sampwidth
            raw = source.readframes(frames)
    except (wave.Error, EOFError, struct.error) as exc:
        return False, f"不是合法 wav：{exc}"

    seconds = frames / rate if rate else 0
    if seconds < MIN_AUDIO_SECONDS:
        return False, f"时长过短（{seconds:.2f}s）"
    if width not in (2, 4):
        return True, "ok"

    samples = array("h" if width == 2 else "i")
    samples.frombytes(raw[: len(raw) // width * width])
    level = _rms(samples, channels)
    if level is None:
        return False, "读不出采样"
    if level < MIN_AUDIO_RMS:
        return False, f"几乎静音（RMS {level:.1f}）"
    return True, "ok"
