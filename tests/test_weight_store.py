import json
import math
import os
from datetime import datetime, timedelta, timezone

import pytest

from services import weight_store as ws
from services.weight_store import WeightStore, WeightStoreError, validate_kg

TZ = timezone(timedelta(hours=8))


def t(day=1, hour=8):
    return datetime(2026, 12, day, hour, 0, tzinfo=TZ)


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "weight_log.json")


def read_json(p):
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def leftovers(tmp_path):
    return [n for n in os.listdir(tmp_path) if n.endswith(".tmp")]


def backups(tmp_path):
    return sorted(n for n in os.listdir(tmp_path) if n.startswith("weight_log.corrupt-"))


# ---------------------------------------------------------------- 基本

def test_missing_file_is_empty_and_not_created(path):
    store = WeightStore(path)
    assert store.records == []
    assert store.writable
    assert not os.path.exists(path)


def test_add_persists_and_reloads(path):
    store = WeightStore(path)
    rec = store.add(72.349, time=t(2), source="scale")
    assert rec.kg == 72.35
    assert rec.source == "scale"
    data = read_json(path)
    assert data["version"] == 1
    assert data["records"][0]["kg"] == 72.35
    assert data["records"][0]["source"] == "scale"
    again = WeightStore(path)
    assert again.records == [rec]
    assert again.records[0].time.utcoffset() == timedelta(hours=8)


def test_file_is_utf8_json_without_bom(path):
    WeightStore(path).add(70, time=t())
    with open(path, "rb") as f:
        raw = f.read()
    assert not raw.startswith(b"\xef\xbb\xbf")
    json.loads(raw.decode("utf-8"))


def test_records_sorted_by_time(path):
    store = WeightStore(path)
    store.add(71, time=t(5))
    store.add(70, time=t(2))
    store.add(72, time=t(9))
    assert [r.kg for r in store.records] == [70, 71, 72]
    assert [r.kg for r in WeightStore(path).records] == [70, 71, 72]


def test_naive_time_treated_as_local(path):
    rec = WeightStore(path).add(70, time=datetime(2026, 12, 1, 8, 0))
    assert rec.time.tzinfo is not None


def test_default_time_is_now_with_timezone(path):
    rec = WeightStore(path).add(70)
    assert rec.time.tzinfo is not None
    assert abs(rec.time - datetime.now().astimezone()) < timedelta(seconds=5)


def test_delete(path):
    store = WeightStore(path)
    a = store.add(70, time=t(1))
    b = store.add(71, time=t(2))
    assert store.delete(a.id) is True
    assert store.records == [b]
    assert WeightStore(path).records == [b]
    assert store.delete("nope") is False


def test_records_returns_copy(path):
    store = WeightStore(path)
    store.add(70, time=t())
    store.records.clear()
    assert len(store.records) == 1


