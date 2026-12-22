"""微信自动化安全护栏与节流熔断系统。

核心能力（通过降噪、限频、静默窗与异常熔断保障长期稳定运行）：
1. MessageDebouncer  : 同人消息防抖合并（默认 20~25 秒窗口），把员工连发多条短消息拼成 1 条再解析与回复。
2. RateGovernor      : 分钟/小时/日三级硬配额 + 平缓发信间隔，状态持久化到 rate_state.json。
3. QuietHoursGuard   : 夜间安静时段门控（默认 23:00 ~ 07:30），阻止深夜主动群发与私聊追催。
4. CircuitBreaker    : 连续异常熔断器（默认连续失败 3 次即熔断暂停，彻底杜绝掉线死循环狂点）。
5. GuardedWeChatClient: 对任意 BaseWeChatClient 透明增强上述安全护栏。
"""

from __future__ import annotations

import json
import logging
import os
import random
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, time as dt_time
from pathlib import Path
from typing import Any, Callable

from .config import (
    CIRCUIT_BREAKER_THRESHOLD,
    DATA_DIR,
    DEBOUNCE_MAX_SECONDS,
    DEBOUNCE_MAX_WAIT_SECONDS,
    DEBOUNCE_MIN_SECONDS,
    QUIET_HOURS_END,
    QUIET_HOURS_START,
    RATE_LIMIT_PER_DAY,
    RATE_LIMIT_PER_HOUR,
    RATE_LIMIT_PER_MINUTE,
)
from .wx_client import BaseWeChatClient, IncomingMessage

logger = logging.getLogger(__name__)

RATE_STATE_FILE = DATA_DIR / "rate_state.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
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


# ==================== 1. 同人消息防抖合并（默认 20~25s） ====================


@dataclass
class _DebounceBuffer:
    chat_name: str
    sender: str
    contents: list[str] = field(default_factory=list)
    first_seen: float = 0.0
    last_seen: float = 0.0
    wait_seconds: float = 22.0


class MessageDebouncer:
    """将同一员工在 20~25 秒内连发的多条文本消息合并为单条，减少外发回复次数与模型调用。"""

    def __init__(
        self,
        *,
        min_seconds: float = DEBOUNCE_MIN_SECONDS,
        max_seconds: float = DEBOUNCE_MAX_SECONDS,
        max_wait_seconds: float = DEBOUNCE_MAX_WAIT_SECONDS,
        clock: Callable[[], float] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.min_seconds = max(0.0, float(min_seconds))
        self.max_seconds = max(self.min_seconds, float(max_seconds))
        self.max_wait_seconds = max(self.max_seconds, float(max_wait_seconds))
        self._clock = clock or time.monotonic
        self._rng = rng or random.Random()
        self._buffers: dict[str, _DebounceBuffer] = {}
        self._lock = threading.Lock()

    def add(self, msg: IncomingMessage) -> None:
        """将一条员工文本消息放入对应会话的防抖缓冲区。"""
        now = self._clock()
        text = (msg.content or "").strip()
        if not text:
            return
        with self._lock:
            buf = self._buffers.get(msg.chat_name)
            wait_sec = self._rng.uniform(self.min_seconds, self.max_seconds)
            if buf is None:
                self._buffers[msg.chat_name] = _DebounceBuffer(
                    chat_name=msg.chat_name,
                    sender=msg.sender,
                    contents=[text],
                    first_seen=now,
                    last_seen=now,
                    wait_seconds=wait_sec,
                )
            else:
                buf.contents.append(text)
                buf.last_seen = now
                buf.wait_seconds = wait_sec

    def pop_ready(self, *, force_all: bool = False) -> list[IncomingMessage]:
        """弹出已满足静默防抖时长（或达到最大等待上限）的合并消息列表。"""
        now = self._clock()
        ready: list[IncomingMessage] = []
        with self._lock:
            done_keys: list[str] = []
            for key, buf in self._buffers.items():
                idle_elapsed = now - buf.last_seen
                total_elapsed = now - buf.first_seen
                if force_all or idle_elapsed >= buf.wait_seconds or total_elapsed >= self.max_wait_seconds:
                    merged_text = "\n".join(buf.contents)
                    ready.append(
                        IncomingMessage(
                            chat_name=buf.chat_name,
                            sender=buf.sender,
                            content=merged_text,
                            msg_type="text",
                            is_self=False,
                        )
                    )
                    done_keys.append(key)
            for key in done_keys:
                del self._buffers[key]
        return ready

    def pending_count(self) -> int:
        with self._lock:
            return len(self._buffers)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "min_seconds": self.min_seconds,
                "max_seconds": self.max_seconds,
                "max_wait_seconds": self.max_wait_seconds,
                "pending_chats": list(self._buffers.keys()),
            }


