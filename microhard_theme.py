#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
microhard_theme — LinkScope 共用調色盤 + 深色/淺色切換 (單一來源)
================================================================
色票集中在這裡, 供 microhard_qt 的 TOK、microhard_spectrum 的 C_*、microhard_map
的內嵌 HTML 共用, 避免重複 (DRY)。並支援深色/淺色兩套盤即時切換:
  - palette()        回傳當前模式的色票 dict
  - set_mode("light"/"dark")  切換 (並更新模組層級常數, 讓直接引用也反映當前模式)

刻意「不依賴」任何前端模組 (純資料), 三方都能匯入而不會循環匯入。
切換流程見 microhard_qt.MainWindow.apply_theme (重建中央畫面以確保全部重新上色)。
"""

# 深色盤 (預設) — 深炭灰儀表台
DARK = {
    "BG_APP": "#0E1116", "BG_SUNKEN": "#0A0D11", "SURFACE": "#161B22",
    "SURFACE_RAISED": "#1C232B", "SURFACE_HOVER": "#222B35",
    "BORDER_SUBTLE": "#222A33", "BORDER_DEFAULT": "#2E3845",
    "TEXT_PRIMARY": "#E6EDF3", "TEXT_SECONDARY": "#AEB9C4",
    "TEXT_MUTED": "#7A8693", "TEXT_FAINT": "#566069",
    "ACCENT": "#3DA9FC", "ACCENT_HOVER": "#5AB6FD", "ACCENT_INK": "#06131F",
    "GROUND": "#4DA3FF", "SKY": "#54D278",
    "G_EXCELLENT": "#36D399", "G_GOOD": "#2DBBD6", "G_FAIR": "#E8B23E",
    "G_POOR": "#D072C4", "G_TERRIBLE": "#F2555A", "G_NONE": "#7A8693",
    "TH_SENS": "#E8923E", "TH_LOSS": "#F2555A",
}

# 淺色盤 — 白底深字 (對比加深, 在白底上仍清楚)
LIGHT = {
    "BG_APP": "#EEF1F5", "BG_SUNKEN": "#FFFFFF", "SURFACE": "#FFFFFF",
    "SURFACE_RAISED": "#F1F4F8", "SURFACE_HOVER": "#E4E9F0",
    "BORDER_SUBTLE": "#DCE2EA", "BORDER_DEFAULT": "#C3CCD7",
    "TEXT_PRIMARY": "#16202B", "TEXT_SECONDARY": "#43505E",
    "TEXT_MUTED": "#6B7682", "TEXT_FAINT": "#98A2AD",
    "ACCENT": "#1E78D6", "ACCENT_HOVER": "#1768C0", "ACCENT_INK": "#FFFFFF",
    "GROUND": "#1E78D6", "SKY": "#1E9E59",
    "G_EXCELLENT": "#1E9E59", "G_GOOD": "#1290AC", "G_FAIR": "#B07714",
    "G_POOR": "#9C4392", "G_TERRIBLE": "#CE363B", "G_NONE": "#6B7682",
    "TH_SENS": "#B07714", "TH_LOSS": "#CE363B",
}

_MODE = "dark"


def mode():
    return _MODE


def palette():
    """回傳當前模式的色票 (複本)。"""
    return dict(LIGHT if _MODE == "light" else DARK)


def set_mode(m):
    """切換模式並更新本模組的常數 (T.BG_APP 等), 讓直接引用也反映當前模式。"""
    global _MODE
    _MODE = "light" if str(m).lower() == "light" else "dark"
    globals().update(palette())
    return _MODE


# 模組層級常數 (= 當前模式; 初始為深色) — 供直接 import 使用
globals().update(DARK)
