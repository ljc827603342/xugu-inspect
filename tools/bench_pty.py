"""测量 xgcli 逐行 PTY 写入的固定开销（不连数据库）。

用一个行为仿真的假控制台：打印横幅、逐行回显、遇到以 ; 结尾的行才执行
并打印 "Use time:"。然后分别用 5 / 22 / 47 行的 payload 跑一遍，
看总耗时里有多少是「每行 120ms 静默等待」贡献的。
"""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xginspect.xgcli import XgConsole  # noqa: E402

FAKE = r'''
import sys, time
sys.stdout.write("Fake Console GA\n")
sys.stdout.flush()
buf = []
while True:
    line = sys.stdin.readline()
    if not line:
        break
    line = line.rstrip("\n")
    sys.stdout.write(line + "\n")
    sys.stdout.flush()
    buf.append(line)
    if line.strip().endswith(";"):
        time.sleep(0.02)                      # 假装 SQL 执行 20ms
        sys.stdout.write("Use time: 20ms\n")
        sys.stdout.flush()
        buf = []
'''


def make_console(tmp: Path) -> XgConsole:
    script = tmp / "fake_console.py"
    script.write_text(FAKE, encoding="utf-8", newline="\n")
    shim = tmp / "xgconsole"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}"\n',
                    encoding="utf-8", newline="\n")
    shim.chmod(0o755)
    # 绕过 __init__（它会去找 vendor/xgconsole），只准备 _run_pty 用到的属性
    console = object.__new__(XgConsole)
    console.app_dir = tmp
    console.path = shim
    console.password = "x"
    return console


def payload(lines: int) -> str:
    body = [f"select col_{i} from t_{i}" for i in range(lines - 1)]
    body.append("select 1;")
    return "\n".join(body)


def main() -> int:
    if os.name != "posix":
        print("本脚本依赖 pty 模块，只能在 Linux / macOS 上运行（现场机器上跑）。")
        print("在 Windows 上请用代码推导：每行 write 后 pump(idle=0.12)，")
        print("pump 只在输出静默 120ms 后才返回，所以每行硬开销 120ms。")
        return 0

    tmp = Path(__file__).resolve().parent / "_bench"
    tmp.mkdir(exist_ok=True)
    console = make_console(tmp)

    print(f"{'行数':>4} {'总耗时':>9} {'纯等待(120ms/行)':>18} {'实际其他':>10}")
    for n in (5, 22, 47):
        started = time.monotonic()
        code, text = console._run_pty(
            [str(tmp / "xgconsole")], payload(n), 120)
        elapsed = time.monotonic() - started
        wait = n * 0.12
        print(f"{n:>4} {elapsed:>8.2f}s {wait:>17.2f}s {elapsed - wait:>9.2f}s"
              f"   (rc={code}, 有结果={'Use time:' in text})")

    print("\n结论：每行 120ms 是硬开销，与 SQL 快慢无关。")
    print("      巡检共 195 行多行 SQL → 仅这一项就约 23.4s，且被 _PTY_LOCK 串行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
