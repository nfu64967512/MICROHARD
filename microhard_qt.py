#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LinkScope · 雙邊鏈路監測台 (Microhard pMDDL2350)
================================================================
依「LinkScope 設計系統」重製的深色儀表台 — AESIL 實驗室 / 曾維士

整合功能 (單畫面):
  - 雙邊 RSSI / SNR / Noise 即時監測 + 大讀數 + 分級徽章 + 品質條
  - Tx Power / 頻率 / 頻寬 / 模式 / 網路ID / 調變 / MAC
  - 即時折線圖 (RSSI / SNR), 含靈敏度 -78 與鏈路丟失 -90 門檻線
  - Ping 工具 (單次 / 連續) + 統計
  - 連線設定 (可即時改) / Log 主控台 / CSV 自動紀錄 / Demo 模式

後端沿用 microhard_core.py (已實機驗證: getradio.sh 解析)。
相依: pip install PyQt6 pyqtgraph requests beautifulsoup4
執行: python microhard_qt.py
"""

import os
import csv
import math
import platform
import re
import subprocess
import sys
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from PyQt6 import QtCore, QtGui, QtWidgets
from PyQt6.QtCore import Qt, QThread, pyqtSignal
import pyqtgraph as pg

from microhard_core import (
    MicrohardRadio, DemoRadio, RadioBase, grade_rssi, interruptible_sleep,
    temp_alert, volt_alert, rssi_quality_pct, decode_console,
    DEVICES, USERNAME, PASSWORD, SCHEME, POLL_INTERVAL, MAP_CONFIG, THEME,
)
import microhard_map
import microhard_spectrum
from microhard_map import MapView, make_position_worker, haversine_km
from microhard_spectrum import SpectrumWidget
from microhard_diag import (
    TracerouteWorker, IperfWorker, ArpWorker, DiscoveryWorker,
    iperf_binary, local_subnet_guess, demo_dhcp_leases,
)
from microhard_thread import retire_thread, join_pending_threads
import microhard_theme as T


# ════════════════════════════════════════════════════════════════
#  LinkScope 設計 token (色票取自共用調色盤 microhard_theme — 單一來源)
# ════════════════════════════════════════════════════════════════

class TOK:
    """LinkScope 色 token; 值由 microhard_theme 的當前模式注入 (TOK.apply)。
    深色/淺色切換時呼叫 _apply_palette() 重新注入。"""
    @classmethod
    def apply(cls):
        p = T.palette()
        cls.bg_app = p["BG_APP"]
        cls.bg_sunken = p["BG_SUNKEN"]
        cls.surface = p["SURFACE"]
        cls.surface_raised = p["SURFACE_RAISED"]
        cls.surface_hover = p["SURFACE_HOVER"]
        cls.border_subtle = p["BORDER_SUBTLE"]
        cls.border_default = p["BORDER_DEFAULT"]
        cls.text_primary = p["TEXT_PRIMARY"]
        cls.text_secondary = p["TEXT_SECONDARY"]
        cls.text_muted = p["TEXT_MUTED"]
        cls.text_faint = p["TEXT_FAINT"]
        cls.accent = p["ACCENT"]
        cls.accent_hover = p["ACCENT_HOVER"]
        cls.accent_ink = p["ACCENT_INK"]
        cls.ground = p["GROUND"]
        cls.sky = p["SKY"]
        cls.g_excellent = p["G_EXCELLENT"]
        cls.g_good = p["G_GOOD"]
        cls.g_fair = p["G_FAIR"]
        cls.g_poor = p["G_POOR"]
        cls.g_terrible = p["G_TERRIBLE"]
        cls.g_none = p["G_NONE"]
        cls.th_sens = p["TH_SENS"]
        cls.th_loss = p["TH_LOSS"]


# 間距 (4px base) 與圓角
SP = {1: 4, 2: 8, 3: 12, 4: 16, 5: 20, 6: 24, 8: 32, 10: 40, 12: 48, 16: 64}
R_SM, R_MD, R_LG, R_PILL = 6, 8, 10, 999

# 監控對象由 config 的 devices 驅動 (支援 N 台; 第一台視為中心/master)
SIDES = list(DEVICES.keys()) or ["地面端", "天空端"]
_DEFAULT_EN = {"地面端": "Ground", "天空端": "Sky"}
_MAP_NODES = MAP_CONFIG.get("nodes", {})
SIDE_EN = {n: (_MAP_NODES.get(n, {}).get("en") or _DEFAULT_EN.get(n, ""))
           for n in SIDES}
GRADE_HEX = {}      # grade_rssi() 語意 key → hex (顏色決定權在前端)
SIDE_COLOR = {}     # 各台識別色


def _apply_palette():
    """依當前 theme 模式 (深/淺) 重新計算 TOK / GRADE_HEX / SIDE_COLOR。"""
    global GRADE_HEX, SIDE_COLOR
    TOK.apply()
    GRADE_HEX = {
        "excellent": TOK.g_excellent, "good": TOK.g_good, "fair": TOK.g_fair,
        "poor": TOK.g_poor, "terrible": TOK.g_terrible, "none": TOK.g_none,
    }
    # config 的 map.nodes[name].color 優先, 否則依序套用調色盤
    pal = [TOK.ground, TOK.sky, TOK.g_fair, TOK.g_poor, TOK.g_good,
           TOK.accent_hover, TOK.text_secondary]
    SIDE_COLOR = {n: (_MAP_NODES.get(n, {}).get("color") or pal[i % len(pal)])
                  for i, n in enumerate(SIDES)}


_apply_palette()


def _rgba(hexc, a=210):
    """hex → (r,g,b,a); 給 pyqtgraph 圖例/標籤底色用, 隨佈景深淺變。"""
    c = QtGui.QColor(hexc)
    return (c.red(), c.green(), c.blue(), a)


CHART_WINDOW_SEC = 300
MAX_POINTS = 2000

# 字體 (main() 由 _load_fonts() 設定)
#   FONT_*  = 單一家族名;  STACK_* = CSS font-family 後備鏈 (拉丁→中文)
FONT_MONO = "Consolas"
FONT_TEXT = "Microsoft JhengHei"
FONT_EN   = "Segoe UI"
STACK_MONO = "'Consolas','Microsoft JhengHei'"
STACK_EN   = "'Segoe UI','Microsoft JhengHei'"
STACK_TEXT = "'Microsoft JhengHei'"


def grade_lk(rssi):
    """回傳 (中文, English, hex)"""
    zh, en, name = grade_rssi(rssi)
    return zh, en, GRADE_HEX.get(name, TOK.g_none)


# ════════════════════════════════════════════════════════════════
#  全域樣式表
# ════════════════════════════════════════════════════════════════

def build_qss():
    return f"""
    QWidget {{
        background: {TOK.bg_app};
        color: {TOK.text_primary};
        font-family: {STACK_TEXT};
        font-size: 13px;
    }}
    QToolTip {{
        background: {TOK.surface_raised}; color: {TOK.text_primary};
        border: 1px solid {TOK.border_default}; padding: 4px 6px;
    }}
    /* 輸入框 */
    QLineEdit, QComboBox, QAbstractSpinBox {{
        background: {TOK.bg_sunken}; color: {TOK.text_primary};
        border: 1px solid {TOK.border_default}; border-radius: {R_SM}px;
        padding: 5px 8px; selection-background-color: {TOK.accent};
        selection-color: {TOK.accent_ink};
    }}
    QLineEdit:focus, QComboBox:focus, QAbstractSpinBox:focus {{
        border: 1px solid {TOK.accent};
    }}
    QComboBox::drop-down {{ border: none; width: 18px; }}
    QComboBox QAbstractItemView {{
        background: {TOK.surface_raised}; color: {TOK.text_primary};
        border: 1px solid {TOK.border_default};
        selection-background-color: {TOK.accent};
        selection-color: {TOK.accent_ink}; outline: none;
    }}
    QAbstractSpinBox::up-button, QAbstractSpinBox::down-button {{
        background: {TOK.surface_raised}; width: 16px; border: none;
    }}
    /* 按鈕 */
    QPushButton {{
        background: {TOK.surface_raised}; color: {TOK.text_primary};
        border: 1px solid {TOK.border_default}; border-radius: {R_MD}px;
        padding: 7px 14px; font-family: {STACK_EN}; font-size: 13px;
    }}
    QPushButton:hover {{ background: {TOK.surface_hover};
                         border-color: {TOK.text_faint}; }}
    QPushButton:pressed {{ background: {TOK.surface}; padding-top: 8px;
                           padding-bottom: 6px; }}
    QPushButton:disabled {{ color: {TOK.text_faint};
                            border-color: {TOK.border_subtle}; }}
    QPushButton#primary {{
        background: {TOK.accent}; color: {TOK.accent_ink};
        border: none; font-weight: 600;
    }}
    QPushButton#primary:hover {{ background: {TOK.accent_hover}; }}
    QPushButton#danger {{ color: {TOK.g_terrible};
                          border-color: {TOK.border_default}; }}
    /* 核取方塊 */
    QCheckBox {{ color: {TOK.text_secondary}; spacing: 6px; }}
    QCheckBox::indicator {{
        width: 15px; height: 15px; border-radius: 4px;
        border: 1px solid {TOK.border_default}; background: {TOK.bg_sunken};
    }}
    QCheckBox::indicator:checked {{
        background: {TOK.accent}; border-color: {TOK.accent};
    }}
    /* Log 主控台 */
    QPlainTextEdit {{
        background: {TOK.bg_sunken}; color: {TOK.text_secondary};
        border: 1px solid {TOK.border_subtle}; border-radius: {R_MD}px;
        font-family: {STACK_MONO}; font-size: 12px;
        selection-background-color: {TOK.accent};
    }}
    /* 品質條基底 (顏色於 instance 設定) */
    QProgressBar {{
        background: {TOK.bg_sunken}; border: 1px solid {TOK.border_subtle};
        border-radius: 5px; height: 16px; text-align: center;
        color: {TOK.text_secondary}; font-family: {STACK_MONO};
        font-size: 11px;
    }}
    QProgressBar::chunk {{ border-radius: 4px; }}
    QStatusBar {{ background: {TOK.bg_sunken}; color: {TOK.text_muted};
                  border-top: 1px solid {TOK.border_subtle}; }}
    QScrollBar:vertical {{ background: {TOK.bg_sunken}; width: 10px; margin: 0; }}
    QScrollBar::handle:vertical {{ background: {TOK.border_default};
                                   border-radius: 5px; min-height: 24px; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
    /* 分頁 (監測台 / 網路地圖) */
    QTabWidget::pane {{ border: 1px solid {TOK.border_subtle};
                        border-radius: {R_MD}px; top: -1px; }}
    QTabBar::tab {{ background: {TOK.surface}; color: {TOK.text_secondary};
        border: 1px solid {TOK.border_subtle}; border-bottom: none;
        padding: 7px 18px; margin-right: 2px; font-family: {STACK_EN};
        border-top-left-radius: {R_MD}px; border-top-right-radius: {R_MD}px; }}
    QTabBar::tab:selected {{ background: {TOK.surface_raised};
        color: {TOK.text_primary}; border-color: {TOK.border_default}; }}
    QTabBar::tab:hover {{ background: {TOK.surface_hover}; }}
    """


# ════════════════════════════════════════════════════════════════
#  基礎元件
# ════════════════════════════════════════════════════════════════

class Card(QtWidgets.QFrame):
    """LinkScope 面板: surface 底 + 1px 細邊框 + 10px 圓角"""
    def __init__(self):
        super().__init__()
        self.setStyleSheet(
            f"Card {{ background: {TOK.surface};"
            f" border: 1px solid {TOK.border_subtle};"
            f" border-radius: {R_LG}px; }}")
        self._lay = QtWidgets.QVBoxLayout(self)
        self._lay.setContentsMargins(SP[4], SP[3], SP[4], SP[4])
        self._lay.setSpacing(SP[2])

    def body(self):
        return self._lay


class StatusDot(QtWidgets.QWidget):
    """● 狀態點; active 時脈動 (唯一循環動畫)"""
    def __init__(self, color=TOK.text_muted, d=14):
        super().__init__()
        self.setFixedSize(d, d)
        self._color = QtGui.QColor(color)
        self._active = False
        self._phase = 0.0
        self._timer = QtCore.QTimer(self)
        self._timer.timeout.connect(self._tick)

    def set_state(self, active, color=None):
        if color:
            self._color = QtGui.QColor(color)
        self._active = active
        if active:
            self._timer.start(50)
        else:
            self._timer.stop()
        self.update()

    def _tick(self):
        self._phase = (self._phase + 0.05) % 1.0
        self.update()

    def paintEvent(self, _):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        cx, cy = self.width() / 2, self.height() / 2
        c = QtGui.QColor(self._color)
        if self._active:
            a = 0.5 + 0.5 * math.sin(self._phase * 2 * math.pi)
            glow = QtGui.QColor(c)
            glow.setAlphaF(0.30 * a)
            r = 3.5 + 3.0 * a
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(glow)
            p.drawEllipse(QtCore.QPointF(cx, cy), r, r)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c)
        p.drawEllipse(QtCore.QPointF(cx, cy), 3.5, 3.5)


class SignalMark(QtWidgets.QWidget):
    """品牌標記: 上升訊號條 (取代 emoji/圖示包)"""
    def __init__(self):
        super().__init__()
        self.setFixedSize(26, 20)

    def paintEvent(self, _):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        heights = [7, 11, 15, 20]
        x = 0
        for i, h in enumerate(heights):
            c = QtGui.QColor(TOK.accent)
            c.setAlphaF(0.55 + 0.15 * i)
            p.setBrush(c)
            p.drawRoundedRect(QtCore.QRectF(x, 20 - h, 4.5, h), 1.5, 1.5)
            x += 6.5


def label(text, color=TOK.text_secondary, size=13, mono=False,
          weight="normal", en=False):
    lb = QtWidgets.QLabel(text)
    stack = STACK_MONO if mono else (STACK_EN if en else STACK_TEXT)
    w = "600" if weight == "bold" else "normal"
    lb.setStyleSheet(
        f"color:{color}; font-family:{stack}; font-size:{size}px;"
        f"font-weight:{w}; background:transparent;")
    return lb


def logo_chip(filename, height, bg="#FFFFFF"):
    """把品牌 logo 放在淺色圓角底板上 (深色介面才看得清; 透明 PNG 也適用)"""
    chip = QtWidgets.QFrame()
    chip.setStyleSheet(f"background:{bg}; border:1px solid {TOK.border_subtle};"
                       f"border-radius:{R_SM}px;")
    hl = QtWidgets.QHBoxLayout(chip)
    hl.setContentsMargins(7, 4, 7, 4)
    hl.setSpacing(0)
    lb = QtWidgets.QLabel()
    lb.setStyleSheet("background:transparent; border:none;")
    path = Path(__file__).parent / "assets" / filename
    pix = QtGui.QPixmap(str(path))
    if not pix.isNull():
        pix = pix.scaledToHeight(
            height, Qt.TransformationMode.SmoothTransformation)
        lb.setPixmap(pix)
    else:
        lb.setText(filename)
    hl.addWidget(lb)
    return chip


# 共用樣式字串工廠 (DRY: 同一樣式只在這裡定義一次, 只變顏色)
def readout_qss(color):
    """56px 大讀數 (RSSI / 大數字) 樣式。"""
    return (f"color:{color}; font-family:{STACK_MONO};"
            f"font-size:56px; font-weight:600; background:transparent;")


def hdrstate_qss(color):
    """標頭狀態文字樣式。"""
    return (f"color:{color}; font-family:{STACK_EN};"
            f"font-size:13px; background:transparent;")


def pinglat_qss(color):
    """Ping 延遲讀數樣式。"""
    return (f"color:{color}; font-family:{STACK_MONO};"
            f"font-size:22px; font-weight:600; background:transparent;")


# ════════════════════════════════════════════════════════════════
#  跨平台 Ping
# ════════════════════════════════════════════════════════════════

def ping_once(host, timeout_ms=1000):
    """單次 ping, 回傳延遲(ms)或 None"""
    if not host:
        return None
    win = platform.system().lower() == "windows"
    if win:
        cmd = ["ping", "-n", "1", "-w", str(timeout_ms), host]
    else:
        cmd = ["ping", "-c", "1", "-W", str(max(1, timeout_ms // 1000)), host]
    try:
        p = subprocess.run(cmd, capture_output=True,
                           timeout=timeout_ms / 1000 + 2)
        out = decode_console(p.stdout + p.stderr)   # 多編碼解碼共用 (含 big5)
        for pat in (r'time[=<]\s*(\d+(?:\.\d+)?)\s*ms',
                    r'時間[=<]\s*(\d+(?:\.\d+)?)\s*ms',
                    r'平均\s*=\s*(\d+(?:\.\d+)?)\s*ms'):
            m = re.search(pat, out, re.IGNORECASE)
            if m and p.returncode == 0:
                return float(m.group(1))
        return None
    except Exception:
        return None


class PingWorker(QThread):
    result = pyqtSignal(str, object)   # (host, latency|None)

    def __init__(self, host, interval=1.0, once=False):
        super().__init__()
        self.host = host
        self.interval = interval
        self.once = once
        self._run = True

    def run(self):
        while self._run:
            t0 = time.time()
            lat = ping_once(self.host)
            if self._run:
                self.result.emit(self.host, lat)
            if self.once:          # 一次性: 跑完一輪即結束 (不會搶 _run 時序)
                break
            interruptible_sleep(self.interval - (time.time() - t0),
                                lambda: self._run)

    def stop(self):
        self._run = False


# ════════════════════════════════════════════════════════════════
#  輪詢執行緒
# ════════════════════════════════════════════════════════════════

class RadioWorker(QThread):
    reading = pyqtSignal(str, dict)
    status  = pyqtSignal(str, str)

    def __init__(self, name, ip, user, pwd, scheme, interval, demo=False):
        super().__init__()
        self.name = name
        self.ip = ip
        self.interval = interval
        if demo:
            base = -58.0 if name == SIDES[0] else -88.0
            self.radio = DemoRadio(name, ip, base_rssi=base)
        else:
            self.radio = MicrohardRadio(name, ip, user, pwd, scheme)
        self._run = True

    def run(self):
        self.status.emit(self.name, "登入中 Logging in…")
        try:
            ok = self.radio.login()
        except Exception as e:
            ok, self.radio.last_error = False, str(e)
        if ok:
            tail = (f"  · 端點 {self.radio.data_url}"
                    if getattr(self.radio, "data_url", None) else "")
            self.status.emit(self.name, f"已登入 Connected{tail}")
        else:
            self.status.emit(
                self.name, f"登入失敗 Failed: {getattr(self.radio,'last_error','')}")

        while self._run:
            t0 = time.time()
            try:
                sig = self.radio.read()
            except Exception as e:
                sig = RadioBase.empty_result(str(e))   # 統一 schema (DRY)
            if self._run:
                self.reading.emit(self.name, sig)
            interruptible_sleep(self.interval - (time.time() - t0),
                                lambda: self._run)

    def stop(self):
        self._run = False


# ════════════════════════════════════════════════════════════════
#  側面板 (單邊指標卡)
# ════════════════════════════════════════════════════════════════

class SidePanel(Card):
    def __init__(self, name, ip):
        super().__init__()
        self.name = name
        self.setMinimumHeight(392)
        color = SIDE_COLOR[name]
        lay = self.body()

        # 標頭: 色條 + 雙語名 + 狀態點 + IP
        head = QtWidgets.QHBoxLayout()
        head.setSpacing(SP[2])
        strip = QtWidgets.QFrame()
        strip.setFixedSize(4, 22)
        strip.setStyleSheet(f"background:{color}; border-radius:2px;")
        head.addWidget(strip)
        title = QtWidgets.QLabel(f"{name}")
        title.setStyleSheet(
            f"color:{TOK.text_primary}; font-family:{STACK_TEXT};"
            f"font-size:16px; font-weight:600; background:transparent;")
        head.addWidget(title)
        en = QtWidgets.QLabel(f"({SIDE_EN[name]})" if SIDE_EN.get(name) else "")
        en.setStyleSheet(
            f"color:{color}; font-family:{STACK_EN}; font-size:13px;"
            f"background:transparent;")
        head.addWidget(en)
        self.dot = StatusDot(TOK.text_faint, d=12)
        head.addWidget(self.dot)
        head.addStretch()
        self.lbl_ip = label(ip, TOK.text_muted, 12, mono=True)
        head.addWidget(self.lbl_ip)
        lay.addLayout(head)

        # 大 RSSI 讀數
        self.lbl_rssi = QtWidgets.QLabel("—")
        self.lbl_rssi.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_rssi.setStyleSheet(readout_qss(TOK.text_faint))
        lay.addWidget(self.lbl_rssi)

        cap = QtWidgets.QLabel("dBm · 接收訊號 Rx")
        cap.setAlignment(Qt.AlignmentFlag.AlignCenter)
        cap.setStyleSheet(
            f"color:{TOK.text_muted}; font-family:{STACK_EN};"
            f"font-size:11px; background:transparent; margin-top:-6px;")
        lay.addWidget(cap)

        # 分級徽章
        self.badge = QtWidgets.QLabel("無資料 (N/A)")
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._set_badge(TOK.g_none, "無資料 (N/A)")
        lay.addWidget(self.badge)

        # 品質條
        self.bar = QtWidgets.QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setFormat("品質 Quality %p%")
        self._set_bar(TOK.g_none, 0)
        lay.addWidget(self.bar)

        lay.addSpacing(SP[1])

        # 指標格
        grid = QtWidgets.QGridLayout()
        grid.setHorizontalSpacing(SP[4])
        grid.setVerticalSpacing(SP[2])
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        self.v_snr   = self._stat(grid, 0, 0, "SNR · 訊雜比")
        self.v_noise = self._stat(grid, 0, 2, "Noise · 雜訊底")
        self.v_txpwr = self._stat(grid, 1, 0, "Tx Power · 發射")
        self.v_freq  = self._stat(grid, 1, 2, "Freq · 頻率")
        self.v_bw    = self._stat(grid, 2, 0, "BW · 頻寬")
        self.v_mode  = self._stat(grid, 2, 2, "Mode · 模式")
        self.v_netid = self._stat(grid, 3, 0, "Net ID · 網路")
        self.v_txmod = self._stat(grid, 3, 2, "Tx Mod · 調變")
        self.v_rxmod = self._stat(grid, 4, 0, "Rx Mod · 調變")
        self.v_mac   = self._stat(grid, 4, 2, "MAC")
        # —— 分隔線: 以下為 網路 / 硬體健康 (合併自 advanced) ——
        sep = QtWidgets.QFrame()
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"background:{TOK.border_subtle};")
        grid.addWidget(sep, 5, 0, 1, 4)
        # 網路
        self.v_thrpt = self._stat(grid, 6, 0, "Thrpt · 吞吐")
        self.v_loss  = self._stat(grid, 6, 2, "Loss · 丟包")
        # 硬體健康 (溫度/電壓; 越界 → 紅底警告)
        self.v_temp  = self._stat(grid, 7, 0, "Temp · 溫度")
        self.v_volt  = self._stat(grid, 7, 2, "Volt · 電壓")
        lay.addLayout(grid)
        lay.addStretch()

    def _stat(self, grid, row, col, key):
        k = QtWidgets.QLabel(key)
        k.setStyleSheet(
            f"color:{TOK.text_muted}; font-family:{STACK_EN};"
            f"font-size:11px; background:transparent;")
        v = QtWidgets.QLabel("—")
        v.setStyleSheet(
            f"color:{TOK.text_primary}; font-family:{STACK_MONO};"
            f"font-size:12px; font-weight:600; background:transparent;")
        k.setMinimumHeight(18)
        v.setMinimumHeight(18)
        grid.addWidget(k, row, col, Qt.AlignmentFlag.AlignLeft)
        grid.addWidget(v, row, col + 1, Qt.AlignmentFlag.AlignRight)
        return v

    def _set_badge(self, hexc, text):
        self.badge.setText(text)
        self.badge.setStyleSheet(
            f"background:{hexc}; color:{TOK.accent_ink};"
            f"border-radius:{R_PILL}px; padding:6px 0;"
            f"font-family:{STACK_TEXT}; font-size:14px; font-weight:600;")

    def _set_bar(self, hexc, val):
        self.bar.setValue(int(val))
        self.bar.setStyleSheet(
            f"QProgressBar{{ background:{TOK.bg_sunken};"
            f" border:1px solid {TOK.border_subtle}; border-radius:5px;"
            f" height:16px; text-align:center; color:{TOK.text_secondary};"
            f" font-family:{STACK_MONO}; font-size:11px; }}"
            f"QProgressBar::chunk{{ background:{hexc}; border-radius:4px; }}")

    def _set_health(self, lbl, val, unit, alert):
        """硬體健康欄位: 越界時紅底 + ⚠; 正常綠字; 無值灰 —。"""
        normal = (f"font-family:{STACK_MONO}; font-size:12px; font-weight:600;")
        if val is None or val == "":
            lbl.setText("—")
            lbl.setStyleSheet(f"color:{TOK.text_primary}; {normal}"
                              f"background:transparent;")
            return
        if alert:
            lbl.setText(f"{val}{unit} ⚠")
            lbl.setStyleSheet(f"color:white; background:{TOK.g_terrible};"
                              f"border-radius:4px; padding:0 4px; {normal}")
        else:
            lbl.setText(f"{val}{unit}")
            lbl.setStyleSheet(f"color:{TOK.g_excellent}; {normal}"
                              f"background:transparent;")

    def set_active(self, on):
        self.dot.set_state(on, SIDE_COLOR[self.name] if on else TOK.text_faint)

    def update_signal(self, sig):
        if not sig.get("ok"):
            self.lbl_rssi.setText("—")
            self.lbl_rssi.setStyleSheet(readout_qss(TOK.text_faint))
            self._set_badge(TOK.g_terrible,
                            "✗ " + (sig.get("error") or "無資料 No data"))
            self._set_bar(TOK.g_none, 0)
            for v in (self.v_snr, self.v_noise, self.v_txpwr, self.v_freq,
                      self.v_bw, self.v_mode, self.v_netid, self.v_txmod,
                      self.v_rxmod, self.v_mac, self.v_thrpt, self.v_loss):
                v.setText("—")
            self._set_health(self.v_temp, None, " °C", False)
            self._set_health(self.v_volt, None, " V", False)
            return

        rssi = sig.get("rssi")
        zh, en, hexc = grade_lk(rssi)
        if rssi is not None:
            self.lbl_rssi.setText(f"{rssi:.0f}")
            self.lbl_rssi.setStyleSheet(readout_qss(hexc))
        else:
            self.lbl_rssi.setText("—")
        self._set_badge(hexc, f"{zh} ({en})")
        q = rssi_quality_pct(rssi) or 0        # 品質% 單一來源 (core)
        self._set_bar(hexc, q)

        def s(v, unit=""):
            return f"{v}{unit}" if v is not None and v != "" else "—"
        self.v_snr.setText(s(sig.get("snr"), " dB"))
        self.v_noise.setText(s(sig.get("noise"), " dBm"))
        self.v_txpwr.setText(s(sig.get("tx_power")))
        self.v_freq.setText(s(sig.get("frequency")))
        self.v_bw.setText(s(sig.get("bandwidth")))
        self.v_mode.setText(s(sig.get("op_mode")))
        self.v_netid.setText(s(sig.get("network_id")))
        self.v_txmod.setText(s(sig.get("tx_mod")))
        self.v_rxmod.setText(s(sig.get("rx_mod")))
        self.v_mac.setText(s(sig.get("mac")))
        # 網路 + 硬體健康 (合併自 advanced)
        self.v_thrpt.setText(s(sig.get("throughput_mbps"), " Mbps"))
        self.v_loss.setText(s(sig.get("packet_loss"), " %"))
        temp, volt = sig.get("temperature_c"), sig.get("voltage_v")
        self._set_health(self.v_temp, temp, " °C", temp_alert(temp))
        self._set_health(self.v_volt, volt, " V", volt_alert(volt))


# 執行緒安全退場 retire_thread / join_pending_threads 已移至 microhard_thread (共用)


# ════════════════════════════════════════════════════════════════
#  CSV 紀錄器 (SRP: 把 CSV 開檔/寫列/關檔/匯出 從主視窗抽出)
# ════════════════════════════════════════════════════════════════

class CsvRecorder:
    HEADER = ["iso_time", "elapsed_s", "side", "ip", "rssi_dbm", "snr_db",
              "noise_dbm", "rating", "tx_power", "frequency", "bandwidth",
              "op_mode", "network_id", "tx_mod", "rx_mod", "mac",
              "rx_bytes", "tx_bytes", "throughput_mbps", "packet_loss",
              "temperature_c", "voltage_v", "ok", "error"]

    def __init__(self):
        self.fh = None
        self.writer = None
        self.path = None

    @property
    def active(self):
        return self.writer is not None

    def open(self):
        Path("logs").mkdir(exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.path = Path("logs") / f"linkscope_{stamp}.csv"
        self.fh = open(self.path, "w", newline="", encoding="utf-8-sig")
        self.writer = csv.writer(self.fh)
        self.writer.writerow(self.HEADER)
        self.fh.flush()
        return self.path

    def write(self, name, sig, ip, t):
        if not self.writer:
            return
        try:
            zh = grade_lk(sig.get("rssi"))[0] if sig.get("ok") else ""
            self.writer.writerow([
                datetime.now().isoformat(timespec="seconds"), f"{t:.1f}",
                name, ip, sig.get("rssi", ""), sig.get("snr", ""),
                sig.get("noise", ""), zh, sig.get("tx_power", ""),
                sig.get("frequency", ""), sig.get("bandwidth", ""),
                sig.get("op_mode", ""), sig.get("network_id", ""),
                sig.get("tx_mod", ""), sig.get("rx_mod", ""), sig.get("mac", ""),
                sig.get("rx_bytes", ""), sig.get("tx_bytes", ""),
                sig.get("throughput_mbps", ""), sig.get("packet_loss", ""),
                sig.get("temperature_c", ""), sig.get("voltage_v", ""),
                int(bool(sig.get("ok"))), sig.get("error", "")])
            self.fh.flush()
        except Exception:
            pass

    def close(self):
        if self.fh:
            try:
                self.fh.close()
            except Exception:
                pass
        self.fh = self.writer = None

    def export(self, parent):
        if not self.path or not Path(self.path).exists():
            QtWidgets.QMessageBox.information(
                parent, "無紀錄", "尚無 CSV, 請先開始監測 (勾紀錄 CSV)。")
            return None
        dst, _ = QtWidgets.QFileDialog.getSaveFileName(
            parent, "匯出 CSV", Path(self.path).name, "CSV (*.csv)")
        if not dst:
            return None
        import shutil
        try:
            self.fh and self.fh.flush()
            shutil.copyfile(self.path, dst)
            return dst
        except Exception as e:
            QtWidgets.QMessageBox.critical(parent, "匯出失敗", str(e))
            return None


# ════════════════════════════════════════════════════════════════
#  診斷分頁 (SRP: Traceroute / iPerf / ARP / DHCP / 探索 自成一個元件)
# ════════════════════════════════════════════════════════════════

class DiagnosticsTab(QtWidgets.QWidget):
    """自含的診斷分頁。default_host 用來預填各工具的目標欄位。"""

    def __init__(self, default_host="", parent=None):
        super().__init__(parent)
        self._default_host = default_host or ""
        self.trace_worker = None
        self.iperf_worker = None
        self.arp_worker = None
        self.disco_worker = None
        inner = QtWidgets.QTabWidget()
        inner.addTab(self._trace_page(),     "連線 Traceroute")
        inner.addTab(self._iperf_page(),     "吞吐 iPerf")
        inner.addTab(self._arp_dhcp_page(),  "ARP / DHCP")
        inner.addTab(self._discovery_page(), "探索 Discovery")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(inner)

    def shutdown(self):
        for w in (self.trace_worker, self.iperf_worker,
                  self.arp_worker, self.disco_worker):
            retire_thread(w)
        self.trace_worker = self.iperf_worker = None
        self.arp_worker = self.disco_worker = None

    # --- 共用小工具 ---
    def _table(self, headers):
        t = QtWidgets.QTableWidget(0, len(headers))
        t.setHorizontalHeaderLabels(headers)
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        t.setSelectionBehavior(
            QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        t.horizontalHeader().setStretchLastSection(True)
        t.setStyleSheet(
            f"QTableWidget{{ background:{TOK.bg_sunken}; color:{TOK.text_primary};"
            f" gridline-color:{TOK.border_subtle};"
            f" border:1px solid {TOK.border_subtle}; border-radius:{R_MD}px; }}"
            f"QHeaderView::section{{ background:{TOK.surface_raised};"
            f" color:{TOK.text_secondary}; border:none; padding:5px 8px; }}")
        return t

    @staticmethod
    def _fill_table(table, rows, keys):
        table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, k in enumerate(keys):
                table.setItem(r, c, QtWidgets.QTableWidgetItem(str(row.get(k, ""))))

    # --- Traceroute ---
    def _trace_page(self):
        card = Card()
        card.body().addWidget(label("Traceroute · 逐跳路徑與延遲 (從本機到目標)",
                                    TOK.text_secondary, 12, en=True))
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(SP[2])
        self.ed_trace = QtWidgets.QLineEdit(self._default_host)
        self.ed_trace.setFont(QtGui.QFont(FONT_MONO, 10))
        self.btn_trace = QtWidgets.QPushButton("▶ 開始")
        self.btn_trace.setObjectName("primary")
        self.btn_trace.clicked.connect(self.trace_toggle)
        row.addWidget(label("目標", TOK.text_muted, 11, en=True))
        row.addWidget(self.ed_trace, 1)
        row.addWidget(self.btn_trace)
        card.body().addLayout(row)
        self.trace_out = QtWidgets.QPlainTextEdit()
        self.trace_out.setReadOnly(True)
        card.body().addWidget(self.trace_out, 1)
        return card

    def trace_toggle(self):
        if self.trace_worker:
            retire_thread(self.trace_worker)
            self.trace_worker = None
            self.btn_trace.setText("▶ 開始")
            return
        host = self.ed_trace.text().strip()
        if not host:
            QtWidgets.QMessageBox.warning(self, "無目標", "請輸入 Traceroute 目標。")
            return
        self.trace_out.clear()
        self.trace_out.appendPlainText(
            f"traceroute → {host}\n{'TTL':>3}  主機              延遲")
        self.trace_worker = TracerouteWorker(host)
        self.trace_worker.hop.connect(self.on_trace_hop)
        self.trace_worker.done.connect(self.on_trace_done)
        self.trace_worker.start()
        self.btn_trace.setText("■ 停止")

    def on_trace_hop(self, ttl, host, rtt):
        self.trace_out.appendPlainText(f"{ttl:>3}  {host:<18}{rtt}")

    def on_trace_done(self, ok, msg):
        self.trace_out.appendPlainText(f"— {msg} —")
        retire_thread(self.trace_worker)     # 不可只 =None: 執行緒可能尚未真正結束
        self.trace_worker = None
        self.btn_trace.setText("▶ 開始")

    # --- iPerf ---
    def _iperf_page(self):
        card = Card()
        card.body().addWidget(label("iPerf3 · 真實吞吐量測速 (對端需執行 iperf3 -s)",
                                    TOK.text_secondary, 12, en=True))
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(SP[2])
        self.ed_iperf_host = QtWidgets.QLineEdit(self._default_host)
        self.ed_iperf_host.setFont(QtGui.QFont(FONT_MONO, 10))
        self.sp_iperf_port = QtWidgets.QSpinBox()
        self.sp_iperf_port.setRange(1, 65535)
        self.sp_iperf_port.setValue(5201)
        self.sp_iperf_dur = QtWidgets.QSpinBox()
        self.sp_iperf_dur.setRange(1, 120)
        self.sp_iperf_dur.setValue(10)
        self.sp_iperf_dur.setSuffix(" s")
        self.cb_iperf_rev = QtWidgets.QCheckBox("反向 (下行)")
        self.cb_iperf_udp = QtWidgets.QCheckBox("UDP")
        self.btn_iperf = QtWidgets.QPushButton("▶ 測速")
        self.btn_iperf.setObjectName("primary")
        self.btn_iperf.clicked.connect(self.iperf_run)
        for w, lb in ((self.ed_iperf_host, "目標"), (self.sp_iperf_port, "Port"),
                      (self.sp_iperf_dur, "時間")):
            row.addWidget(label(lb, TOK.text_muted, 11, en=True))
            row.addWidget(w, 1 if w is self.ed_iperf_host else 0)
        row.addWidget(self.cb_iperf_rev)
        row.addWidget(self.cb_iperf_udp)
        row.addWidget(self.btn_iperf)
        card.body().addLayout(row)
        self.lbl_iperf = label("—", TOK.accent, 30, mono=True, weight="bold")
        card.body().addWidget(self.lbl_iperf)
        self.lbl_iperf_detail = label("", TOK.text_muted, 12)
        card.body().addWidget(self.lbl_iperf_detail)
        exe = iperf_binary()
        note = (f"已偵測 iperf3: {exe}" if exe
                else "⚠ 未偵測到 iperf3 — 請安裝後重開 (例: choco install iperf3)")
        card.body().addWidget(label(note, TOK.text_faint, 11))
        card.body().addStretch()
        return card

    def iperf_run(self):
        if self.iperf_worker:
            return
        host = self.ed_iperf_host.text().strip()
        if not host:
            QtWidgets.QMessageBox.warning(self, "無目標", "請輸入 iPerf 目標。")
            return
        self.lbl_iperf.setText("…")
        self.lbl_iperf.setStyleSheet(readout_qss(TOK.accent))
        self.btn_iperf.setEnabled(False)
        self.iperf_worker = IperfWorker(
            host, port=self.sp_iperf_port.value(),
            duration=self.sp_iperf_dur.value(),
            reverse=self.cb_iperf_rev.isChecked(),
            udp=self.cb_iperf_udp.isChecked())
        self.iperf_worker.status.connect(
            lambda m: self.lbl_iperf_detail.setText(m))
        self.iperf_worker.result.connect(self.on_iperf_result)
        self.iperf_worker.start()

    def on_iperf_result(self, d):
        self.btn_iperf.setEnabled(True)
        retire_thread(self.iperf_worker)
        self.iperf_worker = None
        if not d.get("ok"):
            self.lbl_iperf.setText("失敗")
            self.lbl_iperf.setStyleSheet(readout_qss(TOK.g_terrible))
            self.lbl_iperf_detail.setText(str(d.get("error", "")))
            return
        self.lbl_iperf.setText(f"{d['mbps']:.1f}")
        self.lbl_iperf.setStyleSheet(readout_qss(TOK.g_excellent))
        if d.get("proto") == "UDP":
            self.lbl_iperf_detail.setText(
                f"Mbps · UDP · 抖動 {d.get('jitter_ms', '—')} ms · "
                f"丟包 {d.get('loss_pct', '—')} %")
        else:
            self.lbl_iperf_detail.setText(
                f"Mbps · TCP · 重傳 {d.get('retransmits', '—')}")

    # --- ARP / DHCP ---
    def _arp_dhcp_page(self):
        card = Card()
        head = QtWidgets.QHBoxLayout()
        head.addWidget(label("ARP 表 · 本機快取 (同網段有誰)",
                             TOK.text_secondary, 12, en=True))
        head.addStretch()
        btn_arp = QtWidgets.QPushButton("重新整理")
        btn_arp.clicked.connect(self.arp_refresh)
        head.addWidget(btn_arp)
        card.body().addLayout(head)
        self.tbl_arp = self._table(["IP", "MAC", "類型 Type"])
        card.body().addWidget(self.tbl_arp, 1)

        head2 = QtWidgets.QHBoxLayout()
        head2.addWidget(label("DHCP 租約 · 電台端 (★ 真實端點待接, 先示範)",
                              TOK.text_secondary, 12, en=True))
        head2.addStretch()
        btn_dhcp = QtWidgets.QPushButton("顯示示範")
        btn_dhcp.clicked.connect(self.dhcp_demo)
        head2.addWidget(btn_dhcp)
        card.body().addLayout(head2)
        self.tbl_dhcp = self._table(["MAC", "IP", "主機 Host", "到期 Expiry"])
        card.body().addWidget(self.tbl_dhcp, 1)
        return card

    def arp_refresh(self):
        if self.arp_worker:
            return
        self.arp_worker = ArpWorker()
        self.arp_worker.table.connect(self.on_arp)
        self.arp_worker.start()

    def on_arp(self, rows):
        self._fill_table(self.tbl_arp, rows, ["ip", "mac", "type"])
        retire_thread(self.arp_worker)
        self.arp_worker = None

    def dhcp_demo(self):
        self._fill_table(self.tbl_dhcp, demo_dhcp_leases(),
                         ["mac", "ip", "host", "expiry"])

    # --- Discovery ---
    def _discovery_page(self):
        card = Card()
        card.body().addWidget(label("網路探索 · 子網掃描找線上設備 (唯讀, 不改設定)",
                                    TOK.text_secondary, 12, en=True))
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(SP[2])
        self.ed_subnet = QtWidgets.QLineEdit(local_subnet_guess(self._default_host))
        self.ed_subnet.setFont(QtGui.QFont(FONT_MONO, 10))
        self.btn_disco = QtWidgets.QPushButton("▶ 掃描")
        self.btn_disco.setObjectName("primary")
        self.btn_disco.clicked.connect(self.disco_toggle)
        row.addWidget(label("子網 CIDR", TOK.text_muted, 11, en=True))
        row.addWidget(self.ed_subnet, 1)
        row.addWidget(self.btn_disco)
        card.body().addLayout(row)
        self.lbl_disco = label("就緒", TOK.text_muted, 11)
        card.body().addWidget(self.lbl_disco)
        self.tbl_disco = self._table(["IP", "開放埠 Ports", "型號?", "WebUI 標題"])
        card.body().addWidget(self.tbl_disco, 1)
        return card

    def disco_toggle(self):
        if self.disco_worker:
            retire_thread(self.disco_worker)
            self.disco_worker = None
            self.btn_disco.setText("▶ 掃描")
            self.lbl_disco.setText("已停止")
            return
        cidr = self.ed_subnet.text().strip()
        self.tbl_disco.setRowCount(0)
        self.disco_worker = DiscoveryWorker(cidr)
        self.disco_worker.found.connect(self.on_disco_found)
        self.disco_worker.progress.connect(self.on_disco_progress)
        self.disco_worker.done.connect(self.on_disco_done)
        self.disco_worker.start()
        self.btn_disco.setText("■ 停止")
        self.lbl_disco.setText("掃描中…")

    def on_disco_found(self, d):
        r = self.tbl_disco.rowCount()
        self.tbl_disco.insertRow(r)
        for c, k in enumerate(("ip", "ports", "model", "web")):
            self.tbl_disco.setItem(
                r, c, QtWidgets.QTableWidgetItem(str(d.get(k, ""))))

    def on_disco_progress(self, done, total):
        self.lbl_disco.setText(f"掃描中… {done}/{total}")

    def on_disco_done(self, n):
        self.lbl_disco.setText(f"完成 · 找到 {n} 台")
        retire_thread(self.disco_worker)
        self.disco_worker = None
        self.btn_disco.setText("▶ 掃描")


# ════════════════════════════════════════════════════════════════
#  主視窗
# ════════════════════════════════════════════════════════════════

class MainWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("LinkScope · 雙邊鏈路監測台")
        self.resize(1380, 940)
        self.setMinimumSize(1180, 820)

        self.workers = {}
        self.ping_worker = None
        self.ping_sent = self.ping_recv = 0
        self.csv = CsvRecorder()
        self.start_time = None
        self.hist = {s: {"t": deque(maxlen=MAX_POINTS),
                         "rssi": deque(maxlen=MAX_POINTS),
                         "snr": deque(maxlen=MAX_POINTS)} for s in SIDES}

        self._build()

    # ---------- 版面 ----------
    def _build(self):
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(SP[4], SP[3], SP[4], SP[3])
        root.setSpacing(SP[3])

        root.addWidget(self._header())
        root.addWidget(self._settings())

        grid = QtWidgets.QGridLayout()
        grid.setHorizontalSpacing(SP[3])
        grid.setVerticalSpacing(SP[3])
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        grid.setRowStretch(0, 1)

        # 左: 雙邊卡 (放進捲動區, 視窗太矮也不會壓壞)
        cards = QtWidgets.QVBoxLayout()
        cards.setContentsMargins(0, 0, 0, 0)
        cards.setSpacing(SP[3])
        self.panels = {}
        ips = list(DEVICES.values())
        for i, s in enumerate(SIDES):
            p = SidePanel(s, ips[i] if i < len(ips) else "")
            self.panels[s] = p
            cards.addWidget(p)
        cards.addStretch()
        cards_w = QtWidgets.QWidget()
        cards_w.setLayout(cards)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(cards_w)
        scroll.setFixedWidth(494)
        grid.addWidget(scroll, 0, 0)

        grid.addWidget(self._charts(), 0, 1)
        grid.addWidget(self._ping_panel(), 1, 0)
        grid.addWidget(self._log_panel(), 1, 1)

        # 分頁: 監測台 (原儀表) + 網路地圖 (新)
        monitor_page = QtWidgets.QWidget()
        monitor_page.setLayout(grid)
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.addTab(monitor_page, "監測台 · Monitor")
        self._init_map()      # 只建資料+佔位; WebEngine 地圖延後到切過去才建
        self._map_tab_index = self.tabs.addTab(self._map_container, "網路地圖 · Map")
        self.diag_tab = DiagnosticsTab(self.ed_ips[SIDES[0]].text().strip())
        self.tabs.addTab(self.diag_tab, "診斷 · Diagnostics")
        self.spectrum_view = SpectrumWidget()
        self.tabs.addTab(self.spectrum_view, "頻譜 · Spectrum")
        self.tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self.tabs, 1)

        self.setStatusBar(QtWidgets.QStatusBar())
        self.statusBar().showMessage(
            "就緒 Ready · 填入 IP 後按「開始監測」, 或勾 Demo 模式試用")

    def _header(self):
        w = QtWidgets.QWidget()
        h = QtWidgets.QHBoxLayout(w)
        h.setContentsMargins(SP[1], 0, SP[1], 0)
        h.setSpacing(SP[2])

        # 左: Microhard 裝置品牌 logo + 產品名
        h.addWidget(logo_chip("microhard-logo.png", 26))
        h.addWidget(SignalMark())
        t = QtWidgets.QLabel("LinkScope")
        t.setStyleSheet(
            f"color:{TOK.text_primary}; font-family:{STACK_EN};"
            f"font-size:19px; font-weight:600; background:transparent;")
        h.addWidget(t)
        sub = QtWidgets.QLabel("雙邊鏈路監測台 · Dual-Link Monitor")
        sub.setStyleSheet(
            f"color:{TOK.text_muted}; font-family:{STACK_TEXT};"
            f"font-size:13px; background:transparent;")
        h.addWidget(sub)
        h.addStretch()

        # 右: 佈景切換 + 監測狀態 + AESI 實驗室 logo + 署名
        self.theme_btn = QtWidgets.QPushButton(
            "☀ 淺色" if T.mode() == "dark" else "☾ 深色")
        self.theme_btn.setToolTip("切換深色 / 淺色佈景")
        self.theme_btn.clicked.connect(self._toggle_theme)
        h.addWidget(self.theme_btn)
        h.addSpacing(SP[2])
        self.hdr_dot = StatusDot(TOK.text_faint, d=14)
        h.addWidget(self.hdr_dot)
        self.hdr_state = QtWidgets.QLabel("待命 Idle")
        self.hdr_state.setStyleSheet(hdrstate_qss(TOK.text_secondary))
        h.addWidget(self.hdr_state)
        h.addSpacing(SP[3])
        h.addWidget(logo_chip("aesil-logo.png", 30))
        by = QtWidgets.QLabel("AESIL · 曾維士")
        by.setStyleSheet(f"color:{TOK.text_faint}; font-family:{STACK_TEXT};"
                         f"font-size:12px; background:transparent;")
        h.addWidget(by)
        return w

    def _settings(self):
        card = Card()
        card.body().setSpacing(SP[2])
        title = label("連線設定 · Connection", TOK.text_secondary, 12, en=True)
        card.body().addWidget(title)

        row1 = QtWidgets.QHBoxLayout()
        row1.setSpacing(SP[2])
        ips = list(DEVICES.values())
        self.ed_user   = QtWidgets.QLineEdit(USERNAME)
        self.ed_pwd    = QtWidgets.QLineEdit(PASSWORD)
        self.ed_pwd.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)

        def grp(lbl, widget, w=150):
            box = QtWidgets.QVBoxLayout()
            box.setSpacing(2)
            box.addWidget(label(lbl, TOK.text_muted, 11, en=True))
            widget.setFixedWidth(w)
            box.addWidget(widget)
            return box
        # 每台裝置一個 IP 欄位 (依 config 的 devices 順序, 支援 N 台)
        self.ed_ips = {}
        for i, name in enumerate(SIDES):
            ed = QtWidgets.QLineEdit(ips[i] if i < len(ips) else "")
            ed.setFont(QtGui.QFont(FONT_MONO, 10))
            self.ed_ips[name] = ed
            en = SIDE_EN.get(name, "")
            row1.addLayout(grp(f"{name} IP" + (f" · {en}" if en else ""), ed, 140))
        row1.addLayout(grp("帳號 · User", self.ed_user, 110))
        row1.addLayout(grp("密碼 · Pass", self.ed_pwd, 120))
        self.cb_scheme = QtWidgets.QComboBox()
        self.cb_scheme.addItems(["https", "http"])
        self.cb_scheme.setCurrentText(SCHEME)
        row1.addLayout(grp("協定 · Proto", self.cb_scheme, 80))
        self.sp_poll = QtWidgets.QDoubleSpinBox()
        self.sp_poll.setRange(0.5, 10.0)
        self.sp_poll.setSingleStep(0.5)
        self.sp_poll.setValue(POLL_INTERVAL)
        self.sp_poll.setSuffix(" s")
        row1.addLayout(grp("輪詢 · Poll", self.sp_poll, 80))
        row1.addStretch()
        card.body().addLayout(row1)

        row2 = QtWidgets.QHBoxLayout()
        row2.setSpacing(SP[2])
        self.btn_start = QtWidgets.QPushButton("▶  開始監測 Start")
        self.btn_start.setObjectName("primary")
        self.btn_start.clicked.connect(self.start_monitor)
        self.btn_stop = QtWidgets.QPushButton("■  停止 Stop")
        self.btn_stop.setObjectName("danger")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop_monitor)
        self.btn_clear = QtWidgets.QPushButton("清空圖表 Clear")
        self.btn_clear.clicked.connect(self.clear_charts)
        self.btn_csv = QtWidgets.QPushButton("匯出 CSV…")
        self.btn_csv.clicked.connect(self.export_csv)
        row2.addWidget(self.btn_start)
        row2.addWidget(self.btn_stop)
        row2.addWidget(self.btn_clear)
        row2.addWidget(self.btn_csv)
        row2.addSpacing(SP[4])
        self.cb_demo = QtWidgets.QCheckBox("Demo 模式 (本地模擬)")
        self.cb_log_csv = QtWidgets.QCheckBox("紀錄 CSV")
        self.cb_log_csv.setChecked(True)
        row2.addWidget(self.cb_demo)
        row2.addWidget(self.cb_log_csv)
        row2.addStretch()
        card.body().addLayout(row2)
        return card

    def _charts(self):
        card = Card()
        card.body().setContentsMargins(SP[2], SP[2], SP[2], SP[2])
        card.body().addWidget(label("即時圖表 · Live Charts",
                                    TOK.text_secondary, 12, en=True))

        self.plot_rssi = pg.PlotWidget()
        self._style_plot(self.plot_rssi, "RSSI (dBm)")
        self.plot_rssi.setYRange(-110, 0)     # 上限留到 0: 近距離強訊號(如 -10)也畫得出來
        for pos, col, txt in ((-78, TOK.th_sens, "靈敏度 Sensitivity −78"),
                              (-90, TOK.th_loss, "鏈路丟失 Link Loss −90")):
            ln = pg.InfiniteLine(
                pos=pos, angle=0,
                pen=pg.mkPen(col, width=1, style=Qt.PenStyle.DashLine),
                label=txt, labelOpts={"color": col, "position": 0.88,
                                      "fill": _rgba(TOK.bg_sunken, 220)})
            self.plot_rssi.addItem(ln)
        self.curve_rssi = {
            s: self.plot_rssi.plot([], [], name=f"{s} {SIDE_EN[s]}".strip(),
                                   pen=pg.mkPen(SIDE_COLOR[s], width=2))
            for s in SIDES}
        card.body().addWidget(self.plot_rssi, 2)

        self.plot_snr = pg.PlotWidget()
        self._style_plot(self.plot_snr, "SNR (dB)")
        self.curve_snr = {
            s: self.plot_snr.plot([], [], name=f"{s} {SIDE_EN[s]}".strip(),
                                  pen=pg.mkPen(SIDE_COLOR[s], width=2))
            for s in SIDES}
        card.body().addWidget(self.plot_snr, 1)
        return card

    def _style_plot(self, plot, ylabel):
        plot.setBackground(TOK.bg_sunken)
        plot.showGrid(x=True, y=True, alpha=0.15)
        # 即時監測台: 關閉滑鼠縮放/平移 (避免誤觸把圖縮到空白區), 並隱藏選單/按鈕
        plot.setMouseEnabled(x=False, y=False)
        plot.setMenuEnabled(False)
        plot.hideButtons()
        plot.setLabel("left", ylabel, color=TOK.text_muted)
        plot.setLabel("bottom", "經過時間 Elapsed (s)", color=TOK.text_muted)
        plot.addLegend(offset=(10, 8), labelTextColor=TOK.text_secondary,
                       brush=pg.mkBrush(*_rgba(TOK.surface_raised, 210)),
                       pen=pg.mkPen(TOK.border_subtle))
        for ax in ("left", "bottom"):
            a = plot.getAxis(ax)
            a.setPen(pg.mkPen(TOK.border_default))
            a.setTextPen(pg.mkPen(TOK.text_muted))

    def _ping_panel(self):
        card = Card()
        card.setFixedWidth(494)
        card.body().addWidget(label("Ping 工具 · Connectivity",
                                    TOK.text_secondary, 12, en=True))
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(SP[2])
        self.cb_ping_target = QtWidgets.QComboBox()
        self.cb_ping_target.addItems(
            [f"{n} {SIDE_EN.get(n, '')}".strip() for n in SIDES] + ["自訂 Custom"])
        self.cb_ping_target.setFixedWidth(130)
        self.ed_ping_custom = QtWidgets.QLineEdit()
        self.ed_ping_custom.setPlaceholderText("自訂 IP / 主機")
        self.ed_ping_custom.setFont(QtGui.QFont(FONT_MONO, 10))
        row.addWidget(self.cb_ping_target)
        row.addWidget(self.ed_ping_custom, 1)
        card.body().addLayout(row)

        row2 = QtWidgets.QHBoxLayout()
        row2.setSpacing(SP[2])
        self.btn_ping1 = QtWidgets.QPushButton("▶ 單次 Ping")
        self.btn_ping1.clicked.connect(self.ping_once_click)
        self.btn_pingc = QtWidgets.QPushButton("▶ 連續 Ping")
        self.btn_pingc.clicked.connect(self.ping_toggle)
        self.btn_pingr = QtWidgets.QPushButton("重置")
        self.btn_pingr.clicked.connect(self.ping_reset)
        row2.addWidget(self.btn_ping1)
        row2.addWidget(self.btn_pingc)
        row2.addWidget(self.btn_pingr)
        card.body().addLayout(row2)

        stat = QtWidgets.QHBoxLayout()
        self.lbl_ping_lat = label("—", TOK.accent, 22, mono=True, weight="bold")
        col1 = QtWidgets.QVBoxLayout()
        col1.addWidget(label("最新延遲 · Latency", TOK.text_muted, 11, en=True))
        col1.addWidget(self.lbl_ping_lat)
        self.lbl_ping_loss = label("0 / 0", TOK.text_primary, 16, mono=True,
                                   weight="bold")
        col2 = QtWidgets.QVBoxLayout()
        col2.addWidget(label("收/發 · Recv/Sent · Loss", TOK.text_muted, 11,
                             en=True))
        col2.addWidget(self.lbl_ping_loss)
        stat.addLayout(col1)
        stat.addSpacing(SP[6])
        stat.addLayout(col2)
        stat.addStretch()
        card.body().addLayout(stat)
        card.body().addStretch()
        return card

    def _log_panel(self):
        card = Card()
        card.body().addWidget(label("Log 主控台 · Console",
                                    TOK.text_secondary, 12, en=True))
        self.log = QtWidgets.QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(150)
        card.body().addWidget(self.log)
        return card

    # ---------- 監測控制 ----------
    def start_monitor(self):
        if self.workers:
            return
        demo = self.cb_demo.isChecked()
        user, pwd = self.ed_user.text().strip(), self.ed_pwd.text()
        scheme = self.cb_scheme.currentText()
        interval = self.sp_poll.value()
        targets = {n: self.ed_ips[n].text().strip() for n in SIDES}
        targets = {k: v for k, v in targets.items() if v}
        if not targets and not demo:
            QtWidgets.QMessageBox.warning(self, "缺少 IP", "請至少輸入一個 IP。")
            return
        if demo and not targets:
            dips = list(DEVICES.values())
            targets = {n: (dips[i] if i < len(dips) else f"10.0.0.{i+1}")
                       for i, n in enumerate(SIDES)}

        self.start_time = time.time()
        self.clear_charts()
        if self.cb_log_csv.isChecked():
            self._log(f"CSV 紀錄 → {self.csv.open()}")

        for name, ip in targets.items():
            w = RadioWorker(name, ip, user, pwd, scheme, interval, demo=demo)
            w.reading.connect(self.on_reading)
            w.status.connect(self.on_status)
            w.start()
            self.workers[name] = w
            if name in self.panels:
                self.panels[name].set_active(True)

        self._start_gps(demo)

        self.hdr_dot.set_state(True, TOK.g_excellent)
        self.hdr_state.setText("監測中 Monitoring")
        self.hdr_state.setStyleSheet(hdrstate_qss(TOK.g_excellent))
        self._log(f"開始監測 Start: {', '.join(targets)} "
                  f"({'Demo' if demo else scheme})")
        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self._inputs(False)
        self.statusBar().showMessage("監測中 Monitoring…")

    def stop_monitor(self):
        for w in self.workers.values():     # 先全部請求停止 (並行), 再逐一收尾
            try:
                w.stop()
            except Exception:
                pass
        for w in self.workers.values():
            retire_thread(w)
        self.workers.clear()
        self._stop_gps()
        self.csv.close()
        for p in self.panels.values():
            p.set_active(False)
        self.hdr_dot.set_state(False)
        self.hdr_state.setText("待命 Idle")
        self.hdr_state.setStyleSheet(hdrstate_qss(TOK.text_secondary))
        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self._inputs(True)
        self._log("已停止監測 Stopped")
        self.statusBar().showMessage("已停止 Stopped")

    def _inputs(self, en):
        for w in (*self.ed_ips.values(), self.ed_user, self.ed_pwd,
                  self.cb_scheme, self.sp_poll, self.cb_demo, self.cb_log_csv):
            w.setEnabled(en)

    def on_reading(self, name, sig):
        if name in self.panels:
            self.panels[name].update_signal(sig)
        # 同步到網路地圖: 更新彈出框 (RSSI/SNR/分級) 與鏈路顏色 (地圖建好才推)
        self.node_sig[name] = sig
        if self.map_view and name in self.node_meta:
            self.map_view.update_node(name, popup=self._node_popup(name))
            self._refresh_map_link()
        t = time.time() - (self.start_time or time.time())
        h = self.hist[name]
        if sig.get("ok"):
            h["t"].append(t)
            h["rssi"].append(sig.get("rssi"))
            h["snr"].append(sig.get("snr"))
            self._redraw(name)
        if self.csv.active:
            ip = self.workers[name].ip if name in self.workers else ""
            self.csv.write(name, sig, ip, t)

    def on_status(self, name, msg):
        self._log(f"[{name}] {msg}")

    def _redraw(self, name):
        h = self.hist[name]
        ts = list(h["t"])
        rssi_xy = [(x, y) for x, y in zip(ts, h["rssi"]) if y is not None]
        snr_xy = [(x, y) for x, y in zip(ts, h["snr"]) if y is not None]
        if rssi_xy:
            xs, ys = zip(*rssi_xy)
            self.curve_rssi[name].setData(xs, ys)
        if snr_xy:
            xs, ys = zip(*snr_xy)
            self.curve_snr[name].setData(xs, ys)
        if ts:
            x0 = max(0, ts[-1] - CHART_WINDOW_SEC)
            self.plot_rssi.setXRange(x0, ts[-1] + 1, padding=0)
            self.plot_snr.setXRange(x0, ts[-1] + 1, padding=0)
            # 每刻重新固定 RSSI Y 範圍 → 即使被任何因素改動也會自動歸位
            self.plot_rssi.setYRange(-110, 0, padding=0)

    def clear_charts(self):
        for s in SIDES:
            for k in ("t", "rssi", "snr"):
                self.hist[s][k].clear()
            self.curve_rssi[s].setData([], [])
            self.curve_snr[s].setData([], [])

    # ---------- 網路地圖 ----------
    def _init_map(self):
        """建立節點資料 + 「網路地圖」分頁的佔位容器。

        真正的 WebEngine 地圖延後到使用者切到該分頁才建立 (_ensure_map) —
        避免 WebEngine 初始化 (GPU/驅動/防毒問題) 拖累甚至卡住整支程式啟動。
        """
        nodes_cfg = MAP_CONFIG.get("nodes", {})
        self.map_view = None     # 延後建立; on_reading/on_gps 會先檢查是否存在
        self.node_meta = {}      # name -> {role, letter, range_km, color, gps}
        self.node_pos = {}       # name -> (lat, lon)
        self.node_sig = {}       # name -> 最近一筆 read() 結果
        self.gps_workers = {}
        self._map_fitted = False
        role_letter = {"master": "M", "repeater": "R", "remote": "S", "slave": "S"}
        for i, name in enumerate(SIDES):
            nc = nodes_cfg.get(name, {})
            role = (nc.get("role") or ("master" if i == 0 else "remote")).lower()
            letter = role_letter.get(role, "·")
            color = SIDE_COLOR.get(name, TOK.accent)
            range_km = nc.get("range_km", 3.0)
            lat, lon = nc.get("lat"), nc.get("lon")
            if lat is None or lon is None:      # 必須兩者皆有才算有座標
                lat = lon = None
            self.node_meta[name] = {"role": role, "letter": letter,
                                    "range_km": range_km, "color": color,
                                    "gps": nc.get("gps")}
            if lat is not None and lon is not None:
                self.node_pos[name] = (lat, lon)
        # 分頁佔位 (切過去才換成真正地圖)
        self._map_container = QtWidgets.QWidget()
        cl = QtWidgets.QVBoxLayout(self._map_container)
        cl.setContentsMargins(0, 0, 0, 0)
        self._map_placeholder = QtWidgets.QLabel("切到此分頁時載入地圖…")
        self._map_placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._map_placeholder.setStyleSheet(
            f"color:{TOK.text_muted}; font-size:14px;")
        cl.addWidget(self._map_placeholder)

    def _ensure_map(self):
        """首次切到地圖分頁時才建立 WebEngine 地圖; 失敗不影響其他分頁。"""
        if self.map_view is not None:
            return
        try:
            self.map_view = MapView(MAP_CONFIG)
        except Exception as e:
            self._map_placeholder.setText(f"地圖載入失敗 (WebEngine):\n{e}")
            return
        for name, meta in self.node_meta.items():
            pos = self.node_pos.get(name)
            lat, lon = pos if pos else (None, None)
            self.map_view.add_node(name, meta["role"], meta["color"],
                                   meta["letter"], lat, lon, meta["range_km"])
            if pos or name in self.node_sig:
                self.map_view.update_node(name, popup=self._node_popup(name))
        self._refresh_map_link()
        self.map_view.fit_all()
        self._map_placeholder.hide()
        self._map_container.layout().addWidget(self.map_view)

    def _on_tab_changed(self, idx):
        if idx == getattr(self, "_map_tab_index", -1) and self.map_view is None:
            self._ensure_map()

    def _node_popup(self, name):
        pos = self.node_pos.get(name)
        sig = self.node_sig.get(name, {})
        meta = self.node_meta.get(name, {})
        lines = [f"[{name} {SIDE_EN.get(name, '')}] {meta.get('role', '')}".strip()]
        if pos:
            lines.append(f"{pos[0]:.5f}°, {pos[1]:.5f}°")
        rssi = sig.get("rssi")
        if rssi is not None:
            zh, _en, _hx = grade_lk(rssi)
            s = f"RSSI {rssi:.0f} dBm · {zh}"
            if sig.get("snr") is not None:
                s += f" · SNR {sig['snr']:.0f} dB"
            lines.append(s)
        master = SIDES[0]          # 第一台為中心; 其餘節點顯示到中心的距離
        if name != master:
            d = haversine_km(pos, self.node_pos.get(master))
            if d is not None:
                lines.append(f"距 {master} {d:.2f} km")
        return "<br>".join(lines)

    def _refresh_map_link(self):
        # 星狀拓樸: 中心(第一台) ↔ 其餘每一台各畫一條鏈路, 顏色隨該段 RSSI 分級
        if not self.map_view:
            return
        master = SIDES[0]
        if master not in self.node_pos:
            return
        for i, name in enumerate(SIDES[1:], start=1):
            if name not in self.node_pos:
                continue
            rssis = [self.node_sig.get(n, {}).get("rssi") for n in (master, name)]
            rssis = [r for r in rssis if r is not None]
            worst = min(rssis) if rssis else None
            _zh, _en, hexc = grade_lk(worst)
            dist = haversine_km(self.node_pos[master], self.node_pos[name])
            lbl = f"{dist:.2f} km" if dist is not None else ""
            if worst is not None:
                lbl = f"{lbl} · {worst:.0f} dBm" if lbl else f"{worst:.0f} dBm"
            self.map_view.set_link(f"link{i}", master, name, hexc, lbl)

    def _start_gps(self, demo):
        center = self.node_pos.get(SIDES[0]) or MAP_CONFIG.get(
            "default_center", [23.70583, 120.43012])
        for name, meta in self.node_meta.items():
            if name in self.gps_workers:
                continue
            gps_cfg = meta.get("gps")
            # Demo 模式下, 沒設定 GPS 的非地面節點 → 自動繞圈, 方便看效果
            if demo and not gps_cfg and name != SIDES[0]:
                gps_cfg = {"type": "demo", "radius_km": 1.5, "period_s": 90}
            w = make_position_worker(name, gps_cfg, center=center)
            if not w:
                continue
            w.position.connect(self.on_gps)
            w.status.connect(self.on_status)
            w.start()
            self.gps_workers[name] = w

    def _stop_gps(self):
        for w in self.gps_workers.values():
            try:
                w.stop()
            except Exception:
                pass
        for w in self.gps_workers.values():
            retire_thread(w)
        self.gps_workers.clear()

    def on_gps(self, name, lat, lon):
        self.node_pos[name] = (lat, lon)     # 座標一律記錄; 地圖建好後才推給它
        if not self.map_view:
            return
        self.map_view.update_node(name, lat=lat, lon=lon,
                                  popup=self._node_popup(name))
        # 距離變了 → 一併刷新其他節點的彈出框
        for other in SIDES:
            if other != name and other in self.node_pos:
                self.map_view.update_node(other, popup=self._node_popup(other))
        self._refresh_map_link()
        if not self._map_fitted:
            self.map_view.fit_all()
            self._map_fitted = True

    # ---------- Ping ----------
    def _ping_target(self):
        c = self.cb_ping_target.currentIndex()
        if 0 <= c < len(SIDES):                       # 各台裝置
            return self.ed_ips[SIDES[c]].text().strip()
        return self.ed_ping_custom.text().strip()     # 最後一項 = 自訂

    def ping_once_click(self):
        host = self._ping_target()
        if not host:
            QtWidgets.QMessageBox.warning(self, "無目標", "請選擇或輸入 Ping 目標。")
            return
        w = PingWorker(host, once=True)
        w.result.connect(self.on_ping)
        self._ping_oneshots = getattr(self, "_ping_oneshots", [])
        self._ping_oneshots.append(w)
        # 完成後自清理, 避免清單只增不減
        w.finished.connect(
            lambda: w in self._ping_oneshots and self._ping_oneshots.remove(w))
        w.start()

    def ping_toggle(self):
        if self.ping_worker:
            retire_thread(self.ping_worker)
            self.ping_worker = None
            self.btn_pingc.setText("▶ 連續 Ping")
            self._log("停止連續 Ping")
            return
        host = self._ping_target()
        if not host:
            QtWidgets.QMessageBox.warning(self, "無目標", "請選擇或輸入 Ping 目標。")
            return
        self.ping_worker = PingWorker(host, interval=1.0)
        self.ping_worker.result.connect(self.on_ping)
        self.ping_worker.start()
        self.btn_pingc.setText("■ 停止 Ping")
        self._log(f"開始連續 Ping → {host}")

    def on_ping(self, host, lat):
        self.ping_sent += 1
        if lat is not None:
            self.ping_recv += 1
            self.lbl_ping_lat.setText(f"{lat:.1f} ms")
            self.lbl_ping_lat.setStyleSheet(pinglat_qss(TOK.accent))
        else:
            self.lbl_ping_lat.setText("逾時")
            self.lbl_ping_lat.setStyleSheet(pinglat_qss(TOK.g_terrible))
        loss = (1 - self.ping_recv / self.ping_sent) * 100 if self.ping_sent else 0
        self.lbl_ping_loss.setText(
            f"{self.ping_recv}/{self.ping_sent} · {loss:.0f}%")

    def ping_reset(self):
        self.ping_sent = self.ping_recv = 0
        self.lbl_ping_lat.setText("—")
        self.lbl_ping_loss.setText("0 / 0")
        self._log("Ping 統計已重置")

    def export_csv(self):
        dst = self.csv.export(self)
        if dst:
            self._log(f"已匯出 Exported → {dst}")

    # ---------- 其他 ----------
    def _log(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        self.log.appendPlainText(f"[{ts}] {msg}")

    # ---------- 佈景切換 (深色/淺色, 即時) ----------
    def _toggle_theme(self):
        self.apply_theme("light" if T.mode() == "dark" else "dark")

    def apply_theme(self, mode):
        if mode == T.mode():
            return
        # 1) 保存使用者輸入與狀態 (重建中央畫面會清掉這些)
        was_monitoring = bool(self.workers)
        demo_v = self.cb_demo.isChecked()
        log_csv_v = self.cb_log_csv.isChecked()
        ip_vals = {n: self.ed_ips[n].text() for n in SIDES if n in self.ed_ips}
        user_v, pwd_v = self.ed_user.text(), self.ed_pwd.text()
        scheme_v, poll_v = self.cb_scheme.currentText(), self.sp_poll.value()
        cur_tab = self.tabs.currentIndex()
        self._shutdown_all_workers()      # 停掉所有分頁執行緒 (含 ping/診斷/頻譜)
        # 2) 換色: qt + spectrum + map 三方都重設, 再套全域樣式表
        T.set_mode(mode)
        _apply_palette()
        microhard_spectrum.apply_palette()
        microhard_map.apply_palette()
        app = QtWidgets.QApplication.instance()
        if app:
            app.setStyleSheet(build_qss())
        # 3) 重建整個中央畫面 → 每個元件都用新佈景重新建立 (不漏網)
        self._build()
        # 4) 還原使用者輸入與分頁
        for n, v in ip_vals.items():
            if n in self.ed_ips:
                self.ed_ips[n].setText(v)
        self.ed_user.setText(user_v)
        self.ed_pwd.setText(pwd_v)
        self.cb_scheme.setCurrentText(scheme_v)
        self.sp_poll.setValue(poll_v)
        self.cb_demo.setChecked(demo_v)
        self.cb_log_csv.setChecked(log_csv_v)
        if 0 <= cur_tab < self.tabs.count():
            self.tabs.setCurrentIndex(cur_tab)
        self._save_theme(mode)
        self._log(f"佈景 → {'淺色 Light' if mode == 'light' else '深色 Dark'}")
        # 5) 還原監測 (重建後 worker 已停 → 自動續跑)
        if was_monitoring:
            self.start_monitor()

    def _save_theme(self, mode):
        import json
        p = Path(__file__).parent / "config.json"
        try:
            cfg = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
            cfg["theme"] = mode
            p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                         encoding="utf-8")
        except Exception:
            pass

    def _shutdown_all_workers(self):
        """停掉所有分頁的執行緒 (關閉 / 切換佈景重建前共用)。"""
        retire_thread(self.ping_worker)
        self.ping_worker = None
        for w in list(getattr(self, "_ping_oneshots", [])):
            retire_thread(w)
        self._ping_oneshots = []
        if getattr(self, "diag_tab", None):
            self.diag_tab.shutdown()
        if getattr(self, "spectrum_view", None):
            retire_thread(getattr(self.spectrum_view, "worker", None))
            self.spectrum_view.worker = None
        self.stop_monitor()

    def closeEvent(self, e):
        self._shutdown_all_workers()
        super().closeEvent(e)


# ════════════════════════════════════════════════════════════════
#  字體與進入點
# ════════════════════════════════════════════════════════════════

def _load_fonts():
    global FONT_MONO, FONT_TEXT, FONT_EN, STACK_MONO, STACK_EN, STACK_TEXT
    d = Path(__file__).parent / "assets" / "fonts"
    if d.exists():
        for ttf in sorted(d.glob("*.ttf")):
            QtGui.QFontDatabase.addApplicationFont(str(ttf))
    fams = set(QtGui.QFontDatabase.families())

    def pick(cands, fallback):
        for c in cands:
            if c in fams:
                return c
        return fallback
    FONT_MONO = pick(["IBM Plex Mono", "JetBrains Mono", "Cascadia Mono",
                      "Consolas"], "Consolas")
    # 中文字體: 優先設計系統指定的 IBM Plex Sans TC, 否則 Noto Sans TC(已內附),
    # 最後退回系統微軟正黑體
    FONT_TEXT = pick(["IBM Plex Sans TC", "Noto Sans TC",
                      "Microsoft JhengHei UI", "Microsoft JhengHei"],
                     "Microsoft JhengHei")
    FONT_EN = pick(["IBM Plex Sans", "Segoe UI", "Microsoft JhengHei"],
                   "Segoe UI")
    # 後備鏈: 拉丁字優先用 Plex, 缺字(中文)自動退回 CJK 字體
    STACK_MONO = f"'{FONT_MONO}','{FONT_TEXT}'"
    STACK_EN   = f"'{FONT_EN}','{FONT_TEXT}'"
    STACK_TEXT = f"'{FONT_TEXT}'"


def main():
    # WebEngine (網路地圖) 需在 QApplication 建立前共享 OpenGL context
    QtWidgets.QApplication.setAttribute(
        Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    # 必須傳 sys.argv: QtWebEngine 的 Chromium 要靠它初始化 CommandLine,
    # 否則一開地圖分頁就閃退 (Argument list is empty ...)。
    app = QtWidgets.QApplication(sys.argv)
    # 套用 config 記住的佈景 (深/淺) — 在建立任何元件前先換色
    if THEME != T.mode():
        T.set_mode(THEME)
        _apply_palette()
        microhard_spectrum.apply_palette()
        microhard_map.apply_palette()
    _load_fonts()
    app.setFont(QtGui.QFont(FONT_TEXT, 10))
    app.setStyleSheet(build_qss())
    win = MainWindow()
    win.show()
    app.exec()
    join_pending_threads()      # 收尾: 等仍在阻塞的執行緒結束, 避免關閉崩潰


if __name__ == "__main__":
    main()
