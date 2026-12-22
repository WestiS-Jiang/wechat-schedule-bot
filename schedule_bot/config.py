"""微信自动排班机器人核心配置。"""

from __future__ import annotations

import json
import os
from datetime import date, timedelta
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SCHEDULES_DIR = DATA_DIR / "schedules"
EXPORTS_DIR = DATA_DIR / "exports"
LOG_FILE = BASE_DIR / "bot.log"

ROSTER_FILE = DATA_DIR / "roster.json"
AVAILABILITY_FILE = DATA_DIR / "availability.json"
SETTINGS_FILE = DATA_DIR / "settings.json"

# 加载 .env（优先项目根目录，其次 schedule_bot 目录）
load_dotenv(BASE_DIR.parent / ".env")
load_dotenv(BASE_DIR / ".env")

# DeepSeek API 配置
DEEPSEEK_API_KEY: str = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL: str = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL: str = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
DEEPSEEK_TIMEOUT: float = float(os.getenv("DEEPSEEK_TIMEOUT", "30"))

# 微信管理员备注名（用于审核阀、指令维护、每日心跳）
ADMIN_WX_NAME: str = os.getenv("ADMIN_WX_NAME", "老板")

# 定时任务配置
REMINDER_WEEKDAY: str = os.getenv("REMINDER_WEEKDAY", "friday").lower()  # 默认周五群催报
REMINDER_TIME: str = os.getenv("REMINDER_TIME", "10:00")
FOLLOWUP_REMINDER_WEEKDAY: str = os.getenv("FOLLOWUP_REMINDER_WEEKDAY", "friday").lower()  # 未报班私聊追催
FOLLOWUP_REMINDER_TIME: str = os.getenv("FOLLOWUP_REMINDER_TIME", "18:00")
HEARTBEAT_TIME: str = os.getenv("HEARTBEAT_TIME", "09:00")
POLL_INTERVAL_SECONDS: float = float(os.getenv("POLL_INTERVAL_SECONDS", "2.0"))

# ==================== 通信通道与安全护栏配置（双轨并行） ====================

# 通信模式：wxauto（个人 PC 微信 + 安全护栏）或 wecom（企业微信官方合规 API，零封号风险）
TRANSPORT_MODE: str = os.getenv("TRANSPORT_MODE", "wxauto").strip().lower()

# 同人消息防抖合并窗口（20~25 秒，员工连发多条短消息自动拼成 1 条再处理）
DEBOUNCE_MIN_SECONDS: float = float(os.getenv("DEBOUNCE_MIN_SECONDS", "20.0"))
DEBOUNCE_MAX_SECONDS: float = float(os.getenv("DEBOUNCE_MAX_SECONDS", "25.0"))
DEBOUNCE_MAX_WAIT_SECONDS: float = float(os.getenv("DEBOUNCE_MAX_WAIT_SECONDS", "60.0"))

# 外发三级速率硬配额与平缓发信间隔
RATE_LIMIT_PER_MINUTE: int = int(os.getenv("RATE_LIMIT_PER_MINUTE", "6"))
RATE_LIMIT_PER_HOUR: int = int(os.getenv("RATE_LIMIT_PER_HOUR", "35"))
RATE_LIMIT_PER_DAY: int = int(os.getenv("RATE_LIMIT_PER_DAY", "120"))
SEND_INTERVAL_MIN_SECONDS: float = float(os.getenv("SEND_INTERVAL_MIN_SECONDS", "2.0"))
SEND_INTERVAL_MAX_SECONDS: float = float(os.getenv("SEND_INTERVAL_MAX_SECONDS", "4.5"))

# 夜间安静时段（此期间阻断主动群催报与私聊追催）
QUIET_HOURS_START: str = os.getenv("QUIET_HOURS_START", "23:00")
QUIET_HOURS_END: str = os.getenv("QUIET_HOURS_END", "07:30")

# 异常熔断器阈值（连续失败 N 次即熔断暂停，杜绝掉线死循环）
CIRCUIT_BREAKER_THRESHOLD: int = int(os.getenv("CIRCUIT_BREAKER_THRESHOLD", "3"))


def _parse_json_dict_env(env_key: str) -> dict[str, str]:
    raw = os.getenv(env_key, "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items()}
    except json.JSONDecodeError:
        pass
    return {}


# 企业微信（WeCom）官方合规通道配置
WECOM_CORP_ID: str = os.getenv("WECOM_CORP_ID", "")
WECOM_AGENT_ID: str = os.getenv("WECOM_AGENT_ID", "")
WECOM_SECRET: str = os.getenv("WECOM_SECRET", "")
WECOM_GROUP_WEBHOOKS: dict[str, str] = _parse_json_dict_env("WECOM_GROUP_WEBHOOKS")
WECOM_GROUP_CHATIDS: dict[str, str] = _parse_json_dict_env("WECOM_GROUP_CHATIDS")

# ==================== 启动模式与云端存储（Supabase 跨电脑漫游） ====================

# 启动模式：ondemand（按需启动，倒计时后自动执行排班任务）或 daemon（全天候云电脑待机）
STARTUP_MODE: str = os.getenv("STARTUP_MODE", "ondemand").strip().lower()
ONDEMAND_COUNTDOWN_SECONDS: int = int(os.getenv("ONDEMAND_COUNTDOWN_SECONDS", "60"))

# 存储后端：local（仅本地 JSON）或 supabase（本地缓存 + Supabase 云端自动同步）
STORAGE_BACKEND: str = os.getenv("STORAGE_BACKEND", "local").strip().lower()
SUPABASE_URL: str = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY: str = os.getenv("SUPABASE_KEY", "").strip()
SUPABASE_BOT_SECRET: str = os.getenv("SUPABASE_BOT_SECRET", "").strip()
SUPABASE_WORKSPACE_ID: str = os.getenv("SUPABASE_WORKSPACE_ID", "default").strip() or "default"

# 排班常量
DAYS_OF_WEEK: list[str] = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]

