"""微信自动排班机器人主程序入口（确定性工作流、事件循环、定时催报、心跳监控）。"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import logging
import os
import sys
import tempfile
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable

import schedule

from . import cloud_store, exporter, scheduler, storage
from .config import (
    ADMIN_WX_NAME,
    AVAILABILITY_FILE,
    DATA_DIR,
    DAY_ZH_MAP,
    DAYS_OF_WEEK,
    DEBOUNCE_MAX_SECONDS,
    DEBOUNCE_MAX_WAIT_SECONDS,
    DEBOUNCE_MIN_SECONDS,
    EXPORTS_DIR,
    FOLLOWUP_REMINDER_TIME,
    FOLLOWUP_REMINDER_WEEKDAY,
    HEARTBEAT_MESSAGE,
    HEARTBEAT_TIME,
    LOG_FILE,
    NON_TEXT_FALLBACK_REPLY,
    ONBOARDING_GUIDE_MESSAGE,
    ONDEMAND_COUNTDOWN_SECONDS,
    POLL_INTERVAL_SECONDS,
    PRIVATE_FOLLOWUP_TEMPLATE,
    REMINDER_MESSAGE_TEMPLATE,
    REMINDER_TIME,
    REMINDER_WEEKDAY,
    ROSTER_FILE,
    SCHEDULES_DIR,
    SEND_INTERVAL_MAX_SECONDS,
    SEND_INTERVAL_MIN_SECONDS,
    SETTINGS_FILE,
    STARTUP_MODE,
    STORAGE_BACKEND,
    TRANSPORT_MODE,
    ensure_directories,
    get_current_week_id,
    next_week_id,
)
from .llm_service import DeepSeekService, LLMServiceError, format_availability_reply
from .safety_guard import GuardedWeChatClient, MessageDebouncer, RateGovernor
from .wecom_client import WeComClient
from .wx_client import BaseWeChatClient, IncomingMessage, WxAutoClient

logger = logging.getLogger(__name__)

_VALID_SCHEDULE_WEEKDAYS: tuple[str, ...] = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


def configure_logging(
    log_file: Path = LOG_FILE,
    level: int = logging.INFO,
) -> logging.Logger:
    """配置 UTF-8 轮转文件日志（bot.log）与控制台输出。"""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    resolved_log = str(log_file.resolve())
    has_file_handler = any(
        isinstance(h, RotatingFileHandler)
        and getattr(h, "baseFilename", None) == resolved_log
        for h in root_logger.handlers
    )
    if not has_file_handler:
        file_handler = RotatingFileHandler(
            filename=resolved_log,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

    has_console_handler = any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
        for h in root_logger.handlers
    )
    if not has_console_handler:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setLevel(level)
        stream_handler.setFormatter(formatter)
        root_logger.addHandler(stream_handler)

    return logger


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """原子覆写本地 JSON 文件（如发布状态回写）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _resolve_employee_valid_slots(roster: dict[str, Any], emp: dict[str, Any]) -> list[str]:
    """合并该员工所属各门店的有效班次列表，保持原有班次顺序。"""
    merged: list[str] = []
    for store_name in emp.get("stores", []):
        for slot in storage.get_store_slots(roster, store_name):
            if slot not in merged:
                merged.append(slot)
    return merged or storage.get_store_slots(roster)


