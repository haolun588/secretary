"""
ui/weight_chart.py
體重趨勢折線圖（QPainter 自繪）。

- X 軸依真實時間比例；Y 軸為自動「好看」刻度，淡色水平格線與左側標籤，底部標首尾日期。
- 處理 0 筆（提示文字）、1 筆（置中一點）、全部同值（上下留白）、點很多（只畫線與最新點，避免糊成一團）。
- 滑鼠移上去顯示最近一點的日期時間與數值；點位計算（layout_points）是純幾何，可直接測試。
"""

import math
from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QSizePolicy, QWidget

from ui import theme
from ui.styles import make_font, qcolor

EMPTY_TEXT = "這段期間沒有紀錄"
DOT_MIN_SPACING = theme.SPACE_3  # 相鄰點間距小於此值就不畫每個圓點
HOVER_RADIUS = theme.SPACE_4 + theme.SPACE_1  # 滑鼠距離點多近才算「指到」

_TICK_STEPS = (0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10, 20, 25, 50)


def nice_axis(lo, hi, target_ticks=4):
    """回傳 (軸下限, 軸上限, 刻度清單)。lo == hi 時上下各留 1 公斤。"""
    if hi - lo < 1e-9:
        lo, hi = lo - 1.0, hi + 1.0
    span = hi - lo
    raw_step = span / max(1, target_ticks)
    step = next((s for s in _TICK_STEPS if s >= raw_step), _TICK_STEPS[-1])
    axis_lo = math.floor(lo / step + 1e-9) * step
    axis_hi = math.ceil(hi / step - 1e-9) * step
    if axis_hi - axis_lo < step:
        axis_hi = axis_lo + step
    ticks = []
    n = int(round((axis_hi - axis_lo) / step))
    for i in range(n + 1):
        ticks.append(round(axis_lo + i * step, 6))
    return axis_lo, axis_hi, ticks


def tick_decimals(ticks):
    """刻度都能用一位小數表示就用一位，否則兩位（例如間距 0.25 公斤）。"""
    return 1 if all(abs(t * 10 - round(t * 10)) < 1e-6 for t in ticks) else 2


def format_axis_date(when, ref_year):
    return when.strftime("%Y/%m/%d") if when.year != ref_year else when.strftime("%m/%d")