# ==================== 2. 安静时段门控（默认 23:00 ~ 07:30） ====================


def _parse_hhmm(value: str) -> dt_time:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"无效的时间格式: {value!r}，应为 HH:MM")
    return dt_time(hour=int(parts[0]), minute=int(parts[1]))


class QuietHoursGuard:
    """夜间安静时段门控，支持跨午夜区间（例如 23:00 ~ 07:30）。"""

    def __init__(
        self,
        start_hhmm: str = QUIET_HOURS_START,
        end_hhmm: str = QUIET_HOURS_END,
        *,
        enabled: bool = True,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.start_str = start_hhmm
        self.end_str = end_hhmm
        self.start_time = _parse_hhmm(start_hhmm)
        self.end_time = _parse_hhmm(end_hhmm)
        self.enabled = enabled
        self._now_fn = now_fn or datetime.now

    def is_quiet_now(self, dt: datetime | None = None) -> bool:
        if not self.enabled:
            return False
        current = (dt or self._now_fn()).time()
        if self.start_time == self.end_time:
            return False
        if self.start_time < self.end_time:
            return self.start_time <= current < self.end_time
        # 跨午夜，例如 23:00 -> 07:30
        return current >= self.start_time or current < self.end_time

    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "start": self.start_str,
            "end": self.end_str,
            "is_quiet_now": self.is_quiet_now(),
        }


# ==================== 3. 分级速率配额与平缓发信间距 ====================


