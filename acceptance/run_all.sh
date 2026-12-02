#!/usr/bin/env bash
# 一键复跑 netbond 失败重试分叉验收全套。
set -u
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${NETBOND_PYTHON:-python3}"
exec "$PY" "$SCRIPT_DIR/run_all.py" "$@"
