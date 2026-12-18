"""
scripts/scale_scan.py
藍牙體重計（OKOK 國際版 app 用的 BLE 體重計，例如 MTK/A1）探測工具。

目的：先確認筆電能不能直接收到體重計的資料、資料放在哪幾個 byte，
確定可用後再設計如何整合進 Secretary 主程式。本腳本不 import 主程式、不讀 data/。

用法（Windows，需電腦藍牙開啟；量測時請先關掉手機藍牙或 OKOK app，以免手機先把體重計連走）：

    1) 列出附近 BLE 裝置，站上體重計讓它亮起來，找出訊號最強的新裝置：
        python scripts/scale_scan.py list --seconds 20

    2) 盯住那台裝置，看廣播封包怎麼變化；--target 填體重計螢幕上顯示的體重，
       腳本會標出哪幾個 byte 換算後等於這個數字：
        python scripts/scale_scan.py watch --address AA:BB:CC:DD:EE:FF --target 72.4 --csv scale_log.csv

    3) 如果廣播裡找不到體重，改成連線，列出 GATT 服務並訂閱所有 notify 特徵值：
        python scripts/scale_scan.py explore --address AA:BB:CC:DD:EE:FF --target 72.4
"""

import argparse
import asyncio
import csv
import os
import sys
from datetime import datetime

# 體重候選值的合理範圍（公斤）與換算除數
WEIGHT_MIN_KG = 20.0
WEIGHT_MAX_KG = 200.0
DIVISORS = (10, 100)
DEFAULT_TOLERANCE_KG = 0.15


# ---------------------------------------------------------------------------
# 純函式：封包解析（不依賴 bleak，方便單元測試）
# ---------------------------------------------------------------------------

def full_payload(company_id: int, data: bytes) -> bytes:
    """還原 manufacturer data 的完整位元組。

    bleak 會把前 2 byte（little-endian 的 company id）拆出來當 dict key。
    很多白牌體重計把資料塞在這 2 byte 裡，所以分析時要接回去。
    """
    return company_id.to_bytes(2, "little") + bytes(data)


def weight_candidates(payload: bytes, lo: float = WEIGHT_MIN_KG, hi: float = WEIGHT_MAX_KG):
    """列出所有「相鄰 2 byte 換算成公斤後落在合理範圍」的位置。

    回傳 [(offset, endian, divisor, kg), ...]，offset 以完整 payload 計。
    """
    out = []
    for i in range(len(payload) - 1):
        pair = payload[i:i + 2]
        for endian in ("big", "little"):
            raw = int.from_bytes(pair, endian)
            for div in DIVISORS:
                kg = raw / div
                if lo <= kg <= hi:
                    out.append((i, endian, div, kg))
    return out


def match_target(payload: bytes, target_kg: float, tol: float = DEFAULT_TOLERANCE_KG):
    """找出換算後最接近使用者看到的體重（target_kg ± tol）的位置。"""
    return [c for c in weight_candidates(payload, 0.0, 10_000.0) if abs(c[3] - target_kg) <= tol]


def format_candidate(c) -> str:
    offset, endian, div, kg = c
    return f"byte[{offset}:{offset + 2}] {'BE' if endian == 'big' else 'LE'} /{div} = {kg:.2f} kg"


def hexs(b: bytes) -> str:
    return b.hex(" ").upper()


# ---------------------------------------------------------------------------
# BLE 操作（需要 bleak）
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def _address_match(addr: str, wanted) -> bool:
    return wanted is None or addr.upper() == wanted.upper()


def _name_match(name, wanted) -> bool:
    return wanted is None or (name is not None and wanted.lower() in name.lower())


async def cmd_list(args) -> None:
    from bleak import BleakScanner

    seen = {}

    def on_adv(device, adv):
        seen[device.address] = (device, adv)

    print(f"掃描 {args.seconds} 秒中……現在站上體重計讓它亮起來。")
    async with BleakScanner(detection_callback=on_adv):
        await asyncio.sleep(args.seconds)

    rows = sorted(seen.values(), key=lambda da: da[1].rssi or -999, reverse=True)
    print(f"\n共 {len(rows)} 台裝置（依訊號強度排序，體重計通常在最前面幾台）：\n")
    for device, adv in rows:
        if not _name_match(adv.local_name or device.name, args.name):
            continue
        mfr = ", ".join(f"0x{cid:04X}" for cid in adv.manufacturer_data) or "-"
        svc = ", ".join(u[4:8] if u.endswith("-0000-1000-8000-00805f9b34fb") else u
                        for u in adv.service_uuids) or "-"
        print(f"{device.address}  RSSI {adv.rssi:>4}  名稱 {adv.local_name or device.name or '(無)'}"
              f"  mfr {mfr}  svc {svc}")


