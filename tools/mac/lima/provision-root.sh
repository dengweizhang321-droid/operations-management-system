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
# Only a changed delegation restarts the broker account's user manager below:
# that restart stops rootless Docker and both brokers, so a re-run on a live
# VM must never trigger it for nothing.
mkdir -p /etc/systemd/system/user@.service.d
delegate='[Service]
Delegate=cpu cpuset io memory pids'
restart_user_manager=0
if [ "$(cat /etc/systemd/system/user@.service.d/delegate.conf 2>/dev/null)" != "$delegate" ]; then
  printf '%s\n' "$delegate" > /etc/systemd/system/user@.service.d/delegate.conf
  systemctl daemon-reload
  restart_user_manager=1
fi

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
if [ "$restart_user_manager" = 1 ] || [ ! -S /run/user/1000/bus ]; then
  systemctl restart user@1000.service || true
fi
for _ in $(seq 1 40); do [ -S /run/user/1000/bus ] && break; sleep 0.25; done
[ -S /run/user/1000/bus ] || { echo "teruisi-pandas user manager not running" >&2; exit 1; }
controllers=$(cat /sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/cgroup.controllers)
for c in cpu memory pids; do
  case " $controllers " in *" $c "*) ;; *) echo "controller $c not delegated" >&2; exit 1;; esac
done

# Pi preparation (tools/pi_agent_prepare_runtime.py LINUX_PREPARE) stages under
# ~/.cache without creating its parent; WSL images had it, cloud images do not.
install -d -o teruisi-pandas -g teruisi-pandas -m 0700 /home/teruisi-pandas/.cache

# The pandas unit (written later by pandas_runner.install_linux) sets
# PrivateTmp=yes. In a systemd *user* unit that needs a user namespace, and
# Ubuntu 24.04's apparmor_restrict_unprivileged_userns puts it under the
# unprivileged_userns profile, which denies connect() to the rootless Docker
# socket ("Failed name lookup - disconnected path"), so the broker's own
# preflight fails. WSL kernels run without AppArmor, so this never showed
# there. Turn off only PrivateTmp for this one unit; the host-wide userns
# restriction stays on.
install -d -m 0755 /etc/systemd/user/teruisi-pandas.service.d
cat > /etc/systemd/user/teruisi-pandas.service.d/10-lima-apparmor.conf <<'EOF'
# Lima/Ubuntu 24.04: PrivateTmp in a user unit creates a user namespace that the
# apparmor unprivileged_userns profile denies Docker socket access from.
[Service]
PrivateTmp=no
EOF
chmod 0644 /etc/systemd/user/teruisi-pandas.service.d/10-lima-apparmor.conf
systemctl --machine=teruisi-pandas@ --user daemon-reload
echo '{"status":"root_provisioned"}'
