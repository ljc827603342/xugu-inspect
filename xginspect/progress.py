"""终端进度板：预列检查项、就地刷新、执行中显示动画。

原来的进度是「完成一项打印一行」，用户看不到还剩哪些、哪一项正在跑。
这里改成先列出全部检查项，执行中的项目显示动画，完成后就地换成耗时。

**只在终端（TTY）下启用**：重定向到文件或用管道时退回逐行输出，
否则日志里会混进一堆 ANSI 控制字符。
"""
from __future__ import annotations

import sys
import threading
import unicodedata
from typing import Dict, List, Optional, TextIO

# 动画帧。用 ASCII 四帧而不是 braille（⠋⠙⠹）：部分终端缺字会显示成方块
FRAMES = ("|", "/", "-", "\\")


def display_width(text: str) -> int:
    """按终端显示宽度算长度：中文等宽字符占 2 列。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


class ProgressBoard:
    """预列检查项的终端进度板。

    items: [(section, title), ...]，按执行顺序排列
    """

    def __init__(self, items: List[tuple], stream: Optional[TextIO] = None,
                 interval: float = 0.12) -> None:
        self.items = [(str(section), str(title)) for section, title in items]
        self.stream = stream if stream is not None else sys.stdout
        self.interval = interval
        self.enabled = bool(getattr(self.stream, "isatty", lambda: False)())
        self._titles = dict(self.items)
        self._order = [section for section, _ in self.items]
        self._done: Dict[str, float] = {}
        self._running: set = set()
        self._lock = threading.Lock()
        self._frame = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._printed = False
        self._title_width = max((display_width(t) for _, t in self.items), default=12)

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> None:
        """打印占位行并启动动画线程。"""
        if not self.enabled or not self.items:
            return
        self._draw(first=True)
        self._thread = threading.Thread(target=self._spin, daemon=True)
        self._thread.start()

    def close(self) -> None:
        """停止动画并做最后一次刷新（把残留的动画帧换成最终状态）。"""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self.enabled and self._printed:
            self._draw()

    def _spin(self) -> None:
        while not self._stop.wait(self.interval):
            with self._lock:
                if not self._running:
                    continue
                self._frame += 1
            self._draw()

    # ------------------------------------------------------------------ 事件
    def update(self, message: str, elapsed: Optional[float] = None,
               section: Optional[str] = None) -> None:
        """进度回调。elapsed 为 None 表示「开始执行」，否则是「已完成」。"""
        if section is None:
            return
        if not self.enabled:
            # 非终端：保持原来的逐行输出，不写控制字符
            if elapsed is not None:
                self.stream.write(f"  · {message}  {elapsed:.2f}s\n")
                self.stream.flush()
            return
        with self._lock:
            if elapsed is None:
                self._running.add(section)
            else:
                self._running.discard(section)
                self._done[section] = elapsed
        self._draw()

    # ------------------------------------------------------------------ 绘制
    def _lines(self) -> List[str]:
        total = len(self.items)
        out: List[str] = []
        for index, (section, title) in enumerate(self.items, 1):
            if section in self._done:
                mark = f"{self._done[section]:.2f}s"
            elif section in self._running:
                mark = FRAMES[self._frame % len(FRAMES)]
            else:
                mark = "·"
            out.append(
                f"  [{index:>2}/{total}] {pad(section, 6)} "
                f"{pad(title, self._title_width)}  {mark:>7}"
            )
        return out

    def _draw(self, first: bool = False) -> None:
        if not self.enabled:
            return
        with self._lock:
            lines = self._lines()
        buffer: List[str] = []
        if self._printed and not first:
            # 光标在最后一行的下一行，上移 len(lines) 回到第一行
            buffer.append(f"\033[{len(lines)}A")
        for line in lines:
            # 2K 清整行，避免上一次的残留（比如 "8.19s" 比 "|" 长）
            buffer.append("\033[2K" + line + "\n")
        try:
            self.stream.write("".join(buffer))
            self.stream.flush()
        except (OSError, ValueError):
            self.enabled = False
            return
        self._printed = True
