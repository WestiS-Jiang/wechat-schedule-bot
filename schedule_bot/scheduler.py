"""确定性两阶段排班引擎与多店全局时间锁。

核心规则（对应 SPEC.md 5.3）：
1. 维护跨店全局时间锁 ``global_busy_slots``，存储 ``(display_name, day, slot)``，
   确保同一员工在同一时间段不会被排到两家门店。
2. 第一阶段（``priority == 1``）：只要符合门店归属且处于活跃状态的员工报了该时段且未冲突，
   无条件锁定该班次（不受连班或均分限制）。
3. 第二阶段（``priority > 1``，如普通员工 ``priority == 2``）：跳过第一阶段已锁定班次，
   按 ``(当天是否已排班, 本周跨店总已排班次数, 花名册顺序)`` 升序选出最优候选人。
4. 无人可排的班次统一标记为 ``TBD(空缺)``，并记录在对应门店的 ``vacancies`` 列表中。
"""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from typing import Any

from .config import (
    DAYS_OF_WEEK,
    DAY_ZH_MAP,
    DEFAULT_SLOTS,
    VACANT_LABEL,
    get_current_week_id,
)
from .storage import find_employee_by_name, get_active_employees

# 星期别名映射（支持英文全称、缩写、中文常见说法）
_DAY_ALIAS_MAP: dict[str, str] = {}
for _en_day in DAYS_OF_WEEK:
    _DAY_ALIAS_MAP[_en_day.lower()] = _en_day

_DAY_ALIAS_MAP.update(
    {
        "mon": "Monday",
        "tue": "Tuesday",
        "tues": "Tuesday",
        "wed": "Wednesday",
        "thu": "Thursday",
        "thur": "Thursday",
        "thurs": "Thursday",
        "fri": "Friday",
        "sat": "Saturday",
        "sun": "Sunday",
        "周一": "Monday",
        "周二": "Tuesday",
        "周三": "Wednesday",
        "周四": "Thursday",
        "周五": "Friday",
        "周六": "Saturday",
        "周日": "Sunday",
        "周天": "Sunday",
        "星期一": "Monday",
        "星期二": "Tuesday",
        "星期三": "Wednesday",
        "星期四": "Thursday",
        "星期五": "Friday",
        "星期六": "Saturday",
        "星期日": "Sunday",
        "星期天": "Sunday",
        "礼拜一": "Monday",
        "礼拜二": "Tuesday",
        "礼拜三": "Wednesday",
        "礼拜四": "Thursday",
        "礼拜五": "Friday",
        "礼拜六": "Saturday",
        "礼拜日": "Sunday",
        "礼拜天": "Sunday",
    }
)

# 班次别称（映射到门店第 1 / 第 2 班次）
_MORNING_SLOT_ALIASES: set[str] = {
    "早班",
    "早",
    "上午",
    "上午班",
    "白班",
    "第一班",
    "morning",
    "am",
}
_EVENING_SLOT_ALIASES: set[str] = {
    "晚班",
    "晚",
    "下午",
    "下午班",
    "夜班",
    "第二班",
    "evening",
    "pm",
}

# 视为置空/空缺的输入值（小写比较）
_VACANT_ALIASES: set[str] = {
    "",
    VACANT_LABEL.lower(),
    "tbd",
    "tbd（空缺）",
    "空缺",
    "置空",
    "清空",
    "无",
    "none",
    "null",
}


def _normalize_day(day: str) -> str:
    """将中英文星期名称规范化为 DAYS_OF_WEEK 中的英文标准键。"""
    if not isinstance(day, str):
        raise ValueError(f"无效的星期参数: {day!r}")
    key = day.strip().lower()
    if key in _DAY_ALIAS_MAP:
        return _DAY_ALIAS_MAP[key]
    raise ValueError(f"无法识别的星期: {day!r}；可选值如 Monday~Sunday 或 周一~周日")


def _compact_slot(text: str) -> str:
    return "".join(text.lower().split())


def _normalize_slot(slot: str, store_slots: list[str]) -> str:
    """将精确班次名或常见别称（早班/晚班等）解析为门店标准班次字符串。"""
    if not isinstance(slot, str):
        raise ValueError(f"无效的班次参数: {slot!r}")
    raw = slot.strip()
    if not raw:
        raise ValueError(f"班次不能为空；该门店可选班次: {', '.join(store_slots)}")

    # 1. 精确匹配
    if raw in store_slots:
        return raw

    # 2. 忽略大小写与空白差异匹配（如 "10am-4pm" -> "10am - 4pm"）
    compact_raw = _compact_slot(raw)
    for candidate in store_slots:
        if _compact_slot(candidate) == compact_raw:
            return candidate

    # 3. 常见中英文别称匹配
    lower_raw = raw.lower()
    if lower_raw in _MORNING_SLOT_ALIASES and len(store_slots) >= 1:
        return store_slots[0]
    if lower_raw in _EVENING_SLOT_ALIASES and len(store_slots) >= 2:
        return store_slots[1]

    raise ValueError(f"无法识别的班次: {slot!r}；该门店可选班次: {', '.join(store_slots)}")


