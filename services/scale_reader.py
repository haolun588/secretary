"""
services/scale_reader.py
藍牙體重計讀取：被動接收 BLE 廣播（不連線），只有使用者按下「開始秤重」才掃描。

封包格式（以 manufacturer data 的 company id 以 little-endian 2 byte 接回 data 前面，共 15 byte）：
    [0]    = 0xC0（辨識碼）
    [1]    = 量測序號（定住時 +1）
    [2:4]  = 體重，big-endian，單位 0.01 公斤
    [4:8]  = 忽略（阻抗欄位為固定值，不用來估體脂）
    [8]    = 0x25 已定住；0x24 未定住或待機
    [9:15] = 裝置 MAC（用來確認是同一台裝置的廣播）

執行緒模型：背景 daemon thread 內跑自己的 asyncio loop 與 BleakScanner（bleak 在執行緒內延遲 import）；
結果以 QueuedConnection 回主執行緒。每次 start() 是一個 session（token），取消或新 session 開始後，
舊 session 遲到的訊號一律丟棄，且每個 session 最多發一個終結訊號（finished / failed / cancelled）。
體重數值屬個資，不寫入日誌。
"""

import asyncio
import threading
import time
from dataclasses import dataclass

from PyQt6.QtCore import QObject, Qt, pyqtSignal, pyqtSlot

from services.weight_store import KG_MAX, KG_MIN
from utils.logger import get_logger

logger = get_logger(__name__)

PACKET_LEN = 15
HEADER_BYTE = 0xC0
FLAG_UNSTABLE = 0x24
FLAG_STABLE = 0x25
SCAN_TIMEOUT_S = 60.0
DUPLICATE_WINDOW_S = 60.0
JOIN_TIMEOUT_S = 2.0
_STOP_TIMEOUT_S = 3.0
START_TIMEOUT_S = 10.0

MSG_NOT_DETECTED = "沒偵測到體重計。確認它有亮起，且手機沒有先連上它，再試一次。"
MSG_NOT_STABLE = "有偵測到體重，但一直沒有定住。請站穩、不要晃動，再試一次。"
MSG_BT_OFF = "藍牙未開啟或不可用。請開啟電腦的藍牙後再試一次。"
MSG_NO_BLEAK = "缺少藍牙套件 bleak，無法使用體重計功能。請執行 pip install -r requirements.txt。"
MSG_START_TIMEOUT = "藍牙掃描啟動逾時。請確認電腦的藍牙已開啟，再試一次。"
MSG_OTHER = "藍牙掃描發生錯誤，詳情請見日誌。"


@dataclass(frozen=True)
class ScaleReading:
    kg: float
    stable: bool
    seq: int


def _norm_address(address):
    return str(address).replace(":", "").replace("-", "").lower()


def parse_packet(company_id, data, address):
    """解析一則 manufacturer data；不是這台體重計的封包、歸零待機或體重超出 20–200 公斤回傳 None。"""
    try:
        payload = int(company_id).to_bytes(2, "little") + bytes(data)
    except (TypeError, ValueError, OverflowError):
        return None
    if len(payload) != PACKET_LEN or payload[0] != HEADER_BYTE:
        return None
    if payload[8] not in (FLAG_UNSTABLE, FLAG_STABLE):
        return None
    if payload[9:15].hex() != _norm_address(address):
        return None
    kg = int.from_bytes(payload[2:4], "big") / 100
    if not (KG_MIN <= kg <= KG_MAX):
        return None
    return ScaleReading(kg=kg, stable=payload[8] == FLAG_STABLE, seq=payload[1])


def classify_error(exc):
    """把掃描例外轉成使用者可讀訊息（依 bleak 3.1.0：藍牙關閉為 BleakBluetoothNotAvailableError，
    watcher 啟動失敗為訊息含 Is Bluetooth turned on 的 BleakError）。"""
    if isinstance(exc, ImportError):
        return MSG_NO_BLEAK
    names = {cls.__name__ for cls in type(exc).__mro__}
    if "BleakBluetoothNotAvailableError" in names:
        return MSG_BT_OFF
    if "BleakError" in names and "Bluetooth turned on" in str(exc):
        return MSG_BT_OFF
    return MSG_OTHER


