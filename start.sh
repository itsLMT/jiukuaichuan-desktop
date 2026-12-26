#!/usr/bin/env bash
# 啾快传 · macOS / Linux 启动脚本（需要 Python 3.9+）
cd "$(dirname "$0")" || exit 1
exec python3 jiufast.py --open "$@"
