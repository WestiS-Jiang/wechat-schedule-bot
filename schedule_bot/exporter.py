"""Excel 样式复刻与高清 PNG 排班表导出模块。"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image, ImageDraw, ImageFont

from .config import DAYS_OF_WEEK, DEFAULT_SLOTS, EXPORTS_DIR, VACANT_LABEL

# ==================== 样式常量（严格对应 SPEC.md 5.4） ====================

HEADER_LABELS: tuple[str, ...] = ("Time Slot", *DAYS_OF_WEEK)

EXCEL_FONT_NAME = "Arial"
EXCEL_FONT_SIZE = 11
EXCEL_ROW_HEIGHT = 25
EXCEL_SLOT_COL_WIDTH = 16
EXCEL_DAY_COL_WIDTH = 15.5

HEX_HEADER_FILL = "FFFFFF"
HEX_SLOT_FILLS: tuple[str, ...] = ("B4C6E7", "F8CBAD")
HEX_BORDER_COLOR = "000000"

RGB_WHITE: tuple[int, int, int] = (255, 255, 255)
RGB_HEADER_FILL: tuple[int, int, int] = (255, 255, 255)
RGB_SLOT_FILLS: tuple[tuple[int, int, int], ...] = (
    (180, 198, 231),  # #B4C6E7 浅蓝（10am - 4pm）
    (248, 203, 173),  # #F8CBAD 浅橙（4pm - 10pm）
)
RGB_BORDER: tuple[int, int, int] = (0, 0, 0)
RGB_TEXT: tuple[int, int, int] = (0, 0, 0)
RGB_TITLE_TEXT: tuple[int, int, int] = (17, 24, 39)
RGB_VACANT_TEXT: tuple[int, int, int] = (185, 28, 28)  # #B91C1C 深红高亮空缺

# PNG 高清 2x 渲染尺寸参数
PNG_SCALE = 2
PNG_PADDING_X = 24 * PNG_SCALE
PNG_PADDING_Y = 24 * PNG_SCALE
PNG_TITLE_HEIGHT = 40 * PNG_SCALE
PNG_TITLE_GAP = 12 * PNG_SCALE
PNG_COL_WIDTH_SLOT = 132 * PNG_SCALE
PNG_COL_WIDTH_DAY = 112 * PNG_SCALE
PNG_ROW_HEIGHT = 38 * PNG_SCALE
PNG_BORDER_WIDTH = 1 * PNG_SCALE
PNG_FONT_SIZE_TITLE = 18 * PNG_SCALE
PNG_FONT_SIZE_HEADER = 13 * PNG_SCALE
PNG_FONT_SIZE_CELL = 13 * PNG_SCALE
PNG_MIN_FONT_SIZE = 9 * PNG_SCALE
PNG_DPI = (192, 192)

_WINDOWS_FONTS_DIR = Path(r"C:\Windows\Fonts")

_ASCII_FONT_CANDIDATES: dict[bool, tuple[Path, ...]] = {
    True: (
        _WINDOWS_FONTS_DIR / "arialbd.ttf",
        _WINDOWS_FONTS_DIR / "msyhbd.ttc",
        _WINDOWS_FONTS_DIR / "segoeuib.ttf",
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    ),
    False: (
        _WINDOWS_FONTS_DIR / "arial.ttf",
        _WINDOWS_FONTS_DIR / "msyh.ttc",
        _WINDOWS_FONTS_DIR / "segoeui.ttf",
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
    ),
}

_CJK_FONT_CANDIDATES: dict[bool, tuple[Path, ...]] = {
    True: (
        _WINDOWS_FONTS_DIR / "msyhbd.ttc",
        _WINDOWS_FONTS_DIR / "simhei.ttf",
        _WINDOWS_FONTS_DIR / "msyh.ttc",
        _WINDOWS_FONTS_DIR / "simsun.ttc",
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
        Path("/System/Library/Fonts/PingFang.ttc"),
    ),
    False: (
        _WINDOWS_FONTS_DIR / "msyh.ttc",
        _WINDOWS_FONTS_DIR / "simhei.ttf",
        _WINDOWS_FONTS_DIR / "simsun.ttc",
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
        Path("/System/Library/Fonts/PingFang.ttc"),
    ),
}

_INVALID_SHEET_CHARS_RE = re.compile(r"[\\/*?:\[\]]+")
_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


# ==================== 内部工具函数 ====================


def _sanitize_sheet_title(title: str) -> str:
    """清理 Excel 工作表名中的非法字符并限制在 31 字符以内。"""
    cleaned = _INVALID_SHEET_CHARS_RE.sub("_", str(title or "").strip())
    cleaned = cleaned.strip("'")[:31].strip()
    return cleaned or "Schedule"


def _sanitize_filename_part(value: str, fallback: str = "item") -> str:
    """清理文件名片段中的非法字符，保留中文及安全符号。"""
    cleaned = _INVALID_FILENAME_CHARS_RE.sub("_", str(value or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned or fallback


def _extract_slots_and_grid(
    store_schedule: dict[str, Any],
) -> tuple[list[str], dict[str, dict[str, str]]]:
    """从门店排班字典提取班次列表与按天索引的排班映射。

    同时兼容完整 store entry（含 'slots' 与 'schedule'）和直接传入的 schedule 字典。
    """
    if not isinstance(store_schedule, dict):
        return list(DEFAULT_SLOTS), {}

    if "schedule" in store_schedule and isinstance(store_schedule["schedule"], dict):
        grid: dict[str, dict[str, str]] = store_schedule["schedule"]
        raw_slots = store_schedule.get("slots")
        slots = [str(s) for s in raw_slots if str(s).strip()] if isinstance(raw_slots, list) else []
    else:
        grid = store_schedule  # type: ignore[assignment]
        slots = []

    if not slots:
        inferred: list[str] = []
        for day in DAYS_OF_WEEK:
            day_map = grid.get(day)
            if isinstance(day_map, dict):
                for slot in day_map:
                    slot_str = str(slot)
                    if slot_str not in inferred:
                        inferred.append(slot_str)
        slots = inferred or list(DEFAULT_SLOTS)

    return slots, grid


def _build_table_rows(store_schedule: dict[str, Any]) -> list[list[str]]:
    """构造完整的二维表格数据：第 0 行为表头，后续每行为一个班次。"""
    slots, grid = _extract_slots_and_grid(store_schedule)
    rows: list[list[str]] = [list(HEADER_LABELS)]
    for slot in slots:
        row: list[str] = [slot]
        for day in DAYS_OF_WEEK:
            day_map = grid.get(day, {})
            value = day_map.get(slot) if isinstance(day_map, dict) else None
            cell_text = str(value).strip() if value is not None and str(value).strip() else VACANT_LABEL
            row.append(cell_text)
        rows.append(row)
    return rows


def _is_vacant_text(text: str) -> bool:
    return text == VACANT_LABEL or VACANT_LABEL in text


@lru_cache(maxsize=64)
def _load_font(size: int, bold: bool = False, prefer_cjk: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """按文本字符集加载合适的 TrueType 字体，确保中英文均无乱码方块。"""
    candidates = _CJK_FONT_CANDIDATES[bold] if prefer_cjk else _ASCII_FONT_CANDIDATES[bold]
    for path in candidates:
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size=size, index=0)
            except OSError:
                continue

    # 兜底：交叉尝试另一组候选字体
    fallback_candidates = _ASCII_FONT_CANDIDATES[bold] if prefer_cjk else _CJK_FONT_CANDIDATES[bold]
    for path in fallback_candidates:
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size=size, index=0)
            except OSError:
                continue

    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _select_font_for_text(text: str, size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """纯 ASCII 使用 Arial 风格，含中文/非 ASCII 自动切换微软雅黑等 CJK 字体。"""
    needs_cjk = not text.isascii()
    return _load_font(size=size, bold=bold, prefer_cjk=needs_cjk)


def _fit_text_and_font(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    base_size: int,
    bold: bool = False,
) -> tuple[str, ImageFont.FreeTypeFont | ImageFont.ImageFont]:
    """在不超过单元格最大宽度的前提下自适应字号，极端超长文本优雅截断。"""
    for size in range(base_size, PNG_MIN_FONT_SIZE - 1, -2):
        font = _select_font_for_text(text, size=size, bold=bold)
        bbox = draw.textbbox((0, 0), text, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            return text, font

    font = _select_font_for_text(text, size=PNG_MIN_FONT_SIZE, bold=bold)
    trimmed = text
    while len(trimmed) > 1:
        candidate = f"{trimmed[:-1]}…"
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            return candidate, font
        trimmed = trimmed[:-1]
    return text, font


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int],
) -> None:
    """将文本精确水平与垂直居中绘制在给定矩形内。"""
    x0, y0, x1, y1 = box
    bbox = draw.textbbox((0, 0), text, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    tx = x0 + (x1 - x0 - text_w) / 2.0 - bbox[0]
    ty = y0 + (y1 - y0 - text_h) / 2.0 - bbox[1]
    draw.text((tx, ty), text, fill=fill, font=font)


# ==================== 公开导出 API ====================


def export_excel(
    store_schedule: dict[str, Any],
    output_path: Path,
    sheet_title: str = "Schedule",
) -> Path:
    """将单店排班表导出为指定样式的 Excel (.xlsx) 文件。"""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    rows = _build_table_rows(store_schedule)

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = _sanitize_sheet_title(sheet_title)

    header_font = Font(name=EXCEL_FONT_NAME, size=EXCEL_FONT_SIZE, bold=True)
    body_font = Font(name=EXCEL_FONT_NAME, size=EXCEL_FONT_SIZE, bold=False)
    center_align = Alignment(horizontal="center", vertical="center")
    thin_side = Side(border_style="thin", color=HEX_BORDER_COLOR)
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    header_fill = PatternFill(
        fill_type="solid",
        start_color=HEX_HEADER_FILL,
        end_color=HEX_HEADER_FILL,
    )
    slot_fills = [
        PatternFill(fill_type="solid", start_color=hex_color, end_color=hex_color)
        for hex_color in HEX_SLOT_FILLS
    ]

    for row_idx, row_values in enumerate(rows, start=1):
        is_header = row_idx == 1
        row_font = header_font if is_header else body_font
        row_fill = header_fill if is_header else slot_fills[(row_idx - 2) % len(slot_fills)]

        ws.row_dimensions[row_idx].height = EXCEL_ROW_HEIGHT
        for col_idx, value in enumerate(row_values, start=1):
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.font = row_font
            cell.alignment = center_align
            cell.border = cell_border
            cell.fill = row_fill

    # 列宽：A 列 16，B..H 列 15.5
    ws.column_dimensions["A"].width = EXCEL_SLOT_COL_WIDTH
    for col_idx in range(2, len(HEADER_LABELS) + 1):
        col_letter = get_column_letter(col_idx)
        ws.column_dimensions[col_letter].width = EXCEL_DAY_COL_WIDTH

    wb.save(out)
    return out


def export_png(
    store_schedule: dict[str, Any],
    output_path: Path,
    title: str | None = None,
) -> Path:
    """使用 Pillow 直接绘制与 Excel 样式一致的高清 PNG 排班表。"""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    rows = _build_table_rows(store_schedule)
    num_rows = len(rows)
    col_widths = [PNG_COL_WIDTH_SLOT] + [PNG_COL_WIDTH_DAY] * len(DAYS_OF_WEEK)

    table_width = sum(col_widths)
    table_height = num_rows * PNG_ROW_HEIGHT

    clean_title = title.strip() if isinstance(title, str) and title.strip() else None
    title_block_height = (PNG_TITLE_HEIGHT + PNG_TITLE_GAP) if clean_title else 0

    img_width = table_width + PNG_PADDING_X * 2
    img_height = table_height + title_block_height + PNG_PADDING_Y * 2

    image = Image.new("RGB", (img_width, img_height), RGB_WHITE)
    draw = ImageDraw.Draw(image)

    # 绘制顶部标题（如有）
    if clean_title:
        title_box = (
            PNG_PADDING_X,
            PNG_PADDING_Y,
            img_width - PNG_PADDING_X,
            PNG_PADDING_Y + PNG_TITLE_HEIGHT,
        )
        fitted_title, title_font = _fit_text_and_font(
            draw,
            clean_title,
            max_width=table_width,
            base_size=PNG_FONT_SIZE_TITLE,
            bold=True,
        )
        _draw_centered_text(draw, title_box, fitted_title, title_font, RGB_TITLE_TEXT)

    table_left = PNG_PADDING_X
    table_top = PNG_PADDING_Y + title_block_height

    # 计算每列与每行的边界坐标
    col_xs: list[int] = [table_left]
    for width in col_widths:
        col_xs.append(col_xs[-1] + width)
    row_ys: list[int] = [table_top + i * PNG_ROW_HEIGHT for i in range(num_rows + 1)]

    # 1. 填充单元格背景色并绘制居中文本
    for r_idx, row_values in enumerate(rows):
        is_header = r_idx == 0
        row_fill = RGB_HEADER_FILL if is_header else RGB_SLOT_FILLS[(r_idx - 1) % len(RGB_SLOT_FILLS)]
        y0, y1 = row_ys[r_idx], row_ys[r_idx + 1]

        for c_idx, cell_text in enumerate(row_values):
            x0, x1 = col_xs[c_idx], col_xs[c_idx + 1]
            draw.rectangle([x0, y0, x1, y1], fill=row_fill)

            is_vacant = (not is_header) and (c_idx > 0) and _is_vacant_text(cell_text)
            text_color = RGB_VACANT_TEXT if is_vacant else RGB_TEXT
            use_bold = is_header or is_vacant
            base_font_size = PNG_FONT_SIZE_HEADER if is_header else PNG_FONT_SIZE_CELL

            fitted_text, cell_font = _fit_text_and_font(
                draw,
                cell_text,
                max_width=(x1 - x0) - (16 * PNG_SCALE),
                base_size=base_font_size,
                bold=use_bold,
            )
            _draw_centered_text(draw, (x0, y0, x1, y1), fitted_text, cell_font, text_color)

    # 2. 绘制全框细黑网格线（2px 精确像素对齐）
    table_right = col_xs[-1]
    table_bottom = row_ys[-1]
    half_bw = PNG_BORDER_WIDTH // 2

    for x in col_xs:
        draw.rectangle(
            [x - half_bw, table_top - half_bw, x - half_bw + PNG_BORDER_WIDTH - 1, table_bottom - half_bw + PNG_BORDER_WIDTH - 1],
            fill=RGB_BORDER,
        )
    for y in row_ys:
        draw.rectangle(
            [table_left - half_bw, y - half_bw, table_right - half_bw + PNG_BORDER_WIDTH - 1, y - half_bw + PNG_BORDER_WIDTH - 1],
            fill=RGB_BORDER,
        )

    image.save(out, format="PNG", dpi=PNG_DPI)
    return out


def export_store_schedule(
    schedule_data: dict[str, Any],
    store_name: str,
    output_dir: Path = EXPORTS_DIR,
) -> tuple[Path, Path]:
    """导出指定门店的 Excel 与 PNG 排班表，返回 (xlsx_path, png_path)。"""
    stores = schedule_data.get("stores", {})
    if store_name not in stores:
        raise KeyError(f"排班数据中未找到门店: {store_name}")

    store_schedule = stores[store_name]
    week = _sanitize_filename_part(str(schedule_data.get("week") or "schedule"), fallback="schedule")
    version = schedule_data.get("version", 1)
    safe_store = _sanitize_filename_part(store_name, fallback="store")

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    stem = f"{week}_v{version}_{safe_store}"
    xlsx_path = out_dir / f"{stem}.xlsx"
    png_path = out_dir / f"{stem}.png"

    export_excel(store_schedule, xlsx_path, sheet_title=store_name)
    export_png(
        store_schedule,
        png_path,
        title=f"{store_name} 排班表 ({week} v{version})",
    )
    return xlsx_path, png_path


def export_all_stores(
    schedule_data: dict[str, Any],
    output_dir: Path = EXPORTS_DIR,
) -> dict[str, dict[str, Path]]:
    """导出排班结果中所有门店的 Excel 与 PNG 文件。"""
    stores = schedule_data.get("stores", {})
    results: dict[str, dict[str, Path]] = {}
    for store_name in stores:
        xlsx_path, png_path = export_store_schedule(
            schedule_data,
            store_name,
            output_dir=output_dir,
        )
        results[store_name] = {"xlsx": xlsx_path, "png": png_path}
    return results
