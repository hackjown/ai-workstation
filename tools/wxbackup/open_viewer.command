#!/bin/bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

if [ -x "$REPO_ROOT/.venv/bin/python" ]; then
  PY="$REPO_ROOT/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  echo "未找到 python3，请先安装 Python 3.9+。"
  read -r -p "按回车键退出…"
  exit 1
fi

if ! "$PY" -c "import cryptography" >/dev/null 2>&1; then
  echo "缺少 cryptography 依赖，正在尝试安装（或手动执行：$PY -m pip install cryptography）…"
  "$PY" -m pip install --user cryptography || {
    echo "安装失败，请手动执行：$PY -m pip install cryptography"
    read -r -p "按回车键退出…"
    exit 1
  }
fi

exec "$PY" "$SCRIPT_DIR/viewer.py" "$@"
