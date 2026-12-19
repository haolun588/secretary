"""EventStore + TaskStore + TodoView 真實物件的整合測試：假 client、可手動控制的 runner，不連網。"""
import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import pytest
from google.auth.exceptions import RefreshError
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtGui import QFocusEvent
from PyQt6.QtWidgets import QApplication

from services import google_client as gc
from services.event_store import EventStore
from services.task_store import TaskStore
from task_fakes import FakeTasksClient, http_error, raw
from ui.todo_view import TodoView

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def ago(n):
    return (NOW - timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Creds:
    def __init__(self, token="t"):
        self.token = token


class Client(FakeTasksClient):
    """日曆＋Tasks 合併的假 client。"""

    def __init__(self, token_path=None):
        super().__init__()
        self.token_path = token_path
        self.expired = False
        self.new_creds = Creds("new")

    def load_credentials(self, path):
        return Creds("t")

    def refresh_if_needed(self, creds, token_path, save=None):
        if self.expired and save is not None:
            creds.token = creds.token + "+"
            save(creds)
        return False

    def save_token(self, creds, path):
        with open(path, "w", encoding="utf-8") as f:
            f.write(creds.token)

    def has_tasks_scope(self, creds):
        return True

    def build_service(self, creds):
        return 1

    def build_tasks_service(self, creds):
        return 1

    def list_events(self, *a):
        return []

    def run_oauth_flow(self, *a):
        return self.new_creds


class Env:
    def __init__(self, tmp_path, remote):
        self.queue = []
        self.client = Client()
        self.client.remote = list(remote)
        self.token = str(tmp_path / "token.json")
        self.es = EventStore(client=self.client, runner=self._run, oauth_runner=self._run,
                             token_path=self.token, credentials_path=str(tmp_path / "c.json"))
        self.ts = TaskStore(self.es, client=self.client, now_func=lambda: NOW)
        self.failed = []
        self.sync = []
        self.ts.operation_failed.connect(lambda *a: self.failed.append(a))
        self.es.sync_state_changed.connect(lambda s, m: self.sync.append(s))
        self.es.start()
        self.drain()
        self.view = TodoView(self.ts)
        self.view.resize(700, 500)
        self.view.show()
        self.drain()

    def _run(self, fn, ok, err):
        self.queue.append((fn, ok, err))

    def step(self):
        fn, ok, err = self.queue.pop(0)
        try:
            result = fn()
        except Exception as e:  # noqa: BLE001
            err(e)
            return
        ok(result)

    def drain(self):
        while self.queue:
            self.step()


@pytest.fixture
def env(tmp_path, _session_qapplication):
    created = []

    def make(remote=()):
        e = Env(tmp_path, remote)
        created.append(e)
        return e

    yield make
    for e in created:
        e.ts.set_active(False)
        e.view.hide()
        e.view.deleteLater()


def rows(view):
    return [r.label.text() for r in view._rows.values() if r.property("done") == "false"]


# ---------------------------------------------------------------- 1. RefreshError

def test_refresh_error_on_add_reports_exactly_once_and_ends_in_needs_auth(env):
    e = env([raw("a", "A")])
    e.client.fail = RefreshError("invalid_grant")
    e.sync.clear()
    e.view.input.setText("milk")
    e.view.on_add_clicked()
    e.drain()
    assert len(e.failed) == 1 and e.failed[0][0] == "add"
    assert e.ts.state == "needs_auth"
    assert e.es.is_authenticated is False
    assert not e.ts.is_adding and not e.ts._pending
    assert "error" in e.sync   # 日曆徽章不會停在「已同步」
    assert e.view.input.text() == "milk"


def test_refresh_error_each_queued_write_reports_once(env):
    e = env([raw("a", "A"), raw("b", "B", position="2")])
    e.client.fail = RefreshError("x")
    e.ts.set_completed("a", True)
    e.ts.delete("b")
    e.ts.add("new")
    assert len(e.queue) == 3
    e.drain()
    assert sorted(f[0] for f in e.failed) == ["add", "complete", "delete"]
    assert e.ts.state == "needs_auth" and not e.ts._pending and not e.ts.is_adding


def test_user_logout_with_queued_write_notifies_once(env):
    e = env([raw("a", "A")])
    e.ts.set_completed("a", True)
    e.es.logout()
    e.drain()
    assert len(e.failed) == 1 and "未送出" in e.failed[0][2]
    assert not [c for c in e.client.calls if c[0] == "patch"]
    assert e.ts.state == "needs_auth" and not e.ts._pending


def test_refresh_error_on_edit_moves_text_to_add_input(env):
    e = env([raw("a", "A")])
    e.view.begin_edit("a")
    e.view.edit_line().setText("long new text")
    e.client.fail = RefreshError("x")
    e.view.edit_line().returnPressed.emit()
    e.drain()
    assert len(e.failed) == 1 and e.failed[0][:2] == ("update", "a")
    assert not e.view.is_editing()
    assert e.view.input.text() == "long new text"
    assert e.ts.state == "needs_auth"


def test_refresh_error_edit_text_appended_when_input_has_text(env):
    e = env([raw("a", "A")])
    e.view.input.setText("already typed")
    e.view.begin_edit("a")
    e.view.edit_line().setText("edit text")
    e.client.fail = RefreshError("x")
    e.view.edit_line().returnPressed.emit()
    e.drain()
    assert e.view.input.text() == "already typed edit text"


# ---------------------------------------------------------------- 7. session reset

def test_logout_then_other_account_leaves_no_old_rows_or_edit(env):
    e = env([raw("a", "OLD-ACCOUNT")])
    e.client.fail_ids["a"] = RuntimeError("x")
    e.view.begin_edit("a")
    e.view.edit_line().setText("z")
    e.view.edit_line().returnPressed.emit()
    e.drain()
    assert e.view.is_editing()  # 失敗狀態停住
    e.es.logout()
    assert not e.view.is_editing()
    assert e.view.input.text() == ""   # 主動登出：未儲存文字清除
    e.client.remote = [raw("n", "NEW-ACCOUNT")]
    e.client.fail_ids.clear()
    e.es.authorize()
    e.drain()
    assert rows(e.view) == ["NEW-ACCOUNT"]
    assert [t["title"] for t in e.ts.open_tasks()] == ["NEW-ACCOUNT"]


# ---------------------------------------------------------------- 8. clear 中的 RefreshError

def test_refresh_error_inside_clear_reports_once_and_clears_creds(env):
    e = env([raw("p", "P", status="completed", completed=ago(1))])
    e.client.fail_ids["p"] = RefreshError("x")
    e.ts.clear_completed()
    e.drain()
    assert len(e.failed) == 1 and e.failed[0][0] == "clear"
    assert e.es.is_authenticated is False and e.ts.state == "needs_auth"
    assert not e.ts.is_clearing and not e.ts._pending


# ---------------------------------------------------------------- 9. token 檔

def test_old_job_does_not_resurrect_token_after_logout(env):
    e = env()
    e.client.expired = True
    e.ts.refresh()       # 排隊中的舊 job
    e.es.logout()
    assert not os.path.exists(e.token)
    e.drain()
    assert not os.path.exists(e.token)


def test_old_job_does_not_overwrite_new_token_after_reauth(env):
    e = env()
    e.client.expired = True
    e.ts.refresh()
    e.es.authorize()     # oauth_runner 同樣排隊
    e.step()             # 舊 job（此時授權進行中、舊憑證仍是目前憑證）
    assert not os.path.exists(e.token)      # 授權進行中不寫回
    e.step()             # OAuth 完成，換成新憑證並寫入
    with open(e.token, encoding="utf-8") as f:
        assert f.read() == "new"
    e.client.expired = False
    e.drain()
    with open(e.token, encoding="utf-8") as f:
        assert f.read() == "new"


def test_current_creds_refresh_is_saved(env):
    e = env()
    e.client.expired = True
    e.ts.refresh()
    e.drain()
    with open(e.token, encoding="utf-8") as f:
        assert f.read() == "t+"


# ---------------------------------------------------------------- 10. 授權狀態

def test_fetch_result_does_not_override_authorizing_state_and_recovers(env):
    e = env([raw("a", "A")])
    e.ts.refresh()
    e.es.authorize()
    assert e.ts.state == "authorizing"
    e.step()   # 先前排隊的 fetch 完成
    assert e.ts.state == "authorizing"
    e.client.new_creds = None   # 授權失敗（run_oauth_flow 回傳 None 之外的失敗）
    e.queue.clear()
    e.es._authorizing = False
    e.es.auth_state_changed.emit(True)
    assert e.ts.state == "ok"


def test_clear_in_progress_disables_add_input(env):
    e = env([raw("p", "P", status="completed", completed=ago(1))])
    e.ts.clear_completed()
    e.view._update_input_state()
    assert not e.view.input.isEnabled() and not e.view.add_btn.isEnabled()
    e.drain()
    assert e.view.input.isEnabled()


# ---------------------------------------------------------------- 清除已完成（完整重抓複核）

def deleted(client):
    return [c[1] for c in client.calls if c[0] == "delete"]


def test_clear_skips_parent_with_completed_child_that_has_due(env):
    e = env([raw("p", "P", status="completed", completed=ago(1)),
             raw("k", "K", status="completed", completed=ago(1), due=ago(2), parent="p")])
    assert e.ts.clearable_completed_ids() == []   # 子工作有期限：父項不可清
    assert e.ts.clear_completed() is False
    assert deleted(e.client) == []


def test_clear_skips_parent_with_old_child_not_in_cache(env):
    e = env([raw("p", "P", status="completed", completed=ago(1)),
             raw("k", "K", status="completed", completed=ago(60), parent="p")])
    assert "k" not in [t["id"] for t in e.ts.completed_tasks()]  # 30 天前：快取沒有
    ids = e.ts.clearable_completed_ids()
    assert ids == ["p"]            # 快取看不到舊子工作
    e.ts.clear_completed(ids)
    e.drain()
    assert deleted(e.client) == []  # 完整重抓後發現有不在集合內的子工作：不刪
    assert "略過" in e.failed[-1][2]


def test_clear_deletes_children_before_parent_and_stops_on_child_failure(env):
    e = env([raw("p", "P", status="completed", completed=ago(1)),
             raw("c1", "C1", status="completed", completed=ago(1), parent="p"),
             raw("c2", "C2", status="completed", completed=ago(1), parent="p")])
    e.client.fail_ids["c2"] = http_error(500)
    e.ts.clear_completed()
    e.drain()
    assert deleted(e.client)[0] in ("c1", "c2") and "p" not in deleted(e.client)
    assert e.failed[-1][0] == "clear"
    e.client.fail_ids.clear()
    e.client.calls.clear()
    e.ts.refresh()
    e.drain()
    e.ts.clear_completed()
    e.drain()
    assert deleted(e.client)[-1] == "p"


def test_clear_stale_cache_item_reopened_or_given_due_is_not_deleted(env):
    e = env([raw("p", "P", status="completed", completed=ago(1)),
             raw("q", "Q", status="completed", completed=ago(1))])
    ids = e.ts.clearable_completed_ids()
    # 手機上 p 被重新開啟、q 被加上期限（快取已過期）
    e.client.remote = [raw("p", "P"), raw("q", "Q", status="completed", completed=ago(1), due=ago(-3))]
    e.ts.clear_completed(ids)
    e.drain()
    assert deleted(e.client) == []
    assert "沒有項目被清除" in e.failed[-1][2] and "2" in e.failed[-1][2]


def test_clear_only_deletes_confirmed_ids_when_list_changes_during_dialog(env):
    e = env([raw("a", "A", status="completed", completed=ago(1))])
    ids = e.ts.clearable_completed_ids()
    # 對話框開著時，又有兩項被完成並被輪詢抓進快取
    e.client.remote += [raw("b", "B", status="completed", completed=ago(0)),
                        raw("c", "C", status="completed", completed=ago(0))]
    e.ts.refresh()
    e.drain()
    e.ts.clear_completed(ids)
    e.drain()
    assert deleted(e.client) == ["a"]


def test_view_clear_flow_uses_ids_from_before_dialog(env, monkeypatch):
    e = env([raw("a", "A", status="completed", completed=ago(1))])
    shown = []

    def confirm(n):
        shown.append(n)
        e.client.remote += [raw("b", "B", status="completed", completed=ago(0))]
        e.ts.refresh()
        e.drain()
        return True

    monkeypatch.setattr(e.view, "confirm_clear_completed", confirm)
    e.view.on_clear_completed()
    e.drain()
    assert shown == [1] and deleted(e.client) == ["a"]


def test_view_clear_with_nothing_clearable_explains(env, monkeypatch):
    e = env([raw("p", "P", status="completed", completed=ago(1)), raw("k", "K", parent="p")])
    messages = []
    monkeypatch.setattr(e.view, "notify", lambda t, m: messages.append(m))
    monkeypatch.setattr(e.view, "confirm_clear_completed", lambda n: pytest.fail("不應詢問"))
    e.view.on_clear_completed()
    assert messages == ["已完成的項目都有未完成或有期限的子工作，無法清除"]


# ---------------------------------------------------------------- 單筆刪除

def test_delete_blocked_when_unknown_child_appeared(env):
    e = env([raw("p", "P")])
    e.client.remote.append(raw("n", "新子工作", parent="p", position="2"))   # 手機上新加，快取不知道
    e.ts.delete("p")
    e.drain()
    assert deleted(e.client) == []
    assert e.failed[-1][0] == "delete" and "子工作" in e.failed[-1][2]
    assert "n" in [t["id"] for t in e.ts.open_tasks()]   # 已重抓


def test_delete_blocked_when_due_added(env):
    e = env([raw("p", "P")])
    e.client.remote = [raw("p", "P", due=ago(-5))]
    e.ts.delete("p")
    e.drain()
    assert deleted(e.client) == [] and e.failed[-1][0] == "delete"


def test_delete_with_known_children_goes_through(env):
    e = env([raw("p", "P"), raw("c", "C", parent="p", position="2")])
    e.ts.delete("p", known_children=e.ts.child_ids("p"))
    e.drain()
    assert deleted(e.client) == ["p"] and e.failed == []


def test_view_passes_children_known_at_confirm_time(env, monkeypatch):
    e = env([raw("p", "P"), raw("c", "C", parent="p", position="2")])

    def confirm(task):
        e.client.remote.append(raw("n", "dialog 期間新增", parent="p", position="3"))
        return True

    monkeypatch.setattr(e.view, "confirm_delete_with_children", confirm)
    e.view._rows["p"].delete.click()
    e.drain()
    assert deleted(e.client) == []       # 對話框期間新增的子工作使用者不知道：不刪
    assert e.failed[-1][0] == "delete"


# ---------------------------------------------------------------- 編輯：項目被別處刪除

def test_edit_of_item_deleted_elsewhere_keeps_box_and_reports_each_enter(env):
    e = env([raw("a", "A"), raw("b", "B", position="2")])
    e.view.begin_edit("a")
    e.view.edit_line().setText("typed")
    e.client.remote = [raw("b", "B", position="2")]
    e.ts.refresh()
    e.drain()
    assert e.view.is_editing() and "a" in e.view._rows   # 輪詢移除了 a，但編輯框保留
    for n in (1, 2):
        e.view.edit_line().returnPressed.emit()
        e.drain()
        assert len(e.failed) == n and e.failed[-1][:2] == ("update", "a")
        assert e.view.is_editing() and e.view.edit_line().text() == "typed"
    e.view.edit_line().cancelled.emit()
    assert not e.view.is_editing() and "a" not in e.view._rows


def test_failed_edit_keeps_box_while_other_rows_update(env):
    e = env([raw("a", "A"), raw("b", "B", position="2")])
    e.client.fail_ids["a"] = RuntimeError("x")
    e.view.begin_edit("a")
    line = e.view.edit_line()
    line.setText("half")
    line.setCursorPosition(2)
    line.returnPressed.emit()
    e.drain()
    e.view._rows["b"].delete.click()
    e.drain()
    assert e.view.edit_line() is line and line.text() == "half" and line.cursorPosition() == 2
    assert "b" not in e.view._rows


# ---------------------------------------------------------------- 4. 真實 focus 事件

def send_focus_out(widget, reason):
    QApplication.sendEvent(widget, QFocusEvent(QEvent.Type.FocusOut, reason))


def test_popup_and_active_window_focus_out_do_not_submit_or_end(env):
    e = env([raw("a", "A")])
    e.view.begin_edit("a")
    line = e.view.edit_line()
    line.setText("half")
    for reason in (Qt.FocusReason.PopupFocusReason, Qt.FocusReason.ActiveWindowFocusReason):
        send_focus_out(line, reason)
        assert e.view.is_editing() and not e.queue
    assert not any(c[0] == "patch" for c in e.client.calls)
    send_focus_out(line, Qt.FocusReason.MouseFocusReason)   # 真的點到別處：儲存
    e.drain()
    assert any(c[0] == "patch" for c in e.client.calls)


# ---------------------------------------------------------------- 5. 新增完成時的焦點

def test_add_done_does_not_steal_focus_from_editing_row(env, monkeypatch):
    e = env([raw("a", "A")])
    e.view.input.setText("new")
    e.view.on_add_clicked()
    e.view.begin_edit("a")
    e.view.edit_line().setText("half")
    focus = []
    monkeypatch.setattr(e.view.input, "setFocus", lambda *a: focus.append(1))
    e.drain()
    assert e.view.is_editing() and not focus
    assert not any(c[0] == "patch" for c in e.client.calls)
    e.view.edit_line().cancelled.emit()
    e.view.input.setText("again")
    e.view.on_add_clicked()
    e.drain()
    assert focus   # 沒在編輯時才回到輸入框


# ---------------------------------------------------------------- 勾選與編輯

def test_check_click_during_edit_save_is_applied_after_rename(env):
    e = env([raw("a", "A")])
    e.view.begin_edit("a")
    e.view.edit_line().setText("renamed")
    e.view.edit_line().focus_lost.emit()      # 點勾選鈕前的失焦：儲存開始（等 Google 回應）
    assert e.ts.is_pending("a") and e.view.is_editing()
    row = e.view._rows["a"]
    assert row.check.isEnabled()
    row.check.click()                         # 此時點勾選
    e.drain()
    patches = [c[2] for c in e.client.calls if c[0] == "patch"]
    assert patches == [{"title": "renamed"}, {"status": "completed"}]
    assert e.ts.completed_tasks()[0]["title"] == "renamed"


def test_toggle_completed_section_while_editing_updates(env):
    e = env([raw("a", "A"), raw("d", "D", status="completed", completed=ago(1))])
    e.view.begin_edit("a")
    assert "d" not in e.view._rows
    e.view.toggle_completed()
    assert "d" in e.view._rows and e.view.is_editing()


# ---------------------------------------------------------------- 舊 token 續約（假 request）

def test_old_token_refresh_request_sends_only_calendar_scope(tmp_path):
    path = tmp_path / "old.json"
    json.dump({"token": "t", "refresh_token": "r", "client_id": "c", "client_secret": "s",
               "expiry": "2000-01-01T00:00:00Z", "scopes": [gc.CALENDAR_SCOPE]},
              open(path, "w", encoding="utf-8"))
    creds = gc.load_credentials(str(path))
    sent = {}

    def request(url, method="GET", headers=None, body=None, **kw):
        sent["scope"] = parse_qs(body.decode())["scope"]
        payload = json.dumps({"access_token": "x", "token_type": "Bearer", "expires_in": 3600,
                              "scope": gc.CALENDAR_SCOPE}).encode()
        return type("Resp", (), {"status": 200, "data": payload, "headers": {}})()

    creds.refresh(request)
    assert sent["scope"] == [gc.CALENDAR_SCOPE]
    gc.save_token(creds, str(path))
    again = gc.load_credentials(str(path))
    assert not gc.has_tasks_scope(again) and gc.has_tasks_scope(creds) is False


# ---------------------------------------------------------------- 第三輪：刪除、授權失敗、被取代、清除
def test_delete_parent_with_old_completed_child_not_in_cache_goes_through(env):
    e = env([raw("p", "P"), raw("k", "K", status="completed", completed=ago(60), parent="p")])
    assert "k" not in [t["id"] for t in e.ts.completed_tasks()]
    e.ts.delete("p")
    e.drain()
    assert deleted(e.client) == ["p"] and e.failed == []


def test_delete_blocked_by_old_completed_child_with_due_then_second_confirm_succeeds(env, monkeypatch):
    e = env([raw("p", "P"), raw("k", "K", status="completed", completed=ago(60), due=ago(70), parent="p")])
    asked = []
    monkeypatch.setattr(e.view, "confirm_delete_with_children", lambda t: asked.append(t) or True)
    e.view._rows["p"].delete.click()
    e.drain()
    assert asked == [] and deleted(e.client) == []          # 第一次：快取沒有子工作，直接送出但被擋下
    assert e.failed[-1][0] == "delete"
    assert e.ts.child_ids("p") == {"k"}                      # 重抓到的子工作已記下
    e.view._rows["p"].delete.click()
    e.drain()
    assert len(asked) == 1 and deleted(e.client) == ["p"]    # 第二次：出現確認框，確認後刪除成功
    assert e.ts.child_ids("p") == set()


def test_clear_skip_message_mentions_earlier_completed_children(env):
    e = env([raw("p", "P", status="completed", completed=ago(1)),
             raw("k", "K", status="completed", completed=ago(60), parent="p")])
    e.ts.clear_completed(e.ts.clearable_completed_ids())
    e.drain()
    assert "較早完成" in e.failed[-1][2]


def _edit_with_failure(e, error):
    # 不抽事件迴圈（會觸發其他測試遺留的 queued lambda 而崩潰）；用 focusOut 模擬清單隱藏造成的失焦
    e.view.begin_edit("a")
    line = e.view.edit_line()
    line.setText("新標題")
    e.client.fail = error
    line.returnPressed.emit()
    if e.view.is_editing():
        send_focus_out(e.view.edit_line(), Qt.FocusReason.OtherFocusReason)
    e.drain()
    if e.view.is_editing():
        send_focus_out(e.view.edit_line(), Qt.FocusReason.OtherFocusReason)
    e.drain()


def test_refresh_error_on_edit_reports_and_patches_once_with_real_focus(env):
    e = env([raw("a", "A")])
    _edit_with_failure(e, RefreshError("x"))
    assert len(e.failed) == 1
    assert len([c for c in e.client.calls if c[0] == "patch"]) == 1
    assert e.view.input.text() == "新標題"


def test_scope_403_on_edit_reports_once_and_keeps_text_editable(env):
    e = env([raw("a", "A")])
    _edit_with_failure(e, http_error(403, "insufficientPermissions"))
    assert len(e.failed) == 1
    assert len([c for c in e.client.calls if c[0] == "patch"]) == 1
    # 沒有 session_reset：文字還在編輯框或輸入框，不會遺失
    kept = e.view.edit_line().text() if e.view.is_editing() else e.view.input.text()
    assert kept == "新標題"


def test_calendar_write_superseded_by_logout_reports_once(env):
    e = env([])
    got = []
    e.es.operation_failed.connect(lambda *a: got.append(a))
    e.es.delete_event("e1")
    e.es.logout()
    e.drain()
    assert len(got) == 1 and "未送出" in got[0][1]
    assert "error" not in e.sync


def test_calendar_fetch_superseded_is_silent(env):
    e = env([])
    got = []
    e.es.operation_failed.connect(lambda *a: got.append(a))
    e.es.refresh()
    e.es.logout()
    e.drain()
    assert got == []


def test_todo_write_superseded_by_reauthorization_reports_once_and_new_session_clean(env):
    e = env([raw("a", "A")])
    e.ts.set_completed("a", True)
    e.es.authorize()
    oauth = e.queue.pop()           # 授權 job 先跑，先前排隊的寫入在 job 開始時被攔下
    e.queue.insert(0, oauth)
    e.drain()
    assert len(e.failed) == 1 and "未送出" in e.failed[0][2]
    assert not [c for c in e.client.calls if c[0] == "patch"]
    assert e.ts.state != "error"


def test_clear_treats_missing_items_as_removed_and_refreshes(env):
    e = env([raw("a", "A", status="completed", completed=ago(1)),
             raw("b", "B", status="completed", completed=ago(1))])
    ids = e.ts.clearable_completed_ids()
    e.client.remote = [t for t in e.client.remote if t["id"] != "a"]   # 別處已刪掉 a
    e.ts.clear_completed(ids)
    e.drain()
    assert deleted(e.client) == ["b"]
    assert e.ts.completed_tasks() == [] and e.failed == []


# ---------------------------------------------------------------- 搬移編輯文字到輸入框的細節
def test_unchanged_edit_text_is_not_moved_to_input(env):
    e = env([raw("a", "A")])
    e.view.begin_edit("a")
    e.view._on_session_reset(True)
    assert e.view.input.text() == ""
    e.view.begin_edit("a")
    e.view._stash_edit_to_input()
    assert e.view.input.text() == ""


def test_pending_rename_moved_text_removed_after_success(env):
    e = env([raw("a", "A")])
    e.view.input.setText("先前輸入")
    e.view.begin_edit("a")
    e.view.edit_line().setText("改名")
    e.view.edit_line().returnPressed.emit()
    e.es.authorize()                       # update job 在前，授權 job 在後
    assert e.ts.state == "authorizing"
    assert e.view.input.text() == "先前輸入 改名"
    e.step()                               # update 成功
    assert e.view.input.text() == "先前輸入"
    e.drain()


def test_pending_rename_moved_text_kept_if_user_changed_input(env):
    e = env([raw("a", "A")])
    e.view.begin_edit("a")
    e.view.edit_line().setText("改名")
    e.view.edit_line().returnPressed.emit()
    e.es.authorize()
    e.view.input.setText("改名 又加一點")
    e.step()
    assert e.view.input.text() == "改名 又加一點"
    e.drain()


def test_add_success_removes_only_sent_text_not_moved_text(env):
    e = env([raw("a", "A")])
    e.view.input.setText("新項目")
    e.view.on_add_clicked()                # 新增送出，等待回應
    e.view.begin_edit("a")
    e.view.edit_line().setText("改過")
    e.es.authorize()                       # 編輯文字被移到輸入框
    assert e.view.input.text() == "新項目 改過"
    e.step()                               # add 成功
    assert e.view.input.text() == "改過"
    e.drain()
