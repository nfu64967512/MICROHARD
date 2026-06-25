#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Microhard pMDDL 雙邊 RSSI 監控 — CLI 儀表板
================================================================
單一職責: 命令列輸出層。設備存取/解析/分級皆來自 microhard_core。

用法:
  python microhard_cli.py            # 雙端即時儀表板
  python microhard_cli.py --once     # 各抓一次後印出 (測試/管線)
  python microhard_cli.py --probe 192.167.30.44   # 探測資料端點 (診斷)

相依: pip install requests beautifulsoup4
"""

import os
import re
import sys
import time
import threading

from microhard_core import (
    MicrohardRadio, grade_rssi,
    DEVICES, POLL_INTERVAL, STATUS_PATH,
)


# ════════════════════════════════════════════════════════════════
#  終端機顏色
# ════════════════════════════════════════════════════════════════

_ANSI = {
    "reset": "\033[0m", "bold": "\033[1m", "dim": "\033[2m",
    "red": "\033[91m", "green": "\033[92m", "yellow": "\033[93m",
    "magenta": "\033[95m", "cyan": "\033[96m", "white": "\033[97m",
    "grey": "\033[90m",
}

# 分級語意 key → ANSI 色名 (顏色決定權在前端; core 只給語意)
GRADE_ANSI = {
    "excellent": "green", "good": "cyan", "fair": "yellow",
    "poor": "magenta", "terrible": "red", "none": "grey",
}


def _enable_windows_ansi():
    if os.name != "nt":
        return
    try:
        import ctypes
        k = ctypes.windll.kernel32
        k.SetConsoleMode(k.GetStdHandle(-11), 7)  # ENABLE_VIRTUAL_TERMINAL
    except Exception:
        for key in _ANSI:
            _ANSI[key] = ""


def c(text, color):
    return f"{_ANSI.get(color, '')}{text}{_ANSI['reset']}"


# ════════════════════════════════════════════════════════════════
#  並行 poller (每台設備一條執行緒)
# ════════════════════════════════════════════════════════════════

class RadioPoller(threading.Thread):
    def __init__(self, radio, interval=POLL_INTERVAL):
        super().__init__(daemon=True)
        self.radio = radio
        self.interval = interval
        self.latest = MicrohardRadio.empty_result("尚未取得")
        self.updated_at = 0.0
        self._stop = threading.Event()
        self._lock = threading.Lock()

    def run(self):
        while not self._stop.is_set():
            t0 = time.time()
            try:
                result = self.radio.read()
            except Exception as e:
                result = MicrohardRadio.empty_result(str(e))
            with self._lock:
                self.latest = result
                self.updated_at = time.time()
            self._stop.wait(max(0.1, self.interval - (time.time() - t0)))

    def snapshot(self):
        with self._lock:
            return dict(self.latest), self.updated_at

    def stop(self):
        self._stop.set()


# ════════════════════════════════════════════════════════════════
#  CLI 儀表板
# ════════════════════════════════════════════════════════════════

def _clear():
    os.system("cls" if os.name == "nt" else "clear")


def _strip_pad(s, width):
    """以去除 ANSI 後的可見長度補空白到 width。"""
    visible = re.sub(r'\033\[[0-9;]*m', '', s)
    return s + " " * max(0, width - len(visible))


def render(pollers):
    lines = []
    bar = "═" * 64
    lines.append(c("╔" + bar + "╗", "cyan"))
    lines.append(c("║", "cyan")
                 + c(" Microhard pMDDL 雙邊 RSSI 監控 ".center(64), "bold")
                 + c("║", "cyan"))
    lines.append(c("╠" + bar + "╣", "cyan"))

    now = time.time()
    for name, poller in pollers.items():
        snap, ts = poller.snapshot()
        rssi, snr = snap.get("rssi"), snap.get("snr")
        zh, en, key = grade_rssi(rssi)
        color = GRADE_ANSI.get(key, "grey")
        age = now - ts if ts else 999

        head = f" {name}  ({poller.radio.ip})"
        lines.append(c("║", "cyan") + c(f"{head:<64}", "white") + c("║", "cyan"))

        if snap.get("ok"):
            rssi_str = c(f"{rssi:>6.1f} dBm", color) if rssi is not None \
                       else c("    —  dBm", "grey")
            stale = c("  [資料較舊]", "yellow") if age > POLL_INTERVAL * 4 else ""
            body = f"     RSSI: {rssi_str}    狀態: {c(f'{zh} ({en})', color)}{stale}"
            lines.append(c("║", "cyan") + _strip_pad(body, 64) + c("║", "cyan"))
            extra = f"     SNR : {snr if snr is not None else '—'} dB"
            if snap.get("mac"):
                extra += f"     MAC: {snap['mac']}"
            lines.append(c("║", "cyan") + _strip_pad(extra, 64) + c("║", "cyan"))
        else:
            err = c(f"     ✗ {snap.get('error', '無法取得')}", "red")
            lines.append(c("║", "cyan") + _strip_pad(err, 64) + c("║", "cyan"))
            lines.append(c("║", "cyan") + f"{'':<64}" + c("║", "cyan"))

        lines.append(c("╟" + "─" * 64 + "╢", "grey"))

    lines[-1] = c("╚" + bar + "╝", "cyan")
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    lines.append(c(f"  更新: {stamp}   (每 {POLL_INTERVAL:g}s 刷新, Ctrl+C 結束)",
                   "dim"))
    _clear()
    print("\n".join(lines))


def run_dashboard():
    _enable_windows_ansi()
    pollers = {name: RadioPoller(MicrohardRadio(name, ip))
               for name, ip in DEVICES.items()}
    for p in pollers.values():
        p.start()
    try:
        while True:
            render(pollers)
            time.sleep(POLL_INTERVAL)
    except KeyboardInterrupt:
        print("\n結束監控。")
    finally:
        for p in pollers.values():
            p.stop()


# ════════════════════════════════════════════════════════════════
#  測試 / 診斷模式
# ════════════════════════════════════════════════════════════════

def run_once():
    _enable_windows_ansi()
    for name, ip in DEVICES.items():
        radio = MicrohardRadio(name, ip)
        ok = radio.login()
        print(f"\n[{name}] {ip}  登入={'OK' if ok else '失敗: ' + radio.last_error}")
        if radio.data_url:
            print(f"  資料端點: {radio.data_url}")
        sig = radio.read()
        if sig["ok"]:
            zh, en, _ = grade_rssi(sig["rssi"])
            print(f"  RSSI={sig['rssi']} dBm  SNR={sig['snr']} dB  "
                  f"Noise={sig.get('noise')} dBm  狀態={zh}({en})  MAC={sig['mac']}")
            print(f"  Tx Power={sig.get('tx_power')}  頻率={sig.get('frequency')}  "
                  f"頻寬={sig.get('bandwidth')}  模式={sig.get('op_mode')}  "
                  f"網路ID={sig.get('network_id')}")
        else:
            print(f"  讀取失敗: {sig['error']}")


def run_probe(ip):
    print(f"=== 探測 {ip} ===")
    radio = MicrohardRadio("probe", ip)
    if not radio.login():
        print(f"登入失敗: {radio.last_error}")
        return
    print(f"登入 OK。探測到的資料端點: {radio.data_url}")
    paths = ["/js/status-rf-mhs.js", STATUS_PATH] + radio._DATA_FALLBACKS
    for p in paths:
        try:
            r = radio._fetch(radio.base + p)
            flag = radio._looks_like_data(r.text)
            print(f"  {p:<45} {r.status_code}  len={len(r.text):<6} has_rssi={flag}")
            if flag and len(r.text) < 3000:
                print("    ── 內容 ──")
                print("    " + r.text.strip().replace("\n", "\n    ")[:1500])
        except Exception as e:
            print(f"  {p:<45} ERR {e}")


# ════════════════════════════════════════════════════════════════
#  Entry
# ════════════════════════════════════════════════════════════════

def main():
    args = sys.argv[1:]
    if not args:
        run_dashboard()
    elif args[0] == "--once":
        run_once()
    elif args[0] == "--probe" and len(args) >= 2:
        run_probe(args[1])
    elif args[0] == "--probe":
        print("用法: python microhard_cli.py --probe <IP>")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
