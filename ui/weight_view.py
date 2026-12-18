"""
ui/weight_view.py
體重頁：摘要卡（最新體重、BMI、與上次差值、開始秤重）、趨勢卡（30 天／90 天／全部折線圖）、
歷史卡（新到舊、可刪除、分批「顯示更多」）與手動新增。

平常不掃描；只有按「開始秤重」才請 ScaleReader 掃描藍牙。頁面切走或視窗縮到托盤時掃描可繼續到逾時。
體重數值屬個資，不寫入日誌。樣式由全域 QSS 的 _WEIGHT 區段負責。
"""

from datetime import datetime, timedelta

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from services.weight_store import WeightStoreError
from ui import icons, theme
from ui.components import IconButton, SegmentedControl
from ui.confirm_dialog import ConfirmDialog
from ui.styles import repolish
from ui.weight_chart import WeightChart
from ui.weight_dialog import WeightEntryDialog
from utils.config_manager import get_height_cm
from utils.logger import get_logger

logger = get_logger(__name__)

HISTORY_PAGE_SIZE = 50
RANGES = (("30", "30 天"), ("90", "90 天"), ("all", "全部"))
_RANGE_DAYS = {"30": 30, "90": 90, "all": None}
SOURCE_LABEL = {"scale": "體重計", "manual": "手動"}
NO_VALUE = "--"
NO_HEIGHT_HINT = "到設定填入身高"

_CAPTION = {"idle": "最新體重", "detecting": "偵測中", "measuring": "量測中"}


def compute_bmi(kg, height_cm):
    """BMI（公斤 / 公尺平方）；身高未設定或體重無效回傳 None。"""
    if not height_cm or kg is None or height_cm <= 0 or kg <= 0:
        return None
    meters = height_cm / 100.0
    return kg / (meters * meters)


def format_delta(delta):
    """帶正負號的兩位小數（四捨五入到 0 時顯示 +0.00）；None 顯示 --。"""
    if delta is None:
        return NO_VALUE
    rounded = round(delta, 2)
    if rounded == 0:
        rounded = 0.0
    return f"{rounded:+.2f}"


def format_time(when):
    return when.astimezone().strftime("%Y/%m/%d %H:%M")


def _now_local():
    return datetime.now().astimezone()


