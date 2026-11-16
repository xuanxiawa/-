"""抖音的眼睛：分享链接 → 下载视频 → 抽帧 → 视觉模型看懂 → 让她说自己的想法。

为什么需要这个插件
------------------
主人在 QQ 里发抖音分享卡片时，到她这边只剩一段纯文本：

    6.17 复制打开抖音，看看【企鹅加德的作品】ai届最严厉的父亲他来了 # 大模型 ...
    https://v.douyin.com/YXfj9JWFGjo/

她只能靠标题猜，嘴上说「打不开」，或者干脆把视频转发回去——但主人要的不是转发，
是她看完之后自己的想法。

这个插件做三件事：
  1. 认出抖音链接（v.douyin.com 短链 / douyin.com/video/<id> / iesdouyin 分享页）；
  2. 解析出标题、作者、视频直链，把视频下到本地（解析复用 media_parser 的
     DouyinParser，它自带 a_bogus 签名与 ttwid 注册，自己重写不值得）；
  3. ffmpeg 抽 4 帧交给视觉模型描述，再把这整块挂到本轮用户消息尾部（temp，不进历史）。

她收到的是一个「我确实看过」的画面描述，接下来用她自己的语气聊就行了。
不发送任何视频/文件给主人——主人明确说过不要转发，要的是她的想法。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

try:  # 临时注入块：只给模型看，不进对话历史
    from astrbot.core.agent.message import TextPart as _TextPart
except Exception:  # noqa: BLE001
    _TextPart = None

# ---------------------------------------------------------------- 常量

_FFMPEG_CANDIDATES = (
    Path(r"D:\大肥鱼\插件\ffmpeg\bin\ffmpeg.exe"),
    Path(r"C:\Users\HONOR\.pyffmpeg\bin\ffmpeg.exe"),
)
_MEDIA_PARSER_DIR = Path(r"D:\大肥鱼-data\plugins\astrbot_plugin_media_parser")
_DATA = Path(get_astrbot_plugin_data_path()) / "douyin_eye"
_VIDEOS = _DATA / "videos"
_FRAMES = _DATA / "frames"
_CACHE_FILE = _DATA / "cache.json"

VISION_PROVIDER_ID = "zhipu_vision"
FRAME_COUNT = 4
FRAME_MAX_WIDTH = 900
VISION_TIMEOUT = 60
PARSE_TIMEOUT = 60
DOWNLOAD_TIMEOUT = 180
TOTAL_TIMEOUT = 150            # 解析+下载+抽帧的总上限，超了就放弃这一轮
MAX_VIDEO_MB = 200
MAX_VIDEOS = 30                # 本地最多留 30 个 mp4，多的删最旧的
MAX_VIDEO_BYTES = 800 * 1024 * 1024
FAIL_TTL = 300                 # 解析失败后 5 分钟内不重试，免得每轮都卡一遍
RATE_WINDOW = 60               # 同一会话 60 秒内最多解析 RATE_MAX_LINKS 条新链接
RATE_MAX_LINKS = 5
HOT_TAIL_MESSAGES = 3
CACHE_TTL = 6 * 3600           # 6 小时内追问还能答得上来
VISION_RETRY_AFTER = 600       # 视觉没出描述的，10 分钟后允许重试
MAX_CACHE_ENTRIES = 120

_LINK_PATTERNS = (
    re.compile(r"https?://v\.douyin\.com/[A-Za-z0-9_\-]+/?"),
    # 只吃 ?query 这一段，别把链接后面紧挨着的中文也吞进来
    re.compile(
        r"https?://(?:www\.)?douyin\.com/(?:video|note|slides)/\d+"
        r"(?:/?\?[^\s，。；！？、）)】\"'》」]*)?"
    ),
    re.compile(
        r"https?://(?:www\.)?iesdouyin\.com/share/(?:video|note|slides)/\d+"
        r"(?:/?\?[^\s，。；！？、）)】\"'》」]*)?"
    ),
)

_DESC_PROMPT = (
    "这是同一段抖音视频按时间先后抽的 {n} 帧（覆盖开头到结尾）。请用中文，"
    "只输出一段话：不要分点、不要重复、不要用「我刚看了个视频」这种开头。说清楚：\n"
    "1) 这是什么内容（实拍/游戏/动画/聊天录屏/软件演示），画面里在发生什么；\n"
    "2) 画面上的关键文字（标题、字幕、界面提示、角色名）；\n"
    "3) 有角色或人物的话，是谁、在做什么。\n"
    "80-140 字，口语一点。看不清就直说看不清，不要编。"
)


# ---------------------------------------------------------------- 小工具


def _ffmpeg() -> str | None:
    for p in _FFMPEG_CANDIDATES:
        if p.is_file():
            return str(p)
    from shutil import which

    return which("ffmpeg")


def _extract_links(text: str) -> list[str]:
    found: list[str] = []
    for pat in _LINK_PATTERNS:
        for m in pat.findall(text or ""):
            link = m.rstrip("，。；！？、）)】\"'》」")
            if link and link not in found:
                found.append(link)
    return found


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for seg in content:
            if isinstance(seg, str):
                out.append(seg)
            elif isinstance(seg, dict) and seg.get("type") == "text":
                out.append(str(seg.get("text") or ""))
        return "".join(out)
    return str(content or "")


def _clean_desc(text: str) -> str:
    text = (text or "").strip()
    text = re.sub(r"^\s*#+\s*", "", text, flags=re.M)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(
        r"^我(刚|刚才)?看了(个|一个)?[^，。！？]{0,15}?(视频|片段)[，,。：:！!]?\s*", "", text
    )
    text = re.sub(r"\s+", " ", text)
    return text[:260].strip()


def _load_media_parser():
    """按路径加载 media_parser 的抖音解析器（它带签名，重写不划算）。"""
    if not (_MEDIA_PARSER_DIR / "core" / "parser" / "platform" / "douyin").is_dir():
        raise RuntimeError(f"找不到 media_parser 解析器：{_MEDIA_PARSER_DIR}")

    existing = sys.modules.get("core")
    if existing is not None:
        f = getattr(existing, "__file__", "") or ""
        if not f.startswith(str(_MEDIA_PARSER_DIR)):
            raise RuntimeError("sys.modules 里已有一个同名的 core 包，跳过抖音解析")

    mp = str(_MEDIA_PARSER_DIR)
    if mp not in sys.path:
        sys.path.insert(0, mp)
    from core.parser.platform.douyin.parser import DouyinParser  # noqa: PLC0415

    return DouyinParser


def _download(url: str, headers: dict, dst: Path) -> int:
    """把视频下到本地，返回字节数；超过上限直接放弃。"""
    limit = MAX_VIDEO_MB * 1024 * 1024
    req = urllib.request.Request(url, headers=headers or {})
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".part")
    got = 0
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as fh:
            length = resp.headers.get("Content-Length")
            if length and int(length) > limit:
                raise RuntimeError(f"视频 {int(length) // 1024 // 1024}MB 超过上限")
            while True:
                chunk = resp.read(1 << 18)
                if not chunk:
                    break
                got += len(chunk)
                if got > limit:
                    raise RuntimeError("视频超过大小上限，已中断")
                fh.write(chunk)
        os.replace(tmp, dst)
        return got
    finally:
        # 失败时别把半截 .part 留在磁盘上
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _prune_videos() -> None:
    """本地只留最近 MAX_VIDEOS 个视频，总量超了再从最旧的删。"""
    try:
        files = sorted(
            _VIDEOS.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True
        )
        for old in files[MAX_VIDEOS:]:
            old.unlink(missing_ok=True)
        keep = files[:MAX_VIDEOS]
        total = 0
        for p in keep:
            try:
                total += p.stat().st_size
            except OSError:
                pass
        for p in reversed(keep):
            if total <= MAX_VIDEO_BYTES:
                break
            try:
                size = p.stat().st_size
                p.unlink()
                total -= size
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        pass


def _run(cmd: list[str], timeout: int = 90) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _duration(ffmpeg: str, path: str) -> float:
    try:
        proc = _run([ffmpeg, "-hide_banner", "-i", path], timeout=30)
        text = (proc.stderr or b"").decode("utf-8", "ignore")
        m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", text)
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"douyin_eye: 读时长失败 {path}: {exc}")
    return 0.0


def _extract_frames(ffmpeg: str, path: str, stem: str) -> list[str]:
    duration = _duration(ffmpeg, path)
    out_dir = _FRAMES / stem
    out_dir.mkdir(parents=True, exist_ok=True)
    fractions = (0.06, 0.32, 0.60, 0.88)[:FRAME_COUNT] if duration >= 3 else (0.2,)
    frames: list[str] = []
    for i, frac in enumerate(fractions):
        ts = round(duration * frac, 2)
        out = out_dir / f"{i}.jpg"
        try:
            if not out.exists() or out.stat().st_size < 1024:
                _run(
                    [
                        ffmpeg, "-hide_banner", "-loglevel", "error",
                        "-ss", str(ts), "-i", path,
                        "-frames:v", "1",
                        "-vf", f"scale={FRAME_MAX_WIDTH}:-2",
                        "-q:v", "3", "-y", str(out),
                    ],
                    timeout=60,
                )
            if out.exists() and out.stat().st_size >= 1024:
                frames.append(str(out))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"douyin_eye: 抽帧失败 {path} @{ts}: {exc}")

    # 只留最近 40 个视频的帧
    try:
        dirs = [p for p in _FRAMES.iterdir() if p.is_dir()]
        if len(dirs) > 50:
            dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            for old in dirs[40:]:
                shutil.rmtree(old, ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass
    return frames


def _resolve(link: str) -> dict:
    """解析 + 下载 + 抽帧（同步，跑在线程里）。返回素材字典。"""
    import aiohttp  # noqa: PLC0415

    DouyinParser = _load_media_parser()

    async def _parse() -> dict:
        parser = DouyinParser()
        timeout = aiohttp.ClientTimeout(total=PARSE_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            meta = await parser.parse(session, link)
        return meta or {}

    meta = asyncio.run(asyncio.wait_for(_parse(), timeout=PARSE_TIMEOUT + 10))

    stem = hashlib.sha1(link.encode("utf-8", "ignore")).hexdigest()[:12]
    author = re.sub(r"\s*\(uid:\d+\)\s*$", "", str(meta.get("author") or "")).strip()
    item = {
        "link": link,
        "title": str(meta.get("title") or "").strip(),
        "author": author,
        "timestamp": str(meta.get("timestamp") or "").strip(),
        "is_gallery": bool(meta.get("is_gallery")),
        "video": "",
        "frames": [],
        "dur": 0.0,
        "desc": "",
        "ts": time.time(),
    }

    groups = meta.get("video_urls") or []
    urls: list[str] = []
    for g in groups:
        if isinstance(g, str):
            urls.append(g)
        elif isinstance(g, (list, tuple)):
            urls.extend(str(u) for u in g if u)
    if not urls:
        # 图文/图集：没有视频，只有标题能聊
        return item

    ffmpeg = _ffmpeg()
    if not ffmpeg:
        logger.warning("douyin_eye: 找不到 ffmpeg")
        return item

    video_path = _VIDEOS / f"{stem}.mp4"
    headers = meta.get("video_headers") or {}
    last_exc = None
    for u in urls[:4]:
        try:
            if not (video_path.exists() and video_path.stat().st_size > 10 * 1024):
                _download(u, headers, video_path)
            last_exc = None
            break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            logger.debug(f"douyin_eye: 下载失败 {u[:80]}: {exc}")
    if last_exc is not None:
        raise RuntimeError(f"视频下载失败：{last_exc}")

    item["video"] = str(video_path)
    item["dur"] = round(_duration(ffmpeg, str(video_path)), 1)
    item["frames"] = _extract_frames(ffmpeg, str(video_path), stem)
    return item


# ---------------------------------------------------------------- 插件


@register(
    "douyin_eye",
    "dafeiyu",
    "抖音链接的眼睛：解析分享链接、下载视频、抽帧看懂，让她聊自己的想法",
    "1.0.0",
)
class DouyinEye(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self._cache: dict = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._fails: dict[str, float] = {}
        self._link_runs: dict[str, list[float]] = {}
        self._load_cache()
        try:
            cls = _load_media_parser()
            logger.info(f"douyin_eye: 解析器就绪（{cls.__module__}），数据目录 {_DATA}")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"douyin_eye: 解析器不可用，抖音链接只会回「打不开」：{exc}")
        try:
            cls = _load_media_parser()
            logger.info(f"douyin_eye: 解析器就绪（{cls.__module__}），数据目录 {_DATA}")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"douyin_eye: 解析器不可用，抖音链接只会回「打不开」：{exc}")

    # ---------- 缓存 ----------
    def _load_cache(self) -> None:
        try:
            self._cache = json.loads(_CACHE_FILE.read_text("utf-8"))
            if not isinstance(self._cache, dict):
                self._cache = {}
        except Exception:  # noqa: BLE001
            self._cache = {}

    def _save_cache(self) -> None:
        try:
            _DATA.mkdir(parents=True, exist_ok=True)
            tmp = _CACHE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._cache, ensure_ascii=False, indent=2), "utf-8")
            os.replace(tmp, _CACHE_FILE)
        except Exception:  # noqa: BLE001
            logger.debug("douyin_eye: 保存缓存失败", exc_info=True)

    def _cache_get(self, link: str) -> dict | None:
        item = self._cache.get(link)
        if not isinstance(item, dict):
            return None
        if time.time() - float(item.get("ts") or 0) > CACHE_TTL:
            return None
        return item

    def _cache_put(self, item: dict) -> None:
        self._cache[str(item.get("link"))] = item
        if len(self._cache) > MAX_CACHE_ENTRIES:
            keep = sorted(
                self._cache.items(),
                key=lambda kv: float((kv[1] or {}).get("ts") or 0),
                reverse=True,
            )[: int(MAX_CACHE_ENTRIES * 0.75)]
            self._cache = dict(keep)
        # 锁和会话限速表也别无限长
        for table in (self._locks, self._link_runs):
            if len(table) > 200:
                for k in list(table):
                    if k not in self._cache:
                        table.pop(k, None)
        _prune_videos()
        self._save_cache()

    # ---------- 描述 ----------
    async def _describe(self, item: dict) -> str:
        """拿抽好的帧去问视觉模型。失败返回空串。"""
        frames = item.get("frames") or []
        if not frames:
            return ""
        provider = None
        try:
            provider = self.context.get_provider_by_id(VISION_PROVIDER_ID)
        except Exception:  # noqa: BLE001
            provider = None
        if provider is None:
            logger.warning(f"douyin_eye: 没找到视觉 provider {VISION_PROVIDER_ID}")
            return ""
        try:
            resp = await asyncio.wait_for(
                provider.text_chat(
                    prompt=_DESC_PROMPT.format(n=len(frames)),
                    image_urls=frames,
                ),
                timeout=VISION_TIMEOUT,
            )
            return _clean_desc(getattr(resp, "completion_text", "") or "")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"douyin_eye: 视觉描述失败：{exc}")
            return ""

    async def _look(self, link: str) -> dict:
        """拿素材；同一链接并发只解析一次，失败 5 分钟内不重试。"""
        failed_at = self._fails.get(link)
        if failed_at and time.time() - failed_at < FAIL_TTL:
            return {"link": link, "error": "刚刚就失败过", "ts": time.time()}
        if len(self._fails) > 100:
            now = time.time()
            self._fails = {k: v for k, v in self._fails.items() if now - v < FAIL_TTL}
        if len(self._fails) > 100:
            now = time.time()
            self._fails = {k: v for k, v in self._fails.items() if now - v < FAIL_TTL}

        lock = self._locks.setdefault(link, asyncio.Lock())
        async with lock:
            item = self._cache_get(link)
            if item is not None:
                return item
            try:
                item = await asyncio.wait_for(
                    asyncio.to_thread(_resolve, link), timeout=TOTAL_TIMEOUT
                )
            except Exception as exc:  # noqa: BLE001
                self._fails[link] = time.time()
                logger.warning(f"douyin_eye: 解析失败 {link}: {exc}")
                return {"link": link, "error": str(exc)[:120], "ts": time.time()}

            self._fails.pop(link, None)
            if item.get("frames"):
                item["desc"] = await self._describe(item)
                if not item.get("desc"):
                    # 视觉没出描述：10 分钟后允许重试，别把空描述钉满 6 小时
                    item["ts"] = time.time() - CACHE_TTL + VISION_RETRY_AFTER
            self._cache_put(item)
            logger.info(
                f"douyin_eye: 看完 {item.get('title', '')[:24]}"
                f"（{len(item.get('frames') or [])} 帧，描述 {len(item.get('desc') or '')} 字）"
            )
            return item

    # ---------- 请求前看一眼 ----------
    @filter.on_llm_request(priority=-95)
    async def look(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        try:
            if event.get_extra("_douyin_eye_ticked"):
                return
            event.set_extra("_douyin_eye_ticked", True)

            prompt = req.prompt if isinstance(req.prompt, str) else ""
            tail_texts = [_text_of(m.get("content")) for m in (req.contexts or [])[-HOT_TAIL_MESSAGES:]]
            for part in req.extra_user_content_parts or []:
                tail_texts.append(str(getattr(part, "text", "") or ""))
            tail_text = "\n".join(tail_texts)

            links = _extract_links(prompt)
            followup = False
            if not links:
                # 主人追问「那个视频讲了啥」时，从最近几条消息里找链接
                links = _extract_links(tail_text)
                followup = bool(links)
            if not links:
                return

            umo = event.unified_msg_origin or ""
            if not followup:
                # 防刷屏：同一会话 60 秒内最多解析 5 条新链接；已缓存的不算
                now = time.time()
                runs = [t for t in self._link_runs.get(umo, []) if now - t < RATE_WINDOW]
                fresh = [l for l in links if self._cache_get(l) is None]
                if fresh and len(runs) >= RATE_MAX_LINKS:
                    logger.info("douyin_eye: 这个会话短时间内链接太多，这轮跳过")
                    return
                runs.extend([now] * max(1, len(fresh)))
                self._link_runs[umo] = runs

            blocks: list[str] = []
            for link in links[:2]:
                item = await self._look(link)
                if item.get("desc") or item.get("title"):
                    blocks.append(self._render(item, followup))
                elif item.get("error"):
                    blocks.append(
                        "【抖音链接 · 没打开】这个链接我这边打不开（只能看到分享文案里的标题），"
                        "别硬编内容，就跟他说清楚你看不到。"
                    )

            if not blocks:
                return
            block = "\n\n".join(blocks)
            if _TextPart is not None:
                req.extra_user_content_parts.append(
                    _TextPart(text=block).mark_as_temp()
                )
            else:
                req.prompt = (prompt.rstrip() + "\n\n" + block) if prompt else block
            logger.info(f"douyin_eye: 已注入 {len(blocks)} 条抖音内容")
        except Exception:  # noqa: BLE001
            logger.warning("douyin_eye: 注入失败", exc_info=True)

    def _render(self, item: dict, followup: bool) -> str:
        title = item.get("title") or "（没有标题）"
        author = item.get("author") or "未知"
        when = item.get("timestamp") or ""
        dur = item.get("dur") or 0
        label = "就是你刚才看的那个" if followup else "你看过了"
        head = f"【抖音视频 · {label}】\n标题：{title}\n作者：{author}"
        if when:
            head += f"｜发布于 {when}"
        if dur:
            head += f"｜时长约 {int(dur)} 秒"
        if item.get("is_gallery") and not item.get("video"):
            head += "\n（这条是图文作品，没有视频画面，只有文案。）"
        desc = item.get("desc") or ""
        body = f"画面：{desc}" if desc else "画面：（这次没看清，别编画面细节。）"
        tail = (
            "\n（这是你自己看到的真实内容，不是转述。用平时的语气说说你的看法、"
            "联想到的事，别复述标题、别念简介、也别把链接再发一遍。）"
        )
        return f"{head}\n{body}{tail}"