class RateGovernor:
    """分钟 / 小时 / 日三级外发硬配额与平缓发送节流器（支持重启持久化）。"""

    def __init__(
        self,
        *,
        max_per_minute: int = RATE_LIMIT_PER_MINUTE,
        max_per_hour: int = RATE_LIMIT_PER_HOUR,
        max_per_day: int = RATE_LIMIT_PER_DAY,
        min_interval_seconds: float = 2.0,
        max_interval_seconds: float = 4.5,
        state_path: Path | None = RATE_STATE_FILE,
        now_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        rng: random.Random | None = None,
        on_save: Callable[[list[float]], None] | None = None,
    ) -> None:
        self.max_per_minute = max(1, int(max_per_minute))
        self.max_per_hour = max(self.max_per_minute, int(max_per_hour))
        self.max_per_day = max(self.max_per_hour, int(max_per_day))
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self.max_interval_seconds = max(self.min_interval_seconds, float(max_interval_seconds))
        self.state_path = state_path
        self._now = now_fn or time.time
        self._sleep = sleep_fn or time.sleep
        self._rng = rng or random.Random()
        self._on_save = on_save
        self._lock = threading.Lock()
        self._timestamps: list[float] = []
        self._last_send_at: float = 0.0
        self._load_state()

    def _load_state(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            raw = data.get("timestamps", [])
            if isinstance(raw, list):
                self._timestamps = [float(x) for x in raw if isinstance(x, (int, float))]
                self._prune_unlocked(self._now())
        except Exception:  # noqa: BLE001
            logger.warning("读取速率状态文件失败，将重新初始化: %s", self.state_path)

    def _save_state_unlocked(self) -> None:
        if self.state_path:
            try:
                _atomic_write_json(self.state_path, {"timestamps": self._timestamps})
            except Exception:  # noqa: BLE001
                logger.warning("持久化速率状态失败: %s", self.state_path)
        if self._on_save is not None:
            try:
                self._on_save(list(self._timestamps))
            except Exception:  # noqa: BLE001
                logger.warning("同步速率状态到云端失败。")

    def _prune_unlocked(self, now: float) -> None:
        cutoff = now - 86400.0
        self._timestamps = [ts for ts in self._timestamps if ts >= cutoff]

    def can_send(self) -> tuple[bool, str]:
        with self._lock:
            now = self._now()
            self._prune_unlocked(now)
            m_cnt = sum(1 for ts in self._timestamps if now - ts <= 60.0)
            h_cnt = sum(1 for ts in self._timestamps if now - ts <= 3600.0)
            d_cnt = len(self._timestamps)

            if m_cnt >= self.max_per_minute:
                return False, f"已达每分钟外发上限（{m_cnt}/{self.max_per_minute}）"
            if h_cnt >= self.max_per_hour:
                return False, f"已达每小时外发上限（{h_cnt}/{self.max_per_hour}）"
            if d_cnt >= self.max_per_day:
                return False, f"已达每日外发上限（{d_cnt}/{self.max_per_day}）"
            return True, "ok"

    def acquire_and_pace(self) -> tuple[bool, str]:
        """校验三级配额；通过后执行平缓发信间隔并记录本次发送。"""
        delay = 0.0
        with self._lock:
            now = self._now()
            self._prune_unlocked(now)
            m_cnt = sum(1 for ts in self._timestamps if now - ts <= 60.0)
            h_cnt = sum(1 for ts in self._timestamps if now - ts <= 3600.0)
            d_cnt = len(self._timestamps)

            if m_cnt >= self.max_per_minute:
                return False, f"已达每分钟外发上限（{m_cnt}/{self.max_per_minute}）"
            if h_cnt >= self.max_per_hour:
                return False, f"已达每小时外发上限（{h_cnt}/{self.max_per_hour}）"
            if d_cnt >= self.max_per_day:
                return False, f"已达每日外发上限（{d_cnt}/{self.max_per_day}）"

            if self._last_send_at > 0 and self.max_interval_seconds > 0:
                target_gap = self._rng.uniform(self.min_interval_seconds, self.max_interval_seconds)
                elapsed = now - self._last_send_at
                if elapsed < target_gap:
                    delay = target_gap - elapsed

        if delay > 0:
            self._sleep(delay)

        with self._lock:
            sent_ts = self._now()
            self._timestamps.append(sent_ts)
            self._last_send_at = sent_ts
            self._prune_unlocked(sent_ts)
            self._save_state_unlocked()
        return True, "ok"

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = self._now()
            self._prune_unlocked(now)
            return {
                "minute_used": sum(1 for ts in self._timestamps if now - ts <= 60.0),
                "minute_limit": self.max_per_minute,
                "hour_used": sum(1 for ts in self._timestamps if now - ts <= 3600.0),
                "hour_limit": self.max_per_hour,
                "day_used": len(self._timestamps),
                "day_limit": self.max_per_day,
                "interval_range_s": [self.min_interval_seconds, self.max_interval_seconds],
            }


# ==================== 4. 异常熔断器 ====================


class CircuitBreaker:
    """连续异常熔断器：防止 PC 微信掉线/弹窗遮挡后脚本陷入死循环重试。"""

    def __init__(self, failure_threshold: int = CIRCUIT_BREAKER_THRESHOLD) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self._lock = threading.Lock()
        self.state: str = "CLOSED"  # CLOSED | OPEN
        self.consecutive_failures: int = 0
        self.total_failures: int = 0
        self.last_error: str = ""
        self.opened_at: str = ""

    def allow_request(self) -> bool:
        with self._lock:
            return self.state == "CLOSED"

    def record_success(self) -> None:
        with self._lock:
            self.consecutive_failures = 0

    def record_failure(self, reason: str) -> bool:
        """记录一次失败；若触发熔断返回 True。"""
        with self._lock:
            self.consecutive_failures += 1
            self.total_failures += 1
            self.last_error = reason
            if self.consecutive_failures >= self.failure_threshold and self.state != "OPEN":
                self.state = "OPEN"
                self.opened_at = datetime.now().isoformat(timespec="seconds")
                logger.critical(
                    "🚨 异常熔断器已触发（OPEN）！连续失败 %d 次，最近原因：%s。已暂停所有微信操作，请检查客户端状态后手动复位。",
                    self.consecutive_failures,
                    reason,
                )
                return True
            return False

    def reset(self) -> None:
        with self._lock:
            self.state = "CLOSED"
            self.consecutive_failures = 0
            self.last_error = ""
            self.opened_at = ""
            logger.info("安全熔断器已人工复位为 CLOSED，恢复正常运行。")

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "state": self.state,
                "consecutive_failures": self.consecutive_failures,
                "failure_threshold": self.failure_threshold,
                "total_failures": self.total_failures,
                "last_error": self.last_error,
                "opened_at": self.opened_at,
            }


