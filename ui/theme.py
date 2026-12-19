"""
ui/theme.py
深色精緻版主題 token（純資料，不 import PyQt6，方便測試）

用法範例：
    from ui.theme import qss, TOKENS

    style = qss('''
        QPushButton {
            background: {ACCENT};
            color: {TEXT_PRIMARY};
            border-radius: {RADIUS_MD}px;
            padding: {SPACE_2}px {SPACE_4}px;
            font-size: {FONT_SM}px;
        }
        QPushButton:hover { background: {ACCENT_HOVER}; }
    ''')
    widget.setStyleSheet(style)

規則：
- 只有 `{TOKEN_NAME}`（全大寫、數字、底線）會被替換，QSS 原本的 `{ }` 區塊保持不動。
- 數值 token（字級、間距、圓角）以整數字串代入，單位 `px` 由使用者自行撰寫。
- 未知 token 名稱會 raise KeyError。
- 可用關鍵字參數臨時覆寫：qss(template, ACCENT="#ff0000")。
"""

import re

# 背景與表面
BG = "#0d1322"
SURFACE_1 = "#121a2e"
SURFACE_2 = "#172138"
SURFACE_3 = "#1f2a44"

# 邊框
BORDER = "#222d47"
BORDER_STRONG = "#2f3c5c"

# 文字
TEXT_PRIMARY = "#e8eefc"
TEXT_SECONDARY = "#a3b0cc"
TEXT_MUTED = "#6b7894"

# 主色
ACCENT = "#85b7eb"
ACCENT_HOVER = "#6aa3e0"
ACCENT_MUTED = "rgba(133,183,235,0.16)"
ACCENT_SOFT = "rgba(133,183,235,0.08)"
TEXT_ON_ACCENT = "#042c53"  # 天空藍底配深藍字

# 互動狀態疊色
HOVER = "rgba(255,255,255,0.04)"
PRESSED = "rgba(255,255,255,0.07)"
DANGER_MUTED = "rgba(244,63,94,0.14)"
OVERLAY = "rgba(0,0,0,0.45)"

# 語意色
DANGER = "#f43f5e"
DANGER_HOVER = "#e11d48"
TEXT_ON_DANGER = "#ffffff"
SUCCESS = "#3fb950"
WARNING = "#fbbf24"

# 行程等級色（與語意色脫鉤）：色條 / 色點用 PRIORITY，整格底色與文字用 BG / TEXT
PRIORITY = {"major": "#fb7185", "medium": "#fbbf24", "minor": "#2dd4bf"}
PRIORITY_BG = {"major": "rgba(251,113,133,0.18)", "medium": "rgba(251,191,36,0.16)",
               "minor": "rgba(45,212,191,0.18)"}
PRIORITY_BG_HOVER = {"major": "rgba(251,113,133,0.30)", "medium": "rgba(251,191,36,0.28)",
                     "minor": "rgba(45,212,191,0.30)"}
PRIORITY_TEXT = {"major": "#ffd1d8", "medium": "#ffe7a3", "minor": "#ccfbf1"}

# 字型
FONT_FAMILY = "'Segoe UI', 'Microsoft JhengHei UI', sans-serif"
FONT_FAMILIES = ("Segoe UI", "Microsoft JhengHei UI", "Microsoft JhengHei")  # 給 QFont.setFamilies 用（tuple 不進 TOKENS）
FONT_XS = 12
FONT_SM = 13
FONT_MD = 15
FONT_LG = 18
FONT_XL = 22
FONT_DISPLAY = 48  # 喝水頁倒數大字
WEIGHT_REGULAR = 400
WEIGHT_SEMIBOLD = 600

# 間距
SPACE_1 = 4
SPACE_2 = 8
SPACE_3 = 12
SPACE_4 = 16
SPACE_5 = 24
SPACE_6 = 32

# 圓角
RADIUS_SM = 6
RADIUS_MD = 10
RADIUS_LG = 14

# 版面固定尺寸（px）
NAV_WIDTH = 52
SIDE_PANEL_WIDTH = 300
WINDOW_W = 1180
WINDOW_H = 740
WINDOW_MIN_W = 960
WINDOW_MIN_H = 620
CONTROL_H = 32
ICON_SM = 16
ICON_MD = 20
NAV_BTN = 36
LEVEL_BAR = 3
TOAST_WIDTH = 340
DIALOG_WIDTH = 520
HOUR_HEIGHT = 48
TIME_GUTTER = 52
MONTH_CHIP_H = 20
SWITCH_W = 36
SETTINGS_MAX_W = 720
SETTINGS_CONTROL_W = 150
WEIGHT_MAX_W = 840  # 體重頁內容最大寬度
CHART_H = 240  # 體重趨勢圖高度
WEIGHT_ROW_H = 44  # 體重歷史列高
TODO_CHECK = 18  # 待辦圓形勾選鈕直徑
TODO_CHECK_HIT = 28  # 勾選鈕可點擊範圍
TODO_CHECK_STROKE = 2  # 勾選鈕外框線寬
TODO_ROW_MIN_H = 44  # 待辦列最小高度
CONFIRM_MIN_W = 372
APP_ICON = 32

# 行程等級
PRIORITY_LABEL = {"major": "大", "medium": "中", "minor": "小"}
PRIORITY_WINDOW_DAYS = {"major": 30, "medium": 7, "minor": 3}

_TOKEN_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

TOKENS = {
    _name: _value
    for _name, _value in list(globals().items())
    if _TOKEN_NAME_RE.match(_name) and isinstance(_value, (str, int))
}

_PLACEHOLDER_RE = re.compile(r"\{([A-Z][A-Z0-9_]*)\}")


def qss(template, **overrides):
    """將 QSS 範本中的 `{TOKEN_NAME}` 替換為 token 值；未知 token raise KeyError。"""
    values = {**TOKENS, **overrides}

    def _replace(match):
        name = match.group(1)
        if name not in values:
            raise KeyError(f"未知的主題 token: {name}")
        return str(values[name])

    return _PLACEHOLDER_RE.sub(_replace, template)
