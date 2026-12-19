"""
services/event_store.py
行程資料的單一來源（Single Source of Truth）。

- Google Calendar 為唯一資料來源；寫入成功後才更新本地清單，使用 Google 回傳的 id。
- 所有網路呼叫經由 runner 在背景執行緒執行（預設 ThreadPoolRunner，單一執行緒序列化），
  結果以 Qt signal 在主執行緒回報，不阻塞 UI。
- 失敗一律以 operation_failed 通知 UI，不可只寫日誌。
- 日誌不記錄行程標題等個資，僅記錄 id 與操作種類。
"""

import inspect
import os
import socket
import threading
from datetime import date

import httplib2
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.errors import HttpError
from PyQt6.QtCore import QObject, QRunnable, QThreadPool, Qt, pyqtSignal

from services import event_mapping as mapping
from services import google_client
from utils.logger import get_logger
from utils.paths import CREDENTIALS_PATH, TOKEN_PATH

logger = get_logger(__name__)

NOT_AUTHORIZED_MESSAGE = "尚未連線 Google 日曆，請先到設定頁授權"
NETWORK_MESSAGE = "網路連線逾時或離線"
SUPERSEDED_MESSAGE = "登入狀態已變更，這次操作未送出，請再試一次"


class _JobSignals(QObject):
    done = pyqtSignal(object)
    failed = pyqtSignal(object)  # Exception


class _Job(QRunnable):
    def __init__(self, fn):
        super().__init__()
        self.fn = fn
        self.signals = _JobSignals()  # 在主執行緒建立 → affinity 為主執行緒

    def run(self):
        try:
            result = self.fn()
        except Exception as e:
            self.signals.failed.emit(e)
            return
        self.signals.done.emit(result)


class ThreadPoolRunner:
    """在專屬 QThreadPool（最多 1 條執行緒）執行 fn，callback 回到建立者（主）執行緒。"""

    def __init__(self):
        self._pool = QThreadPool()
        self._pool.setMaxThreadCount(1)
        self._jobs = set()

    def __call__(self, fn, on_success, on_error):
        job = _Job(fn)
        job.setAutoDelete(False)
        self._jobs.add(job)

        def finish(callback, value):
            try:
                callback(value)
            finally:
                self._jobs.discard(job)

        job.signals.done.connect(
            lambda r: finish(on_success, r), Qt.ConnectionType.QueuedConnection
        )
        job.signals.failed.connect(
            lambda e: finish(on_error, e), Qt.ConnectionType.QueuedConnection
        )
        self._pool.start(job)

    def shutdown(self):
        self._pool.clear()
        self._pool.waitForDone(2000)


class DaemonThreadRunner:
    """每次呼叫開一條 daemon 執行緒執行 fn（用於可能長時間阻塞的 OAuth），
    不占用 ThreadPoolRunner 的執行緒，也不會卡住程式結束。callback 回到建立者（主）執行緒。"""

    def __init__(self):
        self._jobs = set()

    def __call__(self, fn, on_success, on_error):
        signals = _JobSignals()  # 在主執行緒建立 → affinity 為主執行緒
        self._jobs.add(signals)

        def finish(callback, value):
            try:
                callback(value)
            finally:
                self._jobs.discard(signals)

        signals.done.connect(
            lambda r: finish(on_success, r), Qt.ConnectionType.QueuedConnection
        )
        signals.failed.connect(
            lambda e: finish(on_error, e), Qt.ConnectionType.QueuedConnection
        )

        def target():
            try:
                result = fn()
            except Exception as e:
                signals.failed.emit(e)
                return
            signals.done.emit(result)

        threading.Thread(target=target, name="secretary-oauth", daemon=True).start()

    def shutdown(self):
        pass


class _Superseded(Exception):
    """排隊中的 job 在執行前，憑證已因登出或重新授權被換掉；結果不再有意義，一律靜默丟棄。"""


_STALE = object()  # fetch job 開始時發現已過期，不連網直接回傳


def _is_network_error(e):
    return (
        isinstance(e, (TimeoutError, socket.timeout, OSError, httplib2.HttpLib2Error, TransportError))
        and not isinstance(e, google_client.AuthError)
    )


