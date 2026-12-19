import errno
import importlib.util
import os
import socket
import sys

import pytest
from google_auth_oauthlib.flow import WSGITimeoutError

from services import google_client


class _Req:
    def __init__(self, result):
        self._result = result

    def execute(self):
        return self._result


class _FakeEvents:
    def __init__(self, pages):
        self._pages = pages
        self.calls = []

    def list(self, **kwargs):
        self.calls.append(kwargs)
        return _Req(self._pages[len(self.calls) - 1])


class _FakeService:
    def __init__(self, pages):
        self.ev = _FakeEvents(pages)

    def events(self):
        return self.ev


def test_list_events_merges_pages():
    service = _FakeService([
        {"items": [{"id": "1"}, {"id": "2"}], "nextPageToken": "tok"},
        {"items": [{"id": "3"}]},
    ])
    items = google_client.list_events(
        service, "2026-03-01T00:00:00+08:00", "2026-04-01T00:00:00+08:00"
    )
    assert [i["id"] for i in items] == ["1", "2", "3"]
    first, second = service.ev.calls
    assert "pageToken" not in first
    assert second["pageToken"] == "tok"
    for call in (first, second):
        assert call["timeMin"] == "2026-03-01T00:00:00+08:00"
        assert call["timeMax"] == "2026-04-01T00:00:00+08:00"
        assert call["singleEvents"] is True
        assert call["calendarId"] == "primary"


def test_list_events_empty():
    service = _FakeService([{}])
    assert google_client.list_events(service, "a", "b") == []


