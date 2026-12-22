"""本地 JSON 数据持久化层（花名册、周可用时段、版本化排班结果）。"""

from __future__ import annotations

import json
import os
import re
import tempfile
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import (
    AVAILABILITY_FILE,
    DATA_DIR,
    DAYS_OF_WEEK,
    DEFAULT_SLOTS,
    ROSTER_FILE,
    SCHEDULES_DIR,
    SETTINGS_FILE,
    ensure_directories,
    get_current_week_id,
    parse_week_id,
    previous_week_id,
)

# 可选云端存储实例（仅同步指向生产 DATA_DIR / SCHEDULES_DIR 的写入，隔离单测与离线沙箱）
_CLOUD_STORE: Any = None


def set_cloud_store(store: Any | None) -> None:
    """挂载或卸载可选云端同步存储（如 SupabaseCloudStore）。"""
    global _CLOUD_STORE
    _CLOUD_STORE = store


def get_cloud_store() -> Any | None:
    return _CLOUD_STORE


def _should_sync_path(path: Path) -> bool:
    if _CLOUD_STORE is None:
        return False
    try:
        resolved = path.resolve()
        data_root = DATA_DIR.resolve()
        return resolved.parent == data_root or resolved.parent == SCHEDULES_DIR.resolve()
    except Exception:  # noqa: BLE001
        return False


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """以原子方式写入 UTF-8 JSON，防止进程异常退出导致文件损坏。"""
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


def _read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def empty_week_availability() -> dict[str, list[str]]:
    """返回一个空的一周可用时段字典。"""
    return {day: [] for day in DAYS_OF_WEEK}


def normalize_week_availability(
    raw: dict[str, Any] | None,
    valid_slots: list[str] | None = None,
) -> dict[str, list[str]]:
    """规范化员工一周可用时段：补齐 7 天，去重并按班次顺序排序。"""
    slots_order = valid_slots or DEFAULT_SLOTS
    slot_rank = {slot: idx for idx, slot in enumerate(slots_order)}
    result = empty_week_availability()
    if not isinstance(raw, dict):
        return result

    for day in DAYS_OF_WEEK:
        values = raw.get(day, [])
        if not isinstance(values, list):
            continue
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in values:
            if not isinstance(item, str):
                continue
            slot = item.strip()
            if valid_slots and slot not in valid_slots:
                continue
            if slot and slot not in seen:
                seen.add(slot)
                cleaned.append(slot)
        cleaned.sort(key=lambda s: slot_rank.get(s, 999))
        result[day] = cleaned
    return result


# ==================== 花名册管理 ====================


def load_roster(path: Path = ROSTER_FILE) -> dict[str, Any]:
    ensure_directories()
    if not path.exists():
        default_roster: dict[str, Any] = {"stores": {}, "employees": []}
        _atomic_write_json(path, default_roster)
        return default_roster
    return _read_json(path)


def save_roster(roster: dict[str, Any], path: Path = ROSTER_FILE) -> None:
    _atomic_write_json(path, roster)
    if _should_sync_path(path):
        _CLOUD_STORE.push_bot_config(roster=roster)


def get_store_slots(roster: dict[str, Any], store_name: str | None = None) -> list[str]:
    """返回指定门店或所有门店并集的班次列表。"""
    stores = roster.get("stores", {})
    if store_name and store_name in stores:
        return list(stores[store_name].get("slots", DEFAULT_SLOTS))

    merged: list[str] = []
    for cfg in stores.values():
        for slot in cfg.get("slots", DEFAULT_SLOTS):
            if slot not in merged:
                merged.append(slot)
    return merged or list(DEFAULT_SLOTS)


def get_active_employees(
    roster: dict[str, Any],
    store_name: str | None = None,
) -> list[dict[str, Any]]:
    """获取活跃员工列表；若指定 store_name 则仅返回属于该门店的活跃员工。"""
    employees = [emp for emp in roster.get("employees", []) if emp.get("active", True)]
    if store_name is not None:
        employees = [emp for emp in employees if store_name in emp.get("stores", [])]
    return employees


def find_employee_by_wx_name(roster: dict[str, Any], wx_name: str) -> dict[str, Any] | None:
    for emp in roster.get("employees", []):
        if emp.get("wx_name") == wx_name:
            return emp
    return None