DAY_ZH_MAP: dict[str, str] = {
    "Monday": "周一",
    "Tuesday": "周二",
    "Wednesday": "周三",
    "Thursday": "周四",
    "Friday": "周五",
    "Saturday": "周六",
    "Sunday": "周日",
}

DEFAULT_SLOTS: list[str] = ["10am - 4pm", "4pm - 10pm"]
VACANT_LABEL: str = "TBD(空缺)"

# 员工非文本消息兜底提示
NON_TEXT_FALLBACK_REPLY: str = (
    "目前仅支持文字报班，请发送文字（例如：周一全天、周三晚班）。"
)

# 定时催报话术模板（群内会精准 @ 该门店活跃员工，严禁 @所有人）
REMINDER_MESSAGE_TEMPLATE: str = (
    "【{store_name} 排班催报 · {week_id}】请各位同事尽快私聊我发送该周可用时间"
    "（例如：周一全天、周三晚班；如与上周一致可直接回复“跟上周一样”）。谢谢配合！"
)

# 未响应员工专属私聊催报模板
PRIVATE_FOLLOWUP_TEMPLATE: str = (
    "【排班私聊提醒 · {week_id}】{display_name} 你好，检测到你尚未提交 {week_id} 周的可用时段，"
    "请尽快直接回复文字报班（例如：周一全天、周三晚班）。{prev_hint}"
)

# 每日心跳消息
HEARTBEAT_MESSAGE: str = "排班机器人运行正常"

# 首次上岗聊天配置向导（自动私聊发给指定管理员，零代码配置）
ONBOARDING_GUIDE_MESSAGE: str = (
    "👋 你好老板！你的【微信自动排班数字员工】已上线，以后全程通过聊天就能完成配置与排班，无需修改任何代码文件！\n\n"
    "📋 首次上岗 3 步快速配置（直接按下面示例回复我即可）：\n"
    "1️⃣ 绑定门店与微信群：\n"
    "   例如：「新增门店总店，对应群名是总店排班群，班次 10am - 4pm 和 4pm - 10pm」\n"
    "2️⃣ 告诉我群里谁是排班员工、谁是第一优先（支持一句话批量说）：\n"
    "   例如：「总店员工有 Rick（第一优先）、Holly、Kai、Lam，其中 Kai 也负责分店A」\n"
    "   💡 提示：名字请填你在电脑版微信里给他们的备注名，这样私聊监听和群内精准 @ 才不会出错。\n"
    "3️⃣（可选）设置每周催报与私聊提醒时间：\n"
    "   例如：「每周五10:00在群里催报，周五18:00私聊提醒没报班的人，每天09:00发心跳」\n\n"
    "🚀 日常常用指令：\n"
    "• 老板自己报班/代报（同一窗口直接说）：「我周一到周三全天都能上」或「帮小王报周四晚班」\n"
    "• 「查看当前配置」— 核对门店、花名册和报班进度\n"
    "• 「私聊催一下还没报班的人」— 单独提醒未响应员工\n"
    "• 「帮我生成排班表」— 先私聊发高清图和 Excel 给你审核\n"
    "• 「把总店周四早班换成 Lam」— 自然语言手动调班\n"
    "• 「确认发送」— 群发排班图并精准 @ 对应门店员工\n"
    "• 「开启下一周排班」— 归档本周并干净切入下一周\n\n"
    "现在可以直接发第 1 步或第 2 步给我开始配置 👇"
)


def get_current_week_id(target_date: date | None = None) -> str:
    """返回 ISO 周标识，例如 '2026-W52'。"""
    d = target_date or date.today()
    iso_year, iso_week, _ = d.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def parse_week_id(week_id: str) -> tuple[int, int]:
    """解析 ISO 周标识 'YYYY-Www' -> (year, week)。"""
    parts = week_id.strip().upper().split("-W")
    if len(parts) != 2:
        raise ValueError(f"无效的周标识: {week_id!r}，应形如 '2026-W52'")
    return int(parts[0]), int(parts[1])


def shift_week_id(week_id: str, delta_weeks: int) -> str:
    """按 ISO 周历安全加减周数（正确处理跨年 52/53 周边界）。"""
    year, week = parse_week_id(week_id)
    monday = date.fromisocalendar(year, week, 1) + timedelta(weeks=delta_weeks)
    iso_year, iso_week, _ = monday.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def next_week_id(week_id: str) -> str:
    return shift_week_id(week_id, 1)


def previous_week_id(week_id: str) -> str:
    return shift_week_id(week_id, -1)


def get_week_date_map(week_id: str) -> dict[str, date]:
    """返回指定 ISO 周内 Monday 到 Sunday 对应的公历 date 对象映射。"""
    year, week = parse_week_id(week_id)
    monday = date.fromisocalendar(year, week, 1)
    return {
        day_name: monday + timedelta(days=offset)
        for offset, day_name in enumerate(DAYS_OF_WEEK)
    }


def ensure_directories() -> None:
    """确保数据与导出目录存在。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SCHEDULES_DIR.mkdir(parents=True, exist_ok=True)
    EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
