"""给大肥鱼更多「自己的账号」权限：发空间、在线状态、戳一戳、群头衔。

NapCat 扩展接口：
- send_qzone_msg        {content, images[], ugc_right, target_uins[]}
- set_online_status     {status}
- send_poke             {user_id, group_id?}
- set_group_special_title {group_id, user_id, special_title}
"""

from __future__ import annotations

import io
import json
import os
import random
import re
import sys
import time

from astrbot.api import llm_tool, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

_CFG = r"D:\AstrBot\bot\data\config\astrbot_plugin_qq_avatar_config.json"
_AVATARS = r"D:\AstrBot\avatars"


def _owner() -> str:
    try:
        with io.open(_CFG, encoding="utf-8-sig") as fh:
            return str(json.load(fh).get("owner") or "3448098168")
    except Exception:  # noqa: BLE001
        return "3448098168"


async def _do_rename(bot, name: str) -> str:
    """改机器人自己的 QQ 昵称（2026-11-08 补回：事故里这个函数丢了，只剩调用点）。"""
    nickname = (name or "").strip()[:12]
    if not nickname:
        return "要改成什么？1~12 个字。"
    try:
        await bot.call_action("set_qq_profile", nickname=nickname)
        return f"改好了，我现在叫「{nickname}」。"
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"qq_more: 改名失败: {exc}")
        return f"改名没成功，{_friendly_error(exc)}"


def _friendly_error(exc: Exception) -> str:
    """协议层原始错误 → 一句人话。

    2026-11-10 17:27：send_like 被 QQ 限流（retcode=1200 今日点赞已达上限），
    代码把整段 <ActionFailed ... retcode=1200 ... echo=...> 原样发进他私聊。
    """
    raw = str(exc)
    if "已达上限" in raw or "今日同一好友" in raw or "retcode=1200" in raw:
        return "今天赞数用完了，明天再给你点"
    if "1100" in raw or "Not Found" in raw:
        return "这个我这边操作不了"
    return "这边没成功，等会儿再试"


def _strip_protocol_noise(text: str) -> str:
    """兜底：把漏网的 ActionFailed / retcode 报文从要发出去的话里剔掉。"""
    if not text:
        return text
    if "<ActionFailed" in text or "retcode=" in text:
        head = text.split("<ActionFailed")[0].split("retcode=")[0].rstrip("：:，, ")
        return (head + "，这边没成功，等会儿再试") if head.strip() else "这边没成功，等会儿再试"
    return text


