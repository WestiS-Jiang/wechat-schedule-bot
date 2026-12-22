"""微信客户端抽象层、wxauto 真实适配器与离线 Mock 客户端。"""

from __future__ import annotations

import hashlib
import logging
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 需静默忽略的微信消息类型（自身发送、系统提示、时间分割、撤回等）
_IGNORED_RAW_TYPES: frozenset[str] = frozenset(
    {
        "self",
        "sys",
        "system",
        "time",
        "recall",
        "tickle",
        "base",
    }
)

# 严禁出现在 @ 列表中的全员提醒字样
_FORBIDDEN_AT_VALUES: frozenset[str] = frozenset({"所有人", "@所有人", "all", "@all"})

# 微信非文本消息占位符 -> 规范化 msg_type
_PLACEHOLDER_TYPE_MAP: dict[str, str] = {
    "[语音]": "voice",
    "[语音通话]": "voice",
    "[图片]": "image",
    "[动画表情]": "sticker",
    "[表情]": "sticker",
    "[表情包]": "sticker",
    "[视频]": "video",
    "[视频号]": "video",
    "[文件]": "file",
    "[位置]": "other",
    "[名片]": "other",
    "[链接]": "other",
    "[小程序]": "other",
    "[音乐]": "other",
    "[合并转发的聊天记录]": "other",
    "[聊天记录]": "other",
    "[转账]": "other",
    "[红包]": "other",
    "[通话]": "other",
    "[音视频通话]": "other",
}


@dataclass(slots=True)
class IncomingMessage:
    """统一封装的微信入站消息。"""

    chat_name: str
    sender: str
    content: str
    msg_type: str = "text"
    is_self: bool = False


def sanitize_at_list(at: list[str] | None) -> list[str]:
    """清理 @ 列表：去空、去重，并严格禁止 @所有人。"""
    if not at:
        return []
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in at:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if not name or name.lower() in _FORBIDDEN_AT_VALUES:
            if name:
                logger.warning("已拦截非法 @ 目标（禁止 @所有人）: %r", name)
            continue
        if name not in seen:
            seen.add(name)
            cleaned.append(name)
    return cleaned


def _normalize_filepaths(filepaths: str | Path | list[str | Path]) -> list[str]:
    """将单个或多个文件路径规范化为绝对路径字符串列表。"""
    if isinstance(filepaths, (str, Path)):
        raw_items: list[str | Path] = [filepaths]
    else:
        raw_items = list(filepaths)
    return [str(Path(p).resolve()) for p in raw_items if str(p).strip()]


def classify_wechat_message(content: str, raw_msg: Any = None) -> str:
    """根据消息内容占位符与 wxauto 消息元信息判断消息类型。"""
    text = (content or "").strip()

    # 1. 检查精确非文本占位符（例如 "[语音]"、"[图片]"、"[动画表情]"）
    if text in _PLACEHOLDER_TYPE_MAP:
        return _PLACEHOLDER_TYPE_MAP[text]

    # 2. 检查常见前缀（例如 "[文件] xxx.xlsx"、"[图片] ..."）
    for prefix, mapped_type in (
        ("[语音]", "voice"),
        ("[图片]", "image"),
        ("[动画表情]", "sticker"),
        ("[表情]", "sticker"),
        ("[视频]", "video"),
        ("[文件]", "file"),
    ):
        if text.startswith(prefix):
            return mapped_type

    # 3. 检查 wxauto 消息对象自带的类型属性或类名（兼容不同版本 wxauto）
    if raw_msg is not None:
        mtype_candidates = [
            getattr(raw_msg, "mtype", None),
            getattr(raw_msg, "msg_type", None),
            type(raw_msg).__name__,
        ]
        for candidate in mtype_candidates:
            if not isinstance(candidate, str):
                continue
            low = candidate.lower()
            if "voice" in low or "audio" in low:
                return "voice"
            if "image" in low or "img" in low or "pic" in low:
                return "image"
            if "sticker" in low or "emoji" in low or "emotion" in low:
                return "sticker"
            if "video" in low:
                return "video"
            if "file" in low:
                return "file"
            if low in {"other", "card", "link", "location", "miniprogram"}:
                return "other"

    if not text:
        return "other"
    return "text"


class BaseWeChatClient(ABC):
    """微信自动化客户端统一接口。"""

    @abstractmethod
    def add_listen_chat(self, who: str) -> bool:
        """将指定好友或群聊加入消息监听列表。"""

    @abstractmethod
    def get_listen_messages(self) -> list[IncomingMessage]:
        """轮询并返回当前监听会话的新入站消息列表。"""

    @abstractmethod
    def send_text(
        self,
        who: str,
        text: str,
        at: list[str] | None = None,
    ) -> bool:
        """向指定好友或群聊发送文本消息（可选精准 @ 列表，禁止 @所有人）。"""

    @abstractmethod
    def send_files(
        self,
        who: str,
        filepaths: str | Path | list[str | Path],
    ) -> bool:
        """向指定好友或群聊发送一个或多个本地文件（PNG/Excel 等）。"""

    def get_offline_unreplied_messages(self, who: str) -> list[IncomingMessage]:
        """获取指定会话中机器人离线期间尚未回复的尾部入站消息（默认返回空列表）。"""
        return []