class ScheduleBot:
    """微信自动排班机器人确定性工作流控制器。"""

    def __init__(
        self,
        wx_client: BaseWeChatClient,
        llm_service: Any,
        *,
        roster_path: Path = ROSTER_FILE,
        availability_path: Path = AVAILABILITY_FILE,
        schedules_dir: Path = SCHEDULES_DIR,
        exports_dir: Path = EXPORTS_DIR,
        settings_path: Path = SETTINGS_FILE,
        admin_wx_name: str = ADMIN_WX_NAME,
        week_id: str | None = None,
        reminder_weekday: str = REMINDER_WEEKDAY,
        reminder_time: str = REMINDER_TIME,
        followup_weekday: str = FOLLOWUP_REMINDER_WEEKDAY,
        followup_time: str = FOLLOWUP_REMINDER_TIME,
        heartbeat_time: str = HEARTBEAT_TIME,
        poll_interval: float = POLL_INTERVAL_SECONDS,
        debouncer: MessageDebouncer | None = None,
    ) -> None:
        self.wx_client = wx_client
        self.llm_service = llm_service
        self.roster_path = Path(roster_path)
        self.availability_path = Path(availability_path)
        self.schedules_dir = Path(schedules_dir)
        self.exports_dir = Path(exports_dir)
        self.settings_path = Path(settings_path)
        self.admin_wx_name = admin_wx_name.strip()
        self.week_id = week_id

        saved_cfg = storage.load_bot_settings(self.settings_path)
        self.reminder_weekday = str(saved_cfg.get("reminder_weekday") or reminder_weekday).strip().lower()
        self.reminder_time = str(saved_cfg.get("reminder_time") or reminder_time).strip()
        self.followup_weekday = str(saved_cfg.get("followup_weekday") or followup_weekday).strip().lower()
        self.followup_time = str(saved_cfg.get("followup_time") or followup_time).strip()
        self.heartbeat_time = str(saved_cfg.get("heartbeat_time") or heartbeat_time).strip()
        self.poll_interval = max(0.1, float(poll_interval))
        self.debouncer = debouncer
        self.job_scheduler = schedule.Scheduler()

    def _resolve_week_id(self) -> str:
        if self.week_id:
            return self.week_id
        if self.availability_path.exists():
            try:
                data = storage.load_availability(week_id=None, path=self.availability_path)
                stored_week = str(data.get("week") or "").strip()
                if stored_week:
                    return stored_week
            except Exception:  # noqa: BLE001
                pass
        return get_current_week_id()

    def switch_to_new_week(self, target_week: str | None = None) -> tuple[str | None, str]:
        """归档当前周数据并切换到新排班周（本周数据干净归零，上周数据只读归档）。"""
        current_week = self._resolve_week_id()
        new_week = (target_week or "").strip() or next_week_id(current_week)
        old_week, _ = storage.archive_and_switch_week(new_week, path=self.availability_path)
        self.week_id = new_week
        logger.info("已切换排班目标周: %s -> %s", old_week or current_week, new_week)
        return old_week or current_week, new_week

    # ==================== 监听同步、催报与心跳 ====================

    def sync_listen_chats(self) -> list[str]:
        """读取 roster.json，将管理员与所有 active=true 员工加入微信监听列表。"""
        roster = storage.load_roster(self.roster_path)
        registered: list[str] = []

        if self.admin_wx_name:
            if self.wx_client.add_listen_chat(self.admin_wx_name):
                registered.append(self.admin_wx_name)

        for emp in storage.get_active_employees(roster):
            wx_name = str(emp.get("wx_name") or "").strip()
            if not wx_name or wx_name in registered:
                continue
            if self.wx_client.add_listen_chat(wx_name):
                registered.append(wx_name)

        logger.info("监听白名单同步完成，共注册 %d 个会话: %s", len(registered), registered)
        return registered

    def send_store_reminders(self) -> dict[str, list[str]]:
        """向各门店群发送定时排班催报，仅精准 @ 该门店活跃员工（严禁 @所有人）。"""
        roster = storage.load_roster(self.roster_path)
        sent_summary: dict[str, list[str]] = {}

        for store_name, store_cfg in roster.get("stores", {}).items():
            active_emps = storage.get_active_employees(roster, store_name=store_name)
            if not active_emps:
                logger.info("门店「%s」暂无活跃排班员工，跳过本次群催报。", store_name)
                continue

            group_name = str(store_cfg.get("group_name") or "").strip()
            if not group_name:
                logger.warning("门店「%s」未配置 group_name，跳过本次群催报。", store_name)
                continue

            at_list = [
                str(emp["wx_name"]).strip()
                for emp in active_emps
                if str(emp.get("wx_name") or "").strip()
            ]
            if not at_list:
                logger.info("门店「%s」活跃员工均缺少 wx_name，跳过本次群催报。", store_name)
                continue

            week_id = self._resolve_week_id()
            message = REMINDER_MESSAGE_TEMPLATE.format(store_name=store_name, week_id=week_id)
            if self.wx_client.send_text(group_name, message, at=at_list):
                sent_summary[store_name] = at_list
                logger.info("已向「%s」(%s) 发送催报，精准 @: %s", store_name, group_name, at_list)

        if sent_summary:
            week_id = self._resolve_week_id()
            avail_data = storage.load_availability(week_id=week_id, path=self.availability_path)
            storage.mark_group_reminded(avail_data, path=self.availability_path)

        return sent_summary

    def catch_up_offline_messages(self) -> dict[str, Any]:
        """启动离线补漏扫描：扫描各活跃员工私聊，自动补收机器人在关机/掉线期间收到的未回复报班消息。

        安全护栏：
        - 绝不自动重放管理员窗口的历史指令（防止误重发群消息）；
        - 对每个员工计算消息指纹 SHA-256 并持久化至 processed_offline_hashes，重启 100% 幂等不重复处理。
        """
        week_id = self._resolve_week_id()
        roster = storage.load_roster(self.roster_path)
        avail_data = storage.load_availability(week_id=week_id, path=self.availability_path)

        recovered_names: list[str] = []
        skipped_duplicate: list[str] = []
        ignored_unrelated: list[str] = []

        for emp in storage.get_active_employees(roster):
            wx_name = str(emp.get("wx_name") or "").strip()
            display_name = str(emp.get("display_name") or wx_name)
            if not wx_name or wx_name == self.admin_wx_name:
                continue

            pending = self.wx_client.get_offline_unreplied_messages(wx_name)
            if not pending:
                continue

            fingerprint_src = json.dumps(
                {"week": week_id, "who": wx_name, "msgs": [[m.msg_type, m.content] for m in pending]},
                ensure_ascii=False,
            )
            digest = hashlib.sha256(fingerprint_src.encode("utf-8")).hexdigest()[:24]
            if storage.get_processed_offline_hash(avail_data, wx_name) == digest:
                skipped_duplicate.append(display_name)
                continue

            text_parts = [(m.content or "").strip() for m in pending if m.msg_type == "text" and (m.content or "").strip()]
            if text_parts:
                merged_text = "\n".join(text_parts)
                status = self._parse_and_save_availability(
                    roster=roster,
                    emp=emp,
                    text=merged_text,
                    reply_to=wx_name,
                    silent_if_unrelated=True,
                )
                if status == "updated":
                    # 重新加载最新 avail_data 再写指纹，避免覆盖刚保存的可用时段
                    avail_data = storage.load_availability(week_id=week_id, path=self.availability_path)
                    storage.set_processed_offline_hash(avail_data, wx_name, digest, path=self.availability_path)
                    recovered_names.append(display_name)
                elif status == "unrelated":
                    # 与排班无关的内容：静默记录指纹，不打扰员工、不误报给管理员
                    avail_data = storage.load_availability(week_id=week_id, path=self.availability_path)
                    storage.set_processed_offline_hash(avail_data, wx_name, digest, path=self.availability_path)
                    ignored_unrelated.append(display_name)
            else:
                # 离线期间仅收到非文本：仅当该员工尚未报班且发的是语音（最可能是在语音报班）时才补发文字引导；
                # 表情包/闲聊图片等静默跳过，避免重启后突兀回复。
                has_voice = any(m.msg_type == "voice" for m in pending)
                already_reported = storage.has_any_availability(
                    storage.get_employee_availability(avail_data, wx_name)
                )
                if has_voice and not already_reported:
                    self.wx_client.send_text(wx_name, NON_TEXT_FALLBACK_REPLY)
                    storage.set_processed_offline_hash(avail_data, wx_name, digest, path=self.availability_path)
                    recovered_names.append(f"{display_name}(语音引导)")
                else:
                    storage.set_processed_offline_hash(avail_data, wx_name, digest, path=self.availability_path)
                    ignored_unrelated.append(display_name)

        if recovered_names and self.admin_wx_name:
            self.wx_client.send_text(
                self.admin_wx_name,
                f"📥 离线补漏完成（{week_id}）：已自动补收 {len(recovered_names)} 位员工在关机期间发送的报班消息（{'、'.join(recovered_names)}）。",
            )

        logger.info(
            "离线补漏扫描结束 (week=%s): recovered=%s, ignored_unrelated=%s, skipped_dup=%s",
            week_id,
            recovered_names,
            ignored_unrelated,
            skipped_duplicate,
        )
        return {
            "week": week_id,
            "recovered": recovered_names,
            "ignored_unrelated": ignored_unrelated,
            "skipped_duplicate": skipped_duplicate,
        }

    def run_ondemand_startup_routine(
        self,
        *,
        countdown_seconds: int = ONDEMAND_COUNTDOWN_SECONDS,
        stop_event: threading.Event | None = None,
        skip_event: threading.Event | None = None,
        on_tick: Callable[[int], None] | None = None,
    ) -> dict[str, Any]:
        """按需排班启动流程：
        1. 若首次使用（花名册无门店或无活跃员工），不盲目发群催报，直接发送上岗配置教程；
        2. 若已有配置，执行倒计时（默认 60s，可随时取消或跳过）→ 先执行离线补漏扫描 →
           若本周尚未群催报则自动群催报，若本周已催报过则防重跳过并直接恢复实时监听。
        """
        roster = storage.load_roster(self.roster_path)
        has_stores = bool(roster.get("stores"))
        has_active_emps = bool(storage.get_active_employees(roster))

        if not has_stores or not has_active_emps:
            self.send_onboarding_guide(force=False)
            logger.info("按需模式检测到花名册尚未配置完成，已进入聊天配置引导状态。")
            return {"status": "needs_onboarding", "reminded": False, "recovered": []}

        remaining = max(0, int(countdown_seconds))
        while remaining > 0:
            if stop_event and stop_event.is_set():
                return {"status": "cancelled", "reminded": False, "recovered": []}
            if skip_event and skip_event.is_set():
                break
            if on_tick is not None:
                on_tick(remaining)
            time.sleep(1.0)
            remaining -= 1
        if on_tick is not None:
            on_tick(0)

        if stop_event and stop_event.is_set():
            return {"status": "cancelled", "reminded": False, "recovered": []}

        # 1. 先执行离线补漏扫描，补收机器人关机期间员工回复的报班消息
        catchup = self.catch_up_offline_messages()

        # 2. 检查本周是否已发过群催报（防重启重复骚扰群）
        week_id = self._resolve_week_id()
        avail_data = storage.load_availability(week_id=week_id, path=self.availability_path)
        if storage.is_group_reminded(avail_data):
            if self.admin_wx_name:
                self.wx_client.send_text(
                    self.admin_wx_name,
                    f"🔄 按需模式已就绪（{week_id}）：检测到本周已发送过群催报，已自动跳过重复群发，"
                    "已完成离线消息补漏并恢复实时监听收班。",
                )
            return {
                "status": "resumed_listening",
                "reminded": False,
                "recovered": catchup["recovered"],
            }

        sent = self.send_store_reminders()
        if self.admin_wx_name:
            stores_str = "、".join(sent.keys()) or "无"
            self.wx_client.send_text(
                self.admin_wx_name,
                f"⚡ 按需排班任务已自动启动（{week_id}）：已向【{stores_str}】发送群内精准 @ 催报，"
                "正在实时监听收班（排班确认发送后即可随时关闭本工具）。",
            )
        return {
            "status": "reminded_and_listening",
            "reminded": bool(sent),
            "stores": list(sent.keys()),
            "recovered": catchup["recovered"],
        }

    def send_private_followup_reminders(self, *, force: bool = False) -> dict[str, Any]:
        """筛选本周尚未响应报班的活跃员工，逐一发送专属私聊催报并向管理员汇报。

        默认跳过本周已私聊催过的人（防止重复轰炸）；仅当 force=True 时强制再催一次。
        """
        week_id = self._resolve_week_id()
        roster = storage.load_roster(self.roster_path)
        avail_data = storage.load_availability(week_id=week_id, path=self.availability_path)
        unreported = storage.get_unreported_employees(roster, avail_data)
        already_map: dict[str, str] = avail_data.get("private_reminded") or {}

        reminded_wx: list[str] = []
        reminded_display: list[str] = []
        skipped_display: list[str] = []

        for emp in unreported:
            wx_name = str(emp["wx_name"]).strip()
            display_name = str(emp.get("display_name") or wx_name)
            if not force and wx_name in already_map:
                skipped_display.append(display_name)
                continue

            valid_slots = _resolve_employee_valid_slots(roster, emp)
            prev_week, prev_slots = storage.load_previous_week_availability(
                week_id,
                wx_name,
                valid_slots=valid_slots,
                path=self.availability_path,
            )
            if prev_week and storage.has_any_availability(prev_slots):
                compact_days = "；".join(
                    f"{DAY_ZH_MAP[d]}({','.join(prev_slots[d])})"
                    for d in DAYS_OF_WEEK
                    if prev_slots.get(d)
                )
                prev_hint = (
                    f"\n参考你上周（{prev_week}）的报班：{compact_days}。"
                    "若与上周一致，直接回复“跟上周一样”即可！"
                )
            else:
                prev_hint = ""

            text = PRIVATE_FOLLOWUP_TEMPLATE.format(
                week_id=week_id,
                display_name=display_name,
                prev_hint=prev_hint,
            )
            if self.wx_client.send_text(wx_name, text):
                reminded_wx.append(wx_name)
                reminded_display.append(display_name)

        if reminded_wx:
            storage.mark_private_reminded(avail_data, reminded_wx, path=self.availability_path)

        # 向管理员发送私聊催报结果汇总
        if self.admin_wx_name:
            if not unreported:
                admin_msg = f"✅ 第 {week_id} 周所有活跃员工均已报班，无需私聊催报。"
            else:
                lines = [f"📩 第 {week_id} 周未响应员工私聊催报汇总："]
                if reminded_display:
                    lines.append(f"- 本次已私聊催报（{len(reminded_display)}人）：{'、'.join(reminded_display)}")
                else:
                    lines.append("- 本次未新发私聊催报")
                if skipped_display:
                    lines.append(
                        f"- 本周已私聊提醒过（已跳过防重复轰炸）：{'、'.join(skipped_display)}"
                    )
                admin_msg = "\n".join(lines)
            self.wx_client.send_text(self.admin_wx_name, admin_msg)

        logger.info(
            "第 %s 周未响应私聊追催完成: reminded=%s, skipped=%s",
            week_id,
            reminded_wx,
            skipped_display,
        )
        return {
            "week": week_id,
            "reminded": reminded_wx,
            "skipped_already_reminded": skipped_display,
            "all_reported": len(unreported) == 0,
        }

    def send_heartbeat(self) -> bool:
        """向管理员私聊发送每日运行心跳。"""
        if not self.admin_wx_name:
            logger.warning("未配置 ADMIN_WX_NAME，跳过心跳发送。")
            return False
        try:
            ok = self.wx_client.send_text(self.admin_wx_name, HEARTBEAT_MESSAGE)
            if ok:
                logger.info("已向管理员「%s」发送每日心跳。", self.admin_wx_name)
            return ok
        except Exception:
            logger.exception("发送每日心跳失败。")
            return False

    # ==================== 消息轮询与路由 ====================

    def process_once(self) -> int:
        """执行单轮消息轮询，单条消息异常严格隔离，绝不影响其他消息处理。"""
        try:
            messages = self.wx_client.get_listen_messages()
        except Exception:
            logger.exception("获取监听消息列表失败。")
            return 0

        processed = 0
        for msg in messages:
            try:
                self.handle_incoming_message(msg)
                processed += 1
            except Exception:
                logger.exception(
                    "处理入站消息异常 (chat=%s, sender=%s, type=%s)",
                    msg.chat_name,
                    msg.sender,
                    msg.msg_type,
                )

        if self.debouncer is not None:
            for merged_msg in self.debouncer.pop_ready():
                try:
                    roster = storage.load_roster(self.roster_path)
                    emp = storage.find_employee_by_wx_name(roster, merged_msg.chat_name)
                    if emp is not None and bool(emp.get("active", True)):
                        self._handle_employee_message(merged_msg, roster, emp)
                        processed += 1
                except Exception:
                    logger.exception("处理防抖合并消息异常 (chat=%s)", merged_msg.chat_name)
        return processed

    def handle_incoming_message(self, msg: IncomingMessage) -> None:
        """按白名单与角色路由单条入站消息（员工文本消息支持 20~25s 防抖合并）。"""
        if msg.is_self:
            return

        if msg.chat_name == self.admin_wx_name:
            self._handle_admin_message(msg)
            return

        roster = storage.load_roster(self.roster_path)
        emp = storage.find_employee_by_wx_name(roster, msg.chat_name)
        if emp is None or not bool(emp.get("active", True)):
            logger.debug(
                "忽略非白名单或已停用联系人消息: chat=%s, sender=%s",
                msg.chat_name,
                msg.sender,
            )
            return

        if self.debouncer is not None and msg.msg_type == "text" and (msg.content or "").strip():
            self.debouncer.add(msg)
            logger.info(
                "已将员工「%s」消息加入防抖缓冲区（等待 %.0f~%.0fs 合并）。",
                msg.chat_name,
                self.debouncer.min_seconds,
                self.debouncer.max_seconds,
            )
            return

        self._handle_employee_message(msg, roster, emp)

    # ==================== 员工报班处理 ====================

    def _handle_employee_message(
        self,
        msg: IncomingMessage,
        roster: dict[str, Any],
        emp: dict[str, Any],
    ) -> None:
        if msg.msg_type != "text" or not (msg.content or "").strip():
            logger.info(
                "员工「%s」发送了非文本/空消息 (type=%s)，已回复文字报班引导。",
                msg.chat_name,
                msg.msg_type,
            )
            self.wx_client.send_text(msg.chat_name, NON_TEXT_FALLBACK_REPLY)
            return

        self._parse_and_save_availability(
            roster=roster,
            emp=emp,
            text=msg.content,
            reply_to=msg.chat_name,
        )

    def _parse_and_save_availability(
        self,
        *,
        roster: dict[str, Any],
        emp: dict[str, Any],
        text: str,
        reply_to: str,
        is_proxy: bool = False,
        silent_if_unrelated: bool = False,
    ) -> str:
        """通用报班解析落盘流程（同时服务于员工私聊、离线补漏与老板同窗口自报/代报）。

        返回值：'updated'（已更新排班）、'unrelated'（与排班无关已跳过写入）、'error'（解析异常）。
        """
        week_id = self._resolve_week_id()
        valid_slots = _resolve_employee_valid_slots(roster, emp)
        availability_data = storage.load_availability(
            week_id=week_id,
            path=self.availability_path,
        )
        wx_name = str(emp["wx_name"])
        display_name = str(emp.get("display_name") or wx_name)
        current_avail = storage.get_employee_availability(
            availability_data,
            wx_name,
            valid_slots=valid_slots,
        )

        prev_week, prev_avail = storage.load_previous_week_availability(
            week_id,
            wx_name,
            valid_slots=valid_slots,
            path=self.availability_path,
        )

        try:
            parse_fn = self.llm_service.parse_employee_availability
            sig_params = inspect.signature(parse_fn).parameters
            extra_kwargs: dict[str, Any] = {}
            if "week_id" in sig_params:
                extra_kwargs["week_id"] = week_id
            if "previous_availability" in sig_params:
                extra_kwargs["previous_availability"] = prev_avail
            if "previous_week_id" in sig_params:
                extra_kwargs["previous_week_id"] = prev_week

            parsed = parse_fn(
                current_avail,
                text,
                valid_slots=valid_slots,
                employee_name=display_name,
                **extra_kwargs,
            )
        except LLMServiceError as exc:
            logger.error("员工「%s」报班解析失败: %s", wx_name, exc)
            if not silent_if_unrelated:
                self.wx_client.send_text(
                    reply_to,
                    f"抱歉，解析 {display_name} 的可用时间时遇到临时故障，原有记录未被修改。请稍后重试。",
                )
            return "error"

        is_related = bool(parsed.get("is_schedule_related", True))
        if not is_related:
            logger.info("员工「%s」消息与排班时间无关，保持已有记录不变 (silent=%s)。", wx_name, silent_if_unrelated)
            if not silent_if_unrelated:
                reply = (parsed.get("reply") or "").strip() or (
                    "收到！非排班事务请直接联系店长/管理员，如需提交或修改可用时间请直接发给我哦。"
                )
                self.wx_client.send_text(reply_to, reply)
            return "unrelated"

        merged_avail = storage.set_employee_availability(
            availability_data,
            wx_name,
            parsed["availability"],
            valid_slots=valid_slots,
            path=self.availability_path,
        )
        reply = (parsed.get("reply") or "").strip() or format_availability_reply(
            merged_avail,
            valid_slots=valid_slots,
        )
        if is_proxy:
            reply = f"📝 已为【{display_name}】更新 {week_id} 可用时段：\n{reply}"
        self.wx_client.send_text(reply_to, reply)
        logger.info("已增量更新员工「%s」第 %s 周可用时段 (proxy=%s)。", wx_name, week_id, is_proxy)
        return "updated"

    # ==================== 管理员指令处理（确定性工具分发） ====================

    def _handle_admin_message(self, msg: IncomingMessage) -> None:
        if msg.msg_type != "text" or not (msg.content or "").strip():
            self.wx_client.send_text(
                self.admin_wx_name,
                "管理员指令目前仅支持文字消息，请直接发送文字指令（例如：生成排班、查看状态、确认发送）。",
            )
            return

        roster = storage.load_roster(self.roster_path)
        latest_schedule, _ = storage.load_latest_schedule(
            week_id=self._resolve_week_id(),
            schedules_dir=self.schedules_dir,
        )

        try:
            admin_fn = self.llm_service.parse_admin_command
            sig_params = inspect.signature(admin_fn).parameters
            if "admin_wx_name" in sig_params:
                result = admin_fn(
                    msg.content,
                    roster,
                    latest_schedule,
                    admin_wx_name=self.admin_wx_name,
                )
            else:
                result = admin_fn(
                    msg.content,
                    roster,
                    latest_schedule,
                )
        except LLMServiceError as exc:
            logger.error("管理员指令解析失败: %s", exc)
            self.wx_client.send_text(
                self.admin_wx_name,
                f"解析您的指令时遇到临时故障，请稍后重试。（详情：{exc}）",
            )
            return

        tool_calls = result.get("tool_calls") or []
        reply = (result.get("reply") or "").strip()

        if not tool_calls:
            if reply:
                self.wx_client.send_text(self.admin_wx_name, reply)
            return

        for call in tool_calls:
            fn_name = str(call.get("name") or "").strip()
            args = call.get("arguments") or {}
            if not isinstance(args, dict):
                args = {}

            if fn_name == "add_employee":
                self._exec_add_employee(args)
            elif fn_name == "update_employee_status":
                self._exec_update_employee_status(args)
            elif fn_name == "generate_schedule":
                self._exec_generate_schedule(args)
            elif fn_name == "update_shift":
                self._exec_update_shift(args)
            elif fn_name == "confirm_publish":
                self._exec_confirm_publish(args)
            elif fn_name == "query_status":
                self._exec_query_status(args)
            elif fn_name == "remind_unreported":
                self._exec_remind_unreported(args)
            elif fn_name == "start_new_week":
                self._exec_start_new_week(args)
            elif fn_name == "upsert_store":
                self._exec_upsert_store(args)
            elif fn_name == "batch_configure_employees":
                self._exec_batch_configure_employees(args)
            elif fn_name == "update_schedule_config":
                self._exec_update_schedule_config(args)
            elif fn_name == "send_onboarding_guide":
                self._exec_send_onboarding_guide()
            elif fn_name == "delete_store":
                self._exec_delete_store(args)
            elif fn_name == "submit_availability":
                self._exec_submit_availability(args)
            else:
                logger.warning("收到未注册的管理员工具调用: %s", fn_name)
                self.wx_client.send_text(
                    self.admin_wx_name,
                    f"暂不支持的操作类型：{fn_name}。",
                )

    def _exec_add_employee(self, args: dict[str, Any]) -> None:
        wx_name = str(args.get("wx_name") or "").strip()
        if not wx_name:
            self.wx_client.send_text(self.admin_wx_name, "新增员工失败：缺少员工微信名（wx_name）。")
            return

        roster = storage.load_roster(self.roster_path)
        try:
            record, is_new = storage.add_employee_to_roster(
                roster,
                wx_name=wx_name,
                display_name=args.get("display_name"),
                stores=args.get("stores"),
                priority=int(args.get("priority", 2)),
                active=bool(args.get("active", True)),
                path=self.roster_path,
            )
        except (ValueError, TypeError) as exc:
            self.wx_client.send_text(self.admin_wx_name, f"新增/更新员工失败：{exc}")
            return

        if record.get("active", True):
            self.wx_client.add_listen_chat(record["wx_name"])

        action_label = "新增" if is_new else "更新"
        stores_str = "、".join(record.get("stores", [])) or "未分配门店"
        status_str = "活跃（已加入监听）" if record.get("active", True) else "停用"
        self.wx_client.send_text(
            self.admin_wx_name,
            f"✅ 已{action_label}员工：{record['display_name']}（微信名：{record['wx_name']}）\n"
            f"- 所属门店：{stores_str}\n"
            f"- 优先级：{record['priority']}\n"
            f"- 状态：{status_str}",
        )

    def _exec_update_employee_status(self, args: dict[str, Any]) -> None:
        name = str(args.get("name") or "").strip()
        if not name:
            self.wx_client.send_text(self.admin_wx_name, "更新员工状态失败：缺少员工姓名。")
            return

        roster = storage.load_roster(self.roster_path)
        try:
            emp = storage.update_employee_in_roster(
                roster,
                name,
                active=args.get("active"),
                priority=args.get("priority"),
                stores=args.get("stores"),
                display_name=args.get("display_name"),
                path=self.roster_path,
            )
        except (KeyError, ValueError, TypeError) as exc:
            self.wx_client.send_text(self.admin_wx_name, f"更新员工信息失败：{exc}")
            return

        if emp.get("active", True):
            self.wx_client.add_listen_chat(emp["wx_name"])

        stores_str = "、".join(emp.get("stores", [])) or "未分配门店"
        status_str = "在职/活跃" if emp.get("active", True) else "已停用"
        self.wx_client.send_text(
            self.admin_wx_name,
            f"✅ 已更新员工信息：{emp['display_name']}（微信名：{emp['wx_name']}）\n"
            f"- 状态：{status_str}\n"
            f"- 优先级：{emp['priority']}\n"
            f"- 所属门店：{stores_str}",
        )

    def _exec_generate_schedule(self, args: dict[str, Any]) -> None:
        target_week = str(args.get("week_id") or "").strip() or self._resolve_week_id()
        roster = storage.load_roster(self.roster_path)
        availability = storage.load_availability(
            week_id=target_week,
            path=self.availability_path,
        )

        draft = scheduler.generate_schedule(roster, availability, week_id=target_week)
        version, saved_path = storage.save_schedule_version(
            draft,
            schedules_dir=self.schedules_dir,
        )
        draft["week"] = target_week
        draft["version"] = version

        exported = exporter.export_all_stores(draft, output_dir=self.exports_dir)
        summary = scheduler.format_schedule_summary(draft)
        self.wx_client.send_text(self.admin_wx_name, summary)

        for store_name, files in exported.items():
            self.wx_client.send_files(
                self.admin_wx_name,
                [files["png"], files["xlsx"]],
            )
            logger.info(
                "已私聊发送门店「%s」排班预览文件给管理员: png=%s, xlsx=%s",
                store_name,
                files["png"],
                files["xlsx"],
            )

        logger.info("排班草稿已生成并保存至 %s (version=v%d)", saved_path, version)

    def _exec_update_shift(self, args: dict[str, Any]) -> None:
        target_week = self._resolve_week_id()
        roster = storage.load_roster(self.roster_path)
        latest_schedule, _ = storage.load_latest_schedule(
            week_id=target_week,
            schedules_dir=self.schedules_dir,
        )
        if latest_schedule is None:
            self.wx_client.send_text(
                self.admin_wx_name,
                f"第 {target_week} 周尚未生成排班表，请先发送“生成排班”。",
            )
            return

        store_name = str(args.get("store_name") or "").strip()
        day = str(args.get("day") or "").strip()
        slot = str(args.get("slot") or "").strip()
        employee_name = str(args.get("employee_name") or "").strip()

        try:
            updated, warnings = scheduler.update_shift(
                latest_schedule,
                store_name=store_name,
                day=day,
                slot=slot,
                employee_name=employee_name,
                roster=roster,
            )
        except ValueError as exc:
            self.wx_client.send_text(self.admin_wx_name, f"调整班次失败：{exc}")
            return

        updated["status"] = "draft"
        version, saved_path = storage.save_schedule_version(
            updated,
            schedules_dir=self.schedules_dir,
        )
        updated["version"] = version

        resolved_store = store_name if store_name in updated.get("stores", {}) else store_name.strip()
        xlsx_path, png_path = exporter.export_store_schedule(
            updated,
            resolved_store,
            output_dir=self.exports_dir,
        )

        lines: list[str] = [
            f"✅ 已调整【{resolved_store}】班次，并生成新版本 v{version}。"
        ]
        if warnings:
            lines.append("")
            for warning in warnings:
                lines.append(f"⚠️ {warning}")
        lines.append("")
        lines.append(scheduler.format_schedule_summary(updated))

        self.wx_client.send_text(self.admin_wx_name, "\n".join(lines))
        self.wx_client.send_files(self.admin_wx_name, [png_path, xlsx_path])
        logger.info("手动微调已保存至 %s，并重新导出 PNG/Excel。", saved_path)

    def _exec_confirm_publish(self, args: dict[str, Any]) -> None:
        target_week = self._resolve_week_id()
        roster = storage.load_roster(self.roster_path)
        latest_schedule, latest_path = storage.load_latest_schedule(
            week_id=target_week,
            schedules_dir=self.schedules_dir,
        )
        if latest_schedule is None or latest_path is None:
            self.wx_client.send_text(
                self.admin_wx_name,
                f"第 {target_week} 周尚未生成排班表，无法发布。请先发送“生成排班”。",
            )
            return

        available_stores = list(latest_schedule.get("stores", {}).keys())
        requested_stores = args.get("store_names")
        if requested_stores:
            unknown = [s for s in requested_stores if s not in available_stores]
            if unknown:
                self.wx_client.send_text(
                    self.admin_wx_name,
                    f"发布失败：排班表中未找到门店 {', '.join(unknown)}；可选门店：{', '.join(available_stores)}",
                )
                return
            target_stores = list(requested_stores)
        else:
            target_stores = available_stores

        include_excel = bool(args.get("include_excel", False))
        week = str(latest_schedule.get("week") or target_week)
        version = int(latest_schedule.get("version") or 1)

        published_lines: list[str] = []
        skipped_lines: list[str] = []

        for store_name in target_stores:
            roster_store_cfg = roster.get("stores", {}).get(store_name, {})
            sched_store_cfg = latest_schedule.get("stores", {}).get(store_name, {})
            group_name = str(
                roster_store_cfg.get("group_name")
                or sched_store_cfg.get("group_name")
                or ""
            ).strip()
            if not group_name:
                skipped_lines.append(f"- 【{store_name}】未配置微信群名，已跳过")
                continue

            xlsx_path, png_path = exporter.export_store_schedule(
                latest_schedule,
                store_name,
                output_dir=self.exports_dir,
            )

            files_to_send: list[Path] = [png_path, xlsx_path] if include_excel else [png_path]
            self.wx_client.send_files(group_name, files_to_send)

            active_store_emps = storage.get_active_employees(roster, store_name=store_name)
            at_list = [
                str(emp["wx_name"]).strip()
                for emp in active_store_emps
                if str(emp.get("wx_name") or "").strip()
            ]
            notice = (
                f"【{store_name} 排班表发布（{week} · v{version}）】\n"
                "请各位同事查收最新排班表，如有疑问请及时私聊管理员。"
            )
            self.wx_client.send_text(group_name, notice, at=at_list)
            at_display = "、".join(at_list) if at_list else "无活跃员工"
            published_lines.append(f"- 【{store_name}】-> 群「{group_name}」（已 @：{at_display}）")

        if published_lines:
            latest_schedule["status"] = "published"
            storage.update_schedule_file(latest_schedule, latest_path)

        reply_lines = [f"✅ 排班发布完成（{week} · v{version}）："]
        reply_lines.extend(published_lines or ["- 无门店成功发布"])
        if skipped_lines:
            reply_lines.append("以下门店被跳过：")
            reply_lines.extend(skipped_lines)
        self.wx_client.send_text(self.admin_wx_name, "\n".join(reply_lines))

    def _exec_query_status(self, args: dict[str, Any]) -> None:
        scope = str(args.get("scope") or "all").strip().lower()
        target_week = self._resolve_week_id()
        roster = storage.load_roster(self.roster_path)
        sections: list[str] = []

        if scope in {"roster", "all"}:
            store_lines = [
                f"  - {name}（群：{cfg.get('group_name', '未配置')}，班次：{', '.join(cfg.get('slots', []))}）"
                for name, cfg in roster.get("stores", {}).items()
            ]
            emp_lines = []
            for emp in roster.get("employees", []):
                status_tag = "活跃" if emp.get("active", True) else "停用"
                emp_stores = "、".join(emp.get("stores", [])) or "无"
                emp_lines.append(
                    f"  - {emp.get('display_name')} (wx={emp.get('wx_name')}) | "
                    f"门店：{emp_stores} | P{emp.get('priority', 2)} | {status_tag}"
                )
            sections.append(
                "📋 当前花名册：\n"
                + ("门店：\n" + "\n".join(store_lines) if store_lines else "门店：暂无")
                + "\n"
                + ("员工：\n" + "\n".join(emp_lines) if emp_lines else "员工：暂无")
            )

        if scope in {"availability", "all"}:
            avail_data = storage.load_availability(
                week_id=target_week,
                path=self.availability_path,
            )
            active_emps = storage.get_active_employees(roster)
            reported_lines: list[str] = []
            missing_names: list[str] = []
            for emp in active_emps:
                wx_name = str(emp["wx_name"])
                display_name = str(emp.get("display_name") or wx_name)
                week_slots = storage.get_employee_availability(avail_data, wx_name)
                day_parts = [
                    f"{DAY_ZH_MAP[day]}({','.join(week_slots[day])})"
                    for day in DAYS_OF_WEEK
                    if week_slots.get(day)
                ]
                if day_parts:
                    reported_lines.append(f"  - {display_name}：{'；'.join(day_parts)}")
                else:
                    missing_names.append(display_name)
            avail_section = [f"📝 第 {target_week} 周报班进度："]
            if reported_lines:
                avail_section.append("已报班：")
                avail_section.extend(reported_lines)
            else:
                avail_section.append("已报班：暂无")
            avail_section.append(
                "未报班：" + ("、".join(missing_names) if missing_names else "全部活跃员工均已报班")
            )
            sections.append("\n".join(avail_section))

        if scope in {"schedule", "all"}:
            latest_schedule, _ = storage.load_latest_schedule(
                week_id=target_week,
                schedules_dir=self.schedules_dir,
            )
            if latest_schedule is not None:
                pub_status = "已发布" if latest_schedule.get("status") == "published" else "草稿待确认"
                sections.append(
                    f"🗓️ 最新排班状态：{pub_status}\n"
                    + scheduler.format_schedule_summary(latest_schedule)
                )
            else:
                sections.append(f"🗓️ 第 {target_week} 周尚未生成排班表。")

        self.wx_client.send_text(self.admin_wx_name, "\n\n".join(sections))

    def _exec_remind_unreported(self, args: dict[str, Any]) -> None:
        force = bool(args.get("force", False))
        self.send_private_followup_reminders(force=force)

    def _exec_start_new_week(self, args: dict[str, Any]) -> None:
        raw_week = str(args.get("week_id") or "").strip() or None
        try:
            old_week, new_week = self.switch_to_new_week(target_week=raw_week)
        except ValueError as exc:
            self.wx_client.send_text(self.admin_wx_name, f"切换排班周失败：{exc}")
            return
        self.wx_client.send_text(
            self.admin_wx_name,
            f"✅ 已将第 {old_week} 周报班数据只读归档，并切换至新一轮排班周：**{new_week}**。\n"
            f"- {new_week} 周全员报班已干净归零，不会混入上周记录；\n"
            f"- 若员工回复“跟上周一样”，机器人将自动只读参考 {old_week} 归档精准还原。",
        )

    def send_onboarding_guide(self, *, force: bool = False) -> bool:
        """首次启动或管理员请求时，向管理员私聊发送聊天式配置向导。"""
        if not self.admin_wx_name:
            return False
        settings = storage.load_bot_settings(self.settings_path)
        if not force and settings.get("onboarded"):
            return False
        ok = self.wx_client.send_text(self.admin_wx_name, ONBOARDING_GUIDE_MESSAGE)
        if ok:
            settings["onboarded"] = True
            storage.save_bot_settings(settings, self.settings_path)
            logger.info("已向管理员「%s」发送数字员工上岗配置向导。", self.admin_wx_name)
        return ok

    def _exec_send_onboarding_guide(self) -> None:
        self.send_onboarding_guide(force=True)

    def _exec_delete_store(self, args: dict[str, Any]) -> None:
        store_name = str(args.get("store_name") or "").strip()
        if not store_name:
            self.wx_client.send_text(self.admin_wx_name, "删除门店失败：请说明要删除的门店名称。")
            return
        roster = storage.load_roster(self.roster_path)
        deleted = storage.delete_store_from_roster(roster, store_name, path=self.roster_path)
        if not deleted:
            existing = "、".join(roster.get("stores", {}).keys()) or "暂无门店"
            self.wx_client.send_text(
                self.admin_wx_name,
                f"未找到门店「{store_name}」（当前门店：{existing}）。",
            )
            return
        self.wx_client.send_text(
            self.admin_wx_name,
            f"✅ 已删除门店【{store_name}】，并同步清理了员工名下的该门店关联。",
        )

    def _exec_submit_availability(self, args: dict[str, Any]) -> None:
        raw_name = str(args.get("employee_name") or "").strip()
        avail_text = str(args.get("availability_text") or "").strip()
        if not avail_text:
            self.wx_client.send_text(
                self.admin_wx_name,
                "未识别到具体可用时间描述，请直接发送例如「我周一到周三全天都能上」。",
            )
            return

        target_name = raw_name or self.admin_wx_name
        roster = storage.load_roster(self.roster_path)
        emp = storage.find_employee_by_name(roster, target_name)
        if emp is None:
            self.wx_client.send_text(
                self.admin_wx_name,
                f"检测到「{target_name}」尚未加入排班员工花名册，暂时无法登记可用时间。\n"
                f"请先发送例如「把 {target_name} 加入门店，第一优先」，再直接报可用时间即可！",
            )
            return
        if not bool(emp.get("active", True)):
            self.wx_client.send_text(
                self.admin_wx_name,
                f"提示：「{emp['display_name']}」当前处于停用/休假状态，如需参与排班请先回复「重新启用 {emp['display_name']}」。",
            )
            return

        is_proxy = emp["wx_name"] != self.admin_wx_name
        self._parse_and_save_availability(
            roster=roster,
            emp=emp,
            text=avail_text,
            reply_to=self.admin_wx_name,
            is_proxy=is_proxy,
        )

    def _exec_upsert_store(self, args: dict[str, Any]) -> None:
        store_name = str(args.get("store_name") or "").strip()
        group_name = str(args.get("group_name") or "").strip()
        slots = args.get("slots")
        roster = storage.load_roster(self.roster_path)
        try:
            cfg, is_new = storage.upsert_store_in_roster(
                roster,
                store_name=store_name,
                group_name=group_name,
                slots=slots if isinstance(slots, list) else None,
                path=self.roster_path,
            )
        except ValueError as exc:
            self.wx_client.send_text(self.admin_wx_name, f"配置门店失败：{exc}")
            return

        action = "新增" if is_new else "更新"
        self.wx_client.send_text(
            self.admin_wx_name,
            f"✅ 已{action}门店配置：【{store_name}】\n"
            f"- 绑定微信群：{cfg['group_name']}\n"
            f"- 排班班次：{'、'.join(cfg['slots'])}\n"
            f"接下来可以直接告诉我这个群里有哪些排班员工、谁是第一优先员工。",
        )

    def _exec_batch_configure_employees(self, args: dict[str, Any]) -> None:
        items = args.get("employees")
        if not isinstance(items, list) or not items:
            self.wx_client.send_text(self.admin_wx_name, "批量配置员工失败：未识别到有效员工列表。")
            return

        roster = storage.load_roster(self.roster_path)
        ok_lines: list[str] = []
        err_lines: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            wx_name = str(item.get("wx_name") or "").strip()
            if not wx_name:
                continue
            try:
                rec, is_new = storage.add_employee_to_roster(
                    roster,
                    wx_name=wx_name,
                    display_name=item.get("display_name"),
                    stores=item.get("stores"),
                    priority=int(item.get("priority", 2)),
                    active=bool(item.get("active", True)),
                    path=self.roster_path,
                )
                if rec.get("active", True):
                    self.wx_client.add_listen_chat(rec["wx_name"])
                tag = "新增" if is_new else "更新"
                p_txt = "⭐第一优先" if rec["priority"] == 1 else "普通员工"
                ok_lines.append(
                    f"- {tag} {rec['display_name']} (备注:{rec['wx_name']}) | "
                    f"门店:{'、'.join(rec['stores']) or '未分配'} | {p_txt}"
                )
            except (ValueError, TypeError) as exc:
                err_lines.append(f"- {wx_name}：{exc}")

        lines = [f"✅ 批量配置完成（成功 {len(ok_lines)} 人）："]
        lines.extend(ok_lines or ["- 无成功项"])
        if err_lines:
            lines.append("⚠️ 以下条目未生效：")
            lines.extend(err_lines)
        lines.append("已自动为上述活跃员工开启私聊监听；回复「查看配置」可随时核对全量清单。")
        self.wx_client.send_text(self.admin_wx_name, "\n".join(lines))

    def _exec_update_schedule_config(self, args: dict[str, Any]) -> None:
        settings = storage.load_bot_settings(self.settings_path)
        changed: list[str] = []

        for key, attr in (
            ("reminder_weekday", "reminder_weekday"),
            ("reminder_time", "reminder_time"),
            ("followup_weekday", "followup_weekday"),
            ("followup_time", "followup_time"),
            ("heartbeat_time", "heartbeat_time"),
        ):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                clean = val.strip().lower() if "weekday" in key else val.strip()
                setattr(self, attr, clean)
                settings[key] = clean
                changed.append(f"{key}={clean}")

        if not changed:
            self.wx_client.send_text(self.admin_wx_name, "未识别到需要修改的定时配置，当前定时保持不变。")
            return

        storage.save_bot_settings(settings, self.settings_path)
        self.setup_schedules()
        self.wx_client.send_text(
            self.admin_wx_name,
            "✅ 定时任务配置已更新并即时生效：\n"
            f"- 群内催报：每周 {self.reminder_weekday} {self.reminder_time}\n"
            f"- 未报班私聊追催：每周 {self.followup_weekday} {self.followup_time}\n"
            f"- 每日运行心跳：每天 {self.heartbeat_time}",
        )

    # ==================== 定时任务与主循环 ====================

    def setup_schedules(self) -> None:
        """注册每周群催报、未响应私聊追催与每日心跳定时任务。"""
        self.job_scheduler.clear()

        weekday = self.reminder_weekday
        if weekday not in _VALID_SCHEDULE_WEEKDAYS:
            logger.warning("无效的 REMINDER_WEEKDAY=%r，已回退为 friday。", weekday)
            weekday = "friday"

        getattr(self.job_scheduler.every(), weekday).at(self.reminder_time).do(
            self.send_store_reminders
        )

        f_weekday = self.followup_weekday
        if f_weekday not in _VALID_SCHEDULE_WEEKDAYS:
            logger.warning("无效的 FOLLOWUP_REMINDER_WEEKDAY=%r，已回退为 friday。", f_weekday)
            f_weekday = "friday"
        getattr(self.job_scheduler.every(), f_weekday).at(self.followup_time).do(
            self.send_private_followup_reminders
        )

        self.job_scheduler.every().day.at(self.heartbeat_time).do(self.send_heartbeat)
        logger.info(
            "定时任务已注册：每周 %s %s 群内催报；每周 %s %s 未响应私聊追催；每日 %s 向管理员发送心跳。",
            weekday,
            self.reminder_time,
            f_weekday,
            self.followup_time,
            self.heartbeat_time,
        )

    def run_forever(
        self,
        *,
        mode: str = "daemon",
        countdown_seconds: int = ONDEMAND_COUNTDOWN_SECONDS,
        force_onboard: bool = False,
        stop_event: threading.Event | None = None,
        skip_event: threading.Event | None = None,
        on_tick: Callable[[int], None] | None = None,
    ) -> None:
        """启动排班机器人主循环（支持 daemon 全天候待机与 ondemand 按需启动模式）。"""
        ensure_directories()
        self.sync_listen_chats()
        self.setup_schedules()

        if force_onboard:
            self.send_onboarding_guide(force=True)

        if mode == "ondemand":
            logger.info("进入【按需排班模式】（倒计时 %ds 后自动执行离线补漏与催报）。", countdown_seconds)
            res = self.run_ondemand_startup_routine(
                countdown_seconds=countdown_seconds,
                stop_event=stop_event,
                skip_event=skip_event,
                on_tick=on_tick,
            )
            if res.get("status") == "cancelled":
                logger.info("按需启动倒计时已被用户取消，退出。")
                return
        else:
            self.send_onboarding_guide(force=False)
            self.catch_up_offline_messages()

        logger.info("排班机器人主循环已启动（mode=%s，轮询间隔 %.1fs），按 Ctrl+C 停止。", mode, self.poll_interval)

        try:
            while not (stop_event and stop_event.is_set()):
                try:
                    self.job_scheduler.run_pending()
                    self.process_once()
                except KeyboardInterrupt:
                    raise
                except Exception:
                    logger.exception("主循环单次轮询出现未预期异常，将继续运行。")
                time.sleep(self.poll_interval)
        except KeyboardInterrupt:
            logger.info("收到停止信号（KeyboardInterrupt），排班机器人已安全退出。")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Windows 微信自动排班机器人")
    parser.add_argument(
        "--dry-run-demo",
        action="store_true",
        help="运行离线端到端模拟 Demo（无需真实微信客户端和 DeepSeek API Key）",
    )
    parser.add_argument(
        "--mode",
        choices=["ondemand", "daemon"],
        default=STARTUP_MODE if STARTUP_MODE in {"ondemand", "daemon"} else "ondemand",
        help="启动模式：ondemand（按需启动，倒计时后自动执行）或 daemon（全天候云电脑待机）",
    )
    parser.add_argument(
        "--countdown",
        type=int,
        default=ONDEMAND_COUNTDOWN_SECONDS,
        help="按需模式自动执行前的倒计时秒数（默认 60 秒）",
    )
    parser.add_argument(
        "--storage",
        choices=["local", "supabase"],
        default=STORAGE_BACKEND if STORAGE_BACKEND in {"local", "supabase"} else "local",
        help="存储后端：local（仅本地）或 supabase（本地缓存 + Supabase 云端同步）",
    )
    parser.add_argument(
        "--transport",
        choices=["wxauto", "wecom"],
        default=TRANSPORT_MODE if TRANSPORT_MODE in {"wxauto", "wecom"} else "wxauto",
        help="通信通道：wxauto（个人微信 + 安全护栏）或 wecom（企业微信官方合规 API）",
    )
    parser.add_argument(
        "--onboard",
        action="store_true",
        help="启动时强制向指定管理员私聊发送一次上岗配置教程",
    )
    parser.add_argument(
        "--check-wx",
        action="store_true",
        help="仅只读检测本机 PC 微信连接状态，不发送任何消息",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    configure_logging()

    if args.dry_run_demo:
        from . import demo_mock

        demo_mock.run_demo()
        return 0

    if args.check_wx:
        raw_wx = WxAutoClient()
        try:
            wx = raw_wx.connect()
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"微信连接正常！当前登录账号：{getattr(wx, 'nickname', '未知')} | 管理员备注：{ADMIN_WX_NAME}")
        return 0

    # 启动前同步云端状态（若启用 Supabase）
    active_cloud = None
    if args.storage == "supabase":
        candidate = cloud_store.SupabaseCloudStore()
        if candidate.is_configured:
            storage.set_cloud_store(candidate)
            pull_res = candidate.pull_all_to_local(DATA_DIR)
            if pull_res.get("synced"):
                active_cloud = candidate
                logger.info("Supabase 云端漫游同步完成：%s", pull_res)
            else:
                logger.warning("Supabase 同步失败，已降级使用本地缓存：%s", pull_res.get("error"))
        else:
            logger.warning("已选择 supabase 存储，但凭据未完整配置，将使用本地存储。")

    if args.transport == "wecom":
        wecom = WeComClient()
        try:
            wecom.get_access_token()
        except RuntimeError as exc:
            logger.error("%s", exc)
            print(str(exc), file=sys.stderr)
            return 1
        client: BaseWeChatClient = wecom
        logger.info("已启用【企业微信官方合规通道（WeCom）】，零封号风险模式运行。")
    else:
        raw_wx = WxAutoClient()
        try:
            raw_wx.connect()
        except RuntimeError as exc:
            logger.error("%s", exc)
            print(str(exc), file=sys.stderr)
            return 1
        client = GuardedWeChatClient(
            raw_wx,
            rate_governor=RateGovernor(
                min_interval_seconds=SEND_INTERVAL_MIN_SECONDS,
                max_interval_seconds=SEND_INTERVAL_MAX_SECONDS,
                on_save=(active_cloud.push_rate_state if active_cloud else None),
            ),
            admin_wx_name=ADMIN_WX_NAME,
        )
        logger.info(
            "已启用【wxauto + 安全护栏模式】（防抖 %.0f~%.0fs，限频+安静时段+熔断器已激活）。",
            DEBOUNCE_MIN_SECONDS,
            DEBOUNCE_MAX_SECONDS,
        )

    debouncer = MessageDebouncer(
        min_seconds=DEBOUNCE_MIN_SECONDS,
        max_seconds=DEBOUNCE_MAX_SECONDS,
        max_wait_seconds=DEBOUNCE_MAX_WAIT_SECONDS,
    )
    llm_service = DeepSeekService()
    bot = ScheduleBot(wx_client=client, llm_service=llm_service, debouncer=debouncer)
    bot.run_forever(
        mode=args.mode,
        countdown_seconds=args.countdown,
        force_onboard=args.onboard,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