def find_employee_by_name(roster: dict[str, Any], name: str) -> dict[str, Any] | None:
    """按 wx_name 或 display_name 查找员工（先精确匹配，再忽略大小写）。"""
    target = name.strip()
    for emp in roster.get("employees", []):
        if emp.get("wx_name") == target or emp.get("display_name") == target:
            return emp
    target_lower = target.lower()
    for emp in roster.get("employees", []):
        if (
            str(emp.get("wx_name", "")).lower() == target_lower
            or str(emp.get("display_name", "")).lower() == target_lower
        ):
            return emp
    return None


def add_employee_to_roster(
    roster: dict[str, Any],
    wx_name: str,
    display_name: str | None = None,
    stores: list[str] | None = None,
    priority: int = 2,
    active: bool = True,
    path: Path = ROSTER_FILE,
) -> tuple[dict[str, Any], bool]:
    """新增员工（若已存在则更新其信息）。返回 (employee_record, is_new)。"""
    valid_stores = list(roster.get("stores", {}).keys())
    target_stores = stores if stores else (valid_stores[:1] if valid_stores else [])
    if target_stores:
        unknown = [s for s in target_stores if s not in valid_stores]
        if unknown:
            raise ValueError(f"未知门店: {', '.join(unknown)}；当前可选门店: {', '.join(valid_stores)}")

    existing = find_employee_by_wx_name(roster, wx_name)
    if existing is not None:
        if display_name:
            existing["display_name"] = display_name
        if stores is not None:
            existing["stores"] = list(target_stores)
        existing["priority"] = int(priority)
        existing["active"] = bool(active)
        save_roster(roster, path=path)
        return existing, False

    record = {
        "wx_name": wx_name.strip(),
        "display_name": (display_name or wx_name).strip(),
        "stores": list(target_stores),
        "priority": int(priority),
        "active": bool(active),
    }
    roster.setdefault("employees", []).append(record)
    save_roster(roster, path=path)
    return record, True


def update_employee_in_roster(
    roster: dict[str, Any],
    name: str,
    *,
    active: bool | None = None,
    priority: int | None = None,
    stores: list[str] | None = None,
    display_name: str | None = None,
    path: Path = ROSTER_FILE,
) -> dict[str, Any]:
    """更新已有员工的状态、优先级、门店归属或显示名称。"""
    emp = find_employee_by_name(roster, name)
    if emp is None:
        raise KeyError(f"花名册中未找到员工: {name}")

    if stores is not None:
        valid_stores = list(roster.get("stores", {}).keys())
        unknown = [s for s in stores if s not in valid_stores]
        if unknown:
            raise ValueError(f"未知门店: {', '.join(unknown)}；当前可选门店: {', '.join(valid_stores)}")
        emp["stores"] = list(stores)
    if active is not None:
        emp["active"] = bool(active)
    if priority is not None:
        emp["priority"] = int(priority)
    if display_name is not None:
        emp["display_name"] = display_name.strip()

    save_roster(roster, path=path)
    return emp


def upsert_store_in_roster(
    roster: dict[str, Any],
    store_name: str,
    group_name: str,
    slots: list[str] | None = None,
    *,
    path: Path = ROSTER_FILE,
) -> tuple[dict[str, Any], bool]:
    """新增或更新门店与对应微信群名及班次配置。返回 (store_cfg, is_new)。"""
    clean_store = store_name.strip()
    clean_group = group_name.strip()
    if not clean_store or not clean_group:
        raise ValueError("门店名称与对应微信群名均不能为空。")

    stores = roster.setdefault("stores", {})
    is_new = clean_store not in stores
    existing_slots = stores.get(clean_store, {}).get("slots") if not is_new else None
    resolved_slots = (
        [s.strip() for s in slots if isinstance(s, str) and s.strip()]
        if slots
        else (list(existing_slots) if existing_slots else list(DEFAULT_SLOTS))
    )
    cfg = {
        "group_name": clean_group,
        "slots": resolved_slots or list(DEFAULT_SLOTS),
    }
    stores[clean_store] = cfg
    save_roster(roster, path=path)
    return cfg, is_new


