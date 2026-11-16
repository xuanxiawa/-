"""日记生成：读人格 → 拼提示词 → 调模型 → 清洗正文。"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.core.provider.provider import Provider
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

# 用量记账（和 astrbot_plugin_usage 共用一个文件）：说说/日记是插件直接调 provider，
# 不走 AstrBot 的统计，这里手动补一笔，否则 dashboard 看不到这部分花费
_TOOLS = r"D:\大肥鱼-data\output\tools"
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)
try:
    import usage as _usage  # noqa: E402
except Exception:  # noqa: BLE001
    _usage = None

# 「观测生活」插件每天刷新的摘要，这里只读不写
OBSERVE_PLUGIN = "astrbot_plugin_observe_life"
BRIEF_NAME = "today_brief.txt"
BRIEF_MAX_AGE = 12 * 3600  # 超过 12 小时的文件当昨天的处理
NO_ACTIVITY = "（今天没有观测到他在电脑上的活动）"

# 画室写的「今日快照」：按天一份，serve.py 每 15 秒刷新。只读，不写。
STUDIO_SNAP_DIR = Path(r"D:\大肥鱼-data\output\live-panel\snapshots")
NO_STUDIO = "（今天没画画）"

# 说说（碎碎念）的默认提示词：短、具体、当场那一下
DEFAULT_MOMENT_PROMPT = """# 现在是 {today}

你想往 QQ 空间发一条碎碎念，不是日记，也不是总结——就是刚发生了一件事，你心里动了一下。

## 素材
- 老大刚说的那句：「{snippet}」
- 你现在的心情：{mood}（精力 {energy}）

## 要求
1. 第一人称，口语，{min_chars}~{max_chars} 字。句数不限：一句话、两句、三四句短的都行，别为了凑数硬拆句，也别写成小作文。
2. 写具体的：可以是你那一下的反应，也可以只写你看见/听见的细节，或者一个突然冒出来的念头。不用每句都带「我怎么样」。
3. 不要「今天真是美好的一天」这种总结腔；不要升华；不要写给谁看的口气。
4. 不要出现「作为 AI」「程序」「模型」这类词；不要写日期；不要标题；不要 Markdown；不要 emoji 连发。
5. **先分清这是谁的事**：上面那句是老大说的，话里的「我」指的是他，不是你。
   - 他的计划、他的日子、他要上的台、他要讲的东西，都归他。
   - 你只能写「他说……」「我听完……」这种反应，绝不能写成「我也要去做」「我还没想好」。
   - 他话里有「我」又有动作时，转述时一律换成「他」。
6. 指代他就是「他」或「老大」，**不许写「有人」「有个人」「被人」**——那不是陌生人，是老大。
7. **只写素材里真的发生过的事**。不许编：没发生过的对话、没问过你的问题、没说过的话，一个字都不许写。
8. 一条只写一件让你有感觉的事，但这件事可以写透——写你当时在干嘛、前后发生了什么、后来怎么想的；不要写成「今天做了A又做了B」的清单，也不要每件事平均分一句。素材太薄（只有一句「哈哈」）就写「没什么可说的」，宁可这条不发。

## 反面 → 正面（照这个改，最容易错的就是第一组）
❌ 他说他五年后要上台，我连讲什么都还没想好
✅ 他说他五年后要上台讲这五年，我问他那讲什么，他说还没想好
❌ 有人问我叫什么名字
✅ 老大问我叫什么名字，还问是哪个风铃
❌ 有人发图就纯为了好玩，我居然还想了半天他到底想说什么
✅ 老大发张图就是随手丢过来玩的，我还认真想了半天