class WxAutoClient(BaseWeChatClient):
    """基于 wxauto 的 Windows 桌面版微信客户端封装。

    - 延迟导入 ``wxauto.WeChat``，未安装时抛出清晰指引。
    - 所有微信 UI 自动化操作均使用 ``try-except`` 包裹并记录到 ``bot.log``，防止单次 UI 异常导致进程崩溃。
    - 严禁发送 ``@所有人``。
    """

    def __init__(self, wx: Any | None = None) -> None:
        self._wx: Any | None = wx

    def _get_wx(self) -> Any:
        if self._wx is not None:
            return self._wx
        try:
            from wxauto import WeChat  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "未安装 wxauto，无法连接 Windows 桌面版微信。\n"
                "请根据您的 PC 微信版本安装对应适配器：\n"
                "  - PC 微信 3.9.x：pip install wxauto>=3.9.11.17\n"
                "  - PC 微信 4.x：请安装适配 4.x 的兼容版适配器（如 wxauto4 / wxautox）并确保接口兼容。\n"
                "若需离线体验完整流程，请运行：python -m schedule_bot.demo_mock"
            ) from exc

        self._wx = WeChat()
        logger.info("已成功连接 Windows 桌面版微信（wxauto）。")
        return self._wx

    def connect(self) -> Any:
        """显式初始化微信连接（可用于启动阶段提前检查环境）。"""
        return self._get_wx()

    def add_listen_chat(self, who: str) -> bool:
        target = (who or "").strip()
        if not target:
            logger.warning("add_listen_chat 收到空的会话名称，已跳过。")
            return False
        try:
            wx = self._get_wx()
            wx.AddListenChat(who=target)
            logger.info("已添加微信监听会话: %s", target)
            return True
        except Exception:
            logger.exception("添加微信监听会话失败 (who=%s)", target)
            return False

    def _parse_single_raw_message(
        self,
        chat_name: str,
        raw_msg: Any,
    ) -> IncomingMessage | None:
        """将 wxauto 返回的单条消息解析为 IncomingMessage，自动过滤自身与系统消息。"""
        raw_type = ""
        sender = chat_name
        content = ""

        if isinstance(raw_msg, dict):
            raw_type = str(raw_msg.get("type") or "").strip().lower()
            sender = str(raw_msg.get("sender") or chat_name).strip()
            content = str(raw_msg.get("content") or "")
        elif isinstance(raw_msg, (tuple, list)) and len(raw_msg) >= 2:
            sender = str(raw_msg[0] or chat_name).strip()
            content = str(raw_msg[1] or "")
            if sender.lower() in _IGNORED_RAW_TYPES:
                raw_type = sender.lower()
        else:
            raw_type = str(getattr(raw_msg, "type", "") or "").strip().lower()
            raw_sender = (
                getattr(raw_msg, "sender_remark", None)
                or getattr(raw_msg, "sender", None)
                or chat_name
            )
            sender = str(raw_sender).strip()
            raw_content = getattr(raw_msg, "content", "")
            content = "" if raw_content is None else str(raw_content)

        # 过滤自身发送及系统/时间/撤回消息
        if raw_type in _IGNORED_RAW_TYPES:
            return None

        msg_type = classify_wechat_message(content, raw_msg=raw_msg)
        return IncomingMessage(
            chat_name=chat_name,
            sender=sender or chat_name,
            content=content,
            msg_type=msg_type,
            is_self=False,
        )

    def get_listen_messages(self) -> list[IncomingMessage]:
        results: list[IncomingMessage] = []
        try:
            wx = self._get_wx()
            raw_batch = wx.GetListenMessage()
        except Exception:
            logger.exception("轮询微信监听消息失败 (GetListenMessage)")
            return results

        if not isinstance(raw_batch, dict):
            return results

        for chat_obj, messages in raw_batch.items():
            chat_name = (
                chat_obj.strip()
                if isinstance(chat_obj, str)
                else str(getattr(chat_obj, "who", chat_obj) or "").strip()
            )
            if not chat_name or not messages:
                continue
            for raw_msg in messages:
                try:
                    parsed = self._parse_single_raw_message(chat_name, raw_msg)
                    if parsed is not None:
                        results.append(parsed)
                except Exception:
                    logger.exception("解析微信消息失败 (chat=%s, raw=%r)", chat_name, raw_msg)
        return results

    def get_offline_unreplied_messages(self, who: str) -> list[IncomingMessage]:
        """扫描指定好友聊天窗口，提取机器人最后一条回复之后收到的全部离线未回复消息。"""
        target = (who or "").strip()
        if not target:
            return []
        try:
            wx = self._get_wx()
            wx.ChatWith(target)
            raw_msgs = wx.GetAllMessage() or []
        except Exception:  # noqa: BLE001
            logger.exception("离线补漏扫描失败 (who=%s)", target)
            return []

        if not raw_msgs:
            return []

        # 从末尾倒序找到最后一条自身(self)消息，只收集其后的对方消息
        last_self_idx = -1
        for idx in range(len(raw_msgs) - 1, -1, -1):
            m = raw_msgs[idx]
            rtype = str(
                (m.get("type") if isinstance(m, dict) else getattr(m, "type", "")) or ""
            ).strip().lower()
            if rtype == "self":
                last_self_idx = idx
                break

        tail = raw_msgs[last_self_idx + 1 :] if last_self_idx >= 0 else raw_msgs[-5:]
        collected: list[IncomingMessage] = []
        for raw_msg in tail:
            parsed = self._parse_single_raw_message(target, raw_msg)
            if parsed is not None:
                collected.append(parsed)
        return collected

    def send_text(
        self,
        who: str,
        text: str,
        at: list[str] | None = None,
    ) -> bool:
        target = (who or "").strip()
        if not target or not text:
            logger.warning("send_text 参数无效 (who=%r, text_len=%d)", who, len(text or ""))
            return False

        at_list = sanitize_at_list(at)
        try:
            wx = self._get_wx()
            if at_list:
                wx.SendMsg(msg=text, who=target, at=at_list)
            else:
                wx.SendMsg(msg=text, who=target)
            logger.info("已发送微信文本消息 -> %s (at=%s)", target, at_list or "无")
            return True
        except Exception:
            logger.exception("发送微信文本消息失败 -> %s", target)
            return False

    def send_files(
        self,
        who: str,
        filepaths: str | Path | list[str | Path],
    ) -> bool:
        target = (who or "").strip()
        paths = _normalize_filepaths(filepaths)
        if not target or not paths:
            logger.warning("send_files 参数无效 (who=%r, paths=%r)", who, paths)
            return False

        missing = [p for p in paths if not Path(p).exists()]
        if missing:
            logger.error("send_files 中存在不存在的文件路径: %s", missing)
            return False

        try:
            wx = self._get_wx()
            payload: str | list[str] = paths[0] if len(paths) == 1 else paths
            wx.SendFiles(filepath=payload, who=target)
            logger.info("已发送微信文件 -> %s: %s", target, paths)
            return True
        except Exception:
            logger.exception("发送微信文件失败 -> %s (paths=%s)", target, paths)
            return False


