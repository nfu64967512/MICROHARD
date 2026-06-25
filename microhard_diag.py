#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
microhard_diag — 網路診斷後端 (LinkScope「診斷」分頁)
================================================================
對應原廠「網路除錯三件套 + iPerf + 網路探索」, 但全部從你電腦端發起 (免在電台裝軟體):
  - TracerouteWorker : tracert / traceroute 逐跳延遲與路徑 (串流逐跳回報)
  - IperfWorker      : iperf3 客戶端真實吞吐量 (TCP/UDP, 正/反向)
  - ArpWorker        : 本機 ARP 快取 (arp -a) — 看誰在同網段
  - DiscoveryWorker  : 子網 TCP 探測, 找出線上的 Microhard 設備 (唯讀)
  - DHCP 租約        : 裝置端資料 → Demo + 真實端點掛鉤 (見 ★, 同 SNMP OID 的 TODO 作法)

全部「唯讀」: 只讀與測, 不寫入任何設備設定/韌體。
跨平台命令以位元組讀回再用多重編碼解碼 (cp950/utf-8/...) — 與 qt 的 ping 同策略。
相依: 標準庫 + requests(探索網頁標題, 選用); iPerf 需系統有 iperf3 (找不到會明確提示)。
"""

import ipaddress
import json
import platform
import re
import shutil
import socket
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

from PyQt6.QtCore import QThread, pyqtSignal

from microhard_core import decode_console as _decode   # 多編碼解碼單一來源 (DRY)

WIN = platform.system().lower().startswith("win")
# GUI 程式呼叫主控台工具時, Windows 上隱藏黑視窗
_NOWIN = {"creationflags": 0x08000000} if WIN else {}

MAC_RE = re.compile(r'([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}')
IP_RE  = re.compile(r'\b(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b')
_RTT_RE = re.compile(r'(<?\d+(?:\.\d+)?)\s*ms', re.IGNORECASE)


def local_subnet_guess(ip):
    """由一個 IP 推測 /24 CIDR (探索預設值)。"""
    m = IP_RE.search(ip or "")
    if not m:
        return "192.168.1.0/24"
    a, b, c, _d = m.group(1).split(".")
    return f"{a}.{b}.{c}.0/24"


# ════════════════════════════════════════════════════════════════
#  可中斷的子行程 worker 基底 (stop() 會 terminate 子行程 → 關閉不卡/不崩)
# ════════════════════════════════════════════════════════════════

class ProcWorker(QThread):
    def __init__(self):
        super().__init__()
        self._run = True
        self._proc = None

    def _run_proc(self, cmd, timeout):
        """跑一個子行程, 回 (文字, returncode); 可被 stop() 即時中斷。"""
        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **_NOWIN)
        except FileNotFoundError:
            return "", -2
        except Exception:
            return "", -1
        try:
            out, _ = self._proc.communicate(timeout=timeout)
            return _decode(out), self._proc.returncode
        except subprocess.TimeoutExpired:
            self._terminate()
            try:
                out, _ = self._proc.communicate(timeout=2)
            except Exception:
                out = b""
            return _decode(out), -3

    def _terminate(self):
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except Exception:
                pass

    def stop(self):
        self._run = False
        self._terminate()


# ════════════════════════════════════════════════════════════════
#  Traceroute (逐跳串流)
# ════════════════════════════════════════════════════════════════

class TracerouteWorker(ProcWorker):       # 共用 ProcWorker 的 _proc/_terminate/stop
    hop  = pyqtSignal(int, str, str)     # ttl, host, rtt 文字
    done = pyqtSignal(bool, str)         # ok, 訊息

    def __init__(self, host, max_hops=20, timeout_ms=1500):
        super().__init__()               # 設好 self._run / self._proc
        self.host = host
        self.max_hops = max_hops
        self.timeout_ms = timeout_ms

    def run(self):
        if WIN:
            cmd = ["tracert", "-d", "-h", str(self.max_hops),
                   "-w", str(self.timeout_ms), self.host]
        else:
            cmd = ["traceroute", "-n", "-m", str(self.max_hops), self.host]
        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **_NOWIN)
        except FileNotFoundError:
            self.done.emit(False, "找不到 traceroute/tracert 命令")
            return
        except Exception as e:
            self.done.emit(False, str(e))
            return
        try:
            for raw in self._proc.stdout:
                if not self._run:
                    break
                parsed = self._parse(_decode(raw))
                if parsed:
                    self.hop.emit(*parsed)
        finally:
            self._terminate()
        self.done.emit(self._run, "完成" if self._run else "已中止")

    def _parse(self, line):
        line = line.strip()
        if not line:
            return None
        m = re.match(r'^(\d+)\b', line)
        if not m:
            return None
        ttl = int(m.group(1))
        if "*" in line and not _RTT_RE.search(line):
            return (ttl, "* (逾時)", "*")
        ipm = IP_RE.search(line)
        host = ipm.group(1) if ipm else "?"
        rtts = _RTT_RE.findall(line)
        rtt = " / ".join(f"{r} ms" for r in rtts[:3]) if rtts else "—"
        return (ttl, host, rtt)


# ════════════════════════════════════════════════════════════════
#  iPerf3 客戶端 (真實吞吐量)
# ════════════════════════════════════════════════════════════════

def iperf_binary(extra=None):
    """找到 iperf3/iperf 執行檔; 找不到回 None。extra 為使用者自訂路徑。"""
    if extra and shutil.which(extra):
        return shutil.which(extra)
    return shutil.which("iperf3") or shutil.which("iperf")


class IperfWorker(ProcWorker):
    result = pyqtSignal(dict)
    status = pyqtSignal(str)

    def __init__(self, host, port=5201, duration=10, reverse=False,
                 udp=False, binary=None):
        super().__init__()
        self.host = host
        self.port = port
        self.duration = duration
        self.reverse = reverse
        self.udp = udp
        self.binary = binary

    def run(self):
        exe = iperf_binary(self.binary)
        if not exe:
            self.result.emit({"ok": False,
                              "error": "找不到 iperf3。請安裝 iperf3 或於設定填入路徑。"})
            return
        cmd = [exe, "-c", self.host, "-p", str(self.port),
               "-t", str(self.duration), "-J"]
        if self.reverse:
            cmd.append("-R")
        if self.udp:
            cmd += ["-u", "-b", "0"]
        self.status.emit(f"iperf3 → {self.host}:{self.port} "
                         f"({'UDP' if self.udp else 'TCP'}"
                         f"{', 反向' if self.reverse else ''}, {self.duration}s)")
        out, rc = self._run_proc(cmd, timeout=self.duration + 12)
        if not self._run:                     # 被中止 (停止/關閉) → 不回報
            return
        if rc == -2:
            self.result.emit({"ok": False, "error": "iperf3 無法執行"})
            return
        try:
            d = json.loads(out)
        except Exception:
            self.result.emit({"ok": False,
                              "error": (out.strip()[-200:] or "iperf3 無有效輸出")})
            return
        if d.get("error"):
            self.result.emit({"ok": False, "error": d["error"]})
            return
        end = d.get("end", {})
        try:
            if self.udp:
                s = end.get("sum", {})
                self.result.emit({
                    "ok": True, "proto": "UDP",
                    "mbps": s.get("bits_per_second", 0) / 1e6,
                    "jitter_ms": s.get("jitter_ms"),
                    "loss_pct": s.get("lost_percent")})
            else:
                recv = end.get("sum_received", {})
                sent = end.get("sum_sent", {})
                self.result.emit({
                    "ok": True, "proto": "TCP",
                    "mbps": recv.get("bits_per_second", 0) / 1e6,
                    "retransmits": sent.get("retransmits")})
        except Exception as e:
            self.result.emit({"ok": False, "error": f"解析失敗: {e}"})


# ════════════════════════════════════════════════════════════════
#  ARP 表 (本機快取)
# ════════════════════════════════════════════════════════════════

class ArpWorker(ProcWorker):
    table = pyqtSignal(list)       # [ {ip, mac, type} ]

    def run(self):
        out, _ = self._run_proc(["arp", "-a"], timeout=8)
        if self._run:
            self.table.emit(parse_arp(out))


def parse_arp(text):
    rows = []
    for line in (text or "").splitlines():
        ipm = IP_RE.search(line)
        macm = MAC_RE.search(line)
        if not ipm or not macm:
            continue
        typ = ""
        low = line.lower()
        if "dynamic" in low or "ether" in low:
            typ = "dynamic"
        elif "static" in low:
            typ = "static"
        rows.append({"ip": ipm.group(1),
                     "mac": macm.group(0).replace("-", ":").upper(),
                     "type": typ})
    return rows


# ════════════════════════════════════════════════════════════════
#  網路探索 (子網 TCP 探測; 唯讀 — 不改任何設備)
# ════════════════════════════════════════════════════════════════

class DiscoveryWorker(QThread):
    found    = pyqtSignal(dict)        # {ip, ports, web, model}
    progress = pyqtSignal(int, int)    # done, total
    done     = pyqtSignal(int)         # 找到幾台

    PORTS = [443, 80, 23]              # WebUI(https/http) + Telnet/CLI

    def __init__(self, cidr, probe_web=True, timeout=0.4, max_hosts=256):
        super().__init__()
        self.cidr = cidr
        self.probe_web = probe_web
        self.timeout = timeout
        self.max_hosts = max_hosts
        self._run = True

    def run(self):
        try:
            net = ipaddress.ip_network(self.cidr, strict=False)
        except ValueError:
            self.done.emit(0)
            return
        hosts = [str(h) for h in net.hosts()][:self.max_hosts]
        total = len(hosts)
        lock = threading.Lock()        # done/count 由多執行緒更新 → 必須加鎖
        done = [0]
        count = [0]

        def scan(ip):
            if not self._run:
                return
            open_ports = [p for p in self.PORTS if self._tcp_open(ip, p)]
            with lock:
                done[0] += 1
                dn = done[0]
            self.progress.emit(dn, total)
            if open_ports:
                with lock:
                    count[0] += 1
                web, model = ("", "")
                if self.probe_web and (443 in open_ports or 80 in open_ports):
                    web, model = self._probe_web(ip, 443 in open_ports)
                self.found.emit({"ip": ip,
                                 "ports": ",".join(str(p) for p in open_ports),
                                 "web": web, "model": model})

        with ThreadPoolExecutor(max_workers=64) as ex:
            list(ex.map(scan, hosts))
        self.done.emit(count[0])

    def _tcp_open(self, ip, port):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            return s.connect_ex((ip, port)) == 0
        except Exception:
            return False
        finally:
            s.close()

    def _probe_web(self, ip, https):
        """抓 WebUI 標題並嘗試辨識是否為 Microhard。失敗回 ('','')。"""
        try:
            import requests
            import urllib3
            urllib3.disable_warnings()
            scheme = "https" if https else "http"
            r = requests.get(f"{scheme}://{ip}/", verify=False, timeout=1.5)
            txt = r.text or ""
            tm = re.search(r"<title[^>]*>(.*?)</title>", txt,
                           re.IGNORECASE | re.DOTALL)
            title = (tm.group(1).strip()[:40] if tm else "")
            low = (txt[:4000] + " " + r.headers.get("Server", "")).lower()
            is_mh = "microhard" in low or "pmddl" in low or "pddl" in low
            return (title, "Microhard?" if is_mh else "")
        except Exception:
            return ("", "")

    def stop(self):
        self._run = False


# ════════════════════════════════════════════════════════════════
#  電台 DHCP 租約 (★ 裝置端資料 — 真實端點未公開, 先 Demo + 掛鉤)
# ════════════════════════════════════════════════════════════════
#  pMDDL2350 的 DHCP 租約清單在電台 WebUI/CLI, 端點未公開且隨韌體改版。
#  做法同 microhard_advanced 的 SNMP OID: 在實機探索後填入真實端點即可。
#    探索: 登入 WebUI → 找 DHCP/Status 頁 → 用瀏覽器 DevTools 看它打哪個 .sh,
#          或 Telnet/CLI 下查詢指令; 把端點填到 fetch_dhcp_leases 的 endpoint。
# ════════════════════════════════════════════════════════════════

def demo_dhcp_leases():
    return [
        {"mac": "00:0F:92:AB:CD:01", "ip": "192.167.30.69",
         "host": "sky-pMDDL", "expiry": "23h 41m"},
        {"mac": "00:0F:92:AB:CD:02", "ip": "192.167.30.50",
         "host": "payload-cam", "expiry": "11h 02m"},
        {"mac": "00:0F:92:AB:CD:03", "ip": "192.167.30.51",
         "host": "gcs-laptop", "expiry": "47h 18m"},
    ]


def fetch_dhcp_leases(radio, endpoint=None):
    """真實租約: 給一個已登入的 MicrohardRadio + 端點, 解析其回應。

    endpoint 未設定 → 回 None (UI 改顯示 Demo)。填入真實端點後在此補上解析。
    """
    if not endpoint or radio is None:
        return None
    text = radio.fetch(endpoint, timeout=6)   # 依 RadioBase 抽象, 不碰具體私有方法
    if not text:
        return None
    leases = []
    for line in (text or "").splitlines():
        macm = MAC_RE.search(line)
        ipm = IP_RE.search(line)
        if macm and ipm:
            leases.append({"mac": macm.group(0).replace("-", ":").upper(),
                           "ip": ipm.group(1), "host": "", "expiry": ""})
    return leases or None