def delete_store_from_roster(
    roster: dict[str, Any],
    store_name: str,
    *,
    path: Path = ROSTER_FILE,
) -> bool:
    """从花名册中删除指定门店，并同步清理员工名下对该门店的引用。"""
    clean_store = store_name.strip()
    stores = roster.get("stores", {})
    if clean_store not in stores:
        return False
    del stores[clean_store]
    for emp in roster.get("employees", []):
        emp_stores = emp.get("stores")
        if isinstance(emp_stores, list) and clean_store in emp_stores:
            emp["stores"] = [s for s in emp_stores if s != clean_store]
    save_roster(roster, path=path)
    return True


# ==================== 机器人动态设置（支持聊天修改定时与上岗状态） ====================


def load_bot_settings(path: Path = SETTINGS_FILE) -> dict[str, Any]:
    ensure_directories()
    if not path.exists():
        return {"onboarded": False}
    try:
        data = _read_json(path)
        return data if isinstance(data, dict) else {"onboarded": False}
    except Exception:  # noqa: BLE001
        return {"onboarded": False}


def save_bot_settings(settings: dict[str, Any], path: Path = SETTINGS_FILE) -> None:
    _atomic_write_json(path, settings)
    if _should_sync_path(path):
        _CLOUD_STORE.push_bot_config(settings=settings)


# ==================== 周可用时段管理（按周严格隔离 + 上周只读归档） ====================


_ARCHIVE_WEEK_PATTERN = re.compile(r"^availability_(?P<week>\d{4}-W\d{2})\.json$")


def has_any_availability(week_slots: dict[str, list[str]] | None) -> bool:
    """判断员工在一周内是否至少上报了 1 个可用班次。"""
    if not isinstance(week_slots, dict):
        return False
    return any(bool(week_slots.get(day)) for day in DAYS_OF_WEEK)


def load_availability(
    week_id: str | None = None,
    path: Path = AVAILABILITY_FILE,
) -> dict[str, Any]:
    """读取指定周可用时段。若跨周则自动归档旧周并初始化全新的空白周结构（绝不混入上周数据）。"""
    ensure_directories()
    target_week = week_id or get_current_week_id()
    if not path.exists():
        data = {
            "week": target_week,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "employees": {},
            "private_reminded": {},
            "group_reminded_at": "",
            "processed_offline_hashes": {},
        }
        _atomic_write_json(path, data)
        return data

    data = _read_json(path)
    data.setdefault("employees", {})
    data.setdefault("private_reminded", {})
    data.setdefault("group_reminded_at", "")
    data.setdefault("processed_offline_hashes", {})

    if week_id is not None and data.get("week") and data.get("week") != target_week:
        old_week = str(data["week"])
        archive_path = path.parent / f"availability_{old_week}.json"
        if data.get("employees"):
            _atomic_write_json(archive_path, data)
            if _should_sync_path(path):
                _CLOUD_STORE.push_weekly_availability(data)

        # 如果目标周本身存在历史归档，则恢复目标周自己的快照；否则初始化全新空白周
        target_archive = path.parent / f"availability_{target_week}.json"
        if target_archive.exists():
            data = _read_json(target_archive)
            data.setdefault("employees", {})
            data.setdefault("private_reminded", {})
            data.setdefault("group_reminded_at", "")
            data.setdefault("processed_offline_hashes", {})
        else:
            data = {
                "week": target_week,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
                "employees": {},
                "private_reminded": {},
                "group_reminded_at": "",
                "processed_offline_hashes": {},
            }
        _atomic_write_json(path, data)
        if _should_sync_path(path):
            _CLOUD_STORE.push_bot_config(active_week=target_week)
            _CLOUD_STORE.push_weekly_availability(data)
    return data


def archive_and_switch_week(
    new_week_id: str,
    path: Path = AVAILABILITY_FILE,
) -> tuple[str | None, dict[str, Any]]:
    """显式归档当前周并切换到目标新周，返回 (old_week_id, new_availability_data)。"""
    ensure_directories()
    old_week: str | None = None
    if path.exists():
        current = _read_json(path)
        old_week = str(current.get("week") or "") or None
        if old_week and old_week != new_week_id and current.get("employees"):
            archive_path = path.parent / f"availability_{old_week}.json"
            _atomic_write_json(archive_path, current)
    new_data = load_availability(week_id=new_week_id, path=path)
    return old_week, new_data


