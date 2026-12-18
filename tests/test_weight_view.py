import os
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt6.QtWidgets")
from PyQt6.QtCore import QObject, QPointF, pyqtSignal  # noqa: E402
from PyQt6.QtWidgets import QMessageBox  # noqa: E402

import ui.weight_view as wv  # noqa: E402
from services.weight_store import WeightStore  # noqa: E402
from ui import weight_chart  # noqa: E402
from ui.confirm_dialog import ConfirmDialog  # noqa: E402
from ui.styles import app_stylesheet  # noqa: E402
from ui.weight_dialog import FUTURE_ERROR, WeightEntryDialog  # noqa: E402
from ui.weight_view import WeightView, compute_bmi, format_delta  # noqa: E402

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=TZ)


def ago(days, hours=0):
    return NOW - timedelta(days=days, hours=hours)


class FakeReader(QObject):
    measuring = pyqtSignal(float)
    finished = pyqtSignal(float)
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.calls = []
        self.running = False

    def start(self):
        self.calls.append("start")
        self.running = True
        return True

    def cancel(self):
        self.calls.append("cancel")
        if self.running:
            self.running = False
            self.cancelled.emit()


@pytest.fixture
def store():
    return WeightStore()  # 記憶體版，不碰磁碟


@pytest.fixture
def reader():
    return FakeReader()


@pytest.fixture
def make_view(_session_qapplication, store, reader):
    _session_qapplication.setStyleSheet(app_stylesheet())
    views = []

    def _make(height_cm=0, with_reader=True, the_store=None):
        v = WeightView(the_store or store, reader if with_reader else None, height_cm=height_cm,
                       now_func=lambda: NOW)
        v.resize(1000, 800)
        views.append(v)
        return v

    yield _make
    for v in views:
        v.deleteLater()
    _session_qapplication.setStyleSheet("")


@pytest.fixture(autouse=True)
def no_modal(monkeypatch):
    """任何會阻塞的對話框都改成記錄；測試不得真的跳出對話框。"""
    shown = {"warnings": []}
    monkeypatch.setattr(QMessageBox, "warning",
                        staticmethod(lambda parent, title, text, *a, **k: shown["warnings"].append((title, text))))
    return shown


# ---------------------------------------------------------------- 純函式

def test_compute_bmi():
    assert compute_bmi(70, 175) == pytest.approx(22.857, abs=1e-3)
    assert compute_bmi(70, 0) is None
    assert compute_bmi(None, 175) is None


def test_format_delta():
    assert format_delta(None) == "--"
    assert format_delta(0.5) == "+0.50"
    assert format_delta(-1.234) == "-1.23"
    assert format_delta(0.0) == "+0.00"
    assert format_delta(-0.001) == "+0.00"  # 不出現 -0.00


# ---------------------------------------------------------------- 摘要

def test_empty_state(make_view):
    v = make_view()
    assert v.value_label.text() == "--"
    assert v.bmi_label.text() == "--"
    assert v.diff_label.text() == "--"
    assert v.caption_label.text() == "最新體重"
    assert "還沒有紀錄" in v.note_label.text()
    assert v.measure_btn.text() == "開始秤重"
    assert v.measure_btn.property("variant") == "primary"
    assert not v.empty_label.isHidden()


def test_latest_value_two_decimals_and_time(make_view, store):
    store.add(72.3, time=ago(1))
    v = make_view()
    v.refresh()
    assert v.value_label.text() == "72.30"
    assert "量測時間" in v.note_label.text()


def test_bmi_one_decimal_and_diff_signed(make_view, store):
    store.add(71.0, time=ago(2))
    store.add(72.5, time=ago(1))
    v = make_view(height_cm=175)
    assert v.bmi_label.text() == "23.7"  # 72.5 / 1.75^2 = 23.67
    assert v.diff_label.text() == "+1.50"
    assert v.bmi_hint.isHidden()
    store.add(70.0, time=ago(0, 1))
    v.refresh()
    assert v.diff_label.text() == "-2.50"


