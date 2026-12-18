"""scripts/scale_scan.py 的封包解析純函式測試（不碰藍牙、不連網）。"""

import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "scale_scan.py"
_spec = importlib.util.spec_from_file_location("scale_scan", _PATH)
scale_scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scale_scan)


def test_full_payload_prepends_company_id_little_endian():
    assert scale_scan.full_payload(0x20CA, b"\x01\x02") == b"\xCA\x20\x01\x02"


def test_match_target_finds_big_endian_tenths():
    # 72.4 kg -> 724 = 0x02D4，放在 byte 3..4（big-endian）
    payload = bytes([0x00, 0x11, 0x22, 0x02, 0xD4, 0x33])
    hits = scale_scan.match_target(payload, 72.4)
    assert (3, "big", 10, pytest.approx(72.4)) in hits


def test_match_target_finds_little_endian_hundredths():
    # 65.20 kg -> 6520 = 0x1978，little-endian 為 78 19
    payload = bytes([0xFF, 0x78, 0x19, 0x00])
    hits = scale_scan.match_target(payload, 65.2)
    assert any(h[0] == 1 and h[1] == "little" and h[2] == 100 for h in hits)


def test_match_target_respects_tolerance():
    payload = bytes([0x02, 0xD4])  # 72.4 kg (BE /10)
    assert scale_scan.match_target(payload, 73.0, tol=0.1) == []


def test_weight_candidates_stay_in_range():
    for _off, _end, _div, kg in scale_scan.weight_candidates(bytes(range(16))):
        assert scale_scan.WEIGHT_MIN_KG <= kg <= scale_scan.WEIGHT_MAX_KG


def test_parser_requires_address_for_explore():
    with pytest.raises(SystemExit):
        scale_scan.build_parser().parse_args(["explore"])