class WeightView(QWidget):
    def __init__(self, store, reader=None, height_cm=0, parent=None, now_func=_now_local):
        super().__init__(parent)
        self.store = store
        self.reader = reader
        self._height_cm = get_height_cm({"height_cm": height_cm})
        self._now_func = now_func
        self._state = "idle"
        self._live_kg = None
        self._note_text = ""
        self._note_tone = "normal"
        self._range_key = "30"
        self._shown = HISTORY_PAGE_SIZE
        self._rows = []
        self.init_ui()
        if self.reader is not None:
            self.reader.measuring.connect(self.on_measuring)
            self.reader.finished.connect(self.on_finished)
            self.reader.failed.connect(self.on_failed)
            self.reader.cancelled.connect(self.on_cancelled)
        self.refresh()

    # ------------------------------------------------------------ 版面

    def _make_card(self, parent):
        card = QFrame(parent)
        card.setObjectName("WeightCard")
        return card

    def init_ui(self):
        self.setObjectName("WeightPage")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        self._scroll_area = QScrollArea(self)
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setFrameShape(QFrame.Shape.NoFrame)

        page = QWidget()
        page.setObjectName("WeightScrollContent")
        page_layout = QHBoxLayout(page)
        page_layout.setContentsMargins(theme.SPACE_6, theme.SPACE_5, theme.SPACE_6, theme.SPACE_5)
        page_layout.addStretch(1)

        container = QWidget(page)
        container.setMaximumWidth(theme.WEIGHT_MAX_W)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.SPACE_3)

        title = QLabel("體重", container)
        title.setProperty("role", "title")
        layout.addWidget(title)

        # ---- 資料檔提示（損毀已備份、暫時不能寫入）----
        self.banner = QFrame(container)
        self.banner.setObjectName("WeightBanner")
        banner_row = QHBoxLayout(self.banner)
        banner_row.setContentsMargins(theme.SPACE_4, theme.SPACE_3, theme.SPACE_4, theme.SPACE_3)
        banner_row.setSpacing(theme.SPACE_3)
        self.banner_label = QLabel("", self.banner)
        self.banner_label.setObjectName("WeightBannerText")
        self.banner_label.setWordWrap(True)
        self.banner_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        banner_row.addWidget(self.banner_label, 1)
        self.banner_btn = QPushButton("知道了", self.banner)
        self.banner_btn.setProperty("variant", "secondary")
        self.banner_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.banner_btn.clicked.connect(self._dismiss_banner)
        banner_row.addWidget(self.banner_btn)
        layout.addWidget(self.banner)

        # ---- 摘要卡 ----
        summary = self._make_card(container)
        s_row = QHBoxLayout(summary)
        s_row.setContentsMargins(theme.SPACE_5, theme.SPACE_4, theme.SPACE_5, theme.SPACE_4)
        s_row.setSpacing(theme.SPACE_5)

        left = QVBoxLayout()
        left.setSpacing(theme.SPACE_1)
        self.caption_label = QLabel(_CAPTION["idle"], summary)
        self.caption_label.setObjectName("WeightCaption")
        left.addWidget(self.caption_label)
        value_row = QHBoxLayout()
        value_row.setSpacing(theme.SPACE_2)
        self.value_label = QLabel(NO_VALUE, summary)
        self.value_label.setObjectName("WeightValue")
        value_row.addWidget(self.value_label, 0, Qt.AlignmentFlag.AlignBottom)
        self.unit_label = QLabel("公斤", summary)
        self.unit_label.setObjectName("WeightUnit")
        value_row.addWidget(self.unit_label, 0, Qt.AlignmentFlag.AlignBottom)
        value_row.addStretch(1)
        left.addLayout(value_row)
        self.note_label = QLabel("", summary)
        self.note_label.setObjectName("WeightNote")
        self.note_label.setWordWrap(True)
        left.addWidget(self.note_label)
        s_row.addLayout(left, 1)

        stats = QHBoxLayout()
        stats.setSpacing(theme.SPACE_5)
        bmi_col = QVBoxLayout()
        bmi_col.setSpacing(theme.SPACE_1)
        bmi_caption = QLabel("BMI", summary)
        bmi_caption.setObjectName("WeightCaption")
        self.bmi_label = QLabel(NO_VALUE, summary)
        self.bmi_label.setObjectName("WeightStat")
        self.bmi_hint = QLabel("", summary)
        self.bmi_hint.setObjectName("WeightHint")
        bmi_col.addWidget(bmi_caption)
        bmi_col.addWidget(self.bmi_label)
        bmi_col.addWidget(self.bmi_hint)
        bmi_col.addStretch(1)
        for lbl in (bmi_caption, self.bmi_label, self.bmi_hint):
            lbl.setMinimumWidth(theme.SPACE_6 * 3)  # 固定欄寬，狀態切換時不位移
        diff_col = QVBoxLayout()
        diff_col.setSpacing(theme.SPACE_1)
        diff_caption = QLabel("和上次相比", summary)
        diff_caption.setObjectName("WeightCaption")
        self.diff_label = QLabel(NO_VALUE, summary)
        self.diff_label.setObjectName("WeightStat")
        diff_col.addWidget(diff_caption)
        diff_col.addWidget(self.diff_label)
        diff_col.addStretch(1)
        for lbl in (diff_caption, self.diff_label):
            lbl.setMinimumWidth(theme.SPACE_6 * 3)
        stats.addLayout(bmi_col)
        stats.addLayout(diff_col)
        s_row.addLayout(stats)

        btn_col = QVBoxLayout()
        self.measure_btn = QPushButton("開始秤重", summary)
        self.measure_btn.setProperty("variant", "primary")
        self.measure_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.measure_btn.setMinimumWidth(theme.SETTINGS_CONTROL_W)
        self.measure_btn.clicked.connect(self.on_measure_clicked)
        btn_col.addWidget(self.measure_btn)
        btn_col.addStretch(1)
        s_row.addLayout(btn_col)
        layout.addWidget(summary)

        # ---- 趨勢卡 ----
        trend = self._make_card(container)
        t_layout = QVBoxLayout(trend)
        t_layout.setContentsMargins(theme.SPACE_5, theme.SPACE_4, theme.SPACE_5, theme.SPACE_4)
        t_layout.setSpacing(theme.SPACE_3)
        t_head = QHBoxLayout()
        t_title = QLabel("趨勢", trend)
        t_title.setProperty("role", "subtitle")
        t_head.addWidget(t_title)
        t_head.addStretch(1)
        self.range_control = SegmentedControl(list(RANGES), trend)
        self.range_control.set_current(self._range_key)
        self.range_control.changed.connect(self.set_range)
        t_head.addWidget(self.range_control)
        t_layout.addLayout(t_head)
        self.chart = WeightChart(trend)
        t_layout.addWidget(self.chart)
        layout.addWidget(trend)

        # ---- 歷史卡 ----
        history = self._make_card(container)
        h_layout = QVBoxLayout(history)
        h_layout.setContentsMargins(0, theme.SPACE_4, 0, 0)
        h_layout.setSpacing(theme.SPACE_2)
        h_head = QHBoxLayout()
        h_head.setContentsMargins(theme.SPACE_5, 0, theme.SPACE_5, 0)
        h_title = QLabel("歷史紀錄", history)
        h_title.setProperty("role", "subtitle")
        h_head.addWidget(h_title)
        h_head.addStretch(1)
        self.add_btn = QPushButton("手動新增", history)
        self.add_btn.setProperty("variant", "secondary")
        self.add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_btn.setIcon(icons.icon("plus", theme.TEXT_PRIMARY, theme.ICON_SM))
        self.add_btn.clicked.connect(self.on_manual_add)
        h_head.addWidget(self.add_btn)
        h_layout.addLayout(h_head)

        self.empty_label = QLabel("還沒有紀錄", history)
        self.empty_label.setProperty("role", "muted")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setContentsMargins(0, theme.SPACE_4, 0, theme.SPACE_4)
        h_layout.addWidget(self.empty_label)

        self.rows_container = QWidget(history)
        self.rows_layout = QVBoxLayout(self.rows_container)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(0)
        h_layout.addWidget(self.rows_container)

        self.more_btn = QPushButton("顯示更多", history)
        self.more_btn.setProperty("variant", "ghost")
        self.more_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_btn.clicked.connect(self.show_more)
        h_layout.addWidget(self.more_btn, 0, Qt.AlignmentFlag.AlignHCenter)
        h_layout.addSpacing(theme.SPACE_3)
        layout.addWidget(history)

        layout.addStretch(1)
        page_layout.addWidget(container, 100)
        page_layout.addStretch(1)
        self._scroll_area.setWidget(page)

        main_vbox = QVBoxLayout(self)
        main_vbox.setContentsMargins(0, 0, 0, 0)
        main_vbox.addWidget(self._scroll_area)

        if self.reader is None:
            self.measure_btn.setEnabled(False)
            self.measure_btn.setToolTip("藍牙體重計功能目前無法使用")

    # ------------------------------------------------------------ 外部介面

    def set_height_cm(self, height_cm):
        """設定頁身高變更；BMI 即時更新。非法值視為未設定。"""
        self._height_cm = get_height_cm({"height_cm": height_cm})
        self._refresh_summary()

    def height_cm(self):
        return self._height_cm

    def refresh(self):
        """重新讀取 store，更新摘要、趨勢與歷史。"""
        self._shown = max(self._shown, HISTORY_PAGE_SIZE)
        self._refresh_banner()
        self._refresh_summary()
        self._refresh_chart()
        self._rebuild_history()

    # ------------------------------------------------------------ 資料檔提示

    def _refresh_banner(self):
        text = ""
        dismissable = False
        backup = getattr(self.store, "corrupt_backup", None)
        error = getattr(self.store, "load_error", None)
        if error:
            text = error
        elif backup:
            text = f"體重紀錄檔損毀，已備份為 {backup}，並從空資料重新開始。"
            dismissable = True
        self.banner.setVisible(bool(text))
        self.banner_label.setText(text)
        self.banner_btn.setVisible(dismissable)

    def _dismiss_banner(self):
        if hasattr(self.store, "acknowledge_corruption"):
            self.store.acknowledge_corruption()
        self._refresh_banner()

    # ------------------------------------------------------------ 摘要

    def _latest_and_previous(self):
        records = self.store.records
        now = self._now_func()
        # 忽略晚於現在的紀錄（系統時鐘曾超前）；全部都是未來紀錄時退回使用全部，不崩潰
        past = [r for r in records if r.time <= now]
        if past:
            records = past
        latest = records[-1] if records else None
        previous = records[-2] if len(records) > 1 else None
        return latest, previous

    def _clear_idle_note(self):
        """idle 時清掉殘留的「已記錄」或失敗訊息；秤重中不動。"""
        if self._state == "idle":
            self._note_text = ""
            self._note_tone = "normal"

    def _set_note(self, text, tone="normal"):
        self._note_text = text
        self._note_tone = tone
        self._apply_note()

    def _apply_note(self):
        self.note_label.setText(self._note_text)
        self.note_label.setProperty("tone", self._note_tone)
        repolish(self.note_label)

    def _refresh_summary(self):
        latest, previous = self._latest_and_previous()
        measuring_now = self._state in ("detecting", "measuring")

        # 顯示值與「和上次相比」的基準
        if self._state == "measuring" and self._live_kg is not None:
            shown_kg = self._live_kg
            base = latest.kg if latest else None
        elif self._state == "detecting":
            shown_kg = None
            base = None
        else:
            shown_kg = latest.kg if latest else None
            base = previous.kg if previous else None

        self.caption_label.setText(_CAPTION[self._state])
        self.value_label.setText(f"{shown_kg:.2f}" if shown_kg is not None else NO_VALUE)
        self.value_label.setProperty("dim", "true" if shown_kg is None else "false")
        repolish(self.value_label)

        bmi = compute_bmi(shown_kg, self._height_cm)
        self.bmi_label.setText(f"{bmi:.1f}" if bmi is not None else NO_VALUE)
        self.bmi_hint.setText("" if self._height_cm else NO_HEIGHT_HINT)
        self.bmi_hint.setVisible(not self._height_cm)
        delta = shown_kg - base if (shown_kg is not None and base is not None) else None
        self.diff_label.setText(format_delta(delta))

        self.measure_btn.setText("取消" if measuring_now else "開始秤重")
        self.measure_btn.setProperty("variant", "secondary" if measuring_now else "primary")
        repolish(self.measure_btn)

        if not self._note_text and not measuring_now:
            if latest:
                self.note_label.setText(f"量測時間 {format_time(latest.time)}")
            else:
                self.note_label.setText("還沒有紀錄，按「開始秤重」並站上體重計。")
            self.note_label.setProperty("tone", "normal")
            repolish(self.note_label)
        else:
            self._apply_note()

    # ------------------------------------------------------------ 秤重流程

    def on_measure_clicked(self):
        if self._state == "idle":
            self.start_measuring()
        else:
            self.cancel_measuring()

    def start_measuring(self):
        if self.reader is None:
            return
        self._state = "detecting"
        self._live_kg = None
        self._note_text = "請站上體重計"
        self._note_tone = "normal"
        if not self.reader.start():
            logger.warning("體重計掃描已在進行中")
        self._refresh_summary()

    def cancel_measuring(self):
        if self.reader is not None:
            self.reader.cancel()  # cancelled 訊號會回來恢復畫面
        self._to_idle("")

    def _to_idle(self, note, tone="normal"):
        self._state = "idle"
        self._live_kg = None
        self._note_text = note
        self._note_tone = tone
        self._refresh_summary()

    def on_measuring(self, kg):
        if self._state not in ("detecting", "measuring"):
            return
        self._state = "measuring"
        self._live_kg = kg
        self._note_text = "請站穩，等數字定住"
        self._note_tone = "normal"
        self._refresh_summary()

    def on_finished(self, kg):
        if self._state == "idle":
            return  # 使用者已取消，遲到的結果不處理
        self._save_record(kg)

    def on_failed(self, message):
        if self._state == "idle":
            return
        self._to_idle(message, "warning")

    def on_cancelled(self):
        if self._state != "idle":
            self._to_idle("")

    def _save_record(self, kg):
        """寫入一筆體重計結果；失敗時以對話框提示並包含該次體重，回傳是否成功。"""
        try:
            rec = self.store.add(kg, source="scale")
        except Exception as exc:  # noqa: BLE001  任何寫入失敗都必須讓使用者看到數值
            logger.exception("儲存體重紀錄失敗")
            self._to_idle("存檔失敗，這次的體重沒有被記錄。", "warning")
            self.warn_save_failed(kg, exc)
            return False
        self._to_idle(f"已記錄 · {format_time(rec.time)}", "ok")
        self.refresh()
        return True

    def warn_save_failed(self, kg, exc):
        reason = str(exc) if isinstance(exc, WeightStoreError) else "無法寫入體重紀錄檔"
        QMessageBox.warning(
            self, "體重存檔失敗",
            f"這次的體重是 {kg:.2f} 公斤，但沒有存進去。\n請先記下這個數字，之後可用「手動新增」補登。\n\n原因：{reason}",
        )

    # ------------------------------------------------------------ 趨勢

    def set_range(self, key):
        if key not in _RANGE_DAYS:
            return
        self._range_key = key
        self.range_control.set_current(key)
        self._refresh_chart()

    def _refresh_chart(self):
        records = self.store.records
        days = _RANGE_DAYS[self._range_key]
        now = self._now_func()
        if days is not None:
            start = now - timedelta(days=days)
            points = [(r.time, r.kg) for r in records if start <= r.time <= now]
            self.chart.set_data(points, start, now)
            return
        points = [(r.time, r.kg) for r in records]
        if len(points) > 1:
            self.chart.set_data(points, points[0][0], points[-1][0])
        else:
            self.chart.set_data(points, None, None)

    # ------------------------------------------------------------ 歷史

    def _clear_rows(self):
        for row in self._rows:
            self.rows_layout.removeWidget(row)
            row.setParent(None)
            row.deleteLater()
        self._rows = []

    def _history_records(self):
        return list(reversed(self.store.records))

    def _rebuild_history(self):
        self._clear_rows()
        records = self._history_records()
        self.empty_label.setVisible(not records)
        self._append_rows(records, 0, min(self._shown, len(records)))
        self._update_more_button(len(records))

    def _append_rows(self, records, start, stop):
        for i in range(start, stop):
            row = self._make_row(records[i])
            self.rows_layout.addWidget(row)
            self._rows.append(row)
        self._mark_last_row()

    def _mark_last_row(self):
        for i, row in enumerate(self._rows):
            last = "true" if i == len(self._rows) - 1 else "false"
            if row.property("last") != last:
                row.setProperty("last", last)
                repolish(row)

    def _update_more_button(self, total):
        remaining = total - len(self._rows)
        self.more_btn.setVisible(remaining > 0)
        if remaining > 0:
            self.more_btn.setText(f"顯示更多（還有 {remaining} 筆）")

    def show_more(self):
        records = self._history_records()
        start = len(self._rows)
        stop = min(start + HISTORY_PAGE_SIZE, len(records))
        self._shown = stop
        self._append_rows(records, start, stop)
        self._update_more_button(len(records))

    def _make_row(self, record):
        row = QFrame(self.rows_container)
        row.setObjectName("WeightRow")
        row.setProperty("last", "false")
        row.setProperty("record_id", record.id)
        row.setMinimumHeight(theme.WEIGHT_ROW_H)
        h = QHBoxLayout(row)
        h.setContentsMargins(theme.SPACE_5, theme.SPACE_2, theme.SPACE_4, theme.SPACE_2)
        h.setSpacing(theme.SPACE_4)
        time_lbl = QLabel(format_time(record.time), row)
        time_lbl.setObjectName("WeightRowTime")
        h.addWidget(time_lbl, 1)
        src = QLabel(SOURCE_LABEL.get(record.source, record.source), row)
        src.setObjectName("WeightRowSource")
        h.addWidget(src)
        kg = QLabel(f"{record.kg:.2f} 公斤", row)
        kg.setObjectName("WeightRowKg")
        kg.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        kg.setMinimumWidth(theme.SETTINGS_CONTROL_W // 2 + theme.SPACE_5)
        h.addWidget(kg)
        del_btn = IconButton("trash", "刪除這筆紀錄", parent=row)
        del_btn.setObjectName("WeightRowDelete")
        del_btn.clicked.connect(lambda _checked=False, r=record: self.on_delete_clicked(r))
        h.addWidget(del_btn)
        return row

    def confirm_delete(self, record):
        dlg = ConfirmDialog(
            window_title="刪除體重紀錄",
            heading="刪除這筆體重紀錄？",
            message=f"確定要刪除 {format_time(record.time)} 的 {record.kg:.2f} 公斤嗎？",
            detail="刪除後無法復原。",
            confirm_text="刪除",
            parent=self,
        )
        return dlg.exec() == ConfirmDialog.DialogCode.Accepted

    def on_delete_clicked(self, record):
        if not self.confirm_delete(record):
            return
        try:
            self.store.delete(record.id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("刪除體重紀錄失敗")
            reason = str(exc) if isinstance(exc, WeightStoreError) else "無法寫入體重紀錄檔"
            QMessageBox.warning(self, "刪除失敗", f"這筆紀錄沒有被刪除。\n\n原因：{reason}")
            return
        self._clear_idle_note()
        self.refresh()

    # ------------------------------------------------------------ 手動新增

    def ask_manual_entry(self):
        """顯示手動新增對話框；回傳 (datetime, kg) 或 None（取消）。"""
        latest, _ = self._latest_and_previous()
        dlg = WeightEntryDialog(self, default_kg=latest.kg if latest else 60.0, now_func=self._now_func)
        if dlg.exec() != WeightEntryDialog.DialogCode.Accepted:
            return None
        return dlg.get_values()

    def on_manual_add(self):
        values = self.ask_manual_entry()
        if values is None:
            return
        when, kg = values
        self._save_record_manual(kg, when)

    def _save_record_manual(self, kg, when):
        """手動新增不改變秤重流程狀態，只存檔並刷新。"""
        try:
            self.store.add(kg, time=when, source="manual")
        except Exception as exc:  # noqa: BLE001
            logger.exception("手動新增體重失敗")
            self.warn_save_failed(kg, exc)
            return False
        self._clear_idle_note()
        self.refresh()
        return True