def describe_error(e):
    """把例外轉成給使用者看的中文訊息"""
    if isinstance(e, google_client.AuthError):
        return str(e)
    if isinstance(e, RefreshError):
        return "Google 授權已失效，請重新授權"
    if isinstance(e, HttpError):
        status = getattr(getattr(e, "resp", None), "status", None)
        if status in (401, 403):
            return f"Google 拒絕存取（HTTP {status}），請確認授權狀態"
        return f"Google 伺服器回應錯誤（HTTP {status}）"
    if _is_network_error(e):
        return NETWORK_MESSAGE
    return f"發生未預期的錯誤（{type(e).__name__}）"


class EventStore(QObject):
    events_changed = pyqtSignal(list)
    sync_state_changed = pyqtSignal(str, str)   # state, message
    operation_failed = pyqtSignal(str, str)     # action, 中文訊息
    operation_succeeded = pyqtSignal(str)       # action
    auth_state_changed = pyqtSignal(bool)
    credentials_invalid = pyqtSignal()          # 授權失效（RefreshError）清憑證時，先於 auth_state_changed(False) 發出

    def __init__(self, client=google_client, runner=None, token_path=TOKEN_PATH,
                 credentials_path=CREDENTIALS_PATH, oauth_runner=None, parent=None):
        super().__init__(parent)
        self._client = client
        self._runner = runner if runner is not None else ThreadPoolRunner()
        self._oauth_runner = oauth_runner if oauth_runner is not None else DaemonThreadRunner()
        self._token_path = token_path
        self._credentials_path = credentials_path
        self._creds = None
        self._invalid_creds = None  # 因 RefreshError 被清掉的憑證（排隊中的舊 job 據此回報授權失效）
        self._token_guard = threading.RLock()  # 保護 _creds 的替換與 token 檔的刪除／寫回
        self._events = []
        self._range = None
        self._fetch_gen = 0
        self._authorizing = False

    # ---- 查詢 ----
    def events(self):
        return [dict(e) for e in self._events]

    @property
    def is_authenticated(self):
        return self._creds is not None

    @property
    def is_authorizing(self):
        return self._authorizing

    # ---- 內部工具 ----
    def _emit_events(self):
        self.events_changed.emit(self.events())

    def _find(self, event_id):
        for i, ev in enumerate(self._events):
            if ev.get("id") == event_id:
                return i
        return -1

    def _save_if_current(self, creds):
        """只有目前憑證才能寫回 token 檔；已登出、被換掉或授權進行中時略過。
        檢查與寫入在同一把鎖內，和登出刪檔、授權成功換憑證互斥。"""
        with self._token_guard:
            if self._creds is not creds or self._authorizing:
                return False
            self._client.save_token(creds, self._token_path)
            return True

    def _make_job(self, op, is_stale=None, build=None):
        """建立背景工作：續約 → 建 service → 執行 op；結束時 token 有變就寫回。
        runner 為單一執行緒，所以 creds 的 refresh 與寫檔不會競態。
        build 為 service 建構函式（預設 Calendar；待辦傳 client.build_tasks_service）。"""
        creds = self._creds
        client = self._client
        token_path = self._token_path
        build_fn = build if build is not None else client.build_service
        guarded = "save" in inspect.signature(client.refresh_if_needed).parameters

        def job():
            if is_stale is not None and is_stale():
                return _STALE
            if self._creds is not creds:
                # 排隊期間憑證已被清掉或換掉：授權失效要如實回報，其餘（登出、重新授權）靜默丟棄
                if self._creds is None and self._invalid_creds is creds:
                    e = RefreshError("授權已失效")
                    e._secretary_creds = creds
                    raise e
                raise _Superseded()
            try:
                if guarded:
                    client.refresh_if_needed(creds, token_path, save=self._save_if_current)
                else:
                    client.refresh_if_needed(creds, token_path)
                token_before = creds.token
                try:
                    service = build_fn(creds)
                    return op(service)
                finally:
                    if creds.token != token_before:
                        try:
                            self._save_if_current(creds)
                        except Exception:
                            logger.exception("寫回 token 失敗")
            except RefreshError as e:
                e._secretary_creds = creds  # 標記是哪一份憑證失效，避免舊 job 清掉新憑證
                raise
        return job

    def handle_credentials_error(self, e):
        """RefreshError 代表授權已失效：清除憑證並發出 credentials_invalid、auth_state_changed(False)。
        若該錯誤來自舊憑證（之後已重新授權換成新的），不清除。回傳是否有清除。"""
        if not isinstance(e, RefreshError):
            return False
        with self._token_guard:
            if self._creds is None:
                return False
            used = getattr(e, "_secretary_creds", None)
            if used is not None and used is not self._creds:
                return False
            self._invalid_creds = self._creds
            self._creds = None
        self.credentials_invalid.emit()
        self.auth_state_changed.emit(False)
        return True

    # ---- 供 TaskStore 使用（憑證與單一執行緒 runner 由本類別獨家持有）----
    @property
    def has_tasks_access(self):
        if self._creds is None:
            return False
        check = getattr(self._client, "has_tasks_scope", None)
        return bool(check(self._creds)) if check is not None else False

    def run_tasks_job(self, op, on_success, on_error):
        """在同一條背景執行緒（與日曆 API 序列化）執行 op(tasks_service)。
        失敗時先呼叫 on_error（呼叫端以目前的 session 回報一次），再處理 RefreshError：
        清憑證並讓日曆徽章也顯示錯誤。"""
        if self._creds is None:
            on_error(google_client.AuthError(NOT_AUTHORIZED_MESSAGE))
            return

        def failed(e):
            on_error(e)
            if self.handle_credentials_error(e):
                self.sync_state_changed.emit("error", describe_error(e))

        self._runner(self._make_job(op, build=self._client.build_tasks_service), on_success, failed)

    def _fail(self, action, e, sync_state=None):
        if isinstance(e, _Superseded):
            # job 開始前憑證已因登出／重新授權被換掉，這次操作根本沒送出：寫入要提示，fetch/check 靜默。
            # 不可把同步狀態改成 error。
            logger.info(f"{action}：憑證已更換，排隊中的操作未送出")
            if action in ("add", "update", "delete"):
                self.operation_failed.emit(action, SUPERSEDED_MESSAGE)
            return
        logger.error(
            f"{action} 失敗：{type(e).__name__}",
            exc_info=(type(e), e, e.__traceback__),
        )
        message = describe_error(e)
        self.handle_credentials_error(e)
        if sync_state is None:
            sync_state = "offline" if _is_network_error(e) else "error"
        self.sync_state_changed.emit(sync_state, message)
        self.operation_failed.emit(action, message)

    def _require_auth(self, action):
        if self._creds is None:
            self.operation_failed.emit(action, NOT_AUTHORIZED_MESSAGE)
            return False
        return True

    # ---- 啟動 / 授權 ----
    def start(self):
        """背景靜默載入 token；有效則開始拉取資料。"""
        def on_success(creds):
            self._creds = creds
            self.auth_state_changed.emit(creds is not None)
            if creds is not None:
                self.refresh()
            else:
                self.sync_state_changed.emit("idle", "尚未授權 Google 日曆")

        def on_error(e):
            logger.error(f"載入 token 失敗：{type(e).__name__}")
            self._creds = None
            self.auth_state_changed.emit(False)
            self.sync_state_changed.emit("idle", "尚未授權 Google 日曆")

        client, token_path = self._client, self._token_path
        self._runner(lambda: client.load_credentials(token_path), on_success, on_error)

    def authorize(self):
        """互動式 OAuth（背景）；進行中再呼叫會被忽略。"""
        if self._authorizing:
            return
        self._authorizing = True
        self.sync_state_changed.emit("authorizing", "請在瀏覽器完成 Google 授權")

        def on_success(creds):
            with self._token_guard:
                self._authorizing = False
                self._creds = creds
                self._invalid_creds = None
            try:
                # OAuth 存檔在背景執行緒；此處在鎖內再存一次，確保檔案是新憑證（不被舊 job 蓋掉）
                self._save_if_current(creds)
            except Exception:
                logger.exception("授權後寫回 token 失敗")
            self.auth_state_changed.emit(True)
            self.operation_succeeded.emit("auth")
            self.refresh()

        def on_error(e):
            self._authorizing = False
            self._fail("auth", e, sync_state="error")
            self.auth_state_changed.emit(self.is_authenticated)

        client, cred_path, token_path = self._client, self._credentials_path, self._token_path
        # OAuth 可能阻塞數分鐘，使用獨立 daemon 執行緒，不占用 API pool
        self._oauth_runner(lambda: client.run_oauth_flow(cred_path, token_path), on_success, on_error)

    def check_connection(self):
        if self._creds is None:
            # 未授權屬正常狀態，不視為錯誤，只回報授權狀態
            self.auth_state_changed.emit(False)
            return
        client = self._client

        def on_success(_):
            self.auth_state_changed.emit(True)
            self.operation_succeeded.emit("check")

        def on_error(e):
            # 網路錯誤（offline）不改授權狀態；RefreshError 由 _fail 清除憑證並發 False
            self._fail("check", e)

        self._runner(self._make_job(client.check_connection), on_success, on_error)

    def logout(self):
        """刪除本機 token、清空資料（本機檔案操作，在主執行緒執行）。"""
        with self._token_guard:
            try:
                os.remove(self._token_path)
            except FileNotFoundError:
                pass
            except OSError:
                logger.exception("刪除 token 失敗")
            self._creds = None
            self._invalid_creds = None
        self._events = []
        self._fetch_gen += 1  # 讓進行中的 fetch 結果失效
        self._emit_events()
        self.auth_state_changed.emit(False)
        self.sync_state_changed.emit("idle", "已登出")

    # ---- 範圍 / 拉取 ----
    def set_range(self, start_date, end_exclusive):
        new_range = (start_date, end_exclusive)
        if new_range == self._range:
            return
        self._range = new_range
        if self.is_authenticated:
            self.refresh()

    def ensure_month(self, year, month):
        start, end = mapping.month_range(year, month)
        self.set_range(start, end)

    def refresh(self):
        if not self._require_auth("fetch"):
            return
        if self._range is None:
            today = date.today()
            self._range = mapping.month_range(today.year, today.month)
        self._fetch_gen += 1
        gen = self._fetch_gen
        rng = self._range
        client = self._client
        time_min = mapping.to_rfc3339(rng[0])
        time_max = mapping.to_rfc3339(rng[1])
        self.sync_state_changed.emit("syncing", "同步中")

        def on_success(items):
            if items is _STALE or gen != self._fetch_gen:
                logger.info("丟棄過期的拉取結果")
                return
            mapped = []
            for item in items:
                try:
                    mapped.append(mapping.from_google(item))
                except Exception:
                    logger.warning(f"略過無法解析的事件，id={item.get('id')}")
            self._events = mapped
            self._emit_events()
            self.sync_state_changed.emit("ok", "已同步")
            self.operation_succeeded.emit("fetch")

        def on_error(e):
            if gen != self._fetch_gen:
                return
            self._fail("fetch", e)

        self._runner(
            self._make_job(
                lambda s: client.list_events(s, time_min, time_max),
                is_stale=lambda: gen != self._fetch_gen,
            ),
            on_success, on_error,
        )

    # ---- 寫入 ----
    def add_event(self, data):
        if not self._require_auth("add"):
            return
        client = self._client
        body = mapping.to_google_body(data)

        def on_success(item):
            self._events.append(mapping.from_google(item))
            self._emit_events()
            self.operation_succeeded.emit("add")

        self._runner(
            self._make_job(lambda s: client.insert_event(s, body)),
            on_success, lambda e: self._fail("add", e),
        )

    def update_event(self, event_id, data):
        if not self._require_auth("update"):
            return
        index = self._find(event_id)
        if index < 0:
            self.operation_failed.emit("update", "找不到要更新的行程，請重新整理後再試")
            return
        patch = mapping.build_patch_body(self._events[index], data)
        if not patch:
            self.operation_succeeded.emit("update")
            return
        client = self._client

        def on_success(item):
            i = self._find(event_id)
            if i >= 0:
                self._events[i] = mapping.from_google(item)
                self._emit_events()
            self.operation_succeeded.emit("update")

        self._runner(
            self._make_job(lambda s: client.patch_event(s, event_id, patch)),
            on_success, lambda e: self._fail("update", e),
        )

    def delete_event(self, event_id):
        if not self._require_auth("delete"):
            return
        client = self._client

        def on_success(_):
            i = self._find(event_id)
            if i >= 0:
                del self._events[i]
                self._emit_events()
            self.operation_succeeded.emit("delete")

        self._runner(
            self._make_job(lambda s: client.delete_event(s, event_id)),
            on_success, lambda e: self._fail("delete", e),
        )

    def shutdown(self):
        for runner in (self._runner, self._oauth_runner):
            shutdown = getattr(runner, "shutdown", None)
            if shutdown is not None:
                shutdown()

