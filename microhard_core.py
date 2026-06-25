#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
microhard_core — 共用後端 (CLI 與 GUI 皆依賴此模組)
================================================================
單一職責: 設備存取 + RSSI 分級 + 設定載入。
不含任何介面/輸出邏輯 (CLI 畫面在 microhard_cli.py, GUI 在 microhard_qt.py)。

提供:
  - 設定: load_config() / DEVICES / USERNAME / PASSWORD / SCHEME / ...
          (外部 config.json 或環境變數可覆寫, 帳密不再硬編在程式碼)
  - 分級: grade_rssi() + RSSI_LEVELS (語意 key, 顏色由各前端自行決定)
  - 抽象: RadioBase (ABC) — 定義 login()/read() 合約
  - 實作: MicrohardRadio (HTTP WebUI) / DemoRadio (本地模擬)
  - 工具: interruptible_sleep(), 共用正規式

相依: pip install requests beautifulsoup4
"""

import abc
import json
import os
import re
import socket
import time
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import requests
import urllib3
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


# ════════════════════════════════════════════════════════════════
#  設定 (DIP: 外部注入 > 環境變數 > 內建預設; 帳密不寫死在邏輯裡)
# ════════════════════════════════════════════════════════════════

_DEFAULTS = {
    "devices": {"地面端": "192.167.30.44", "天空端": "192.167.30.69"},
    "username": "admin",
    "password": "",          # ← 預設留空; 真實密碼放 config.json (見 config.example.json)
    "scheme": "https",
    "poll_interval": 1.0,
    "status_path": "/cgi-bin/webif/status-rf.sh",
    "status_data_path": "/cgi-bin/webif/getradio.sh",
    # 硬體健康警報門檻 (可於 config.json 覆寫)
    "temp_alert_c": 75.0,        # 溫度 > 此值 → 警報
    "volt_min": 4.5,             # 工作電壓允許下限
    "volt_max": 5.5,             # 工作電壓允許上限
    "theme": "dark",             # 介面佈景: dark | light (可於 GUI 切換並記住)
    # 網路地圖 (LinkScope「網路地圖」分頁; 詳見 config.example.json)
    #   tiles : google_satellite | google_hybrid | esri_satellite | osm
    #   nodes : 每個裝置的角色/覆蓋半徑/座標來源 (key 須對應 devices 的名稱)
    "map": {
        "tiles": "google_satellite",
        "default_center": [23.70583, 120.43012],   # 預設中心 (NFU 虎尾)
        "default_zoom": 15,
        "nodes": {
            # 地面端: 固定座標 (master, 覆蓋 5km)
            "地面端": {"role": "master", "range_km": 5.0,
                       "lat": 23.70583, "lon": 120.43012},
            # 天空端: 角色 remote, 座標由 GPS 即時餵入 (預設 demo 繞圈;
            #         真機改 {"type":"nmea","port":"COM5"} 或 {"type":"udp_json","port":14650})
            "天空端": {"role": "remote", "range_km": 3.0,
                       "lat": None, "lon": None,
                       "gps": {"type": "demo", "radius_km": 1.5, "period_s": 90}},
        },
    },
}


def _deep_merge(base, over):
    """把 over 遞迴合併進 base (巢狀 dict 逐鍵覆蓋, 不整塊替換)。"""
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def load_config(path=None):
    """合併: 內建預設 → config.json → 環境變數 (MICROHARD_USER/PASS)。"""
    cfg = json.loads(json.dumps(_DEFAULTS))   # deep copy
    p = Path(path or os.environ.get(
        "MICROHARD_CONFIG", Path(__file__).parent / "config.json"))
    if p.exists():
        try:
            user = json.loads(p.read_text(encoding="utf-8"))
            # map 區塊深合併: 只填部分 (如只改 tiles) 不會洗掉巢狀的
            # nodes/座標/GPS 預設; 其餘鍵維持原本的淺層覆蓋語意。
            if isinstance(user.get("map"), dict):
                _deep_merge(cfg["map"], user.pop("map"))
            cfg.update(user)
        except Exception as e:
            print(f"[core] 讀取 {p} 失敗, 使用預設: {e}")
    if os.environ.get("MICROHARD_USER"):
        cfg["username"] = os.environ["MICROHARD_USER"]
    if os.environ.get("MICROHARD_PASS"):
        cfg["password"] = os.environ["MICROHARD_PASS"]
    return cfg


CONFIG           = load_config()
DEVICES          = CONFIG["devices"]
USERNAME         = CONFIG["username"]
PASSWORD         = CONFIG["password"]
SCHEME           = CONFIG["scheme"]
POLL_INTERVAL    = CONFIG["poll_interval"]
STATUS_PATH      = CONFIG["status_path"]
STATUS_DATA_PATH = CONFIG["status_data_path"]
TEMP_ALERT_C     = CONFIG["temp_alert_c"]
VOLT_RANGE       = (CONFIG["volt_min"], CONFIG["volt_max"])
MAP_CONFIG       = CONFIG.get("map", {})       # 網路地圖設定 (供 microhard_map / qt 用)
THEME            = CONFIG.get("theme", "dark")  # 介面佈景 (dark/light)


def temp_alert(t):
    """溫度是否超標 (供各前端共用 — 警報邏輯單一來源)。"""
    return t is not None and t > TEMP_ALERT_C


def volt_alert(v):
    """電壓是否越界。"""
    return v is not None and not (VOLT_RANGE[0] <= v <= VOLT_RANGE[1])


# ════════════════════════════════════════════════════════════════
#  RSSI 分級 (表格驅動; 第四欄是「語意 key」, 各前端自行對應顏色)
# ════════════════════════════════════════════════════════════════

RSSI_LEVELS = [
    # (門檻 dBm, 中文,   英文,        語意 key)
    (-60, "良好",   "Excellent", "excellent"),
    (-75, "好",     "Good",      "good"),
    (-85, "普通",   "Fair",      "fair"),
    (-95, "壞",     "Poor",      "poor"),
]
RSSI_WORST = ("爛透了", "Terrible", "terrible")
RSSI_NONE  = ("無資料", "N/A",      "none")


def grade_rssi(rssi):
    """回傳 (中文, 英文, 語意key)。rssi 為 None → 無資料。"""
    if rssi is None:
        return RSSI_NONE
    for thr, zh, en, key in RSSI_LEVELS:
        if rssi >= thr:
            return (zh, en, key)
    return RSSI_WORST


# RSSI → 品質% 的線性對應 (錨定 RSSI_LEVELS 的下限 -95 與隱含上限 -50)。
# 常數與分級門檻同住 core (單一來源), 各前端的品質條/CCQ 一律呼叫這支。
RSSI_FLOOR_DBM = -95.0
RSSI_SPAN_DB   = 45.0


def rssi_quality_pct(rssi):
    """RSSI(dBm) → 品質百分比 [0,100]; rssi 為 None 回 None。"""
    if rssi is None:
        return None
    return max(0.0, min(100.0, (rssi - RSSI_FLOOR_DBM) / RSSI_SPAN_DB * 100.0))


# ════════════════════════════════════════════════════════════════
#  共用正規式 / 工具 (DRY: 全專案單一來源)
# ════════════════════════════════════════════════════════════════

MAC_RE       = re.compile(r'^[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}$')
RSSI_TEXT_RE = re.compile(r'RSSI[^\-\d]{0,20}(-\d{2,3})', re.IGNORECASE)
SNR_TEXT_RE  = re.compile(r'SNR[^\-\d]{0,20}(\d{1,2})', re.IGNORECASE)
# 「回應是否含實際 RSSI 數值 (負 dBm)」
_RSSI_NUM_RE = re.compile(r'-(?:[3-9]\d|1[01]\d)(?:\.\d+)?')


def interruptible_sleep(seconds, should_continue, step=0.05):
    """可中斷睡眠: should_continue() 回 False 即提早結束 (供各 worker 共用)。"""
    slept = 0.0
    while should_continue() and slept < seconds:
        time.sleep(step)
        slept += step


# 主控台輸出多編碼解碼 (Windows 跨 codepage) — qt 的 ping 與 diag 的子行程共用單一來源
CONSOLE_ENCODINGS = ("cp950", "utf-8", "cp936", "big5", "latin-1")


def decode_console(raw):
    """把命令/子行程的 bytes 輸出依序嘗試多種編碼解碼; 全失敗則寬鬆 utf-8。"""
    for enc in CONSOLE_ENCODINGS:
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "ignore")


_BYTE_UNITS = {"B": 1, "KB": 1024, "MB": 1024 ** 2,
               "GB": 1024 ** 3, "TB": 1024 ** 4}
_BYTES_RE = re.compile(r'^\s*([\d.]+)\s*([KMGT]?B)\s*$', re.IGNORECASE)


def _parse_bytes(s):
    """把 '1.250MB' / '719.730KB' / '0B' 轉成位元組數; 失敗回 None。"""
    if not s:
        return None
    m = _BYTES_RE.match(str(s))
    if not m:
        return None
    try:
        return float(m.group(1)) * _BYTE_UNITS.get(m.group(2).upper(), 1)
    except ValueError:
        return None


# ════════════════════════════════════════════════════════════════
#  Radio 抽象介面 (LSP/DIP: 高層依賴此抽象, 不依賴具體類別)
# ════════════════════════════════════════════════════════════════

# read() 回傳 dict 的權威 schema (單一來源)
RESULT_KEYS = (
    # RF 射頻
    "rssi", "snr", "noise", "mac", "tx_mod", "rx_mod",
    "tx_power", "frequency", "bandwidth", "op_mode", "network_id",
    # 網路 (流量計數 + 由其差分計算的吞吐量)
    "rx_bytes", "tx_bytes", "rx_pkts", "tx_pkts", "throughput_mbps",
    "packet_loss",
    # 硬體健康 (pMDDL 多半不提供 → 真機常為 None; Demo 會模擬)
    "temperature_c", "voltage_v",
)


class RadioBase(abc.ABC):
    """所有設備客戶端的共同合約。子類必須可替換父類 (LSP)。"""

    #: 子類應設定這些屬性
    name = ""
    ip = ""
    data_url = None
    last_error = ""

    @abc.abstractmethod
    def login(self) -> bool:
        """建立連線/登入; 成功回 True。"""

    @abc.abstractmethod
    def read(self) -> dict:
        """抓一次完整狀態; 回傳符合 empty_result() schema 的 dict。"""

    def fetch(self, path, timeout=6):
        """選用: 取某 WebUI 相對路徑(或完整 URL)的回應文字; 不支援者回 None。

        供診斷/頻譜等高層依「RadioBase 抽象」取值 (DIP), 不必碰具體類別的私有方法。
        DemoRadio 等沿用此預設 (回 None); MicrohardRadio 覆寫為實際 HTTP 取值。
        """
        return None

    @staticmethod
    def empty_result(error=""):
        """產生一筆「全空」結果 (唯一 schema 來源)。"""
        d = {k: None for k in RESULT_KEYS}
        d["ok"] = False
        d["error"] = error
        return d


# ════════════════════════════════════════════════════════════════
#  Microhard WebUI 客戶端 (HTTP 方案)
# ════════════════════════════════════════════════════════════════

class MicrohardRadio(RadioBase):
    """登入 Microhard WebUI 並抓取 RSSI / SNR 等。

    需依機型微調之處 (★):
      - STATUS_PATH / STATUS_DATA_PATH : 狀態頁與資料端點
      - _DATA_FALLBACKS                : 其他機型的資料端點候選
      - _parse_signal()                : HTML 欄位順序/名稱不同時改這裡
    """

    _DATA_FALLBACKS = [
        "/cgi-bin/webif/status-rf-mhs.sh",
        "/cgi-bin/webif/status-rf.sh?action=getstatus",
        "/cgi-bin/webif/status-rf.sh?action=connections",
        "/cgi-bin/webif/status-rf-getinfo.sh",
        "/cgi-bin/webif/status-rf-cinfo.sh",
    ]

    def __init__(self, name, ip, user=USERNAME, pwd=PASSWORD, scheme=SCHEME):
        self.name = name
        self.ip = ip
        self.user = user
        self.pwd = pwd
        self.scheme = scheme
        self.base = f"{scheme}://{ip}"
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "Mozilla/5.0 MicrohardCore/1.0"
        self.session.verify = False
        self.logged_in = False
        self.data_url = None
        self.last_error = ""
        self._last_bytes = None      # (t, rx_bytes, tx_bytes) — 供吞吐量差分

    # ---- 手動跟隨重導向, 把 userdevice.lan 等改寫回 IP ----
    def _fetch(self, url, method="GET", data=None, timeout=6):
        r = None
        for _ in range(6):
            r = self.session.request(method, url, data=data,
                                     allow_redirects=False, timeout=timeout)
            if r.status_code in (301, 302, 303, 307, 308) \
                    and "Location" in r.headers:
                loc = r.headers["Location"]
                p = urlparse(loc)
                if p.netloc and self.ip not in p.netloc:
                    loc = urlunparse((p.scheme or self.scheme, self.ip,
                                      p.path, p.params, p.query, p.fragment))
                elif not p.netloc:
                    loc = self.base + (loc if loc.startswith("/") else "/" + loc)
                url, method, data = loc, "GET", None
                continue
            return r
        return r

    # ---- 登入 (自動偵測表單; 失敗則退回 HTTP Basic Auth) ----
    def login(self):
        try:
            r = self._fetch(self.base + "/")
        except Exception as e:
            self.last_error = f"連線失敗: {e}"
            self.logged_in = False
            return False

        form = BeautifulSoup(r.text, "html.parser").find("form")
        has_pwd = bool(form and form.find("input", {"type": "password"}))

        if has_pwd:
            action = form.get("action") or r.url
            if action.startswith("/"):
                action = self.base + action
            elif not action.startswith("http"):
                action = self.base + "/" + action

            payload, ufield, pfield = {}, None, None
            for inp in form.find_all("input"):
                nm = inp.get("name")
                if not nm:
                    continue
                tp = (inp.get("type") or "text").lower()
                if tp == "password":
                    pfield = nm
                elif tp == "hidden":
                    payload[nm] = inp.get("value", "")
                elif tp in ("text", "email") and not ufield:
                    ufield = nm
            payload[ufield or "username"] = self.user
            payload[pfield or "password"] = self.pwd

            try:
                r2 = self._fetch(action, method="POST", data=payload)
            except Exception as e:
                self.last_error = f"登入提交失敗: {e}"
                self.logged_in = False
                return False

            if self._is_login_page(r2.text):
                self.last_error = "帳號或密碼錯誤 (表單)"
                self.logged_in = False
                return False
        else:
            self.session.auth = (self.user, self.pwd)

        self.logged_in = True
        self.last_error = ""
        self.data_url = self._discover_data_url()
        return True

    # ---- 探測動態資料端點 (pMDDL2350 等用 JS 載入 Connection Info) ----
    def _discover_data_url(self):
        candidates = []
        for js in ("/js/status-rf-mhs.js", "/js/status-rf.js"):
            try:
                rj = self._fetch(self.base + js)
            except Exception:
                continue
            if rj.status_code != 200:
                continue
            for m in re.finditer(
                    r'''["']([^"']*?\.(?:sh|cgi)(?:\?[^"']*)?)["']''', rj.text):
                u = m.group(1)
                if u not in candidates:
                    candidates.append(u)

        for u in self._DATA_FALLBACKS:
            if u not in candidates:
                candidates.append(u)

        for u in candidates:
            full = (u if u.startswith("http")
                    else self.base + (u if u.startswith("/")
                                      else "/cgi-bin/webif/" + u))
            try:
                rr = self._fetch(full, timeout=4)
            except Exception:
                continue
            if rr.status_code == 200 and self._looks_like_data(rr.text):
                return full
        return None

    @staticmethod
    def _looks_like_data(text):
        """回應是否含實際 RSSI 數值 (負的 dBm)。"""
        return bool(_RSSI_NUM_RE.search(text or ""))

    # ---- 抓一次完整狀態 ----
    def read(self):
        if not self.logged_in:
            if not self.login():
                return self.empty_result(self.last_error or "未登入")

        result = self.empty_result("")

        # (a) 主狀態頁: General Status (Tx Power/頻率/頻寬/模式/網路ID)
        try:
            rm = self._fetch(self.base + STATUS_PATH, timeout=6)
            if self._is_login_page(rm.text):
                self.logged_in = False
                if self.login():
                    return self.read()
                return self.empty_result("session 過期且重登失敗")
            self._parse_general(rm.text, result)
        except Exception as e:
            result["error"] = str(e)

        # (b) 資料端點 getradio.sh: RSSI/SNR/Noise/調變/流量 (pMDDL 主來源)
        got = False
        try:
            rd = self._fetch(self.base + STATUS_DATA_PATH, timeout=6)
            if self._parse_getradio(rd.text, result):
                got = True
        except Exception as e:
            result["error"] = result["error"] or str(e)

        # (c) 後備: 自動探測端點 / 主頁表格 (其他機型)
        if not got:
            for url in [u for u in (self.data_url,
                                    self.base + STATUS_PATH) if u]:
                try:
                    r = self._fetch(url, timeout=6)
                    self._merge_signal(result, self._parse_signal(r.text))
                    if result["rssi"] is not None or result["snr"] is not None:
                        got = True
                        break
                except Exception:
                    continue

        # 由 rx/tx bytes 兩個時間點差分, 算出即時吞吐量 (Mbps)
        self._update_throughput(result)

        result["ok"] = got
        if not got and not result["error"]:
            result["error"] = "回應中找不到 RSSI/SNR"
        return result

    def fetch(self, path, timeout=6):
        """取相對路徑(或完整 URL)的回應文字; 失敗回 None。覆寫 RadioBase.fetch。"""
        if not self.logged_in and not self.login():
            return None
        url = path if str(path).startswith("http") else self.base + path
        try:
            return self._fetch(url, timeout=timeout).text
        except Exception:
            return None

    def _update_throughput(self, out):
        """以 getradio 的 rx_bytes/tx_bytes (如 '1.250MB') 差分計算吞吐量。"""
        rx, tx = _parse_bytes(out.get("rx_bytes")), _parse_bytes(out.get("tx_bytes"))
        if rx is None or tx is None:
            return
        now = time.time()
        if self._last_bytes:
            t0, rx0, tx0 = self._last_bytes
            dt = now - t0
            if dt > 0:
                # max(0,…): 計數器若重置/回繞, 不產生負值
                d_bytes = max(0.0, rx - rx0) + max(0.0, tx - tx0)
                out["throughput_mbps"] = round(d_bytes * 8 / dt / 1e6, 2)
        self._last_bytes = (now, rx, tx)

    # ---- 解析 getradio.sh (逗號分隔; 依 status-rf-mhs.js 欄位佈局) ----
    # 格式: rx_bytes,rx_pkts,tx_bytes,tx_pkts,站台數, 每站 7 欄:
    #       MAC, Tx Mod, Rx Mod, SNR, RSSI, Noise, Graph
    def _parse_getradio(self, text, out):
        if not text or "," not in text:
            return False
        parts = [p.strip() for p in text.replace("\r", "").split(",")]
        if len(parts) < 10:
            return False
        out["rx_bytes"] = parts[0] or None
        out["rx_pkts"]  = parts[1] or None
        out["tx_bytes"] = parts[2] or None
        out["tx_pkts"]  = parts[3] or None
        st = parts[5:]
        if len(st) < 5 or not MAC_RE.match(st[0]):
            return False
        out["mac"]    = st[0]
        out["tx_mod"] = st[1] or None
        out["rx_mod"] = st[2] or None
        out["snr"]    = _to_float(st[3])
        out["rssi"]   = _to_float(st[4])
        if len(st) > 5:
            out["noise"] = _to_float(st[5])
        return out["rssi"] is not None or out["snr"] is not None

    @staticmethod
    def _is_login_page(text):
        try:
            return bool(BeautifulSoup(text, "html.parser").find(
                "input", {"type": "password"}))
        except Exception:
            return False

    @staticmethod
    def _merge_signal(out, sig):
        for k in ("rssi", "snr", "mac", "tx_mod", "rx_mod"):
            if sig.get(k) is not None and out.get(k) is None:
                out[k] = sig[k]

    # ---- 解析 General Status 表格 (Tx Power/頻率/頻寬/模式/網路ID) ----
    def _parse_general(self, html, out):
        if not html or "<" not in html:
            return
        try:
            soup = BeautifulSoup(html, "html.parser")
        except Exception:
            return
        for table in soup.find_all("table"):
            rows = table.find_all("tr")
            for i in range(len(rows) - 1):
                hcells = [td.get_text(" ", strip=True)
                          for td in rows[i].find_all(["td", "th"])]
                if not hcells:
                    continue
                hu = " ".join(hcells).upper()
                if "MAC ADDRESS" in hu and "OPERATION MODE" in hu:
                    dcells = [td.get_text(" ", strip=True)
                              for td in rows[i + 1].find_all(["td", "th"])]
                    for k, v in zip(hcells, dcells):
                        ku = k.upper()
                        if "TX POWER" in ku:
                            out["tx_power"] = v
                        elif "FREQUENCY" in ku:
                            out["frequency"] = v
                        elif "BANDWIDTH" in ku:
                            out["bandwidth"] = v
                        elif "OPERATION MODE" in ku:
                            out["op_mode"] = v
                        elif "NETWORK ID" in ku:
                            out["network_id"] = v
                        elif ku == "MAC ADDRESS" and not out.get("mac"):
                            out["mac"] = v
                    return

    # ---- 解析訊號 (HTML 表格 / JSON / 管線分隔 三種格式) ----
    def _parse_signal(self, text):
        out = {"rssi": None, "snr": None, "mac": None,
               "tx_mod": None, "rx_mod": None}
        if not text:
            return out

        # (1) HTML 表格: Connection Info (表頭含 RSSI, 資料列首格是 MAC)
        if "<" in text:
            soup = BeautifulSoup(text, "html.parser")
            for table in soup.find_all("table"):
                header = None
                for tr in table.find_all("tr"):
                    cells = [td.get_text(" ", strip=True)
                             for td in tr.find_all(["td", "th"])]
                    if not cells:
                        continue
                    if any("RSSI" in x.upper() for x in cells):
                        header = cells
                        continue
                    if header and MAC_RE.match(cells[0]):
                        self._row_to_signal(dict(zip(header, cells)), out)
                        if out["rssi"] is not None or out["snr"] is not None:
                            return out

        # (2) JSON
        s = text.strip()
        if s[:1] in "{[":
            try:
                self._walk_json(json.loads(s), out)
                if out["rssi"] is not None or out["snr"] is not None:
                    return out
            except Exception:
                pass

        # (3) 管線/逗號分隔
        for line in text.splitlines():
            for sep in ("|", ","):
                parts = [p.strip() for p in line.split(sep) if p.strip()]
                idx = next((i for i, p in enumerate(parts)
                            if MAC_RE.match(p)), -1)
                if idx < 0 or len(parts) - idx < 3:
                    continue
                out["mac"] = parts[idx]
                nums = [_to_float(p) for p in parts[idx + 1:]]
                for v in nums:
                    if v is not None and 0 <= v <= 80 and out["snr"] is None:
                        out["snr"] = v
                        break
                for v in nums:
                    if v is not None and -120 <= v <= -10 and out["rssi"] is None:
                        out["rssi"] = v
                        break
                if out["rssi"] is not None or out["snr"] is not None:
                    return out

        # (4) 最後手段: 全文找 RSSI / SNR 附近的數字
        m = RSSI_TEXT_RE.search(text)
        if m:
            out["rssi"] = float(m.group(1))
        m = SNR_TEXT_RE.search(text)
        if m:
            out["snr"] = float(m.group(1))
        return out

    @staticmethod
    def _row_to_signal(row, out):
        for k, v in row.items():
            ku, vs = k.upper(), v.strip()
            try:
                if "RSSI" in ku and out["rssi"] is None:
                    mm = re.search(r'-?\d+(?:\.\d+)?', vs)
                    if mm:
                        out["rssi"] = float(mm.group())
                elif "SNR" in ku and out["snr"] is None:
                    mm = re.search(r'-?\d+(?:\.\d+)?', vs)
                    if mm:
                        out["snr"] = float(mm.group())
                elif "MAC" in ku and out["mac"] is None:
                    out["mac"] = vs
                elif ku.startswith("TX") and out["tx_mod"] is None:
                    out["tx_mod"] = vs
                elif ku.startswith("RX") and out["rx_mod"] is None:
                    out["rx_mod"] = vs
            except Exception:
                pass

    @classmethod
    def _walk_json(cls, obj, out, depth=0):
        if depth > 6:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).lower()
                try:
                    if "rssi" in kl and out["rssi"] is None:
                        out["rssi"] = float(v)
                    elif "snr" in kl and out["snr"] is None:
                        out["snr"] = float(v)
                except (TypeError, ValueError):
                    pass
                cls._walk_json(v, out, depth + 1)
        elif isinstance(obj, list):
            for it in obj:
                cls._walk_json(it, out, depth + 1)


# ════════════════════════════════════════════════════════════════
#  Demo 模擬設備 (本地, 免實機; 與 MicrohardRadio 可互換 — LSP)
# ════════════════════════════════════════════════════════════════

class DemoRadio(RadioBase):
    def __init__(self, name, ip, base_rssi=-65.0):
        import math
        self._math = math
        self.name = name
        self.ip = ip
        self._t = 0
        self._base = base_rssi
        self.data_url = "(demo)"
        self.last_error = ""
        self._mode = "Master" if name == "地面端" else "Slave"

    def login(self):
        return True

    def read(self):
        import random
        m = self._math
        self._t += 1
        rssi = self._base + 12 * m.sin(self._t / 25.0) + random.uniform(-2, 2)
        snr = max(2.0, 28 + 8 * m.sin(self._t / 30.0) + random.uniform(-2, 2))
        # 溫度緩慢起伏, 峰值會爬過 75°C 以示範紅色警報
        temp = round(60 + 18 * abs(m.sin(self._t / 45.0)) + random.uniform(-1, 1), 1)
        r = self.empty_result("")
        r.update({
            "rssi": round(rssi, 1), "snr": round(snr, 1),
            "noise": round(-101 + random.uniform(-1, 1), 1),
            "mac": "00:0F:92:DE:M0:0" + self.ip[-1],
            "tx_mod": "QPSK FEC 1/2", "rx_mod": "QPSK FEC 1/2",
            "tx_power": "30 dBm", "frequency": "2330 MHz",
            "bandwidth": "8 MHz", "op_mode": self._mode, "network_id": "AESIL",
            # 網路 + 硬體 (模擬)
            "throughput_mbps": round(random.uniform(20, 55), 1),
            "packet_loss": round(random.uniform(0, 2), 1),
            "temperature_c": temp,
            "voltage_v": round(5.0 + random.uniform(-0.2, 0.2), 2),
            "ok": True, "error": "",
        })
        return r


# ════════════════════════════════════════════════════════════════
#  Telnet 備援 (方案 B): 送 AT+MWSTATUS 取 RSSI
# ════════════════════════════════════════════════════════════════
# 需先在設備 WebUI 開啟 Telnet 服務。port 23 或 20000;
# 指令有些機型是 AT+MWRSSI。

def telnet_get_rssi(ip, port=23, user=USERNAME, pwd=PASSWORD, timeout=5):
    """以 Telnet 送 AT+MWSTATUS 取 RSSI; 失敗回 None。"""
    try:
        import telnetlib  # Python 3.13 起已移除
    except ImportError:
        return _telnet_via_socket(ip, port, user, pwd, timeout)
    try:
        tn = telnetlib.Telnet(ip, port, timeout=timeout)
        tn.read_until(b"login:", timeout)
        tn.write(user.encode() + b"\n")
        tn.read_until(b"Password:", timeout)
        tn.write(pwd.encode() + b"\n")
        time.sleep(1.0)
        tn.write(b"AT+MWSTATUS\n")
        time.sleep(1.2)
        out = tn.read_very_eager().decode("utf-8", "ignore")
        tn.close()
        m = RSSI_TEXT_RE.search(out)
        return float(m.group(1)) if m else None
    except Exception:
        return None


def _telnet_via_socket(ip, port, user, pwd, timeout):
    try:
        s = socket.create_connection((ip, port), timeout=timeout)
        s.settimeout(timeout)
        time.sleep(0.5); s.recv(4096)
        s.sendall(user.encode() + b"\n"); time.sleep(0.5); s.recv(4096)
        s.sendall(pwd.encode() + b"\n");  time.sleep(1.0); s.recv(4096)
        s.sendall(b"AT+MWSTATUS\n"); time.sleep(1.2)
        out = s.recv(8192).decode("utf-8", "ignore")
        s.close()
        m = RSSI_TEXT_RE.search(out)
        return float(m.group(1)) if m else None
    except Exception:
        return None


def _to_float(x):
    try:
        return float(x)
    except (ValueError, TypeError):
        return None