def test_no_height_shows_dash_and_hint(make_view, store):
    store.add(72.5, time=ago(1))
    v = make_view(height_cm=0)
    assert v.bmi_label.text() == "--"
    assert "到設定填入身高" in v.bmi_hint.text()
    assert not v.bmi_hint.isHidden()


def test_set_height_updates_bmi_live(make_view, store):
    store.add(72.5, time=ago(1))
    v = make_view()
    v.set_height_cm(175)
    assert v.bmi_label.text() == "23.7"
    assert v.bmi_hint.isHidden()
    v.set_height_cm(0)
    assert v.bmi_label.text() == "--"
    v.set_height_cm("bad")
    assert v.height_cm() == 0
    v.set_height_cm(-5)
    assert v.height_cm() == 0


def test_single_record_has_no_diff(make_view, store):
    store.add(72.5, time=ago(1))
    v = make_view(height_cm=170)
    assert v.diff_label.text() == "--"


# ---------------------------------------------------------------- 秤重流程

def test_click_starts_detecting_then_cancel_restores(make_view, store, reader):
    store.add(72.5, time=ago(1))
    v = make_view()
    v.measure_btn.click()
    assert reader.calls == ["start"]
    assert v.caption_label.text() == "偵測中"
    assert v.note_label.text() == "請站上體重計"
    assert v.measure_btn.text() == "取消"
    assert v.measure_btn.property("variant") == "secondary"
    v.measure_btn.click()
    assert reader.calls == ["start", "cancel"]
    assert v.caption_label.text() == "最新體重"
    assert v.value_label.text() == "72.50"
    assert v.measure_btn.text() == "開始秤重"
    assert v.measure_btn.property("variant") == "primary"


def test_live_measuring_updates_value(make_view, store, reader):
    store.add(72.5, time=ago(1))
    v = make_view(height_cm=175)
    v.measure_btn.click()
    reader.measuring.emit(73.2)
    assert v.caption_label.text() == "量測中"
    assert v.value_label.text() == "73.20"
    assert "請站穩" in v.note_label.text()
    assert v.diff_label.text() == "+0.70"  # 相對於最新紀錄
    assert v.bmi_label.text() == "23.9"
    reader.measuring.emit(73.0)
    assert v.value_label.text() == "73.00"


def test_stable_saves_and_shows_recorded(make_view, store, reader):
    v = make_view()
    v.measure_btn.click()
    reader.measuring.emit(72.0)
    reader.finished.emit(72.35)
    assert [r.kg for r in store.records] == [72.35]
    assert store.records[0].source == "scale"
    assert v.caption_label.text() == "最新體重"
    assert v.value_label.text() == "72.35"
    assert "已記錄" in v.note_label.text()
    assert v.note_label.property("tone") == "ok"
    assert v.measure_btn.text() == "開始秤重"
    assert len(v._rows) == 1


def test_failure_restores_latest_and_shows_warning(make_view, store, reader):
    store.add(72.5, time=ago(1))
    v = make_view()
    v.measure_btn.click()
    reader.measuring.emit(80.0)
    reader.failed.emit("沒偵測到體重計。確認它有亮起，且手機沒有先連上它，再試一次。")
    assert v.value_label.text() == "72.50"
    assert "沒偵測到體重計" in v.note_label.text()
    assert v.note_label.property("tone") == "warning"
    assert v.measure_btn.text() == "開始秤重"
    assert len(store.records) == 1


def test_cancelled_signal_restores(make_view, store, reader):
    store.add(72.5, time=ago(1))
    v = make_view()
    v.measure_btn.click()
    reader.measuring.emit(80.0)
    reader.cancelled.emit()
    assert v.value_label.text() == "72.50"
    assert v.caption_label.text() == "最新體重"


