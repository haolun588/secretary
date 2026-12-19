"""待辦測試共用的假物件：假 EventStore（auth_store）與假 Google client。不連網。"""

import json

import httplib2
from googleapiclient.errors import HttpError
from PyQt6.QtCore import QObject, pyqtSignal


def http_error(status, reason=None, api_status=None):
    body = {"error": {"code": status, "message": "x"}}
    if reason:
        body["error"]["errors"] = [{"reason": reason}]
    if api_status:
        body["error"]["status"] = api_status
        body["error"]["details"] = [{"reason": api_status}]
    return HttpError(httplib2.Response({"status": status}), json.dumps(body).encode("utf-8"))


def raw(task_id, title="事項", status="needsAction", due=None, parent=None, position="0001",
        completed=None, notes=None):
    item = {"id": task_id, "title": title, "status": status, "position": position}
    if due:
        item["due"] = due
    if parent:
        item["parent"] = parent
    if completed:
        item["completed"] = completed
    if notes:
        item["notes"] = notes
    return item


class FakeAuth(QObject):
    """EventStore 中供 TaskStore 使用部分的替身。manual=True 時 job 先排隊，由 run_next 執行。"""

    auth_state_changed = pyqtSignal(bool)
    credentials_invalid = pyqtSignal()
    operation_succeeded = pyqtSignal(str)
    sync_state_changed = pyqtSignal(str, str)

    def __init__(self, manual=False):
        super().__init__()
        self.has_tasks_access = True
        self.is_authorizing = False
        self.manual = manual
        self.queue = []
        self.jobs_run = 0
        self.authorize_calls = 0

    def authorize(self):
        self.authorize_calls += 1

    def run_tasks_job(self, op, on_success, on_error):
        self.queue.append((op, on_success, on_error))
        if not self.manual:
            self.run_next()

    def run_next(self):
        op, on_success, on_error = self.queue.pop(0)
        self.jobs_run += 1
        try:
            result = op("service")
        except Exception as e:  # noqa: BLE001
            on_error(e)
            return
        on_success(result)


class FakeTasksClient:
    def __init__(self):
        self.remote = []        # list_tasks 回傳的 raw items
        self.calls = []
        self.fail = None        # 設為例外：所有呼叫都 raise
        self.fail_ids = {}      # task_id -> 例外（只對 patch/delete 該 id）
        self.insert_counter = 0
        self.list_all_calls = 0
        self.patch_result = None

    def _check(self, task_id=None):
        if self.fail is not None:
            raise self.fail
        if task_id in self.fail_ids:
            raise self.fail_ids[task_id]

    def list_tasks(self, service, completed_min):
        self.calls.append(("list", completed_min))
        self._check()
        # 與 Google 相同：已完成的項目只回傳 completedMin 之後完成的
        return [dict(i) for i in self.remote
                if i.get("status") != "completed" or (i.get("completed") or "") >= completed_min]

    def list_all_tasks(self, service):
        self.calls.append(("list_all",))
        self._check()
        return [dict(i) for i in self.remote]

    def insert_task(self, service, title):
        self.calls.append(("insert", title))
        self._check()
        self.insert_counter += 1
        return {"id": f"new{self.insert_counter}", "title": title, "status": "needsAction",
                "position": "0000"}

    def patch_task(self, service, task_id, body):
        self.calls.append(("patch", task_id, dict(body)))
        self._check(task_id)
        if self.patch_result is not None:
            return dict(self.patch_result)
        item = next((dict(i) for i in self.remote if i["id"] == task_id), {"id": task_id})
        item.update({k: v for k, v in body.items() if v is not None})
        if body.get("status") == "needsAction":
            item.pop("completed", None)
        if body.get("status") == "completed":
            item["completed"] = "2026-12-19T00:00:00.000Z"
        self.remote = [dict(item) if i["id"] == task_id else i for i in self.remote]
        return item

    def delete_task(self, service, task_id):
        self.calls.append(("delete", task_id))
        self._check(task_id)
        self.remote = [i for i in self.remote if i["id"] != task_id and i.get("parent") != task_id]
