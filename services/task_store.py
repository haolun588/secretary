"""
services/task_store.py
待辦清單的單一來源：與 Google Tasks 雙向同步，只顯示「沒有期限」的項目。

- Google Tasks 為唯一資料來源；寫入成功後才更新本地清單，使用 Google 回傳的 id 與內容。
- 憑證與單一執行緒 runner 由 EventStore 獨家持有，所有 API 呼叫經 auth_store.run_tasks_job，
  與日曆 API 在同一條背景執行緒序列化（避免 token 續約競態）。TaskStore 不持有 creds。
- 原始快取保留有 due 的項目（判斷子工作用），對外只提供沒有 due 的複本。
- 登出或換帳號後（session 加一），舊 session 的結果一律不套用。
- 日誌不記錄待辦標題與 HttpError 內容等個資，僅記錄 id 與操作種類。
"""

import json
import re
from datetime import datetime, timedelta, timezone

from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from services import google_client
from services.event_store import NETWORK_MESSAGE, SUPERSEDED_MESSAGE, _is_network_error, _Superseded, describe_error
from utils.logger import get_logger

logger = get_logger(__name__)

REFRESH_INTERVAL_MS = 5 * 60 * 1000   # 頁面可見時的輪詢間隔
COMPLETED_DAYS = 30                   # 已完成項目只顯示最近幾天
TITLE_MAX = 1024                      # Google Tasks 標題長度上限

NEEDS_AUTH_MESSAGE = "待辦需要 Google Tasks 權限，請重新授權"
API_DISABLED_MESSAGE = "尚未啟用 Google Tasks API"
GONE_MESSAGE = "這個項目已不在 Google Tasks，清單已更新"
EMPTY_TITLE_MESSAGE = "請輸入待辦內容"
CHANGED_MESSAGE = "這個待辦在 Google Tasks 上已有變動（新的子工作或已設定期限），未刪除，清單已更新"
AUTH_LOST_MESSAGE = "Google 授權已失效，請重新授權"

