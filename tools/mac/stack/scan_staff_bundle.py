#!/usr/bin/env python3
"""Scan a compiled staff-entry release directory for leaked secrets or private files.

Never prints secret values. Exits 0 only when the directory is clean.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

FORBIDDEN_FILENAMES = {
    ".dev.vars",
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    "staff-login.env",
    "staff-entry.env",
    "jd-store-accounts.json",
    "tmall-store-accounts.json",
    "services.pids.json",
}

FORBIDDEN_SUFFIXES = (".pem", ".key", ".p12", ".pfx")

FORBIDDEN_KEY_NAMES = (
    "TERUISI_DJANGO_INTERNAL_SECRET",
    "TERUISI_DJANGO_STAFF_SECRET",
    "TERUISI_STAFF_GATE_SECRET",
    "TERUISI_DINGTALK_LOGIN_SECRET",
    "DINGTALK_LOGIN_APP_SECRET",
    "AI_SECRET_ENCRYPTION_KEY",
    "TERUISI_DWS_BRIDGE_SECRET",
    "TERUISI_AI_BROWSER_SECRET",
    "TERUISI_WORK_TRACE_BRIDGE_SECRET",
    "DJANGO_SECRET_KEY",
)

TEXT_SUFFIXES = {
    ".js", ".mjs", ".cjs", ".json", ".txt", ".html", ".css", ".map", ".toml", ".yaml", ".yml", ".ts", ".tsx",
}

# Only catch literal secret assignments (KEY=value or "KEY": "value"), not mere references to env var names.
ASSIGNMENT_PATTERNS = [
    (name, re.compile(rf"""(?P<k>{re.escape(name)})\s*[:=]\s*["'](?P<v>[^"']{{8,}})["']"""))
    for name in FORBIDDEN_KEY_NAMES
]
PRIVATE_KEY_HEADER = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")


def load_secret_values(paths: list[Path]) -> list[tuple[str, str]]:
    values: list[tuple[str, str]] = []
    for path in paths:
        if not path.is_file():
            continue
        for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if len(val) >= 12:
                values.append((key, val))
    return values


def scan_directory(target: Path, secret_values: list[tuple[str, str]] | None = None) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    if not target.is_dir():
        return [{"path": str(target), "rule": "missing_directory"}]
    secret_values = secret_values or []
    for item in sorted(target.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(target).as_posix()
        name = item.name
        if name in FORBIDDEN_FILENAMES or name.startswith(".env.") or name.startswith("dingtalk-ask"):
            findings.append({"path": rel, "rule": f"forbidden_file:{name}"})
            continue
        if name.lower().endswith(FORBIDDEN_SUFFIXES):
            findings.append({"path": rel, "rule": f"forbidden_suffix:{item.suffix.lower()}"})
            continue
        if item.suffix.lower() not in TEXT_SUFFIXES and item.stat().st_size > 2 * 1024 * 1024:
            continue
        try:
            content = item.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if PRIVATE_KEY_HEADER.search(content):
            findings.append({"path": rel, "rule": "private_key_header"})
        for key, pattern in ASSIGNMENT_PATTERNS:
            if pattern.search(content):
                findings.append({"path": rel, "rule": f"secret_assignment:{key}"})
        for key, val in secret_values:
            if val in content:
                findings.append({"path": rel, "rule": f"leaked_secret_value:{key}"})
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan staff-entry release bundle for secrets.")
    parser.add_argument("target", type=Path, help="Release directory to scan")
    parser.add_argument("--secrets-file", action="append", default=[], type=Path,
                        help="Optional env file whose values must not appear in the bundle")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    values = load_secret_values(args.secrets_file)
    findings = scan_directory(args.target, values)
    if args.json:
        print(json.dumps({"ok": not findings, "findings": findings}, ensure_ascii=False))
    elif findings:
        for f in findings:
            print(f"FAIL {f['rule']} in {f['path']}", file=sys.stderr)
    else:
        print("OK: no secrets or forbidden files found")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
