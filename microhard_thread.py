#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
microhard_thread — QThread 安全退場 (共用單一來源)
================================================================
問題: w.wait(N) 逾時後若直接丟掉 worker 參考, 底層 QThread 仍在跑 (HTTP/ping/
子行程無法即時中斷) → 物件被回收時崩潰 "QThread: Destroyed while running";
或晚到的訊號回呼到已銷毀的視窗。

對策: 要求停止 → 斷開所有訊號(不再回呼 UI) → 等待; 逾時仍在跑就移交模組層級
清單續命, 結束後自清。app.exec() 結束後 join_pending_threads() 再收尾。

刻意不依賴任何前端模組 → microhard_qt 與 microhard_spectrum 共用 (DRY), 不循環匯入。
"""

# 已要求停止但尚未結束的執行緒 (撐住強參考, 避免 GC 在執行中銷毀 QThread)
PENDING_THREADS = []


def retire_thread(worker, wait_ms=2500):
    if worker is None:
        return
    try:
        worker.stop()                      # 有 stop() 的盡早收掉 (含 terminate 子行程)
    except Exception:
        pass
    try:
        # 只在「還在跑」時斷訊號 (防晚到回呼); 已結束的不會再 emit, 跳過可免
        # Qt 對已銷毀訊號的 wildcard disconnect 警告。
        if not worker.isFinished():
            worker.disconnect()
    except Exception:
        pass
    if not worker.wait(wait_ms):           # 仍在跑 → 撐住強參考, 結束後自清
        PENDING_THREADS.append(worker)
        worker.finished.connect(
            lambda: PENDING_THREADS.remove(worker)
            if worker in PENDING_THREADS else None)


def join_pending_threads(wait_ms=10000):
    """app 結束前收尾: 等續命中的執行緒真正結束 (避免關閉時崩潰)。

    只移除「確實已結束」的; 萬一還有阻塞中的, 寧可保留強參考 (續命) 也不丟掉
    執行中的 QThread → 不會觸發 'Destroyed while thread is still running'。
    """
    for w in list(PENDING_THREADS):
        try:
            w.stop()                       # 再次請求停止 (含 terminate 子行程)
        except Exception:
            pass
    for w in list(PENDING_THREADS):
        try:
            if w.wait(wait_ms) or w.isFinished():
                PENDING_THREADS.remove(w)
        except Exception:
            pass
