"""
services/weight_store.py
體重紀錄儲存（純 Python，不依賴 Qt）。

- 檔案格式：{"version": 1, "records": [{"id", "time"(ISO 8601 含時區), "kg", "source"}]}，UTF-8。
- 寫入採「同目錄暫存檔 + fsync + os.replace」原子取代；寫入失敗時記憶體狀態不變並拋出例外。
- 檔案不存在視為空；JSON 損毀或結構不符時，先把原檔改名備份（weight_log.corrupt-時間戳.json）再從空開始，
  備份路徑放在 corrupt_backup 供 UI 提示。備份失敗、讀取時 OSError、版本比程式新時，一律不當成空資料：
  之後寫入前會重新嘗試讀取，仍失敗就拋出 WeightStoreError，避免蓋掉歷史紀錄。
- 體重數值屬個資，不寫入日誌。
"""

import json
import math
import os
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime

from utils.logger import get_logger

logger = get_logger(__name__)

FILE_VERSION = 1
KG_MIN = 20.0
KG_MAX = 200.0
SOURCES = ("scale", "manual")
MIN_YEAR = 2000  # 時間下限／上限：避免 Windows 上 1970 以前的 astimezone() 丟 OSError
MAX_YEAR = 2100


class WeightStoreError(Exception):
    """儲存庫目前不能安全寫入（讀取失敗、備份失敗、版本較新等）。"""


@dataclass(frozen=True)
class WeightRecord:
    id: str
    time: datetime  # 含時區
    kg: float
    source: str  # "scale" | "manual"


def validate_kg(kg):
    """kg 必須是有限數（排除 bool）且在 20–200 之間，否則 raise ValueError。回傳 float。"""
    if isinstance(kg, bool) or not isinstance(kg, (int, float)):
        raise ValueError("體重必須是數字")
    value = float(kg)
    if not math.isfinite(value) or not (KG_MIN <= value <= KG_MAX):
        raise ValueError(f"體重必須介於 {KG_MIN:g} 到 {KG_MAX:g} 公斤")
    return value


def validate_time(when):
    """時間必須是 datetime 且年份在 2000–2100；否則 raise ValueError（不做任何時區轉換）。"""
    if not isinstance(when, datetime):
        raise ValueError("time 必須是 datetime")
    if not (MIN_YEAR <= when.year <= MAX_YEAR):
        raise ValueError(f"時間年份必須介於 {MIN_YEAR} 到 {MAX_YEAR}")
    return when


def _record_to_json(rec):
    return {"id": rec.id, "time": rec.time.isoformat(), "kg": rec.kg, "source": rec.source}


def _record_from_json(item):
    """單筆解析；任何不合法都 raise ValueError。"""
    if not isinstance(item, dict):
        raise ValueError("紀錄不是物件")
    rid = item.get("id")
    if not isinstance(rid, str) or not rid:
        raise ValueError("id 不合法")
    raw_time = item.get("time")
    if not isinstance(raw_time, str):
        raise ValueError("time 不合法")
    when = datetime.fromisoformat(raw_time)
    validate_time(when)
    if when.tzinfo is None or when.utcoffset() is None:
        raise ValueError("time 缺少時區")
    kg = validate_kg(item.get("kg"))
    source = item.get("source")
    if source not in SOURCES:
        raise ValueError("source 不合法")
    return WeightRecord(rid, when, kg, source)


