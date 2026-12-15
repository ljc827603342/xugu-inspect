#!/usr/bin/env bash
# 虚谷数据库巡检工具启动脚本：
# 1) 给内置 xgconsole 补齐可执行权限（压缩包来自 Windows 打包，权限位可能丢失）；
# 2) 检查 python3；
# 3) 交给 inspect.py。
set -u

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR" || exit 1

for arch in x86_64 aarch64; do
  bin="$APP_DIR/vendor/xgconsole/$arch/xgconsole"
  [ -f "$bin" ] && chmod 755 "$bin" 2>/dev/null
done
chmod 644 "$APP_DIR/assets/report_skeleton.docx" 2>/dev/null

if command -v python3 >/dev/null 2>&1; then
  PY=python3
elif command -v python >/dev/null 2>&1; then
  PY=python
else
  echo "未找到 python3，请先安装（仅需 Python 3.7+ 标准库，无需额外依赖）。" >&2
  exit 1
fi

exec "$PY" "$APP_DIR/xugudb_inspect.py" "$@"
