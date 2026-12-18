"""macOS operator control of the TERUISI AI isolation layer.

Replaces the Pi/pandas parts of tools/django-ai.ps1 on the Mac host:

  provision        root + rootless provisioning of the teruisi-ai Lima VM
  preflight        exact broker isolation preflight and VM clock check
  prepare-pi       first-use Pi runner install (create-only, never started)
  prepare-pandas   first-use pandas broker install (create-only, never started)
  start | stop     brokers and the gateway reverse tunnel, in fixed order
  status           read-only summary

Django AI reader/writer and the Pi worker stay owned by the Mac service stack;
it imports django_env(), start_pi_worker() and stop_pi_worker() from here so
there is exactly one definition of the AI runtime files and their checks.

Files live in ~/Library/Application Support/TeruisiMac/ai-runtime (0700):
  config/pi-agent.json, config/pandas-sandbox.json, config/ai-settings.json
  secrets/pi-agent.key, secrets/pandas-sandbox.key   (raw 32 bytes, 0600)
  run/                                               (tunnel and worker receipts)
No key is ever printed, logged, passed as an argument or written to Git.
"""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tarfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lima_control  # noqa: E402
from lima_control import BACKEND, REPO, Lima  # noqa: E402

RUNTIME = Path(os.environ.get("TERUISI_MAC_AI_RUNTIME")
               or Path.home() / "Library/Application Support/TeruisiMac/ai-runtime")
CONFIG = RUNTIME / "config"
SECRETS = RUNTIME / "secrets"
RUN = RUNTIME / "run"
PI_CONFIG = CONFIG / "pi-agent.json"
PI_KEY = SECRETS / "pi-agent.key"
PI_INTENT = CONFIG / "pi-agent-prepare-intent.json"
PANDAS_CONFIG = CONFIG / "pandas-sandbox.json"
PANDAS_KEY = SECRETS / "pandas-sandbox.key"
PANDAS_INTENT = CONFIG / "pandas-prepare-intent.json"
SETTINGS = CONFIG / "ai-settings.json"
CODEX_SETTINGS = CONFIG / "codex-v2.json"
PREVIEW_RECEIPT = RUN / "codex-preview.json"
PREVIEW_READY = RUN / "codex-preview-ready.json"
TUNNEL_RECEIPT = RUN / "gateway-tunnel.json"
PI_WORKER_RECEIPT = RUN / "pi-worker.json"
PI_WORKER_CONTROL = RUN / "pi-worker.control.json"
GATEWAY_PORT = 8112
MAX_CLOCK_DRIFT_SECONDS = 5
ORIGIN = re.compile(r"https://[a-z0-9.-]+(:[0-9]{1,5})?")


# ---------------------------------------------------------------- files

def ensure_private_tree():
    for directory in (RUNTIME, CONFIG, SECRETS, RUN):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink():
            raise ValueError("runtime_links_forbidden")
        os.chmod(directory, 0o700)
    # Keys must not travel with Time Machine backups. Best effort: tmutil is
    # absent in some sandboxes and an exclusion is not a security boundary.
    subprocess.run(["/usr/bin/tmutil", "addexclusion", str(RUNTIME)], capture_output=True, timeout=20)