async def cmd_watch(args) -> None:
    from bleak import BleakScanner

    last = {}
    writer = None
    csv_file = None
    if args.csv:
        new_file = not os.path.exists(args.csv)
        csv_file = open(args.csv, "a", newline="", encoding="utf-8")
        writer = csv.writer(csv_file)
        if new_file:
            writer.writerow(["time", "address", "rssi", "kind", "key", "hex"])

    def report(addr, rssi, kind, key, payload: bytes):
        if last.get((addr, kind, key)) == payload:
            return
        last[(addr, kind, key)] = payload
        print(f"[{_now()}] {addr} RSSI {rssi:>4} {kind} {key}: {hexs(payload)}")
        if writer:
            writer.writerow([datetime.now().isoformat(timespec="milliseconds"), addr, rssi, kind, key, payload.hex()])
            csv_file.flush()
        if args.target is not None:
            hits = match_target(payload, args.target, args.tol)
            for c in hits:
                print(f"    ★ 符合 {args.target} kg：{format_candidate(c)}")
        elif args.candidates:
            for c in weight_candidates(payload):
                print(f"    候選：{format_candidate(c)}")

    def on_adv(device, adv):
        if not _address_match(device.address, args.address):
            return
        if not _name_match(adv.local_name or device.name, args.name):
            return
        for cid, data in adv.manufacturer_data.items():
            report(device.address, adv.rssi, "mfr", f"0x{cid:04X}", full_payload(cid, data))
        for uuid, data in adv.service_data.items():
            report(device.address, adv.rssi, "svc", uuid, bytes(data))

    print("監看廣播中，按 Ctrl+C 結束。只有封包內容改變時才會印出。")
    async with BleakScanner(detection_callback=on_adv):
        try:
            if args.seconds:
                await asyncio.sleep(args.seconds)
            else:
                while True:
                    await asyncio.sleep(3600)
        finally:
            if csv_file:
                csv_file.close()


async def cmd_explore(args) -> None:
    from bleak import BleakClient, BleakScanner

    print(f"尋找 {args.address}……（站上體重計讓它亮起來）")
    device = await BleakScanner.find_device_by_address(args.address, timeout=30.0)
    if device is None:
        print("找不到裝置：請確認位址正確、體重計已亮起，且手機沒有先連上它。")
        return

    async with BleakClient(device) as client:
        print(f"已連線：{client.address}\n")
        notify_chars = []
        for service in client.services:
            print(f"Service {service.uuid}  {service.description}")
            for ch in service.characteristics:
                props = ",".join(ch.properties)
                print(f"    Char {ch.uuid}  [{props}]  {ch.description}")
                if "notify" in ch.properties or "indicate" in ch.properties:
                    notify_chars.append(ch)

        def make_handler(uuid):
            def handler(_sender, data: bytearray):
                payload = bytes(data)
                print(f"[{_now()}] notify {uuid}: {hexs(payload)}")
                if args.target is not None:
                    for c in match_target(payload, args.target, args.tol):
                        print(f"    ★ 符合 {args.target} kg：{format_candidate(c)}")
            return handler

        for ch in notify_chars:
            try:
                await client.start_notify(ch, make_handler(ch.uuid))
                print(f"已訂閱 {ch.uuid}")
            except Exception as exc:  # noqa: BLE001 - 探測工具，失敗就略過該特徵值
                print(f"訂閱 {ch.uuid} 失敗：{exc}")

        print(f"\n等待通知 {args.seconds} 秒，請在體重計上站穩直到數字定住。")
        await asyncio.sleep(args.seconds)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="藍牙體重計探測工具")
    sub = p.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("list", help="列出附近 BLE 裝置")
    pl.add_argument("--seconds", type=float, default=20)
    pl.add_argument("--name", help="只顯示名稱含此字串的裝置")

    pw = sub.add_parser("watch", help="監看廣播封包變化")
    pw.add_argument("--address", help="只看這個位址（建議先用 list 找出來）")
    pw.add_argument("--name", help="只看名稱含此字串的裝置")
    pw.add_argument("--target", type=float, help="體重計螢幕顯示的體重（公斤），用來比對 byte 位置")
    pw.add_argument("--tol", type=float, default=DEFAULT_TOLERANCE_KG, help="比對容許誤差（公斤）")
    pw.add_argument("--candidates", action="store_true", help="沒給 --target 時，列出所有 20–200 kg 的候選值")
    pw.add_argument("--csv", help="把封包記錄到這個 CSV 檔")
    pw.add_argument("--seconds", type=float, default=0, help="監看秒數，0 表示直到 Ctrl+C")

    pe = sub.add_parser("explore", help="連線並列出 GATT 服務、訂閱 notify")
    pe.add_argument("--address", required=True)
    pe.add_argument("--target", type=float)
    pe.add_argument("--tol", type=float, default=DEFAULT_TOLERANCE_KG)
    pe.add_argument("--seconds", type=float, default=30)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        import bleak  # noqa: F401
    except ImportError:
        print("缺少 bleak 套件，請先執行：pip install -r requirements.txt")
        return 1
    handler = {"list": cmd_list, "watch": cmd_watch, "explore": cmd_explore}[args.cmd]
    try:
        asyncio.run(handler(args))
    except KeyboardInterrupt:
        print("\n已停止。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
