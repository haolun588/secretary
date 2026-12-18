import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from PyQt6.QtCore import QCoreApplication

from services import scale_reader as sr
from services.scale_reader import ScaleReader, parse_packet

# 虛構的裝置位址（不是任何真實體重計）
ADDR = "AA:BB:CC:DD:EE:FF"
MAC = bytes.fromhex("AABBCCDDEEFF")


def make_payload(kg, stable=True, seq=5, mac=MAC, flag=None, header=0xC0):
    raw = int(round(kg * 100))
    flag_byte = flag if flag is not None else (0x25 if stable else 0x24)
    return bytes([header, seq]) + raw.to_bytes(2, "big") + bytes(4) + bytes([flag_byte]) + mac


def split(payload):
    """還原 bleak 的拆法：前 2 byte（little-endian）當 company id，其餘為 data。"""
    return int.from_bytes(payload[:2], "little"), payload[2:]


def parse(payload, address=ADDR):
    cid, data = split(payload)
    return parse_packet(cid, data, address)


# ---------------------------------------------------------------- parse_packet

def test_parse_stable_big_endian():
    r = parse(make_payload(72.35, stable=True, seq=7))
    assert r == sr.ScaleReading(kg=72.35, stable=True, seq=7)


def test_parse_unstable():
    r = parse(make_payload(71.50, stable=False, seq=3))
    assert r.stable is False and r.kg == 71.50


def test_parse_big_endian_byte_order():
    # 0x1C8C = 7308 -> 73.08 公斤；若誤用 little-endian 會變成 0x8C1C = 357.40
    payload = bytes([0xC0, 1, 0x1C, 0x8C, 0, 0, 0, 0, 0x25]) + MAC
    assert parse(payload).kg == 73.08


def test_parse_company_id_is_little_endian_prefix():
    payload = make_payload(60.0, seq=0x12)
    cid, data = split(payload)
    assert cid == 0x12C0
    assert len(data) == 13
    assert parse_packet(cid, data, ADDR).seq == 0x12


def test_parse_standby_zero_is_none():
    assert parse(make_payload(0.0, stable=False)) is None


@pytest.mark.parametrize("kg", [19.99, 200.01, 0.5, 500.0])
def test_parse_out_of_range_is_none(kg):
    assert parse(make_payload(kg)) is None


@pytest.mark.parametrize("kg", [20.0, 200.0])
def test_parse_range_boundaries_valid(kg):
    assert parse(make_payload(kg)).kg == kg


def test_parse_wrong_mac_is_none():
    assert parse(make_payload(70.0, mac=bytes.fromhex("112233445566"))) is None


@pytest.mark.parametrize("address", ["aa:bb:cc:dd:ee:ff", "AA-BB-CC-DD-EE-FF", "aabbccddeeff"])
def test_parse_address_format_insensitive(address):
    assert parse(make_payload(70.0), address) is not None


def test_parse_wrong_length_is_none():
    payload = make_payload(70.0)
    assert parse(payload[:-1]) is None
    assert parse(payload + b"\x00") is None


def test_parse_wrong_header_and_flag_is_none():
    assert parse(make_payload(70.0, header=0xC1)) is None
    assert parse(make_payload(70.0, flag=0x26)) is None
    assert parse(make_payload(70.0, flag=0x00)) is None


def test_parse_junk_input_is_none():
    assert parse_packet(None, b"", ADDR) is None
    assert parse_packet("x", b"", ADDR) is None
    assert parse_packet(0x1234, b"\x01", ADDR) is None


# ---------------------------------------------------------------- 假 scanner

class FakeScanner:
    def __init__(self, callback, start_error=None):
        self.callback = callback
        self.start_error = start_error
        self.loop = None
        self.started = threading.Event()
        self.start_count = 0
        self.stop_count = 0

    async def start(self):
        if self.start_error is not None:
            raise self.start_error
        self.loop = asyncio.get_running_loop()
        self.start_count += 1
        self.started.set()

    async def stop(self):
        self.stop_count += 1

    def feed(self, payload, address=ADDR):
        cid, data = split(payload)
        device = SimpleNamespace(address=address)
        adv = SimpleNamespace(manufacturer_data={cid: data})
        try:
            self.loop.call_soon_threadsafe(self.callback, device, adv)
        except RuntimeError:
            pass  # loop 已關閉（背景執行緒已結束）


