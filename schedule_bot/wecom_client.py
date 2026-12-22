"""企业微信（WeCom）官方合规通道客户端适配器。

完全走腾讯官方开放 API（零封号风险），且员工只需在个人微信中关注企业微信“微信插件”，
无需额外下载企业微信 App 即可直接收发排班消息与高清排班图！

支持双发送模式：
1. 员工/管理员私聊：走企业微信自建应用官方 API (`message/send` + `media/upload`)，支持文本、高清图片、Excel 文件。
2. 门店群聊推送：
   - 优先使用配置的群机器人 Webhook (`WECOM_GROUP_WEBHOOKS` 映射 `群名 -> webhook_url`)，支持精确 `@userid` 与图片发送；
   - 或使用自建应用群聊接口 (`appchat/send`)。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Callable

from .config import (
    WECOM_AGENT_ID,
    WECOM_CORP_ID,
    WECOM_GROUP_CHATIDS,
    WECOM_GROUP_WEBHOOKS,
    WECOM_SECRET,
)
from .wx_client import BaseWeChatClient, IncomingMessage, _normalize_filepaths, sanitize_at_list

logger = logging.getLogger(__name__)

WECOM_API_BASE = "https://qyapi.weixin.qq.com/cgi-bin"


def _default_http_request(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw)


def _build_multipart_file(field_name: str, filepath: Path) -> tuple[bytes, str]:
    """使用标准库构造 RFC 7578 multipart/form-data 上传体，零额外依赖。"""
    boundary = f"----ScheduleBotWeCom{int(time.time() * 1000)}"
    file_bytes = filepath.read_bytes()
    filename = filepath.name
    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"; filelength={len(file_bytes)}\r\n'.encode(
            "utf-8"
        )
    )
    body.extend(b"Content-Type: application/octet-stream\r\n\r\n")
    body.extend(file_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return bytes(body), f"multipart/form-data; boundary={boundary}"


class WeComClient(BaseWeChatClient):
    """基于企业微信官方 API 的零风控合规客户端（实现 BaseWeChatClient 接口）。"""

    def __init__(
        self,
        *,
        corp_id: str = WECOM_CORP_ID,
        agent_id: str = WECOM_AGENT_ID,
        secret: str = WECOM_SECRET,
        group_webhooks: dict[str, str] | None = None,
        group_chatids: dict[str, str] | None = None,
        http_fn: Callable[..., dict[str, Any]] | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.corp_id = corp_id.strip()
        self.agent_id = agent_id.strip()
        self.secret = secret.strip()
        self.group_webhooks: dict[str, str] = (
            dict(group_webhooks) if group_webhooks is not None else dict(WECOM_GROUP_WEBHOOKS)
        )
        self.group_chatids: dict[str, str] = (
            dict(group_chatids) if group_chatids is not None else dict(WECOM_GROUP_CHATIDS)
        )
        self._http = http_fn or _default_http_request
        self._now = now_fn or time.time

        self._access_token: str = ""
        self._token_expires_at: float = 0.0
        self.listened_chats: set[str] = set()
        self._inbound_queue: deque[IncomingMessage] = deque()

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        """获取并缓存企业微信官方 access_token（提前 200 秒自动刷新）。"""
        now = self._now()
        if not force_refresh and self._access_token and now < self._token_expires_at:
            return self._access_token

        if not self.corp_id or not self.secret:
            raise RuntimeError(
                "未配置企业微信 WECOM_CORP_ID / WECOM_SECRET，请参考 WECOM_GUIDE.md 在 .env 中填写。"
            )

        query = urllib.parse.urlencode({"corpid": self.corp_id, "corpsecret": self.secret})
        resp = self._http(f"{WECOM_API_BASE}/gettoken?{query}", method="GET")
        if resp.get("errcode", 0) != 0 or not resp.get("access_token"):
            raise RuntimeError(f"获取企业微信 access_token 失败: {resp}")

        self._access_token = str(resp["access_token"])
        expires_in = int(resp.get("expires_in", 7200))
        self._token_expires_at = now + max(60, expires_in - 200)
        return self._access_token

    def add_listen_chat(self, who: str) -> bool:
        """企业微信通过官方回调接收消息，此处仅登记白名单监听集合。"""
        target = (who or "").strip()
        if not target:
            return False
        self.listened_chats.add(target)
        return True

    def push_callback_event(
        self,
        *,
        from_user: str,
        msg_type: str,
        content: str = "",
    ) -> None:
        """供企业微信回调 HTTP 服务投递解密后的入站消息事件。"""
        raw_type = (msg_type or "text").strip().lower()
        normalized_type = raw_type if raw_type in {"text", "voice", "image", "video", "file"} else "other"
        self._inbound_queue.append(
            IncomingMessage(
                chat_name=from_user.strip(),
                sender=from_user.strip(),
                content=content,
                msg_type=normalized_type,
                is_self=False,
            )
        )

    def get_listen_messages(self) -> list[IncomingMessage]:
        items: list[IncomingMessage] = []
        while self._inbound_queue:
            items.append(self._inbound_queue.popleft())
        return items

    def _upload_media(self, filepath: Path, media_type: str) -> str:
        token = self.get_access_token()
        query = urllib.parse.urlencode({"access_token": token, "type": media_type})
        body, content_type = _build_multipart_file("media", filepath)
        resp = self._http(
            f"{WECOM_API_BASE}/media/upload?{query}",
            method="POST",
            data=body,
            headers={"Content-Type": content_type},
        )
        if resp.get("errcode", 0) != 0 or not resp.get("media_id"):
            raise RuntimeError(f"企业微信上传素材失败 ({filepath.name}): {resp}")
        return str(resp["media_id"])

    def _send_webhook(self, webhook_url: str, payload: dict[str, Any]) -> bool:
        resp = self._http(
            webhook_url,
            method="POST",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        if resp.get("errcode", 0) != 0:
            logger.error("企业微信群机器人 Webhook 发送失败: %s", resp)
            return False
        return True

    def send_text(
        self,
        who: str,
        text: str,
        at: list[str] | None = None,
    ) -> bool:
        """发送文本消息：若 who 匹配门店群 Webhook/ChatID 则发群，否则发员工/管理员私聊。"""
        target = (who or "").strip()
        if not target:
            return False
        safe_at = sanitize_at_list(at)

        try:
            # 1. 优先匹配企业微信群机器人 Webhook（原生支持精准 mentioned_list 且严禁 @all）
            if target in self.group_webhooks:
                payload: dict[str, Any] = {
                    "msgtype": "text",
                    "text": {
                        "content": text,
                        "mentioned_list": safe_at,
                    },
                }
                return self._send_webhook(self.group_webhooks[target], payload)

            token = self.get_access_token()

            # 2. 匹配企业微信应用群聊 appchat/send
            if target in self.group_chatids:
                prefix = (" ".join(f"@{u}" for u in safe_at) + "\n") if safe_at else ""
                payload = {
                    "chatid": self.group_chatids[target],
                    "msgtype": "text",
                    "text": {"content": prefix + text},
                }
                resp = self._http(
                    f"{WECOM_API_BASE}/appchat/send?access_token={urllib.parse.quote(token)}",
                    method="POST",
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json; charset=utf-8"},
                )
                return resp.get("errcode", 0) == 0

            # 3. 发送给个人（员工或管理员 userid）
            payload = {
                "touser": target,
                "msgtype": "text",
                "agentid": int(self.agent_id) if self.agent_id.isdigit() else self.agent_id,
                "text": {"content": text},
            }
            resp = self._http(
                f"{WECOM_API_BASE}/message/send?access_token={urllib.parse.quote(token)}",
                method="POST",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            if resp.get("errcode", 0) != 0:
                logger.error("企业微信私聊发送失败 (touser=%s): %s", target, resp)
                return False
            return True
        except Exception:  # noqa: BLE001
            logger.exception("企业微信 send_text 异常 (who=%s)", target)
            return False

    def send_files(
        self,
        who: str,
        filepaths: str | Path | list[str | Path],
    ) -> bool:
        """发送 PNG 图片或 Excel 文件（自动区分群 Webhook 与官方应用素材上传接口）。"""
        target = (who or "").strip()
        paths = [Path(p) for p in _normalize_filepaths(filepaths)]
        if not target or not paths:
            return False

        all_ok = True
        for fp in paths:
            if not fp.exists():
                logger.warning("待发送文件不存在: %s", fp)
                all_ok = False
                continue

            is_png = fp.suffix.lower() in {".png", ".jpg", ".jpeg"}
            try:
                if target in self.group_webhooks:
                    if is_png:
                        raw = fp.read_bytes()
                        payload = {
                            "msgtype": "image",
                            "image": {
                                "base64": base64.b64encode(raw).decode("ascii"),
                                "md5": hashlib.md5(raw).hexdigest(),
                            },
                        }
                        ok = self._send_webhook(self.group_webhooks[target], payload)
                        all_ok = all_ok and ok
                    else:
                        # 群机器人上传文件接口
                        webhook_url = self.group_webhooks[target]
                        parsed = urllib.parse.urlparse(webhook_url)
                        key = urllib.parse.parse_qs(parsed.query).get("key", [""])[0]
                        if not key:
                            all_ok = False
                            continue
                        body, content_type = _build_multipart_file("media", fp)
                        up_resp = self._http(
                            f"{WECOM_API_BASE}/webhook/upload_media?key={urllib.parse.quote(key)}&type=file",
                            method="POST",
                            data=body,
                            headers={"Content-Type": content_type},
                        )
                        media_id = up_resp.get("media_id")
                        if not media_id:
                            all_ok = False
                            continue
                        ok = self._send_webhook(
                            webhook_url,
                            {"msgtype": "file", "file": {"media_id": media_id}},
                        )
                        all_ok = all_ok and ok
                    continue

                # 自建应用官方素材上传 + 发送
                media_type = "image" if is_png else "file"
                media_id = self._upload_media(fp, media_type)
                token = self.get_access_token()

                if target in self.group_chatids:
                    endpoint = "appchat/send"
                    payload = {
                        "chatid": self.group_chatids[target],
                        "msgtype": media_type,
                        media_type: {"media_id": media_id},
                    }
                else:
                    endpoint = "message/send"
                    payload = {
                        "touser": target,
                        "msgtype": media_type,
                        "agentid": int(self.agent_id) if self.agent_id.isdigit() else self.agent_id,
                        media_type: {"media_id": media_id},
                    }

                resp = self._http(
                    f"{WECOM_API_BASE}/{endpoint}?access_token={urllib.parse.quote(token)}",
                    method="POST",
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json; charset=utf-8"},
                )
                if resp.get("errcode", 0) != 0:
                    logger.error("企业微信文件发送失败 (%s -> %s): %s", fp.name, target, resp)
                    all_ok = False
            except Exception:  # noqa: BLE001
                logger.exception("企业微信 send_files 异常 (who=%s, file=%s)", target, fp.name)
                all_ok = False
        return all_ok