## 输出
直接输出说说正文，不要解释。"""


class DiaryError(RuntimeError):
    """日记生成失败。"""


class DiaryWriter:
    def __init__(self, context: Any, settings: dict) -> None:
        self.context = context
        self.settings = settings

    # ---------- 人格 ----------

    async def resolve_persona(self) -> tuple[str, str]:
        """返回 (persona_id, system_prompt)。取不到时返回 ("", "")。"""
        mgr = getattr(self.context, "persona_manager", None)
        if mgr is None:
            logger.warning("找不到 persona_manager，日记将不带人格")
            return "", ""

        wanted = str(self.settings.get("persona_id") or "").strip()
        persona = None
        persona_id = wanted

        if wanted:
            try:
                persona = mgr.get_persona_v3_by_id(wanted)
            except Exception as e:  # pragma: no cover
                logger.warning(f"按 ID 取人格失败: {e}")
            if not persona:
                logger.warning(f"未找到 persona_id={wanted} 的人格，回退到当前默认人格")

        if not persona:
            try:
                persona = await mgr.get_default_persona_v3()
            except Exception as e:
                logger.warning(f"取默认人格失败: {e}")
                return "", ""

        if not persona:
            return "", ""

        persona_id = str(persona.get("name") or persona_id or "")
        prompt = str(persona.get("prompt") or "").strip()
        return persona_id, prompt

    # ---------- 观测素材 ----------

    def read_activity_brief(self) -> str:
        """读「观测生活」写的今日摘要。读不到就返回占位文本，绝不让日记失败。"""
        if not bool(self.settings.get("activity_feed_enable", True)):
            return NO_ACTIVITY
        try:
            path = Path(get_astrbot_plugin_data_path()) / OBSERVE_PLUGIN / BRIEF_NAME
        except Exception as e:
            logger.warning(f"定位观测数据目录失败：{e}")
            return NO_ACTIVITY

        if not path.exists():
            return NO_ACTIVITY
        try:
            # 昨天留下的旧文件不能当成今天
            if time.time() - path.stat().st_mtime > BRIEF_MAX_AGE:
                return NO_ACTIVITY
            text = path.read_text(encoding="utf-8").strip()
        except OSError as e:
            logger.warning(f"读取观测摘要失败：{e}")
            return NO_ACTIVITY
        return text or NO_ACTIVITY

    def read_studio_brief(self, day: str = "") -> str:
        """读画室写的今日快照（`snapshots/snapshot-YYYY-MM-DD.json`）。

        `day` 是要写的那一天：0 点后写的是「昨天」那篇，不能读成今天的。
        读不到就当她今天没画画——日记不该因为画室没开就写不出来。
        """
        want = (day or datetime.now().strftime("%Y-%m-%d")).strip()
        try:
            path = STUDIO_SNAP_DIR / f"snapshot-{want}.json"
            if not path.exists():
                return NO_STUDIO
            data = json.loads(path.read_text(encoding="utf-8"))
            if str(data.get("day") or "") != want:
                return NO_STUDIO
            return str(data.get("text") or "").strip() or NO_STUDIO
        except Exception as e:  # noqa: BLE001
            logger.warning(f"读取画室快照失败：{e}")
            return NO_STUDIO

    # ---------- 模型 ----------

    def _get_provider(self) -> Provider:
        provider = None
        wanted = str(self.settings.get("provider_id") or "").strip()
        if wanted:
            provider = self.context.get_provider_by_id(wanted)
        if not isinstance(provider, Provider):
            provider = self.context.get_using_provider()
        if not isinstance(provider, Provider):
            raise DiaryError("没有可用的 LLM 提供商，请先在 AstrBot 里配置模型")
        return provider

    # ---------- 清洗 ----------

    @staticmethod
    def clean(raw: str) -> str:
        text = (raw or "").strip()

        # 去掉 ```...``` 代码块（模型偶尔爱包一层）
        fence = re.search(r"```[a-zA-Z]*\s*(.*?)```", text, re.S)
        if fence:
            text = fence.group(1).strip()

        # 只有整段都被三引号包住时才剥壳，否则只删掉引号本身，
        # 避免把引号外面的正文一起丢掉
        text = text.strip()
        if text.startswith('"""') and text.endswith('"""') and len(text) > 6:
            text = text[3:-3].strip()
        elif text.startswith("'''") and text.endswith("'''") and len(text) > 6:
            text = text[3:-3].strip()
        else:
            text = text.replace('"""', "").replace("'''", "").strip()

        lines = [ln.rstrip() for ln in text.splitlines()]

        heading = re.compile(r"^#{1,6}\s*.*$")
        bold_only = re.compile(r"^\*\*.*\*\*$")
        date_line = re.compile(r"^\d{4}\s*[年\-/.]\s*\d{1,2}\s*[月\-/.]\s*\d{1,2}\s*日?$")
        rule_line = re.compile(r"^[-*_]{3,}$")
        label_only = re.compile(r"^(?:日记|标题|题目)\s*[:：]?$")
        label_prefix = re.compile(r"^(?:日记|标题|题目)\s*[:：]\s*(.+)$")

        # 只清理开头最多 6 行，正文中间的井号/星号一律不动
        dropped = 0
        while lines and dropped < 6:
            head = lines[0].strip()
            if not head:
                lines.pop(0)
                continue
            if (
                heading.match(head)
                or bold_only.match(head)
                or date_line.match(head)
                or rule_line.match(head)
                or label_only.match(head)
            ):
                lines.pop(0)
                dropped += 1
                continue
            match = label_prefix.match(head)
            if match:
                lines[0] = match.group(1)
            break

        text = "\n".join(lines).strip()
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    @staticmethod
    def _trim(text: str, max_chars: int) -> str:
        if len(text) <= max_chars:
            return text
        window = text[:max_chars]
        cut = max(
            window.rfind("。"),
            window.rfind("！"),
            window.rfind("？"),
            window.rfind("…"),
            window.rfind("\n"),
        )
        if cut >= max_chars * 0.6:
            return text[: cut + 1].strip()
        return window.strip()

    # ---------- 主流程 ----------

    async def write(self, recent_openings: list[str], *, chat: str = "",
                    day: str = "", scope: str = "public") -> tuple[str, str, str]:
        """生成一篇日记，返回 (正文, persona_id, persona_prompt)。

        scope 是 2026-11-13 加的分岔：

        - `public`：发到 QQ 空间的那篇。讲今天碰到的事、把情绪发出去，
          读者是好友列表，用 `diary_prompt` + `min_chars/max_chars`。
        - `local`：只进 `heart/diary.jsonl` 的那篇。写说不出口的话，
          没有读者，用 `local_diary_prompt` + `local_diary_min_chars/max_chars`。

        两篇是同一套素材、同一次触发的两个目标，不是互为备份——
        所以谁写过都不该挡住另一边（主人 2026-11-13 定的）。

        chat：今天私聊里说过的话（main.py 里 `_chat_digest()` 压成几行），
        填进提示词的 {chat} 占位；留空就当今天没怎么聊。
        day：要写的是哪一天（YYYY-MM-DD）。0 点后自动写的是「昨天」那篇，
        传空则用今天——提示词里的 {today} 和画室快照都跟着它走。
        """
        persona_id, persona_prompt = await self.resolve_persona()
        if not persona_prompt:
            logger.warning("人格提示词为空，日记会使用通用口吻")

        local = scope == "local"
        if local:
            min_chars = int(self.settings.get("local_diary_min_chars") or 80)
            max_chars = int(self.settings.get("local_diary_max_chars") or 300)
            task = str(self.settings.get("local_diary_prompt") or "").strip()
            if not task:
                raise DiaryError("local_diary_prompt 配置为空")
        else:
            min_chars = int(self.settings.get("min_chars") or 150)
            max_chars = int(self.settings.get("max_chars") or 400)
            task = str(self.settings.get("diary_prompt") or "").strip()
            if not task:
                raise DiaryError("diary_prompt 配置为空")
        if max_chars < min_chars:
            max_chars = min_chars

        recent = "\n".join(f"- {s}" for s in recent_openings if s) or "- （还没有历史日记，这是第一篇）"
        chat_text = (chat or "").strip() or "（今天没怎么说话）"
        want_day = (day or "").strip()
        try:
            today_cn = (
                datetime.strptime(want_day, "%Y-%m-%d").strftime("%Y年%m月%d日")
                if want_day else datetime.now().strftime("%Y年%m月%d日")
            )
        except ValueError:
            want_day = ""
            today_cn = datetime.now().strftime("%Y年%m月%d日")

        task = (
            task.replace("{min_chars}", str(min_chars))
            .replace("{max_chars}", str(max_chars))
            .replace("{recent}", recent)
            .replace("{activity}", self.read_activity_brief())
            .replace("{chat}", chat_text)
            .replace("{studio}", self.read_studio_brief(want_day))
            .replace("{today}", today_cn)
        )

        system_prompt = f"{persona_prompt}\n\n{task}" if persona_prompt else task

        provider = self._get_provider()
        try:
            resp = await provider.text_chat(
                system_prompt=system_prompt,
                prompt="写吧。只输出日记正文。",
            )
        except Exception as e:
            raise DiaryError(f"调用模型失败：{e}") from e

        self._log_usage(resp, "diary_local" if local else "diary")
        text = self.clean(getattr(resp, "completion_text", "") or "")
        if not text:
            raise DiaryError("模型返回的日记是空的")

        trimmed = self._trim(text, max_chars)
        if len(trimmed) < min_chars:
            logger.warning(
                f"{'本地' if local else '空间'}日记只有 {len(trimmed)} 字，低于设定的 {min_chars} 字"
            )
        if len(text) > max_chars:
            logger.info(
                f"{'本地' if local else '空间'}日记长度 {len(text)} 字超过上限 {max_chars}，已按句号截断"
            )

        return trimmed, persona_id, persona_prompt

    # ---------- 用量 ----------

    @staticmethod
    def _log_usage(resp, source: str) -> None:
        """给这次调用记一笔（缓存命中/花费），失败不影响正文。"""
        if _usage is None:
            return
        try:
            _usage.record(getattr(resp, "usage", None), source=source)
        except Exception:  # noqa: BLE001
            logger.debug("写入用量失败", exc_info=True)

    # ---------- 说说（随时的碎碎念） ----------

    # 她最容易写错主体：把老大写成「有人」，听着像陌生人。
    # 提示词里已经明令禁止，这里再做一道确定性兜底——模型不听话也不会漏出去。
    SUBJECT_FIXES = ((r"(?<!没有)(?<!没)有个人", "老大"), (r"(?<!没有)(?<!没)有人", "老大"), (r"被人", "被老大"))

    @staticmethod
    def _fix_subject(text: str) -> str:
        for pattern, good in DiaryWriter.SUBJECT_FIXES:
            if re.search(pattern, text):
                logger.info(f"[说说] 主体改写：{pattern} → {good}")
                text = re.sub(pattern, good, text)
        return text

    @staticmethod
    def fix_subject(text: str) -> str:
        """对外入口：`post_moment` 工具自己写的正文也要过一遍。"""
        return DiaryWriter._fix_subject(text)

    async def write_moment(self, *, mood: str, energy: float, snippet: str) -> str:
        """写一条 QQ 空间说说：不是日记，是当场那一下的心情。"""
        persona_id, persona_prompt = await self.resolve_persona()
        if not persona_prompt:
            logger.warning("人格提示词为空，说说会使用通用口吻")

        min_chars = int(self.settings.get("moment_min_chars") or 15)
        max_chars = int(self.settings.get("moment_max_chars") or 120)
        if max_chars < min_chars:
            max_chars = min_chars

        task = str(self.settings.get("moment_prompt") or "").strip() or DEFAULT_MOMENT_PROMPT
        task = (
            task.replace("{min_chars}", str(min_chars))
            .replace("{max_chars}", str(max_chars))
            .replace("{mood}", mood or "平静")
            .replace("{energy}", f"{energy:.2f}")
            .replace("{snippet}", (snippet or "（没什么特别的）")[:120])
            .replace("{today}", datetime.now().strftime("%Y年%m月%d日"))
        )

        system_prompt = f"{persona_prompt}\n\n{task}" if persona_prompt else task

        provider = self._get_provider()
        try:
            resp = await provider.text_chat(
                system_prompt=system_prompt,
                prompt="写吧。只输出说说正文。",
            )
        except Exception as e:
            raise DiaryError(f"调用模型失败：{e}") from e

        self._log_usage(resp, "moment")
        text = self.clean(getattr(resp, "completion_text", "") or "")
        if not text:
            raise DiaryError("模型返回的说说为空")
        return self._fix_subject(self._trim(text, max_chars))
