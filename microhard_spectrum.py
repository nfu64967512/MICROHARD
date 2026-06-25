#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
microhard_spectrum — 嵌入式頻譜分析儀前端 (LinkScope「頻譜」分頁)
================================================================
仿原廠起飛前的 S 頻段掃描: 頻率-功率圖 + 峰值保持 + 雜訊底 + 乾淨頻點建議,
幫你在起飛前避開被佔用的強干擾頻點。

資料源 (★ 裝置端 — 與 SNMP OID 同樣的 TODO 策略):
  - DemoSpectrum : 合成逼真的 S 頻段頻譜 (2300–2400 MHz) 含數個干擾源, 開箱即跑
  - WebUiSpectrum: 真實端點掛鉤 — pMDDL2350 的頻譜掃描資料須由電台 WebUI 取得,
                   端點未公開。在實機探索後填入 endpoint 與解析法即可 (見類別內 ★)。

本模組自含 (不依賴 qt 的 TOK/Card, 避免循環匯入); 顏色採與 LinkScope 一致的深色。
相依: pyqtgraph (專案已用)。
"""

import abc
import math
import random
import time

from PyQt6 import QtWidgets, QtGui
from PyQt6.QtCore import Qt, QThread, pyqtSignal
import pyqtgraph as pg

import microhard_theme as T
from microhard_thread import retire_thread

# 配色 (取自共用調色盤; apply_palette() 於深色/淺色切換時重設 — 單一來源)
C_BG = C_SURF = C_TEXT = C_MUTED = C_BORDER = C_LIVE = C_PEAK = C_NOISE = \
    C_CLEAR = C_OCC = ""


def apply_palette():
    """依當前 theme 模式重設本模組色票。新建的 SpectrumWidget 會讀到當前值。"""
    global C_BG, C_SURF, C_TEXT, C_MUTED, C_BORDER, C_LIVE, C_PEAK, C_NOISE
    global C_CLEAR, C_OCC
    p = T.palette()
    C_BG     = p["BG_SUNKEN"]      # 圖底
    C_SURF   = p["SURFACE_RAISED"] # 圖例底
    C_TEXT   = p["TEXT_SECONDARY"]
    C_MUTED  = p["TEXT_MUTED"]
    C_BORDER = p["BORDER_DEFAULT"]
    C_LIVE   = p["ACCENT"]         # 即時掃描
    C_PEAK   = p["G_FAIR"]         # 峰值保持
    C_NOISE  = p["TEXT_FAINT"]     # 雜訊底參考線
    C_CLEAR  = p["G_EXCELLENT"]    # 建議(最乾淨)頻點
    C_OCC    = p["G_TERRIBLE"]     # 佔用門檻線


def _rgba(hexc, a=210):
    """hex → (r,g,b,a); 給 pyqtgraph 圖例/標籤底色用, 隨佈景深淺變。"""
    c = QtGui.QColor(hexc)
    return (c.red(), c.green(), c.blue(), a)


apply_palette()


# ════════════════════════════════════════════════════════════════
#  頻譜資料源 (抽象 + 兩實作) — sweep() 回 (freqs_mhz, powers_dbm)
# ════════════════════════════════════════════════════════════════

class SpectrumSource(abc.ABC):
    name = "base"

    @abc.abstractmethod
    def sweep(self):
        """回 (freqs[MHz], powers[dBm]) 等長串列; 無資料回 None。"""


class DemoSpectrum(SpectrumSource):
    """合成 S 頻段頻譜: 雜訊底 + 數個高斯形干擾源 (會緩慢起伏)。免實機。"""
    name = "demo"

    def __init__(self, f0=2300.0, f1=2400.0, step=0.5):
        n = int(round((f1 - f0) / step)) + 1
        self.freqs = [round(f0 + i * step, 1) for i in range(n)]
        # (中心 MHz, 寬度 MHz, 強度 dB)
        self._interferers = [(2312.0, 1.8, 34.0),
                             (2345.0, 2.6, 52.0),
                             (2378.0, 1.2, 26.0)]
        self._t = 0

    def sweep(self):
        self._t += 1
        out = []
        for fr in self.freqs:
            p = -101.0 + random.uniform(-2.0, 2.0)        # 雜訊底
            for c, w, amp in self._interferers:
                a = amp * (0.7 + 0.3 * math.sin(self._t / 15.0 + c))
                p += a * math.exp(-((fr - c) ** 2) / (2 * w * w))
            out.append(round(p, 1))
        return self.freqs, out


class WebUiSpectrum(SpectrumSource):
    """真實頻譜掛鉤。pMDDL2350 頻譜掃描端點未公開 → 探索後填入。

    ★ 探索方式: 電台 WebUI 通常有 Spectrum/Tools 頁; 用瀏覽器 DevTools 看它
       觸發掃描後打哪個 .sh/.cgi, 把該端點與回應格式填到下方 sweep()。
    """
    name = "webui"

    def __init__(self, radio=None, endpoint=None, f0=2300.0, f1=2400.0):
        self.radio = radio
        self.endpoint = endpoint
        self.f0, self.f1 = f0, f1

    def sweep(self):
        if not self.radio or not self.endpoint:
            return None
        text = self.radio.fetch(self.endpoint)   # 依 RadioBase 抽象取值, 不碰私有
        if not text:
            return None
        # TODO(實機): 把 text 解析成 (freqs, powers) 回傳。
        return None


# ════════════════════════════════════════════════════════════════
#  輪詢執行緒
# ════════════════════════════════════════════════════════════════

class SpectrumWorker(QThread):
    sweep_ready = pyqtSignal(list, list)     # freqs, powers

    def __init__(self, source, interval=0.8):
        super().__init__()
        self.source = source
        self.interval = interval
        self._run = True

    def run(self):
        while self._run:
            t0 = time.time()
            try:
                res = self.source.sweep()
            except Exception:
                res = None
            if res and self._run:
                self.sweep_ready.emit(list(res[0]), list(res[1]))
            # 固定間隔扣掉本次耗時 (target 在迴圈前算好, 不隨 slept 漂移)
            target = max(0.05, self.interval - (time.time() - t0))
            slept = 0.0
            while self._run and slept < target:
                time.sleep(0.05)
                slept += 0.05

    def stop(self):
        self._run = False


# ════════════════════════════════════════════════════════════════
#  頻譜分析儀元件 (自含; 加為一個分頁)
# ════════════════════════════════════════════════════════════════

class SpectrumWidget(QtWidgets.QWidget):
    def __init__(self, source=None, parent=None):
        super().__init__(parent)
        self.source = source or DemoSpectrum()
        self.worker = None
        self._peak = None
        self._freqs = None

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 12)
        root.setSpacing(8)

        # 控制列
        ctrl = QtWidgets.QHBoxLayout()
        ctrl.setSpacing(8)
        self.btn_start = QtWidgets.QPushButton("▶ 開始掃描")
        self.btn_start.setObjectName("primary")
        self.btn_start.clicked.connect(self.toggle)
        self.btn_peak = QtWidgets.QPushButton("重置峰值")
        self.btn_peak.clicked.connect(self.reset_peak)
        ctrl.addWidget(self.btn_start)
        ctrl.addWidget(self.btn_peak)
        ctrl.addWidget(self._lbl("通道頻寬", C_MUTED))
        self.sp_bw = QtWidgets.QDoubleSpinBox()
        self.sp_bw.setRange(1.0, 40.0)
        self.sp_bw.setValue(8.0)
        self.sp_bw.setSuffix(" MHz")
        self.sp_bw.setFixedWidth(96)
        ctrl.addWidget(self.sp_bw)
        ctrl.addWidget(self._lbl("佔用門檻", C_MUTED))
        self.sp_thr = QtWidgets.QSpinBox()
        self.sp_thr.setRange(-110, -30)
        self.sp_thr.setValue(-85)
        self.sp_thr.setSuffix(" dBm")
        self.sp_thr.setFixedWidth(96)
        self.sp_thr.valueChanged.connect(self._update_threshold_line)
        ctrl.addWidget(self.sp_thr)
        ctrl.addStretch()
        self.lbl_src = self._lbl(f"來源: {self.source.name}", C_MUTED)
        ctrl.addWidget(self.lbl_src)
        root.addLayout(ctrl)

        # 圖
        self.plot = pg.PlotWidget()
        self.plot.setBackground(C_BG)
        self.plot.showGrid(x=True, y=True, alpha=0.15)
        self.plot.setMouseEnabled(x=False, y=False)
        self.plot.setMenuEnabled(False)
        self.plot.hideButtons()
        self.plot.setLabel("left", "功率 Power (dBm)", color=C_MUTED)
        self.plot.setLabel("bottom", "頻率 Frequency (MHz)", color=C_MUTED)
        self.plot.setYRange(-110, -20)
        for ax in ("left", "bottom"):
            a = self.plot.getAxis(ax)
            a.setPen(pg.mkPen(C_BORDER))
            a.setTextPen(pg.mkPen(C_MUTED))
        self.plot.addLegend(offset=(10, 8), labelTextColor=C_TEXT,
                            brush=pg.mkBrush(*_rgba(C_SURF, 210)),
                            pen=pg.mkPen(C_BORDER))
        self.curve_live = self.plot.plot([], [], name="即時 Live",
                                         pen=pg.mkPen(C_LIVE, width=2))
        self.curve_peak = self.plot.plot([], [], name="峰值保持 Peak",
                                         pen=pg.mkPen(C_PEAK, width=1,
                                                      style=Qt.PenStyle.DashLine))
        self.line_thr = pg.InfiniteLine(
            pos=self.sp_thr.value(), angle=0,
            pen=pg.mkPen(C_OCC, width=1, style=Qt.PenStyle.DashLine),
            label="佔用門檻", labelOpts={"color": C_OCC, "position": 0.05,
                                         "fill": _rgba(C_BG, 220)})
        self.plot.addItem(self.line_thr)
        self.line_clear = pg.InfiniteLine(
            pos=2350, angle=90,
            pen=pg.mkPen(C_CLEAR, width=2),
            label="建議頻點", labelOpts={"color": C_CLEAR, "position": 0.92,
                                         "fill": _rgba(C_BG, 220)})
        self.line_clear.hide()
        self.plot.addItem(self.line_clear)
        root.addWidget(self.plot, 1)

        # 建議頻點讀數
        self.lbl_reco = self._lbl("　", C_CLEAR, size=15, bold=True)
        root.addWidget(self.lbl_reco)

    def _lbl(self, text, color, size=12, bold=False):
        w = QtWidgets.QLabel(text)
        wt = "600" if bold else "normal"
        w.setStyleSheet(f"color:{color}; font-size:{size}px; font-weight:{wt};"
                        f"background:transparent;")
        return w

    # ---------- 控制 ----------
    def toggle(self):
        if self.worker:
            self.stop()
        else:
            self.start()

    def start(self):
        if self.worker:
            return
        self.worker = SpectrumWorker(self.source)
        self.worker.sweep_ready.connect(self.on_sweep)
        self.worker.start()
        self.btn_start.setText("■ 停止掃描")

    def stop(self):
        if not self.worker:
            return
        # 與全專案統一: 停止 + 斷訊號(不再回呼已銷毀的圖) + 逾時續命, 收於 join_pending
        retire_thread(self.worker)
        self.worker = None                 # 清掉避免重複啟動 / 晚到的 on_sweep
        self.btn_start.setText("▶ 開始掃描")

    def reset_peak(self):
        self._peak = None
        self.curve_peak.setData([], [])

    def _update_threshold_line(self, v):
        self.line_thr.setValue(v)

    # ---------- 資料 ----------
    def on_sweep(self, freqs, powers):
        if self.worker is None or not freqs or not powers:
            return
        self._freqs = freqs
        self.curve_live.setData(freqs, powers)
        if self._peak is None or len(self._peak) != len(powers):
            self._peak = list(powers)
        else:
            self._peak = [max(a, b) for a, b in zip(self._peak, powers)]
        self.curve_peak.setData(freqs, self._peak)
        if freqs:
            self.plot.setXRange(freqs[0], freqs[-1], padding=0)
        self._recommend(freqs, powers)

    def _recommend(self, freqs, powers):
        """以通道頻寬掃過全頻段, 找平均功率最低(最乾淨)的中心頻點。

        只採「整段通道 [fc-bw/2, fc+bw/2] 完整落在掃描頻段內」的中心 —
        否則邊緣的半截視窗只平均到一半雜訊底, 會假性最乾淨並指到頻段外(無效)。
        """
        bw = self.sp_bw.value()
        half = bw / 2.0
        f0, f1 = freqs[0], freqs[-1]
        cand = []
        for fc in freqs:
            if fc - half < f0 or fc + half > f1:
                continue                       # 通道會超出掃描頻段 → 不採
            vals = [p for f, p in zip(freqs, powers) if fc - half <= f <= fc + half]
            if vals:
                cand.append((sum(vals) / len(vals), fc))
        if not cand:
            return
        cand.sort()
        best_pwr, best_fc = cand[0]
        self.line_clear.setValue(best_fc)
        self.line_clear.show()
        top = "  ".join(f"{fc:.0f}({pwr:.0f})" for pwr, fc in cand[:3])
        self.lbl_reco.setText(
            f"建議乾淨頻點: {best_fc:.1f} MHz  (平均 {best_pwr:.0f} dBm)   "
            f"· 前三乾淨[MHz(dBm)]: {top}")
