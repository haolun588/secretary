import os
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt6.QtWidgets")
from PyQt6.QtCore import Qt  # noqa: E402
from PyQt6.QtWidgets import QLabel  # noqa: E402

from services.task_store import TaskStore  # noqa: E402
from task_fakes import FakeAuth, FakeTasksClient, http_error, raw  # noqa: E402
from ui import todo_view  # noqa: E402
from ui.styles import app_stylesheet  # noqa: E402
from ui.todo_view import TodoView, notes_tooltip, soften_long_runs  # noqa: E402

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def days_ago(n):
    return (NOW - timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def build(remote=None, manual=False, load=True):
    auth = FakeAuth(manual=manual)
    client = FakeTasksClient()
    client.remote = remote if remote is not None else []
    store = TaskStore(auth, client=client, now_func=lambda: NOW)
    if load and not manual:
        store.refresh()
    view = TodoView(store)
    return auth, client, store, view


@pytest.fixture(autouse=True)
def _qapp(_session_qapplication):
    return _session_qapplication


@pytest.fixture
def made(request):
    created = []

    def factory(**kw):
        result = build(**kw)
        created.append(result)
        return result

    yield factory
    for _auth, _client, store, view in created:
        store.set_active(False)
        view.hide()
        view.deleteLater()


def row_texts(view):
    return [r.label.text().replace("\u200b", "") for r in view._rows.values()
            if r.property("done") == "false"]


def labels_text(view):
    return [w.text() for w in view.findChildren(QLabel)]


# ---------------------------------------------------------------- 無 store

def test_view_without_store_is_safe(made):
    view = TodoView(None)
    view.show()
    assert view.input.isEnabled() is False and view.add_btn.isEnabled() is False
    assert any(t == todo_view.EMPTY_TEXT for t in labels_text(view))
    assert not view.banner.isVisibleTo(view)
    view.on_refresh_clicked()
    view.on_banner_clicked()
    view.on_clear_completed()
    view.on_add_clicked()
    view.begin_edit("x")
    view.hide()
    view.deleteLater()


# ---------------------------------------------------------------- 顯示

def test_header_count_status_and_rows(made):
    auth, client, store, view = made(remote=[raw("a", "甲", position="2"), raw("b", "乙", position="1")])
    assert view.count_label.text() == "2 項"
    assert view.status_label.text() == "已同步"
    assert row_texts(view) == ["乙", "甲"]


def test_empty_and_loading_texts(made):
    auth, client, store, view = made(manual=True)
    store.refresh()  # 首次載入中
    assert todo_view.LOADING_TEXT in labels_text(view)
    assert todo_view.EMPTY_TEXT not in labels_text(view)
    auth.run_next()
    assert todo_view.EMPTY_TEXT in labels_text(view)
    assert todo_view.LOADING_TEXT not in labels_text(view)


def test_load_failure_before_first_load_does_not_claim_empty(made):
    auth, client, store, view = made(load=False)
    client.fail = TimeoutError()
    store.refresh()
    assert todo_view.EMPTY_TEXT not in labels_text(view)
    assert todo_view.LOAD_FAILED_TEXT in labels_text(view)
    assert view.banner.isVisibleTo(view)


def test_untitled_children_and_plain_text(made):
    remote = [raw("p", "<b>父</b>", position="1"), raw("c", "子", parent="p", position="2"),
              raw("u", "   ", position="3")]
    auth, client, store, view = made(remote=remote)
    texts = row_texts(view)
    assert texts == ["<b>父</b>", "子", todo_view.UNTITLED]
    assert view._rows["p"].label.textFormat() == Qt.TextFormat.PlainText
    assert view._rows["p"].label.wordWrap()
    assert (view._rows["c"].layout().contentsMargins().left()
            > view._rows["p"].layout().contentsMargins().left())


def test_notes_tooltip_is_html_escaped(made):
    assert notes_tooltip("") == "" and notes_tooltip("   ") == ""
    tip = notes_tooltip("<script>alert(1)</script> & 備註")
    assert "<script>" not in tip
    assert "&lt;script&gt;" in tip and "&amp;" in tip
    assert len(notes_tooltip("x" * 5000)) < 700
    auth, client, store, view = made(remote=[raw("a", "甲", notes="<img src=x>")])
    assert "<img" not in view._rows["a"].label.toolTip()
    assert "&lt;img" in view._rows["a"].label.toolTip()


def test_long_string_does_not_widen_layout(made):
    long_title = "A" * 300
    auth, client, store, view = made(remote=[raw("a", long_title), raw("b", "短")])
    view.resize(700, 500)
    view.show()
    view.layout().activate()
    from PyQt6.QtCore import QEvent
    from PyQt6.QtWidgets import QApplication
    QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
    view.content_layout.activate()
    viewport = view.scroll.viewport()
    row = view._rows["a"]
    assert row.label.minimumSizeHint().width() < 500  # 長字串可換行，不會撐開最小寬度
    assert view.content.minimumSizeHint().width() <= viewport.width()
    assert soften_long_runs("A" * 300).replace("\u200b", "") == "A" * 300
    assert soften_long_runs("short words only") == "short words only"


def test_accessible_names_and_focus(made):
    auth, client, store, view = made(remote=[raw("a", "甲"),
                                             raw("d", "乙", status="completed", completed=days_ago(1))])
    view.set_completed_open(True)
    for widget in (view.input, view.add_btn, view.refresh_btn, view.completed_toggle, view.clear_btn):
        assert widget.accessibleName()
    for tid in ("a", "d"):
        row = view._rows[tid]
        assert row.check.accessibleName() and row.delete.accessibleName()
        assert row.check.focusPolicy() != Qt.FocusPolicy.NoFocus
        assert row.delete.focusPolicy() != Qt.FocusPolicy.NoFocus
    assert view._rows["a"].label.accessibleName()
    assert view._rows["a"].label.focusPolicy() != Qt.FocusPolicy.NoFocus


# ---------------------------------------------------------------- 啟用輪詢

def test_show_and_hide_toggle_active(made):
    auth, client, store, view = made()
    assert not store.is_active
    view.show()
    assert store.is_active and store._timer.isActive()
    view.hide()
    assert not store.is_active and not store._timer.isActive()


# ---------------------------------------------------------------- 新增

def test_add_success_clears_input_and_refocuses(made, monkeypatch):
    auth, client, store, view = made()
    focus = []
    monkeypatch.setattr(view.input, "setFocus", lambda *a: focus.append(1))
    view.input.setText("買牛奶")
    view.input.returnPressed.emit()
    assert view.input.text() == ""
    assert row_texts(view) == ["買牛奶"]
    assert focus
    assert view.input.isEnabled()


def test_add_blank_does_nothing(made):
    auth, client, store, view = made()
    view.input.setText("   ")
    view.on_add_clicked()
    assert not any(c[0] == "insert" for c in client.calls)


def test_add_failure_keeps_text(made):
    auth, client, store, view = made()
    client.fail = RuntimeError("x")
    view.input.setText("買牛奶")
    view.add_btn.click()
    assert view.input.text() == "買牛奶"
    assert view.input.isEnabled() and view.add_btn.isEnabled()
    assert row_texts(view) == []


def test_add_in_progress_disables_input(made):
    auth, client, store, view = made(manual=True)
    store.refresh()
    auth.run_next()
    view.input.setText("一")
    view.on_add_clicked()
    assert store.is_adding
    assert not view.input.isEnabled() and not view.add_btn.isEnabled()
    auth.run_next()
    assert view.input.isEnabled()
    assert view.input.text() == ""


# ---------------------------------------------------------------- 勾選 / 刪除

def test_check_completes_and_restore(made):
    auth, client, store, view = made(remote=[raw("a", "甲")])
    view._rows["a"].check.click()
    assert row_texts(view) == []
    assert "已完成 1（最近 30 天）" == view.completed_toggle.text()
    assert not any(r.property("done") == "true" for r in view._rows.values())  # 預設收合
    view.set_completed_open(True)
    done_row = view._rows["a"]
    assert done_row.label.font().strikeOut()
    client.remote = [raw("a", "甲", status="completed", completed=days_ago(0))]
    done_row.check.click()
    assert row_texts(view) == ["甲"]
    patches = [c for c in client.calls if c[0] == "patch"]
    assert patches[-1][2] == {"status": "needsAction", "completed": None}


def test_delete_without_children_no_confirm(made, monkeypatch):
    auth, client, store, view = made(remote=[raw("a", "甲")])
    monkeypatch.setattr(view, "confirm_delete_with_children",
                        lambda t: pytest.fail("不應詢問"))
    view._rows["a"].delete.click()
    assert row_texts(view) == []


def test_delete_with_children_confirms(made, monkeypatch):
    remote = [raw("p", "父", position="1"), raw("c", "子", parent="p", position="2")]
    auth, client, store, view = made(remote=remote)
    asked = []
    monkeypatch.setattr(view, "confirm_delete_with_children", lambda t: asked.append(t["id"]) or False)
    view._rows["p"].delete.click()
    assert asked == ["p"] and not any(c[0] == "delete" for c in client.calls)
    monkeypatch.setattr(view, "confirm_delete_with_children", lambda t: True)
    view._rows["p"].delete.click()
    assert any(c == ("delete", "p") for c in client.calls)
    assert row_texts(view) == []


def test_pending_row_buttons_disabled(made):
    auth, client, store, view = made(remote=[raw("a", "甲")], manual=True)
    store.refresh()
    auth.run_next()
    view._rows["a"].check.click()
    assert not view._rows["a"].check.isEnabled() and not view._rows["a"].delete.isEnabled()
    auth.run_next()
    assert row_texts(view) == []


def test_confirm_dialog_texts(made, monkeypatch):
    captured = {}

    class Fake:
        class DialogCode:
            Accepted = 1

        def __init__(self, **kw):
            captured.update(kw)

        def exec(self):
            return 0

    monkeypatch.setattr(todo_view, "ConfirmDialog", Fake)
    auth, client, store, view = made()
    assert view.confirm_clear_completed(3) is False
    assert "Google Tasks" in captured["message"] and "3" in captured["heading"]
    assert view.confirm_delete_with_children({"id": "p"}) is False
    assert "子工作" in captured["message"]


# ---------------------------------------------------------------- 已完成區

def test_completed_section_collapse_and_clear(made, monkeypatch):
    remote = [raw("o", "未完成"),
              raw("d1", "完成一", status="completed", completed=days_ago(1)),
              raw("d2", "完成二", status="completed", completed=days_ago(2))]
    auth, client, store, view = made(remote=remote)
    assert view.completed_toggle.text() == "已完成 2（最近 30 天）"
    assert "d1" not in view._rows
    view.completed_toggle.click()
    assert "d1" in view._rows and "d2" in view._rows
    view.completed_toggle.click()
    assert "d1" not in view._rows

    monkeypatch.setattr(view, "confirm_clear_completed", lambda n: False)
    view.clear_btn.click()
    assert not any(c[0] == "delete" for c in client.calls)
    monkeypatch.setattr(view, "confirm_clear_completed", lambda n: True)
    view.clear_btn.click()
    assert sorted(c[1] for c in client.calls if c[0] == "delete") == ["d1", "d2"]
    assert not view.completed_header.isVisibleTo(view)  # 沒有已完成項目，區塊消失
    assert row_texts(view) == ["未完成"]


def test_completed_header_hidden_when_none(made):
    auth, client, store, view = made(remote=[raw("o", "甲")])
    assert not view.completed_header.isVisibleTo(view)


# ---------------------------------------------------------------- 橫幅

def test_needs_auth_banner_hides_list_and_disables_input(made):
    auth, client, store, view = made(remote=[raw("a", "甲")])
    auth.has_tasks_access = False
    auth.auth_state_changed.emit(True)
    assert view.banner.isVisibleTo(view)
    assert view.banner_label.text() == todo_view.NEEDS_AUTH_TEXT
    assert view.banner_btn.text() == "重新授權" and view.banner_btn.isEnabled()
    assert not view.scroll.isVisibleTo(view)
    assert not view.input.isEnabled() and not view.add_btn.isEnabled()
    view.banner_btn.click()
    assert auth.authorize_calls == 1


def test_authorizing_banner_disables_button(made):
    auth, client, store, view = made()
    auth.has_tasks_access = False
    auth.auth_state_changed.emit(True)
    auth.sync_state_changed.emit("authorizing", "")
    assert view.banner_label.text() == todo_view.AUTHORIZING_TEXT
    assert not view.banner_btn.isEnabled()
    auth.has_tasks_access = True
    auth.auth_state_changed.emit(True)  # 授權失敗或完成後復原
    assert not view.banner.isVisibleTo(view)
    assert view.scroll.isVisibleTo(view)


def test_offline_banner_mentions_stale_data_and_retries(made):
    auth, client, store, view = made(remote=[raw("a", "甲")])
    client.fail = TimeoutError()
    store.refresh()
    assert view.banner.isVisibleTo(view)
    assert todo_view.STALE_NOTE in view.banner_label.text()
    assert view.banner_btn.text() == "重試"
    assert row_texts(view) == ["甲"]
    client.fail = None
    view.banner_btn.click()
    assert not view.banner.isVisibleTo(view)
    assert view.status_label.text() == "已同步"


# ---------------------------------------------------------------- 行內編輯

def test_edit_enter_saves(made):
    auth, client, store, view = made(remote=[raw("a", "甲")])
    view._rows["a"].label.clicked.emit()
    assert view.is_editing()
    line = view.edit_line()
    assert line.text() == "甲"
    line.setText("  乙  ")
    line.returnPressed.emit()
    assert not view.is_editing()
    assert row_texts(view) == ["乙"]
    assert ("patch", "a", {"title": "乙"}) in client.calls


def test_edit_escape_cancels(made):
    auth, client, store, view = made(remote=[raw("a", "甲")])
    view.begin_edit("a")
    line = view.edit_line()
    line.setText("改")
    line.cancelled.emit()
    assert not view.is_editing()
    assert row_texts(view) == ["甲"]
    assert not any(c[0] == "patch" for c in client.calls)


def test_edit_focus_lost_saves_and_blank_or_same_cancels(made):
    auth, client, store, view = made(remote=[raw("a", "甲")])
    view.begin_edit("a")
    view.edit_line().setText("乙")
    view.edit_line().focus_lost.emit()
    assert row_texts(view) == ["乙"] and not view.is_editing()
    view.begin_edit("a")
    view.edit_line().setText("   ")
    view.edit_line().focus_lost.emit()
    assert not view.is_editing() and row_texts(view) == ["乙"]
    view.begin_edit("a")
    view.edit_line().focus_lost.emit()  # 沒改
    assert not view.is_editing()
    assert sum(1 for c in client.calls if c[0] == "patch") == 1


def test_edit_failure_keeps_box_and_focus_loss_does_not_resend(made):
    auth, client, store, view = made(remote=[raw("a", "甲")])
    client.fail_ids["a"] = RuntimeError("x")
    view.begin_edit("a")
    line = view.edit_line()
    line.setText("乙")
    line.returnPressed.emit()
    assert view.is_editing() and line.text() == "乙" and not line.isReadOnly()
    patches = lambda: sum(1 for c in client.calls if c[0] == "patch")  # noqa: E731
    assert patches() == 1
    # 錯誤對話框造成的失焦，不可再自動送出同一內容（否則無限迴圈）
    for _ in range(3):
        line.focus_lost.emit()
    assert patches() == 1 and view.is_editing() and line.text() == "乙"
    # 使用者改了內容後失焦：可以送出
    line.setText("丙")
    line.focus_lost.emit()
    assert patches() == 2
    # 明確按 Enter：同一內容也可重試
    client.fail_ids.clear()
    line.setText("丙")
    line.returnPressed.emit()
    assert not view.is_editing() and row_texts(view) == ["丙"]


def test_edit_failure_dialog_focus_loss_during_error_handler(made, monkeypatch):
    """模擬 main.py 的錯誤對話框：operation_failed 處理中立刻發生失焦。"""
    auth, client, store, view = made(remote=[raw("a", "甲")])
    client.fail_ids["a"] = RuntimeError("x")
    patches = lambda: sum(1 for c in client.calls if c[0] == "patch")  # noqa: E731
    store.operation_failed.connect(lambda *_: view.edit_line().focus_lost.emit())  # 在 view 之後連接
    view.begin_edit("a")
    view.edit_line().setText("乙")
    view.edit_line().returnPressed.emit()
    assert patches() == 1
    assert view.is_editing() and view.edit_line().text() == "乙"


def test_tasks_changed_during_edit_does_not_destroy_box(made):
    auth, client, store, view = made(remote=[raw("a", "甲"), raw("b", "乙", position="2")])
    view.begin_edit("a")
    line = view.edit_line()
    line.setText("編輯中的內容")
    client.remote = [raw("a", "甲"), raw("b", "乙", position="2"), raw("c", "新來的", position="3")]
    store.refresh()
    assert view.is_editing() and view.edit_line() is line
    assert line.text() == "編輯中的內容"
    assert "c" in view._rows  # 其他列照常更新，只有編輯中的那列原封保留
    assert view._rows["a"].layout().indexOf(line) >= 0 and line.text() == "編輯中的內容"
    line.cancelled.emit()
    assert row_texts(view) == ["甲", "乙", "新來的"]


def test_edit_not_allowed_while_pending_or_for_completed(made):
    auth, client, store, view = made(
        remote=[raw("a", "甲"), raw("d", "乙", status="completed", completed=days_ago(1))], manual=True)
    store.refresh()
    auth.run_next()
    view.set_completed_open(True)
    view.begin_edit("d")
    assert not view.is_editing()
    store.delete("a")
    view.begin_edit("a")
    assert not view.is_editing()


# ---------------------------------------------------------------- 重建

def test_rebuild_keeps_scroll_position_and_deletes_safely(made):
    remote = [raw(f"t{i}", f"項目 {i}", position=f"{i:04d}") for i in range(40)]
    auth, client, store, view = made(remote=remote)
    view.resize(700, 400)
    view.show()
    view.layout().activate()
    bar = view.scroll.verticalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(bar.maximum() // 2)
    position = bar.value()
    client.remote = remote[:39]
    # 在被點的按鈕自己的 signal 處理中重建（同步 store）：不得崩潰
    view._rows["t39"].delete.click()
    assert bar.value() == position
    assert "t39" not in view._rows


def test_styles_and_no_hex_in_todo_view():
    css = app_stylesheet()
    assert "TodoRow" in css and "TodoCheck" in css
    source = open(todo_view.__file__, encoding="utf-8").read()
    import re
    assert not re.search(r"#[0-9a-fA-F]{6}|rgba?\(", source)
    assert not re.search("[\U0001F300-\U0001FAFF\u2600-\u27BF]", source)