def publish(path, raw):
    """Create-only, 0600, fsynced. Existing files are never replaced here."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def publish_json(path, value):
    publish(path, json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def replace_json(path, value):
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    publish_json(temp, value)
    os.replace(temp, path)


def private_file(path):
    info = path.lstat()
    if (path.is_symlink() or not path.is_file() or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        raise ValueError("private_runtime_file_required")
    return path


def read_settings():
    if not SETTINGS.exists():
        return {"version": 1, "modelOriginAllowlist": []}
    value = json.loads(private_file(SETTINGS).read_bytes())
    allow = value.get("modelOriginAllowlist")
    if (set(value) != {"version", "modelOriginAllowlist"} or value["version"] != 1 or not isinstance(allow, list)
            or any(not isinstance(v, str) or not ORIGIN.fullmatch(v) for v in allow)):
        raise ValueError("invalid_ai_settings")
    return value


def set_model_origins(origins):
    ensure_private_tree()
    origins = sorted(set(origins))
    if any(not ORIGIN.fullmatch(v) for v in origins):
        raise ValueError("exact_https_origin_required")
    replace_json(SETTINGS, {"version": 1, "modelOriginAllowlist": origins})
    return {"modelOriginAllowlist": origins}


def pi_configured():
    if not PI_CONFIG.exists():
        return None
    config, _ = lima_control.read_pi_config(private_file(PI_CONFIG), private_file(PI_KEY))
    return config


def pandas_configured():
    if not PANDAS_CONFIG.exists():
        return None
    return lima_control.read_pandas_config(private_file(PANDAS_CONFIG), private_file(PANDAS_KEY))


# ---------------------------------------------------------------- Django env

def codex_env():
    """Opt-in per installation. No image tag, CLI path, host or URL in operator settings."""
    if not CODEX_SETTINGS.exists():
        return {}
    cfg = json.loads(private_file(CODEX_SETTINGS).read_bytes())
    if (not isinstance(cfg, dict) or set(cfg) - {"datasets"} != {"version", "previewImage", "write"}
            or type(cfg["version"]) is not int or cfg["version"] != 1
            or type(cfg["write"]) is not bool or type(cfg.get("datasets", False)) is not bool):
        raise ValueError("invalid_codex_settings")
    image = cfg["previewImage"]
    # The consumer can continue draining sealed files after writes are disabled.
    if image is not None and (not isinstance(image, str) or not re.fullmatch("sha256:[a-f0-9]{64}", image)):
        raise ValueError("fixed_codex_preview_image_required")
    if cfg["write"] and not image:
        raise ValueError("codex_preview_image_required")
    env = {"TERUISI_CODEX_ARTIFACT_WRITE": str(cfg["write"]).lower(),
           "AI_CODEX_DATASET_ENABLED": str(cfg.get("datasets", False)).lower()}
    if image:
        env.update(TERUISI_CODEX_PREVIEW_IMAGE=image, TERUISI_CODEX_PREVIEW_HEARTBEAT=str(PREVIEW_READY))
    return env


def django_env(role):
    """Extra environment for the AI services. Paths and identities only."""
    if role not in {"ai_reader", "ai_writer"}:
        raise ValueError("ai_role_required")
    env = {"AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST": ",".join(read_settings()["modelOriginAllowlist"])}
    if role == "ai_writer":
        pi = pi_configured()
        pandas = pandas_configured()
        if pi:
            env.update(codex_env())
        env.update({
            "PI_RUNNER_HMAC_KEY_FILE": str(PI_KEY) if pi else "",
            "PI_RUNNER_HMAC_SECRET": "",
            "PI_SKILL_VERSION": pi["skillVersion"] if pi else "",
            "PI_GATEWAY_URL": f"http://127.0.0.1:{GATEWAY_PORT}/api/ai/pi/gateway" if pi else "",
            "TERUISI_PANDAS_RUNNER_KEY_FILE": str(PANDAS_KEY) if pandas else "",
            "TERUISI_PANDAS_RUNNER_IMAGE": pandas["image"] if pandas else "",
        })
    return env


# ---------------------------------------------------------------- VM

def preflight(lima):
    """The exact Broker.preflight isolation predicate, plus VM clock drift."""
    state = lima.status()
    if not state or state.get("status") != "Running":
        raise ValueError("lima_vm_not_running")
    raw = lima.user(["/usr/bin/docker", "info", "--format", "{{json .}}"], timeout=30, docker=True)
    info = json.loads(raw)
    security = " ".join(info.get("SecurityOptions", []))
    checks = {
        "OSType": info.get("OSType") == "linux", "rootless": "rootless" in security, "seccomp": "seccomp" in security,
        "CgroupVersion": info.get("CgroupVersion") == "2", "CgroupDriver": info.get("CgroupDriver") == "systemd",
        **{k: info.get(k) is True for k in ("MemoryLimit", "SwapLimit", "PidsLimit", "CpuCfsQuota")},
    }
    failed = sorted(k for k, ok in checks.items() if not ok)
    if failed:
        raise ValueError("rootless_isolation_unavailable:" + ",".join(failed))
    drift = clock_drift(lima)
    if abs(drift) > MAX_CLOCK_DRIFT_SECONDS:
        # After macOS sleep the guest clock can lag; HMAC windows are 60s.
        lima.root(["/usr/bin/date", "-u", "-s", "@" + str(int(time.time()))], timeout=15)
        drift = clock_drift(lima)
        if abs(drift) > MAX_CLOCK_DRIFT_SECONDS:
            raise ValueError("vm_clock_drift")
    return {"isolation": "verified", "clockDriftSeconds": round(drift, 2), "architecture": info.get("Architecture"),
            "dockerVersion": info.get("ServerVersion")}


def clock_drift(lima):
    before = time.time()
    guest = float(lima.user(["/usr/bin/date", "+%s.%N"], timeout=15).decode().strip())
    after = time.time()
    return guest - (before + after) / 2


def provision(lima):
    script_dir = Path(__file__).resolve().parent / "lima"
    root = lima.root(["/usr/bin/bash", "-s"], stdin=(script_dir / "provision-root.sh").read_bytes(), timeout=900)
    user = lima.user(["/usr/bin/bash", "-s"], stdin=(script_dir / "provision-rootless.sh").read_bytes(), timeout=300)
    if b"root_provisioned" not in root or b"rootless_provisioned" not in user:
        raise ValueError("provision_result_unknown")
    return {"provisioned": True, **preflight(lima)}


def require_image(lima, image, entrypoint):
    inspected = json.loads(lima.user(["/usr/bin/docker", "image", "inspect", image], timeout=20, docker=True))[0]
    if (inspected.get("Id") != image or inspected.get("Os") != "linux"
            or inspected["Config"].get("Volumes") or inspected["Config"].get("Entrypoint") != entrypoint):
        raise ValueError("reviewed_exact_image_required")
    return inspected


# ---------------------------------------------------------------- prepare & upgrade

def _pi_source_archive():
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz", format=tarfile.GNU_FORMAT) as bundle:
        for file in sorted((BACKEND / "pi_runner").rglob("*")):
            if not file.is_file() or "__pycache__" in file.parts or file.name.startswith("test_"):
                continue
            if file.is_symlink() or file.stat().st_nlink != 1:
                raise ValueError("unsafe_runner_source")
            bundle.add(file, arcname=file.relative_to(BACKEND).as_posix(), recursive=False)
    return archive.getvalue()


def prepare_pi(lima, image, skill_version, authority_epoch, cutover_id):
    """macOS port of tools/pi_agent_prepare_runtime.py; same Linux half."""
    from pi_runner.install_linux import source_digest
    from pi_runner.skills import build
    sys.path.insert(0, str(REPO / "tools"))
    from pi_agent_prepare_runtime import LINUX_PREPARE
    if (not re.fullmatch(r"sha256:[a-f0-9]{64}", image) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", skill_version)
            or not authority_epoch or not cutover_id):
        raise ValueError("exact_reviewed_runtime_identity_required")
    digest = source_digest()
    build(BACKEND / "pi_runner/bundled_skills" / skill_version)
    ensure_private_tree()
    if any(p.exists() for p in (PI_CONFIG, PI_KEY, PI_INTENT)):
        raise ValueError("existing_or_unknown_pi_preparation_retained")
    preflight(lima)
    require_image(lima, image, ["node", "/opt/pi/entrypoint.mjs"])
    operation = uuid.uuid4().hex
    publish_json(PI_INTENT, {"operationId": operation, "at": datetime.now(timezone.utc).isoformat(),
                             "sourceSha256": digest, "image": image})
    key = os.urandom(32)
    publish(PI_KEY, key)
    raw_archive = _pi_source_archive()
    payload = {"operationId": operation, "namespace": lima_control.PI_NAMESPACE, "image": image, "sourceSha256": digest,
               "key": base64.b64encode(key).decode(), "archive": base64.b64encode(raw_archive).decode()}
    try:
        raw = lima.user(["/usr/bin/python3", "-I", "-B", "-c", LINUX_PREPARE],
                        stdin=json.dumps(payload).encode(), timeout=180)
    except ValueError as error:
        raise ValueError("pi_preparation_outcome_unknown_inspect_intent") from error
    finally:
        payload = None
    report = json.loads(raw.decode().splitlines()[-1])
    if not report.get("prepared") or report.get("started") is not False or report.get("sourceSha256") != digest:
        raise ValueError("pi_preparation_result_unknown")
    config = {"version": 1, "enabled": True, "keyFileSha256": hashlib.sha256(PI_KEY.read_bytes()).hexdigest(),
              "channelKeySha256": hashlib.sha256(key).hexdigest(), "skillVersion": skill_version,
              "authorityEpoch": authority_epoch, "cutoverId": cutover_id, "runnerImage": image, "runnerSourceSha256": digest}
    publish_json(PI_CONFIG, config)
    publish_json(CONFIG / "pi-agent-prepared.json", {"operationId": operation, **report,
                 "configSha256": hashlib.sha256(PI_CONFIG.read_bytes()).hexdigest()})
    return {"prepared": True, "started": False, "sourceSha256": digest, "image": image, "operationId": operation}


def _invoke_pi_upgrade(lima, value):
    sys.path.insert(0, str(REPO / "tools"))
    from pi_agent_upgrade_runtime import LINUX, UPGRADE_ACTIONS, linux_failure
    action = value.get("action")
    if not isinstance(action, str) or action not in UPGRADE_ACTIONS:
        raise ValueError("invalid_pi_upgrade_action")
    argv = lima.user_argv(["/usr/bin/python3", "-I", "-B", "-c", LINUX])
    completed = lima._run(argv, input=json.dumps(value).encode(), capture_output=True, timeout=180, env=lima.host_env())
    stderr = getattr(completed, "stderr", b"") or b""
    if completed.returncode:
        diag = linux_failure(stderr, action)
        reason = diag["reason"] if diag else "linux_failure_unknown"
        raise ValueError(f"pi_upgrade_{action}_failed:{reason}")
    records = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
    if len(records) != 1 or not isinstance(records[0], dict) or linux_failure(stderr, action) is not None:
        raise ValueError("pi_source_upgrade_response_unknown")
    return records[0]


def upgrade_pi(lima, *, image=None, skill_version=None):
    """Controlled Mac Runner source/image upgrade via pi_runner.runtime_upgrade."""
    from pi_runner.install_linux import source_digest
    from pi_runner.skills import build
    if not PI_CONFIG.exists() or not PI_KEY.exists():
        raise ValueError("pi_not_configured")
    old_raw = private_file(PI_CONFIG).read_bytes()
    old_config, _ = lima_control.read_pi_config(PI_CONFIG, private_file(PI_KEY))
    target_image = image or old_config["runnerImage"]
    target_skill_version = skill_version or old_config["skillVersion"]
    if (not re.fullmatch(r"sha256:[a-f0-9]{64}", target_image)
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", target_skill_version)):
        raise ValueError("exact_reviewed_runtime_identity_required")
    if pi_worker_owned():
        raise ValueError("stop_pi_worker_first")
    new_sha = source_digest()
    old_sha = old_config["runnerSourceSha256"]
    if (new_sha == old_sha and target_image == old_config["runnerImage"]
            and target_skill_version == old_config["skillVersion"]):
        lima_control.pi_control("probe", PI_CONFIG, PI_KEY, lima)
        return {"upgraded": False, "alreadyCurrent": True, "sourceSha256": new_sha, "image": target_image}
    build(BACKEND / "pi_runner/bundled_skills" / target_skill_version)
    ensure_private_tree()
    preflight(lima)
    require_image(lima, target_image, ["node", "/opt/pi/entrypoint.mjs"])
    upgrades_root = CONFIG / "pi-agent-upgrades"
    upgrades_root.mkdir(mode=0o700, exist_ok=True)
    if upgrades_root.is_symlink():
        raise ValueError("runtime_links_forbidden")
    os.chmod(upgrades_root, 0o700)
    plan_dir = upgrades_root / new_sha
    plan_dir.mkdir(mode=0o700, exist_ok=True)
    if plan_dir.is_symlink():
        raise ValueError("runtime_links_forbidden")
    os.chmod(plan_dir, 0o700)
    prepared_path = plan_dir / "prepared.json"
    intent_path = plan_dir / "intent.json"
    result_path = plan_dir / "result.json"
    if intent_path.exists() and not result_path.exists():
        raise ValueError("previous_pi_upgrade_incomplete")
    base_ctx = {
        "namespace": lima_control.PI_NAMESPACE,
        "unitName": lima_control.PI_UNIT,
        "unitPath": "/home/teruisi-pandas/.config/systemd/user/" + lima_control.PI_UNIT,
        "releaseParent": lima_control.PI_RELEASES.rstrip("/"),
        "port": lima_control.PI_PORT,
        "oldSourceSha256": old_sha,
        "newSourceSha256": new_sha,
        "oldImage": old_config["runnerImage"],
        "newImage": target_image,
        "channelKeySha256": old_config["channelKeySha256"],
        "windowsConfigSha256": hashlib.sha256(old_raw).hexdigest(),
        "windowsKeyFileSha256": old_config["keyFileSha256"],
    }
    if prepared_path.exists():
        saved = json.loads(private_file(prepared_path).read_bytes())
        operation = saved["operationId"]
        plan_sha = saved["planSha256"]
        checked = _invoke_pi_upgrade(lima, {"action": "check", "operationId": operation, "planSha256": plan_sha, **base_ctx})
        if checked.get("planSha256") != plan_sha:
            raise ValueError("prepared_upgrade_binding_changed")
    else:
        operation = uuid.uuid4().hex
        prepared = _invoke_pi_upgrade(lima, {
            "action": "prepare", "operationId": operation, **base_ctx,
            "archive": base64.b64encode(_pi_source_archive()).decode(),
        })
        plan_sha = prepared["planSha256"]
        publish_json(prepared_path, {"operationId": operation, "planSha256": plan_sha, "plan": prepared["plan"],
                                     "at": datetime.now(timezone.utc).isoformat()})
    publish_json(intent_path, {"operationId": operation, "planSha256": plan_sha,
                               "at": datetime.now(timezone.utc).isoformat()})
    lima_control.pi_control("stop", PI_CONFIG, PI_KEY, lima)
    applied = _invoke_pi_upgrade(lima, {"action": "apply", "operationId": operation, "planSha256": plan_sha, **base_ctx})
    if not applied.get("upgraded") or applied.get("sourceSha256") != new_sha or applied.get("image") != target_image:
        raise ValueError("pi_upgrade_apply_result_unknown")
    new_config = {**old_config, "skillVersion": target_skill_version,
                  "runnerImage": target_image, "runnerSourceSha256": new_sha}
    replace_json(PI_CONFIG, new_config)
    probe = lima_control.pi_control("probe", PI_CONFIG, PI_KEY, lima)
    publish_json(result_path, {**applied, "configSha256": hashlib.sha256(PI_CONFIG.read_bytes()).hexdigest(),
                               "completedAt": datetime.now(timezone.utc).isoformat()})
    return {"upgraded": True, "operationId": operation, "oldSourceSha256": old_sha,
            "sourceSha256": new_sha, "image": target_image, "skillVersion": target_skill_version, "probe": probe}


LINUX_RECONCILE_FROZEN_HOLDS = r'''
import fcntl, json, os, pathlib, re, sqlite3, stat, subprocess, sys
v = json.load(sys.stdin)
if os.getuid() != 1000 or v.get('namespace') != 'pi-agent-v1':
    raise ValueError('fixed_reconcile_owner_required')
root = pathlib.Path(v['releaseRoot'])
ledger = root / 'state/ledger.sqlite3'
info = ledger.lstat()
if not stat.S_ISREG(info.st_mode) or info.st_uid != 1000 or info.st_mode & 0o077 or info.st_nlink != 1:
    raise ValueError('private_ledger_required')
def enc(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(',', ':'), sort_keys=True).encode('utf-8')
if not v.get('apply'):
    db = sqlite3.connect(f'file:{ledger}?mode=ro', uri=True)
    try:
        rows = db.execute(
            "SELECT s.workspace, s.identity, s.container, s.volume, s.status, s.seq, s.container_id, w.value "
            "FROM sessions s JOIN workspace_values w ON w.workspace = s.workspace "
            "WHERE w.name = 'resumeHold' ORDER BY s.workspace"
        ).fetchall()
    finally:
        db.close()
    items = []
    for ws, raw_ident, container, volume, status, seq, cid, raw_hold in rows:
        ident = json.loads(raw_ident)
        hold = json.loads(raw_hold)
        items.append({
            'conversationId': ident['conversationId'],
            'workspacePrefix': ws[:12],
            'container': container,
            'volume': volume,
            'status': status,
            'seq': seq,
            'hasContainerId': bool(cid),
            'reason': hold.get('reason'),
        })
    print(json.dumps({'mode': 'observe', 'candidateCount': len(items), 'candidates': items}, sort_keys=True))
    raise SystemExit(0)

env_user = {
    'HOME': '/home/teruisi-pandas', 'PATH': '/usr/bin:/bin',
    'XDG_RUNTIME_DIR': '/run/user/1000', 'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/user/1000/bus',
}
active = subprocess.run(['/usr/bin/systemctl', '--user', 'show', 'teruisi-pi-runner.service', '--property=ActiveState', '--value'],
                        env=env_user, capture_output=True, check=True, timeout=20).stdout.decode().strip()
pid = subprocess.run(['/usr/bin/systemctl', '--user', 'show', 'teruisi-pi-runner.service', '--property=MainPID', '--value'],
                     env=env_user, capture_output=True, check=True, timeout=20).stdout.decode().strip()
if active != 'inactive' or pid != '0':
    raise ValueError('runner_must_be_stopped')
for proc in pathlib.Path('/proc').iterdir():
    if not proc.name.isdigit():
        continue
    try:
        cmd = (proc / 'cmdline').read_bytes().split(b'\0')
    except OSError:
        continue
    if b'pi_runner.server' in cmd:
        raise ValueError('runner_process_still_present')

lock_file = open(root / 'state/broker.lock', 'a+b')
fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
cfg = json.loads((root / 'config.json').read_bytes())
docker = cfg['docker']
docker_env = {'PATH': '/usr/bin:/bin', 'DOCKER_HOST': 'unix://' + cfg['socket'],
              'DOCKER_CONFIG': str(root / 'state/empty-docker-config')}
def dcmd(args):
    return subprocess.run([docker, *args], env=docker_env, capture_output=True, check=True, timeout=20).stdout

db = sqlite3.connect(ledger)
try:
    rows = db.execute(
        "SELECT s.workspace, s.identity, s.container, s.volume, s.status, s.seq, s.container_id, w.value "
        "FROM sessions s JOIN workspace_values w ON w.workspace = s.workspace "
        "WHERE w.name = 'resumeHold' ORDER BY s.workspace"
    ).fetchall()
    if len(rows) != v['confirmCount']:
        raise ValueError('confirm_count_mismatch')
    parsed = []
    seen_ids = set()
    for ws, raw_ident, container, volume, status, seq, cid, raw_hold in rows:
        if status != 'unknown':
            raise ValueError('unexpected_resume_hold_status')
        ident = json.loads(raw_ident)
        hold = json.loads(raw_hold)
        conv_id = ident['conversationId']
        seen_ids.add(conv_id)
        vol_meta = json.loads(dcmd(['volume', 'inspect', volume]))[0]
        vol_labels = vol_meta.get('Labels') or {}
        if vol_labels.get('teruisi.pi.workspace') != ws or vol_labels.get('teruisi.pi.namespace') != 'pi-agent-v1':
            raise ValueError('volume_owner_mismatch')
        present_id = None
        if cid and dcmd(['ps', '-aq', '--no-trunc', '--filter', 'id=' + cid]).strip():
            present_id = cid
        else:
            by_name = dcmd(['ps', '-aq', '--no-trunc', '--filter', 'name=^/' + container + '$']).decode().strip()
            if by_name:
                present_id = by_name
        if present_id:
            c_meta = json.loads(dcmd(['inspect', present_id]))[0]
            c_labels = (c_meta.get('Config') or {}).get('Labels') or {}
            if c_labels.get('teruisi.pi.workspace') != ws or c_labels.get('teruisi.pi.namespace') != 'pi-agent-v1':
                raise ValueError('container_owner_mismatch')
            if (c_meta.get('State') or {}).get('Running') is not False:
                raise ValueError('held_container_still_running')
        parsed.append((ws, ident, container, volume, cid, hold, present_id))
    if seen_ids != set(v['frozenSessionIds']):
        raise ValueError('frozen_session_set_mismatch')

    removed_count = 0
    removed_flags = {}
    for ws, ident, container, volume, cid, hold, present_id in parsed:
        removed = False
        if present_id:
            dcmd(['rm', present_id])
            if (dcmd(['ps', '-aq', '--filter', 'id=' + present_id]).strip()
                    or dcmd(['ps', '-aq', '--filter', 'name=^/' + container + '$']).strip()):
                raise ValueError('container_remove_unverified')
            removed = True
            removed_count += 1
        json.loads(dcmd(['volume', 'inspect', volume]))
        removed_flags[ws] = removed

    with db:
        for ws, ident, container, volume, cid, hold, present_id in parsed:
            removed = removed_flags[ws]
            next_seq = db.execute('SELECT COALESCE(MAX(event_seq),0)+1 FROM events WHERE workspace=?', (ws,)).fetchone()[0]
            event_item = {
                'type': 'resume_hold_reconciled_frozen',
                'reason': hold.get('reason'),
                'requestId': v['requestId'],
                'containerRemoved': removed,
                'volumePreserved': True,
                **{k: ident[k] for k in ('operationId', 'ownerId', 'conversationId', 'epoch', 'generation', 'seq')},
                'eventSeq': next_seq,
            }
            db.execute('INSERT INTO events VALUES (?,?,?,?)', (ws, next_seq, ident['operationId'], enc(event_item)))
            archived = {**hold, 'reconciledRequestId': v['requestId'], 'containerRemoved': removed}
            db.execute('INSERT OR REPLACE INTO workspace_values VALUES (?,?,?)', (ws, 'reconciledResumeHold', enc(archived)))
            db.execute("DELETE FROM workspace_values WHERE workspace=? AND name='resumeHold'", (ws,))
            db.execute("UPDATE sessions SET status='frozen', container_id=NULL WHERE workspace=? AND status='unknown'", (ws,))
    chk = db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
    if chk and int(chk[0]) != 0:
        raise ValueError('ledger_checkpoint_busy')
finally:
    db.close()
    lock_file.close()
print(json.dumps({
    'mode': 'apply', 'reconciled': len(parsed), 'requestId': v['requestId'],
    'containersRemoved': removed_count, 'volumesPreserved': len(parsed),
}, sort_keys=True))
'''


def reconcile_frozen_holds(lima, *, apply=False, confirm_count=None, frozen_session_ids=None, request_id=None):
    """Observe or reconcile stopped resumeHold shells whose Django sessions are already frozen."""
    config = pi_configured()
    if not config:
        raise ValueError("pi_not_configured")
    root = lima_control.PI_RELEASES + config["runnerSourceSha256"]
    payload = {"releaseRoot": root, "namespace": lima_control.PI_NAMESPACE, "apply": bool(apply)}
    if apply:
        if pi_worker_owned():
            raise ValueError("stop_pi_worker_first")
        if not isinstance(confirm_count, int) or confirm_count < 1:
            raise ValueError("positive_confirm_count_required")
        ids = sorted(set(frozen_session_ids or ()))
        if len(ids) != confirm_count or any(not isinstance(x, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", x) for x in ids):
            raise ValueError("exact_frozen_session_ids_required")
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", request_id):
            raise ValueError("valid_request_id_required")
        payload.update({"confirmCount": confirm_count, "frozenSessionIds": ids, "requestId": request_id})
    raw = lima.user(["/usr/bin/python3", "-I", "-B", "-c", LINUX_RECONCILE_FROZEN_HOLDS],
                    stdin=json.dumps(payload).encode(), timeout=120)
    return json.loads(raw.decode().splitlines()[-1])


PANDAS_INSTALL = r'''
import base64,io,json,sys,tarfile,tempfile
from pathlib import Path
v=json.load(sys.stdin)
with tempfile.TemporaryDirectory(prefix='pandas-prepare-') as staging:
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(v['archive'])),mode='r:gz') as archive:
        archive.extractall(staging,filter='data')
    sys.path.insert(0,staging)
    from pandas_runner.protocol import package_digest
    if package_digest()!=v['digest']:raise ValueError('pandas source changed')
    from pandas_runner.install_linux import install
    install(v['image'],v['digest'],base64.b64decode(v['key']))
    import subprocess
    subprocess.run(['/usr/bin/systemctl','--machine=teruisi-pandas@','--user','daemon-reload'],capture_output=True,check=True,timeout=20)
'''


def prepare_pandas(lima, image):
    from pandas_runner.protocol import package_digest
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise ValueError("exact_pandas_image_required")
    digest = package_digest()
    ensure_private_tree()
    if any(p.exists() for p in (PANDAS_CONFIG, PANDAS_KEY, PANDAS_INTENT)):
        raise ValueError("existing_or_unknown_pandas_preparation_retained")
    preflight(lima)
    require_image(lima, image, ["python", "-I", "-B", "/opt/entrypoint.py"])
    operation = uuid.uuid4().hex
    publish_json(PANDAS_INTENT, {"operationId": operation, "at": datetime.now(timezone.utc).isoformat(),
                                 "runnerSha256": digest, "image": image})
    key = os.urandom(32)
    publish(PANDAS_KEY, key)
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz", format=tarfile.GNU_FORMAT) as bundle:
        for file in sorted((BACKEND / "pandas_runner").glob("*.py")):
            if file.name.startswith("test_"):
                continue
            if file.is_symlink() or file.stat().st_nlink != 1:
                raise ValueError("unsafe_pandas_source")
            bundle.add(file, arcname="pandas_runner/" + file.name, recursive=False)
    payload = {"image": image, "digest": digest, "key": base64.b64encode(key).decode(),
               "archive": base64.b64encode(archive.getvalue()).decode()}
    try:
        raw = lima.root(["/usr/bin/python3", "-I", "-B", "-c", PANDAS_INSTALL], stdin=json.dumps(payload).encode(), timeout=120)
    except ValueError as error:
        raise ValueError("pandas_preparation_outcome_unknown_inspect_intent") from error
    finally:
        payload = None
    report = json.loads(raw.decode().splitlines()[-1])
    if report.get("status") != "installed_stopped" or report.get("runnerSha256") != digest or report.get("image") != image:
        raise ValueError("pandas_preparation_result_unknown")
    publish_json(PANDAS_CONFIG, {"version": 1, "image": image, "keySha256": hashlib.sha256(PANDAS_KEY.read_bytes()).hexdigest()})
    return {"prepared": True, "started": False, "runnerSha256": digest, "image": image, "operationId": operation}


# ---------------------------------------------------------------- tunnel

def _process_alive(pid):
    # A child started by this same process (long-lived supervisor) stays a
    # zombie until reaped, and kill(pid, 0) would keep reporting it alive.
    try:
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


PS_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "en_US.UTF-8"}  # otherwise non-ASCII paths are escaped


def _process_field(pid, field):
    completed = subprocess.run(["/bin/ps", "-o", field + "=", "-p", str(pid)], capture_output=True, timeout=10, env=PS_ENV)
    return completed.stdout.decode().strip() if completed.returncode == 0 else None


def _process_identity(pid):
    """(start time, exact command) of a live PID; guards against PID reuse."""
    return _process_field(pid, "lstart"), _process_field(pid, "command")


def _owned(receipt):
    pid = receipt.get("pid")
    return (isinstance(pid, int) and _process_alive(pid)
            and _process_identity(pid) == (receipt.get("startedAtProcess"), " ".join(receipt["argv"])))


def tunnel_argv(lima):
    # Lima's ssh.config multiplexes through a persistent ControlMaster. A
    # forward requested through it would outlive this process and could not be
    # stopped by it, so the tunnel always owns its own connection.
    return ["/usr/bin/ssh", "-F", str(lima.ssh_config()), "-N", "-o", "ControlMaster=no", "-o", "ControlPath=none",
            "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3", "-o", "ClearAllForwardings=no",
            "-R", f"127.0.0.1:{GATEWAY_PORT}:127.0.0.1:{GATEWAY_PORT}", "lima-" + lima.instance]


def tunnel_owned():
    """Return the receipt only when its PID is alive with the exact command."""
    if not TUNNEL_RECEIPT.exists():
        return None
    receipt = json.loads(private_file(TUNNEL_RECEIPT).read_bytes())
    return receipt if _owned(receipt) else None


def tunnel_check(lima):
    """Gateway reachability from inside the VM, as the broker account."""
    code = ("import urllib.request;r=urllib.request.build_opener(urllib.request.ProxyHandler({}))"
            f".open('http://127.0.0.1:{GATEWAY_PORT}/health/ready',timeout=5);print(r.status)")
    status = lima.user(["/usr/bin/python3", "-I", "-c", code], timeout=20).decode().strip()
    if status != "200":
        raise ValueError("gateway_tunnel_unreachable")
    return {"gatewayTunnel": "verified"}


def tunnel_start(lima):
    ensure_private_tree()
    if tunnel_owned():
        try:
            return tunnel_check(lima)
        except Exception:
            tunnel_stop()
    argv = tunnel_argv(lima)
    log = open(RUN / "gateway-tunnel.log", "ab")
    process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                               env=lima.host_env())
    log.close()
    TUNNEL_RECEIPT.unlink(missing_ok=True)
    publish_json(TUNNEL_RECEIPT, {"pid": process.pid, "argv": argv, "startedAtProcess": _process_field(process.pid, "lstart"),
                                  "startedAt": datetime.now(timezone.utc).isoformat()})
    deadline = time.monotonic() + 15
    while True:
        if process.poll() is not None:
            raise ValueError("gateway_tunnel_exited")
        try:
            return tunnel_check(lima)
        except ValueError:
            if time.monotonic() > deadline:
                raise
            time.sleep(.5)


def tunnel_stop():
    receipt = tunnel_owned()
    if receipt:
        os.kill(receipt["pid"], signal.SIGTERM)
        deadline = time.monotonic() + 10
        while _process_alive(receipt["pid"]):
            if time.monotonic() > deadline:
                raise ValueError("gateway_tunnel_stop_unknown")
            time.sleep(.2)
    TUNNEL_RECEIPT.unlink(missing_ok=True)
    return {"gatewayTunnel": "stopped"}


# ---------------------------------------------------------------- lifecycle

def start(lima):
    """VM preflight -> pandas -> Pi runner -> gateway tunnel. Stops at first failure."""
    result = {"preflight": preflight(lima)}
    if pandas_configured():
        result["pandas"] = lima_control.pandas_control("start", PANDAS_CONFIG, PANDAS_KEY, lima)
        lima_control.pandas_control("probe", PANDAS_CONFIG, PANDAS_KEY, lima)
        result["pandasSelfTest"] = lima_control.pandas_control("self-test", PANDAS_CONFIG, PANDAS_KEY, lima)
    if pi_configured():
        result["pi"] = lima_control.pi_control("start", PI_CONFIG, PI_KEY, lima)
    result["tunnel"] = tunnel_start(lima)
    return result


def stop(lima):
    """The Pi worker must already be stopped by the service stack."""
    if pi_worker_owned():
        raise ValueError("stop_pi_worker_first")
    if preview_owned():
        raise ValueError("stop_codex_preview_first")
    result = {}
    if pi_configured():
        result["pi"] = lima_control.pi_control("stop", PI_CONFIG, PI_KEY, lima)
    if pandas_configured():
        result["pandas"] = lima_control.pandas_control("stop", PANDAS_CONFIG, PANDAS_KEY, lima)
    result["tunnel"] = tunnel_stop()
    return result


def status(lima):
    state = lima.status()
    result = {"vm": state.get("status") if state else "missing", "piConfigured": bool(pi_configured()),
              "pandasConfigured": bool(pandas_configured()), "tunnel": bool(tunnel_owned()),
              "piWorker": bool(pi_worker_owned()), "codexPreview": bool(preview_owned()),
              "modelOriginAllowlist": read_settings()["modelOriginAllowlist"]}
    if result["piConfigured"]:
        try:
            result["piProbe"] = lima_control.pi_control("probe", PI_CONFIG, PI_KEY, lima)
        except (OSError, ValueError) as error:
            result["piProbe"] = {"error": type(error).__name__}
    if result["pandasConfigured"]:
        try:
            result["pandasProbe"] = lima_control.pandas_control("probe", PANDAS_CONFIG, PANDAS_KEY, lima)
        except (OSError, ValueError) as error:
            result["pandasProbe"] = {"error": type(error).__name__}
    return result


# ---------------------------------------------------------------- Codex validation worker

def preview_owned():
    if PREVIEW_RECEIPT.exists():
        receipt = json.loads(private_file(PREVIEW_RECEIPT).read_bytes())
        if _owned(receipt):
            return receipt
    return None


def preview_ready(receipt):
    if not receipt or not PREVIEW_READY.exists():
        return False
    marker = private_file(PREVIEW_READY)
    return (0 <= time.time() - marker.stat().st_mtime <= 150
            and json.loads(marker.read_bytes()) == [receipt["pid"], receipt["image"]])


def stop_preview(timeout=160):
    receipt = preview_owned()
    if receipt:
        os.kill(receipt["pid"], signal.SIGTERM)  # drain the one in-flight conversion
        deadline = time.monotonic() + timeout
        while _owned(receipt):
            if time.monotonic() >= deadline:
                raise ValueError("codex_preview_stop_unknown")
            time.sleep(.5)
    PREVIEW_RECEIPT.unlink(missing_ok=True)
    PREVIEW_READY.unlink(missing_ok=True)


def ensure_preview(python, env, logs_dir, *, restart=False):
    image = env.get("TERUISI_CODEX_PREVIEW_IMAGE")
    previous = preview_owned()
    if previous and (restart or previous["image"] != image):
        stop_preview()
        previous = None
    if not image:
        return
    if previous:
        if preview_ready(previous):
            return
        stop_preview()
        previous = None
    if (env.get("TERUISI_DJANGO_PROCESS_ROLE") != "ai_writer" or
            env.get("TERUISI_CODEX_PREVIEW_HEARTBEAT") != str(PREVIEW_READY)
            or not re.fullmatch("sha256:[a-f0-9]{64}", image)):
        raise ValueError("invalid_codex_preview_environment")
    ensure_private_tree()
    PREVIEW_READY.unlink(missing_ok=True)
    argv = [str(python), "-u", "-B", "manage.py", "codex_validate", "--lima", "--image", image]
    checked = subprocess.run([*argv, "--probe"], cwd=BACKEND, env=env, timeout=165, capture_output=True)
    if checked.returncode or checked.stdout.strip().splitlines()[-1:] != [b"preview_ready"]:
        raise ValueError("codex_preview_probe_failed")
    with open(Path(logs_dir) / "ai.codex-preview.log", "ab") as log:
        process = subprocess.Popen(argv, cwd=BACKEND, env=env, stdin=subprocess.DEVNULL,
                                   stdout=log, stderr=log, start_new_session=True)
    receipt = {"pid": process.pid, "argv": argv, "image": image,
               "startedAtProcess": _process_field(process.pid, "lstart")}
    replace_json(PREVIEW_RECEIPT, receipt)
    deadline = time.monotonic() + 40
    while process.poll() is None and time.monotonic() < deadline:
        if preview_ready(receipt) and _owned(receipt):
            return
        time.sleep(.25)
    raise ValueError("codex_preview_start_unconfirmed")


# ---------------------------------------------------------------- Pi worker

def pi_worker_argv(python, token):
    return [str(python), "-u", "-B", "-m", "ai_assistant.pi_worker",
            "--control-file", str(PI_WORKER_CONTROL), "--control-token", token]


def pi_worker_owned():
    if not PI_WORKER_RECEIPT.exists():
        return None
    receipt = json.loads(private_file(PI_WORKER_RECEIPT).read_bytes())
    return receipt if _owned(receipt) else None


def start_pi_worker(python, env, logs_dir):
    """Start the independent Pi queue with the exact ai_writer environment.

    `env` is the AI writer environment the service stack already built
    (database URL with application_name teruisi_ai_pi_queue, authority,
    secrets) merged with django_env("ai_writer").
    """
    config = pi_configured()
    if not config:
        return {"piWorker": "not_configured"}
    if pi_worker_owned():
        lima_control.pi_control("probe", PI_CONFIG, PI_KEY)
        return {"piWorker": "running"}
    if env.get("TERUISI_DJANGO_PROCESS_ROLE") != "ai_writer" or env.get("PI_RUNNER_HMAC_KEY_FILE") != str(PI_KEY):
        raise ValueError("ai_writer_environment_required")
    lima_control.pi_control("probe", PI_CONFIG, PI_KEY)
    check = subprocess.run([str(python), "-B", "-m", "ai_assistant.pi_worker", "--check"], cwd=BACKEND, env=env,
                           capture_output=True, timeout=120)
    lines = check.stdout.decode().strip().splitlines()
    value = json.loads(lines[-1]) if check.returncode == 0 and lines else {}
    if (value.get("status") != "verified" or value.get("providerCalls") != 0
            or value.get("skillVersion") != config["skillVersion"]):
        raise ValueError("pi_queue_preflight_failed")
    ensure_private_tree()
    token = uuid.uuid4().hex
    Path(str(PI_WORKER_CONTROL) + ".stopped").unlink(missing_ok=True)
    PI_WORKER_CONTROL.unlink(missing_ok=True)
    publish_json(PI_WORKER_CONTROL, {"version": 1, "token": token, "intent": "running"})
    argv = pi_worker_argv(python, token)
    logs_dir = Path(logs_dir)
    with open(logs_dir / "ai.pi-worker.stdout.log", "ab") as out, open(logs_dir / "ai.pi-worker.stderr.log", "ab") as err:
        process = subprocess.Popen(argv, cwd=BACKEND, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                   start_new_session=True)
    PI_WORKER_RECEIPT.unlink(missing_ok=True)
    publish_json(PI_WORKER_RECEIPT, {"pid": process.pid, "argv": argv, "startedAtProcess": _process_field(process.pid, "lstart"),
                                     "startedAt": datetime.now(timezone.utc).isoformat()})
    time.sleep(2)
    if process.poll() is not None:
        raise ValueError("pi_worker_exited_at_start")
    return {"piWorker": "started", "pid": process.pid}


def stop_pi_worker(timeout=45):
    receipt = pi_worker_owned()
    if not receipt:
        PI_WORKER_RECEIPT.unlink(missing_ok=True)
        return {"piWorker": "stopped"}
    control = json.loads(private_file(PI_WORKER_CONTROL).read_bytes())
    if set(control) != {"version", "token", "intent"} or control["version"] != 1:
        raise ValueError("invalid_pi_worker_control")
    replace_json(PI_WORKER_CONTROL, {"version": 1, "token": control["token"], "intent": "stop"})
    deadline = time.monotonic() + timeout
    while _process_alive(receipt["pid"]):
        if time.monotonic() > deadline:
            raise ValueError("pi_queue_stop_unknown_writer_and_runner_preserved")
        time.sleep(.25)
    stopped = json.loads(Path(str(PI_WORKER_CONTROL) + ".stopped").read_bytes())
    if stopped != {"version": 1, "token": control["token"], "status": "stopped"}:
        raise ValueError("pi_queue_stop_receipt_mismatch")
    PI_WORKER_RECEIPT.unlink(missing_ok=True)
    return {"piWorker": "stopped"}


# ---------------------------------------------------------------- CLI

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--instance", default=lima_control.INSTANCE)
    parser.add_argument("--limactl")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("provision", "preflight", "start", "stop", "status", "tunnel-check"):
        sub.add_parser(name)
    pi = sub.add_parser("prepare-pi")
    pi.add_argument("--image", required=True)
    pi.add_argument("--skill-version", default="1.0.0")
    pi.add_argument("--authority-epoch", required=True)
    pi.add_argument("--cutover-id", required=True)
    up_pi = sub.add_parser("upgrade-pi")
    up_pi.add_argument("--image")
    up_pi.add_argument("--skill-version")
    holds = sub.add_parser("reconcile-frozen-holds")
    holds.add_argument("--apply", action="store_true")
    holds.add_argument("--confirm-count", type=int)
    holds.add_argument("--frozen-session-id", action="append", default=[])
    holds.add_argument("--request-id")
    pandas = sub.add_parser("prepare-pandas")
    pandas.add_argument("--image", required=True)
    origins = sub.add_parser("set-model-origins")
    origins.add_argument("origin", nargs="*")
    env = sub.add_parser("django-env")
    env.add_argument("--role", required=True, choices=["ai_reader", "ai_writer"])
    args = parser.parse_args(argv)
    lima = Lima(args.instance, args.limactl)
    actions = {
        "provision": lambda: provision(lima), "preflight": lambda: preflight(lima),
        "start": lambda: start(lima), "stop": lambda: stop(lima), "status": lambda: status(lima),
        "tunnel-check": lambda: tunnel_check(lima),
        "prepare-pi": lambda: prepare_pi(lima, args.image, args.skill_version, args.authority_epoch, args.cutover_id),
        "upgrade-pi": lambda: upgrade_pi(lima, image=args.image, skill_version=args.skill_version),
        "reconcile-frozen-holds": lambda: reconcile_frozen_holds(
            lima, apply=args.apply, confirm_count=args.confirm_count,
            frozen_session_ids=args.frozen_session_id, request_id=args.request_id),
        "prepare-pandas": lambda: prepare_pandas(lima, args.image),
        "set-model-origins": lambda: set_model_origins(args.origin),
        "django-env": lambda: django_env(args.role),
    }
    try:
        print(json.dumps(actions[args.action](), ensure_ascii=False, sort_keys=True))
    except Exception as error:  # fixed error code on stdout; detail on stderr only
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        print(json.dumps({"error": "ai_runtime_failed_closed", "action": args.action}))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
