"""
ui/todo_view.py
待辦頁：與 Google Tasks 雙向同步，只放「沒有期限」的提醒。

上方為標題、同步狀態與重新整理；必要時有橫幅（需要授權、離線／錯誤）；接著是新增輸入框；
下方為可捲動的未完成清單與可摺疊的「已完成」區。點待辦文字可行內編輯。
待辦標題屬個資，不寫入日誌。樣式由全域 QSS 的 _TODO 區段負責。
"""

import html
import re

from PyQt6.QtCore import QSize, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QPainter, QPen
from PyQt6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QSizePolicy,
    QToolButton, QVBoxLayout, QWidget,
)

from services.task_store import COMPLETED_DAYS, TITLE_MAX, normalize_title
from ui import icons, theme
from ui.components import IconButton
from ui.confirm_dialog import ConfirmDialog
from ui.styles import qcolor, repolish
from utils.logger import get_logger

logger = get_logger(__name__)

UNTITLED = "（無標題）"
EMPTY_TEXT = "目前沒有待辦"
LOADING_TEXT = "載入中…"
LOAD_FAILED_TEXT = "無法載入待辦"
NOTHING_TO_CLEAR_TEXT = "已完成的項目都有未完成或有期限的子工作，無法清除"
INPUT_PLACEHOLDER = "想到什麼就記下來，按 Enter 新增"
NEEDS_AUTH_TEXT = "待辦需要 Google Tasks 權限，請重新登入一次。"
AUTHORIZING_TEXT = "請在瀏覽器完成 Google 授權"
STALE_NOTE = "目前顯示的是上次同步的內容。"
TOOLTIP_MAX = 500
_ZWSP = "\u200b"
_LONG_RUN = 24
_LONG_RUN_RE = re.compile(r"\S{%d,}" % (_LONG_RUN + 1))

_STATUS_TEXT = {
    "needs_auth": "需要授權",
    "authorizing": "授權中",
    "syncing": "同步中",
    "ok": "已同步",
    "offline": "離線",
    "error": "同步錯誤",
}


def soften_long_runs(text):
    """連續無空白的長字串每 _LONG_RUN 字插入零寬空白，讓 QLabel 能換行而不撐破版面（只用於顯示）。"""
    def _split(match):
        run = match.group(0)
        return _ZWSP.join(run[i:i + _LONG_RUN] for i in range(0, len(run), _LONG_RUN))
    return _LONG_RUN_RE.sub(_split, text)


def notes_tooltip(notes):
    """備註轉成 tooltip：一律 html.escape 並包成富文字，避免備註內的標籤被當成 HTML 解析。"""
    notes = (notes or "").strip()
    if not notes:
        return ""
    if len(notes) > TOOLTIP_MAX:
        notes = notes[:TOOLTIP_MAX] + "…"
    return "<p style='white-space:pre-wrap'>" + html.escape(notes) + "</p>"


class _TitleLabel(QLabel):
    """可點擊（滑鼠或 Enter / Space）的待辦文字。"""

    clicked = pyqtSignal()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit()
            return
        super().keyPressEvent(event)


