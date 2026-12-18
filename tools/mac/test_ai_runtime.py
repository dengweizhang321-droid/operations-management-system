"""Offline tests for tools/mac (no Lima VM, Docker, network or Django)."""
import hashlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REAL_RUN = subprocess.run
sys.path.insert(0, str(HERE))


class FakeCompleted:
    def __init__(self, stdout=b"", returncode=0):
        self.stdout, self.returncode = stdout, returncode


class FakeRunner:
    """Records argv and answers by the first matching rule."""

    def __init__(self, rules):
        self.rules, self.calls = rules, []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        joined = " ".join(argv)
        for needle, reply in self.rules:
            if needle in joined:
                return reply(argv, kwargs) if callable(reply) else FakeCompleted(reply)
        raise AssertionError("unexpected command: " + joined)


DOCKER_INFO = {"OSType": "linux", "SecurityOptions": ["name=seccomp,profile=builtin", "name=rootless", "name=cgroupns"],
               "CgroupVersion": "2", "CgroupDriver": "systemd", "MemoryLimit": True, "SwapLimit": True,
               "PidsLimit": True, "CpuCfsQuota": True, "Architecture": "aarch64", "ServerVersion": "29.10.2"}


class RuntimeTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        os.environ["TERUISI_MAC_AI_RUNTIME"] = str(Path(self.temp.name) / "ai-runtime")
        import lima_control
        import ai_runtime
        self.lima_control = importlib.reload(lima_control)
        self.rt = importlib.reload(ai_runtime)
        patcher = patch.object(self.rt.subprocess, "run", wraps=self._host_run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _host_run(self, argv, **kwargs):
        if argv and argv[0] == "/usr/bin/tmutil":
            return FakeCompleted()
        return REAL_RUN(argv, **kwargs)

    def tearDown(self):
        os.environ.pop("TERUISI_MAC_AI_RUNTIME", None)
        self.temp.cleanup()

    def lima(self, rules):
        runner = FakeRunner(rules)
        return self.lima_control.Lima("teruisi-ai", "/opt/lima/bin/limactl", runner=runner), runner


class LimaArgvTests(RuntimeTestCase):
    def test_user_commands_run_as_broker_account_with_clean_env(self):
        lima, _ = self.lima([])
        argv = lima.user_argv(["/usr/bin/systemctl", "--user", "start", "x"])
        self.assertEqual(argv[:9], ["/opt/lima/bin/limactl", "shell", "teruisi-ai", "--", "sudo", "-n", "-u",
                                    "teruisi-pandas", "/usr/bin/env"])
        self.assertIn("-i", argv)
        self.assertNotIn(self.lima_control.DOCKER_HOST, argv)
        self.assertIn(self.lima_control.DOCKER_HOST, lima.user_argv(["/usr/bin/docker"], docker=True))

    def test_rejects_shell_like_instance_names(self):
        with self.assertRaisesRegex(ValueError, "invalid_lima_instance"):
            self.lima_control.Lima("x;rm -rf /", "/opt/lima/bin/limactl")

    def test_failed_command_raises_without_output(self):
        lima, _ = self.lima([("docker", lambda a, k: FakeCompleted(b"secret-ish", 1))])
        with self.assertRaisesRegex(ValueError, "lima_command_failed"):
            lima.user(["/usr/bin/docker", "info"], docker=True)


class PreflightTests(RuntimeTestCase):
    def rules(self, info, guest_time=None):
        import time
        return [("list --json", json.dumps({"name": "teruisi-ai", "status": "Running"}).encode()),
                ("docker info", json.dumps(info).encode()),
                ("/usr/bin/date +%s.%N", lambda a, k: FakeCompleted(str(guest_time or time.time()).encode())),
                ("/usr/bin/date -u -s", b"")]

    def test_accepts_exact_rootless_isolation(self):
        lima, _ = self.lima(self.rules(DOCKER_INFO))
        result = self.rt.preflight(lima)
        self.assertEqual(result["isolation"], "verified")
        self.assertLess(abs(result["clockDriftSeconds"]), 5)

    def test_each_isolation_condition_is_required(self):
        for key, bad in [("OSType", "windows"), ("CgroupVersion", "1"), ("CgroupDriver", "cgroupfs"),
                         ("SwapLimit", False), ("CpuCfsQuota", None)]:
            info = {**DOCKER_INFO, key: bad}
            lima, _ = self.lima(self.rules(info))
            with self.assertRaisesRegex(ValueError, "rootless_isolation_unavailable"):
                self.rt.preflight(lima)
        info = {**DOCKER_INFO, "SecurityOptions": ["name=seccomp,profile=builtin"]}
        lima, _ = self.lima(self.rules(info))
        with self.assertRaisesRegex(ValueError, "rootless"):
            self.rt.preflight(lima)

    def test_vm_not_running_fails_closed(self):
        lima, _ = self.lima([("list --json", json.dumps({"name": "teruisi-ai", "status": "Stopped"}).encode())])
        with self.assertRaisesRegex(ValueError, "lima_vm_not_running"):
            self.rt.preflight(lima)

    def test_clock_drift_is_corrected_once_then_fails_closed(self):
        lima, runner = self.lima(self.rules(DOCKER_INFO, guest_time=1.0))
        with self.assertRaisesRegex(ValueError, "vm_clock_drift"):
            self.rt.preflight(lima)
        self.assertTrue(any("/usr/bin/date -u -s" in " ".join(a) for a, _ in runner.calls))


class SettingsAndEnvTests(RuntimeTestCase):
    def test_model_origins_are_exact_https_and_private(self):
        self.rt.set_model_origins(["https://chingsub2api.ccwu.cc", "https://chingsub2api.ccwu.cc"])
        self.assertEqual(self.rt.read_settings()["modelOriginAllowlist"], ["https://chingsub2api.ccwu.cc"])
        self.assertEqual(self.rt.SETTINGS.stat().st_mode & 0o777, 0o600)
        for bad in ["http://x.example", "https://x.example/path", "https://user@x.example"]:
            with self.assertRaisesRegex(ValueError, "exact_https_origin_required"):
                self.rt.set_model_origins([bad])

    def test_django_env_without_configuration_keeps_executors_off(self):
        self.rt.set_model_origins(["https://chingsub2api.ccwu.cc"])
        self.assertEqual(self.rt.django_env("ai_reader"),
                         {"AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST": "https://chingsub2api.ccwu.cc"})
        writer = self.rt.django_env("ai_writer")
        self.assertEqual(writer["PI_RUNNER_HMAC_KEY_FILE"], "")
        self.assertEqual(writer["PI_RUNNER_HMAC_SECRET"], "")
        self.assertEqual(writer["PI_GATEWAY_URL"], "")
        self.assertEqual(writer["TERUISI_PANDAS_RUNNER_IMAGE"], "")
        with self.assertRaisesRegex(ValueError, "ai_role_required"):
            self.rt.django_env("sales_writer")

    def test_django_env_with_configuration_exposes_paths_never_keys(self):
        self.rt.ensure_private_tree()
        key = os.urandom(32)
        self.rt.publish(self.rt.PI_KEY, key)
        self.rt.publish_json(self.rt.PI_CONFIG, {
            "version": 1, "enabled": True, "keyFileSha256": hashlib.sha256(key).hexdigest(),
            "channelKeySha256": hashlib.sha256(key).hexdigest(), "skillVersion": "1.0.0", "authorityEpoch": "7",
            "cutoverId": "c", "runnerImage": "sha256:" + "a" * 64, "runnerSourceSha256": "b" * 64})
        pkey = os.urandom(32)
        self.rt.publish(self.rt.PANDAS_KEY, pkey)
        self.rt.publish_json(self.rt.PANDAS_CONFIG, {"version": 1, "image": "sha256:" + "c" * 64,
                                                     "keySha256": hashlib.sha256(pkey).hexdigest()})
        env = self.rt.django_env("ai_writer")
        self.assertEqual(env["PI_GATEWAY_URL"], "http://127.0.0.1:8112/api/ai/pi/gateway")
        self.assertEqual(env["PI_RUNNER_HMAC_KEY_FILE"], str(self.rt.PI_KEY))
        self.assertEqual(env["PI_SKILL_VERSION"], "1.0.0")
        self.assertEqual(env["TERUISI_PANDAS_RUNNER_KEY_FILE"], str(self.rt.PANDAS_KEY))
        self.assertEqual(env["TERUISI_PANDAS_RUNNER_IMAGE"], "sha256:" + "c" * 64)
        self.assertNotIn(key.hex(), json.dumps(env))

    def test_changed_key_file_disables_nothing_silently(self):
        self.rt.ensure_private_tree()
        key = os.urandom(32)
        self.rt.publish(self.rt.PI_KEY, key)
        self.rt.publish_json(self.rt.PI_CONFIG, {
            "version": 1, "enabled": True, "keyFileSha256": "0" * 64, "channelKeySha256": hashlib.sha256(key).hexdigest(),
            "skillVersion": "1.0.0", "authorityEpoch": "7", "cutoverId": "c", "runnerImage": "sha256:" + "a" * 64,
            "runnerSourceSha256": "b" * 64})
        with self.assertRaisesRegex(ValueError, "runner_key_file_changed"):
            self.rt.django_env("ai_writer")

    def test_publish_is_create_only_and_private(self):
        self.rt.ensure_private_tree()
        target = self.rt.SECRETS / "x.key"
        self.rt.publish(target, b"k" * 32)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            self.rt.publish(target, b"other")
        self.assertEqual(self.rt.RUNTIME.stat().st_mode & 0o777, 0o700)

    def test_world_readable_runtime_file_is_rejected(self):
        self.rt.ensure_private_tree()
        self.rt.publish_json(self.rt.SETTINGS, {"version": 1, "modelOriginAllowlist": []})
        os.chmod(self.rt.SETTINGS, 0o644)
        with self.assertRaisesRegex(ValueError, "private_runtime_file_required"):
            self.rt.read_settings()


class PiControlTests(RuntimeTestCase):
    def configure(self):
        self.rt.ensure_private_tree()
        key = os.urandom(32)
        self.rt.publish(self.rt.PI_KEY, key)
        config = {"version": 1, "enabled": True, "keyFileSha256": hashlib.sha256(key).hexdigest(),
                  "channelKeySha256": hashlib.sha256(key).hexdigest(), "skillVersion": "1.0.0", "authorityEpoch": "7",
                  "cutoverId": "c", "runnerImage": "sha256:" + "a" * 64, "runnerSourceSha256": "b" * 64}
        self.rt.publish_json(self.rt.PI_CONFIG, config)
        return config

    def unit_rules(self, working=None, active="active"):
        root = self.lima_control.PI_RELEASES + "b" * 64
        return [("WorkingDirectory", (working or root + "/backend").encode()),
                ("ExecStart", ("{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 -B -m pi_runner.server --config "
                               + root + "/config.json ; }").encode()),
                ("ActiveState", active.encode()),
                ("systemctl --user stop", b""), ("systemctl --user start", b"")]

    def test_rebound_unit_is_refused_before_any_start(self):
        self.configure()
        lima, runner = self.lima(self.unit_rules(working="/tmp/other/backend"))
        with self.assertRaisesRegex(ValueError, "unit_binding_changed"):
            self.lima_control.pi_control("start", self.rt.PI_CONFIG, self.rt.PI_KEY, lima)
        self.assertFalse(any("--user start" in " ".join(a) for a, _ in runner.calls))

    def test_start_returns_verified_probe(self):
        config = self.configure()
        lima, _ = self.lima(self.unit_rules())
        probe = {"image": config["runnerImage"], "sourceSha256": config["runnerSourceSha256"], "namespace": "pi-agent-v1"}
        with patch("pi_runner.client.command", return_value=probe):
            self.assertEqual(self.lima_control.pi_control("start", self.rt.PI_CONFIG, self.rt.PI_KEY, lima), probe)

    def test_probe_identity_mismatch_never_counts_as_started(self):
        self.configure()
        lima, _ = self.lima(self.unit_rules())
        wrong = {"image": "sha256:" + "f" * 64, "sourceSha256": "b" * 64, "namespace": "pi-agent-v1"}
        with patch("pi_runner.client.command", return_value=wrong):
            with self.assertRaisesRegex(ValueError, "runner_start_not_ready"):
                self.lima_control.pi_control("start", self.rt.PI_CONFIG, self.rt.PI_KEY, lima, start_seconds=0)

    def test_stop_requires_stop_readiness(self):
        config = self.configure()
        lima, runner = self.lima(self.unit_rules())
        busy = {"image": config["runnerImage"], "sourceSha256": config["runnerSourceSha256"], "namespace": "pi-agent-v1",
                "activeCount": 1, "unresolvedCount": 0, "unsafeUnknownCount": 0, "unknownStoppedVerifiedCount": 0}
        with patch("pi_runner.client.command", return_value=busy):
            with self.assertRaisesRegex(ValueError, "active_or_unsafe_unknown_runner_operations"):
                self.lima_control.pi_control("stop", self.rt.PI_CONFIG, self.rt.PI_KEY, lima)
        self.assertFalse(any("--user stop" in " ".join(a) for a, _ in runner.calls))

    def test_inactive_unit_stop_is_noop(self):
        self.configure()
        lima, _ = self.lima(self.unit_rules(active="inactive"))
        self.assertTrue(self.lima_control.pi_control("stop", self.rt.PI_CONFIG, self.rt.PI_KEY, lima)["stopped"])


class StopOrderTests(RuntimeTestCase):
    def test_stop_refuses_while_pi_worker_is_owned(self):
        with patch.object(self.rt, "pi_worker_owned", return_value={"pid": 1}):
            lima, _ = self.lima([])
            with self.assertRaisesRegex(ValueError, "stop_pi_worker_first"):
                self.rt.stop(lima)

    def test_tunnel_argv_is_loopback_reverse_only(self):
        lima, _ = self.lima([])
        with patch.object(lima, "ssh_config", return_value=Path("/x/ssh.config")):
            argv = self.rt.tunnel_argv(lima)
        self.assertIn("-R", argv)
        self.assertEqual(argv[argv.index("-R") + 1], "127.0.0.1:8112:127.0.0.1:8112")
        self.assertNotIn("-L", argv)
        self.assertIn("ExitOnForwardFailure=yes", argv)
        self.assertIn("BatchMode=yes", argv)
        # Never ride Lima's persistent ControlMaster (forward would outlive us).
        self.assertIn("ControlMaster=no", argv)
        self.assertIn("ControlPath=none", argv)

    def test_stale_receipt_is_not_ownership(self):
        self.rt.ensure_private_tree()
        self.rt.publish_json(self.rt.TUNNEL_RECEIPT, {"pid": os.getpid(), "argv": ["/usr/bin/ssh", "other"],
                                                       "startedAtProcess": "x"})
        self.assertIsNone(self.rt.tunnel_owned())


class UpgradeAndReconcileTests(RuntimeTestCase):
    def configure(self, source_sha="b" * 64):
        self.rt.ensure_private_tree()
        key = os.urandom(32)
        self.rt.publish(self.rt.PI_KEY, key)
        config = {"version": 1, "enabled": True, "keyFileSha256": hashlib.sha256(key).hexdigest(),
                  "channelKeySha256": hashlib.sha256(key).hexdigest(), "skillVersion": "1.3.0",
                  "authorityEpoch": "7", "cutoverId": "c", "runnerImage": "sha256:" + "a" * 64,
                  "runnerSourceSha256": source_sha}
        self.rt.publish_json(self.rt.PI_CONFIG, config)
        return config

    def test_upgrade_pi_refuses_while_pi_worker_is_running(self):
        self.configure()
        lima, _ = self.lima([])
        with patch.object(self.rt, "pi_worker_owned", return_value={"pid": 99}):
            with self.assertRaisesRegex(ValueError, "^stop_pi_worker_first$"):
                self.rt.upgrade_pi(lima)

    def test_upgrade_pi_prepares_stops_applies_updates_config_and_probes(self):
        import time
        from pi_runner.install_linux import source_digest
        old_cfg = self.configure(source_sha="0" * 64)
        new_sha = source_digest()
        image = old_cfg["runnerImage"]
        plan_sha = "e" * 64

        def upgrade_handler(argv, kwargs):
            req = json.loads(kwargs["input"].decode())
            if req["action"] == "prepare":
                self.assertIn("archive", req)
                return FakeCompleted(json.dumps({
                    "prepared": True, "started": False, "planSha256": plan_sha,
                    "plan": {"operationId": req["operationId"], "newSourceSha256": new_sha, "newImage": image},
                }).encode())
            if req["action"] == "apply":
                self.assertEqual(req["planSha256"], plan_sha)
                return FakeCompleted(json.dumps({
                    "upgraded": True, "sourceSha256": new_sha, "image": image,
                    "operationId": req["operationId"], "planSha256": plan_sha, "oldReleaseRetained": True,
                }).encode())
            raise AssertionError("unexpected upgrade action: " + str(req))

        old_root = self.lima_control.PI_RELEASES + "0" * 64
        rules = [
            ("list --json", json.dumps({"name": "teruisi-ai", "status": "Running"}).encode()),
            ("docker info", json.dumps(DOCKER_INFO).encode()),
            ("/usr/bin/date +%s.%N", lambda a, k: FakeCompleted(str(time.time()).encode())),
            ("docker image inspect", json.dumps([{"Id": image, "Os": "linux",
                                                  "Config": {"Entrypoint": ["node", "/opt/pi/entrypoint.mjs"]}}]).encode()),
            ("SAFE_FAILURE_REASONS", upgrade_handler),
            ("WorkingDirectory", (old_root + "/backend").encode()),
            ("ExecStart", ("{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 -B -m pi_runner.server --config "
                           + old_root + "/config.json ; }").encode()),
            ("ActiveState", b"inactive"),
        ]
        lima, _ = self.lima(rules)
        probe_reply = {"image": image, "sourceSha256": new_sha, "namespace": "pi-agent-v1",
                       "activeCount": 0, "unresolvedCount": 0, "unsafeUnknownCount": 0, "unknownStoppedVerifiedCount": 0}
        with patch.object(self.rt, "pi_worker_owned", return_value=None), \
                patch("pi_runner.client.command", return_value=probe_reply):
            res = self.rt.upgrade_pi(lima)
        self.assertTrue(res["upgraded"])
        self.assertEqual(res["sourceSha256"], new_sha)
        updated = json.loads(self.rt.PI_CONFIG.read_bytes())
        self.assertEqual(updated["runnerSourceSha256"], new_sha)
        self.assertTrue((self.rt.CONFIG / "pi-agent-upgrades" / new_sha / "result.json").is_file())

    def test_upgrade_pi_surfaces_safe_linux_failure_reason_without_mutating_config(self):
        import time
        old_cfg = self.configure(source_sha="0" * 64)
        image = old_cfg["runnerImage"]

        class FailedWithStderr:
            def __init__(self, stderr):
                self.stdout = b""
                self.stderr = stderr
                self.returncode = 1

        err_payload = json.dumps({
            "piUpgradeFailure": 1, "stage": "linux_prepare",
            "reason": "codex_session_blocks_upgrade", "causeReasons": [],
        }, separators=(",", ":")).encode()
        rules = [
            ("list --json", json.dumps({"name": "teruisi-ai", "status": "Running"}).encode()),
            ("docker info", json.dumps(DOCKER_INFO).encode()),
            ("/usr/bin/date +%s.%N", lambda a, k: FakeCompleted(str(time.time()).encode())),
            ("docker image inspect", json.dumps([{"Id": image, "Os": "linux",
                                                  "Config": {"Entrypoint": ["node", "/opt/pi/entrypoint.mjs"]}}]).encode()),
            ("SAFE_FAILURE_REASONS", lambda a, k: FailedWithStderr(err_payload)),
        ]
        lima, _ = self.lima(rules)
        with patch.object(self.rt, "pi_worker_owned", return_value=None):
            with self.assertRaisesRegex(ValueError, "^pi_upgrade_prepare_failed:codex_session_blocks_upgrade$"):
                self.rt.upgrade_pi(lima)
        self.assertEqual(json.loads(self.rt.PI_CONFIG.read_bytes())["runnerSourceSha256"], "0" * 64)

    def test_reconcile_frozen_holds_observe_and_apply_validation(self):
        self.configure()
        seen = []

        def handler(argv, kwargs):
            req = json.loads(kwargs["input"].decode())
            seen.append(req)
            if not req["apply"]:
                return FakeCompleted(json.dumps({"mode": "observe", "candidateCount": 2, "candidates": []}).encode())
            return FakeCompleted(json.dumps({"mode": "apply", "reconciled": 2, "requestId": req["requestId"],
                                             "containersRemoved": 2, "volumesPreserved": 2}).encode())

        lima, _ = self.lima([("resume_hold_reconciled_frozen", handler)])
        obs = self.rt.reconcile_frozen_holds(lima)
        self.assertEqual(obs["mode"], "observe")
        self.assertFalse(seen[-1]["apply"])

        with patch.object(self.rt, "pi_worker_owned", return_value={"pid": 1}):
            with self.assertRaisesRegex(ValueError, "^stop_pi_worker_first$"):
                self.rt.reconcile_frozen_holds(lima, apply=True, confirm_count=2,
                                               frozen_session_ids=["s1", "s2"], request_id="req-1")

        with patch.object(self.rt, "pi_worker_owned", return_value=None):
            with self.assertRaisesRegex(ValueError, "^exact_frozen_session_ids_required$"):
                self.rt.reconcile_frozen_holds(lima, apply=True, confirm_count=2,
                                               frozen_session_ids=["s1"], request_id="req-1")
            with self.assertRaisesRegex(ValueError, "^valid_request_id_required$"):
                self.rt.reconcile_frozen_holds(lima, apply=True, confirm_count=2,
                                               frozen_session_ids=["s1", "s2"], request_id="bad id!")
            applied = self.rt.reconcile_frozen_holds(lima, apply=True, confirm_count=2,
                                                     frozen_session_ids=["s2", "s1"], request_id="req-20261218")
        self.assertEqual(applied["reconciled"], 2)
        self.assertEqual(seen[-1]["frozenSessionIds"], ["s1", "s2"])

    def test_embedded_reconcile_script_updates_sqlite_ledger_and_preserves_audit(self):
        import sqlite3
        root = Path(self.temp.name) / "release"
        state = root / "state"
        state.mkdir(parents=True, mode=0o700)
        (state / "empty-docker-config").mkdir(mode=0o700)
        (root / "config.json").write_text(json.dumps({"docker": "/usr/bin/docker", "socket": "/run/user/1000/docker.sock"}))
        ledger_path = state / "ledger.sqlite3"
        db = sqlite3.connect(ledger_path)
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE sessions (workspace TEXT PRIMARY KEY, identity BLOB, container TEXT, volume TEXT,
                                   status TEXT, seq INTEGER, container_id TEXT, image TEXT);
            CREATE TABLE workspace_values (workspace TEXT, name TEXT, value BLOB, PRIMARY KEY(workspace, name));
            CREATE TABLE events (workspace TEXT, event_seq INTEGER, operation TEXT, record BLOB,
                                 PRIMARY KEY(workspace, event_seq));
        """)
        ident = {"operationId": "op-1", "ownerId": "u@example.com", "conversationId": "pi-session-frozen-1",
                 "epoch": 1, "generation": 1, "seq": 2}
        ws = "f" * 64
        cname = "pi-agent-v1-" + "f" * 32
        vname = cname + "-workspace"
        cid = "c" * 64
        hold = {"reason": "workspace_resume_unknown", "workspaceId": ws, "containerId": cid,
                "image": "sha256:" + "a" * 64, "volume": vname, "lastSeq": 2}
        db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?)",
                   (ws, json.dumps(ident).encode(), cname, vname, "unknown", 2, cid, "sha256:" + "a" * 64))
        db.execute("INSERT INTO workspace_values VALUES (?,?,?)", (ws, "resumeHold", json.dumps(hold).encode()))
        db.execute("INSERT INTO workspace_values VALUES (?,?,?)", (ws, "engine", json.dumps("codex").encode()))
        db.commit()
        db.close()
        os.chmod(ledger_path, 0o600)

        removed = []

        def fake_subproc(argv, **kwargs):
            joined = " ".join(argv)
            if "ActiveState" in joined:
                return FakeCompleted(b"inactive\n")
            if "MainPID" in joined:
                return FakeCompleted(b"0\n")
            if argv[:3] == ["/usr/bin/docker", "volume", "inspect"]:
                return FakeCompleted(json.dumps([{"Name": vname, "Labels": {
                    "teruisi.pi.workspace": ws, "teruisi.pi.namespace": "pi-agent-v1"}}]).encode())
            if argv[:3] == ["/usr/bin/docker", "ps", "-aq"]:
                return FakeCompleted(b"" if removed else (cid.encode() + b"\n"))
            if argv[:2] == ["/usr/bin/docker", "inspect"]:
                return FakeCompleted(json.dumps([{"Id": cid, "State": {"Running": False}, "Config": {"Labels": {
                    "teruisi.pi.workspace": ws, "teruisi.pi.namespace": "pi-agent-v1"}}}]).encode())
            if argv[:2] == ["/usr/bin/docker", "rm"]:
                removed.append(argv[2])
                return FakeCompleted(b"")
            raise AssertionError("unexpected subprocess: " + joined)

        def run_embedded(payload):
            import io as _io
            out = _io.StringIO()
            fake_stat = os.stat_result((0o100600, 1, 1, 1, 1000, 1000, 100, 0, 0, 0))
            with patch("os.getuid", return_value=1000), \
                    patch("pathlib.Path.lstat", return_value=fake_stat), \
                    patch("pathlib.Path.iterdir", return_value=[]), \
                    patch("subprocess.run", side_effect=fake_subproc), \
                    patch("sys.stdin", _io.StringIO(json.dumps(payload))), \
                    patch("sys.stdout", out):
                try:
                    exec(compile(self.rt.LINUX_RECONCILE_FROZEN_HOLDS, "<reconcile>", "exec"), {})
                except SystemExit as exc:
                    self.assertEqual(exc.code, 0)
            return json.loads(out.getvalue().strip())

        obs = run_embedded({"releaseRoot": str(root), "namespace": "pi-agent-v1", "apply": False})
        self.assertEqual(obs["candidateCount"], 1)
        self.assertEqual(obs["candidates"][0]["conversationId"], "pi-session-frozen-1")

        res = run_embedded({"releaseRoot": str(root), "namespace": "pi-agent-v1", "apply": True,
                            "confirmCount": 1, "frozenSessionIds": ["pi-session-frozen-1"], "requestId": "req-ok"})
        self.assertEqual(res, {"mode": "apply", "reconciled": 1, "requestId": "req-ok",
                               "containersRemoved": 1, "volumesPreserved": 1})
        self.assertEqual(removed, [cid])

        check_db = sqlite3.connect(ledger_path)
        self.addCleanup(check_db.close)
        status, new_cid = check_db.execute("SELECT status, container_id FROM sessions WHERE workspace=?", (ws,)).fetchone()
        self.assertEqual((status, new_cid), ("frozen", None))
        self.assertIsNone(check_db.execute("SELECT 1 FROM workspace_values WHERE workspace=? AND name='resumeHold'", (ws,)).fetchone())
        archived = json.loads(check_db.execute(
            "SELECT value FROM workspace_values WHERE workspace=? AND name='reconciledResumeHold'", (ws,)).fetchone()[0])
        self.assertEqual(archived["reconciledRequestId"], "req-ok")
        event_raw = check_db.execute("SELECT record FROM events WHERE workspace=?", (ws,)).fetchone()[0]
        self.assertEqual(json.loads(event_raw)["type"], "resume_hold_reconciled_frozen")
        from pi_runner import runtime_upgrade
        runtime_upgrade.blocked_codex_sessions(ledger_path)  # must not raise once reconciled to frozen!


if __name__ == "__main__":
    unittest.main()