def _default_scanner_factory(callback):
    from bleak import BleakScanner  # 延遲 import：缺套件時由 _run 轉成友善訊息
    return BleakScanner(detection_callback=callback)


class _Session:
    """單次掃描的跨執行緒狀態。"""

    def __init__(self, token):
        self.token = token
        self.lock = threading.Lock()
        self.loop = None
        self.wake = None  # asyncio.Event
        self.stop_requested = False
        self.thread = None

    def request_stop(self):
        with self.lock:
            self.stop_requested = True
            loop, wake = self.loop, self.wake
        if loop is not None and wake is not None:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass  # loop 已關閉，worker 已結束


class ScaleReader(QObject):
    measuring = pyqtSignal(float)   # 收到未定住的即時數值
    finished = pyqtSignal(float)    # 定住的結果
    failed = pyqtSignal(str)        # 使用者可讀的失敗原因
    cancelled = pyqtSignal()        # 使用者取消
    _event = pyqtSignal(int, str, object)  # 內部：(token, kind, value)，worker -> 主執行緒

    def __init__(self, scanner_factory=None, timeout_s=SCAN_TIMEOUT_S,
                 duplicate_window_s=DUPLICATE_WINDOW_S, clock=time.monotonic,
                 start_timeout_s=START_TIMEOUT_S, parent=None):
        super().__init__(parent)
        self._factory = scanner_factory or _default_scanner_factory
        self._timeout_s = timeout_s
        self._start_timeout_s = start_timeout_s
        self._dup_window_s = duplicate_window_s
        self._clock = clock
        self._token = 0
        self._active = False
        self._session = None
        self._last_accepted = None  # (address, seq, kg, monotonic 時間)
        self._event.connect(self._on_event, Qt.ConnectionType.QueuedConnection)

    @property
    def is_running(self):
        return self._active

    # ------------------------------------------------------------ 主執行緒 API

    def start(self):
        """開始掃描；已在掃描中回傳 False。"""
        if self._active:
            return False
        self._token += 1
        session = _Session(self._token)
        self._session = session
        self._active = True
        thread = threading.Thread(target=self._thread_main, args=(session,),
                                  name="ScaleReader", daemon=True)
        session.thread = thread
        thread.start()
        return True

    def cancel(self):
        """取消目前掃描並立即發出 cancelled；之後該 session 的訊號全部丟棄。"""
        if self._end_session():
            self.cancelled.emit()

    def shutdown(self):
        """結束程式用：取消並以有限時間等待背景執行緒結束，不發訊號。"""
        session = self._session
        self._end_session()
        if session is not None and session.thread is not None and \
                session.thread is not threading.current_thread():
            session.thread.join(JOIN_TIMEOUT_S)

    def _end_session(self):
        """結束目前 session（若有）；回傳之前是否在掃描。"""
        if not self._active:
            return False
        self._active = False
        session = self._session
        self._token += 1  # 讓舊 session 遲到的訊號失效
        if session is not None:
            session.request_stop()
        return True

    @pyqtSlot(int, str, object)
    def _on_event(self, token, kind, value):
        if token != self._token or not self._active:
            return  # 已取消或已被新 session 取代
        if kind == "measuring":
            self.measuring.emit(float(value))
            return
        self._active = False  # 終結訊號：每個 session 最多一個
        if kind == "finished":
            kg, address, seq = value
            # 結果確定送達才記住，避免取消競態時把「沒收到的結果」當成重複
            self._last_accepted = (address, seq, kg, self._clock())
            self.finished.emit(float(kg))
        else:
            self.failed.emit(str(value))

    # ------------------------------------------------------------ 背景執行緒

    def _thread_main(self, session):
        """保證除非已取消／shutdown，每條結束路徑都送出一個終結訊號。"""
        outcome = ("failed", MSG_OTHER)
        try:
            outcome = asyncio.run(self._run(session))
        except ImportError:
            logger.warning("缺少 bleak 套件")
            outcome = ("failed", MSG_NO_BLEAK)
        except BaseException as exc:  # noqa: BLE001  含 asyncio.CancelledError（bleak WinRT 可能丟出）
            logger.exception("體重計掃描失敗")
            outcome = ("failed", classify_error(exc))
        if outcome is not None:
            self._event.emit(session.token, outcome[0], outcome[1])

    async def _run(self, session):
        """回傳 (kind, value)；取消回傳 None（取消訊號由主執行緒直接發出）。"""
        loop = asyncio.get_running_loop()
        wake = asyncio.Event()
        with session.lock:
            session.loop = loop
            session.wake = wake
            already_stopped = session.stop_requested
        if already_stopped:
            return None

        state = {"outcome": None, "saw_measuring": False, "last_emitted": None}

        def on_adv(device, adv):
            if state["outcome"] is not None or session.stop_requested:
                return
            try:
                self._handle_adv(session, state, wake, device, adv)
            except Exception:  # noqa: BLE001  單一封包的錯不能中斷掃描
                logger.exception("處理體重計廣播時發生例外")

        scanner = self._factory(on_adv)  # 缺 bleak 的 ImportError 往外拋
        deadline = loop.time() + self._timeout_s
        start_task = asyncio.ensure_future(scanner.start())
        wake_task = asyncio.ensure_future(wake.wait())
        try:
            # 啟動也要能被取消喚醒並有逾時（WinRT 的 start 可能卡住）
            done, _pending = await asyncio.wait(
                {start_task, wake_task}, timeout=self._start_timeout_s,
                return_when=asyncio.FIRST_COMPLETED)
            if start_task in done:
                try:
                    start_task.result()
                except asyncio.CancelledError:
                    raise RuntimeError("scanner start was cancelled") from None
                if not session.stop_requested:
                    remaining = max(0.0, deadline - loop.time())
                    done2, _ = await asyncio.wait({wake_task}, timeout=remaining)
                    if wake_task not in done2:
                        state["outcome"] = ("failed", MSG_NOT_STABLE if state["saw_measuring"]
                                            else MSG_NOT_DETECTED)
            elif wake_task not in done:
                state["outcome"] = ("failed", MSG_START_TIMEOUT)
        finally:
            for task in (start_task, wake_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(start_task, wake_task, return_exceptions=True)
            # 不論 start 是否完成都盡力 stop（watcher 可能已啟動）；stop 的任何例外都吞掉並記錄
            try:
                await asyncio.wait_for(scanner.stop(), _STOP_TIMEOUT_S)
            except BaseException as exc:  # noqa: BLE001  含 AssertionError、CancelledError
                logger.warning("停止體重計掃描時發生例外：%s", type(exc).__name__)
        if session.stop_requested:
            return None
        return state["outcome"] or ("failed", MSG_OTHER)

    def _handle_adv(self, session, state, wake, device, adv):
        address = getattr(device, "address", "")
        for company_id, data in adv.manufacturer_data.items():
            reading = parse_packet(company_id, data, address)
            if reading is None:
                continue
            if not reading.stable:
                state["saw_measuring"] = True
                if state["last_emitted"] != reading.kg:
                    state["last_emitted"] = reading.kg
                    self._event.emit(session.token, "measuring", reading.kg)
                continue
            now = self._clock()
            key = (_norm_address(address), reading.seq, reading.kg)
            last = self._last_accepted
            if last is not None and last[:3] == key and now - last[3] < self._dup_window_s:
                continue  # 體重計定住後會重複廣播同一結果，略過
            state["outcome"] = ("finished", (reading.kg, key[0], reading.seq))
            wake.set()
            return
