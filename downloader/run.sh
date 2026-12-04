#!/usr/bin/env bash
# Linux / macOS 启动器：内置依赖，无需 pip install
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "错误: 找不到 $PY，请先安装 Python 3.9+（或设置 PYTHON=/path/to/python3）" >&2
  exit 1
fi
export PYTHONPATH="$DIR/vendor${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONIOENCODING=utf-8
exec "$PY" "$DIR/tg_download.py" "$@"
