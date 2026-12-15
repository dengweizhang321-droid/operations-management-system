"""Stage a minimal Linux preview build context with pinned local fonts.

python3 -I containers/codex-preview/prepare_context.py FONT_CACHE DESTINATION
docker build --platform linux/arm64 -f DESTINATION/containers/codex-preview/Dockerfile DESTINATION

The builder still needs the pinned base image and signed Debian packages.
No other repository or cache files enter this context.
"""
import argparse
import hashlib
from pathlib import Path
import shutil
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fonts", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    source = Path(__file__).resolve().parent
    runtime = source.parent / "pi-agent"
    sys.path.insert(0, str(runtime))
    from fetch_cjk import install
    dest = args.destination
    dest.mkdir(mode=0o700, parents=True)
    folder = dest / "containers" / source.name
    folder.mkdir(parents=True)
    (folder.parent / runtime.name).mkdir()
    for path in (source/"Dockerfile", source/"Dockerfile.dockerignore", source/"validate.py", runtime/"fetch_cjk.py"):
        shutil.copyfile(path, folder.parent / path.parent.name / path.name)
    install(folder, args.fonts)
    digest = hashlib.sha256()
    for path in sorted(dest.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(dest).as_posix().encode() + b"\0" + path.read_bytes())
    print("Preview context SHA-256:", digest.hexdigest())


if __name__ == "__main__":
    main()
