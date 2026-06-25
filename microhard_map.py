#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
microhard_map — 網路地圖前端 (LinkScope「網路地圖」分頁)
================================================================
仿 Microhard RadioNetworkEditor 的網路地圖, 但接你自己的後端與深色風格:
  - 衛星/混合底圖 (Google 衛星 / Esri 影像 / OSM) — 內嵌 Leaflet (QWebEngineView)
  - 每個節點一個 pin (顏色由前端決定), 加訊號覆蓋圈
  - 兩節點之間畫鏈路線, 顏色隨即時 RSSI 分級變化
  - pin 彈出框: 經緯度 / RSSI / SNR / 對端距離 (與側欄、折線圖同一份資料)

座標來源 (PositionWorker — 與 core 的 RadioBase 同樣是「可替換的抽象」, OCP):
  - FixedPosition    : 固定座標 (定點)
  - DemoMover        : 本地模擬 — 讓節點繞著中心飛, 免實機即可看到 pin 移動
  - NmeaSerialWorker : 串口 NMEA ($GxGGA/$GxRMC) — USB GPS / 飛控 GPS 轉出
  - UdpJsonWorker    : UDP 收 {"lat":..,"lon":..} — 飛控/地面站轉送的通用管道
  - WinLocationWorker: Windows 定位服務 (筆電內建 GPS/WiFi/IP, 需 winsdk + 位置權限)
  (若你的天空端 GPS 來自 MAVLink, 寫一個 MavlinkWorker(PositionWorker), 並在
   _POSITION_BUILDERS 註冊一行 type→建構式 即可 — 其餘程式不動。)

設計分工 (沿用專案慣例): 顏色/文案決定權在前端 (qt) → MapView 只負責「畫」,
顏色與彈出框 HTML 由呼叫端帶入; MapView 不自行決定分級顏色 (DRY/SRP)。