class WeightStore:
    """path 為 None 時只存在記憶體（測試與預覽用，不碰磁碟）。"""

    def __init__(self, path=None):
        self._path = os.fspath(path) if path is not None else None
        self._records = []
        self._loaded = False
        self._load_error = None
        self._corrupt_backup = None
        self._load()

    # ------------------------------------------------------------ 狀態

    @property
    def records(self):
        """依時間由舊到新排序的紀錄（複本）。"""
        return list(self._records)

    @property
    def corrupt_backup(self):
        """檔案損毀並已備份時的備份路徑；否則 None。UI 可據此提示使用者。"""
        return self._corrupt_backup

    def acknowledge_corruption(self):
        """UI 已提示過損毀備份後呼叫，之後 corrupt_backup 回到 None。"""
        self._corrupt_backup = None

    @property
    def load_error(self):
        """目前無法安全寫入的原因（使用者可讀）；一切正常為 None。"""
        return self._load_error

    @property
    def writable(self):
        return self._loaded

    # ------------------------------------------------------------ 讀取

    def reload(self):
        """重新讀取檔案；回傳是否成功。"""
        return self._load()

    def _load(self):
        if self._path is None:
            self._loaded = True
            self._load_error = None
            return True
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                text = f.read()
        except FileNotFoundError:
            self._records = []
            self._mark_ok()
            return True
        except UnicodeDecodeError:
            return self._handle_corrupt("編碼不是 UTF-8")
        except OSError as e:
            # 暫時被鎖等：不能當成空資料，否則下次寫入會蓋掉歷史
            logger.warning("讀取體重紀錄檔失敗：%s", e)
            self._loaded = False
            self._load_error = "目前無法讀取體重紀錄檔，為避免覆蓋歷史紀錄，暫時不能新增或刪除。"
            return False

        try:
            data = json.loads(text)
        except ValueError:
            return self._handle_corrupt("JSON 格式錯誤")

        if not isinstance(data, dict) or "records" not in data:
            return self._handle_corrupt("結構不符")
        version = data.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            return self._handle_corrupt("版本欄位不合法")
        if version > FILE_VERSION:
            # 較新版本程式寫的檔：不備份也不覆蓋
            logger.warning("體重紀錄檔版本 %s 比此程式支援的 %s 新", version, FILE_VERSION)
            self._loaded = False
            self._load_error = "體重紀錄檔來自較新版本的程式，為避免覆蓋，暫時不能新增或刪除。"
            return False
        items = data["records"]
        if not isinstance(items, list):
            return self._handle_corrupt("records 不是陣列")
        records = []
        seen = set()
        try:
            for item in items:
                rec = _record_from_json(item)
                if rec.id in seen:
                    raise ValueError("id 重複")
                seen.add(rec.id)
                records.append(rec)
        except (ValueError, TypeError) as e:
            return self._handle_corrupt(f"有不合法的紀錄（{type(e).__name__}）")
        self._records = self._sorted(records)
        self._mark_ok()
        return True

    def _mark_ok(self):
        self._loaded = True
        self._load_error = None

    def _handle_corrupt(self, reason):
        """損毀：先把原檔改名備份，成功才從空開始；備份失敗時維持不可寫入。"""
        logger.warning("體重紀錄檔損毀（%s），嘗試備份後從空開始", reason)
        directory = os.path.dirname(os.path.abspath(self._path))
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = os.path.join(directory, f"weight_log.corrupt-{stamp}")
        backup = base + ".json"
        n = 1
        while os.path.exists(backup):
            n += 1
            backup = f"{base}-{n}.json"
        try:
            os.replace(self._path, backup)
        except OSError as e:
            logger.error("備份損毀的體重紀錄檔失敗：%s", e)
            self._records = []
            self._loaded = False
            self._load_error = "體重紀錄檔已損毀且無法備份，為避免覆蓋，暫時不能新增或刪除。"
            return False
        self._records = []
        self._corrupt_backup = backup
        self._mark_ok()
        return True

    # ------------------------------------------------------------ 寫入

    @staticmethod
    def _sorted(records):
        return sorted(records, key=lambda r: r.time)  # 穩定排序：同時間維持加入順序

    def _ensure_writable(self):
        if self._loaded:
            return
        if not self._load():
            raise WeightStoreError(self._load_error or "體重紀錄目前無法寫入")

    def _write(self, records):
        """原子寫入 records；失敗 raise（不動記憶體）。"""
        if self._path is None:
            return
        directory = os.path.dirname(os.path.abspath(self._path))
        os.makedirs(directory, exist_ok=True)
        payload = {"version": FILE_VERSION, "records": [_record_to_json(r) for r in records]}
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".weight_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self._path)
        except BaseException:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise

    def add(self, kg, time=None, source="scale"):
        """新增一筆並寫檔；成功回傳 WeightRecord。time 為 None 取現在；無時區視為本機時區。"""
        value = round(validate_kg(kg), 2)
        if source not in SOURCES:
            raise ValueError("source 必須是 scale 或 manual")
        when = time if time is not None else datetime.now()
        validate_time(when)
        if when.tzinfo is None or when.utcoffset() is None:
            when = when.astimezone()
        self._ensure_writable()
        rec = WeightRecord(uuid.uuid4().hex, when, value, source)
        new_records = self._sorted(self._records + [rec])
        self._write(new_records)  # 失敗時拋出，記憶體維持原狀（回滾）
        self._records = new_records
        return rec

    def delete(self, record_id):
        """刪除指定 id 並寫檔；找不到回傳 False。"""
        self._ensure_writable()
        new_records = [r for r in self._records if r.id != record_id]
        if len(new_records) == len(self._records):
            return False
        self._write(new_records)
        self._records = new_records
        return True