def _extract_employee_availability(
    availability_data: dict[str, Any] | None,
    emp: dict[str, Any],
) -> dict[str, set[str]]:
    """从 availability_data 中提取指定员工的可用时段集合。

    查找顺序：优先按 ``wx_name`` 查找，若不存在则回退到 ``display_name``。
    同时兼容带 ``"employees"`` 外层包装的完整结构和直接的 ``{name: {day: [slots]}}`` 映射。
    """
    if not isinstance(availability_data, dict):
        return {}

    if "employees" in availability_data and isinstance(availability_data["employees"], dict):
        emp_map = availability_data["employees"]
    else:
        emp_map = availability_data

    wx_name = str(emp.get("wx_name", "")).strip()
    display_name = str(emp.get("display_name") or wx_name).strip()

    raw_week: Any = None
    if wx_name and wx_name in emp_map and isinstance(emp_map[wx_name], dict):
        raw_week = emp_map[wx_name]
    elif display_name and display_name in emp_map and isinstance(emp_map[display_name], dict):
        raw_week = emp_map[display_name]

    if not isinstance(raw_week, dict):
        return {}

    parsed: dict[str, set[str]] = {}
    for raw_day, raw_slots in raw_week.items():
        try:
            norm_day = _normalize_day(str(raw_day))
        except ValueError:
            continue
        if not isinstance(raw_slots, (list, tuple, set)):
            continue
        day_slots = parsed.setdefault(norm_day, set())
        for item in raw_slots:
            if isinstance(item, str):
                cleaned = item.strip()
                if cleaned:
                    day_slots.add(cleaned)
    return parsed


def _slot_is_available(day_slots: set[str], target_slot: str) -> bool:
    """判断某天已报时段集合是否包含目标班次（兼容空白与大小写差异）。"""
    if target_slot in day_slots:
        return True
    target_compact = _compact_slot(target_slot)
    return any(_compact_slot(s) == target_compact for s in day_slots)


def _recompute_vacancies_and_stats(
    schedule_data: dict[str, Any],
    *,
    roster: dict[str, Any] | None = None,
) -> None:
    """重新计算各门店空缺列表与全店员工班次统计。"""
    stats: dict[str, int] = {}
    if roster is not None:
        for emp in get_active_employees(roster):
            name = str(emp.get("display_name") or emp.get("wx_name", "")).strip()
            if name:
                stats[name] = 0

    stores = schedule_data.get("stores", {})
    for store_obj in stores.values():
        slots = list(store_obj.get("slots") or DEFAULT_SLOTS)
        store_sched = store_obj.setdefault("schedule", {})
        vacancies: list[dict[str, str]] = []

        for day in DAYS_OF_WEEK:
            day_map = store_sched.setdefault(day, {})
            for slot in slots:
                assignee = day_map.get(slot)
                if not assignee or assignee == VACANT_LABEL:
                    day_map[slot] = VACANT_LABEL
                    vacancies.append({"day": day, "slot": slot})
                else:
                    stats[assignee] = stats.get(assignee, 0) + 1

        store_obj["vacancies"] = vacancies

    schedule_data["stats"] = stats