相依: PyQt6-WebEngine (必要), pyserial (僅 NMEA 串口需要; 缺了其他來源照跑)。
"""

import json
import math
import socket
import time

from PyQt6 import QtWidgets
from PyQt6.QtCore import QThread, QUrl, pyqtSignal

import microhard_theme as T

_WEBENGINE_ERR = ""
try:
    from PyQt6.QtWebEngineWidgets import QWebEngineView
    HAVE_WEBENGINE = True
except Exception as _e:        # 沒裝 PyQt6-WebEngine → 分頁顯示提示, 不讓整支程式掛掉
    QWebEngineView = None
    HAVE_WEBENGINE = False
    _WEBENGINE_ERR = str(_e)


# ════════════════════════════════════════════════════════════════
#  工具
# ════════════════════════════════════════════════════════════════

def haversine_km(a, b):
    """兩座標 (lat, lon) 的大圓距離 (km)。任一為 None → 回 None。"""
    if not a or not b or a[0] is None or b[0] is None:
        return None
    R = 6371.0088
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    dphi, dl = lat2 - lat1, lon2 - lon1
    h = (math.sin(dphi / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin(dl / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(h))


# ════════════════════════════════════════════════════════════════
#  座標來源 (PositionWorker 抽象 + 四個實作) — 皆為 QThread (與 RadioWorker 一致)
# ════════════════════════════════════════════════════════════════

class PositionWorker(QThread):
    """每個會動的節點配一個。emit (name, lat, lon)。stop() 可中斷。"""
    position = pyqtSignal(str, float, float)
    status   = pyqtSignal(str, str)          # (name, 訊息) — 給 Log 用

    def __init__(self, name):
        super().__init__()
        self.name = name
        self._run = True

    def stop(self):
        self._run = False


class FixedPosition(PositionWorker):
    """固定座標: 啟動時送一次就好 (地面端等定點)。"""
    def __init__(self, name, lat, lon):
        super().__init__(name)
        self.lat, self.lon = lat, lon

    def run(self):
        if self.lat is not None and self.lon is not None:
            self.position.emit(self.name, float(self.lat), float(self.lon))


class DemoMover(PositionWorker):
    """本地模擬: 讓節點以 center 為圓心繞圈 (免實機看 pin 移動)。"""
    def __init__(self, name, center_lat, center_lon,
                 radius_km=1.2, period_s=90.0, interval=1.0):
        super().__init__(name)
        self.clat, self.clon = center_lat, center_lon
        self.radius_km = radius_km
        self.period = max(5.0, period_s)
        self.interval = interval

    def run(self):
        self.status.emit(self.name, "Demo GPS 模擬中")
        t0 = time.time()
        kmlat = 111.32
        kmlon = 111.32 * max(0.05, math.cos(math.radians(self.clat)))
        while self._run:
            theta = 2 * math.pi * ((time.time() - t0) % self.period) / self.period
            lat = self.clat + (self.radius_km / kmlat) * math.sin(theta)
            lon = self.clon + (self.radius_km / kmlon) * math.cos(theta)
            self.position.emit(self.name, lat, lon)
            slept = 0.0
            while self._run and slept < self.interval:
                time.sleep(0.05)
                slept += 0.05


class NmeaSerialWorker(PositionWorker):
    """串口 NMEA GPS: 解析 $GxGGA / $GxRMC 取經緯度 (一般外接 / 飛控 GPS 轉出)。"""
    def __init__(self, name, port, baud=9600, interval=1.0):
        super().__init__(name)
        self.port, self.baud, self.interval = port, baud, interval

    def run(self):
        try:
            import serial
        except ImportError:
            self.status.emit(self.name, "缺 pyserial (pip install pyserial)")
            return
        try:
            ser = serial.Serial(self.port, self.baud, timeout=1)
        except Exception as e:
            self.status.emit(self.name, f"GPS 串口開啟失敗 {self.port}: {e}")
            return
        self.status.emit(self.name, f"GPS 串口 {self.port}@{self.baud}")
        last = 0.0
        try:
            while self._run:
                try:
                    line = ser.readline().decode("ascii", "ignore").strip()
                except Exception:
                    continue
                ll = parse_nmea(line)
                if ll and time.time() - last >= self.interval:
                    last = time.time()
                    self.position.emit(self.name, ll[0], ll[1])
        finally:
            try:
                ser.close()
            except Exception:
                pass


class UdpJsonWorker(PositionWorker):
    """UDP 收座標: 每個封包是 JSON {"lat":..,"lon":..} (飛控/地面站轉送通用管道)。"""
    def __init__(self, name, host="0.0.0.0", port=14650):
        super().__init__(name)
        self.host, self.port = host, port

    def run(self):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.host, self.port))
            sock.settimeout(1.0)
        except Exception as e:
            self.status.emit(self.name, f"GPS UDP 綁定失敗 {self.port}: {e}")
            return
        self.status.emit(self.name, f"GPS UDP 監聽 :{self.port}")
        try:
            while self._run:
                try:
                    data, _ = sock.recvfrom(2048)
                except socket.timeout:
                    continue
                except Exception:
                    continue
                try:
                    d = json.loads(data.decode("utf-8", "ignore"))
                    lat = float(d.get("lat"))
                    lon = float(d.get("lon"))
                except (ValueError, TypeError, AttributeError):
                    continue
                self.position.emit(self.name, lat, lon)
        finally:
            try:
                sock.close()
            except Exception:
                pass


class WinLocationWorker(PositionWorker):
    """Windows 定位服務 (筆電內建 GPS / WiFi / IP) — 經 winsdk 取經緯度。

    需求: pip install winsdk; 並在「設定 → 隱私權與安全性 → 位置」開啟定位、
    且允許桌面 App 存取。無 GPS 硬體時 Windows 會以 WiFi/IP 粗估 (誤差較大)。
    """
    def __init__(self, name, interval=5.0):
        super().__init__(name)
        self.interval = interval

    def run(self):
        try:
            import asyncio
            import winsdk.windows.devices.geolocation as geo
        except ImportError:
            self.status.emit(self.name, "缺 winsdk: 請 pip install winsdk")
            return
        announced = False
        while self._run:
            try:
                lat, lon = asyncio.run(self._read(geo))
                self.position.emit(self.name, lat, lon)
                if not announced:
                    self.status.emit(self.name, "Windows 定位中")
                    announced = True
            except PermissionError:
                self.status.emit(self.name,
                                 "定位被拒: 請至 設定→隱私→位置 開啟並允許桌面 App")
                return
            except Exception as e:
                self.status.emit(self.name, f"Windows 定位失敗: {e}")
            slept = 0.0
            while self._run and slept < self.interval:
                time.sleep(0.05)
                slept += 0.05

    async def _read(self, geo):
        access = await geo.Geolocator.request_access_async()
        if access != geo.GeolocationAccessStatus.ALLOWED:
            raise PermissionError("location access not allowed")
        pos = await geo.Geolocator().get_geoposition_async()
        p = pos.coordinate.point.position
        return (float(p.latitude), float(p.longitude))


def parse_nmea(line):
    """解析一行 NMEA, 回 (lat, lon) 或 None。支援 $GxGGA / $GxRMC。"""
    if not line or not line.startswith("$"):
        return None
    f = line.split("*")[0].split(",")
    typ = f[0][3:] if len(f[0]) >= 6 else ""
    try:
        if typ == "GGA" and len(f) >= 7 and f[6] not in ("", "0"):
            return (_dm(f[2], f[3]), _dm(f[4], f[5]))
        if typ == "RMC" and len(f) >= 7 and f[2] == "A":
            return (_dm(f[3], f[4]), _dm(f[5], f[6]))
    except (ValueError, IndexError):
        return None
    return None


def _dm(val, hemi):
    """NMEA ddmm.mmmm + 半球 → 十進位度。"""
    if not val:
        raise ValueError
    dot = val.index(".")
    deg = float(val[:dot - 2])
    minutes = float(val[dot - 2:])
    dec = deg + minutes / 60.0
    return -dec if hemi in ("S", "W") else dec


# type → 建構式 註冊表 (新增來源: 寫一個 PositionWorker 子類, 在此加一行即可 — OCP)
_POSITION_BUILDERS = {
    "demo":     lambda name, c, center: (
        DemoMover(name, center[0], center[1],
                  radius_km=c.get("radius_km", 1.2),
                  period_s=c.get("period_s", 90.0)) if center else None),
    "nmea":     lambda name, c, center: NmeaSerialWorker(
        name, c.get("port", "COM3"), baud=c.get("baud", 9600)),
    "udp_json": lambda name, c, center: UdpJsonWorker(
        name, c.get("host", "0.0.0.0"), port=c.get("port", 14650)),
    "fixed":    lambda name, c, center: FixedPosition(
        name, c.get("lat"), c.get("lon")),
    "win_location": lambda name, c, center: WinLocationWorker(
        name, interval=c.get("interval", 5.0)),
}


def make_position_worker(name, gps_cfg, center=None):
    """依 config 的 gps 區塊建一個 PositionWorker; 無設定/未知 type 回 None。

    gps_cfg 形如:
      {"type": "demo"}                                  # 繞 center 飛
      {"type": "demo", "radius_km": 2, "period_s": 60}
      {"type": "nmea", "port": "COM5", "baud": 9600}
      {"type": "udp_json", "port": 14650}
      {"type": "fixed", "lat": .., "lon": ..}
      {"type": "win_location"}                          # 電腦/筆電 Windows 定位
    新增來源: 寫一個 PositionWorker 子類, 並在 _POSITION_BUILDERS 註冊一行 type→建構式。
    """
    if not gps_cfg:
        return None
    builder = _POSITION_BUILDERS.get((gps_cfg.get("type") or "").lower())
    return builder(name, gps_cfg, center) if builder else None


# ════════════════════════════════════════════════════════════════
#  內嵌地圖 HTML (Leaflet) — 全靜態; 設定於載入後由 Python 注入 (避免大括號衝突)
# ════════════════════════════════════════════════════════════════

_MAP_HTML_TMPL = """<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
  html,body,#map{height:100%;margin:0;background:@BG@;}
  .leaflet-container{background:@BG@;font-family:'Microsoft JhengHei',sans-serif;}
  .ls-pin{display:flex;align-items:center;justify-content:center;border-radius:50%;
          background:@SURF@;font-weight:600;}
  .leaflet-popup-content-wrapper,.leaflet-popup-tip{background:@SURF@;color:@TXT@;
          border:1px solid @BORD@;}
  .leaflet-popup-content{margin:8px 11px;font-size:12px;line-height:1.5;}
  .ls-mono{font-family:'Consolas','Microsoft JhengHei';}
  .ls-link-lbl{background:@APP@;color:@TXT2@;border:1px solid @BORD@;
          border-radius:10px;padding:1px 7px;font-size:11px;
          font-family:'Consolas',monospace;}
  .leaflet-bar a{background:@SURF@;color:@TXT2@;border-bottom:1px solid @BORD@;}
  .leaflet-bar a:hover{background:@HOV@;}
  .leaflet-control-layers{background:@SURF@;color:@TXT@;border:1px solid @BORD@;}
  #msg{position:absolute;top:10px;left:50%;transform:translateX(-50%);z-index:1000;
       background:@SURF@;color:@TXT@;border:1px solid @BORD@;border-radius:6px;
       padding:7px 12px;font-family:sans-serif;font-size:12px;display:none;}
