"""
ui/weight_dialog.py
手動新增體重對話框：日期時間（預設現在、不可晚於現在）＋體重（20–200 公斤、兩位小數）。
樣式沿用全域 QSS（_DIALOG / _INPUTS）；風格比照 ui/calendar_dialog.py。
"""

from datetime import datetime

from PyQt6.QtCore import QDate, QTime, Qt
from PyQt6.QtWidgets import (
    QDoubleSpinBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QTimeEdit, QVBoxLayout, QWidget,
)

from services.weight_store import KG_MAX, KG_MIN, MIN_YEAR
from ui import theme
from ui.calendar_dialog import DatePopupButton
from ui.confirm_dialog import DarkTitleDialog, apply_window_icon
from ui.styles import repolish

FUTURE_ERROR = "時間不能晚於現在"
TOO_OLD_ERROR = f"日期不能早於 {MIN_YEAR} 年"


def _now_local():
    return datetime.now().astimezone()


class WeightEntryDialog(DarkTitleDialog):
    def __init__(self, parent=None, default_kg=60.0, now_func=_now_local):
        super().__init__(parent)
        self._now_func = now_func
        self._touched = False  # 使用者是否改過日期時間
        self.setWindowTitle("手動新增體重")
        self.setFixedWidth(theme.DIALOG_WIDTH)
        apply_window_icon(self)

        now = now_func()
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        body = QWidget(self)
        grid = QGridLayout(body)
        grid.setContentsMargins(theme.SPACE_5, theme.SPACE_5, theme.SPACE_5, theme.SPACE_4)
        grid.setHorizontalSpacing(theme.SPACE_3)
        grid.setVerticalSpacing(theme.SPACE_1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        grid.addWidget(self._field_label("日期與時間", body), 0, 0, 1, 2)
        self.date_btn = DatePopupButton(QDate(now.year, now.month, now.day), body)
        self.date_btn.minimum_date = QDate(MIN_YEAR, 1, 1)
        self.time_edit = QTimeEdit(QTime(now.hour, now.minute), body)
        self.time_edit.setDisplayFormat("HH:mm")
        grid.addWidget(self.date_btn, 1, 0)
        grid.addWidget(self.time_edit, 1, 1)
        grid.setRowMinimumHeight(2, theme.SPACE_3)

        grid.addWidget(self._field_label("體重", body), 3, 0, 1, 2)
        self.kg_spin = QDoubleSpinBox(body)
        self.kg_spin.setRange(KG_MIN, KG_MAX)
        self.kg_spin.setDecimals(2)
        self.kg_spin.setSingleStep(0.1)
        self.kg_spin.setSuffix(" 公斤")
        self.kg_spin.setKeyboardTracking(False)
        self.kg_spin.setValue(min(KG_MAX, max(KG_MIN, float(default_kg))))
        grid.addWidget(self.kg_spin, 4, 0, 1, 2)

        self.error_label = QLabel("", body)
        self.error_label.setProperty("role", "error")
        grid.addWidget(self.error_label, 5, 0, 1, 2)
        root.addWidget(body, 1)

        footer = QFrame(self)
        footer.setObjectName("DialogFooter")
        row = QHBoxLayout(footer)
        row.setContentsMargins(theme.SPACE_5, theme.SPACE_3, theme.SPACE_5, theme.SPACE_3)
        row.setSpacing(theme.SPACE_2)
        row.addStretch(1)
        self.cancel_btn = QPushButton("取消", footer)
        self.cancel_btn.setProperty("variant", "secondary")
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.clicked.connect(self.reject)
        row.addWidget(self.cancel_btn)
        self.save_btn = QPushButton("儲存", footer)
        self.save_btn.setProperty("variant", "primary")
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(self.accept)
        row.addWidget(self.save_btn)
        root.addWidget(footer)

        self.date_btn.dateChanged.connect(self._on_touched)
        self.time_edit.timeChanged.connect(self._on_touched)
        self._update_validity()

    @staticmethod
    def _field_label(text, parent):
        lbl = QLabel(text, parent)
        lbl.setProperty("role", "field")
        return lbl

    def selected_time(self):
        """所選日期時間（本機時區、含時區資訊）。"""
        d = self.date_btn.date()
        t = self.time_edit.time()
        return datetime(d.year(), d.month(), d.day(), t.hour(), t.minute()).astimezone()

    def kg(self):
        return round(self.kg_spin.value(), 2)

    def _on_touched(self, *_):
        self._touched = True
        self._update_validity()

    def validation_error(self):
        if self.date_btn.date().year() < MIN_YEAR:  # 先擋掉，避免 astimezone() 在極早日期丟 OSError
            return TOO_OLD_ERROR
        if self.selected_time() > self._now_func():
            return FUTURE_ERROR
        return None

    def _update_validity(self):
        err = self.validation_error()
        self.error_label.setText(err or "")
        self.save_btn.setEnabled(err is None)
        repolish(self.save_btn)

    def accept(self):
        self._update_validity()
        if self.validation_error() is None:
            super().accept()

    def get_values(self):
        """回傳 (datetime 含時區, kg)；使用者沒改日期時間時回傳實際現在時間（含秒）。"""
        when = self.selected_time() if self._touched else self._now_func()
        return when, self.kg()