def test_in_memory_store_never_touches_disk(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = WeightStore()
    store.add(70, time=t())
    assert os.listdir(tmp_path) == []
    assert len(store.records) == 1


# ---------------------------------------------------------------- 驗證

@pytest.mark.parametrize("bad", [19.99, 200.01, 0, -5, math.nan, math.inf, -math.inf, "70", None, True])
def test_invalid_kg_rejected(path, bad):
    store = WeightStore(path)
    with pytest.raises(ValueError):
        store.add(bad, time=t())
    assert store.records == []
    assert not os.path.exists(path)


@pytest.mark.parametrize("ok", [20, 20.0, 200, 200.0, 72.5])
def test_valid_kg_boundaries(ok):
    assert validate_kg(ok) == float(ok)


def test_invalid_source_rejected(path):
    with pytest.raises(ValueError):
        WeightStore(path).add(70, time=t(), source="cloud")


# ---------------------------------------------------------------- 原子寫入與回滾

def test_failed_write_rolls_back_and_cleans_tmp(path, tmp_path, monkeypatch):
    store = WeightStore(path)
    keep = store.add(70, time=t(1))

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(ws.os, "replace", boom)
    with pytest.raises(OSError):
        store.add(71, time=t(2))
    assert store.records == [keep]  # 記憶體回滾
    assert leftovers(tmp_path) == []  # 暫存檔清掉
    monkeypatch.undo()
    assert WeightStore(path).records == [keep]  # 原檔未被破壞


def test_failed_delete_rolls_back(path, tmp_path, monkeypatch):
    store = WeightStore(path)
    rec = store.add(70, time=t(1))
    monkeypatch.setattr(ws.os, "replace", lambda s, d: (_ for _ in ()).throw(OSError("x")))
    with pytest.raises(OSError):
        store.delete(rec.id)
    assert store.records == [rec]
    assert leftovers(tmp_path) == []


def test_write_uses_temp_in_same_dir_fsync_and_replace(path, tmp_path, monkeypatch):
    calls = []
    real_replace, real_fsync = os.replace, os.fsync
    monkeypatch.setattr(ws.os, "fsync", lambda fd: calls.append("fsync") or real_fsync(fd))

    def rep(src, dst):
        calls.append(("replace", os.path.dirname(src) == os.path.dirname(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(ws.os, "replace", rep)
    WeightStore(path).add(70, time=t())
    assert calls == ["fsync", ("replace", True)]


def test_write_error_before_replace_leaves_old_file(path, tmp_path, monkeypatch):
    store = WeightStore(path)
    store.add(70, time=t(1))
    before = open(path, "rb").read()
    monkeypatch.setattr(ws.json, "dump", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    with pytest.raises(OSError):
        store.add(71, time=t(2))
    assert open(path, "rb").read() == before
    assert leftovers(tmp_path) == []


# ---------------------------------------------------------------- 損毀與備份

@pytest.mark.parametrize("content", [
    "not json{",
    "",
    "[]",
    '{"version": 1}',
    '{"version": 1, "records": "x"}',
    '{"version": "1", "records": []}',
    '{"version": 0, "records": []}',
    '{"records": []}',
    '{"version": 1, "records": [{"id": "a", "time": "2026-12-01T08:00:00+08:00", "kg": 70, "source": "scale"}, 5]}',
    '{"version": 1, "records": [{"id": "a", "time": "2026-12-01T08:00:00", "kg": 70, "source": "scale"}]}',
    '{"version": 1, "records": [{"id": "a", "time": "bad", "kg": 70, "source": "scale"}]}',
    '{"version": 1, "records": [{"id": "a", "time": "2026-12-01T08:00:00+08:00", "kg": 5, "source": "scale"}]}',
    '{"version": 1, "records": [{"id": "a", "time": "2026-12-01T08:00:00+08:00", "kg": 70, "source": "x"}]}',
    '{"version": 1, "records": [{"id": "", "time": "2026-12-01T08:00:00+08:00", "kg": 70, "source": "scale"}]}',
    '{"version": 1, "records": [{"id": "a", "time": "2026-12-01T08:00:00+08:00", "kg": 70, "source": "scale"},'
    ' {"id": "a", "time": "2026-12-02T08:00:00+08:00", "kg": 71, "source": "scale"}]}',
])
def test_corrupt_file_backed_up_then_start_empty(path, tmp_path, content):
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    store = WeightStore(path)
    assert store.records == []
    assert store.writable
    assert not os.path.exists(path)
    names = backups(tmp_path)
    assert len(names) == 1 and names[0].endswith(".json")
    assert store.corrupt_backup == os.path.join(str(tmp_path), names[0])
    with open(store.corrupt_backup, "r", encoding="utf-8") as f:
        assert f.read() == content  # 備份內容與原檔相同
    store.add(70, time=t())
    assert len(WeightStore(path).records) == 1


def test_non_utf8_file_treated_as_corrupt(path, tmp_path):
    with open(path, "wb") as f:
        f.write(b"\xff\xfe\x00bad")
    store = WeightStore(path)
    assert store.records == []
    assert len(backups(tmp_path)) == 1


def test_acknowledge_corruption_clears_notice(path):
    with open(path, "w") as f:
        f.write("junk")
    store = WeightStore(path)
    assert store.corrupt_backup
    store.acknowledge_corruption()
    assert store.corrupt_backup is None


def test_backup_names_do_not_collide(path, tmp_path, monkeypatch):
    class FixedNow(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 18, 9, 0, 0)

    monkeypatch.setattr(ws, "datetime", FixedNow)
    for _ in range(2):
        with open(path, "w") as f:
            f.write("junk")
        WeightStore(path)
    assert len(backups(tmp_path)) == 2


def test_backup_failure_does_not_overwrite_and_add_raises(path, tmp_path, monkeypatch):
    with open(path, "w", encoding="utf-8") as f:
        f.write("junk{")
    real_replace = os.replace

    def fail_backup(src, dst):
        if "corrupt" in os.path.basename(dst):
            raise PermissionError("locked")
        real_replace(src, dst)

    monkeypatch.setattr(ws.os, "replace", fail_backup)
    store = WeightStore(path)
    assert not store.writable
    assert store.load_error
    with pytest.raises(WeightStoreError):
        store.add(70, time=t())
    assert open(path, encoding="utf-8").read() == "junk{"  # 原檔沒被覆蓋
    # 備份恢復正常後，下一次寫入會重新嘗試並成功
    monkeypatch.setattr(ws.os, "replace", real_replace)
    store.add(70, time=t())
    assert len(backups(tmp_path)) == 1
    assert len(WeightStore(path).records) == 1


# ---------------------------------------------------------------- 讀取 OSError

def test_read_oserror_not_treated_as_empty(path, monkeypatch):
    good = WeightStore(path)
    keep = good.add(70, time=t(1))
    real_open = open

    def locked(file, *a, **k):
        if os.fspath(file) == path and a[:1] != ("w",) and "w" not in (a[0] if a else k.get("mode", "r")):
            raise PermissionError("locked")
        return real_open(file, *a, **k)

    monkeypatch.setattr("builtins.open", locked)
    store = WeightStore(path)
    assert not store.writable
    assert store.load_error
    with pytest.raises(WeightStoreError):
        store.add(80, time=t(2))
    with pytest.raises(WeightStoreError):
        store.delete(keep.id)
    monkeypatch.undo()
    assert [r.kg for r in WeightStore(path).records] == [70]  # 歷史完好


def test_write_after_oserror_requires_successful_reread(path, monkeypatch):
    good = WeightStore(path)
    keep = good.add(70, time=t(1))
    real_open = open
    state = {"locked": True}

    def maybe_locked(file, *a, **k):
        mode = a[0] if a else k.get("mode", "r")
        if state["locked"] and os.fspath(file) == path and "w" not in mode:
            raise PermissionError("locked")
        return real_open(file, *a, **k)

    monkeypatch.setattr("builtins.open", maybe_locked)
    store = WeightStore(path)
    assert store.records == []
    state["locked"] = False  # 鎖解除
    new = store.add(71, time=t(2))
    assert [r.kg for r in store.records] == [70, 71]  # 先重新讀到歷史，再寫入
    assert [r.kg for r in WeightStore(path).records] == [70, 71]
    assert keep in store.records and new in store.records


def test_newer_version_not_overwritten_and_not_backed_up(path, tmp_path):
    content = '{"version": 2, "records": [], "extra": true}'
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    store = WeightStore(path)
    assert not store.writable
    assert store.corrupt_backup is None
    with pytest.raises(WeightStoreError):
        store.add(70, time=t())
    assert open(path, encoding="utf-8").read() == content
    assert backups(tmp_path) == []


def test_logger_never_receives_weight(path):
    """直接掛 handler（專案 logger 不 propagate，caplog 收不到）。"""
    import logging
    records = []

    class H(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage() + (record.exc_text or ""))

    h = H(level=logging.DEBUG)
    ws.logger.addHandler(h)
    old_level = ws.logger.level
    ws.logger.setLevel(logging.DEBUG)
    try:
        store = WeightStore(path)
        store.add(72.35, time=t())
        with open(path, "w") as f:
            f.write("junk 72.35")
        WeightStore(path)
    finally:
        ws.logger.removeHandler(h)
        ws.logger.setLevel(old_level)
    assert records  # 損毀路徑確實有記錄，測試才有保護力
    assert not any("72.35" in r or "72.3" in r for r in records)


def test_same_time_keeps_insertion_order_after_reload(path):
    store = WeightStore(path)
    same = t(3, 9)
    for kg in (70.0, 71.0, 72.0, 73.0, 74.0, 75.0):
        store.add(kg, time=same)
    assert [r.kg for r in store.records] == [70.0, 71.0, 72.0, 73.0, 74.0, 75.0]
    assert [r.kg for r in WeightStore(path).records] == [70.0, 71.0, 72.0, 73.0, 74.0, 75.0]


@pytest.mark.parametrize("when", [
    datetime(1970, 1, 1, tzinfo=TZ), datetime(1999, 12, 31, tzinfo=TZ), datetime(1970, 1, 1),
    datetime(2101, 1, 1, tzinfo=TZ),
])
def test_out_of_range_time_rejected(path, when):
    store = WeightStore(path)
    with pytest.raises(ValueError):
        store.add(70, time=when)
    assert store.records == []


def test_file_with_out_of_range_year_is_corrupt(path, tmp_path):
    with open(path, "w", encoding="utf-8") as f:
        f.write('{"version": 1, "records": [{"id": "a", "time": "1970-01-01T00:00:00+00:00", '
                '"kg": 70, "source": "scale"}]}')
    store = WeightStore(path)
    assert store.records == []
    assert len(backups(tmp_path)) == 1
