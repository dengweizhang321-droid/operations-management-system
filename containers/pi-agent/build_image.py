"""Reproducible independent image build (tar context over stdin, no mounts).

Two builder transports reach the same rootless Docker account
(teruisi-pandas, UID 1000): Windows -> WSL (`--transport wsl`, amd64) and
macOS -> Lima VM (`--transport lima`, arm64 on Apple silicon).

Prepare an Office cache on a matching connected Linux build host. Use a
fresh directory outside the image sources for each architecture and Python
version. From the repository root:

    python3 -I -m pip download --require-hashes --only-binary=:all: -d "$CACHE" -r containers/pi-agent/office-requirements.txt
    python3 -I containers/pi-agent/fetch_cjk.py "$CACHE"

Pass --office-assets "$CACHE" to the usual build. Only allowlisted wheels,
NotoSansSC.ttf and OFL.txt are staged. Cache misses and digest mismatches
fail closed. For npm ci, use prepare_npm_assets.py and --npm-assets.
When all asset arguments are supplied, runtime archives must already be
present and Docker build steps use --network=none. Stage the pinned base
image in the builder beforehand.
"""
import argparse
import base64
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile


SOURCE_DIRS = ("containers/pi-agent", "backend/pi_runner/bundled_skills")
IGNORED = {"__pycache__", "node_modules"}
# teruisi.pi.codex is intentionally absent here: its expected value is read
# from runtime-lock.json's codex.version at verification time (see main()),
# not hardcoded a second time alongside the Dockerfile ARG/LABEL plumbing.
REQUIRED_LABELS = {"teruisi.pi.workspace": "2", "teruisi.pi.native-capabilities": "1", "teruisi.pi.local-restore": "1"}

# Keep v1's exact label set in the receipt for existing consumers.
ARTIFACT_LABELS = {"teruisi.pi.artifacts": "2", "teruisi.pi.artifact-parts": "1"}

# Top-level node/uv/codex entries in runtime-lock.json are linux/amd64.
# Other platforms replace exactly those three entries from lock["platforms"].
PLATFORMS = {"linux/amd64": ("x64", "amd64"), "linux/arm64": ("arm64", "arm64")}
PLATFORM_ENTRIES = ("node", "uv", "codex")
LIMA_DOCKER_ENV = ("HOME=/home/teruisi-pandas", "PATH=/usr/bin:/bin", "XDG_RUNTIME_DIR=/run/user/1000",
                   "DOCKER_HOST=unix:///run/user/1000/docker.sock")


def platform_lock(lock, platform):
    """Return the lock with node/uv/codex resolved for one platform.

    npm, Pi, the package lock and the multi-arch base image index are shared;
    an override must keep the same versions so one lock describes one runtime.
    """
    if platform not in PLATFORMS:
        raise ValueError("unsupported_pi_image_platform")
    if platform == "linux/amd64":
        return dict(lock)
    override = (lock.get("platforms") or {}).get(platform)
    if not isinstance(override, dict) or set(override) != set(PLATFORM_ENTRIES):
        raise ValueError("pi_image_platform_lock_incomplete")
    for name in PLATFORM_ENTRIES:
        if override[name].get("version") != lock[name]["version"]:
            raise ValueError("pi_image_platform_version_mismatch")
    if set(override["codex"]["binaries"]) != set(lock["codex"]["binaries"]):
        raise ValueError("pi_image_platform_binaries_mismatch")
    return {**lock, **{name: override[name] for name in PLATFORM_ENTRIES}}


def docker_prefix(transport, distribution, lima_instance, limactl):
    """Exact argv prefix that runs /usr/bin/docker as the rootless broker account."""
    if transport == "wsl":
        return ["wsl", "-d", distribution, "--exec", "/usr/bin/docker"]
    if transport == "lima":
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,40}", lima_instance):
            raise ValueError("invalid_lima_instance")
        return [limactl, "shell", lima_instance, "--", "sudo", "-n", "-u", "teruisi-pandas",
                "/usr/bin/env", "-i", *LIMA_DOCKER_ENV, "/usr/bin/docker"]
    raise ValueError("unsupported_builder_transport")


def checked(raw,integrity):
    actual='sha512-'+base64.b64encode(hashlib.sha512(raw).digest()).decode()
    if actual!=integrity:raise ValueError('runtime_integrity_mismatch')
    return raw


