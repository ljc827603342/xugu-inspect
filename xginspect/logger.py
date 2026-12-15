"""执行日志：记录每条语句的执行情况与判定依据。

默认开启（无需参数），写到报告同目录的 `inspect-<时间>.log`。
出问题时这份日志是唯一能回溯「SQL 是否执行、返回多少、解析成什么、为什么这么判」的依据。
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional


class RunLogger:
    """轻量执行日志。不依赖 logging 模块，避免与第三方 handler 冲突。"""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else None
        self._handle = None
        self._lock = threading.Lock()      # 并发采集时多线程写同一文件
        self.started = time.monotonic()
        if self.path:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._handle = self.path.open("w", encoding="utf-8")
                # 执行日志含 SQL 与原始输出，可能带业务数据，别让同机其他账号读到
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
            except OSError:
                self._handle = None

    @property
    def enabled(self) -> bool:
        return self._handle is not None

    def _write(self, level: str, message: str) -> None:
        if not self._handle:
            return
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        elapsed = time.monotonic() - self.started
        with self._lock:
            try:
                self._handle.write(f"{stamp} [{level:<5}] +{elapsed:7.2f}s {message}\n")
                self._handle.flush()
            except OSError:
                self._handle = None

    # ---- 对外接口 ----
    def info(self, message: str) -> None:
        self._write("INFO", message)

    def warn(self, message: str) -> None:
        self._write("WARN", message)

    def error(self, message: str) -> None:
        self._write("ERROR", message)

    def section(self, section: str, title: str) -> None:
        self._write("SEC", f"{section} {title} 开始")

    def sql(self, section: str, label: str, sql: str, elapsed: float,
            size: int, outcome: str) -> None:
        """记录一条语句：耗时、字节数、解析结果或错误。"""
        head = " ".join(sql.split())[:80]
        self._write("SQL", f"{section}.{label or '-'} {head} | {elapsed:.2f}s "
                           f"| {size}B | {outcome}")

    def judge(self, section: str, title: str, status: str, analysis: str) -> None:
        brief = " ".join(analysis.split())[:160]
        self._write("JUDGE", f"{section} {title} → {status} | {brief}")

    def close(self) -> None:
        if self._handle:
            total = time.monotonic() - self.started
            self._write("DONE", f"巡检结束，总耗时 {total:.1f}s")
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None


class NullLogger(RunLogger):
    """不落盘的空实现，供测试与 demo 使用。"""

    def __init__(self):  # noqa: D107
        super().__init__(None)