@register("qq_more", "dafeiyu", "空间 / 状态 / 戳一戳 / 群头衔", "1.0.0")
class QQMore(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        # 2026-11-14：点赞改成「只做动作、不替他回话」（见 §12 d97）。
        # 旧版 auto_like 命中后直接 yield「点啦，十个，够不够」/「点不了诶…」，
        # 消息被吃掉，LLM 根本没机会用她自己的口气说话。
        self._like_notes: dict[str, tuple[float, str]] = {}
        self._like_block_until: float = 0.0

    @filter.on_decorating_result()
    async def _clean_outgoing(self, event: AstrMessageEvent):
        """所有要发出去的话都过一遍：协议报文不许漏到他眼前（2026-11-10）。"""
        try:
            result = event.get_result()
            if not result or not getattr(result, "chain", None):
                return
            for comp in result.chain:
                text = getattr(comp, "text", None)
                if isinstance(text, str) and text:
                    comp.text = _strip_protocol_noise(text)
        except Exception:  # noqa: BLE001
            logger.debug("qq_more: 清洗出站消息失败", exc_info=True)


    async def _remember_post(self, event: AstrMessageEvent, text: str) -> None:
        """说说发出去之后记一笔，不然过一会儿她就不认账了。"""
        note = f"我在 QQ 空间发了条动态（说说）：{text[:60]}"
        try:
            with io.open(
                r"D:\AstrBot\bot\data\plugin_data\dafeiyu_soul\notes.jsonl",
                "a",
                encoding="utf-8",
            ) as fh:
                fh.write(
                    json.dumps(
                        {"ts": time.time(), "kind": "note", "text": note, "level": "普通"},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        except Exception:  # noqa: BLE001
            logger.debug("qq_more: 写说说笔记失败", exc_info=True)
        try:
            cm = self.context.conversation_manager
            umo = event.unified_msg_origin
            cid = await cm.get_curr_conversation_id(umo)
            if not cid:
                return
            conv = await cm.get_conversation(umo, cid)
            if not conv:
                return
            history = json.loads(conv.history or "[]")
            if not isinstance(history, list):
                return
            history.append(
                {"role": "assistant", "content": f"（我刚在空间发了条说说：{text[:60]}）"}
            )
            await cm.update_conversation(umo, cid, history=history)
        except Exception:  # noqa: BLE001
            logger.debug("qq_more: 记录说说历史失败", exc_info=True)

    @llm_tool(name="post_qzone")
    async def post_qzone(self, event: AstrMessageEvent, content: str) -> str:
        """发一条 QQ 空间说说。

        Args:
            content(string): 说说正文，60 字以内
        """
        if str(event.get_sender_id()) != _owner():
            return "只有主人能让我发说说。"
        text = (content or "").strip()[:120]
        if not text:
            return "内容是空的。"
        try:
            await event.bot.call_action("send_qzone_msg", content=text, images=[], ugc_right=1, target_uins=[])
            logger.info(f"qq_more: 发说说 {text[:30]}")
            return "发了，你去空间看看。"
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"qq_more: 说说失败: {exc}")
            return f"说说没发出去，{_friendly_error(exc)}"

    @llm_tool(name="set_my_status")
    async def set_my_status(self, event: AstrMessageEvent, status: str) -> str:
        """设置自己的在线状态。

        Args:
            status(string): 在线 / 离开 / 忙碌 / 隐身（也接受 1-4 的数字）
        """
        if str(event.get_sender_id()) != _owner():
            return "只有主人能改我的状态。"
        mapping = {"在线": 1, "离开": 2, "忙碌": 3, "隐身": 4,
                   "1": 1, "2": 2, "3": 3, "4": 4}
        code = mapping.get(str(status).strip())
        if code is None:
            return "状态只支持：在线 / 离开 / 忙碌 / 隐身。"
        try:
            await event.bot.call_action("set_online_status", status=code)
            return f"切换到「{status}」了。"
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"qq_more: 状态失败: {exc}")
            return f"状态没改成，{_friendly_error(exc)}"

    @llm_tool(name="poke_user")
    async def poke_user(self, event: AstrMessageEvent, user_id: str = "") -> str:
        """戳一戳对方（不填 user_id 就戳当前说话的人）。

        Args:
            user_id(string): QQ 号，留空戳当前聊天对象
        """
        uid = (user_id or "").strip() or str(event.get_sender_id())
        try:
            kwargs = {"user_id": int(uid)}
            gid = event.get_group_id()
            if gid:
                kwargs["group_id"] = int(gid)
            await event.bot.call_action("send_poke", **kwargs)
            return "戳了一下。"
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"qq_more: 戳失败: {exc}")
            return f"戳不动，{_friendly_error(exc)}"

    @llm_tool(name="set_group_title")
    async def set_group_title(self, event: AstrMessageEvent, group_id: str, user_id: str, title: str) -> str:
        """给群里某人设专属头衔（需要机器人是管理员）。

        Args:
            group_id(string): 群号
            user_id(string): 目标 QQ
            title(string): 头衔，6 字以内
        """
        if str(event.get_sender_id()) != _owner():
            return "只有主人能改头衔。"
        try:
            await event.bot.call_action(
                "set_group_special_title",
                group_id=int(group_id),
                user_id=int(user_id),
                special_title=(title or "").strip()[:12],
            )
            return "头衔设好了。"
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"qq_more: 头衔失败: {exc}")
            return f"头衔没设上，{_friendly_error(exc)}"


    @llm_tool(name="change_my_name")
    async def change_my_name(self, event: AstrMessageEvent, name: str) -> str:
        """改你自己的 QQ 昵称（主人给你起名、让你改名时用）。

        Args:
            name(string): 新昵称，1~12 个字
        """
        if str(event.get_sender_id()) != _owner():
            return "只有主人能让我改名。"
        return await _do_rename(event.bot, name)

    @filter.command("改名")
    async def cmd_rename(self, event: AstrMessageEvent, name: str = ""):
        """改机器人自己的 QQ 昵称：/改名 风铃"""
        if str(event.get_sender_id()) != _owner():
            yield event.plain_result("只有主人能让我改名。")
            return
        if not name:
            yield event.plain_result("要改成什么？发「/改名 风铃」")
            return
        yield event.plain_result(await _do_rename(event.bot, name))


    @llm_tool(name="like_user")
    async def like_user(self, event: AstrMessageEvent, user_id: str = "", times: str = "10") -> str:
        """给好友点赞（一次最多 10 个）。

        Args:
            user_id(string): 对方 QQ 号；留空就赞当前说话的人
            times(string): 次数 1~10，默认 10
        """
        uid = (user_id or "").strip() or str(event.get_sender_id())
        try:
            n = max(1, min(10, int(float(times or 10))))
        except Exception:  # noqa: BLE001
            n = 10
        try:
            await event.bot.call_action("send_like", user_id=int(uid), times=n)
            logger.info(f"qq_more: 给 {uid} 点赞 x{n}")
            return f"给 {uid} 点了 {n} 个赞。"
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"qq_more: like_user 失败（{_friendly_error(exc)}）: {exc}")
            return _friendly_error(exc)

    @filter.command("点赞")
    async def cmd_like(self, event: AstrMessageEvent, times: str = "10"):
        """发「/点赞」给自己点满，或「/点赞 7」指定次数。"""
        try:
            n = max(1, min(10, int(float(times or 10))))
        except Exception:  # noqa: BLE001
            n = 10
        try:
            await event.bot.call_action("send_like", user_id=int(event.get_sender_id()), times=n)
            yield event.plain_result(f"点了 {n} 个赞。")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"qq_more: 点赞失败（{_friendly_error(exc)}）: {exc}")
            yield event.plain_result(f"没点上，{_friendly_error(exc)}")

    _LIKE_ASK = re.compile(r"[吗？?]|喜欢|觉得|是不是|好不好")

    @filter.regex(r"点(个)?赞|赞我|赞一下|给我赞", priority=sys.maxsize)
    async def auto_like(self, event: AstrMessageEvent):
        """说到点赞就把赞点上，但**不替他回话**。

        2026-11-14 改：旧版命中后直接 yield「点啦，十个，够不够」/
        「点不了诶…」，消息被吃掉、LLM 没机会开口——他那句「喜欢我给你点赞吗」
        收到的是一张限额通知，答非所问。
        现在只做动作，把结果写成一句系统提示，由 on_llm_request 注入，
        让她用自己的口气说；失败也不再抢话。
        """
        text = (event.message_str or "").strip()
        if not text or len(text) > 30:
            return
        # 「喜欢我给你点赞吗」这类是在问感受，不是下指令：不点，也不插手
        if self._LIKE_ASK.search(text):
            return
        now = time.time()
        if now < self._like_block_until:
            # 已经点满的 10 分钟里：只有他真的在要（「再给我点个」）才提醒她，
            # 单纯提起「赞」这个字（「今天赞数用完了」）不插手。
            if re.search(r"给我|帮我|再|快|点个", text):
                self._note_like(
                    event,
                    "你想给他点赞，但今天已经点满了，QQ 不给点。照实说，别再说「点啦」。",
                )
            return
        try:
            await event.bot.call_action(
                "send_like", user_id=int(event.get_sender_id()), times=10
            )
            logger.info(f"qq_more: 关键词触发点赞 -> {event.get_sender_id()}")
            self._note_like(
                event, "你刚给他点了 10 个赞，点满了。用你自己的口气回，别用客服腔。"
            )
        except Exception as exc:  # noqa: BLE001
            friendly = _friendly_error(exc)
            logger.warning(f"qq_more: 关键词点赞失败（{friendly}）: {exc}")
            if "赞数用完" in friendly:
                self._like_block_until = now + 600  # 10 分钟内别再打接口
            self._note_like(event, f"你想给他点赞，但没点成（{friendly}）。照实说，别编。")

    def _note_like(self, event: AstrMessageEvent, note: str) -> None:
        """把点赞结果挂到会话上，等 on_llm_request 取走。"""
        self._like_notes[event.unified_msg_origin] = (time.time(), note)

    @filter.on_llm_request(priority=-2)
    async def inject_like_note(self, event: AstrMessageEvent, req):
        """把刚点完赞这件事告诉她——只提示，不代写。"""
        note = self._like_notes.pop(event.unified_msg_origin, None)
        if not note:
            return
        ts, text = note
        if time.time() - ts > 60:
            return
        req.system_prompt = (req.system_prompt or "") + f"\n\n（系统提示：{text}）"

    @filter.command("发说说")
    async def cmd_qzone(self, event: AstrMessageEvent, content: str = ""):
        """发「/发说说 内容」到 QQ 空间。"""
        if str(event.get_sender_id()) != _owner():
            yield event.plain_result("只有主人能让我发说说。")
            return
        text = content.strip()
        if not text:
            yield event.plain_result("要发什么？")
            return
        try:
            await event.bot.call_action("send_qzone_msg", content=text[:120], images=[], ugc_right=1, target_uins=[])
            yield event.plain_result("发了，去空间看看。")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"qq_more: 发说说失败: {exc}")
            yield event.plain_result(f"没发出去，{_friendly_error(exc)}")