_NEWLINE_RE = re.compile(r"\s*[\r\n]+\s*")
_API_DISABLED_REASONS = {"accessNotConfigured", "SERVICE_DISABLED"}
_SCOPE_REASONS = {"insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}


class _Blocked(Exception):
    """破壞性操作前重抓發現狀況與使用者確認時不同，中止且不刪除。"""

    def __init__(self, message, children=None):
        super().__init__(message)
        self.message = message
        self.children = set(children or ())  # 重抓到的子工作 id：記入 store，使用者再按刪除時會出現確認框


def normalize_title(text):
    """換行轉空白、去頭尾空白、截到 TITLE_MAX 字；全空白回傳空字串。"""
    text = _NEWLINE_RE.sub(" ", str(text or "")).strip()
    return text[:TITLE_MAX].strip()


def _http_status(e):
    return getattr(getattr(e, "resp", None), "status", None)


def _http_reasons(e):
    """從 HttpError 內容取出錯誤 reason（只用於分類，不記錄、不顯示）。"""
    reasons = set()
    try:
        content = e.content
        if isinstance(content, bytes):
            content = content.decode("utf-8", "replace")
        error = json.loads(content).get("error", {})
        for entry in error.get("errors", []) or []:
            reasons.add(entry.get("reason"))
        for entry in error.get("details", []) or []:
            if isinstance(entry, dict):
                reasons.add(entry.get("reason"))
        reasons.add(error.get("status"))
    except Exception:  # noqa: BLE001  內容不是 JSON 時視為沒有 reason
        pass
    reasons.discard(None)
    return reasons


def classify_error(e):
    """例外 -> (kind, 中文訊息)；kind 為 needs_auth / api_disabled / gone / blocked / offline / error。"""
    if isinstance(e, google_client.AuthError):
        return "needs_auth", str(e)
    if isinstance(e, _Blocked):
        return "blocked", e.message
    if isinstance(e, RefreshError):
        return "needs_auth", describe_error(e)
    if isinstance(e, HttpError):
        status = _http_status(e)
        if status == 403:
            reasons = _http_reasons(e)
            if reasons & _API_DISABLED_REASONS:
                return "api_disabled", API_DISABLED_MESSAGE
            if reasons & _SCOPE_REASONS:
                return "needs_auth", NEEDS_AUTH_MESSAGE
        if status in (404, 410):
            return "gone", GONE_MESSAGE
        return "error", describe_error(e)
    if _is_network_error(e):
        return "offline", NETWORK_MESSAGE
    return "error", describe_error(e)


def _parse_time(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _normalize_item(item):
    return {
        "id": item.get("id"),
        "title": item.get("title") or "",
        "notes": item.get("notes") or "",
        "completed": item.get("status") == "completed",
        "completed_at": item.get("completed"),
        "due": item.get("due"),
        "parent": item.get("parent"),
        "position": item.get("position") or "",
    }


def _utc_now():
    return datetime.now(timezone.utc)


class TaskStore(QObject):
    tasks_changed = pyqtSignal()
    state_changed = pyqtSignal(str, str)              # state, message
    operation_succeeded = pyqtSignal(str, str)        # action, task_id
    operation_failed = pyqtSignal(str, str, str)      # action, task_id, 中文訊息
    session_reset = pyqtSignal(bool)                  # 登出／換帳號／授權失效清空資料；True 表示未儲存的輸入應保留（授權失效）

    def __init__(self, auth_store, parent=None, client=google_client, now_func=_utc_now):
        super().__init__(parent)
        self._auth = auth_store
        self._client = client
        self._now = now_func
        self._items = []          # 原始快取（含有 due 的項目）
        self._loaded = False
        self._state = "needs_auth"
        self._message = ""
        self._active = False
        self._session = 0         # 登出或換帳號時加一，舊 session 的寫入結果不套用
        self._generation = 0      # 同上，用來丟棄過期的拉取結果
        self._fetching = False
        self._refetch_needed = False
        self._pending = set()
        self._adding = False
        self._clearing = False
        self._extra_children = {}     # task_id -> 重抓到、但快取看不到的子工作 id（刪除被擋下後記錄）
        self._creds_invalid = False   # EventStore 通知：接下來的 auth False 是授權失效，不是使用者登出

        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_INTERVAL_MS)
        self._timer.timeout.connect(self.refresh)

        invalid = getattr(auth_store, "credentials_invalid", None)
        if invalid is not None:
            invalid.connect(self._on_credentials_invalid)
        auth_store.auth_state_changed.connect(self._on_auth_state_changed)
        auth_store.operation_succeeded.connect(self._on_auth_operation)
        auth_store.sync_state_changed.connect(self._on_auth_sync_state)

    # ---- 查詢 ----
    @property
    def state(self):
        return self._state

    @property
    def message(self):
        return self._message

    @property
    def loaded(self):
        return self._loaded

    @property
    def is_active(self):
        return self._active

    @property
    def is_adding(self):
        return self._adding

    @property
    def is_clearing(self):
        return self._clearing

    def is_pending(self, task_id):
        return task_id in self._pending

    def has_children(self, task_id):
        return any(t["parent"] == task_id for t in self._items)

    def open_tasks(self):
        """未完成且沒有期限的項目：依 position 排序，子工作排在其父項後（父項不顯示時當頂層）。"""
        shown = [t for t in self._items if not t["completed"] and not t["due"]]
        ids = {t["id"] for t in shown}
        top, children = [], {}
        for t in sorted(shown, key=lambda x: x["position"]):
            parent = t["parent"]
            if parent in ids and parent != t["id"]:
                children.setdefault(parent, []).append(t)
            else:
                top.append(t)
        out, seen = [], set()

        def walk(task):
            if task["id"] in seen:
                return
            seen.add(task["id"])
            out.append(dict(task))
            for child in children.get(task["id"], []):
                walk(child)

        for t in top:
            walk(t)
        for t in shown:  # 父子循環等異常資料：仍要顯示，不丟失
            walk(t)
        return out

    def completed_tasks(self):
        """已完成且沒有期限、最近 COMPLETED_DAYS 天內完成的項目，完成時間新到舊。"""
        cutoff = self._now() - timedelta(days=COMPLETED_DAYS)
        min_dt = datetime.min.replace(tzinfo=timezone.utc)
        picked = []
        for t in self._items:
            if not t["completed"] or t["due"]:
                continue
            when = _parse_time(t["completed_at"])
            if when is not None:
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                if when < cutoff:
                    continue
            picked.append((when or min_dt, t))
        picked.sort(key=lambda pair: pair[0], reverse=True)
        return [dict(t) for _, t in picked]

    # ---- 狀態 ----
    def _set_state(self, state, message=""):
        if state == self._state and message == self._message:
            return
        self._state = state
        self._message = message
        self.state_changed.emit(state, message)

    def _has_access(self):
        return bool(getattr(self._auth, "has_tasks_access", False))

    def _reset_session(self, bump=True, keep_text=False):
        """登出或換帳號：清空資料與所有進行中的寫入記錄，舊結果之後一律丟棄。
        bump=False（授權失效）時不換 session：已送出的寫入之後失敗，仍要各回報一次。"""
        if bump:
            self._session += 1
        self._generation += 1
        self._items = []
        self._loaded = False
        self._pending.clear()
        self._adding = False
        self._clearing = False
        self._refetch_needed = False
        self._extra_children = {}
        self.tasks_changed.emit()
        self.session_reset.emit(bool(keep_text))

    # ---- 啟用 / 拉取 ----
    def set_active(self, active):
        """頁面可見時 True：立即 refresh 並每 REFRESH_INTERVAL_MS 輪詢；不可見時停止。"""
        active = bool(active)
        if active == self._active:
            return
        self._active = active
        if active:
            self._timer.start()
            self.refresh()
        else:
            self._timer.stop()

    def authorize(self):
        """轉呼叫 EventStore 的互動式授權（日曆與 Tasks 一併授權）。"""
        self._auth.authorize()

    @property
    def is_authorizing(self):
        return bool(getattr(self._auth, "is_authorizing", False))

    def refresh(self):
        if self.is_authorizing:
            self._set_state("authorizing", "請在瀏覽器完成 Google 授權")
            return
        if not self._has_access():
            self._set_state("needs_auth", NEEDS_AUTH_MESSAGE)
            return
        if self._fetching:
            self._refetch_needed = True  # 進行中的拉取可能早於剛完成的寫入，結束後再抓一次
            return
        self._fetching = True
        self._refetch_needed = False
        gen = self._generation
        client = self._client
        completed_min = (self._now() - timedelta(days=COMPLETED_DAYS)).astimezone(
            timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self._set_state("syncing", "同步中")

        def on_success(items):
            self._fetching = False
            if gen == self._generation:
                self._items = [_normalize_item(i) for i in items if i.get("id")]
                self._loaded = True
                self.tasks_changed.emit()
                if not self.is_authorizing:
                    self._set_state("ok", "已同步")
            else:
                logger.info("丟棄過期的待辦拉取結果")
            self._after_fetch()

        def on_error(e):
            self._fetching = False
            if gen == self._generation:
                kind, message = classify_error(e)
                logger.error(f"待辦 fetch 失敗：{type(e).__name__}（{kind}）")
                if not self.is_authorizing:
                    self._apply_error_state(kind, message)
            self._after_fetch()

        self._auth.run_tasks_job(lambda s: client.list_tasks(s, completed_min), on_success, on_error)

    def _after_fetch(self):
        if self._refetch_needed:
            self._refetch_needed = False
            self.refresh()

    def _apply_error_state(self, kind, message):
        if kind == "needs_auth":
            self._set_state("needs_auth", message)
        elif kind == "offline":
            self._set_state("offline", message)
        else:
            self._set_state("error", message)

    # ---- 寫入共用 ----
    def _can_write(self, action, task_id):
        if not self._has_access():
            self._set_state("needs_auth", NEEDS_AUTH_MESSAGE)
            self.operation_failed.emit(action, task_id, NEEDS_AUTH_MESSAGE)
            return False
        return True

    def _find(self, task_id):
        for i, t in enumerate(self._items):
            if t["id"] == task_id:
                return i
        return -1

    def _mark_write_ok(self):
        if self._state in ("offline", "error"):
            self._set_state("ok", "已同步")

    def _stale_failure(self, action, task_id, e):
        """舊 session 的寫入失敗：不動本地與狀態，只提示一次。
        job 開始前就被攔下（憑證已換）的才說「未送出」；已在執行的照實回報錯誤。"""
        if isinstance(e, _Superseded):
            message = SUPERSEDED_MESSAGE
        else:
            kind, message = classify_error(e)
            logger.error(f"待辦 {action} 失敗（舊 session）：{type(e).__name__}（{kind}），id={task_id or '-'}")
        self.operation_failed.emit(action, task_id, message)

    def _write_failed(self, action, task_id, e):
        """寫入失敗：分類、更新狀態並提示；404/410 代表手機上已刪，移除本地並重抓。"""
        kind, message = classify_error(e)
        logger.error(f"待辦 {action} 失敗：{type(e).__name__}（{kind}），id={task_id or '-'}")
        if kind == "gone":
            i = self._find(task_id)
            if i >= 0:
                del self._items[i]
                self.tasks_changed.emit()
            self.refresh()
        elif kind == "blocked":
            if getattr(e, "children", None):
                self._extra_children[task_id] = set(e.children)
            self.refresh()
        elif kind != "error":
            self._apply_error_state(kind, message)
        self.operation_failed.emit(action, task_id, message)

    def _write_one(self, action, task_id, op, apply):
        """對單一已存在項目的寫入：同 id 進行中忽略、session 過期丟棄結果。"""
        if task_id in self._pending:
            return False
        if self._find(task_id) < 0:
            if action != "delete":  # 刪除已不存在的項目等於已完成，不必提示
                self.operation_failed.emit(action, task_id, GONE_MESSAGE)
            return False
        if not self._can_write(action, task_id):
            return False
        self._pending.add(task_id)
        session = self._session

        def on_success(result):
            if session != self._session:
                return
            self._pending.discard(task_id)
            apply(result)
            self._mark_write_ok()
            self.operation_succeeded.emit(action, task_id)

        def on_error(e):
            if session != self._session:
                self._stale_failure(action, task_id, e)
                return
            self._pending.discard(task_id)
            self._write_failed(action, task_id, e)

        self._auth.run_tasks_job(op, on_success, on_error)
        return True

    # ---- 寫入 ----
    def add(self, title):
        title = normalize_title(title)
        if not title:
            self.operation_failed.emit("add", "", EMPTY_TITLE_MESSAGE)
            return False
        if self._adding or self._clearing:
            return False
        if not self._can_write("add", ""):
            return False
        self._adding = True
        session = self._session
        client = self._client

        def on_success(item):
            if session != self._session:
                return
            self._adding = False
            task = _normalize_item(item)
            self._items.insert(0, task)
            self.tasks_changed.emit()
            self._mark_write_ok()
            self.operation_succeeded.emit("add", task["id"])

        def on_error(e):
            if session != self._session:
                self._stale_failure("add", "", e)
                return
            self._adding = False
            self._write_failed("add", "", e)

        self._auth.run_tasks_job(lambda s: client.insert_task(s, title), on_success, on_error)
        return True

    def _replace(self, task_id, item):
        i = self._find(task_id)
        if i >= 0:
            self._items[i] = _normalize_item(item)
            self.tasks_changed.emit()

    def set_title(self, task_id, title):
        title = normalize_title(title)
        if not title:
            self.operation_failed.emit("update", task_id, EMPTY_TITLE_MESSAGE)
            return False
        i = self._find(task_id)
        if i >= 0 and self._items[i]["title"] == title:
            return False
        client = self._client

        def apply(item):
            self._replace(task_id, item)

        return self._write_one("update", task_id,
                               lambda s: client.patch_task(s, task_id, {"title": title}), apply)

    def set_completed(self, task_id, completed):
        completed = bool(completed)
        i = self._find(task_id)
        if i >= 0 and self._items[i]["completed"] == completed:
            return False
        client = self._client
        body = {"status": "completed"} if completed else {"status": "needsAction", "completed": None}

        def apply(item):
            had_children = self.has_children(task_id)
            self._replace(task_id, item)
            if had_children:
                self.refresh()

        return self._write_one("complete" if completed else "reopen", task_id,
                               lambda s: client.patch_task(s, task_id, body), apply)

    def child_ids(self, task_id):
        """原始快取中該項目的子工作 id（含有期限的）；刪除確認時傳給 delete 作為「使用者已知」的集合。"""
        return {t["id"] for t in self._items if t["parent"] == task_id} | self._extra_children.get(task_id, set())

    def delete(self, task_id, known_children=None):
        """刪除單一項目。背景 op 先重抓完整清單：若出現使用者沒被告知的子工作，或項目已被加上期限，
        就不刪、回報並重抓。known_children 為確認時已知的子工作 id（預設為目前快取中的）。"""
        client = self._client
        known = set(known_children) if known_children is not None else self.child_ids(task_id)

        def op(service):
            full = {t["id"]: t for t in client.list_all_tasks(service)}
            item = full.get(task_id)
            if item is None:
                return None  # 已不在 Google Tasks：視為刪除成功
            if item.get("due"):
                raise _Blocked(CHANGED_MESSAGE)
            children = {t["id"] for t in full.values() if t.get("parent") == task_id}
            # 未知的子工作若都「已完成且沒有期限」（例如 30 天前完成、快取看不到的）不算阻擋；
            # 有未完成或有期限的才中止，並把重抓到的子工作記下來，使用者再按一次就會看到確認框
            blocking = [c for c in children - known
                        if full[c].get("status") != "completed" or full[c].get("due")]
            if blocking:
                raise _Blocked(CHANGED_MESSAGE, children)
            return client.delete_task(service, task_id)

        def apply(_result):
            self._extra_children.pop(task_id, None)
            had_children = self.has_children(task_id)
            doomed = {task_id}
            if had_children:  # 刪除父項時 Google 會連帶刪除子工作
                doomed |= {t["id"] for t in self._items if t["parent"] == task_id}
            self._items = [t for t in self._items if t["id"] not in doomed]
            self.tasks_changed.emit()
            if had_children:
                self.refresh()

        return self._write_one("delete", task_id, op, apply)

    def clearable_completed_ids(self):
        """目前顯示的已完成項目中，實際可清除的 id（依快取估算；背景 op 會再用重抓的完整清單複核）。
        扣除會略過的父項：底下有未完成、有期限、或不在本次清除集合內的子工作。"""
        candidates = {t["id"] for t in self.completed_tasks() if t["id"] not in self._pending}
        by_parent = {}
        for t in self._items:
            if t["parent"]:
                by_parent.setdefault(t["parent"], []).append(t["id"])
        changed = True
        while changed:
            changed = False
            for task_id in list(candidates):
                if any(child not in candidates for child in by_parent.get(task_id, [])):
                    candidates.discard(task_id)
                    changed = True
        order = {t["id"]: i for i, t in enumerate(self.completed_tasks())}
        return sorted(candidates, key=lambda i: order.get(i, 0))

    def clear_completed(self, ids=None):
        """逐筆刪除 ids（預設為 clearable_completed_ids()）；不使用 tasks.clear（會連有期限的項目一起清）。
        背景 op 先重抓完整清單（不依賴快取、不受 30 天限制），只刪「仍已完成、沒有期限、且所有子工作
        （含 30 天前、有期限的）都在本次集合內」的項目；先刪子再刪父，子刪除失敗就不刪父。略過的回報數量。"""
        if self._clearing or self._adding:
            return False
        ids = list(self.clearable_completed_ids() if ids is None else ids)
        ids = [i for i in ids if i not in self._pending]
        if not ids:
            return False
        if not self._can_write("clear", ""):
            return False
        self._clearing = True
        self._pending.update(ids)
        session = self._session
        client = self._client
        targets = set(ids)
        holder = {"deleted": [], "skipped": 0, "gone": []}

        def depth(full, task_id):
            d, seen = 0, set()
            while task_id in full and full[task_id].get("parent") in full and task_id not in seen:
                seen.add(task_id)
                task_id = full[task_id]["parent"]
                d += 1
            return d

        def op(service):
            full = {t["id"]: t for t in client.list_all_tasks(service)}
            deleted, failed_or_skipped, error = holder["deleted"], set(), None
            for task_id in sorted(targets, key=lambda i: -depth(full, i)):  # 先子後父
                item = full.get(task_id)
                if item is None:
                    holder["gone"].append(task_id)  # 已不存在：視為已移除
                    continue
                children = [t["id"] for t in full.values() if t.get("parent") == task_id]
                if (item.get("status") != "completed" or item.get("due")
                        or any(c not in targets or c in failed_or_skipped for c in children)):
                    holder["skipped"] += 1
                    failed_or_skipped.add(task_id)
                    continue
                try:
                    client.delete_task(service, task_id)
                    deleted.append(task_id)
                except Exception as e:  # noqa: BLE001  單筆失敗不中止，最後統一回報
                    failed_or_skipped.add(task_id)
                    if error is None:
                        error = e
                    if not isinstance(e, HttpError):
                        break  # 網路／授權類錯誤，後面的也會失敗，不必逐筆等逾時
            if isinstance(error, RefreshError):
                raise error  # 讓 EventStore 的 job 標記憑證並走 handle_credentials_error
            return error

        def finish(error):
            if session != self._session:
                if error is not None:
                    self._stale_failure("clear", "", error)
                return
            deleted, skipped = holder["deleted"], holder["skipped"]
            self._clearing = False
            self._pending.difference_update(targets)
            removed = set(deleted) | set(holder["gone"])
            if removed:
                self._items = [t for t in self._items if t["id"] not in removed]
                self.tasks_changed.emit()
            if error is None and skipped == 0:
                self._mark_write_ok()
                self.operation_succeeded.emit("clear", "")
                self.refresh()
                return
            if error is not None:
                kind, message = classify_error(error)
                logger.error(f"待辦 clear 失敗：{type(error).__name__}（{kind}），已刪 {len(deleted)} 項")
                if kind not in ("error", "gone", "blocked"):
                    self._apply_error_state(kind, message)
                if deleted:
                    message = f"已清除 {len(deleted)} 項，" + (f"{skipped} 項略過（有未完成、有期限或較早完成的子工作），" if skipped else "") + "其餘失敗"
            elif deleted:
                message = f"已清除 {len(deleted)} 項，另有 {skipped} 項因有未完成、有期限或較早完成的子工作而略過"
            else:
                message = f"沒有項目被清除：{skipped} 項因有未完成、有期限或較早完成的子工作而略過"
            self.operation_failed.emit("clear", "", message)
            if error is None or not isinstance(error, RefreshError):
                self.refresh()  # 快取與雲端不一致，重抓

        self._auth.run_tasks_job(op, finish, lambda e: finish(e))
        return True

    # ---- 連到 EventStore ----
    def _on_credentials_invalid(self):
        self._creds_invalid = True

    def _on_auth_state_changed(self, authenticated):
        # check_connection 也會發 True：不可因此清資料
        if not authenticated:
            invalid, self._creds_invalid = self._creds_invalid, False
            self._reset_session(bump=not invalid, keep_text=invalid)
            self._set_state("needs_auth", NEEDS_AUTH_MESSAGE)
            return
        if not self._has_access():
            self._set_state("needs_auth", NEEDS_AUTH_MESSAGE)
            return
        if self._state in ("needs_auth", "authorizing", "idle"):
            self._set_state("ok" if self._loaded else "idle", "已同步" if self._loaded else "")
        if self._active and not self._loaded:
            self.refresh()

    def _on_auth_operation(self, action):
        if action != "auth":
            return
        # 重新授權可能換了帳號：舊資料與進行中的結果都不能沿用
        self._reset_session()
        self._set_state("idle", "")
        if self._active:
            self.refresh()

    def _on_auth_sync_state(self, state, _message):
        if state == "authorizing":
            self._set_state("authorizing", "請在瀏覽器完成 Google 授權")