def test_import_has_no_socket_side_effects():
    """以獨立名稱載入一份 google_client 副本（不進 sys.modules），socket 全域狀態不得被改"""
    getaddrinfo = socket.getaddrinfo
    timeout = socket.getdefaulttimeout()
    spec = importlib.util.spec_from_file_location("_gc_copy", google_client.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert "_gc_copy" not in sys.modules
    assert socket.getaddrinfo is getaddrinfo
    assert socket.getaddrinfo.__module__ == "socket"
    assert socket.getdefaulttimeout() == timeout


# ---- run_oauth_flow ----

class _FakeCreds:
    valid = True

    def to_json(self):
        return "{}"


class _FakeFlow:
    def __init__(self, behaviors):
        self.behaviors = list(behaviors)
        self.ports = []

    def run_local_server(self, **kwargs):
        self.ports.append(kwargs["port"])
        assert "timeout_seconds" in kwargs
        behavior = self.behaviors.pop(0)
        if isinstance(behavior, BaseException):
            raise behavior
        return behavior


@pytest.fixture
def oauth_env(tmp_path, monkeypatch):
    cred_file = tmp_path / "credentials.json"
    cred_file.write_text("{}", encoding="utf-8")
    holder = {}

    class FakeInstalledAppFlow:
        @staticmethod
        def from_client_secrets_file(path, scopes):
            return holder["flow"]

    monkeypatch.setattr(google_client, "InstalledAppFlow", FakeInstalledAppFlow)
    return holder, str(cred_file), str(tmp_path / "token.json")


def test_oauth_port_in_use_retries_with_random_port_once(oauth_env):
    holder, cred, token = oauth_env
    for err_no in (errno.EADDRINUSE, 10048):
        holder["flow"] = _FakeFlow([OSError(err_no, "in use"), _FakeCreds()])
        creds = google_client.run_oauth_flow(cred, token, timeout=5)
        assert isinstance(creds, _FakeCreds)
        assert holder["flow"].ports == [8080, 0]
    assert os.path.exists(token)


def test_oauth_bind_failure_twice_raises_auth_error(oauth_env):
    holder, cred, token = oauth_env
    holder["flow"] = _FakeFlow([OSError(errno.EADDRINUSE, "x"), OSError(errno.EADDRINUSE, "x")])
    with pytest.raises(google_client.AuthError):
        google_client.run_oauth_flow(cred, token, timeout=5)
    assert holder["flow"].ports == [8080, 0]


def test_oauth_timeout_raises_auth_error_without_retry(oauth_env):
    holder, cred, token = oauth_env
    holder["flow"] = _FakeFlow([WSGITimeoutError("timeout")])
    with pytest.raises(google_client.AuthError) as info:
        google_client.run_oauth_flow(cred, token, timeout=5)
    assert "逾時" in str(info.value)
    assert holder["flow"].ports == [8080]


def test_oauth_non_bind_oserror_does_not_retry(oauth_env):
    holder, cred, token = oauth_env
    holder["flow"] = _FakeFlow([OSError(errno.ECONNRESET, "fetch_token failed")])
    with pytest.raises(google_client.AuthError):
        google_client.run_oauth_flow(cred, token, timeout=5)
    assert holder["flow"].ports == [8080]


def test_oauth_none_or_invalid_creds_raises(oauth_env):
    holder, cred, token = oauth_env
    holder["flow"] = _FakeFlow([None])
    with pytest.raises(google_client.AuthError):
        google_client.run_oauth_flow(cred, token, timeout=5)
    invalid = _FakeCreds()
    invalid.valid = False
    holder["flow"] = _FakeFlow([invalid])
    with pytest.raises(google_client.AuthError):
        google_client.run_oauth_flow(cred, token, timeout=5)
    assert holder["flow"].ports == [8080]


def test_oauth_missing_credentials_file(tmp_path):
    with pytest.raises(google_client.AuthError):
        google_client.run_oauth_flow(str(tmp_path / "nope.json"), str(tmp_path / "t.json"))


# ---- save_token ----

def test_save_token_writes_content_atomically(tmp_path):
    class Creds:
        def to_json(self):
            return '{"token": "abc"}'

    path = tmp_path / "sub" / "token.json"
    google_client.save_token(Creds(), str(path))
    assert path.read_text(encoding="utf-8") == '{"token": "abc"}'
    assert [p.name for p in path.parent.iterdir()] == ["token.json"]  # 無殘留暫存檔
    # 覆寫既有檔
    class Creds2(Creds):
        def to_json(self):
            return '{"token": "def"}'
    google_client.save_token(Creds2(), str(path))
    assert path.read_text(encoding="utf-8") == '{"token": "def"}'
    assert [p.name for p in path.parent.iterdir()] == ["token.json"]


def test_save_token_failure_keeps_old_file_and_cleans_tmp(tmp_path):
    class Bad:
        def to_json(self):
            raise ValueError("boom")

    path = tmp_path / "token.json"
    path.write_text("old", encoding="utf-8")
    with pytest.raises(ValueError):
        google_client.save_token(Bad(), str(path))
    assert path.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["token.json"]


# ---- scopes / token ----

import json  # noqa: E402

import httplib2  # noqa: E402
from google.oauth2.credentials import Credentials  # noqa: E402
from googleapiclient.errors import HttpError  # noqa: E402

CAL = google_client.CALENDAR_SCOPE
TASKS = google_client.TASKS_SCOPE


def _write_token(path, scopes="__omit__", **extra):
    info = {"token": "tok", "refresh_token": "rt", "client_id": "cid", "client_secret": "cs",
            "expiry": "2000-01-01T00:00:00Z"}
    if scopes != "__omit__":
        info["scopes"] = scopes
    info.update(extra)
    path.write_text(json.dumps(info), encoding="utf-8")


def test_scopes_constants():
    assert google_client.SCOPES == [CAL, TASKS]
    assert TASKS == "https://www.googleapis.com/auth/tasks"


def test_load_old_calendar_only_token_keeps_calendar_scope(tmp_path):
    path = tmp_path / "token.json"
    _write_token(path, [CAL])
    creds = google_client.load_credentials(str(path))
    assert creds is not None
    assert list(creds.scopes) == [CAL]
    assert not google_client.has_tasks_scope(creds)
    # 續約時送出的 scope 也只有日曆（否則 Google 會 invalid_scope）
    google_client.save_token(creds, str(path))
    again = google_client.load_credentials(str(path))
    assert list(again.scopes) == [CAL]
    assert not google_client.has_tasks_scope(again)


def test_load_token_without_scopes_is_calendar_only_and_refreshable(tmp_path):
    path = tmp_path / "token.json"
    _write_token(path)
    creds = google_client.load_credentials(str(path))
    assert creds is not None  # expired 但有 refresh_token，仍可續約
    assert list(creds.scopes) == [CAL]
    assert not google_client.has_tasks_scope(creds)
    google_client.save_token(creds, str(path))
    assert json.loads(path.read_text(encoding="utf-8"))["scopes"] == [CAL]


def test_load_token_with_both_scopes_has_tasks(tmp_path):
    path = tmp_path / "token.json"
    _write_token(path, [CAL, TASKS])
    creds = google_client.load_credentials(str(path))
    assert google_client.has_tasks_scope(creds)


def test_load_does_not_pass_module_scopes(tmp_path, monkeypatch):
    path = tmp_path / "token.json"
    _write_token(path, [CAL])
    seen = {}
    real = Credentials.from_authorized_user_info.__func__

    def spy(cls, info, scopes=None):
        seen["scopes"] = scopes
        return real(cls, info, scopes)

    monkeypatch.setattr(Credentials, "from_authorized_user_info", classmethod(spy))
    google_client.load_credentials(str(path))
    assert seen["scopes"] is None


def test_load_bad_token_returns_none(tmp_path):
    path = tmp_path / "token.json"
    path.write_text("not json", encoding="utf-8")
    assert google_client.load_credentials(str(path)) is None
    assert google_client.load_credentials(str(tmp_path / "missing.json")) is None


def test_has_tasks_scope_prefers_granted_scopes():
    class C:
        def __init__(self, scopes, granted):
            self.scopes = scopes
            self.granted_scopes = granted

    assert google_client.has_tasks_scope(None) is False
    assert google_client.has_tasks_scope(C(None, None)) is False
    assert google_client.has_tasks_scope(C([], [])) is False
    assert google_client.has_tasks_scope(C([CAL, TASKS], None)) is True
    assert google_client.has_tasks_scope(C([CAL], None)) is False
    # granted 優先：請求了 tasks 但使用者沒給
    assert google_client.has_tasks_scope(C([CAL, TASKS], [CAL])) is False
    assert google_client.has_tasks_scope(C([CAL], [CAL, TASKS])) is True


# ---- OAuth：部分授權 ----

def _scope_warning(granted):
    w = Warning("Scope has changed")
    w.new_scope = list(granted)
    w.old_scope = list(google_client.SCOPES)
    return w


def test_oauth_partial_grant_warning_becomes_auth_error_and_keeps_token(oauth_env):
    holder, cred, token = oauth_env
    with open(token, "w", encoding="utf-8") as f:
        f.write("old-token")
    holder["flow"] = _FakeFlow([_scope_warning([CAL])])
    with pytest.raises(google_client.AuthError) as info:
        google_client.run_oauth_flow(cred, token, timeout=5)
    assert str(info.value) == "未授予全部權限，請重新授權並勾選日曆與 Tasks"
    assert holder["flow"].ports == [8080]
    with open(token, encoding="utf-8") as f:
        assert f.read() == "old-token"


def test_oauth_relaxed_but_missing_granted_scopes_is_rejected(oauth_env):
    holder, cred, token = oauth_env
    creds = _FakeCreds()
    creds.granted_scopes = [CAL]
    holder["flow"] = _FakeFlow([creds])
    with pytest.raises(google_client.AuthError) as info:
        google_client.run_oauth_flow(cred, token, timeout=5)
    assert "未授予全部權限" in str(info.value)
    assert not os.path.exists(token)


def test_oauth_full_grant_is_saved(oauth_env):
    holder, cred, token = oauth_env
    creds = _FakeCreds()
    creds.granted_scopes = [CAL, TASKS]
    holder["flow"] = _FakeFlow([creds])
    assert google_client.run_oauth_flow(cred, token, timeout=5) is creds
    assert os.path.exists(token)


def test_oauth_other_warning_or_exception_is_not_misreported(oauth_env):
    holder, cred, token = oauth_env
    for err in (Warning("something else"), RuntimeError("boom")):
        holder["flow"] = _FakeFlow([err])
        with pytest.raises(google_client.AuthError) as info:
            google_client.run_oauth_flow(cred, token, timeout=5)
        assert "未授予全部權限" not in str(info.value)


# ---- Tasks API ----

def _http_error(status):
    return HttpError(httplib2.Response({"status": status}), b"{}")


class _TReq:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


class _FakeTasks:
    def __init__(self, open_pages, done_pages):
        self.pages = {False: list(open_pages), True: list(done_pages)}
        self.list_calls = []
        self.calls = []
        self.delete_error = None

    def list(self, **kw):
        self.list_calls.append(kw)
        return _TReq(lambda: self.pages[kw["showCompleted"]].pop(0))

    def insert(self, **kw):
        self.calls.append(("insert", kw))
        return _TReq(lambda: {"id": "new", "title": kw["body"]["title"]})

    def patch(self, **kw):
        self.calls.append(("patch", kw))
        return _TReq(lambda: {"id": kw["task"], **kw["body"]})

    def delete(self, **kw):
        self.calls.append(("delete", kw))

        def run():
            if self.delete_error is not None:
                raise self.delete_error
        return _TReq(run)


class _TService:
    def __init__(self, tasks):
        self._tasks = tasks

    def tasks(self):
        return self._tasks


def test_list_tasks_pages_both_queries_dedupes_and_skips_deleted():
    tasks = _FakeTasks(
        [{"items": [{"id": "a"}, {"id": "b"}], "nextPageToken": "p2"},
         {"items": [{"id": "c"}, {"id": "gone", "deleted": True}]}],
        [{"items": [{"id": "b", "status": "completed"}, {"id": "d"}], "nextPageToken": "q2"},
         {"items": [{"id": "e"}]}],
    )
    items = google_client.list_tasks(_TService(tasks), "2026-11-19T00:00:00.000Z")
    assert [i["id"] for i in items] == ["a", "b", "c", "d", "e"]  # b 去重，保留先出現者
    open_calls = [c for c in tasks.list_calls if c["showCompleted"] is False]
    done_calls = [c for c in tasks.list_calls if c["showCompleted"] is True]
    assert len(open_calls) == 2 and len(done_calls) == 2
    assert open_calls[1]["pageToken"] == "p2" and "pageToken" not in open_calls[0]
    assert done_calls[1]["pageToken"] == "q2"
    for call in open_calls + done_calls:
        assert call["tasklist"] == "@default"
        assert call["maxResults"] == 100
    for call in done_calls:
        assert call["showHidden"] is True
        assert call["completedMin"] == "2026-11-19T00:00:00.000Z"
    for call in open_calls:
        assert "completedMin" not in call


def test_insert_patch_delete_task():
    tasks = _FakeTasks([], [])
    service = _TService(tasks)
    assert google_client.insert_task(service, "買牛奶")["id"] == "new"
    assert tasks.calls[0] == ("insert", {"tasklist": "@default", "body": {"title": "買牛奶"}})
    google_client.patch_task(service, "t1", {"status": "needsAction", "completed": None})
    assert tasks.calls[1][1] == {"tasklist": "@default", "task": "t1",
                                 "body": {"status": "needsAction", "completed": None}}
    google_client.delete_task(service, "t1")
    assert tasks.calls[2] == ("delete", {"tasklist": "@default", "task": "t1"})


def test_delete_task_404_410_are_success_others_raise():
    tasks = _FakeTasks([], [])
    service = _TService(tasks)
    for status in (404, 410):
        tasks.delete_error = _http_error(status)
        google_client.delete_task(service, "x")
    tasks.delete_error = _http_error(500)
    with pytest.raises(HttpError):
        google_client.delete_task(service, "x")
    tasks.delete_error = TimeoutError()
    with pytest.raises(TimeoutError):
        google_client.delete_task(service, "x")


def test_build_tasks_service_uses_static_discovery_without_network():
    creds = Credentials(token="x")
    service = google_client.build_tasks_service(creds)
    assert hasattr(service.tasks(), "list")
    assert hasattr(google_client.build_service(creds), "events")