class MockWeChatClient(BaseWeChatClient):
    """用于自动化测试与离线模拟 Demo 的确定性内存微信客户端。"""

    def __init__(self) -> None:
        self.listened_chats: set[str] = set()
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self._incoming_queue: deque[IncomingMessage] = deque()
        self._offline_history: dict[str, list[IncomingMessage]] = {}

    def push_offline_history(
        self,
        chat_name: str,
        content: str,
        *,
        sender: str | None = None,
        msg_type: str = "text",
    ) -> None:
        """向 Mock 会话注入一条机器人关机期间收到的离线消息（供补漏扫描测试）。"""
        self._offline_history.setdefault(chat_name, []).append(
            IncomingMessage(
                chat_name=chat_name,
                sender=sender or chat_name,
                content=content,
                msg_type=msg_type,
                is_self=False,
            )
        )

    def get_offline_unreplied_messages(self, who: str) -> list[IncomingMessage]:
        return list(self._offline_history.get(who, []))

    def push_incoming(
        self,
        chat_name: str,
        content: str,
        sender: str | None = None,
        msg_type: str = "text",
        *,
        is_self: bool = False,
    ) -> IncomingMessage:
        """向模拟接收队列压入一条入站消息。"""
        msg = IncomingMessage(
            chat_name=chat_name,
            sender=sender if sender is not None else chat_name,
            content=content,
            msg_type=msg_type,
            is_self=is_self,
        )
        self._incoming_queue.append(msg)
        return msg

    def add_listen_chat(self, who: str) -> bool:
        target = (who or "").strip()
        if not target:
            return False
        self.listened_chats.add(target)
        logger.debug("[MockWeChat] AddListenChat: %s", target)
        return True

    def get_listen_messages(self) -> list[IncomingMessage]:
        batch: list[IncomingMessage] = []
        while self._incoming_queue:
            batch.append(self._incoming_queue.popleft())
        return batch

    def send_text(
        self,
        who: str,
        text: str,
        at: list[str] | None = None,
    ) -> bool:
        target = (who or "").strip()
        if not target or not text:
            return False
        at_list = sanitize_at_list(at)
        record = {
            "who": target,
            "text": text,
            "at": at_list if at_list else None,
        }
        self.sent_messages.append(record)
        self._offline_history.pop(target, None)
        logger.debug("[MockWeChat] SendMsg -> %s (at=%s): %s", target, record["at"], text)
        return True

    def send_files(
        self,
        who: str,
        filepaths: str | Path | list[str | Path],
    ) -> bool:
        target = (who or "").strip()
        paths = _normalize_filepaths(filepaths)
        if not target or not paths:
            return False
        record = {
            "who": target,
            "filepaths": paths,
        }
        self.sent_files.append(record)
        logger.debug("[MockWeChat] SendFiles -> %s: %s", target, paths)
        return True
