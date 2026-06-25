#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Microhard pMDDL2350 進階監測台 (asyncio · SNMP/Telnet 雙軌 · rich 儀表板)
================================================================================
同時監控「地面端 (Ground)」與「天空端 (Sky)」的 RF / 網路 / 硬體健康指標。

架構 (SOLID/KISS/DRY):
  - DataSource (ABC)          : 單一合約 async fetch() -> DeviceSnapshot
      ├ MockSource   (預設)   : 免實機, 本地模擬 — 開箱即跑
      ├ SnmpSource   (首選)   : pysnmp 7.x 非同步 SNMP
      └ TelnetSource (備援)   : AT 指令架構 (Telnet/CLI)
  - 三類指標 dataclass        : RFDiagnostics / NetworkDiagnostics / HardwareHealth
  - Monitor.poll_all()        : asyncio.gather 並行輪詢, 互不阻塞
  - build_dashboard()         : 純函式, 兩端並列 rich Live 面板 (不洗頻)
  - 重用 microhard_core       : 分級門檻 / 裝置 / 帳密 / Demo / telnet 一律來自 core (DRY)

用法:
  python microhard_advanced.py            # Demo 模擬 (預設, 免實機)
  python microhard_advanced.py --snmp     # 走 SNMP (需設備開啟 SNMP)
  python microhard_advanced.py --telnet   # 走 Telnet AT 指令 (備援)
  python microhard_advanced.py --once     # 只渲染一次後結束 (測試/截圖)

