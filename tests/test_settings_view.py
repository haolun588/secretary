import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt6.QtWidgets")
from PyQt6.QtCore import QObject, pyqtSignal  # noqa: E402

import ui.settings_view as sv  # noqa: E402
from ui.styles import app_stylesheet  # noqa: E402


class FakeStore(QObject):
    events_changed = pyqtSignal(list)
    sync_state_changed = pyqtSignal(str, str)
    operation_failed = pyqtSignal(str, str)
    operation_succeeded = pyqtSignal(str)
    auth_state_changed = pyqtSignal(bool)

    def __init__(self):
        super().__init__()
        self.is_authenticated = False
        self.is_authorizing = False
        self.calls = []

    def authorize(self):
        self.calls.append("authorize")

    def logout(self):
        self.calls.append("logout")


@pytest.fixture
def store():
    return FakeStore()


@pytest.fixture
def view(_session_qapplication, store):
    _session_qapplication.setStyleSheet(app_stylesheet())
    v = sv.SettingsView(store)
    yield v
    v.deleteLater()
    _session_qapplication.setStyleSheet("")


def test_autostart_signal(view):
    got = []
    view.autostart_signal.connect(got.append)
    view.chk_autostart.setChecked(True)
    view.chk_autostart.setChecked(False)
    assert got == [True, False]


def test_minimize_to_tray_signal(view):
    got = []
    view.minimize_to_tray_signal.connect(got.append)
    assert view.chk_minimize_to_tray.isChecked()
    view.chk_minimize_to_tray.setChecked(False)
    view.chk_minimize_to_tray.setChecked(True)
    assert got == [False, True]


def test_switch_variants(view):
    for chk in (view.chk_autostart, view.chk_minimize_to_tray):
        assert chk.property("variant") == "switch"


def test_login_button_when_unauthenticated(view):
    assert view.connect_btn.text() == "登入"
    assert view.connect_btn.property("variant") == "primary"
    assert view.connect_btn.isEnabled()


def test_auth_state_switches_button(view, store):
    store.is_authenticated = True
    store.auth_state_changed.emit(True)
    assert view.connect_btn.text() == "登出"
    assert view.connect_btn.property("variant") == "secondary"
    assert view.g_status_lbl.property("state") == "ok"
    store.is_authenticated = False
    store.auth_state_changed.emit(False)
    assert view.connect_btn.text() == "登入"
    assert view.connect_btn.property("variant") == "primary"


def test_authorizing_disables_button(view, store):
    store.is_authorizing = True
    store.sync_state_changed.emit("authorizing", "")
    assert not view.connect_btn.isEnabled()
    # 授權進行中 auth_state_changed 不覆寫狀態
    store.auth_state_changed.emit(False)
    assert not view.connect_btn.isEnabled()
    store.is_authorizing = False
    store.auth_state_changed.emit(True)
    assert view.connect_btn.isEnabled()


def test_auth_failure_restores_button_and_shows_error(view, store):
    store.is_authorizing = True
    store.sync_state_changed.emit("authorizing", "")
    store.is_authorizing = False
    store.operation_failed.emit("auth", "boom")
    assert view.connect_btn.isEnabled()
    assert view.connect_btn.text() == "登入"
    assert view.g_status_lbl.property("state") == "error"


def test_login_click_authorizes(view, store):
    view.connect_btn.click()
    assert store.calls == ["authorize"]


def test_logout_requires_confirmation(view, store, monkeypatch):
    store.is_authenticated = True
    monkeypatch.setattr(view, "_confirm_logout", lambda: False)
    view.connect_btn.click()
    assert store.calls == []
    monkeypatch.setattr(view, "_confirm_logout", lambda: True)
    view.connect_btn.click()
    assert store.calls == ["logout"]


def test_confirm_logout_uses_dialog_exec(view, monkeypatch):
    monkeypatch.setattr(sv.ConfirmDialog, "exec", lambda self: sv.ConfirmDialog.DialogCode.Rejected)
    assert view._confirm_logout() is False
    monkeypatch.setattr(sv.ConfirmDialog, "exec", lambda self: sv.ConfirmDialog.DialogCode.Accepted)
    assert view._confirm_logout() is True