class _CheckButton(QToolButton):
    """圓形勾選鈕：正圓（TODO_CHECK）畫在較大的可點擊範圍（TODO_CHECK_HIT）中央。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("TodoCheck")
        self.setFixedSize(theme.TODO_CHECK_HIT, theme.TODO_CHECK_HIT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._done = False

    def set_done(self, done):
        self._done = bool(done)
        self.update()

    def is_done(self):
        return self._done

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        size = theme.TODO_CHECK
        stroke = theme.TODO_CHECK_STROKE
        x = (self.width() - size) / 2
        y = (self.height() - size) / 2
        enabled = self.isEnabled()
        hovered = enabled and self.underMouse()
        if self.hasFocus() and enabled:  # 鍵盤焦點環
            painter.setPen(QPen(qcolor(theme.ACCENT), 1))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            ring = 3
            painter.drawEllipse(int(x) - ring, int(y) - ring, size + 2 * ring - 1, size + 2 * ring - 1)
        half = stroke / 2
        if self._done:
            fill = theme.ACCENT if enabled else theme.ACCENT_MUTED
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(qcolor(fill))
            painter.drawEllipse(int(x), int(y), size, size)
            icon = icons.pixmap("check", theme.TEXT_ON_ACCENT, theme.ICON_SM)
            painter.drawPixmap(int(x + (size - theme.ICON_SM) / 2), int(y + (size - theme.ICON_SM) / 2), icon)
        else:
            color = theme.TEXT_MUTED if enabled else theme.BORDER_STRONG
            if hovered:
                color = theme.ACCENT
            painter.setPen(QPen(qcolor(color), stroke))
            painter.setBrush(qcolor(theme.ACCENT_SOFT) if hovered else Qt.BrushStyle.NoBrush)
            painter.drawEllipse(int(x + half), int(y + half), int(size - stroke), int(size - stroke))
        painter.end()


class _EditLine(QLineEdit):
    """行內編輯框：Esc 取消、失焦時發出 focus_lost。Enter 由 returnPressed 處理。
    右鍵選單（PopupFocusReason）與切換視窗（ActiveWindowFocusReason）造成的失焦不算數，
    避免把打到一半的文字送出。"""

    cancelled = pyqtSignal()
    focus_lost = pyqtSignal()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.cancelled.emit()
            return
        super().keyPressEvent(event)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        if event.reason() in (Qt.FocusReason.PopupFocusReason, Qt.FocusReason.ActiveWindowFocusReason):
            return
        self.focus_lost.emit()


class TodoView(QWidget):
    def __init__(self, task_store=None, parent=None):
        super().__init__(parent)
        self.store = task_store
        self._rows = {}             # task_id -> 列 QFrame（含未完成與已完成）
        self._completed_open = False
        # 行內編輯狀態
        self._editing = None        # {"id", "row", "line", "original"} 或 None
        self._edit_failed = None    # (id, text)：這份內容寫入失敗過，失焦不可自動重送
        self._dirty = False         # 編輯中清單有變動，結束編輯後需重建該列
        self._deferred_check = None  # (id, completed)：編輯儲存進行中被點的勾選，儲存完成後再套用
        self._moved = None          # 已送出的改名被移到輸入框時的記錄：{id,before,after}，成功後還原
        self._adding_text = ""      # 目前新增請求送出的文字，成功只移除這段
        self.init_ui()
        if self.store is not None:
            self.store.tasks_changed.connect(self._on_tasks_changed)
            self.store.state_changed.connect(self._on_state_changed)
            self.store.operation_succeeded.connect(self._on_operation_succeeded)
            self.store.operation_failed.connect(self._on_operation_failed)
            session_reset = getattr(self.store, "session_reset", None)
            if session_reset is not None:
                session_reset.connect(self._on_session_reset)
        self._apply_state()
        self.rebuild()

    # ------------------------------------------------------------ 版面

    def init_ui(self):
        self.setObjectName("TodoPage")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(theme.SPACE_6, theme.SPACE_5, theme.SPACE_6, theme.SPACE_5)
        outer.addStretch(1)

        container = QWidget(self)
        container.setMaximumWidth(theme.SETTINGS_MAX_W)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.SPACE_3)

        # ---- 標題列 ----
        head = QHBoxLayout()
        head.setSpacing(theme.SPACE_2)
        title = QLabel("待辦", container)
        title.setProperty("role", "title")
        head.addWidget(title, 0, Qt.AlignmentFlag.AlignVCenter)
        self.count_label = QLabel("", container)
        self.count_label.setObjectName("TodoCount")
        head.addWidget(self.count_label, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addStretch(1)
        self.status_label = QLabel("", container)
        self.status_label.setObjectName("TodoStatus")
        head.addWidget(self.status_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self.refresh_btn = IconButton("refresh", "重新整理", parent=container)
        self.refresh_btn.setAccessibleName("重新整理待辦")
        self.refresh_btn.clicked.connect(self.on_refresh_clicked)
        head.addWidget(self.refresh_btn)
        layout.addLayout(head)

        # ---- 橫幅 ----
        self.banner = QFrame(container)
        self.banner.setObjectName("TodoBanner")
        self.banner.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        banner_row = QHBoxLayout(self.banner)
        banner_row.setContentsMargins(theme.SPACE_4, theme.SPACE_3, theme.SPACE_4, theme.SPACE_3)
        banner_row.setSpacing(theme.SPACE_3)
        self.banner_label = QLabel("", self.banner)
        self.banner_label.setObjectName("TodoBannerText")
        self.banner_label.setWordWrap(True)
        self.banner_label.setTextFormat(Qt.TextFormat.PlainText)
        banner_row.addWidget(self.banner_label, 1)
        self.banner_btn = QPushButton("重試", self.banner)
        self.banner_btn.setProperty("variant", "secondary")
        self.banner_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.banner_btn.clicked.connect(self.on_banner_clicked)
        banner_row.addWidget(self.banner_btn)
        layout.addWidget(self.banner)

        # ---- 新增輸入列 ----
        input_row = QHBoxLayout()
        input_row.setSpacing(theme.SPACE_2)
        self.input = QLineEdit(container)
        self.input.setPlaceholderText(INPUT_PLACEHOLDER)
        self.input.setMaxLength(TITLE_MAX)
        self.input.setAccessibleName("新增待辦")
        self.input.returnPressed.connect(self.on_add_clicked)
        input_row.addWidget(self.input, 1)
        self.add_btn = QPushButton("新增", container)
        self.add_btn.setProperty("variant", "primary")
        self.add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_btn.setAccessibleName("新增待辦")
        self.add_btn.clicked.connect(self.on_add_clicked)
        input_row.addWidget(self.add_btn)
        layout.addLayout(input_row)

        # ---- 清單（可捲動）：未完成一張卡片、已完成一張卡片，項目間以分隔線區隔 ----
        self.scroll = QScrollArea(container)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.content = QWidget()
        self.content.setObjectName("TodoScrollContent")
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        self.content_layout.setSpacing(theme.SPACE_2)

        self.note_label = QLabel("", self.content)
        self.note_label.setProperty("role", "muted")
        self.note_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.note_label.setContentsMargins(0, theme.SPACE_5, 0, theme.SPACE_5)
        self.content_layout.addWidget(self.note_label)

        self.open_card = self._make_card()
        self.content_layout.addWidget(self.open_card)

        self.completed_header = QWidget(self.content)
        h = QHBoxLayout(self.completed_header)
        h.setContentsMargins(0, theme.SPACE_2, 0, 0)
        h.setSpacing(theme.SPACE_2)
        self.completed_toggle = QPushButton("", self.completed_header)
        self.completed_toggle.setProperty("variant", "ghost")
        self.completed_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.completed_toggle.setAccessibleName("展開或收合已完成")
        self.completed_toggle.clicked.connect(self.toggle_completed)
        h.addWidget(self.completed_toggle)
        h.addStretch(1)
        self.clear_btn = QPushButton("清除已完成", self.completed_header)
        self.clear_btn.setProperty("variant", "ghost")
        self.clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_btn.setAccessibleName("清除已完成")
        self.clear_btn.clicked.connect(self.on_clear_completed)
        h.addWidget(self.clear_btn)
        self.content_layout.addWidget(self.completed_header)

        self.done_card = self._make_card()
        self.content_layout.addWidget(self.done_card)
        self.content_layout.addStretch(1)

        self.scroll.setWidget(self.content)
        layout.addWidget(self.scroll, 1)
        layout.addStretch(0)  # 清單隱藏（需要授權）時把空間吃掉，避免橫幅與輸入列被拉開

        outer.addWidget(container, 100)
        outer.addStretch(1)

    def _make_card(self):
        card = QFrame(self.content)
        card.setObjectName("TodoCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        return card

    # ------------------------------------------------------------ 啟用 / 停用輪詢

    def showEvent(self, event):
        super().showEvent(event)
        if self.store is not None:
            self.store.set_active(True)

    def hideEvent(self, event):
        super().hideEvent(event)
        if self.store is not None:
            self.store.set_active(False)

    # ------------------------------------------------------------ 狀態

    def _state(self):
        return self.store.state if self.store is not None else "idle"

    def _loaded(self):
        return self.store.loaded if self.store is not None else True

    def _apply_state(self):
        """依 store 狀態更新狀態文字、橫幅、輸入列與清單可見性。"""
        state = self._state()
        loaded = self._loaded()
        self.status_label.setText(_STATUS_TEXT.get(state, ""))
        self.status_label.setToolTip(self.store.message if self.store is not None else "")
        self.refresh_btn.setEnabled(self.store is not None and state not in ("needs_auth", "authorizing"))
        self.count_label.setVisible(loaded and state not in ("needs_auth", "authorizing"))

        show_banner = False
        text, btn_text, btn_enabled = "", "", True
        if state == "needs_auth":
            show_banner, text, btn_text = True, NEEDS_AUTH_TEXT, "重新授權"
        elif state == "authorizing":
            show_banner, text, btn_text, btn_enabled = True, AUTHORIZING_TEXT, "授權中…", False
        elif state in ("offline", "error"):
            message = self.store.message
            show_banner = True
            has_data = loaded and bool(self.store.open_tasks() + self.store.completed_tasks())
            text = f"{message}。{STALE_NOTE}" if has_data else message
            btn_text = "重試"
        self.banner.setVisible(show_banner)
        self.banner_label.setText(text)
        self.banner_btn.setText(btn_text)
        self.banner_btn.setEnabled(btn_enabled)
        self.banner_btn.setAccessibleName(btn_text or "橫幅按鈕")

        self.scroll.setVisible(state not in ("needs_auth", "authorizing"))
        self._update_input_state()

    def _update_input_state(self):
        state = self._state()
        usable = self.store is not None and state not in ("needs_auth", "authorizing")
        busy = self.store is not None and (self.store.is_adding or self.store.is_clearing)
        enabled = usable and not busy
        self.input.setEnabled(enabled)
        self.add_btn.setEnabled(enabled)

    def _move_edit_text_to_input(self, edit):
        """編輯文字移到新增輸入框（已有文字則接在其後）。沒改過（等於原標題）的不移。
        已送出、等待回應的改名記下移入的文字，成功後再移除（見 _on_operation_succeeded）。"""
        text = normalize_title(edit["line"].text())
        if not text or text == normalize_title(edit.get("original", "")):
            return
        current = self.input.text().strip()
        combined = f"{current} {text}" if current else text
        self.input.setText(combined)
        if self.store is not None and self.store.is_pending(edit["id"]):
            self._moved = {"id": edit["id"], "before": current, "after": combined}

    def _stash_edit_to_input(self):
        """清單即將隱藏（需要授權）：把編輯中的文字移到新增輸入框，結束編輯，文字不會遺失。"""
        if self._editing is None:
            return
        edit = self._editing
        self._editing = None
        self._edit_failed = None
        self._deferred_check = None
        self._dirty = False
        self._move_edit_text_to_input(edit)

    def _on_state_changed(self, state, _message):
        if state in ("needs_auth", "authorizing"):
            self._stash_edit_to_input()
        self._apply_state()
        self.rebuild()

    def on_refresh_clicked(self):
        if self.store is not None:
            self.store.refresh()

    def on_banner_clicked(self):
        if self.store is None:
            return
        if self._state() == "needs_auth":
            self.store.authorize()
        else:
            self.store.refresh()

    # ------------------------------------------------------------ 新增

    def on_add_clicked(self):
        if self.store is None or not self.input.isEnabled():
            return
        text = self.input.text()
        if not normalize_title(text):
            return
        self._adding_text = text
        self.store.add(text)
        self._update_input_state()

    def _focus_input_if_idle(self):
        if self._editing is None:  # 正在編輯別列時不搶焦點
            self.input.setFocus()

    # ------------------------------------------------------------ store 事件

    def _on_tasks_changed(self):
        if self._editing is not None:
            self._dirty = True
        self.rebuild()  # 編輯中的那一列會原封保留

    def _on_session_reset(self, keep_text):
        """登出／換帳號／授權失效：強制結束編輯並重建，不可殘留舊帳號清單。
        授權失效時未儲存的編輯文字移到新增輸入框（輸入框已有文字則接在其後），其餘情況丟棄。"""
        edit = self._editing
        self._editing = None
        self._edit_failed = None
        self._deferred_check = None
        self._dirty = False
        if keep_text and edit is not None:
            self._move_edit_text_to_input(edit)
        self.rebuild()
        self._update_input_state()

    def _on_operation_succeeded(self, action, task_id):
        if self._moved is not None and action == "update" and self._moved["id"] == task_id:
            moved, self._moved = self._moved, None
            if self.input.text() == moved["after"]:  # 使用者沒動過輸入框才還原
                self.input.setText(moved["before"])
        if action == "add":
            sent, self._adding_text = self._adding_text, ""
            current = self.input.text()
            if current.strip() == sent.strip() or not sent:
                self.input.clear()
            elif current.startswith(sent):
                self.input.setText(current[len(sent):].strip())
            elif sent in current:
                self.input.setText(current.replace(sent, "", 1).strip())
            self._update_input_state()
            self._focus_input_if_idle()
        elif action == "clear":
            self._update_input_state()
        elif action == "update" and self._editing is not None and self._editing["id"] == task_id:
            deferred, self._deferred_check = self._deferred_check, None
            self._end_edit(rebuild=True)
            if deferred is not None and deferred[0] == task_id and self.store is not None:
                self.store.set_completed(task_id, deferred[1])
        self._sync_row_enabled()

    def _on_operation_failed(self, action, task_id, _message):
        if action == "add":
            self._update_input_state()  # 輸入文字保留
            self._focus_input_if_idle()
        elif action == "clear":
            self._update_input_state()
        elif action == "update" and self._editing is not None and self._editing["id"] == task_id:
            self._edit_failed = (task_id, normalize_title(self._editing["line"].text()))
            self._editing["line"].setReadOnly(False)
            self._deferred_check = None
        self._sync_row_enabled()
        self._update_input_state()

    def _sync_row_enabled(self):
        if self.store is None:
            return
        editing_id = self._editing["id"] if self._editing is not None else None
        for task_id, row in list(self._rows.items()):
            pending = self.store.is_pending(task_id)
            row.check.setEnabled(not pending or task_id == editing_id)  # 編輯儲存中仍可點勾選（之後套用）
            row.delete.setEnabled(not pending)
        self.clear_btn.setEnabled(not self.store.is_clearing)

    # ------------------------------------------------------------ 清單重建

    def _clear_card(self, card, keep=None):
        layout = card.layout()
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is None or widget is keep:
                continue
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()  # 可能正在該 widget 的 signal 處理中，不能同步銷毀

    def rebuild(self):
        """依 store 重建清單；保留捲動位置。編輯中的那一列（含文字與游標）原封保留。"""
        bar = self.scroll.verticalScrollBar()
        position = bar.value()
        keep = self._editing["row"] if self._editing is not None else None
        keep_id = self._editing["id"] if self._editing is not None else None
        self._clear_card(self.open_card, keep)
        self._clear_card(self.done_card)
        self._rows = {}

        store = self.store
        open_tasks = store.open_tasks() if store is not None else []
        completed = store.completed_tasks() if store is not None else []
        state = self._state()
        loaded = self._loaded()
        self.count_label.setText(f"{len(open_tasks)} 項")
        self.count_label.setVisible(loaded and state not in ("needs_auth", "authorizing"))

        note = ""
        if not loaded:
            note = LOADING_TEXT if state in ("syncing", "idle") else LOAD_FAILED_TEXT
        elif not open_tasks and keep is None:
            note = EMPTY_TEXT
        self.note_label.setText(note)
        self.note_label.setVisible(bool(note))

        shown_ids = {t["id"] for t in open_tasks}
        index = 0
        for task in open_tasks:
            if task["id"] == keep_id:
                row = keep
            else:
                row = self._make_row(task, done=False, child=task["parent"] in shown_ids)
            self._place_row(self.open_card, row, task["id"], index)
            index += 1
        if keep is not None and keep_id not in shown_ids:  # 編輯中的項目已在別處被刪：保留到使用者結束編輯
            self._place_row(self.open_card, keep, keep_id, index)
        self.open_card.setVisible(self.open_card.layout().count() > 0)

        self.completed_header.setVisible(bool(completed))
        self.completed_toggle.setText(f"已完成 {len(completed)}（最近 {COMPLETED_DAYS} 天）")
        self.completed_toggle.setIcon(icons.icon(
            "chevron-down" if self._completed_open else "chevron-right",
            theme.TEXT_SECONDARY, theme.ICON_SM))
        if self._completed_open:
            for i, task in enumerate(completed):
                self._place_row(self.done_card, self._make_row(task, done=True, child=False), task["id"], i)
        self.done_card.setVisible(bool(completed) and self._completed_open)
        self._sync_row_enabled()

        self.content_layout.activate()
        bar.setValue(position)
        QTimer.singleShot(0, lambda: bar.setValue(position))

    def _place_row(self, card, row, task_id, index):
        first = "true" if index == 0 else "false"
        if row.property("first") != first:
            row.setProperty("first", first)
            repolish(row)
        card.layout().addWidget(row)
        self._rows[task_id] = row

    def toggle_completed(self):
        self._completed_open = not self._completed_open
        self.rebuild()

    def set_completed_open(self, opened):
        self._completed_open = bool(opened)
        self.rebuild()

    def _make_row(self, task, done, child):
        row = QFrame()
        row.setObjectName("TodoRow")
        row.setProperty("done", "true" if done else "false")
        row.setProperty("first", "false")
        row.setProperty("task_id", task["id"])
        row.setMinimumHeight(theme.TODO_ROW_MIN_H)
        h = QHBoxLayout(row)
        h.setContentsMargins(theme.SPACE_2 + (theme.SPACE_5 if child else 0), theme.SPACE_1,
                             theme.SPACE_2, theme.SPACE_1)
        h.setSpacing(theme.SPACE_2)

        check = _CheckButton(row)
        check.set_done(done)
        check.setAccessibleName("復原為未完成" if done else "標記為完成")
        check.setToolTip("復原為未完成" if done else "標記為完成")
        check.clicked.connect(lambda _c=False, t=task: self.on_check_clicked(t))
        h.addWidget(check, 0, Qt.AlignmentFlag.AlignVCenter)

        raw_title = task["title"]
        label = _TitleLabel(soften_long_runs(raw_title) if raw_title.strip() else UNTITLED, row)
        label.setObjectName("TodoTitle")
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setMinimumWidth(0)
        label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        label.setProperty("done", "true" if done else "false")
        label.setProperty("untitled", "false" if raw_title.strip() else "true")
        tip = notes_tooltip(task["notes"])
        if tip:
            label.setToolTip(tip)
        if done:
            font = label.font()
            font.setStrikeOut(True)
            label.setFont(font)
        else:
            label.setCursor(Qt.CursorShape.IBeamCursor)
            label.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            label.setAccessibleName("編輯待辦")
            label.clicked.connect(lambda t=task: self.begin_edit(t["id"]))
        h.addWidget(label, 1)

        delete = IconButton("trash", "刪除這個待辦", parent=row)
        delete.setAccessibleName("刪除待辦")
        delete.clicked.connect(lambda _c=False, t=task: self.on_delete_clicked(t))
        h.addWidget(delete, 0, Qt.AlignmentFlag.AlignVCenter)

        row.check = check
        row.label = label
        row.delete = delete
        return row

    # ------------------------------------------------------------ 勾選 / 刪除 / 清除

    def on_check_clicked(self, task):
        if self.store is None:
            return
        task_id = task["id"]
        if self.store.is_pending(task_id):
            if self._editing is not None and self._editing["id"] == task_id:
                self._deferred_check = (task_id, not task["completed"])  # 改名完成後接著套用
            return
        self.store.set_completed(task_id, not task["completed"])
        self._sync_row_enabled()

    def confirm_delete_with_children(self, task):
        dlg = ConfirmDialog(
            window_title="刪除待辦",
            heading="刪除這個待辦？",
            message="這個待辦底下還有子工作，刪除後子工作會一併刪除。",
            detail="同時會從 Google Tasks 刪除，無法復原。",
            confirm_text="刪除",
            parent=self,
        )
        return dlg.exec() == ConfirmDialog.DialogCode.Accepted

    def on_delete_clicked(self, task):
        if self.store is None:
            return
        known = self.store.child_ids(task["id"])  # 確認時使用者已知的子工作；之後新增的不會被一併刪掉
        if known and not self.confirm_delete_with_children(task):
            return
        self.store.delete(task["id"], known_children=known)
        self._sync_row_enabled()

    def confirm_clear_completed(self, count):
        dlg = ConfirmDialog(
            window_title="清除已完成",
            heading=f"清除 {count} 個已完成的待辦？",
            message="這些項目會從 Google Tasks 一併刪除，無法復原。",
            detail="只會清除這裡列出的項目，不會動到有期限的待辦。",
            confirm_text="清除",
            parent=self,
        )
        return dlg.exec() == ConfirmDialog.DialogCode.Accepted

    def notify(self, title, message):
        QMessageBox.information(self, title, message)

    def on_clear_completed(self):
        if self.store is None:
            return
        ids = self.store.clearable_completed_ids()  # 開對話框前取得；數量與實際清除的集合一致
        if not ids:
            if self.store.completed_tasks():
                self.notify("清除已完成", NOTHING_TO_CLEAR_TEXT)
            return
        if not self.confirm_clear_completed(len(ids)):
            return
        self.store.clear_completed(ids)
        self._update_input_state()
        self._sync_row_enabled()

    # ------------------------------------------------------------ 行內編輯

    def is_editing(self):
        return self._editing is not None

    def edit_line(self):
        return self._editing["line"] if self._editing is not None else None

    def begin_edit(self, task_id):
        """把該列的文字換成編輯框。已在編輯、有寫入進行中或找不到時忽略。"""
        if self.store is None or self._editing is not None:
            return
        row = self._rows.get(task_id)
        if row is None or self.store.is_pending(task_id) or row.property("done") == "true":
            return
        original = next((t["title"] for t in self.store.open_tasks() if t["id"] == task_id), None)
        if original is None:
            return
        line = _EditLine(original, row)
        line.setObjectName("TodoEdit")
        line.setMaxLength(TITLE_MAX)
        line.setAccessibleName("編輯待辦內容")
        line.returnPressed.connect(lambda: self._finish_edit(explicit=True))
        line.cancelled.connect(self._cancel_edit)
        line.focus_lost.connect(lambda: self._finish_edit(explicit=False))
        row.label.hide()
        row.layout().insertWidget(1, line, 1)
        self._editing = {"id": task_id, "row": row, "line": line, "original": original}
        self._edit_failed = None
        self._dirty = False
        line.setFocus()
        line.selectAll()

    def _end_edit(self, rebuild=False):
        edit = self._editing
        if edit is None:
            return
        self._editing = None  # 先清掉：刪除編輯框引發的失焦不會再進來
        line = edit["line"]
        line.hide()
        line.setParent(None)
        line.deleteLater()
        row = edit["row"]
        if getattr(row, "label", None) is not None:
            row.label.show()
        self._edit_failed = None
        if rebuild or self._dirty:
            self._dirty = False
            self.rebuild()

    def _cancel_edit(self):
        self._deferred_check = None
        self._end_edit(rebuild=True)

    def _finish_edit(self, explicit):
        """Enter（explicit）或失焦時儲存；空白或沒改則取消。
        同一份內容寫入失敗後，失焦（例如錯誤對話框造成）不會再自動送出，只有再按 Enter 才重試。
        項目若已在別處被刪，store 會發 operation_failed，編輯框與文字保留到使用者按 Esc。"""
        edit = self._editing
        if edit is None or self.store is None:
            return
        task_id = edit["id"]
        if self.store.is_pending(task_id):
            return  # 寫入進行中，等結果
        if not explicit and edit["line"].isReadOnly():
            return  # 送出中或失敗尚未處理（例如授權失敗時清單被隱藏造成失焦）：不自動重送
        text = normalize_title(edit["line"].text())
        if not text or text == normalize_title(edit["original"]):
            self._end_edit()  # 不重建：避免吃掉同時發生的點擊（例如點同列的勾選鈕）
            return
        if not explicit and self._edit_failed == (task_id, text):
            return  # 失敗後的失焦：保留編輯框與文字，不重送
        self._edit_failed = None
        started = self.store.set_title(task_id, text)
        if self._editing is None:
            return  # 同步 store 已在 operation_succeeded 結束編輯
        if started and self.store.is_pending(task_id):
            edit["line"].setReadOnly(True)  # 等 Google 回應；失敗時由 _on_operation_failed 解除
            self._sync_row_enabled()
        elif not started and self._edit_failed != (task_id, text):
            self._end_edit()  # 沒有送出也沒有失敗提示（例如內容沒變）