相依: pip install rich pysnmp   (pysnmp 僅 --snmp 需要; 缺了也能跑 Mock)
"""

import argparse
import asyncio
import math
import random
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import List, Optional

from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

# ── 重用既有後端 (DRY: 分級門檻 / 裝置 / 帳密 / Demo / telnet 都不重寫) ──
import microhard_core as mc


# ════════════════════════════════════════════════════════════════════════════
#  設定 (KISS: 所有可調參數集中於此)
# ════════════════════════════════════════════════════════════════════════════

POLL_INTERVAL = mc.POLL_INTERVAL          # 每幾秒輪詢一次 (來自 core)

# 硬體健康警報閾值 (單一來源: 來自 core, 與 qt 共用 — DRY)
TEMP_ALERT_C  = mc.TEMP_ALERT_C            # 溫度 > 此值 → 紅色警告
VOLT_RANGE    = mc.VOLT_RANGE              # 工作電壓允許區間 [min, max] (V)

# SNMP 連線參數 (pMDDL 預設: RO community = "public", port 161)
SNMP_COMMUNITY = "public"
SNMP_PORT      = 161
SNMP_TIMEOUT   = 2.0                        # 單次 GET 逾時 (秒) — 控制在輪詢預算內
SNMP_IFINDEX   = 1                          # 計算吞吐量用的 ifIndex (★ 依設備調整)

# 監控對象: (顯示名, IP, 角色) — IP 取自 core.DEVICES, 角色為顯示標籤
# 註: 角色僅供顯示; 你的鏈路若 Ground=Master/Sky=Slave 自行對調即可。
DEVICES = [
    ("地面端 Ground", mc.DEVICES.get("地面端", "192.167.30.44"), "Slave"),
    ("天空端 Sky",    mc.DEVICES.get("天空端", "192.167.30.69"), "Master"),
]


# ════════════════════════════════════════════════════════════════════════════
#  資料結構 (三大類指標; 純資料 + 與資料同處的警報判定 — SRP)
# ════════════════════════════════════════════════════════════════════════════

@dataclass
class RFDiagnostics:
    """射頻與連線品質。"""
    rssi: Optional[float] = None          # 接收訊號強度 (dBm)
    snr: Optional[float] = None           # 信噪比 (dB)
    modulation: Optional[str] = None      # 動態調變 (如 64-QAM / QPSK 1/2)
    ccq: Optional[float] = None           # 連線品質 (%)
    packet_loss: Optional[float] = None   # 丟包率 (%)


@dataclass
class NetworkDiagnostics:
    """網路層效能。"""
    throughput_mbps: Optional[float] = None     # 即時吞吐量 (Mbps)
    latency_ms: Optional[float] = None          # Ping 延遲 (ms)
    arp_table: list = field(default_factory=list)    # [(ip, mac), ...]
    dhcp_leases: list = field(default_factory=list)  # [(mac, ip, expiry), ...]


@dataclass
class HardwareHealth:
    """硬體健康狀態。警報邏輯與資料放在一起 (SRP); 閾值由外部注入 (DRY/可配置)。"""
    temperature_c: Optional[float] = None
    voltage_v: Optional[float] = None

    def temp_alert(self, limit: float = TEMP_ALERT_C) -> bool:
        return self.temperature_c is not None and self.temperature_c > limit

    def volt_alert(self, lo: float = VOLT_RANGE[0], hi: float = VOLT_RANGE[1]) -> bool:
        return self.voltage_v is not None and not (lo <= self.voltage_v <= hi)


@dataclass
class DeviceSnapshot:
    """單台設備一次完整快照 — 所有 DataSource 共同回傳的合約 (LSP)。"""
    role: str
    ip: str
    mode: str = ""
    rf: RFDiagnostics = field(default_factory=RFDiagnostics)
    net: NetworkDiagnostics = field(default_factory=NetworkDiagnostics)
    hw: HardwareHealth = field(default_factory=HardwareHealth)
    ok: bool = True
    error: str = ""
    ts: float = field(default_factory=time.time)


# ════════════════════════════════════════════════════════════════════════════
#  資料來源 (DataSource 抽象 + 三個實作)
# ════════════════════════════════════════════════════════════════════════════

class DataSource(ABC):
    """SOLID 合約: 每個來源抓「一台」設備, 回「一個」DeviceSnapshot。

    失敗一律以 ok=False/error 形式「在帶內回傳」, 永不丟例外 → 儀表板對所有
    來源一視同仁 (LSP)。新增來源(頻譜儀/GPS)只要繼承本類別並實作 fetch()。
    """
    name = "base"

    @abstractmethod
    async def fetch(self, role: str, ip: str, mode: str) -> DeviceSnapshot:
        ...

    @staticmethod
    def _fail(role, ip, mode, err) -> DeviceSnapshot:
        return DeviceSnapshot(role=role, ip=ip, mode=mode, ok=False, error=str(err))


def _rf_from_core_dict(d) -> RFDiagnostics:
    """把 core 的結果 dict (DemoRadio/MicrohardRadio) 映射成 RFDiagnostics (DRY)。"""
    return RFDiagnostics(
        rssi=d.get("rssi"), snr=d.get("snr"), modulation=d.get("tx_mod"))


# ---------------------------------------------------------------- MockSource
class MockSource(DataSource):
    """免實機。RF 訊號重用 core.DemoRadio (與 CLI/Qt 前端一致), 硬體/網路值為
    本地合成 (明確標示為模擬)。讓本檔開箱即可執行。"""
    name = "mock"

    def __init__(self):
        self._radios = {}     # role -> DemoRadio (保留正弦相位)

    async def fetch(self, role, ip, mode):
        # 與 Snmp/Telnet 來源一致: 任何例外都帶內回 ok=False (永不丟例外 → poll_all 1:1)
        try:
            radio = self._radios.setdefault(role, mc.DemoRadio(role, ip))
            # DemoRadio.read() 是同步的 → 丟到執行緒池, 不阻塞事件迴圈
            d = await asyncio.to_thread(radio.read)

            rf = _rf_from_core_dict(d)
            q = mc.rssi_quality_pct(rf.rssi)              # 品質% 單一來源 (core)
            rf.ccq = round(q, 1) if q is not None else None
            rf.packet_loss = round(random.uniform(0, 2), 1)

            # 合成硬體值: 溫度刻意會偶爾爬過 75°C 以示範紅色警報
            t = time.time()
            temp = round(58 + 20 * abs(math.sin(t / 40.0)) + random.uniform(-1, 1), 1)
            volt = round(5.0 + random.uniform(-0.2, 0.2), 2)

            net = NetworkDiagnostics(
                throughput_mbps=round(random.uniform(20, 55), 1),
                latency_ms=round(random.uniform(1, 9), 1),
                arp_table=[(ip, d.get("mac", "—"))],
                dhcp_leases=[(d.get("mac", "—"), ip, "23h")])
            hw = HardwareHealth(temperature_c=temp, voltage_v=volt)
            return DeviceSnapshot(role=role, ip=ip, mode=mode, rf=rf, net=net, hw=hw)
        except Exception as e:
            return self._fail(role, ip, mode, e)


# ---------------------------------------------------------------- SnmpSource (首選)
class SnmpSource(DataSource):
    """pysnmp 7.x 非同步 SNMP 來源。

    pysnmp 7.x 重點 (已驗證, 與舊版 4.x 完全不同):
      • get_cmd 是「協程」→ 要 await (不是 next()/send())
      • UdpTransportTarget.create() 是「async classmethod」→ 要 await
      • 從 pysnmp.hlapi.v3arch.asyncio 匯入 (bare pysnmp.hlapi 不匯出 get_cmd)
      • CommunityData(community, mpModel=1) → SNMPv2c (0=v1)
      • 收尾用 engine.close_dispatcher()
    pysnmp 採延遲匯入 → 沒裝 pysnmp 時本檔仍可跑 Mock。
    """
    name = "snmp"

    # ════════════════════════════════════════════════════════════════════
    #  ★★★  在這裡填入真實 OID  ★★★
    #  下方 MIB-II OID「保證可用」(pMDDL2350 內建 SNMP agent 一定支援)。
    #  但 RSSI/SNR/調變/溫度/電壓 屬廠商私有 MIB
    #  (1.3.6.1.4.1.21703.<產品節點>.*), Microhard 並未公開, 且隨韌體改版。
    #  → 切勿亂猜硬編。請在實機上探索後填入:
    #      1) 設備 WebUI: Network > SNMP 開啟 SNMP, 設 community/version
    #      2) 下載設備自帶 MIB (WebUI 'Get MIB File'), 用 MIB 瀏覽器讀名稱
    #      3) snmpget -v2c -c public <ip> 1.3.6.1.2.1.1.2.0   # sysObjectID → 找產品節點
    #      4) snmpwalk -v2c -c public <ip> 1.3.6.1.4.1.21703  # 走私有子樹列出全部
    #      5) 把走訪到的數字 OID 對回 MIB 名稱, 找出 RSSI/SNR/temp/volt 等物件
    #  填好後把對應的 None 換成 ("1.3.6.1.4.1.21703....",) 即可, 其他都不用改。
    # ════════════════════════════════════════════════════════════════════
    OIDS = {
        # —— 立即可用 (標準 MIB-II) ——
        "sysDescr":      ("1.3.6.1.2.1.1.1.0",),                        # 型號/韌體字串
        "ifHCInOctets":  ("1.3.6.1.2.1.31.1.1.1.6", str(SNMP_IFINDEX)),  # 64-bit 入向位元組
        "ifHCOutOctets": ("1.3.6.1.2.1.31.1.1.1.10", str(SNMP_IFINDEX)),  # 64-bit 出向位元組
        # —— 廠商私有: 從實機 snmpwalk 後填入 (目前留 None → 顯示 N/A) ——
        "rssi":        None,   # 例: ("1.3.6.1.4.1.21703.<product>.7.x",)
        "snr":         None,
        "modulation":  None,
        "temperature": None,   # 註: pMDDL 可能根本沒透過 SNMP 提供溫度
        "voltage":     None,
    }

    def __init__(self, community=SNMP_COMMUNITY, port=SNMP_PORT):
        self.community = community
        self.port = port
        self._last = {}        # ip -> (t, in_octets, out_octets) 供吞吐量差分

    async def fetch(self, role, ip, mode):
        try:
            named = {k: v for k, v in self.OIDS.items() if v is not None}
            raw = await self._get_named(ip, named)
            return self._parse(role, ip, mode, raw)
        except Exception as e:
            return self._fail(role, ip, mode, e)

    async def _get_named(self, ip, named_oids):
        """對一組 {名稱: OID tuple} 逐一 GET, 回 {名稱: 字串值或 None}。"""
        # 延遲匯入: 沒裝 pysnmp 也能跑 Mock
        from pysnmp.hlapi.v3arch.asyncio import (
            SnmpEngine, CommunityData, UdpTransportTarget, ContextData,
            ObjectType, ObjectIdentity, get_cmd)

        engine = SnmpEngine()
        try:
            target = await UdpTransportTarget.create(   # ← .create() 要 await
                (ip, self.port), timeout=SNMP_TIMEOUT, retries=0)
            out = {}
            for name, oid in named_oids.items():
                ei, es, _idx, vbs = await get_cmd(      # ← get_cmd 是協程, 要 await
                    engine,
                    CommunityData(self.community, mpModel=1),   # 1 = SNMPv2c
                    target, ContextData(),
                    ObjectType(ObjectIdentity(*oid)))
                out[name] = (vbs[0][1].prettyPrint()
                             if (not ei and not es and vbs) else None)
            return out
        finally:
            engine.close_dispatcher()                   # ← snake_case 收尾

    def _parse(self, role, ip, mode, raw) -> DeviceSnapshot:
        def num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        rf = RFDiagnostics(rssi=num(raw.get("rssi")), snr=num(raw.get("snr")),
                           modulation=raw.get("modulation"))
        hw = HardwareHealth(temperature_c=num(raw.get("temperature")),
                            voltage_v=num(raw.get("voltage")))

        # 吞吐量: 由 ifHCIn/OutOctets 兩個時間點的差分計算 (首次無差分 → None)
        net = NetworkDiagnostics()
        in_o, out_o = num(raw.get("ifHCInOctets")), num(raw.get("ifHCOutOctets"))
        now = time.time()
        if in_o is not None and out_o is not None:
            prev = self._last.get(ip)
            if prev:
                dt = now - prev[0]
                if dt > 0:
                    d_bytes = (in_o - prev[1]) + (out_o - prev[2])
                    if d_bytes >= 0:
                        net.throughput_mbps = round(d_bytes * 8 / dt / 1e6, 2)
            self._last[ip] = (now, in_o, out_o)

        ok = any(v is not None for v in (rf.rssi, rf.snr, hw.temperature_c,
                                         net.throughput_mbps)) or bool(raw)
        return DeviceSnapshot(role=role, ip=ip, mode=mode, rf=rf, net=net, hw=hw,
                              ok=ok, error="" if ok else "SNMP 無資料")


# ---------------------------------------------------------------- TelnetSource (備援)
class TelnetSource(DataSource):
    """Telnet/CLI AT 指令備援 (架構雛形)。RSSI 重用 core.telnet_get_rssi;
    其餘欄位由各 AT 指令回應解析 (預留 TODO)。

    存取: Telnet TCP/23, 預設 admin/admin。查詢式 AT 指令 (不加 '=') 為唯讀安全。
    """
    name = "telnet"

    # ★ pMDDL/pDDL 'MW' 指令群 (查詢用, 唯讀)。把回應解析填進對應 dataclass。
    AT = {
        "rssi":       "AT+MWRSSI",        # 回 '<mac> -74 dBm'
        "snr":        "AT+MWSNR",         # (slave 側) 回 '43'
        "noise":      "AT+MWNOISEFLOOR",  # (slave 側) 回 '-99'
        "modulation": "AT+MWVRATE",       # 0=auto..7=QPSK 1/2
        "status":     "AT+MWSTATUS",      # mode/freq/bw/txpower/traffic
        "sysinfo":    "AT+MSSYSI",        # 身分/韌體 — 註: 不含溫度/電壓!
        # 註: pMDDL/pDDL 的 AT 指令集「沒有」溫度/電壓指令 → HW 欄位保持 None。
    }

    async def fetch(self, role, ip, mode):
        try:
            # RSSI 直接重用 core 的 telnet 取值 (已處理 Py3.13 移除 telnetlib 的後備)
            rssi = await asyncio.to_thread(mc.telnet_get_rssi, ip)
            rf = RFDiagnostics(rssi=rssi)
            # TODO: 開一條 telnet session, 依序送 self.AT[...] 並解析其餘欄位
            #       (可用 mc.RSSI_TEXT_RE / mc.SNR_TEXT_RE / mc.MAC_RE 解析文字)
            return DeviceSnapshot(
                role=role, ip=ip, mode=mode, rf=rf,
                ok=rssi is not None,
                error="" if rssi is not None else "telnet 無 RSSI")
        except Exception as e:
            return self._fail(role, ip, mode, e)


# ════════════════════════════════════════════════════════════════════════════
#  如何擴充新來源 (OCP — 不需改動既有任何程式碼):
#    class GpsSource(DataSource):
#        name = "gps"
#        async def fetch(self, role, ip, mode) -> DeviceSnapshot:
#            # 讀 GPS (NMEA/串口/SNMP...), 填一個新的 GpsDiagnostics dataclass,
#            # 其餘群組留預設 → 仍是合法、可替換的 DeviceSnapshot。
#            ...
#    class SpectrumAnalyzerSource(DataSource): ...
#  然後在 Monitor 的 {role: source} 對應表登記即可; 儀表板自動渲染其回傳內容。
#  (若新增了新指標群組, 在 DeviceSnapshot 加一個欄位 + 在 build_dashboard 加一段。)
# ════════════════════════════════════════════════════════════════════════════


# ════════════════════════════════════════════════════════════════════════════
#  並行協調 (asyncio.gather — 兩端同時抓, 互不阻塞)
# ════════════════════════════════════════════════════════════════════════════

class Monitor:
    def __init__(self, source: DataSource, devices=DEVICES):
        # KISS: 此處所有設備共用同一個來源實例; 但 map 形式也允許「每台不同來源」
        # (例如 Sky 走 SNMP、Ground 走 Telnet 備援) — 改這行即可, 其他不動 (OCP)。
        self.sources = {role: source for (role, ip, mode) in devices}
        self.devices = devices

    async def poll_all(self) -> List[DeviceSnapshot]:
        tasks = [self.sources[role].fetch(role, ip, mode)
                 for (role, ip, mode) in self.devices]
        # 來源不會丟例外(自包成 ok=False), 故輸出與 devices 1:1 對應。
        return await asyncio.gather(*tasks)


# ════════════════════════════════════════════════════════════════════════════
#  視覺化 (rich; build_dashboard 為純函式 → 易測; 不洗頻)
# ════════════════════════════════════════════════════════════════════════════

# core 的語意 key → rich 樣式 (key 與顏色「唯一」交會處; 由前端決定顏色 — DRY)
KEY_STYLE = {
    "excellent": "bold green",
    "good":      "green",
    "fair":      "yellow",
    "poor":      "dark_orange3",
    "terrible":  "blink bold white on red",   # 爛透了 → 紅底閃爍 (依規格)
    "none":      "dim",
}


def _fmt(v, unit="", spec=""):
    if v is None or v == "":
        return "—"
    try:
        return f"{format(v, spec)}{unit}" if spec else f"{v}{unit}"
    except (ValueError, TypeError):
        return f"{v}{unit}"


def _device_panel(s: DeviceSnapshot) -> Panel:
    if not s.ok:
        return Panel(Text(f"離線 OFFLINE\n{s.error}", style="bold red",
                          justify="center"),
                     title=f"{s.role}  {s.ip}", border_style="red")

    t = Table.grid(padding=(0, 2))
    t.add_column(justify="right", style="cyan", no_wrap=True)
    t.add_column(justify="left")

    # ── RF 射頻 (RSSI 顏色一律走 core.grade_rssi 分級 — 不在此重定門檻) ──
    t.add_row(Text("── 射頻 RF ──", style="bold"), Text(""))
    zh, en, key = mc.grade_rssi(s.rf.rssi)
    t.add_row("RSSI", Text(f"{_fmt(s.rf.rssi, ' dBm')}   {zh} ({en})",
                           style=KEY_STYLE.get(key, "")))
    t.add_row("SNR", _fmt(s.rf.snr, " dB"))
    t.add_row("調變 Mod", _fmt(s.rf.modulation))
    t.add_row("CCQ", _fmt(s.rf.ccq, " %"))
    t.add_row("丟包 Loss", _fmt(s.rf.packet_loss, " %"))

    # ── 網路 Network ──
    t.add_row(Text("── 網路 Net ──", style="bold"), Text(""))
    t.add_row("吞吐 Thrpt", _fmt(s.net.throughput_mbps, " Mbps"))
    t.add_row("延遲 Lat", _fmt(s.net.latency_ms, " ms"))
    t.add_row("ARP", f"{len(s.net.arp_table)} 筆")
    t.add_row("DHCP", f"{len(s.net.dhcp_leases)} 筆")

    # ── 硬體 Hardware (溫度>75 / 電壓越界 → 紅底警告) ──
    t.add_row(Text("── 硬體 HW ──", style="bold"), Text(""))
    temp_style = "bold white on red" if s.hw.temp_alert() else "green"
    volt_style = "bold white on red" if s.hw.volt_alert() else "green"
    temp_txt = _fmt(s.hw.temperature_c, " °C", ".1f")
    if s.hw.temp_alert():
        temp_txt += "  ⚠ 過熱"
    t.add_row("溫度 Temp", Text(temp_txt, style=temp_style))
    volt_txt = _fmt(s.hw.voltage_v, " V", ".2f")
    if s.hw.volt_alert():
        volt_txt += "  ⚠ 異常"
    t.add_row("電壓 Volt", Text(volt_txt, style=volt_style))

    alert = s.hw.temp_alert() or s.hw.volt_alert()
    border = "red" if alert else "cyan"
    title = f"{s.role}   {s.ip}   ({s.mode})"
    return Panel(t, title=title, border_style=border)


def build_dashboard(snaps: List[DeviceSnapshot], source_name="mock") -> Layout:
    """純函式: 由快照清單 → rich Layout (兩端並列)。"""
    root = Layout()
    head = Panel(
        Text(f"Microhard pMDDL2350 進階監測台   來源={source_name.upper()}   "
             f"刷新 {POLL_INTERVAL:g}s   (Ctrl-C 結束)",
             justify="center", style="bold"),
        border_style="bright_black")
    root.split_column(Layout(head, name="head", size=3), Layout(name="body"))
    if snaps:
        root["body"].split_row(
            *[Layout(_device_panel(s), name=s.role) for s in snaps])
    else:
        root["body"].update(Panel(Text("尚無資料…", justify="center")))
    return root


# ════════════════════════════════════════════════════════════════════════════
#  主迴圈
# ════════════════════════════════════════════════════════════════════════════

async def run(source: DataSource):
    mon = Monitor(source)
    # 不洗頻關鍵: 單一 Layout 放進單一 Live, screen=True 全螢幕, 每 tick 重建後 update
    with Live(build_dashboard([], source.name), screen=True,
              refresh_per_second=4, vertical_overflow="crop") as live:
        while True:
            t0 = time.monotonic()
            snaps = await mon.poll_all()                 # 兩端並行, 不互相阻塞
            live.update(build_dashboard(snaps, source.name))
            # 對齊 POLL_INTERVAL (gather 已重疊 I/O, 這裡只補剩餘時間)
            await asyncio.sleep(max(0.0, POLL_INTERVAL - (time.monotonic() - t0)))


async def run_once(source: DataSource):
    """只抓一次並印出 (測試/截圖用, 不進全螢幕迴圈)。"""
    snaps = await Monitor(source).poll_all()
    Console().print(build_dashboard(snaps, source.name))


# name → DataSource 註冊表 (新增 CLI 可選來源: 加一行 + 在 main() 加對應 flag)
_SOURCES = {SnmpSource.name: SnmpSource,
            TelnetSource.name: TelnetSource,
            MockSource.name: MockSource}


def _make_source(kind: str) -> DataSource:
    return _SOURCES.get(kind, MockSource)()


def main():
    ap = argparse.ArgumentParser(description="Microhard 進階監測台")
    ap.add_argument("--snmp", action="store_true", help="走 SNMP (首選)")
    ap.add_argument("--telnet", action="store_true", help="走 Telnet AT 備援")
    ap.add_argument("--once", action="store_true", help="只渲染一次後結束")
    args = ap.parse_args()

    kind = "snmp" if args.snmp else "telnet" if args.telnet else "mock"
    source = _make_source(kind)
    try:
        if args.once:
            asyncio.run(run_once(source))
        else:
            asyncio.run(run(source))
    except KeyboardInterrupt:
        print("\n結束監控。")


if __name__ == "__main__":
    main()