# ==================== 5. 带安全护栏的微信客户端包装器 ====================


class GuardedWeChatClient(BaseWeChatClient):
    """对底层微信客户端透明叠加：异常熔断 + 安静时段 + 分级速率配额与平缓间隔。"""

    def __init__(
        self,
        inner: BaseWeChatClient,
        *,
        rate_governor: RateGovernor | None = None,
        quiet_hours: QuietHoursGuard | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        admin_wx_name: str = "",
        allow_admin_during_quiet: bool = True,
    ) -> None:
        self.inner = inner
        self.rate_governor = rate_governor or RateGovernor()
        self.quiet_hours = quiet_hours or QuietHoursGuard()
        self.circuit_breaker = circuit_breaker or CircuitBreaker()
        self.admin_wx_name = admin_wx_name
        self.allow_admin_during_quiet = allow_admin_during_quiet

    def add_listen_chat(self, who: str) -> bool:
        if not self.circuit_breaker.allow_request():
            logger.warning("熔断器处于 OPEN 状态，跳过 add_listen_chat(%s)。", who)
            return False
        ok = self.inner.add_listen_chat(who)
        if ok:
            self.circuit_breaker.record_success()
        else:
            self.circuit_breaker.record_failure(f"add_listen_chat({who}) 失败")
        return ok

    def get_listen_messages(self) -> list[IncomingMessage]:
        if not self.circuit_breaker.allow_request():
            return []
        try:
            msgs = self.inner.get_listen_messages()
            self.circuit_breaker.record_success()
            return msgs
        except Exception as exc:  # noqa: BLE001
            self.circuit_breaker.record_failure(f"get_listen_messages 异常: {exc}")
            return []

    def get_offline_unreplied_messages(self, who: str) -> list[IncomingMessage]:
        if not self.circuit_breaker.allow_request():
            return []
        try:
            msgs = self.inner.get_offline_unreplied_messages(who)
            self.circuit_breaker.record_success()
            return msgs
        except Exception as exc:  # noqa: BLE001
            self.circuit_breaker.record_failure(f"get_offline_unreplied_messages({who}) 异常: {exc}")
            return []

    def _preflight_send(self, who: str, action_label: str) -> bool:
        if not self.circuit_breaker.allow_request():
            logger.warning("熔断器处于 OPEN 状态，已阻断 %s -> %s。", action_label, who)
            return False

        is_admin = bool(self.admin_wx_name and who == self.admin_wx_name)
        if self.quiet_hours.is_quiet_now() and not (is_admin and self.allow_admin_during_quiet):
            logger.info(
                "当前处于安静时段（%s~%s），已拦截主动外发 %s -> %s。",
                self.quiet_hours.start_str,
                self.quiet_hours.end_str,
                action_label,
                who,
            )
            return False

        allowed, reason = self.rate_governor.acquire_and_pace()
        if not allowed:
            logger.warning("触发外发速率保护，已阻止 %s -> %s：%s", action_label, who, reason)
            return False
        return True

    def send_text(
        self,
        who: str,
        text: str,
        at: list[str] | None = None,
    ) -> bool:
        if not self._preflight_send(who, "send_text"):
            return False
        ok = self.inner.send_text(who, text, at=at)
        if ok:
            self.circuit_breaker.record_success()
        else:
            self.circuit_breaker.record_failure(f"send_text({who}) 返回 False")
        return ok

    def send_files(
        self,
        who: str,
        filepaths: str | Path | list[str | Path],
    ) -> bool:
        if not self._preflight_send(who, "send_files"):
            return False
        ok = self.inner.send_files(who, filepaths)
        if ok:
            self.circuit_breaker.record_success()
        else:
            self.circuit_breaker.record_failure(f"send_files({who}) 返回 False")
        return ok

    def get_health_status(self) -> dict[str, Any]:
        return {
            "rate": self.rate_governor.get_snapshot(),
            "quiet_hours": self.quiet_hours.get_status(),
            "circuit_breaker": self.circuit_breaker.get_status(),
        }
