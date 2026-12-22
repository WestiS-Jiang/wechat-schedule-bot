"""Supabase 云端存储同步客户端（支持跨电脑漫游记忆 + 断网本地降级）。

设计原则：
1. 仅使用 Python 标准库 urllib.request 访问 Supabase PostgREST HTTPS API，零额外重量级依赖。
2. 配合 RLS 安全策略，所有请求均携带 publishable key 与 workspace 专属请求头 x-bot-secret。
3. 本地 data/ 始终保留完整离线缓存；启动时自动从云端拉取最新状态，写入时本地原子落盘 + 云端同步，
   网络抖动或未配置 Supabase 时自动降级本地，绝不阻塞或崩溃主流程。
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .config import (
    DATA_DIR,
    STORAGE_BACKEND,
    SUPABASE_BOT_SECRET,
    SUPABASE_KEY,
    SUPABASE_URL,
    SUPABASE_WORKSPACE_ID,
    parse_week_id,
)

logger = logging.getLogger(__name__)


def _default_rest_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 12.0,
) -> Any:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8").strip()
        return json.loads(raw) if raw else None


class SupabaseCloudStore:
    """基于 Supabase PostgREST 的跨电脑云端同步存储层。"""

    def __init__(
        self,
        *,
        url: str = SUPABASE_URL,
        api_key: str = SUPABASE_KEY,
        bot_secret: str = SUPABASE_BOT_SECRET,
        workspace_id: str = SUPABASE_WORKSPACE_ID,
        http_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.url = (url or "").strip().rstrip("/")
        self.api_key = (api_key or "").strip()
        self.bot_secret = (bot_secret or "").strip()
        self.workspace_id = (workspace_id or "default").strip() or "default"
        self._http = http_fn or _default_rest_request

    @property
    def is_configured(self) -> bool:
        return bool(self.url and self.api_key and self.bot_secret)

    def _headers(self, *, upsert: bool = False) -> dict[str, str]:
        h = {
            "apikey": self.api_key,
            "x-bot-secret": self.bot_secret,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if upsert:
            h["Prefer"] = "resolution=merge-duplicates,return=representation"
        return h

    def _endpoint(self, table: str, params: dict[str, str] | None = None) -> str:
        base = f"{self.url}/rest/v1/{table}"
        if params:
            return f"{base}?{urllib.parse.urlencode(params)}"
        return base

    def ping(self) -> tuple[bool, str]:
        """检测云端 Supabase 连接与 RLS 鉴权是否可用。"""
        if not self.is_configured:
            return False, "未配置 SUPABASE_URL / SUPABASE_KEY / SUPABASE_BOT_SECRET"
        try:
            url = self._endpoint(
                "bot_config",
                {"workspace_id": f"eq.{self.workspace_id}", "select": "workspace_id,updated_at"},
            )
            self._http(url, method="GET", headers=self._headers())
            return True, f"Supabase 已连接 (workspace={self.workspace_id})"
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="ignore")[:200]
            return False, f"HTTP {exc.code}: {detail}"
        except Exception as exc:  # noqa: BLE001
            return False, f"连接异常: {exc}"

    # ==================== 写入同步 ====================

    def push_bot_config(
        self,
        *,
        roster: dict[str, Any] | None = None,
        settings: dict[str, Any] | None = None,
        active_week: str | None = None,
    ) -> bool:
        if not self.is_configured:
            return False
        try:
            # 读取现有行以支持局部字段更新不互相覆盖
            existing = self.fetch_bot_config() or {}
            payload = {
                "workspace_id": self.workspace_id,
                "roster": roster if roster is not None else existing.get("roster", {"stores": {}, "employees": []}),
                "settings": settings if settings is not None else existing.get("settings", {"onboarded": False}),
                "active_week": active_week if active_week is not None else existing.get("active_week", ""),
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            url = self._endpoint("bot_config", {"on_conflict": "workspace_id"})
            self._http(
                url,
                method="POST",
                headers=self._headers(upsert=True),
                body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("同步 bot_config 到 Supabase 失败（已保留本地缓存）: %s", exc)
            return False

    def push_weekly_availability(self, availability_data: dict[str, Any]) -> bool:
        if not self.is_configured:
            return False
        week_id = str(availability_data.get("week") or "").strip()
        if not week_id:
            return False
        try:
            payload = {
                "workspace_id": self.workspace_id,
                "week_id": week_id,
                "employees": availability_data.get("employees") or {},
                "private_reminded": availability_data.get("private_reminded") or {},
                "group_reminded_at": availability_data.get("group_reminded_at") or None,
                "processed_offline_hashes": availability_data.get("processed_offline_hashes") or {},
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            url = self._endpoint("weekly_availability", {"on_conflict": "workspace_id,week_id"})
            self._http(
                url,
                method="POST",
                headers=self._headers(upsert=True),
                body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("同步 weekly_availability(%s) 到 Supabase 失败: %s", week_id, exc)
            return False

    def push_schedule(self, schedule_data: dict[str, Any]) -> bool:
        if not self.is_configured:
            return False
        week_id = str(schedule_data.get("week") or "").strip()
        version = int(schedule_data.get("version") or 0)
        if not week_id or version <= 0:
            return False
        try:
            payload = {
                "workspace_id": self.workspace_id,
                "week_id": week_id,
                "version": version,
                "status": str(schedule_data.get("status") or "draft"),
                "payload": schedule_data,
                "created_at": schedule_data.get("created_at") or datetime.now().isoformat(timespec="seconds"),
            }
            url = self._endpoint("schedules", {"on_conflict": "workspace_id,week_id,version"})
            self._http(
                url,
                method="POST",
                headers=self._headers(upsert=True),
                body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("同步 schedules(%s v%d) 到 Supabase 失败: %s", week_id, version, exc)
            return False

    def push_rate_state(self, timestamps: list[float]) -> bool:
        if not self.is_configured:
            return False
        try:
            payload = {
                "workspace_id": self.workspace_id,
                "timestamps": timestamps,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            url = self._endpoint("rate_state", {"on_conflict": "workspace_id"})
            self._http(
                url,
                method="POST",
                headers=self._headers(upsert=True),
                body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("同步 rate_state 到 Supabase 失败: %s", exc)
            return False

    # ==================== 拉取同步（跨电脑漫游恢复） ====================

    def fetch_bot_config(self) -> dict[str, Any] | None:
        if not self.is_configured:
            return None
        url = self._endpoint(
            "bot_config",
            {"workspace_id": f"eq.{self.workspace_id}", "select": "*"},
        )
        rows = self._http(url, method="GET", headers=self._headers())
        if isinstance(rows, list) and rows:
            return rows[0]
        return None

    def fetch_all_weekly_availability(self) -> list[dict[str, Any]]:
        if not self.is_configured:
            return []
        url = self._endpoint(
            "weekly_availability",
            {"workspace_id": f"eq.{self.workspace_id}", "select": "*"},
        )
        rows = self._http(url, method="GET", headers=self._headers())
        return rows if isinstance(rows, list) else []

    def fetch_all_schedules(self) -> list[dict[str, Any]]:
        if not self.is_configured:
            return []
        url = self._endpoint(
            "schedules",
            {"workspace_id": f"eq.{self.workspace_id}", "select": "*"},
        )
        rows = self._http(url, method="GET", headers=self._headers())
        return rows if isinstance(rows, list) else []

    def fetch_rate_state(self) -> list[float] | None:
        if not self.is_configured:
            return None
        url = self._endpoint(
            "rate_state",
            {"workspace_id": f"eq.{self.workspace_id}", "select": "timestamps"},
        )
        rows = self._http(url, method="GET", headers=self._headers())
        if isinstance(rows, list) and rows:
            raw = rows[0].get("timestamps")
            if isinstance(raw, list):
                return [float(x) for x in raw if isinstance(x, (int, float))]
        return None

    def pull_all_to_local(self, data_dir: Path = DATA_DIR) -> dict[str, Any]:
        """启动时从 Supabase 拉取全部配置、每周报班、历史排班与速率配额到本地缓存目录。

        即使在一台全新的空白电脑上登录，也能一键完整恢复全部记忆，零重复配置。
        """
        summary: dict[str, Any] = {
            "synced": False,
            "has_cloud_config": False,
            "weeks_pulled": 0,
            "schedules_pulled": 0,
            "active_week": "",
            "error": "",
        }
        if not self.is_configured:
            summary["error"] = "Supabase 未配置"
            return summary

        from . import storage

        data_dir.mkdir(parents=True, exist_ok=True)
        schedules_dir = data_dir / "schedules"
        schedules_dir.mkdir(parents=True, exist_ok=True)

        try:
            cfg = self.fetch_bot_config()
            active_week = ""
            if cfg:
                summary["has_cloud_config"] = True
                roster = cfg.get("roster") or {"stores": {}, "employees": []}
                settings = cfg.get("settings") or {"onboarded": False}
                active_week = str(cfg.get("active_week") or "").strip()
                storage._atomic_write_json(data_dir / "roster.json", roster)
                storage._atomic_write_json(data_dir / "settings.json", settings)

            weekly_rows = self.fetch_all_weekly_availability()
            if weekly_rows:
                parsed_rows: list[tuple[tuple[int, int], str, dict[str, Any]]] = []
                for row in weekly_rows:
                    w = str(row.get("week_id") or "").strip()
                    if not w:
                        continue
                    local_payload = {
                        "week": w,
                        "updated_at": str(row.get("updated_at") or ""),
                        "employees": row.get("employees") or {},
                        "private_reminded": row.get("private_reminded") or {},
                        "group_reminded_at": row.get("group_reminded_at") or "",
                        "processed_offline_hashes": row.get("processed_offline_hashes") or {},
                    }
                    storage._atomic_write_json(data_dir / f"availability_{w}.json", local_payload)
                    try:
                        wt = parse_week_id(w)
                    except ValueError:
                        wt = (0, 0)
                    parsed_rows.append((wt, w, local_payload))
                summary["weeks_pulled"] = len(parsed_rows)

                # 确定当前活跃周快照写入 availability.json
                parsed_rows.sort(key=lambda item: item[0])
                chosen = None
                if active_week:
                    for _, w, pl in parsed_rows:
                        if w == active_week:
                            chosen = pl
                            break
                if chosen is None and parsed_rows:
                    chosen = parsed_rows[-1][2]
                    active_week = parsed_rows[-1][1]
                if chosen is not None:
                    storage._atomic_write_json(data_dir / "availability.json", chosen)

            sched_rows = self.fetch_all_schedules()
            for row in sched_rows:
                w = str(row.get("week_id") or "").strip()
                v = int(row.get("version") or 0)
                pl = row.get("payload")
                if w and v > 0 and isinstance(pl, dict):
                    pl["status"] = str(row.get("status") or pl.get("status") or "draft")
                    storage._atomic_write_json(schedules_dir / f"{w}_v{v}.json", pl)
                    summary["schedules_pulled"] += 1

            rate_ts = self.fetch_rate_state()
            if rate_ts is not None:
                storage._atomic_write_json(data_dir / "rate_state.json", {"timestamps": rate_ts})

            summary["active_week"] = active_week
            summary["synced"] = True
            logger.info(
                "已从 Supabase 同步云端状态到本地缓存: weeks=%d, schedules=%d, active_week=%s",
                summary["weeks_pulled"],
                summary["schedules_pulled"],
                active_week or "未定",
            )
            return summary
        except Exception as exc:  # noqa: BLE001
            summary["error"] = str(exc)
            logger.warning("从 Supabase 拉取云端状态失败，将回退本地缓存: %s", exc)
            return summary


def build_default_cloud_store() -> SupabaseCloudStore | None:
    """当 .env 启用了 STORAGE_BACKEND=supabase 且凭据齐全时返回云存储实例，否则返回 None。"""
    if STORAGE_BACKEND != "supabase":
        return None
    store = SupabaseCloudStore()
    return store if store.is_configured else None