def fetch_codex_binaries(codex,asset_directory=None,arch='x64'):
    """Download (or reuse a cached asset), verify sha512 integrity, then
    extract and verify sha256 for exactly the three binaries listed in
    runtime-lock.json's codex.binaries. Rejects symlinks, hardlinks,
    absolute paths and `..` segments, same rule as node/npm archives."""
    asset=asset_directory/f'codex-{codex["version"]}-linux-{arch}-mirror.tgz' if asset_directory else None
    if asset and asset.is_file():raw=asset.read_bytes()
    else:
        with urllib.request.urlopen(codex['mirror'],timeout=120) as response:raw=response.read(200*1024*1024)
    checked(raw,codex['integrity'])
    if asset and not asset.exists():
        asset.parent.mkdir(parents=True,exist_ok=True)
        asset.write_bytes(raw)
    binaries={}
    with tarfile.open(fileobj=io.BytesIO(raw),mode='r:gz') as archive:
        members=archive.getmembers()
        if any(m.issym() or m.islnk() or m.isdev() or m.name.startswith('/') or '..' in m.name.split('/') for m in members):raise ValueError('unsafe_runtime_archive')
        wanted={'package/'+spec['path']:name for name,spec in codex['binaries'].items()}
        names_seen={}
        for member in members:
            if member.name not in wanted:continue
            names_seen[member.name]=names_seen.get(member.name,0)+1
        if any(count>1 for count in names_seen.values()):raise ValueError('unsafe_runtime_archive')
        found=set()
        for member in members:
            if member.name not in wanted:continue
            name=wanted[member.name]
            extracted=archive.extractfile(member)
            if extracted is None:raise ValueError('unsafe_runtime_archive')
            data=extracted.read()
            if hashlib.sha256(data).hexdigest()!=codex['binaries'][name]['sha256']:raise ValueError('codex_binary_changed')
            binaries[name]=data
            found.add(name)
        if found!=set(codex['binaries']):raise ValueError('codex_binary_changed')
    return binaries


def source_inputs(root):
    files = {}
    for directory in SOURCE_DIRS:
        folder = root / directory
        if not folder.is_dir() or folder.is_symlink():
            raise ValueError("invalid_pi_image_input_directory")
        for item in sorted(folder.rglob("*")):
            rel = item.relative_to(root)
            if any(part in IGNORED for part in rel.parts):
                continue
            if item.is_symlink() or not (item.is_dir() or item.is_file()):
                raise ValueError("invalid_pi_image_input")
            if item.is_file():
                files[rel.as_posix()] = item.read_bytes()
    return files


# The Pi runner source digest (backend/pi_runner/install_linux.py) decides
# whether a Pi upgrade is a new plan. An image-only change would otherwise
# keep the same digest and be refused as a second plan for one source, so the
# image inputs are pinned inside backend/pi_runner and must match here.
IMAGE_INPUTS_PIN = "backend/pi_runner/image-inputs.sha256"