def test_auth_success_message_box(view, store, monkeypatch):
    shown = []
    monkeypatch.setattr(sv.QMessageBox, "information", lambda *a, **k: shown.append(a))
    store.operation_succeeded.emit("auth")
    store.operation_succeeded.emit("fetch")
    assert len(shown) == 1


def test_settings_does_not_show_toast_itself():
    assert not hasattr(sv, "ToastWindow")


def test_auth_failure_text_survives_following_auth_state_false(view, store):
    store.is_authorizing = True
    store.sync_state_changed.emit("authorizing", "")
    store.is_authorizing = False
    store.operation_failed.emit("auth", "boom")
    store.auth_state_changed.emit(False)
    assert view.g_status_lbl.text() == "授權失敗，請重新登入"
    assert view.g_status_lbl.property("state") == "error"
    assert view.connect_btn.text() == "登入" and view.connect_btn.isEnabled()


def test_login_click_clears_auth_failed_flag(view, store):
    store.operation_failed.emit("auth", "boom")
    view.connect_btn.click()
    store.auth_state_changed.emit(False)
    assert view.g_status_lbl.text() == "未連線"


def test_water_controls_removed_from_settings(view):
    for name in ("chk_water_enabled", "spin_interval", "test_btn", "scroll_to_water",
                 "water_enabled_signal", "test_toast_requested"):
        assert not hasattr(view, name), name


# ---------------------------------------------------------------- 身高

def test_height_row_defaults_unset(view):
    assert view.spin_height.value() == view.spin_height.minimum()
    assert view.spin_height.specialValueText() == "未設定"
    assert view.spin_height.maximum() == 250
    assert view.spin_height.suffix() == " 公分"


def test_height_signal_on_commit(view):
    got = []
    view.height_cm_signal.connect(got.append)
    view.spin_height.setValue(175)
    assert got == [175]


def test_height_keyboard_tracking_disabled_so_intermediate_values_do_not_emit(view):
    """打 175 時不得因為 1、17 這些中途值重複發出訊號／存檔。"""
    from PyQt6.QtTest import QTest
    from PyQt6.QtCore import Qt
    assert not view.spin_height.keyboardTracking()
    got = []
    view.height_cm_signal.connect(got.append)
    view.spin_height.lineEdit().selectAll()
    for ch in "175":
        QTest.keyClicks(view.spin_height.lineEdit(), ch)
    assert got == []
    QTest.keyClick(view.spin_height.lineEdit(), Qt.Key.Key_Return)
    assert got == [175]


def test_set_height_cm_does_not_emit_and_sanitizes(view):
    got = []
    view.height_cm_signal.connect(got.append)
    view.set_height_cm(168)
    assert view.spin_height.value() == 168
    view.set_height_cm("bad")
    assert view.spin_height.value() == view.spin_height.minimum()
    view.set_height_cm(9999)
    assert view.spin_height.value() == view.spin_height.minimum()
    view.set_height_cm(30)  # 1–49 視為未設定
    assert view.spin_height.value() == view.spin_height.minimum()
    assert got == []


def test_height_unset_emits_zero_and_arrow_up_reaches_minimum_valid(view):
    got = []
    view.height_cm_signal.connect(got.append)
    view.spin_height.setValue(170)
    view.spin_height.setValue(view.spin_height.minimum())
    assert got == [170, 0]
    view.spin_height.stepUp()  # 從「未設定」往上一格不會卡在 1–49
    assert got[-1] == 50


def test_height_wheel_ignored_without_focus(view):
    from PyQt6.QtCore import QPoint, QPointF, Qt
    from PyQt6.QtGui import QWheelEvent
    view.spin_height.setValue(170)
    got = []
    view.height_cm_signal.connect(got.append)
    ev = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0), QPoint(0, 120),
                     Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                     Qt.ScrollPhase.NoScrollPhase, False)
    assert not view.spin_height.hasFocus()
    view.spin_height.wheelEvent(ev)
    assert view.spin_height.value() == 170
    assert got == []
    assert not ev.isAccepted()  # 事件交給外層捲動區