def generate_schedule(
    roster: dict[str, Any],
    availability_data: dict[str, Any],
    week_id: str | None = None,
) -> dict[str, Any]:
    """根据花名册和员工可用时段执行确定性两阶段多店排班。

    Parameters
    ----------
    roster:
        花名册字典（包含 ``stores`` 与 ``employees``）。
    availability_data:
        周可用时段数据（支持标准 ``{"week": ..., "employees": {...}}`` 或纯 ``{name: {day: [slots]}}``）。
    week_id:
        可选 ISO 周标识；缺省时回退到 ``availability_data["week"]`` 或当前周。
    """
    resolved_week = (
        week_id
        or (availability_data.get("week") if isinstance(availability_data, dict) else None)
        or get_current_week_id()
    )

    stores_cfg: dict[str, Any] = roster.get("stores", {})

    # 仅保留 active == True 的员工，同时保留其在花名册中的原始顺序索引以保证完全确定性
    active_employees: list[tuple[int, dict[str, Any]]] = [
        (idx, emp)
        for idx, emp in enumerate(roster.get("employees", []))
        if bool(emp.get("active", True))
    ]

    avail_by_idx: dict[int, dict[str, set[str]]] = {
        idx: _extract_employee_availability(availability_data, emp)
        for idx, emp in active_employees
    }

    # 多店全局时间锁：(display_name, day, slot)
    global_busy_slots: set[tuple[str, str, str]] = set()
    # 跨店每日班次计数与每周总班次计数
    daily_counts: dict[tuple[str, str], int] = defaultdict(int)
    weekly_counts: dict[str, int] = {}
    for _, emp in active_employees:
        display_name = str(emp.get("display_name") or emp.get("wx_name", "")).strip()
        if display_name:
            weekly_counts.setdefault(display_name, 0)

    # 初始化各门店排班网格
    stores_result: dict[str, dict[str, Any]] = {}
    for store_name, cfg in stores_cfg.items():
        slots = list(cfg.get("slots") or DEFAULT_SLOTS)
        stores_result[store_name] = {
            "group_name": cfg.get("group_name", ""),
            "slots": slots,
            "schedule": {day: {slot: None for slot in slots} for day in DAYS_OF_WEEK},
            "vacancies": [],
        }

    # ==================== 第一阶段：无条件锁定 priority == 1 ====================
    for store_name, store_obj in stores_result.items():
        stage1_emps = [
            (idx, emp)
            for idx, emp in active_employees
            if store_name in emp.get("stores", []) and int(emp.get("priority", 2)) == 1
        ]
        for day in DAYS_OF_WEEK:
            for slot in store_obj["slots"]:
                for idx, emp in stage1_emps:
                    display_name = str(emp.get("display_name") or emp.get("wx_name", "")).strip()
                    day_slots = avail_by_idx[idx].get(day, set())
                    if (
                        _slot_is_available(day_slots, slot)
                        and (display_name, day, slot) not in global_busy_slots
                    ):
                        store_obj["schedule"][day][slot] = display_name
                        global_busy_slots.add((display_name, day, slot))
                        daily_counts[(display_name, day)] += 1
                        weekly_counts[display_name] = weekly_counts.get(display_name, 0) + 1
                        break

    # ==================== 第二阶段：普通员工防连班 + 跨店均分 ====================
    for store_name, store_obj in stores_result.items():
        stage2_emps = [
            (idx, emp)
            for idx, emp in active_employees
            if store_name in emp.get("stores", []) and int(emp.get("priority", 2)) > 1
        ]
        for day in DAYS_OF_WEEK:
            for slot in store_obj["slots"]:
                if store_obj["schedule"][day][slot] is not None:
                    continue

                candidates: list[tuple[int, int, int, str]] = []
                for idx, emp in stage2_emps:
                    display_name = str(emp.get("display_name") or emp.get("wx_name", "")).strip()
                    day_slots = avail_by_idx[idx].get(day, set())
                    if (
                        _slot_is_available(day_slots, slot)
                        and (display_name, day, slot) not in global_busy_slots
                    ):
                        worked_today = 1 if daily_counts[(display_name, day)] > 0 else 0
                        total_shifts = weekly_counts.get(display_name, 0)
                        candidates.append((worked_today, total_shifts, idx, display_name))

                if candidates:
                    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
                    chosen_name = candidates[0][3]
                    store_obj["schedule"][day][slot] = chosen_name
                    global_busy_slots.add((chosen_name, day, slot))
                    daily_counts[(chosen_name, day)] += 1
                    weekly_counts[chosen_name] = weekly_counts.get(chosen_name, 0) + 1

    # ==================== 空缺填充与统计汇总 ====================
    result: dict[str, Any] = {
        "week": resolved_week,
        "version": 0,
        "status": "draft",
        "stores": stores_result,
        "stats": dict(weekly_counts),
    }
    _recompute_vacancies_and_stats(result, roster=roster)
    return result


