from utils import config_manager
from utils.config_manager import ConfigManager, DEFAULT_CONFIG


def _patch(monkeypatch, tmp_path):
    cfg = tmp_path / "data" / "config.json"
    monkeypatch.setattr(config_manager, "CONFIG_PATH", str(cfg))
    monkeypatch.setattr(config_manager, "DATA_DIR", str(tmp_path / "data"))
    return cfg


def test_missing_file_returns_default(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    assert ConfigManager.load_config() == DEFAULT_CONFIG


def test_corrupt_json_returns_default(monkeypatch, tmp_path):
    cfg = _patch(monkeypatch, tmp_path)
    cfg.parent.mkdir()
    cfg.write_text("{not json", encoding="utf-8")
    assert ConfigManager.load_config() == DEFAULT_CONFIG


def test_save_then_load_roundtrip(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    assert ConfigManager.save_config({"interval_minutes": 25}) is True
    assert ConfigManager.load_config()["interval_minutes"] == 25


# ---------------------------------------------------------------- height_cm

def test_default_height_is_unset():
    assert DEFAULT_CONFIG["height_cm"] == 0


def test_old_config_without_height_loads_with_default(monkeypatch, tmp_path):
    cfg = _patch(monkeypatch, tmp_path)
    cfg.parent.mkdir()
    cfg.write_text('{"interval_minutes": 20}', encoding="utf-8")
    loaded = ConfigManager.load_config()
    assert loaded["height_cm"] == 0
    assert loaded["interval_minutes"] == 20


def test_height_roundtrip(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    ConfigManager.save_config({"height_cm": 170})
    assert ConfigManager.load_config()["height_cm"] == 170


import pytest  # noqa: E402

from utils.config_manager import get_height_cm  # noqa: E402


@pytest.mark.parametrize("raw,expected", [
    (170, 170), (170.9, 170), (50, 50), (49, 0), (1, 0), (30, 0), (250, 250),
    (0, 0), (-1, 0), (251, 0), (10 ** 9, 0),
    ("170", 0), (None, 0), (True, 0), (False, 0), ([], 0), ({}, 0),
    (float("nan"), 0), (float("inf"), 0),
])
def test_get_height_cm_sanitizes(raw, expected):
    assert get_height_cm({"height_cm": raw}) == expected


def test_get_height_cm_missing_key_or_bad_config():
    assert get_height_cm({}) == 0
    assert get_height_cm(None) == 0
    assert get_height_cm("oops") == 0