class Harness:
    def __init__(self, start_error=None, factory_error=None, **reader_kwargs):
        self.scanners = []
        self.start_error = start_error
        self.factory_error = factory_error

        def factory(callback):
            if self.factory_error is not None:
                raise self.factory_error
            sc = FakeScanner(callback, self.start_error)
            self.scanners.append(sc)
            return sc

        self.reader = ScaleReader(scanner_factory=factory, **reader_kwargs)
        self.events = []
        r = self.reader
        r.measuring.connect(lambda kg: self.events.append(("measuring", kg)))
        r.finished.connect(lambda kg: self.events.append(("finished", kg)))
        r.failed.connect(lambda msg: self.events.append(("failed", msg)))
        r.cancelled.connect(lambda: self.events.append(("cancelled",)))

    def kinds(self):
        return [e[0] for e in self.events]

    def wait(self, cond, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            QCoreApplication.sendPostedEvents(self.reader, 0)
            if cond():
                return True
            time.sleep(0.005)
        QCoreApplication.sendPostedEvents(self.reader, 0)
        return cond()

    def wait_started(self):
        """等到出現一個尚未回傳過、且已 start 的新 scanner。"""
        returned = getattr(self, "_returned", 0)
        assert self.wait(lambda: len(self.scanners) > returned and self.scanners[returned].started.is_set())
        self._returned = returned + 1
        return self.scanners[returned]

    def settle(self, seconds=0.15):
        """多等一下，確認沒有多餘的訊號。"""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            QCoreApplication.sendPostedEvents(self.reader, 0)
            time.sleep(0.005)


@pytest.fixture
def make_harness(_session_qapplication):
    created = []

    def _make(**kwargs):
        h = Harness(**kwargs)
        created.append(h)
        return h

    yield _make
    for h in created:
        h.reader.shutdown()


# ---------------------------------------------------------------- 正常流程

def test_measure_then_stable_finishes_and_stops_scanner(make_harness):
    h = make_harness()
    assert h.reader.start() is True
    assert h.reader.is_running
    sc = h.wait_started()
    sc.feed(make_payload(71.50, stable=False, seq=3))
    assert h.wait(lambda: ("measuring", 71.50) in h.events)
    sc.feed(make_payload(71.20, stable=True, seq=4))
    assert h.wait(lambda: ("finished", 71.20) in h.events)
    assert h.wait(lambda: sc.stop_count == 1)
    assert not h.reader.is_running
    h.settle()
    assert h.kinds().count("finished") == 1
    assert sc.stop_count == 1


def test_start_twice_returns_false(make_harness):
    h = make_harness()
    assert h.reader.start() is True
    assert h.reader.start() is False
    h.wait_started()
    assert len(h.scanners) == 1


def test_other_device_and_non_scale_packets_ignored(make_harness):
    h = make_harness()
    h.reader.start()
    sc = h.wait_started()
    sc.feed(make_payload(70.0, stable=True), address="11:22:33:44:55:66")
    sc.feed(make_payload(0.0, stable=False))
    sc.feed(make_payload(70.0, stable=True, header=0xC1))
    h.settle()
    assert h.events == []
    assert h.reader.is_running


def test_repeated_measuring_value_emitted_once(make_harness):
    h = make_harness()
    h.reader.start()
    sc = h.wait_started()
    for _ in range(3):
        sc.feed(make_payload(70.1, stable=False))
    sc.feed(make_payload(70.2, stable=False))
    assert h.wait(lambda: ("measuring", 70.2) in h.events)
    assert [e for e in h.events if e[0] == "measuring"] == [("measuring", 70.1), ("measuring", 70.2)]


# ---------------------------------------------------------------- 重複結果

def test_duplicate_result_within_window_skipped(make_harness):
    now = [1000.0]
    h = make_harness(clock=lambda: now[0])
    h.reader.start()
    sc = h.wait_started()
    sc.feed(make_payload(72.0, stable=True, seq=9))
    assert h.wait(lambda: h.kinds() == ["finished"])

    # 體重計定住後約 15 秒仍重複廣播同一結果
    now[0] += 15
    h.reader.start()
    sc2 = h.wait_started()
    sc2.feed(make_payload(72.0, stable=True, seq=9))
    h.settle()
    assert h.kinds() == ["finished"]
    assert h.reader.is_running  # 繼續等新的量測

    sc2.feed(make_payload(72.0, stable=True, seq=10))  # 序號變了 = 新的量測
    assert h.wait(lambda: h.kinds() == ["finished", "finished"])


def test_same_result_accepted_again_after_window(make_harness):
    now = [1000.0]
    h = make_harness(clock=lambda: now[0], duplicate_window_s=60.0)
    h.reader.start()
    sc = h.wait_started()
    sc.feed(make_payload(72.0, stable=True, seq=9))
    assert h.wait(lambda: h.kinds() == ["finished"])
    now[0] += 61
    h.reader.start()
    sc2 = h.wait_started()
    sc2.feed(make_payload(72.0, stable=True, seq=9))
    assert h.wait(lambda: h.kinds() == ["finished", "finished"])


def test_cancelled_result_not_remembered_as_duplicate(make_harness):
    """結果還沒送到 UI 就取消：之後同一筆結果不應被當成重複而遺失。"""
    now = [1000.0]
    h = make_harness(clock=lambda: now[0])
    h.reader.start()
    sc = h.wait_started()
    sc.feed(make_payload(72.0, stable=True, seq=9))
    h.reader.cancel()  # 在主執行緒處理 finished 之前取消
    h.settle()
    assert h.kinds() == ["cancelled"]
    h.reader.start()
    sc2 = h.wait_started()
    sc2.feed(make_payload(72.0, stable=True, seq=9))
    assert h.wait(lambda: h.kinds() == ["cancelled", "finished"])


# ---------------------------------------------------------------- 取消 / 競態

def test_cancel_emits_cancelled_stops_scanner_and_drops_late_signals(make_harness):
    h = make_harness()
    h.reader.start()
    sc = h.wait_started()
    h.reader.cancel()
    assert h.kinds() == ["cancelled"]
    assert not h.reader.is_running
    assert h.wait(lambda: sc.stop_count == 1)
    sc.feed(make_payload(70.0, stable=True))  # 遲到的封包
    h.settle()
    assert h.kinds() == ["cancelled"]


def test_cancel_when_not_running_is_noop(make_harness):
    h = make_harness()
    h.reader.cancel()
    assert h.events == []


def test_cancel_immediately_after_start_race(make_harness):
    for _ in range(20):
        h = make_harness()
        h.reader.start()
        h.reader.cancel()
        assert h.kinds() == ["cancelled"]
        assert h.wait(lambda: not any(t.name == "ScaleReader" and t.is_alive()
                                      for t in threading.enumerate()))
        h.settle(0.02)
        assert h.kinds() == ["cancelled"]
        # 有啟動的 scanner 一定都被停止
        for sc in h.scanners:
            assert sc.stop_count == sc.start_count


def test_late_event_from_old_session_dropped_after_new_start(make_harness):
    h = make_harness()
    h.reader.start()
    h.wait_started()
    old_token = h.reader._token
    h.reader.cancel()
    h.reader.start()
    h.wait_started()
    h.reader._on_event(old_token, "finished", (70.0, "aabbccddeeff", 1))
    h.reader._on_event(old_token, "failed", "x")
    h.reader._on_event(old_token, "measuring", 70.0)
    assert h.kinds() == ["cancelled"]
    assert h.reader.is_running


def test_only_one_terminal_signal_per_session(make_harness):
    h = make_harness()
    h.reader.start()
    sc = h.wait_started()
    token = h.reader._token
    sc.feed(make_payload(70.0, stable=True, seq=1))
    assert h.wait(lambda: h.kinds() == ["finished"])
    h.reader._on_event(token, "failed", "late")
    h.reader._on_event(token, "finished", (71.0, "aabbccddeeff", 2))
    h.reader.cancel()
    assert h.kinds() == ["finished"]


# ---------------------------------------------------------------- 逾時與錯誤

def test_timeout_not_detected(make_harness):
    h = make_harness(timeout_s=0.2)
    h.reader.start()
    sc = h.wait_started()
    assert h.wait(lambda: h.kinds() == ["failed"])
    assert h.events[0][1] == sr.MSG_NOT_DETECTED
    assert "沒偵測到體重計" in h.events[0][1]
    assert h.wait(lambda: sc.stop_count == 1)
    assert not h.reader.is_running


def test_timeout_after_seeing_unstable_uses_different_message(make_harness):
    h = make_harness(timeout_s=0.4)
    h.reader.start()
    sc = h.wait_started()
    sc.feed(make_payload(70.0, stable=False))
    assert h.wait(lambda: "failed" in h.kinds())
    assert h.events[-1][1] == sr.MSG_NOT_STABLE
    assert sc.stop_count == 1


def test_cancel_wakes_waiting_immediately(make_harness):
    """逾時很長時取消，背景執行緒也要馬上結束，不用等逾時。"""
    h = make_harness(timeout_s=30)
    h.reader.start()
    sc = h.wait_started()
    t0 = time.monotonic()
    h.reader.cancel()
    assert h.wait(lambda: sc.stop_count == 1, timeout=2.0)
    assert time.monotonic() - t0 < 2.0


def test_bluetooth_off_real_bleak_exception(make_harness):
    exc_mod = pytest.importorskip("bleak.exc")
    err = exc_mod.BleakBluetoothNotAvailableError(
        "Bluetooth radio is not powered on. Turn on Bluetooth and try again.",
        exc_mod.BleakBluetoothNotAvailableReason.POWERED_OFF)
    h = make_harness(start_error=err)
    h.reader.start()
    assert h.wait(lambda: h.kinds() == ["failed"])
    assert h.events[0][1] == sr.MSG_BT_OFF
    assert not h.reader.is_running


def test_watcher_aborted_bleak_error_is_bluetooth_message(make_harness):
    exc_mod = pytest.importorskip("bleak.exc")
    h = make_harness(start_error=exc_mod.BleakError("Failed to start scanner. Is Bluetooth turned on?"))
    h.reader.start()
    assert h.wait(lambda: h.kinds() == ["failed"])
    assert h.events[0][1] == sr.MSG_BT_OFF


def test_other_error_message(make_harness):
    h = make_harness(start_error=RuntimeError("boom"))
    h.reader.start()
    assert h.wait(lambda: h.kinds() == ["failed"])
    assert h.events[0][1] == sr.MSG_OTHER


def test_missing_bleak_message(make_harness):
    h = make_harness(factory_error=ImportError("No module named 'bleak'"))
    h.reader.start()
    assert h.wait(lambda: h.kinds() == ["failed"])
    assert h.events[0][1] == sr.MSG_NO_BLEAK


def test_classify_error_by_class_name():
    class BleakBluetoothNotAvailableError(Exception):
        pass

    assert sr.classify_error(BleakBluetoothNotAvailableError("x")) == sr.MSG_BT_OFF
    assert sr.classify_error(ValueError("x")) == sr.MSG_OTHER


# ---------------------------------------------------------------- shutdown

def test_shutdown_stops_scanner_joins_and_sends_no_signal(make_harness):
    h = make_harness(timeout_s=30)
    h.reader.start()
    sc = h.wait_started()
    h.reader.shutdown()
    assert sc.stop_count == 1
    assert not any(t.name == "ScaleReader" and t.is_alive() for t in threading.enumerate())
    h.settle()
    assert h.events == []
    assert not h.reader.is_running


def test_shutdown_without_start_is_safe(make_harness):
    h = make_harness()
    h.reader.shutdown()
    h.reader.shutdown()
    assert h.events == []


def _capture_logs(logger):
    import logging
    records = []

    class H(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage() + (record.exc_text or ""))

    h = H(level=logging.DEBUG)
    logger.addHandler(h)
    return records, h


def test_no_weight_in_logs(make_harness):
    """餵入含體重的封包（量測中、定住、錯誤路徑）並直接掛 handler；專案 logger 不 propagate，caplog 收不到。"""
    import logging
    records, handler = _capture_logs(sr.logger)
    old_level = sr.logger.level
    sr.logger.setLevel(logging.DEBUG)
    try:
        h = make_harness()
        h.reader.start()
        sc = h.wait_started()
        sc.feed(make_payload(71.50, stable=False, seq=3))
        sc.feed(make_payload(71.20, stable=True, seq=4))
        assert h.wait(lambda: h.kinds().count("finished") == 1)
        # 在體重相關例外路徑也不得帶出體重
        h2 = make_harness(start_error=RuntimeError("boom"))
        h2.reader.start()
        assert h2.wait(lambda: h2.kinds() == ["failed"])
        # 處理封包時出錯的路徑
        h3 = make_harness()
        h3.reader.start()
        sc3 = h3.wait_started()
        orig = sr.parse_packet
        sr.parse_packet = lambda *a, **k: (_ for _ in ()).throw(ValueError("bad"))
        try:
            sc3.feed(make_payload(71.50, stable=False, seq=3))
            h3.settle()
        finally:
            sr.parse_packet = orig
    finally:
        sr.logger.removeHandler(handler)
        sr.logger.setLevel(old_level)
    assert records  # 有實際記錄，測試才有保護力
    assert not any("71.5" in r or "71.2" in r or "7150" in r or "7120" in r for r in records)


# ---------------------------------------------------------------- 終結訊號保證 / start 卡住

class ScriptedScanner(FakeScanner):
    def __init__(self, callback, start_exc=None, stop_exc=None, hang_start=False):
        super().__init__(callback, None)
        self.start_exc = start_exc
        self.stop_exc = stop_exc
        self.hang_start = hang_start

    async def start(self):
        self.loop = asyncio.get_running_loop()
        self.start_count += 1
        if self.hang_start:
            await asyncio.sleep(3600)
        if self.start_exc is not None:
            raise self.start_exc
        self.started.set()

    async def stop(self):
        self.stop_count += 1
        if self.stop_exc is not None:
            raise self.stop_exc


def scripted_harness(make_harness, **scanner_kwargs):
    h = make_harness()
    h.scanners = []

    def factory(callback):
        sc = ScriptedScanner(callback, **scanner_kwargs)
        h.scanners.append(sc)
        return sc

    h.reader._factory = factory
    return h


def test_cancelled_error_in_start_becomes_failed(make_harness):
    h = scripted_harness(make_harness, start_exc=asyncio.CancelledError())
    h.reader.start()
    assert h.wait(lambda: h.kinds() == ["failed"])
    assert not h.reader.is_running
    assert h.scanners[0].stop_count == 1  # 盡力 stop


@pytest.mark.parametrize("exc", [asyncio.CancelledError(), AssertionError("no watcher"), RuntimeError("x")])
def test_stop_exception_swallowed_and_terminal_signal_kept(make_harness, exc):
    h = scripted_harness(make_harness, stop_exc=exc)
    h.reader.start()
    sc = h.wait_started()
    sc.feed(make_payload(71.20, stable=True, seq=4))
    assert h.wait(lambda: h.kinds() == ["finished"])
    assert not h.reader.is_running


def test_stop_exception_on_timeout_still_failed(make_harness):
    h = scripted_harness(make_harness, stop_exc=asyncio.CancelledError())
    h.reader._timeout_s = 0.2
    h.reader.start()
    assert h.wait(lambda: h.kinds() == ["failed"])
    assert h.events[0][1] == sr.MSG_NOT_DETECTED


def test_hanging_start_times_out_with_failed(make_harness):
    h = scripted_harness(make_harness, hang_start=True)
    h.reader._start_timeout_s = 0.2
    h.reader.start()
    assert h.wait(lambda: h.kinds() == ["failed"])
    assert h.events[0][1] == sr.MSG_START_TIMEOUT
    assert h.wait(lambda: h.scanners[0].stop_count == 1)  # 中斷 start 後盡力 stop
    assert not h.reader.is_running


def test_cancel_wakes_hanging_start(make_harness):
    h = scripted_harness(make_harness, hang_start=True)
    h.reader.start()
    assert h.wait(lambda: h.scanners and h.scanners[0].start_count == 1)
    t0 = time.monotonic()
    h.reader.cancel()
    assert h.kinds() == ["cancelled"]
    assert h.wait(lambda: h.scanners[0].stop_count == 1, timeout=2.0)
    assert h.wait(lambda: not any(t.name == "ScaleReader" and t.is_alive() for t in threading.enumerate()))
    assert time.monotonic() - t0 < 2.0
    h.settle()
    assert h.kinds() == ["cancelled"]


def test_shutdown_with_hanging_start_joins(make_harness):
    h = scripted_harness(make_harness, hang_start=True)
    h.reader.start()
    assert h.wait(lambda: h.scanners and h.scanners[0].start_count == 1)
    h.reader.shutdown()
    assert not any(t.name == "ScaleReader" and t.is_alive() for t in threading.enumerate())
    assert h.events == []