def inputs_digest(files):
    manifest={name:hashlib.sha256(data).hexdigest() for name,data in files.items()}
    return manifest,hashlib.sha256(json.dumps(manifest,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def check_image_inputs_pin(root,inputs_sha256):
    pin=root/IMAGE_INPUTS_PIN
    pinned=pin.read_text(encoding='ascii').strip() if pin.is_file() else ''
    if pinned!=inputs_sha256:
        raise ValueError(f'pi_image_inputs_pin_stale: write {inputs_sha256} to {IMAGE_INPUTS_PIN}')


def office_assets(folder, requirements):
    """Stage only locked Office wheels and the exact two pinned font files.

    Passing --office-assets forces offline Office installation. Node/npm
    continue using the existing independent runtime asset contract.
    """
    if folder is None:
        return {}
    pins = {}
    for entry in requirements.decode('ascii').replace(chr(92) + chr(10), '').splitlines():
        if not entry.strip() or entry.startswith('#'):
            continue
        key, *hashes = entry.split()
        if not re.fullmatch(r'[A-Za-z0-9_-]+==[0-9a-z.]+', key) or not hashes:
            raise ValueError('invalid_office_lock')
        pins[key.lower().replace('-', '_')] = {h.removeprefix('--hash=sha256:') for h in hashes}
    if not pins or folder.is_symlink() or not folder.is_dir():
        raise ValueError('invalid_office_assets')
    assets, present = {}, set()
    for wheel in sorted(folder.glob('*.whl')):
        if (wheel.is_symlink() or not wheel.is_file() or wheel.stat().st_size > 100*1024*1024
                or not re.fullmatch(r'[a-zA-Z0-9_.+-]{1,240}\.whl', wheel.name)):
            raise ValueError('invalid_office_wheel')
        key = '=='.join(wheel.name.lower().split('-', 2)[:2])
        if key not in pins or key in present:
            raise ValueError('unexpected_office_wheel')
        raw = wheel.read_bytes()
        if hashlib.sha256(raw).hexdigest() not in pins[key]:
            raise ValueError('office_wheel_hash_mismatch')
        assets[wheel.name] = raw
        present.add(key)
    if present != set(pins):
        raise ValueError('missing_office_wheel')
    # fetch_cjk.py revalidates the exact digest and length inside the build.
    for name in ('NotoSansSC.ttf', 'OFL.txt'):
        path = folder / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
            raise ValueError('invalid_office_font')
        assets[name] = path.read_bytes()
    return assets


def stage_npm_assets(folder, lock, destination):
    """Keep the source lock immutable. Change only resolved URLs in the temporary lock."""
    destination.mkdir()
    if folder is None:
        return
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("invalid_npm_assets")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from prepare_npm_assets import entries, checked as checked_package
    finally:
        sys.path.pop(0)
    hashes = dict(entries(lock))
    paths = {}
    for sha, url in hashes.items():
        name = sha + ".tgz"
        (destination / name).write_bytes(checked_package(folder / name, sha))
        paths[url] = "file:/tmp/npm-assets/" + name
    data = json.loads(lock)
    for key, value in data["packages"].items():
        if key:
            value["resolved"] = paths[value["resolved"]]
    (destination / "package-lock.json").write_text(json.dumps(data), encoding="utf-8")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--distribution',default='TERUISI-Pandas');parser.add_argument('--tag',required=True)
    parser.add_argument('--asset-directory',type=Path);parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--uv-wheel',type=Path)
    parser.add_argument('--npm-assets', type=Path, help='Preverified npm dependency tarballs for offline ci')
    parser.add_argument('--office-assets', type=Path,
                        help='Fail-closed offline Office wheelhouse with NotoSansSC.ttf and OFL.txt')
    parser.add_argument('--source-commit')
    parser.add_argument('--source-tree')
    parser.add_argument('--platform',choices=sorted(PLATFORMS),default='linux/amd64')
    parser.add_argument('--transport',choices=['wsl','lima'],default='wsl')
    parser.add_argument('--lima-instance',default='teruisi-ai')
    parser.add_argument('--limactl',default='limactl')
    args=parser.parse_args()
    node_arch,docker_arch=PLATFORMS[args.platform]
    docker=docker_prefix(args.transport,args.distribution,args.lima_instance,args.limactl)
    if not re.fullmatch(r'pi-[a-z0-9-]+:[a-z0-9.-]+',args.tag):raise ValueError('isolated_pi_tag_required')
    if args.source_commit is not None or args.source_tree is not None:
        if not all(re.fullmatch(r'[a-f0-9]{40}', v or '') for v in (args.source_commit,args.source_tree)):
            raise ValueError('frozen_pi_image_source_required')
    root=Path(__file__).resolve().parents[2]
    files=source_inputs(root)
    lock=platform_lock(json.loads(files['containers/pi-agent/runtime-lock.json']),args.platform)
    input_manifest,inputs_sha256=inputs_digest(files)
    check_image_inputs_pin(root,inputs_sha256)
    office = office_assets(args.office_assets, files['containers/pi-agent/office-requirements.txt'])
    offline = bool(args.npm_assets and args.office_assets and args.asset_directory and args.uv_wheel)
    if offline:
        for name in (f'node-linux-{node_arch}-{lock["node"]["version"]}-mirror.tgz',
                     f'npm-{lock["npm"]["version"]}-mirror.tgz',
                     f'codex-{lock["codex"]["version"]}-linux-{node_arch}-mirror.tgz'):
            if not (args.asset_directory / name).is_file():
                raise ValueError('missing_offline_runtime_asset')
    assets={}
    for name in ['node','npm']:
        metadata=lock[name]
        asset=args.asset_directory/(f'{"node-linux-"+node_arch if name=="node" else "npm"}-{metadata["version"]}-mirror.tgz') if args.asset_directory else None
        if asset and asset.is_file():raw=asset.read_bytes()
        else:
            with urllib.request.urlopen(metadata['mirror'],timeout=120) as response:raw=response.read(100*1024*1024)
        assets[name]=checked(raw,metadata['integrity'])
        if asset and not asset.exists():
            asset.parent.mkdir(parents=True,exist_ok=True)
            asset.write_bytes(raw)
    if args.uv_wheel:uv_raw=args.uv_wheel.read_bytes()
    else:
        with urllib.request.urlopen(lock['uv']['url'],timeout=120) as response:uv_raw=response.read(60*1024*1024)
    if len(uv_raw)!=lock['uv']['sizeBytes'] or hashlib.sha256(uv_raw).hexdigest()!=lock['uv']['sha256']:raise ValueError('uv_integrity_mismatch')
    with zipfile.ZipFile(io.BytesIO(uv_raw)) as archive:uv_binary=archive.read(lock['uv']['binaryPath'])
    if hashlib.sha256(uv_binary).hexdigest()!=lock['uv']['binarySha256']:raise ValueError('uv_binary_changed')
    codex=lock['codex']
    codex_binaries=fetch_codex_binaries(codex,args.asset_directory,node_arch)
    with tempfile.TemporaryDirectory(prefix='pi-image-') as temp:
        context=Path(temp)
        (context/'.pi-build').mkdir()
        stage_npm_assets(args.npm_assets, files['containers/pi-agent/package-lock.json'], context/'.pi-build'/'npm-assets')
        office_dir = context / '.pi-build' / 'office'
        office_dir.mkdir()
        for name, data in office.items():
            (office_dir / name).write_bytes(data)
        (context/'.pi-build'/'uv').write_bytes(uv_binary)
        codex_target=context/'.pi-build'/'codex';codex_target.mkdir(parents=True)
        for name,data in codex_binaries.items():(codex_target/name).write_bytes(data)
        # Every extracted entry is checked before extraction (no path traversal,
        # symlink or hardlink is accepted from an upstream package).
        for name,raw in assets.items():
            with tarfile.open(fileobj=io.BytesIO(raw),mode='r:gz') as archive:
                members=archive.getmembers()
                if any(m.issym() or m.islnk() or m.name.startswith('/') or '..' in m.name.split('/') for m in members):raise ValueError('unsafe_runtime_archive')
                target=context/'.pi-build'/name;target.mkdir(parents=True)
                for member in members:
                    if member.name=='package':continue
                    member.name=member.name.removeprefix('package/')
                    archive.extract(member,target,filter='data')
        for name,raw in files.items():
            target=context/name
            target.parent.mkdir(parents=True,exist_ok=True)
            target.write_bytes(raw)
        tarpath=context/'context.tar'
        with tarfile.open(tarpath,'w:gz',format=tarfile.GNU_FORMAT) as archive:
            for directory in ['.pi-build','containers','backend']:archive.add(context/directory,arcname=directory)
        platform_args=[] if args.platform=='linux/amd64' else ['--platform',args.platform]
        if offline:
            platform_args.append('--network=none')
        process=subprocess.run([*docker,'build','--pull=false',*platform_args,
            '--build-arg','PYTHON_BASE='+lock['baseImage'],'--build-arg','CODEX_VERSION='+codex['version'],
            '--file','containers/pi-agent/Dockerfile','--tag',args.tag,'-'],input=tarpath.read_bytes())
        if process.returncode:raise ValueError('image_build_failed')
    raw=subprocess.check_output([*docker,'image','inspect',args.tag],timeout=20)
    inspected=json.loads(raw)[0]
    labels=inspected['Config'].get('Labels') or {}
    # The codex label's expected value comes only from the lock (single
    # source of truth); REQUIRED_LABELS never repeats the version string.
    expected_labels={**REQUIRED_LABELS,'teruisi.pi.codex':codex['version']}
    if (not re.fullmatch(r'sha256:[a-f0-9]{64}',inspected.get('Id','')) or inspected.get('Os')!='linux'
            or inspected.get('Architecture')!=docker_arch
            or any(labels.get(key)!=value for key,value in ARTIFACT_LABELS.items())
            or any(labels.get(key)!=value for key,value in expected_labels.items())):
        raise ValueError('pi_image_contract_unverified')
    result={'version':'teruisi-pi-image-build-v1','sourceCommit':args.source_commit,'sourceTree':args.source_tree,
        'inputsSha256':inputs_sha256,'image':inspected['Id'],'tag':args.tag,'platform':args.platform,'labels':expected_labels,
        'offlineBuild':offline,'artifactLabels':ARTIFACT_LABELS, 'officeLockSha256':input_manifest['containers/pi-agent/office-requirements.txt'],
        'piVersion':lock['piVersion'],'runtimeLockSha256':input_manifest['containers/pi-agent/runtime-lock.json'],
        'packageLockSha256':input_manifest['containers/pi-agent/package-lock.json'],'nodeVersion':lock['node']['version'],
        'npmVersion':lock['npm']['version'],'uvVersion':lock['uv']['version'],'uvBinarySha256':lock['uv']['binarySha256'],'baseImage':lock['baseImage'],
        'codexVersion':codex['version'],'codexIntegrity':codex['integrity'],
        'codexBinarySha256':{name:spec['sha256'] for name,spec in codex['binaries'].items()}}
    with args.output.open('x',encoding='utf-8') as output:
        output.write(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result))


if __name__=='__main__':main()
