"""macOS lifecycle of the two fixed broker units inside the teruisi-ai Lima VM.

This is the macOS counterpart of backend/pi_runner/wsl_control.py and
backend/pandas_runner/wsl_control.py. The Linux side is unchanged: the same
teruisi-pandas account (UID 1000), the same systemd user units, the same
rootless Docker socket. Only the transport differs (`limactl shell` instead of
`wsl.exe`). The Docker socket never leaves the VM; the Mac only reaches the
brokers through Lima's forwarded loopback ports 8121/8123 and HMAC.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from pandas_runner.key_file import read_key  # noqa: E402  (posix: raw 0600 key file)

INSTANCE = "teruisi-ai"
BROKER_USER = "teruisi-pandas"
USER_ENV = ("HOME=/home/teruisi-pandas", "PATH=/usr/bin:/bin", "XDG_RUNTIME_DIR=/run/user/1000",
            "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus")
DOCKER_HOST = "DOCKER_HOST=unix:///run/user/1000/docker.sock"
PI_UNIT = "teruisi-pi-runner.service"
PANDAS_UNIT = "teruisi-pandas.service"
PI_NAMESPACE = "pi-agent-v1"
PI_PORT = 8123
PANDAS_PORT = 8121
PI_RELEASES = "/home/teruisi-pandas/.local/share/teruisi-pi-runner/releases/"
PANDAS_RELEASES = "/opt/teruisi-pandas/releases/"


def default_limactl():
    found = shutil.which("limactl")
    if found:
        return found
    local = Path.home() / ".local/lima/bin/limactl"
    if local.is_file():
        return str(local)
    raise ValueError("limactl_not_installed")


class Lima:
    """Exact argv builders for one Lima instance; never a shell string."""

    def __init__(self, instance=INSTANCE, limactl=None, runner=subprocess.run):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,40}", instance):
            raise ValueError("invalid_lima_instance")
        self.instance = instance
        self.limactl = limactl or default_limactl()
        self._run = runner

    def host_env(self):
        keep = {"HOME", "PATH", "LIMA_HOME", "USER", "LOGNAME", "TMPDIR"}
        return {k: v for k, v in os.environ.items() if k in keep}

    def user_argv(self, args, docker=False):
        env = [*USER_ENV, DOCKER_HOST] if docker else list(USER_ENV)
        return [self.limactl, "shell", self.instance, "--", "sudo", "-n", "-u", BROKER_USER,
                "/usr/bin/env", "-i", *env, *args]

    def root_argv(self, args):
        return [self.limactl, "shell", self.instance, "--", "sudo", "-n", *args]

    def run(self, argv, *, stdin=None, timeout=45):
        completed = self._run(argv, input=stdin, capture_output=True, timeout=timeout, env=self.host_env())
        if completed.returncode:
            raise ValueError("lima_command_failed")
        return completed.stdout

    def user(self, args, *, stdin=None, timeout=45, docker=False):
        return self.run(self.user_argv(args, docker=docker), stdin=stdin, timeout=timeout)

    def root(self, args, *, stdin=None, timeout=45):
        return self.run(self.root_argv(args), stdin=stdin, timeout=timeout)

    def systemctl(self, *args, timeout=45):
        return self.user(["/usr/bin/systemctl", "--user", *args], timeout=timeout).decode().strip()

    def status(self):
        raw = self.run([self.limactl, "list", "--json", self.instance], timeout=20)
        for line in raw.decode().splitlines():
            if line.strip():
                value = json.loads(line)
                if value.get("name") == self.instance:
                    return value
        return None

    def ssh_config(self):
        home = Path(os.environ.get("LIMA_HOME") or Path.home() / ".lima")
        path = home / self.instance / "ssh.config"
        if not path.is_file():
            raise ValueError("lima_ssh_config_missing")
        return path


def wait_port(port, seconds):
    deadline = time.monotonic() + seconds
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            if time.monotonic() >= deadline:
                raise ValueError("broker_not_listening")
            time.sleep(.5)


def assert_unit_binding(lima, unit, working, exec_fragment):
    actual_working = lima.systemctl("show", unit, "--property=WorkingDirectory", "--value")
    actual_exec = lima.systemctl("show", unit, "--property=ExecStart", "--value")
    if actual_working != working or exec_fragment not in actual_exec:
        raise ValueError("unit_binding_changed")


def read_pi_config(config_path, key_file):
    config = json.loads(Path(config_path).read_bytes())
    expected = {"version", "enabled", "keyFileSha256", "channelKeySha256", "skillVersion", "authorityEpoch",
                "cutoverId", "runnerImage", "runnerSourceSha256"}
    if set(config) != expected or config["version"] != 1 or config["enabled"] is not True:
        raise ValueError("pi_opt_in_required")
    if (not re.fullmatch(r"[a-f0-9]{64}", config["runnerSourceSha256"])
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", config["runnerImage"])
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", config["skillVersion"])):
        raise ValueError("bound_runner_source_required")
    if hashlib.sha256(Path(key_file).read_bytes()).hexdigest() != config["keyFileSha256"]:
        raise ValueError("runner_key_file_changed")
    key = read_key(key_file)
    if hashlib.sha256(key).hexdigest() != config["channelKeySha256"]:
        raise ValueError("runner_channel_key_changed")
    return config, key


def pi_control(verb, config_path, key_file, lima=None, *, start_seconds=15):
    """start|stop|probe for the Pi runner, same contract as wsl_control.control."""
    from pi_runner.client import command
    from pi_runner.protocol import HEALTH_PATH
    from pi_runner.wsl_control import verify_probe, verify_stop_readiness
    if verb not in {"start", "stop", "probe"}:
        raise ValueError("invalid_lifecycle")
    config, key = read_pi_config(config_path, key_file)
    lima = lima or Lima()

    def probe():
        result = command("http://127.0.0.1:" + str(PI_PORT), key, {}, timeout=5, path=HEALTH_PATH)
        return verify_probe(result, config, PI_NAMESPACE)

    if verb == "probe":
        return probe()
    root = PI_RELEASES + config["runnerSourceSha256"]
    assert_unit_binding(lima, PI_UNIT, root + "/backend",
                        "/usr/bin/python3 -B -m pi_runner.server --config " + root + "/config.json")
    if verb == "stop":
        if lima.systemctl("show", PI_UNIT, "--property=ActiveState", "--value") == "inactive":
            return {"stopped": True, "image": config["runnerImage"], "sourceSha256": config["runnerSourceSha256"]}
        verify_stop_readiness(probe())
        lima.systemctl("stop", PI_UNIT)
        if lima.systemctl("show", PI_UNIT, "--property=ActiveState", "--value") != "inactive":
            raise ValueError("runner_stop_unknown")
        return {"stopped": True, "image": config["runnerImage"], "sourceSha256": config["runnerSourceSha256"]}
    lima.systemctl("start", PI_UNIT)
    deadline = time.monotonic() + start_seconds
    while True:
        try:
            return probe()
        except (OSError, ValueError):
            if time.monotonic() > deadline:
                raise ValueError("runner_start_not_ready")
            time.sleep(.5)


def read_pandas_config(config_path, key_file):
    config = json.loads(Path(config_path).read_bytes())
    if (set(config) != {"version", "image", "keySha256"} or config["version"] != 1
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", config["image"])
            or hashlib.sha256(Path(key_file).read_bytes()).hexdigest() != config["keySha256"]):
        raise ValueError("pandas_configuration_invalid")
    return config


def pandas_control(verb, config_path, key_file, lima=None, *, start_seconds=10):
    """start|stop for the pandas broker, same contract as pandas wsl_control."""
    from pandas_runner.protocol import package_digest
    from pandas_runner.probe import probe
    if verb not in {"start", "stop", "probe", "self-test"}:
        raise ValueError("invalid_lifecycle")
    config = read_pandas_config(config_path, key_file)
    if verb == "probe":
        return probe(key_file, config["image"])
    if verb == "self-test":
        return probe(key_file, config["image"], self_test=True)
    lima = lima or Lima()
    root = PANDAS_RELEASES + package_digest()
    assert_unit_binding(lima, PANDAS_UNIT, root + "/backend",
                        "/usr/bin/python3 -B -m pandas_runner.server --config /home/teruisi-pandas/.config/teruisi-pandas/broker.json")
    lima.systemctl(verb, PANDAS_UNIT)
    if verb == "stop":
        leftovers = lima.user(["/usr/bin/docker", "ps", "-aq", "--filter", "label=teruisi.pandas-broker=v1"],
                              timeout=10, docker=True)
        if leftovers.strip():
            raise ValueError("unresolved_container_cleanup")
        return {"stopped": True, "image": config["image"]}
    wait_port(PANDAS_PORT, start_seconds)
    return {"started": True, "image": config["image"]}
