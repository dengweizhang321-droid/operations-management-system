#!/usr/bin/env bash
set -euo pipefail

# 5791 自动导入辅助服务（tools/tmall-sycm-cookie-pipeline.ts serve）启停。
# 运行副本 = 本脚本所在检出（tools/mac/stack 上三级）；Python 调用方传入
# TERUISI_MAC_APP_ROOT / TERUISI_MAC_SUPPORT_DIR，使 stack_layout 的配置覆盖同样生效。
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${TERUISI_MAC_APP_ROOT:-$(cd "$SCRIPT_DIR/../../.." && pwd)}"
SUPPORT="${TERUISI_MAC_SUPPORT_DIR:-$HOME/Library/Application Support/TeruisiMac}"
NODE="$SUPPORT/tools/bin/node"
RUNTIME="$REPO/.runtime/mac-pg-runtime"
LOG="$RUNTIME/logs/autoimport-helper.log"
PIDFILE="$RUNTIME/autoimport-helper.pid"
PLACEHOLDER="$SUPPORT/localappdata-placeholder"

if [[ ! -x "$RUNTIME/venv/bin/python" ]]; then
  echo "$REPO 不是 Mac 运行副本（缺少 .runtime/mac-pg-runtime/venv）" >&2
  exit 2
fi

mkdir -p "$RUNTIME/logs" "$PLACEHOLDER"

case "${1:-status}" in
  start)
    if lsof -nP -iTCP:5791 -sTCP:LISTEN >/dev/null 2>&1; then
      echo "autoimport helper already listening on 127.0.0.1:5791"
      exit 0
    fi
    cd "$REPO"
    export LOCALAPPDATA="$PLACEHOLDER"
    export TERUISI_AUTOIMPORT_POLLER=on
    nohup "$NODE" --import tsx tools/tmall-sycm-cookie-pipeline.ts serve --port 5791 >> "$LOG" 2>&1 </dev/null &
    echo $! > "$PIDFILE"
    echo "started autoimport helper pid=$! log=$LOG"
    ;;
  stop)
    if ! lsof -nP -iTCP:5791 -sTCP:LISTEN >/dev/null 2>&1; then exit 0; fi
    pid="$(cat "$PIDFILE")"
    [[ "$pid" =~ ^[1-9][0-9]+$ && "$pid" == "$(lsof -nP -t -iTCP:5791 -sTCP:LISTEN)" ]] || exit 2
    [[ "$(ps -ww -p "$pid" -o command=)" == "$NODE --import tsx tools/tmall-sycm-cookie-pipeline.ts serve --port 5791" ]] || exit 2
    lsof -a -p "$pid" -d cwd -Fn | grep -Fqx "n$REPO" || exit 2
    kill "$pid"
    rm -f "$PIDFILE"
    echo "stopped autoimport helper"
    ;;
  status)
    curl -s http://127.0.0.1:5791/health || echo '{"ok":false,"running":false}'
    echo ""
    ;;
  *)
    echo "Usage: $0 {start|stop|status}"
    exit 1
    ;;
esac
