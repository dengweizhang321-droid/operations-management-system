#!/bin/bash
# Root provisioning of the teruisi-ai Lima VM. Idempotent; run via
# `limactl shell teruisi-ai -- sudo -n bash -s < provision-root.sh`.
# Installs pinned rootless Docker for the dedicated broker account and nothing
# else. It never starts brokers or touches keys.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

DOCKER_VERSION="5:29.10.2-1~ubuntu.24.04~noble"
CONTAINERD_VERSION="2.4.3-1~ubuntu.24.04~noble"
DOCKER_KEY_FPR="9DC858229FC7DD38854AE2D88D81803C0EBFCD88"

[ "$(uname -m)" = "aarch64" ] || { echo "arm64 guest required" >&2; exit 1; }
[ "$(. /etc/os-release && echo "$VERSION_CODENAME")" = "noble" ] || { echo "Ubuntu 24.04 required" >&2; exit 1; }

apt-get update -qq
apt-get install -y -qq ca-certificates curl gnupg uidmap dbus-user-session systemd-container python3 >/dev/null

install -m 0755 -d /etc/apt/keyrings
if [ ! -s /etc/apt/keyrings/docker.gpg ]; then
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /tmp/docker.asc
  fpr=$(gpg --show-keys --with-colons /tmp/docker.asc | awk -F: '/^fpr/{print $10; exit}')
  [ "$fpr" = "$DOCKER_KEY_FPR" ] || { echo "docker apt key fingerprint mismatch: $fpr" >&2; exit 1; }
  gpg --dearmor -o /etc/apt/keyrings/docker.gpg /tmp/docker.asc
  rm -f /tmp/docker.asc
fi
echo "deb [arch=arm64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu noble stable" > /etc/apt/sources.list.d/docker.list
apt-get update -qq
apt-mark unhold docker-ce docker-ce-cli docker-ce-rootless-extras containerd.io >/dev/null 2>&1 || true
apt-get install -y -qq --allow-downgrades \
  "docker-ce=$DOCKER_VERSION" "docker-ce-cli=$DOCKER_VERSION" "docker-ce-rootless-extras=$DOCKER_VERSION" \
  "containerd.io=$CONTAINERD_VERSION" >/dev/null
# Version drift is a reviewed change, never an unattended upgrade.
apt-mark hold docker-ce docker-ce-cli docker-ce-rootless-extras containerd.io >/dev/null

# No rootful Docker or system containerd; only the broker's rootless daemon.
systemctl disable --now docker.service docker.socket containerd.service >/dev/null 2>&1 || true
systemctl mask docker.service docker.socket containerd.service >/dev/null
rm -f /var/run/docker.sock

# Dedicated broker account, UID 1000 (backend/*_runner/install_linux.py).
if ! id teruisi-pandas >/dev/null 2>&1; then
  useradd -u 1000 -m -d /home/teruisi-pandas -s /bin/bash teruisi-pandas
fi
[ "$(id -u teruisi-pandas)" = "1000" ] || { echo "teruisi-pandas must be UID 1000" >&2; exit 1; }
grep -q '^teruisi-pandas:' /etc/subuid || usermod --add-subuids 200000-265535 teruisi-pandas
grep -q '^teruisi-pandas:' /etc/subgid || usermod --add-subgids 200000-265535 teruisi-pandas

# The broker preflight requires cpu/memory/pids (and io/cpuset) delegation.
mkdir -p /etc/systemd/system/user@.service.d
printf '[Service]\nDelegate=cpu cpuset io memory pids\n' > /etc/systemd/system/user@.service.d/delegate.conf
systemctl daemon-reload

# Ubuntu 24.04 restricts unprivileged user namespaces; allow only rootlesskit.
cat > /etc/apparmor.d/usr.bin.rootlesskit <<'EOF'
abi <abi/4.0>,
include <tunables/global>

/usr/bin/rootlesskit flags=(unconfined) {
  userns,

  include if exists <local/usr.bin.rootlesskit>
}
EOF
systemctl reload apparmor.service || systemctl restart apparmor.service

loginctl enable-linger teruisi-pandas
systemctl restart user@1000.service || true
for _ in $(seq 1 40); do [ -S /run/user/1000/bus ] && break; sleep 0.25; done
[ -S /run/user/1000/bus ] || { echo "teruisi-pandas user manager not running" >&2; exit 1; }
controllers=$(cat /sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/cgroup.controllers)
for c in cpu memory pids; do
  case " $controllers " in *" $c "*) ;; *) echo "controller $c not delegated" >&2; exit 1;; esac
done
echo '{"status":"root_provisioned"}'
