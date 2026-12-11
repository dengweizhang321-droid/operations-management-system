#!/bin/bash
# Rootless Docker for teruisi-pandas. Idempotent; run as that account with a
# clean environment (see tools/mac/lima_control.py USER_ENV).
set -euo pipefail
[ "$(id -u)" = "1000" ] || { echo "run as teruisi-pandas" >&2; exit 1; }
cd "$HOME"
if ! systemctl --user cat docker.service >/dev/null 2>&1; then
  dockerd-rootless-setuptool.sh install >/dev/null
fi
systemctl --user enable docker.service >/dev/null 2>&1
systemctl --user start docker.service
for _ in $(seq 1 40); do [ -S /run/user/1000/docker.sock ] && break; sleep 0.25; done
[ -S /run/user/1000/docker.sock ] || { echo "rootless docker socket missing" >&2; exit 1; }
echo '{"status":"rootless_provisioned"}'