def update_shift(
    schedule_data: dict[str, Any],
    store_name: str,
    day: str,
    slot: str,
    employee_name: str,
    roster: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """手动微调指定门店与班次的排班人员。

    返回 ``(updated_schedule_copy, warnings)``，不会原地修改传入的 ``schedule_data``。
    支持中英文星期（如 ``"周四"`` / ``"Thursday"``）、班次别称（如 ``"早班"`` / ``"晚班"``），
    以及 ``TBD(空缺)`` / ``"空缺"`` / ``""`` 置空班次。
    若目标员工已在同一时段的另一门店排班，将在 ``warnings`` 中附加中文跨店撞班警告。
    """
    updated = deepcopy(schedule_data)
    stores: dict[str, Any] = updated.get("stores", {})

    resolved_store = store_name if store_name in stores else store_name.strip()
    if resolved_store not in stores:
        available = ", ".join(stores.keys()) or "(无)"
        raise ValueError(f"排班表中未找到门店: {store_name!r}；可选门店: {available}")

    store_obj = stores[resolved_store]
    store_slots = list(store_obj.get("slots") or DEFAULT_SLOTS)

    norm_day = _normalize_day(day)
    norm_slot = _normalize_slot(slot, store_slots)

    raw_emp = (employee_name or "").strip()
    if raw_emp.lower() in _VACANT_ALIASES:
        target_name = VACANT_LABEL
    elif roster is not None:
        matched = find_employee_by_name(roster, raw_emp)
        if matched is not None:
            target_name = str(matched.get("display_name") or matched.get("wx_name") or raw_emp).strip()
        else:
            target_name = raw_emp
    else:
        target_name = raw_emp

    store_obj.setdefault("schedule", {}).setdefault(norm_day, {})[norm_slot] = target_name

    # 检查跨店撞班冲突
    warnings: list[str] = []
    if target_name != VACANT_LABEL:
        day_zh = DAY_ZH_MAP.get(norm_day, norm_day)
        for other_store, other_obj in stores.items():
            if other_store == resolved_store:
                continue
            other_assigned = other_obj.get("schedule", {}).get(norm_day, {}).get(norm_slot)
            if other_assigned == target_name:
                warnings.append(
                    f"跨店撞班警告：{target_name} 在 {day_zh}({norm_day}) {norm_slot} "
                    f"已被排在「{other_store}」，与「{resolved_store}」存在时间冲突！"
                )

    _recompute_vacancies_and_stats(updated, roster=roster)
    return updated, warnings


def format_schedule_summary(schedule_data: dict[str, Any]) -> str:
    """生成给管理员审核预览的简洁中文排班摘要。

    重点突出所有 ``TBD(空缺)`` 班次（门店、中文星期、时段），并列出每位员工本周班次统计。
    """
    week = schedule_data.get("week") or get_current_week_id()
    version = schedule_data.get("version", 0)
    stores: dict[str, Any] = schedule_data.get("stores", {})

    lines: list[str] = [f"📅 排班预览（{week} · v{version}）"]

    # 收集所有空缺班次与各门店排班概览
    all_vacancies: list[tuple[str, str, str]] = []
    store_summaries: list[str] = []

    for store_name, store_obj in stores.items():
        slots = list(store_obj.get("slots") or DEFAULT_SLOTS)
        sched = store_obj.get("schedule", {})
        total_slots = len(DAYS_OF_WEEK) * len(slots)

        vacancies = store_obj.get("vacancies")
        if vacancies is None:
            vacancies = []
            for day in DAYS_OF_WEEK:
                for slot in slots:
                    assignee = sched.get(day, {}).get(slot, VACANT_LABEL)
                    if not assignee or assignee == VACANT_LABEL:
                        vacancies.append({"day": day, "slot": slot})

        for vac in vacancies:
            all_vacancies.append((store_name, vac["day"], vac["slot"]))

        vacant_count = len(vacancies)
        filled_count = max(0, total_slots - vacant_count)
        store_summaries.append(
            f"  - 【{store_name}】已排 {filled_count}/{total_slots} 班（空缺 {vacant_count}）"
        )

    lines.append("")
    if all_vacancies:
        lines.append(f"⚠️ 重点提示：共有 {len(all_vacancies)} 个 {VACANT_LABEL} 班次需要处理：")
        for store_name, day, slot in all_vacancies:
            day_zh = DAY_ZH_MAP.get(day, day)
            lines.append(f"  - 【{store_name}】{day_zh} {slot}：{VACANT_LABEL}")
    else:
        lines.append("✅ 所有门店班次均已排满，无空缺！")

    if store_summaries:
        lines.append("")
        lines.append("🏪 门店排班概览：")
        lines.extend(store_summaries)

    # 员工班次统计
    stats: dict[str, int] = dict(schedule_data.get("stats", {}))
    if not stats and stores:
        for store_obj in stores.values():
            slots = list(store_obj.get("slots") or DEFAULT_SLOTS)
            sched = store_obj.get("schedule", {})
            for day in DAYS_OF_WEEK:
                for slot in slots:
                    assignee = sched.get(day, {}).get(slot)
                    if assignee and assignee != VACANT_LABEL:
                        stats[assignee] = stats.get(assignee, 0) + 1

    lines.append("")
    lines.append("👥 员工本周班次统计：")
    if stats:
        for emp_name, count in sorted(stats.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"  - {emp_name}：{count} 班")
    else:
        lines.append("  - 暂无已排班员工")

    lines.append("")
    lines.append("如需微调请直接发送修改指令；确认无误后回复「确认发送」即可群发通知。")
    return "\n".join(lines)
