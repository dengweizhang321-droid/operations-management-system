"""Prepare verified tarballs from package-lock.json without installing packages.

python3 -I containers/pi-agent/prepare_npm_assets.py /path/to/empty/npm-packages
Pass the directory as --npm-assets to build_image.py.
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

MAX_TARBALL = 80 * 1024 * 1024


def entries(lock):
    for key, value in json.loads(lock)["packages"].items():
        if not key:
            continue
        url = value["resolved"]
        integrity = value["integrity"]
        if not url.startswith("https://registry.npmjs.org/") or not integrity.startswith("sha512-"):
            raise ValueError("npm_lock_source")
        sha = base64.b64decode(integrity[7:], validate=True).hex()
        if len(sha) != 128:
            raise ValueError("npm_lock_hash")
        yield sha, url


def checked(path, sha):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_TARBALL:
        raise ValueError("missing_or_invalid_npm_asset")
    raw = path.read_bytes()
    if hashlib.sha512(raw).hexdigest() != sha:
        raise ValueError("npm_asset_hash_mismatch")
    return raw


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache", type=Path)
    args = parser.parse_args()
    args.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.cache.is_symlink():
        raise ValueError("unsafe_cache")
    packages = dict(entries(Path(__file__).with_name("package-lock.json").read_bytes()))

    def fetch(entry):
        sha, url = entry
        target = args.cache / (sha + ".tgz")
        if not target.exists():
            with tempfile.NamedTemporaryFile(dir=args.cache) as tmp:
                subprocess.run(["curl", "-q", "-fsSL", "--proto", "=https", "--retry", "2", "--max-time", "120",
                                "--max-filesize", str(MAX_TARBALL), "-o", tmp.name, url], check=True)
                target.write_bytes(checked(Path(tmp.name), sha))
        checked(target, sha)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(fetch, packages.items()))
    print("Verified npm tarballs:", len(packages))


if __name__ == "__main__":
    main()