def load_archived_week_availability(
    target_week: str,
    path: Path = AVAILABILITY_FILE,
) -> dict[str, Any] | None:
    """只读加载某个历史周的归档文件（若不存在返回 None）。"""
    archive_path = path.parent / f"availability_{target_week}.json"
    if archive_path.exists():
        data = _read_json(archive_path)
        data.setdefault("employees", {})
        return data
    return None


def load_previous_week_availability(
    current_week_id: str,
    wx_name: str,
    *,
    valid_slots: list[str] | None = None,
    path: Path = AVAILABILITY_FILE,
) -> tuple[str | None, dict[str, list[str]]]:
    """只读查找该员工【严格早于当前周】的最近一次归档可用时段（优先上一自然周）。

    返回 (found_week_id, normalized_week_slots)；若无历史记录返回 (None, 空一周字典)。
    """
    try:
        prev_week = previous_week_id(current_week_id)
        cur_tuple = parse_week_id(current_week_id)
    except ValueError:
        return None, empty_week_availability()

    # 1. 优先精确查找上一自然周
    direct = load_archived_week_availability(prev_week, path=path)
    if direct is not None:
        slots = get_employee_availability(direct, wx_name, valid_slots=valid_slots)
        if has_any_availability(slots):
            return prev_week, slots

    # 2. 若上一自然周无归档，从严格早于当前周的历史归档中按周倒序回溯最近一周
    candidates: list[tuple[tuple[int, int], str, Path]] = []
    if path.parent.exists():
        for file_path in path.parent.glob("availability_*.json"):
            m = _ARCHIVE_WEEK_PATTERN.match(file_path.name)
            if not m:
                continue
            w = m.group("week")
            try:
                wt = parse_week_id(w)
            except ValueError:
                continue
            if wt < cur_tuple:
                candidates.append((wt, w, file_path))

    candidates.sort(key=lambda item: item[0], reverse=True)
    for _, w, fp in candidates:
        data = _read_json(fp)
        slots = get_employee_availability(data, wx_name, valid_slots=valid_slots)
        if has_any_availability(slots):
            return w, slots

    return None, empty_week_availability()


def save_availability(data: dict[str, Any], path: Path = AVAILABILITY_FILE) -> None:
    data.setdefault("employees", {})
    data.setdefault("private_reminded", {})
    data.setdefault("group_reminded_at", "")
    data.setdefault("processed_offline_hashes", {})
    data["updated_at"] = datetime.now().isoformat(timespec="seconds")
    _atomic_write_json(path, data)
    if _should_sync_path(path):
        _CLOUD_STORE.push_weekly_availability(data)
        if data.get("week"):
            _CLOUD_STORE.push_bot_config(active_week=str(data["week"]))


def is_group_reminded(availability_data: dict[str, Any]) -> bool:
    """判断当前周是否已经发送过群内排班催报（用于按需模式重启防重）。"""
    return bool(str(availability_data.get("group_reminded_at") or "").strip())


def mark_group_reminded(
    availability_data: dict[str, Any],
    path: Path = AVAILABILITY_FILE,
) -> str:
    """记录本周已发送群内催报的时间戳并同步云端。"""
    now_iso = datetime.now().isoformat(timespec="seconds")
    availability_data["group_reminded_at"] = now_iso
    save_availability(availability_data, path=path)
    return now_iso


def get_processed_offline_hash(availability_data: dict[str, Any], wx_name: str) -> str:
    return str((availability_data.get("processed_offline_hashes") or {}).get(wx_name) or "")


def set_processed_offline_hash(
    availability_data: dict[str, Any],
    wx_name: str,
    digest: str,
    path: Path = AVAILABILITY_FILE,
) -> None:
    hashes = availability_data.setdefault("processed_offline_hashes", {})
    hashes[wx_name] = digest
    save_availability(availability_data, path=path)