def test_late_finished_after_cancel_ignored(make_view, store, reader):
    v = make_view()
    v.measure_btn.click()
    v.measure_btn.click()  # 取消
    reader.finished.emit(70.0)
    reader.measuring.emit(70.0)
    assert store.records == []
    assert v.caption_label.text() == "最新體重"


def test_save_failure_shows_dialog_with_weight(make_view, store, reader, no_modal, monkeypatch):
    v = make_view()
    monkeypatch.setattr(store, "add", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    v.measure_btn.click()
    reader.finished.emit(72.35)
    assert len(no_modal["warnings"]) == 1
    title, text = no_modal["warnings"][0]
    assert "72.35" in text
    assert "存檔" in title
    assert v.note_label.property("tone") == "warning"
    assert v.measure_btn.text() == "開始秤重"
    assert store.records == []


def test_no_reader_disables_button(make_view):
    v = make_view(with_reader=False)
    assert not v.measure_btn.isEnabled()


def test_view_does_not_scan_on_construction_or_show(make_view, reader):
    v = make_view()
    v.show()
    v.refresh()
    assert reader.calls == []


# ---------------------------------------------------------------- 歷史

def test_history_newest_first_with_source_and_kg(make_view, store):
    store.add(70.0, time=ago(3), source="manual")
    store.add(71.5, time=ago(1), source="scale")
    v = make_view()
    from PyQt6.QtWidgets import QLabel
    texts = [[lbl.text() for lbl in row.findChildren(QLabel)] for row in v._rows]
    assert texts[0][1:] == ["體重計", "71.50 公斤"]
    assert texts[1][1:] == ["手動", "70.00 公斤"]


def test_history_paged_for_many_records(make_view, store):
    for i in range(1000):
        store.add(60 + (i % 50) / 10, time=NOW - timedelta(minutes=i + 1))
    v = make_view()
    assert len(v._rows) == wv.HISTORY_PAGE_SIZE
    assert not v.more_btn.isHidden()
    assert "950" in v.more_btn.text()
    v.show_more()
    assert len(v._rows) == 2 * wv.HISTORY_PAGE_SIZE
    for _ in range(30):
        v.show_more()
    assert len(v._rows) == 1000
    assert v.more_btn.isHidden()
    # 只有最後一列沒有下分隔的語意標記
    assert v._rows[-1].property("last") == "true"
    assert v._rows[-2].property("last") == "false"


def test_delete_requires_confirmation(make_view, store, monkeypatch):
    rec = store.add(70.0, time=ago(1))
    v = make_view()
    asked = []
    monkeypatch.setattr(ConfirmDialog, "exec", lambda self: asked.append(self) or 0)  # 取消
    v.on_delete_clicked(rec)
    assert len(asked) == 1
    assert store.records == [rec]
    monkeypatch.setattr(ConfirmDialog, "exec", lambda self: ConfirmDialog.DialogCode.Accepted)
    v.on_delete_clicked(rec)
    assert store.records == []
    assert v._rows == []
    assert not v.empty_label.isHidden()
    assert v.value_label.text() == "--"


def test_delete_button_in_row_triggers_confirm(make_view, store, monkeypatch):
    store.add(70.0, time=ago(1))
    v = make_view()
    monkeypatch.setattr(ConfirmDialog, "exec", lambda self: ConfirmDialog.DialogCode.Accepted)
    v._rows[0].findChild(QObject, "WeightRowDelete").click()
    assert store.records == []


def test_delete_failure_warns(make_view, store, no_modal, monkeypatch):
    rec = store.add(70.0, time=ago(1))
    v = make_view()
    monkeypatch.setattr(v, "confirm_delete", lambda r: True)
    monkeypatch.setattr(store, "delete", lambda i: (_ for _ in ()).throw(OSError("x")))
    v.on_delete_clicked(rec)
    assert no_modal["warnings"] and "刪除" in no_modal["warnings"][0][0]


# ---------------------------------------------------------------- 手動新增

def test_manual_add_saves_with_manual_source(make_view, store, monkeypatch):
    v = make_view()
    when = ago(1)
    monkeypatch.setattr(v, "ask_manual_entry", lambda: (when, 68.25))
    v.add_btn.click()
    rec = store.records[0]
    assert (rec.kg, rec.source, rec.time) == (68.25, "manual", when)
    assert v.value_label.text() == "68.25"


def test_manual_add_cancel_does_nothing(make_view, store, monkeypatch):
    v = make_view()
    monkeypatch.setattr(v, "ask_manual_entry", lambda: None)
    v.add_btn.click()
    assert store.records == []


def test_manual_add_failure_warns_with_weight(make_view, store, no_modal, monkeypatch):
    v = make_view()
    monkeypatch.setattr(v, "ask_manual_entry", lambda: (ago(1), 68.25))
    monkeypatch.setattr(store, "add", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    v.add_btn.click()
    assert "68.25" in no_modal["warnings"][0][1]


def test_manual_add_does_not_disturb_measuring(make_view, store, reader, monkeypatch):
    v = make_view()
    v.measure_btn.click()
    reader.measuring.emit(70.0)
    monkeypatch.setattr(v, "ask_manual_entry", lambda: (ago(1), 68.0))
    v.add_btn.click()
    assert v.caption_label.text() == "量測中"
    assert reader.calls == ["start"]


def test_entry_dialog_defaults_and_future_rejected(_session_qapplication):
    dlg = WeightEntryDialog(default_kg=70.0, now_func=lambda: NOW)
    assert dlg.selected_time().replace(second=0, microsecond=0) == NOW.astimezone().replace(second=0, microsecond=0)
    assert dlg.validation_error() is None
    assert dlg.save_btn.isEnabled()
    assert dlg.kg_spin.minimum() == 20.0 and dlg.kg_spin.maximum() == 200.0
    assert dlg.kg_spin.decimals() == 2
    assert not dlg.kg_spin.keyboardTracking()
    from PyQt6.QtCore import QTime
    dlg.time_edit.setTime(QTime(NOW.astimezone().hour, NOW.astimezone().minute).addSecs(3600))
    assert dlg.validation_error() == FUTURE_ERROR
    assert not dlg.save_btn.isEnabled()
    assert dlg.error_label.text() == FUTURE_ERROR
    dlg.accept()
    assert dlg.result() == 0  # 未接受
    dlg.deleteLater()


def test_entry_dialog_values(_session_qapplication):
    dlg = WeightEntryDialog(default_kg=70.0, now_func=lambda: NOW)
    dlg.kg_spin.setValue(65.456)
    when, kg = dlg.get_values()
    assert kg == 65.46
    assert when.tzinfo is not None
    dlg.deleteLater()


# ---------------------------------------------------------------- 資料檔提示

def test_banner_hidden_normally(make_view):
    v = make_view()
    assert v.banner.isHidden()


def test_banner_shows_corrupt_backup_and_can_dismiss(make_view, tmp_path):
    path = tmp_path / "weight_log.json"
    path.write_text("junk", encoding="utf-8")
    s = WeightStore(str(path))
    v = make_view(the_store=s)
    assert not v.banner.isHidden()
    assert "備份" in v.banner_label.text()
    v.banner_btn.click()
    assert v.banner.isHidden()


# ---------------------------------------------------------------- 趨勢圖

def chart_points(v):
    return v.chart.points()


def test_chart_default_30_days_filters_range(make_view, store):
    store.add(70, time=ago(5))
    store.add(71, time=ago(40))
    v = make_view()
    assert v.range_control.current() == "30"
    assert [kg for _, kg in chart_points(v)] == [70.0]
    v.set_range("90")
    assert [kg for _, kg in chart_points(v)] == [71.0, 70.0]
    v.set_range("all")
    assert len(chart_points(v)) == 2


def test_chart_range_switch_via_control(make_view, store):
    store.add(70, time=ago(5))
    store.add(71, time=ago(100))
    v = make_view()
    v.range_control._buttons["all"].click()
    assert len(chart_points(v)) == 2
    v.range_control._buttons["30"].click()
    assert len(chart_points(v)) == 1


def test_chart_empty_range(make_view, store):
    store.add(70, time=ago(100))
    v = make_view()
    assert chart_points(v) == []
    assert weight_chart.EMPTY_TEXT == "這段期間沒有紀錄"
    v.chart.resize(600, 240)
    assert v.chart.grab().width() > 0  # 空資料可繪製不丟例外


def test_chart_single_point_centered(make_view, store):
    store.add(70, time=ago(5))
    v = make_view()
    v.set_range("all")
    v.chart.resize(600, 240)
    pts = v.chart.point_positions()
    assert len(pts) == 1
    rect = v.chart._plot_rect()
    assert pts[0].x() == pytest.approx(rect.center().x())
    v.chart.grab()


def test_chart_all_same_value(make_view, store):
    for i in range(5):
        store.add(70.0, time=ago(i))
    v = make_view()
    v.chart.resize(600, 240)
    rect, ticks, lo, hi, pts = v.chart.layout_points()
    assert hi > lo and len(ticks) >= 2
    for p in pts:
        assert rect.top() <= p.y() <= rect.bottom()
    v.chart.grab()


def test_chart_x_proportional_to_real_time(make_view, store):
    store.add(70, time=ago(20))
    store.add(71, time=ago(10))
    store.add(72, time=ago(0, 1))
    v = make_view()
    v.chart.resize(600, 240)
    pts = v.chart.point_positions()
    gap1 = pts[1].x() - pts[0].x()
    gap2 = pts[2].x() - pts[1].x()
    assert gap1 / gap2 == pytest.approx(10 / (10 - 1 / 24), rel=1e-3)


def test_chart_many_points_still_renders_and_hit_tests(make_view, store):
    for i in range(1000):
        store.add(60 + (i % 30) / 10, time=NOW - timedelta(minutes=30 * i + 1))
    v = make_view()
    v.set_range("all")
    v.chart.resize(600, 240)
    v.chart.grab()
    pts = v.chart.point_positions()
    assert len(pts) == 1000
    assert v.chart.hit_test(pts[500]) is not None


def test_chart_hover_selects_nearest_point(make_view, store):
    store.add(70, time=ago(20))
    store.add(75, time=ago(1))
    v = make_view()
    v.chart.resize(600, 240)
    pts = v.chart.point_positions()
    assert v.chart.hit_test(pts[0] + QPointF(2, 2)) == 0
    assert v.chart.hit_test(QPointF(pts[0].x() + 100, pts[0].y() + 100)) is None
    from PyQt6.QtGui import QMouseEvent
    from PyQt6.QtCore import QEvent, Qt
    ev = QMouseEvent(QEvent.Type.MouseMove, pts[1], Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                     Qt.KeyboardModifier.NoModifier)
    v.chart.mouseMoveEvent(ev)
    assert v.chart.hover_index() == 1
    v.chart.grab()  # 繪製含提示泡泡
    v.chart.leaveEvent(QEvent(QEvent.Type.Leave))
    assert v.chart.hover_index() is None


def test_nice_axis():
    lo, hi, ticks = weight_chart.nice_axis(70.0, 70.0)
    assert lo < 70 < hi
    lo, hi, ticks = weight_chart.nice_axis(68.2, 73.9)
    assert lo <= 68.2 and hi >= 73.9
    assert ticks[0] == lo and ticks[-1] == hi
    assert weight_chart.tick_decimals([70.0, 70.5]) == 1
    assert weight_chart.tick_decimals([70.0, 70.25]) == 2


# ---------------------------------------------------------------- 規範

def test_no_hex_colors_or_emoji_or_print_in_new_ui_files():
    import re
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in ("weight_view.py", "weight_chart.py", "weight_dialog.py"):
        with open(os.path.join(root, "ui", name), encoding="utf-8") as f:
            text = f.read()
        assert not re.search(r"#[0-9a-fA-F]{6}\b", text), name
        assert "rgba(" not in text and "rgb(" not in text, name
        assert "print(" not in text, name
        assert not re.search("[\U0001F300-\U0001FAFF\u2600-\u27BF]", text), name


# ---------------------------------------------------------------- 審查後補強

def test_dialog_untouched_returns_actual_now_with_seconds(_session_qapplication):
    real_now = datetime(2026, 12, 18, 12, 34, 56, tzinfo=TZ)
    dlg = WeightEntryDialog(default_kg=70.0, now_func=lambda: real_now)
    when, _kg = dlg.get_values()
    assert when == real_now and when.second == 56
    dlg.deleteLater()


def test_dialog_touched_returns_selected_minute(_session_qapplication):
    from PyQt6.QtCore import QTime
    dlg = WeightEntryDialog(default_kg=70.0, now_func=lambda: NOW)
    dlg.time_edit.setTime(QTime(1, 2))
    when, _ = dlg.get_values()
    assert (when.hour, when.minute, when.second) == (1, 2, 0)
    dlg.deleteLater()


def test_dialog_ancient_date_blocked_without_exception(_session_qapplication):
    from PyQt6.QtCore import QDate
    from ui.weight_dialog import TOO_OLD_ERROR
    dlg = WeightEntryDialog(default_kg=70.0, now_func=lambda: NOW)
    assert dlg.date_btn.minimum_date.year() == 2000
    dlg.date_btn.setDate(QDate(1970, 1, 1))
    dlg._on_touched()  # 不得丟出 OSError
    assert dlg.validation_error() == TOO_OLD_ERROR
    assert not dlg.save_btn.isEnabled()
    dlg.accept()
    assert dlg.result() == 0
    dlg.date_btn.setDate(QDate(1900, 5, 5))
    dlg._on_touched()
    assert dlg.validation_error() == TOO_OLD_ERROR
    dlg.deleteLater()


def test_note_cleared_after_delete_and_manual_add(make_view, store, reader, monkeypatch):
    rec = store.add(70.0, time=ago(3))
    v = make_view()
    v.measure_btn.click()
    reader.finished.emit(71.0)
    assert "已記錄" in v.note_label.text()
    monkeypatch.setattr(v, "confirm_delete", lambda r: True)
    v.on_delete_clicked(rec)
    assert "已記錄" not in v.note_label.text()
    assert "量測時間" in v.note_label.text()

    # 失敗訊息也會在手動新增成功後清掉
    v.measure_btn.click()
    reader.failed.emit("沒偵測到體重計。")
    assert "沒偵測到" in v.note_label.text()
    monkeypatch.setattr(v, "ask_manual_entry", lambda: (ago(1), 68.0))
    v.add_btn.click()
    assert "沒偵測到" not in v.note_label.text()
    assert v.note_label.property("tone") == "normal"


def test_note_kept_while_measuring_on_manual_add(make_view, store, reader, monkeypatch):
    v = make_view()
    v.measure_btn.click()
    reader.measuring.emit(70.0)
    monkeypatch.setattr(v, "ask_manual_entry", lambda: (ago(1), 68.0))
    v.add_btn.click()
    assert "請站穩" in v.note_label.text()


def test_future_records_ignored_for_latest(make_view, store, reader):
    store.add(70.0, time=ago(2))
    store.add(99.0, time=NOW + timedelta(days=30))  # 系統時鐘曾超前留下的紀錄
    v = make_view()
    assert v.value_label.text() == "70.00"
    assert v.diff_label.text() == "--"


def test_all_future_records_do_not_crash(make_view, store):
    store.add(70.0, time=NOW + timedelta(days=1))
    store.add(71.0, time=NOW + timedelta(days=2))
    v = make_view(height_cm=175)
    assert v.value_label.text() == "71.00"
    assert v.diff_label.text() == "+1.00"
