"""Image-build step. Install an unmodified Noto Sans SC font with its OFL."""
import hashlib
from pathlib import Path
import sys
import urllib.request

BASE = 'https://raw.githubusercontent.com/google/fonts/a85815a42757630ce188fdad368c2dfc444d4773/ofl/notosanssc/'
FILES = (
    ('OFL.txt', 'OFL.txt', 4388, '1c05c68c34f9708415aada51f17e1b0092d2cea709bf4a94cd38114f9e73d7d9'),
    ('NotoSansSC%5Bwght%5D.ttf', 'NotoSansSC.ttf', 17772300, 'a3041811a78c361b1de50f953c805e0244951c21c5bd412f7232ef0d899af0da'),
)


def install(directory, cache=None):
    directory.mkdir(mode=0o755, exist_ok=True, parents=True)
    for resource, name, size, sha256 in FILES:
        source = (cache / name).open('rb') if cache else urllib.request.urlopen(BASE + resource, timeout=60)
        with source:
            raw = source.read(size + 1)
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha256:
            raise ValueError('unexpected_font_resource')
        target = directory / name
        target.write_bytes(raw)
        target.chmod(0o444)


if __name__ == '__main__':
    if len(sys.argv) not in (2, 3):
        sys.exit('usage: fetch_cjk.py DESTINATION [OFFLINE_CACHE]')
    install(Path(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) == 3 else None)
