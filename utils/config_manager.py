"""
utils/config_manager.py
設定檔持久化管理模組 (JSON Config Storage)
負責存取 config.json 設定檔（包含提醒間隔分鐘數、開機自啟設定等）。
"""

import os
import json
from datetime import datetime

from utils.logger import get_logger
from utils.paths import CONFIG_PATH, DATA_DIR

logger = get_logger(__name__)

DEFAULT_CONFIG = {
    "interval_minutes": 10,
    "autostart": False,
    "minimize_to_tray": True,
    "google_account": "",
    "height_cm": 0,  # 身高（公分），0 代表未設定；體重頁用來算 BMI
    "last_updated": ""
}

HEIGHT_CM_MIN = 50  # 1–49 視為未設定，避免 BMI 出現荒謬值
HEIGHT_CM_MAX = 250


def get_height_cm(config):
    """從設定取出身高（公分）；未設定或手動改壞的值（非數字、低於 50、超過 250、bool）一律回傳 0。"""
    try:
        value = (config or {}).get("height_cm", 0)
    except AttributeError:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if value != value or value in (float("inf"), float("-inf")):
        return 0
    value = int(value)
    return value if HEIGHT_CM_MIN <= value <= HEIGHT_CM_MAX else 0


class ConfigManager:
    @staticmethod
    def load_config():
        """讀取設定檔 config.json，若不存在或損壞則傳回預設設定"""
        try:
            if os.path.exists(CONFIG_PATH):
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    # 確保所有預設鍵值皆存在
                    config = DEFAULT_CONFIG.copy()
                    config.update(data)
                    return config
        except Exception as e:
            logger.exception("讀取設定檔失敗，使用預設值")
        
        return DEFAULT_CONFIG.copy()

    @staticmethod
    def save_config(config_data):
        """將設定資料寫入 config.json"""
        try:
            config = DEFAULT_CONFIG.copy()
            config.update(config_data)
            config["last_updated"] = datetime.now().isoformat()

            os.makedirs(DATA_DIR, exist_ok=True)
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(config, f, ensure_ascii=False, indent=4)
            return True
        except Exception as e:
            logger.exception("寫入設定檔失敗")
            return False


def save_config_or_warn(config, saver, notify):
    """以 saver(config) 寫入設定；失敗（回傳假值或拋例外）時呼叫 notify(title, message) 提示使用者。
    回傳是否成功。"""
    try:
        ok = bool(saver(config))
    except Exception:
        logger.exception("儲存設定時發生例外")
        ok = False
    if not ok:
        notify("設定儲存失敗", "無法寫入設定檔，這次的變更下次啟動時可能不會保留。")
    return ok