class WeightChart(QWidget):
    """set_data(points, start, end)：points 為 [(datetime(含時區), kg)]；start/end 為 X 軸範圍（含時區）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("WeightChart")
        self.setMinimumHeight(theme.CHART_H)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(theme.CHART_H)
        self.setMouseTracking(True)
        self._points = []
        self._start = None
        self._end = None
        self._hover = None  # 目前指到的點索引

    # ------------------------------------------------------------ 資料

    def set_data(self, points, start, end):
        self._points = sorted(((t.astimezone(), float(kg)) for t, kg in points), key=lambda p: p[0])
        self._start = start.astimezone() if start is not None else None
        self._end = end.astimezone() if end is not None else None
        self._hover = None
        self.update()

    def points(self):
        return list(self._points)

    def hover_index(self):
        return self._hover

    # ------------------------------------------------------------ 版面（純幾何）

    def _plot_rect(self):
        fm = self.fontMetrics()
        left = fm.horizontalAdvance("000.00") + theme.SPACE_4
        top = theme.SPACE_3
        bottom = fm.height() + theme.SPACE_4
        right = theme.SPACE_4
        return QRectF(left, top, max(1, self.width() - left - right),
                      max(1, self.height() - top - bottom))

    def layout_points(self):
        """回傳 (plot_rect, ticks, axis_lo, axis_hi, [QPointF...])；沒資料時 points 為空。"""
        rect = self._plot_rect()
        if not self._points:
            return rect, [], 0.0, 0.0, []
        values = [kg for _, kg in self._points]
        axis_lo, axis_hi, ticks = nice_axis(min(values), max(values))
        start, end = self._start, self._end
        if start is None or end is None or end <= start:
            start = self._points[0][0]
            end = self._points[-1][0]
        span = (end - start).total_seconds()
        pts = []
        for when, kg in self._points:
            if span <= 0:
                fx = 0.5
            else:
                fx = (when - start).total_seconds() / span
            fx = min(1.0, max(0.0, fx))
            fy = (kg - axis_lo) / (axis_hi - axis_lo)
            pts.append(QPointF(rect.left() + fx * rect.width(), rect.bottom() - fy * rect.height()))
        return rect, ticks, axis_lo, axis_hi, pts

    def point_positions(self):
        """每個資料點在 widget 座標上的位置（給測試與命中測試用）。"""
        return self.layout_points()[4]

    def hit_test(self, pos):
        """pos（QPointF / QPoint）附近最近的點索引；超出 HOVER_RADIUS 回傳 None。"""
        pts = self.point_positions()
        best, best_d = None, None
        for i, p in enumerate(pts):
            d = math.hypot(p.x() - pos.x(), p.y() - pos.y())
            if best_d is None or d < best_d:
                best, best_d = i, d
        if best is not None and best_d <= HOVER_RADIUS:
            return best
        return None

    # ------------------------------------------------------------ 滑鼠

    def mouseMoveEvent(self, event):
        idx = self.hit_test(event.position())
        if idx != self._hover:
            self._hover = idx
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._hover is not None:
            self._hover = None
            self.update()
        super().leaveEvent(event)

    # ------------------------------------------------------------ 繪製

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        small = make_font(theme.FONT_XS)
        painter.setFont(small)

        if not self._points:
            painter.setPen(qcolor(theme.TEXT_MUTED))
            painter.drawText(QRectF(self.rect()), Qt.AlignmentFlag.AlignCenter, EMPTY_TEXT)
            painter.end()
            return

        rect, ticks, axis_lo, axis_hi, pts = self.layout_points()
        fm = painter.fontMetrics()

        # 水平格線與 Y 標籤
        decimals = tick_decimals(ticks)
        grid_pen = QPen(qcolor(theme.BORDER))
        grid_pen.setWidth(1)
        for tick in ticks:
            y = rect.bottom() - (tick - axis_lo) / (axis_hi - axis_lo) * rect.height()
            painter.setPen(grid_pen)
            painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
            painter.setPen(qcolor(theme.TEXT_MUTED))
            label = f"{tick:.{decimals}f}"
            painter.drawText(QRectF(0, y - fm.height() / 2, rect.left() - theme.SPACE_2, fm.height()),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, label)

        # 首尾日期
        start = self._start or self._points[0][0]
        end = self._end or self._points[-1][0]
        ref_year = end.year
        y_text = rect.bottom() + theme.SPACE_2
        painter.setPen(qcolor(theme.TEXT_MUTED))
        painter.drawText(QRectF(rect.left(), y_text, rect.width() / 2, fm.height()),
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                         format_axis_date(start, ref_year))
        painter.drawText(QRectF(rect.left() + rect.width() / 2, y_text, rect.width() / 2, fm.height()),
                         Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                         format_axis_date(end, ref_year))

        # 折線
        line_pen = QPen(qcolor(theme.ACCENT))
        line_pen.setWidthF(2.0)
        line_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        line_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        if len(pts) > 1:
            path = QPainterPath(pts[0])
            for p in pts[1:]:
                path.lineTo(p)
            painter.setPen(line_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)

        # 圓點：點太密時只畫最新一點（與被指到的點）
        r = 3.5
        dense = len(pts) > 1 and (rect.width() / (len(pts) - 1)) < DOT_MIN_SPACING
        painter.setPen(QPen(qcolor(theme.SURFACE_1), 1.5))
        painter.setBrush(qcolor(theme.ACCENT))
        draw_idx = [len(pts) - 1] if dense else list(range(len(pts)))
        for i in draw_idx:
            painter.drawEllipse(pts[i], r, r)

        # 滑鼠提示
        if self._hover is not None and 0 <= self._hover < len(pts):
            p = pts[self._hover]
            when, kg = self._points[self._hover]
            painter.setPen(QPen(qcolor(theme.TEXT_PRIMARY), 1.5))
            painter.setBrush(qcolor(theme.ACCENT))
            painter.drawEllipse(p, r + 1.5, r + 1.5)
            text = f"{when.strftime('%Y/%m/%d %H:%M')}   {kg:.2f} 公斤"
            tw = fm.horizontalAdvance(text) + 2 * theme.SPACE_3
            th = fm.height() + 2 * theme.SPACE_2
            bx = min(max(p.x() - tw / 2, 0), self.width() - tw)
            by = p.y() - th - theme.SPACE_3
            if by < 0:
                by = p.y() + theme.SPACE_3
            bubble = QRectF(bx, by, tw, th)
            painter.setPen(QPen(qcolor(theme.BORDER_STRONG), 1))
            painter.setBrush(qcolor(theme.SURFACE_3))
            painter.drawRoundedRect(bubble, theme.RADIUS_SM, theme.RADIUS_SM)
            painter.setPen(qcolor(theme.TEXT_PRIMARY))
            painter.drawText(bubble, Qt.AlignmentFlag.AlignCenter, text)
        painter.end()