def get_employee_availability(
    availability_data: dict[str, Any],
    wx_name: str,
    valid_slots: list[str] | None = None,
) -> dict[str, list[str]]:
    raw = availability_data.get("employees", {}).get(wx_name)
    return normalize_week_availability(raw, valid_slots=valid_slots)


def set_employee_availability(
    availability_data: dict[str, Any],
    wx_name: str,
    week_slots: dict[str, Any],
    *,
    valid_slots: list[str] | None = None,
    path: Path = AVAILABILITY_FILE,
) -> dict[str, list[str]]:
    normalized = normalize_week_availability(week_slots, valid_slots=valid_slots)
    availability_data.setdefault("employees", {})[wx_name] = normalized
    save_availability(availability_data, path=path)
    return normalized


def get_unreported_employees(
    roster: dict[str, Any],
    availability_data: dict[str, Any],
) -> list[dict[str, Any]]:
    """返回所有活跃（active=true）且当前周尚未上报任何可用时段的员工列表。"""
    unreported: list[dict[str, Any]] = []
    for emp in get_active_employees(roster):
        wx_name = str(emp.get("wx_name") or "").strip()
        if not wx_name:
            continue
        slots = get_employee_availability(availability_data, wx_name)
        if not has_any_availability(slots):
            unreported.append(emp)
    return unreported


def mark_private_reminded(
    availability_data: dict[str, Any],
    wx_names: list[str],
    path: Path = AVAILABILITY_FILE,
) -> None:
    """记录本周已发送私聊追催的员工时间戳，防止同一周重复轰炸。"""
    reminded = availability_data.setdefault("private_reminded", {})
    now_iso = datetime.now().isoformat(timespec="seconds")
    for name in wx_names:
        reminded[name] = now_iso
    save_availability(availability_data, path=path)


# ==================== 版本化排班管理 ====================


_VERSION_PATTERN = re.compile(r"^(?P<week>.+)_v(?P<ver>\d+)\.json$")


def list_schedule_versions(
    week_id: str,
    schedules_dir: Path = SCHEDULES_DIR,
) -> list[tuple[int, Path]]:
    """列出指定周的所有版本化排班文件，按版本号升序排列。"""
    if not schedules_dir.exists():
        return []
    versions: list[tuple[int, Path]] = []
    for file_path in schedules_dir.glob(f"{week_id}_v*.json"):
        match = _VERSION_PATTERN.match(file_path.name)
        if match and match.group("week") == week_id:
            versions.append((int(match.group("ver")), file_path))
    versions.sort(key=lambda pair: pair[0])
    return versions


def save_schedule_version(
    schedule_data: dict[str, Any],
    schedules_dir: Path = SCHEDULES_DIR,
) -> tuple[int, Path]:
    """自动递增版本号并持久化排班结果，例如 2026-W52_v1.json。"""
    schedules_dir.mkdir(parents=True, exist_ok=True)
    week_id = schedule_data.get("week") or get_current_week_id()
    existing = list_schedule_versions(week_id, schedules_dir=schedules_dir)
    next_version = (existing[-1][0] + 1) if existing else 1

    payload = deepcopy(schedule_data)
    payload["week"] = week_id
    payload["version"] = next_version
    payload["created_at"] = datetime.now().isoformat(timespec="seconds")

    out_path = schedules_dir / f"{week_id}_v{next_version}.json"
    _atomic_write_json(out_path, payload)
    if _should_sync_path(out_path):
        _CLOUD_STORE.push_schedule(payload)
    return next_version, out_path


def update_schedule_file(
    schedule_data: dict[str, Any],
    path: Path,
) -> None:
    """原子更新已有排班版本文件（如标记 published）并同步云端。"""
    _atomic_write_json(path, schedule_data)
    if _should_sync_path(path):
        _CLOUD_STORE.push_schedule(schedule_data)


def load_latest_schedule(
    week_id: str | None = None,
    schedules_dir: Path = SCHEDULES_DIR,
) -> tuple[dict[str, Any] | None, Path | None]:
    """加载指定周（或当前周）最新版本的排班结果。"""
    target_week = week_id or get_current_week_id()
    versions = list_schedule_versions(target_week, schedules_dir=schedules_dir)
    if not versions:
        return None, None
    _, latest_path = versions[-1]
    return _read_json(latest_path), latest_path