</style>
</head><body>
<div id="map"></div>
<div id="msg"></div>
<script>
(function(){
  var map=null, layers={}, nodes={}, links={}, tileWarned=false;
  function onTileErr(){
    if(tileWarned) return; tileWarned=true;
    if(window.mapApi) window.mapApi.msg('圖磚載入失敗 — 檢查網路, 或右上角切換圖層');
  }
  function mkLayer(kind){
    if(kind==='google_satellite')
      return L.tileLayer('https://mt{s}.google.com/vt/lyrs=s&x={x}&y={y}&z={z}',
        {subdomains:['0','1','2','3'],maxZoom:21,attribution:'\\u00a9 Google'});
    if(kind==='google_hybrid')
      return L.tileLayer('https://mt{s}.google.com/vt/lyrs=y&x={x}&y={y}&z={z}',
        {subdomains:['0','1','2','3'],maxZoom:21,attribution:'\\u00a9 Google'});
    if(kind==='esri_satellite')
      return L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
        {maxZoom:19,attribution:'\\u00a9 Esri'});
    return L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',
        {maxZoom:19,attribution:'\\u00a9 OpenStreetMap'});
  }
  function icon(letter,color){
    return L.divIcon({className:'',iconSize:[30,30],iconAnchor:[15,15],
      html:'<div class="ls-pin" style="width:30px;height:30px;border:2.5px solid '
        +color+';color:'+color+';font-size:14px;box-shadow:0 0 0 2px rgba(0,0,0,0.5)">'
        +letter+'</div>'});
  }
  window.mapApi = {
    init:function(cfg){
      if(typeof L==='undefined'){ this.msg('地圖元件未載入 (離線?) — 無法連到 Leaflet CDN'); return; }
      if(map) return;
      map=L.map('map',{zoomControl:true}).setView(cfg.center,cfg.zoom||15);
      var defs={'Google \\u885b\\u661f':'google_satellite',
                'Google \\u6df7\\u5408':'google_hybrid',
                'Esri \\u885b\\u661f\\u5f71\\u50cf':'esri_satellite',
                'OpenStreetMap':'osm'};
      var base={};
      for(var lbl in defs){ var ly=mkLayer(defs[lbl]); ly.on('tileerror',onTileErr);
                            layers[defs[lbl]]=ly; base[lbl]=ly; }
      (layers[cfg.tiles]||layers['google_satellite']).addTo(map);
      L.control.layers(base).addTo(map);
    },
    applyNode:function(p){
      if(!map) return;
      var n=nodes[p.name]||(nodes[p.name]={});
      if(p.lat!=null && p.lon!=null){ n.lat=p.lat; n.lon=p.lon; }
      n.color=p.color; n.letter=p.letter;
      if(n.lat!=null && n.lon!=null){
        var ll=[n.lat,n.lon];
        if(!n.marker){ n.marker=L.marker(ll,{icon:icon(p.letter,p.color)}).addTo(map); }
        else { n.marker.setLatLng(ll); n.marker.setIcon(icon(p.letter,p.color)); }
        if(p.rangeM>0){
          var st={radius:p.rangeM,color:p.color,weight:1.5,opacity:0.45,
                  fillColor:p.color,fillOpacity:0.07,dashArray:'6 5'};
          if(!n.circle){ n.circle=L.circle(ll,st).addTo(map); }
          else { n.circle.setLatLng(ll); n.circle.setRadius(p.rangeM);
                 n.circle.setStyle(st); }
        }
        if(p.popup){ n.marker.bindPopup('<div class="ls-mono">'+p.popup+'</div>'); }
      }
    },
    applyLink:function(p){
      if(!map) return;
      var a=nodes[p.a], b=nodes[p.b];
      if(!a||!b||a.lat==null||b.lat==null){ return; }
      var pts=[[a.lat,a.lon],[b.lat,b.lon]];
      if(!links[p.id]){ links[p.id]=L.polyline(pts,{color:p.color,weight:3,opacity:0.9}).addTo(map); }
      else { links[p.id].setLatLngs(pts); links[p.id].setStyle({color:p.color}); }
      if(p.label){ links[p.id].bindTooltip(p.label,{permanent:true,direction:'center',className:'ls-link-lbl'}); }
    },
    fitAll:function(){
      if(!map) return;
      var pts=[]; for(var k in nodes){ if(nodes[k].lat!=null) pts.push([nodes[k].lat,nodes[k].lon]); }
      if(pts.length===1){ map.setView(pts[0]); }
      else if(pts.length>1){ map.fitBounds(pts,{padding:[70,70]}); }
    },
    msg:function(t){ var m=document.getElementById('msg');
      if(!t){m.style.display='none';return;} m.textContent=t; m.style.display='block'; }
  };
})();
</script>
</body></html>
"""

# 由共用調色盤注入 CSS 顏色 (HTML 內只放佔位 token; 切換深色/淺色時重建 _MAP_HTML)
_MAP_HTML = ""


def apply_palette():
    """依當前 theme 模式重建內嵌地圖 HTML 的配色。新建的 MapView 會用到當前值。"""
    global _MAP_HTML
    p = T.palette()
    _MAP_HTML = (_MAP_HTML_TMPL
                 .replace("@BG@", p["BG_SUNKEN"])
                 .replace("@SURF@", p["SURFACE"])
                 .replace("@BORD@", p["BORDER_DEFAULT"])
                 .replace("@TXT2@", p["TEXT_SECONDARY"])
                 .replace("@TXT@", p["TEXT_PRIMARY"])
                 .replace("@APP@", p["BG_APP"])
                 .replace("@HOV@", p["SURFACE_HOVER"]))


apply_palette()


# ════════════════════════════════════════════════════════════════
#  MapView — 純渲染元件 (狀態存在 Python, 每次推完整 payload 給 JS, 重載也能還原)
# ════════════════════════════════════════════════════════════════

class MapView(QtWidgets.QWidget):
    """內嵌 Leaflet 地圖。MapView 不決定顏色/文案 — 由 qt 帶入 (沿用專案分工)。"""

    def __init__(self, map_cfg, parent=None):
        super().__init__(parent)
        self._cfg = {"tiles": map_cfg.get("tiles", "google_satellite"),
                     "center": map_cfg.get("default_center", [23.70583, 120.43012]),
                     "zoom": map_cfg.get("default_zoom", 15)}
        self._ready = False
        self._queue = []
        self._nodes = {}    # name -> payload dict (lat/lon/color/letter/rangeM/popup)
        self._links = {}    # id -> payload dict

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)

        if not HAVE_WEBENGINE:
            tip = QtWidgets.QLabel(
                "地圖需要 PyQt6-WebEngine。\n請執行: pip install PyQt6-WebEngine\n"
                f"({_WEBENGINE_ERR})")
            tip.setStyleSheet("color:#AEB9C4; padding:24px; font-size:14px;")
            lay.addWidget(tip)
            self.view = None
            return

        self.view = QWebEngineView(self)
        self.view.loadFinished.connect(self._on_loaded)
        self.view.setHtml(_MAP_HTML, QUrl("https://linkscope.local/"))
        lay.addWidget(self.view)

    # ---------- 與 JS 溝通 ----------
    def _js(self, code):
        if not self.view:
            return
        if self._ready:
            self.view.page().runJavaScript(code)
        else:
            self._queue.append(code)

    def _on_loaded(self, ok):
        if not ok or not self.view:
            return
        self._ready = True
        self._js(f"window.mapApi.init({json.dumps(self._cfg)})")
        # 還原 (重載/切回分頁後) 已知節點與鏈路
        for p in self._nodes.values():
            self._js(f"window.mapApi.applyNode({json.dumps(p)})")
        for p in self._links.values():
            self._js(f"window.mapApi.applyLink({json.dumps(p)})")
        self.fit_all()
        for code in self._queue:
            self.view.page().runJavaScript(code)
        self._queue = []
        # 離線偵測: Leaflet CDN 是否真的載入 (loadFinished 不反映子資源失敗)
        self.view.page().runJavaScript("typeof L", self._check_leaflet)

    def _check_leaflet(self, t):
        if t == "undefined":
            self.message("地圖元件載入失敗（離線？）— 無法連到 Leaflet CDN")

    # ---------- 對外 API (qt 呼叫) ----------
    def add_node(self, name, role, color, letter, lat, lon, range_km):
        self._nodes[name] = {
            "name": name, "role": role, "color": color, "letter": letter,
            "lat": lat, "lon": lon, "rangeM": float(range_km or 0) * 1000.0,
            "popup": None}
        self._js(f"window.mapApi.applyNode({json.dumps(self._nodes[name])})")

    def update_node(self, name, lat=None, lon=None, color=None,
                    letter=None, range_km=None, popup=None):
        n = self._nodes.get(name)
        if n is None:
            return
        if lat is not None:
            n["lat"], n["lon"] = lat, lon
        if color is not None:
            n["color"] = color
        if letter is not None:
            n["letter"] = letter
        if range_km is not None:
            n["rangeM"] = float(range_km) * 1000.0
        if popup is not None:
            n["popup"] = popup
        self._js(f"window.mapApi.applyNode({json.dumps(n)})")

    def position(self, name):
        n = self._nodes.get(name)
        if n and n.get("lat") is not None:
            return (n["lat"], n["lon"])
        return None

    def set_link(self, link_id, a, b, color, label=None):
        self._links[link_id] = {"id": link_id, "a": a, "b": b,
                                "color": color, "label": label}
        self._js(f"window.mapApi.applyLink({json.dumps(self._links[link_id])})")

    def fit_all(self):
        self._js("window.mapApi.fitAll()")

    def message(self, text):
        self._js(f"window.mapApi.msg({json.dumps(text or '')})")
