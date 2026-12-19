from datetime import datetime, timedelta, timezone

import pytest
from google.auth.exceptions import RefreshError

from services import task_store as ts
from services.task_store import TaskStore, classify_error, normalize_title
from task_fakes import FakeAuth, FakeTasksClient, http_error, raw

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def days_ago(n):
    return (NOW - timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Rec:
    def __init__(self, store):
        self.changed = 0
        self.states = []
        self.ok = []
        self.failed = []
        store.tasks_changed.connect(self._changed)
        store.state_changed.connect(lambda s, m: self.states.append((s, m)))
        store.operation_succeeded.connect(lambda a, i: self.ok.append((a, i)))
        store.operation_failed.connect(lambda a, i, m: self.failed.append((a, i, m)))

    def _changed(self):
        self.changed += 1


def make(manual=False, remote=None):
    auth = FakeAuth(manual=manual)
    client = FakeTasksClient()
    client.remote = remote or []
    store = TaskStore(auth, client=client, now_func=lambda: NOW)
    rec = Rec(store)
    return auth, client, store, rec


def titles(tasks):
    return [t["title"] for t in tasks]


# ---------------------------------------------------------------- 純函式

def test_normalize_title():
    assert normalize_title("  買牛奶 ") == "買牛奶"
    assert normalize_title("a\nb\r\nc") == "a b c"
    assert normalize_title("a \n\n b") == "a b"
    assert normalize_title("  \n ") == ""
    assert normalize_title(None) == ""
    assert len(normalize_title("字" * 2000)) == 1024


def test_classify_error():
    assert classify_error(http_error(403, "accessNotConfigured"))[0] == "api_disabled"
    assert classify_error(http_error(403, api_status="SERVICE_DISABLED")) == ("api_disabled", "尚未啟用 Google Tasks API")
    assert classify_error(http_error(403, "insufficientPermissions"))[0] == "needs_auth"
    assert classify_error(http_error(403, api_status="ACCESS_TOKEN_SCOPE_INSUFFICIENT"))[0] == "needs_auth"
    assert classify_error(http_error(403, "rateLimitExceeded"))[0] == "error"
    assert classify_error(http_error(404))[0] == "gone"
    assert classify_error(http_error(410))[0] == "gone"
    assert classify_error(http_error(500))[0] == "error"
    assert classify_error(TimeoutError())[0] == "offline"
    assert classify_error(RefreshError("x"))[0] == "needs_auth"
    assert classify_error(RuntimeError("x"))[0] == "error"


# ---------------------------------------------------------------- 讀取與過濾

@pytest.fixture(autouse=True)
def _qapp(_session_qapplication):
    return _session_qapplication


def test_refresh_filters_due_and_orders_by_position():
    remote = [
        raw("a", "乙", position="0002"),
        raw("b", "甲", position="0001"),
        raw("c", "有期限", due="2026-12-25T00:00:00.000Z", position="0000"),
    ]
    auth, client, store, rec = make(remote=remote)
    store.refresh()
    assert titles(store.open_tasks()) == ["甲", "乙"]
    assert store.loaded and store.state == "ok"
    assert [s for s, _ in rec.states] == ["syncing", "ok"]
    # 有 due 的項目保留在原始快取（判斷子工作用），但不對外
    assert store._find("c") >= 0


def test_children_follow_parent_and_orphans_are_top_level():
    remote = [
        raw("p1", "父一", position="0001"),
        raw("p2", "父二", position="0002"),
        raw("c1", "子一", parent="p1", position="0001"),
        raw("c2", "子二", parent="p1", position="0002"),
        raw("c3", "子三", parent="p2", position="0001"),
        raw("pd", "有期限的父", due="2026-12-25T00:00:00.000Z", position="0003"),
        raw("o1", "孤兒", parent="pd", position="0004"),
    ]
    auth, client, store, rec = make(remote=remote)
    store.refresh()
    assert titles(store.open_tasks()) == ["父一", "子一", "子二", "父二", "子三", "孤兒"]
    assert store.has_children("p1") and not store.has_children("c1")
    assert store.has_children("pd")  # 有 due 的父項也算（原始快取）


def test_completed_recent_30_days_newest_first_and_no_due():
    remote = [
        raw("a", "舊", status="completed", completed=days_ago(31)),
        raw("b", "較舊", status="completed", completed=days_ago(5)),
        raw("c", "最新", status="completed", completed=days_ago(1)),
        raw("d", "有期限完成", status="completed", completed=days_ago(1), due="2026-12-01T00:00:00.000Z"),
        raw("e", "未完成"),
    ]
    auth, client, store, rec = make(remote=remote)
    store.refresh()
    assert titles(store.completed_tasks()) == ["最新", "較舊"]
    assert titles(store.open_tasks()) == ["未完成"]
    assert all(t["completed"] for t in store.completed_tasks())


def test_fetch_passes_completed_min_30_days():
    auth, client, store, rec = make()
    store.refresh()
    assert client.calls[0] == ("list", days_ago(30))


def test_returned_tasks_are_copies():
    auth, client, store, rec = make(remote=[raw("a", "甲")])
    store.refresh()
    store.open_tasks()[0]["title"] = "改"
    assert titles(store.open_tasks()) == ["甲"]


def test_refresh_without_access_only_sets_needs_auth():
    auth, client, store, rec = make()
    auth.has_tasks_access = False
    store.refresh()
    assert store.state == "needs_auth"
    assert client.calls == [] and rec.failed == []


def test_refresh_failure_keeps_old_list_and_does_not_toast():
    auth, client, store, rec = make(remote=[raw("a", "甲")])
    store.refresh()
    client.fail = TimeoutError()
    store.refresh()
    assert titles(store.open_tasks()) == ["甲"]
    assert store.state == "offline"
    assert rec.failed == []
    client.fail = http_error(403, "accessNotConfigured")
    store.refresh()
    assert store.state == "error" and store.message == "尚未啟用 Google Tasks API"
    client.fail = http_error(403, "insufficientPermissions")
    store.refresh()
    assert store.state == "needs_auth"
    assert titles(store.open_tasks()) == ["甲"]


def test_only_one_fetch_in_flight_and_refetch_not_lost():
    auth, client, store, rec = make(manual=True, remote=[raw("a", "甲")])
    store.refresh()
    store.refresh()
    store.refresh()
    assert len(auth.queue) == 1
    client.remote = [raw("a", "甲"), raw("b", "乙", position="0002")]
    auth.run_next()
    assert len(auth.queue) == 1  # 進行中收到的重抓請求，結束後補抓一次
    auth.run_next()
    assert titles(store.open_tasks()) == ["甲", "乙"]
    assert auth.queue == []


def test_stale_fetch_after_logout_is_discarded():
    auth, client, store, rec = make(manual=True, remote=[raw("a", "甲")])
    store.refresh()
    auth.auth_state_changed.emit(False)
    auth.run_next()
    assert store.open_tasks() == []
    assert not store.loaded
    assert store.state == "needs_auth"


# ---------------------------------------------------------------- 寫入

def test_add_success_inserts_first_with_google_data():
    auth, client, store, rec = make(remote=[raw("a", "甲")])
    store.refresh()
    assert store.add("  新\n事項 ") is True
    assert client.calls[-1] == ("insert", "新 事項")
    assert titles(store.open_tasks())[0] == "新 事項"
    assert store.open_tasks()[0]["id"] == "new1"
    assert rec.ok[-1] == ("add", "new1")
    assert not store.is_adding


def test_add_rejects_blank_and_ignores_reentry():
    auth, client, store, rec = make(manual=True)
    assert store.add("   \n ") is False
    assert rec.failed[-1][0] == "add"
    assert store.add("一") is True
    assert store.is_adding
    assert store.add("二") is False
    assert len(auth.queue) == 1
    auth.run_next()
    assert not store.is_adding


def test_add_failure_keeps_local_and_reports():
    auth, client, store, rec = make(remote=[raw("a", "甲")])
    store.refresh()
    client.fail = RuntimeError("x")
    store.add("新")
    assert titles(store.open_tasks()) == ["甲"]
    assert rec.failed[-1][:2] == ("add", "")
    assert not store.is_adding


def test_write_without_access_reports_needs_auth_without_calling_api():
    auth, client, store, rec = make()
    auth.has_tasks_access = False
    assert store.add("x") is False
    assert client.calls == []
    assert rec.failed[-1][0] == "add"
    assert store.state == "needs_auth"


def test_set_title_patches_and_updates_from_response():
    auth, client, store, rec = make(remote=[raw("a", "甲")])
    store.refresh()
    assert store.set_title("a", "  乙 ") is True
    assert client.calls[-1] == ("patch", "a", {"title": "乙"})
    assert titles(store.open_tasks()) == ["乙"]
    assert rec.ok[-1] == ("update", "a")
    assert store.set_title("a", "乙") is False   # 沒改
    assert store.set_title("a", "  ") is False
    assert rec.failed[-1][0] == "update"


def test_set_completed_and_reopen_bodies():
    auth, client, store, rec = make(remote=[raw("a", "甲")])
    store.refresh()
    store.set_completed("a", True)
    assert client.calls[-1] == ("patch", "a", {"status": "completed"})
    assert store.open_tasks() == [] and titles(store.completed_tasks()) == ["甲"]
    client.remote = [raw("a", "甲", status="completed", completed=days_ago(0))]
    store.set_completed("a", False)
    assert client.calls[-1] == ("patch", "a", {"status": "needsAction", "completed": None})
    assert titles(store.open_tasks()) == ["甲"] and store.completed_tasks() == []


def test_delete_success_and_failure():
    auth, client, store, rec = make(remote=[raw("a", "甲"), raw("b", "乙", position="0002")])
    store.refresh()
    client.fail_ids["b"] = RuntimeError("x")
    store.delete("b")
    assert titles(store.open_tasks()) == ["甲", "乙"]
    assert rec.failed[-1][:2] == ("delete", "b")
    assert not store.is_pending("b")
    del client.fail_ids["b"]
    store.delete("b")
    assert titles(store.open_tasks()) == ["甲"]
    assert rec.ok[-1] == ("delete", "b")


def test_same_id_pending_ignores_duplicate_ops():
    auth, client, store, rec = make(manual=True, remote=[raw("a", "甲")])
    store.refresh()
    auth.run_next()
    assert store.set_completed("a", True) is True
    assert store.is_pending("a")
    assert store.set_completed("a", True) is False
    assert store.delete("a") is False
    assert store.set_title("a", "乙") is False
    assert len(auth.queue) == 1
    auth.run_next()
    assert not store.is_pending("a")


def test_delete_or_complete_parent_refreshes():
    remote = [raw("p", "父"), raw("c", "子", parent="p", position="0002")]
    auth, client, store, rec = make(remote=remote)
    store.refresh()
    before = sum(1 for c in client.calls if c[0] == "list")
    client.remote = []
    store.delete("p")
    assert sum(1 for c in client.calls if c[0] == "list") == before + 1
    assert store.open_tasks() == []
    client.remote = [raw("p", "父"), raw("c", "子", parent="p", position="0002")]
    store.refresh()
    before = sum(1 for c in client.calls if c[0] == "list")
    store.set_completed("p", True)
    assert sum(1 for c in client.calls if c[0] == "list") == before + 1


def test_write_404_removes_local_and_refreshes_with_message():
    auth, client, store, rec = make(remote=[raw("a", "甲"), raw("b", "乙", position="0002")])
    store.refresh()
    client.remote = [raw("b", "乙", position="0002")]
    client.fail_ids["a"] = http_error(404)
    store.set_title("a", "新")
    assert titles(store.open_tasks()) == ["乙"]
    assert rec.failed[-1] == ("update", "a", "這個項目已不在 Google Tasks，清單已更新")
    assert sum(1 for c in client.calls if c[0] == "list") == 2


def test_write_failure_states_and_offline_recovery():
    auth, client, store, rec = make(remote=[raw("a", "甲")])
    store.refresh()
    client.fail = TimeoutError()
    store.add("x")
    assert store.state == "offline"
    assert rec.failed[-1][0] == "add"
    client.fail = None
    store.add("y")  # 離線狀態下仍允許嘗試寫入
    assert store.state == "ok"
    client.fail = http_error(403, "insufficientPermissions")
    store.add("z")
    assert store.state == "needs_auth"


# ---------------------------------------------------------------- 清除已完成

def test_clear_completed_deletes_each_shown_item_never_clear():
    remote = [
        raw("a", "完成一", status="completed", completed=days_ago(1)),
        raw("b", "完成二", status="completed", completed=days_ago(2)),
        raw("old", "太舊", status="completed", completed=days_ago(60)),
        raw("d", "有期限完成", status="completed", completed=days_ago(1), due="2026-12-01T00:00:00.000Z"),
        raw("o", "未完成"),
    ]
    auth, client, store, rec = make(remote=remote)
    store.refresh()
    assert store.clear_completed() is True
    deleted = [c[1] for c in client.calls if c[0] == "delete"]
    assert sorted(deleted) == ["a", "b"]
    assert not any(c[0] == "clear" for c in client.calls)
    assert store.completed_tasks() == []
    assert titles(store.open_tasks()) == ["未完成"]
    assert rec.ok[-1] == ("clear", "")
    assert not store.is_clearing


def test_clear_completed_skips_parent_with_open_children():
    remote = [
        raw("p", "完成父", status="completed", completed=days_ago(1)),
        raw("c", "未完成子", parent="p", position="0002"),
        raw("x", "完成單", status="completed", completed=days_ago(1)),
    ]
    auth, client, store, rec = make(remote=remote)
    store.refresh()
    store.clear_completed()
    assert [c[1] for c in client.calls if c[0] == "delete"] == ["x"]
    assert "完成父" in titles(store.completed_tasks())


def test_clear_completed_partial_failure_reports_count():
    remote = [raw(i, i, status="completed", completed=days_ago(1)) for i in ("a", "b", "c")]
    auth, client, store, rec = make(remote=remote)
    store.refresh()
    client.fail_ids["b"] = http_error(500)
    store.clear_completed()
    assert rec.failed[-1] == ("clear", "", "已清除 2 項，其餘失敗")
    assert titles(store.completed_tasks()) == ["b"]
    assert not store.is_pending("b") and not store.is_clearing


def test_clear_completed_nothing_to_do():
    auth, client, store, rec = make(remote=[raw("a", "甲")])
    store.refresh()
    assert store.clear_completed() is False
    assert not any(c[0] == "delete" for c in client.calls)


def test_clear_blocks_other_ops_on_same_ids_and_ignores_reentry():
    remote = [raw("a", "甲", status="completed", completed=days_ago(1))]
    auth, client, store, rec = make(manual=True, remote=remote)
    store.refresh()
    auth.run_next()
    assert store.clear_completed() is True
    assert store.is_clearing and store.is_pending("a")
    assert store.clear_completed() is False
    assert store.set_completed("a", False) is False
    auth.run_next()
    assert not store.is_clearing


# ---------------------------------------------------------------- session / 授權

def test_logout_clears_data_and_late_write_result_is_ignored():
    auth, client, store, rec = make(manual=True, remote=[raw("a", "甲")])
    store.refresh()
    auth.run_next()
    store.set_completed("a", True)
    store.add("新")
    assert store.is_pending("a") and store.is_adding
    auth.auth_state_changed.emit(False)
    assert store.open_tasks() == [] and not store.is_pending("a") and not store.is_adding
    ok_before = len(rec.ok)
    changed_before = rec.changed
    auth.run_next()   # 遲到的 patch 結果
    auth.run_next()   # 遲到的 insert 結果
    assert store.open_tasks() == [] and store.completed_tasks() == []
    assert len(rec.ok) == ok_before and rec.changed == changed_before
    assert store.state == "needs_auth"


def test_late_write_failure_after_session_change_still_reports_once():
    auth, client, store, rec = make(manual=True, remote=[raw("a", "甲")])
    store.refresh()
    auth.run_next()
    client.fail_ids["a"] = RuntimeError("x")
    store.delete("a")
    auth.auth_state_changed.emit(False)
    auth.run_next()
    assert len(rec.failed) == 1 and "未送出" not in rec.failed[0][2]   # 已送出的寫入：照實回報
    assert store.state != "error"


def test_auth_true_from_check_connection_keeps_data():
    auth, client, store, rec = make(remote=[raw("a", "甲")])
    store.refresh()
    auth.auth_state_changed.emit(True)
    assert titles(store.open_tasks()) == ["甲"]
    assert store.state == "ok"


def test_auth_true_without_tasks_scope_needs_auth():
    auth, client, store, rec = make()
    auth.has_tasks_access = False
    auth.auth_state_changed.emit(True)
    assert store.state == "needs_auth"


def test_auth_true_loads_when_active_and_not_loaded():
    auth, client, store, rec = make(remote=[raw("a", "甲")])
    auth.has_tasks_access = False
    store.set_active(True)
    assert store.state == "needs_auth" and not store.loaded
    auth.has_tasks_access = True
    auth.auth_state_changed.emit(True)
    assert titles(store.open_tasks()) == ["甲"]
    store.set_active(False)


def test_auth_success_may_switch_account_clears_old_data_and_refreshes():
    auth, client, store, rec = make(remote=[raw("a", "舊帳號")])
    store.set_active(True)
    assert titles(store.open_tasks()) == ["舊帳號"]
    client.remote = [raw("z", "新帳號")]
    auth.operation_succeeded.emit("auth")
    assert titles(store.open_tasks()) == ["新帳號"]
    store.set_active(False)


def test_auth_success_inactive_clears_without_fetch():
    auth, client, store, rec = make(remote=[raw("a", "舊")])
    store.refresh()
    n = len(client.calls)
    auth.operation_succeeded.emit("auth")
    assert store.open_tasks() == [] and len(client.calls) == n
    auth.operation_succeeded.emit("fetch")  # 其他 action 不影響
    assert len(client.calls) == n


def test_authorizing_state_and_recovery_after_failure():
    auth, client, store, rec = make(remote=[raw("a", "甲")])
    store.refresh()
    auth.sync_state_changed.emit("authorizing", "請在瀏覽器完成 Google 授權")
    assert store.state == "authorizing"
    auth.sync_state_changed.emit("error", "授權逾時")   # 其他狀態不影響
    assert store.state == "authorizing"
    auth.auth_state_changed.emit(True)     # EventStore 授權失敗後會再發目前授權狀態
    assert store.state == "ok"
    auth.sync_state_changed.emit("authorizing", "")
    auth.has_tasks_access = False
    auth.auth_state_changed.emit(True)
    assert store.state == "needs_auth"
    auth.sync_state_changed.emit("authorizing", "")
    auth.auth_state_changed.emit(False)
    assert store.state == "needs_auth"


def test_refresh_while_authorizing_does_not_call_api():
    auth, client, store, rec = make()
    auth.is_authorizing = True
    store.refresh()
    assert store.state == "authorizing" and client.calls == []


def test_authorize_delegates_to_auth_store():
    auth, client, store, rec = make()
    store.authorize()
    assert auth.authorize_calls == 1


# ---------------------------------------------------------------- 輪詢

def test_set_active_refreshes_and_controls_timer():
    auth, client, store, rec = make(remote=[raw("a", "甲")])
    assert not store._timer.isActive()
    store.set_active(True)
    assert store._timer.isActive()
    assert store._timer.interval() == ts.REFRESH_INTERVAL_MS == 5 * 60 * 1000
    assert len(client.calls) == 1
    store.set_active(True)   # 重複呼叫不再重抓
    assert len(client.calls) == 1
    store.set_active(False)
    assert not store._timer.isActive()
    store.set_active(True)
    assert len(client.calls) == 2
    store.set_active(False)


def test_log_does_not_contain_titles():
    import logging
    records = []

    class Collect(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage() + (record.exc_text or ""))

    root = logging.getLogger("secretary")
    handler = Collect(level=logging.DEBUG)
    root.addHandler(handler)
    try:
        auth, client, store, rec = make(remote=[raw("a", "機密標題")])
        store.refresh()
        client.fail = http_error(500)
        store.add("機密新增")
        store.set_title("a", "機密改名")
        client.fail = TimeoutError()
        store.refresh()
    finally:
        root.removeHandler(handler)
    assert records, "應至少有失敗日誌"
    assert "機密" not in "\n".join(records)
