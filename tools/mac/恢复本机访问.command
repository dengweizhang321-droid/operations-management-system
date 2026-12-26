#!/usr/bin/env bash
set -euo pipefail

# TERUISI 3000 本机访问应急恢复双击脚本。
# 只把 TERUISI_PROXY_HEADER_GUARD 设为 off 并重启前端服务（3000 Worker），不改代码、不重新发布。

SOURCE="${BASH_SOURCE[0]}"
while [[ -L "$SOURCE" ]]; do
  LINK_DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  [[ "$SOURCE" != /* ]] && SOURCE="$LINK_DIR/$SOURCE"
done
SCRIPT_DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
REPO="${TERUISI_MAC_APP_ROOT:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
HELPER="$REPO/tools/mac/stack/recover_local_access.py"
VENV_PY="$REPO/.runtime/mac-pg-runtime/venv/bin/python"

if [[ -x "$VENV_PY" ]]; then
  PYTHON_BIN="$VENV_PY"
else
  PYTHON_BIN="/usr/bin/python3"
fi

status=0
"$PYTHON_BIN" -B "$HELPER" "$@" || status=$?

if [[ $# -eq 0 && -t 0 ]]; then
  read -r -p "按回车键关闭此窗口..." _ || true
fi

exit "$status"
