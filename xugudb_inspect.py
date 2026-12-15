#!/usr/bin/env python3
"""虚谷数据库集群巡检工具入口（文件名刻意避开 inspect.py，避免遮蔽标准库）。"""
import os
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from xginspect.cli import main


def _run() -> int:
    """捕获未预期异常，避免在生产环境直接甩一屏 traceback。

    已处理的错误（连接失败、参数非法、目录不可写）都有明确提示并返回非 0，
    这里兜的是「没预料到」的那类——现场看到堆栈只会以为工具坏了，
    真正有用的信息（异常类型 + 消息）反而被埋在几十行调用栈里。
    """
    try:
        return main()
    except KeyboardInterrupt:
        print("\n已取消")
        return 130
    except SystemExit:
        raise
    except Exception as exc:                      # noqa: BLE001 - 入口兜底
        print(f"未预期的错误：{type(exc).__name__}: {exc}")
        print("请把这条信息连同 output/ 下的执行日志反馈给维护者；"
              "设置 XGI_DEBUG=1 可打印完整调用栈。")
        if os.environ.get("XGI_DEBUG"):
            traceback.print_exc()
        return 3


if __name__ == "__main__":
    # 在创建首个日志或报告前收紧权限，不修改已有文件和目录。
    if os.name == "posix":
        os.umask(0o077)
    sys.exit(_run())
