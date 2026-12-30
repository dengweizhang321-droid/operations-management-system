#!/usr/bin/env python3
"""Host-side Mac loopback HMAC-SHA256 bridge for daily local work traces (127.0.0.1:5794).

Security guarantees:
- Binds strictly to 127.0.0.1 (never 0.0.0.0 or LAN).
- Reads HMAC secret preferentially from TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE via
  O_RDONLY | O_NOFOLLOW + fstat (regular file, current UID, 0600, <= 4096 bytes, >= 16 chars),
  with fallback to TERUISI_WORK_TRACE_BRIDGE_SECRET.
- Verifies X-Teruisi-Timestamp (<= 120s skew) BEFORE reading body and X-Teruisi-Signature
  (HMAC-SHA256), with per-endpoint payload caps and 15s socket timeout.
- Scans only the 4 allowlisted user directories (Documents, Downloads, Desktop,
  运营管理系统业务数据) with BFS scandir + filter-before-cap mdfind, symlink-escape protection,
  and strict secret/backup exclusions.
- Extracts document snippets in short-lived isolated subprocesses (proc.kill() on timeout)
  so a malformed document can never wedge the bridge or starve Chrome/Git tracks.
- Reads only daily Google Chrome profiles (Default and Profile *) via WAL-safe 0700 snapshot
  copies (?mode=ro without immutable=1, with temp-copy torn-shm recovery), never Safari or
  scraping profiles.
- Restricts markdown archival strictly to:
  <HOME>/Documents/01-工作/每日工作痕迹台账/<YYYY-MM>/<YYYY-MM-DD>_每日工作痕迹与日志草稿.md
  using dir_fd + O_NOFOLLOW + os.replace(dir_fd) + fsync to eliminate TOCTOU.
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait as futures_wait
from datetime import datetime, timedelta, timezone
import errno
import fnmatch
import hashlib
import hmac
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

os.umask(0o077)

HOST = "127.0.0.1"
PORT = int(os.environ.get("TERUISI_WORK_TRACE_BRIDGE_PORT", "5794"))
SHANGHAI_TZ = timezone(timedelta(hours=8))
CODE_DIGEST = hashlib.sha256(Path(__file__).resolve().read_bytes()).hexdigest()

MAX_SNIPPET_FILE_BYTES = 16 * 1024 * 1024
MAX_SNIPPET_FILES = 15
MAX_SNIPPET_CHARS = 600
SNIPPET_PARSE_TIMEOUT_SECONDS = 2.0
MAX_ARCHIVE_MARKDOWN_BYTES = 512 * 1024
MAX_COLLECT_BODY_BYTES = 65_536
MAX_ARCHIVE_BODY_BYTES = 1_048_576
SOCKET_TIMEOUT_SECONDS = 15.0
WEBKIT_EPOCH_OFFSET_SECONDS = 11644473600
MDFIND_MAX_KEPT_PER_QUERY = 500

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DAILY_BACKUP_DIR_RE = re.compile(r"^daily-\d{8}T\d{6}Z-[0-9a-f]{12}$", re.IGNORECASE)
_DAILY_INCOMPLETE_DIR_RE = re.compile(r"^\.daily-.*\.incomplete$", re.IGNORECASE)

_EXCLUDED_DIR_SEGMENTS_LOWER = frozenset({
    ".git",
    "node_modules",
    ".next",
    ".wrangler",
    ".runtime",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    "每日工作痕迹台账",
    "工作流账户密码",
    ".trash",
})

_EXCLUDED_LOCAL_FILE_EXTS = frozenset({
    ".dmg",
    ".pkg",
    ".zip",
    ".tar",
    ".gz",
    ".tgz",
    ".7z",
    ".rar",
})

_PERSONAL_RESUME_NAME_RE = re.compile(
    r"(?:简历|求职|(?<![a-z0-9_])resume(?![a-z0-9_])|curriculum[\s_-]+vitae|(?<![a-z0-9])cv(?![a-z0-9]))",
    re.IGNORECASE,
)

_EXCLUDED_SUBPATH_PAIRS = (
    ("本机文件", "运营系统迁移"),
)

_EXCLUDED_FILE_GLOBS = (
    "~$*",
    "*.tmp",
    "*.crdownload",
    "*.part",
    "*.dump",
    "backup-manifest.json*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.kdbx",
    "id_rsa*",
    "id_ed25519*",
    "*.secret*",
    "*.sqlite*",
    "*.db*",
    "*.log",
    "*.pyc",
    "*.map",
    ".env*",
    ".dev.vars",
)

_SENSITIVE_DOWNLOAD_GLOBS = (
    "*.pem",
    "*.key",
    "*.secret",
    "*.secret.*",
    "*.env",
    ".env*",
    "*.p12",
    "*.pfx",
    "*.kdbx",
    "id_rsa*",
    "id_ed25519*",
)

_DOC_PARSER_EXTS = frozenset({
    ".xlsx", ".xls", ".docx", ".pdf", ".md", ".markdown", ".csv", ".tsv", ".txt",
})
_HTML_EXTS = frozenset({".html", ".htm"})

_ALLOWED_QUERY_KEYS = frozenset({
    "id", "itemid", "skuid", "q", "keyword", "wd", "query", "search", "p", "page", "tab", "cat", "category",
})

_EXCLUDED_AUTH_HOST_PREFIXES = (
    "login.",
    "login-",
    "passport.",
    "passport-",
    "oauth.",
    "oauth-",
    "sso.",
    "sso-",
    "auth.",
    "auth-",
    "signin.",
    "signin-",
)

_EXCLUDED_SENSITIVE_PATH_SEGMENTS = frozenset({
    "login",
    "oauth",
    "oauth2",
    "authorize",
    "cashier",
    "pay",
    "reset-password",
    "sso",
})

_CHROME_PRIVATE_DOMAIN_MARKERS = (
    "zhipin.com",
    "bosszhipin.com",
    "liepin.com",
    "51job.com",
    "lagou.com",
    "zhaopin.com",
    "mail.qq.com",
    "mail.163.com",
    "mail.126.com",
    "mail.google.com",
)

_EXCLUDED_SENSITIVE_DOMAINS = (
    "accounts.google.com",
    "alipay.com",
    "pay.weixin.qq.com",
    "tenpay.com",
    "unionpay.com",
    "95516.com",
    "icbc.com.cn",
    "ccb.com",
    "abchina.com",
    "boc.cn",
    "bankcomm.com",
    "cmbchina.com",
    "pingan.com",
    "spdb.com.cn",
    "cib.com.cn",
    "citicbank.com",
    "cebbank.com",
    "psbc.com",
    "paypal.com",
    "stripe.com",
)

_SECRET_REDACT_PATTERNS = (
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[REDACTED_JWT]"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{12,}=*", re.IGNORECASE), "Bearer [REDACTED]"),
    (re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghu|ghs|glpat|xoxb|xoxp|AIza)[-_A-Za-z0-9]{12,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (
        re.compile(
            r"""(?i)\b((?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|secret[_-]?key|client[_-]?secret|app[_-]?secret|private[_-]?key|password|passwd|secret|token|ticket|signature|sig|session|code)\s*[:=]\s*["']?)([^\s"',;}{&]{6,})(["']?)"""
        ),
        r"\1[REDACTED]\3",
    ),
)

_CHROME_DOWNLOAD_STATE_MAP = {
    0: "in_progress",
    1: "completed",
    2: "cancelled",
    3: "interrupted",
}

_HEALTH_CACHE_LOCK = threading.Lock()
_HEALTH_CACHE_VALUE: dict[str, bool] | None = None
_HEALTH_CACHE_HOME: str = ""
_HEALTH_CACHE_EXPIRES_AT: float = 0.0

_BACKEND_DIR = str(Path(__file__).resolve().parents[2] / "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)


def _resolve_home() -> Path:
    override = os.environ.get("TERUISI_WORK_TRACE_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path.home().resolve()


def _load_secret() -> str:
    secret_file = os.environ.get("TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE", "").strip()
    if secret_file:
        try:
            fd = os.open(secret_file, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            fd = -1
        if fd >= 0:
            try:
                st = os.fstat(fd)
                if (
                    stat.S_ISREG(st.st_mode)
                    and st.st_uid == os.getuid()
                    and (st.st_mode & 0o077) == 0
                    and 16 <= st.st_size <= 4096
                ):
                    raw = os.read(fd, 4097)
                    val = raw.decode("utf-8", errors="strict").strip()
                    if len(val) >= 16:
                        return val
            except (OSError, UnicodeDecodeError):
                pass
            finally:
                os.close(fd)
    env_secret = os.environ.get("TERUISI_WORK_TRACE_BRIDGE_SECRET", "").strip()
    if len(env_secret) >= 16:
        return env_secret
    return ""


def _clamp_int(val: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, n))


def _clean_str(val: Any, max_len: int = 2000) -> str:
    return str(val if val is not None else "").strip()[:max_len]


def _redact_secrets(text: str) -> str:
    out = text
    for pattern, repl in _SECRET_REDACT_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _unquote_bounded(text: str, max_rounds: int = 2) -> str:
    cur = text
    for _ in range(max_rounds):
        nxt = unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _timestamp_valid(ts: str) -> bool:
    try:
        t = int(ts)
    except ValueError:
        return False
    return abs(int(time.time()) - t) <= 120


def _verify_hmac(ts: str, body: bytes, sig: str, secret: str | None = None) -> bool:
    sec = _load_secret() if secret is None else secret
    if not sec or len(sec) < 16:
        return False
    if not _timestamp_valid(ts):
        return False
    expected = hmac.new(sec.encode("utf-8"), ts.encode("utf-8") + b"\n" + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, (sig or "").strip().lower())


def _is_dir_readable(path: Path) -> bool:
    try:
        if not path.is_dir():
            return False
        with os.scandir(path) as it:
            next(it, None)
        return True
    except (PermissionError, OSError):
        return False


def _is_chrome_readable(home: Path) -> bool:
    chrome_dir = home / "Library/Application Support/Google/Chrome"
    try:
        if not chrome_dir.is_dir():
            return False
        entries = os.listdir(chrome_dir)
        for name in entries:
            if name == "Default" or name.startswith("Profile "):
                hist = chrome_dir / name / "History"
                if hist.is_file():
                    with hist.open("rb") as f:
                        f.read(16)
                    return True
        return True
    except (PermissionError, OSError):
        return False


def _check_spotlight_status() -> tuple[bool, str | None]:
    if os.environ.get("TERUISI_WORK_TRACE_DISABLE_SPOTLIGHT", "").strip() in ("1", "true", "yes"):
        return False, "spotlight_disabled_by_env"
    mdutil = shutil.which("mdutil") or "/usr/bin/mdutil"
    if not os.path.isfile(mdutil):
        return False, "mdutil_not_found"
    try:
        res = subprocess.run(
            [mdutil, "-s", "/"],
            capture_output=True,
            text=True,
            timeout=1.2,
            check=False,
            shell=False,
        )
        out = (res.stdout or "") + "\n" + (res.stderr or "")
        if res.returncode == 0 and "indexing enabled" in out.lower():
            return True, None
        return False, f"mdutil_status_unexpected:{out.strip()[:120]}"
    except Exception as exc:
        return False, f"mdutil_error:{type(exc).__name__}"


def get_tcc_status(home: Path | None = None, *, use_cache: bool = True) -> dict[str, bool]:
    global _HEALTH_CACHE_VALUE, _HEALTH_CACHE_HOME, _HEALTH_CACHE_EXPIRES_AT
    base = home or _resolve_home()
    ttl_raw = os.environ.get("TERUISI_WORK_TRACE_HEALTH_CACHE_SECONDS", "20").strip()
    try:
        ttl = max(0.0, float(ttl_raw))
    except ValueError:
        ttl = 20.0

    home_key = str(base)
    if use_cache and ttl > 0:
        now = time.monotonic()
        with _HEALTH_CACHE_LOCK:
            if _HEALTH_CACHE_VALUE is not None and _HEALTH_CACHE_HOME == home_key and now < _HEALTH_CACHE_EXPIRES_AT:
                return dict(_HEALTH_CACHE_VALUE)

    spotlight_ok, _ = _check_spotlight_status()
    status = {
        "chromeReadable": _is_chrome_readable(base),
        "documentsReadable": _is_dir_readable(base / "Documents"),
        "downloadsReadable": _is_dir_readable(base / "Downloads"),
        "desktopReadable": _is_dir_readable(base / "Desktop"),
        "businessDataReadable": _is_dir_readable(base / "运营管理系统业务数据"),
        "spotlightEnabled": spotlight_ok,
    }
    if use_cache and ttl > 0:
        with _HEALTH_CACHE_LOCK:
            _HEALTH_CACHE_VALUE = dict(status)
            _HEALTH_CACHE_HOME = home_key
            _HEALTH_CACHE_EXPIRES_AT = time.monotonic() + ttl
    return status


def _is_excluded_name_or_path(
    rel_parts: tuple[str, ...],
    *,
    is_dir: bool = False,
    root_label: str = "",
    for_local_scan: bool = True,
) -> bool:
    dir_parts = rel_parts if is_dir else rel_parts[:-1]
    for idx, seg in enumerate(rel_parts):
        if not seg:
            continue
        if seg.startswith("."):
            return True
        if idx + 1 < len(rel_parts):
            pair = (seg, rel_parts[idx + 1])
            if pair in _EXCLUDED_SUBPATH_PAIRS:
                return True

    for seg in dir_parts:
        low = seg.lower()
        if low in _EXCLUDED_DIR_SEGMENTS_LOWER:
            return True
        if _DAILY_BACKUP_DIR_RE.fullmatch(seg) or _DAILY_INCOMPLETE_DIR_RE.fullmatch(seg):
            return True
        if root_label == "BusinessData" and low.startswith("daily-"):
            return True

    if not is_dir and rel_parts:
        file_name = rel_parts[-1]
        if file_name.startswith("."):
            return True
        if _PERSONAL_RESUME_NAME_RE.search(file_name):
            return True
        lower_name = file_name.lower()
        if for_local_scan and Path(lower_name).suffix in _EXCLUDED_LOCAL_FILE_EXTS:
            return True
        for pat in _EXCLUDED_FILE_GLOBS:
            if fnmatch.fnmatch(lower_name, pat.lower()):
                return True
    return False


def _is_within_root(real_root: str, real_candidate: str) -> bool:
    return real_candidate == real_root or real_candidate.startswith(real_root + os.sep)


class _HtmlSnippetExtractor(HTMLParser):
    """Stdlib HTMLParser extracting <title>, <h1>-<h3> headings, and visible body text."""

    def __init__(self, max_chars: int = MAX_SNIPPET_CHARS) -> None:
        super().__init__(convert_charrefs=True)
        self._max_chars = max_chars
        self._skip_depth = 0
        self._in_title = False
        self._in_heading = False
        self.title_parts: list[str] = []
        self.headings: list[str] = []
        self._cur_heading: list[str] = []
        self.body_parts: list[str] = []
        self._body_len = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg", "template"):
            self._skip_depth += 1
        elif t == "title" and self._skip_depth == 0:
            self._in_title = True
        elif t in ("h1", "h2", "h3") and self._skip_depth == 0:
            self._in_heading = True
            self._cur_heading = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg", "template"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
        elif t == "title":
            self._in_title = False
        elif t in ("h1", "h2", "h3"):
            if self._in_heading:
                txt = " ".join("".join(self._cur_heading).split()).strip()
                if txt and len(self.headings) < 8:
                    self.headings.append(txt[:120])
                self._cur_heading = []
                self._in_heading = False

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
            return
        if self._in_title:
            if sum(len(x) for x in self.title_parts) < 200:
                self.title_parts.append(data)
            return
        if self._in_heading:
            if sum(len(x) for x in self._cur_heading) < 200:
                self._cur_heading.append(data)
        if self._body_len < self._max_chars * 2:
            cleaned = " ".join(data.split())
            if cleaned:
                self.body_parts.append(cleaned)
                self._body_len += len(cleaned) + 1

    def render(self) -> str:
        pieces: list[str] = []
        title = " ".join("".join(self.title_parts).split()).strip()
        if title:
            pieces.append(f"标题：{title}")
        if self.headings:
            pieces.append("小节：" + " / ".join(self.headings[:5]))
        body = " ".join(self.body_parts).strip()
        if body:
            pieces.append(body)
        return " | ".join(pieces)[: self._max_chars]


def _extract_html_snippet(raw_bytes: bytes) -> str:
    text = None
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw_bytes.decode("utf-8", errors="replace")
    parser = _HtmlSnippetExtractor(max_chars=MAX_SNIPPET_CHARS)
    parser.feed(text[:2_000_000])
    parser.close()
    return _redact_secrets(parser.render())[:MAX_SNIPPET_CHARS]


def _parse_office_document_snippet(raw_bytes: bytes, file_name: str) -> str:
    if "ai_assistant.policy" not in sys.modules:
        import types
        pkg = types.ModuleType("ai_assistant")
        pkg.__path__ = [os.path.join(_BACKEND_DIR, "ai_assistant")]
        sys.modules.setdefault("ai_assistant", pkg)
        pol = types.ModuleType("ai_assistant.policy")

        class AiError(Exception):
            def __init__(self, message: str, code: str = "invalid_request", status: int = 400) -> None:
                super().__init__(message)
                self.code = code
                self.status = status

        pol.AiError = AiError
        sys.modules["ai_assistant.policy"] = pol
    from ai_assistant.document_parser import parse_document

    parsed = parse_document(
        raw_bytes,
        file_name=file_name,
        max_bytes=MAX_SNIPPET_FILE_BYTES,
        max_chars=MAX_SNIPPET_CHARS * 2,
        max_rows_per_sheet=12,
    )
    txt = str(parsed.get("text") or parsed.get("summary") or "").strip()
    txt = " ".join(txt.split())
    return _redact_secrets(txt)[:MAX_SNIPPET_CHARS]


def _extract_document_snippet(path: Path) -> str | None:
    ext = path.suffix.lower()
    if ext not in _HTML_EXTS and ext not in _DOC_PARSER_EXTS:
        return None
    try:
        st = path.stat()
        if st.st_size <= 0 or st.st_size > MAX_SNIPPET_FILE_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if ext in _HTML_EXTS:
        return _extract_html_snippet(raw)
    return _parse_office_document_snippet(raw, path.name)


def _extract_snippet_isolated(path: Path, timeout: float) -> tuple[str | None, bool]:
    """Run snippet extraction in a short-lived subprocess; proc.kill() guarantees cleanup on timeout."""
    proc = subprocess.Popen(
        [sys.executable, "-B", str(Path(__file__).resolve()), "--extract-snippet", str(path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        shell=False,
    )
    try:
        stdout, _stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.communicate(timeout=1.0)
        except Exception:
            pass
        return None, True
    if proc.returncode != 0 or not stdout.strip():
        return None, False
    try:
        payload = json.loads(stdout)
        val = payload.get("snippet")
        return (str(val) if isinstance(val, str) and val else None), False
    except ValueError:
        return None, False


def _run_mdfind(root: Path, query: str, timeout: float) -> list[str]:
    if os.environ.get("TERUISI_WORK_TRACE_DISABLE_SPOTLIGHT", "").strip() in ("1", "true", "yes"):
        return []
    mdfind = shutil.which("mdfind") or "/usr/bin/mdfind"
    if not os.path.isfile(mdfind) or timeout <= 0.2:
        return []
    try:
        res = subprocess.run(
            [mdfind, "-onlyin", str(root), query],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            shell=False,
        )
        if res.returncode != 0:
            return []
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]
    except Exception:
        return []


def _scandir_collect(
    root: Path,
    real_root: str,
    root_label: str,
    start_ts: float,
    end_ts: float,
    *,
    max_depth: int,
    deadline: float,
    max_entries: int = 15000,
) -> tuple[list[tuple[str, os.stat_result]], bool]:
    """Bounded-depth BFS os.scandir returning files whose mtime or birthtime is in [start_ts, end_ts)."""
    matches: list[tuple[str, os.stat_result]] = []
    truncated = False
    scanned = 0
    queue: deque[tuple[Path, tuple[str, ...], int]] = deque([(root, (), 0)])

    while queue:
        if time.monotonic() >= deadline or scanned >= max_entries:
            truncated = True
            break
        cur_dir, rel_parts, depth = queue.popleft()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    scanned += 1
                    if scanned >= max_entries or time.monotonic() >= deadline:
                        truncated = True
                        break
                    name = entry.name
                    child_rel = (*rel_parts, name)
                    try:
                        if entry.is_symlink():
                            continue
                        entry_is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if _is_excluded_name_or_path(child_rel, is_dir=entry_is_dir, root_label=root_label):
                        continue
                    try:
                        if entry_is_dir:
                            if depth < max_depth:
                                real_sub = os.path.realpath(entry.path)
                                if _is_within_root(real_root, real_sub):
                                    queue.append((Path(entry.path), child_rel, depth + 1))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        real_file = os.path.realpath(entry.path)
                        if not _is_within_root(real_root, real_file):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    mtime = st.st_mtime
                    btime = getattr(st, "st_birthtime", None)
                    in_mtime = start_ts <= mtime < end_ts
                    in_btime = btime is not None and (start_ts <= btime < end_ts)
                    if in_mtime or in_btime:
                        matches.append((real_file, st))
        except PermissionError:
            if depth == 0:
                raise
            continue
        except OSError:
            continue
    return matches, truncated


def _collect_local_files(
    home: Path,
    start_iso: str,
    end_iso: str,
    start_ts: float,
    end_ts: float,
    *,
    include_doc_snippets: bool,
    max_files: int,
    deadline: float,
    add_warning,
) -> dict[str, Any]:
    whitelist = (
        ("Documents", home / "Documents", 6),
        ("Downloads", home / "Downloads", 4),
        ("Desktop", home / "Desktop", 4),
        ("BusinessData", home / "运营管理系统业务数据", 4),
    )

    spotlight_ok, spotlight_warn = _check_spotlight_status()
    if not spotlight_ok and spotlight_warn:
        add_warning(f"files: spotlight_check={spotlight_warn}")

    md_mod_query = (
        f"(kMDItemContentModificationDate >= $time.iso({start_iso}) && kMDItemContentModificationDate < $time.iso({end_iso})) || "
        f"(kMDItemFSCreationDate >= $time.iso({start_iso}) && kMDItemFSCreationDate < $time.iso({end_iso})) || "
        f"(kMDItemDateAdded >= $time.iso({start_iso}) && kMDItemDateAdded < $time.iso({end_iso}))"
    )
    md_view_query = (
        f"kMDItemLastUsedDate >= $time.iso({start_iso}) && kMDItemLastUsedDate < $time.iso({end_iso})"
    )

    modified_map: dict[str, dict[str, Any]] = {}
    viewed_map: dict[str, dict[str, Any]] = {}
    root_statuses: dict[str, str] = {}
    home_str = str(home)

    def _make_record(root_label: str, real_file: str, st: os.stat_result, category: str) -> dict[str, Any]:
        rel_home = (
            "~/" + os.path.relpath(real_file, home_str).replace("\\", "/")
            if real_file.startswith(home_str + os.sep)
            else os.path.basename(real_file)
        )
        mtime = st.st_mtime
        btime = getattr(st, "st_birthtime", None)
        sort_ts = max(mtime, btime) if (btime is not None and start_ts <= btime < end_ts) else mtime
        return {
            "root": root_label,
            "path": rel_home,
            "_realPath": real_file,
            "name": os.path.basename(real_file),
            "extension": Path(real_file).suffix.lower(),
            "sizeBytes": st.st_size,
            "modifiedAt": datetime.fromtimestamp(mtime, tz=SHANGHAI_TZ).isoformat(timespec="seconds"),
            "createdAt": (
                datetime.fromtimestamp(btime, tz=SHANGHAI_TZ).isoformat(timespec="seconds")
                if btime is not None
                else None
            ),
            "category": category,
            "_sortTs": sort_ts,
        }

    def _filter_mdfind_hits(
        raw_paths: list[str],
        root_label: str,
        real_root: str,
        *,
        is_view_query: bool,
        cap_deadline: float,
    ) -> None:
        kept = 0
        for raw_p in raw_paths:
            if kept >= MDFIND_MAX_KEPT_PER_QUERY or time.monotonic() >= cap_deadline:
                break
            try:
                if os.path.islink(raw_p):
                    continue
                real_p = os.path.realpath(raw_p)
                if not _is_within_root(real_root, real_p):
                    continue
                rel_p = os.path.relpath(real_p, real_root)
                rel_parts = tuple(Path(rel_p).parts)
                if _is_excluded_name_or_path(rel_parts, is_dir=False, root_label=root_label):
                    continue
                if not os.path.isfile(real_p):
                    continue
                st = os.stat(real_p)
            except (PermissionError, OSError):
                continue
            kept += 1
            if not is_view_query:
                if real_p not in modified_map:
                    modified_map[real_p] = _make_record(root_label, real_p, st, "modified_or_created")
            else:
                if real_p in modified_map or real_p in viewed_map:
                    continue
                mtime = st.st_mtime
                btime = getattr(st, "st_birthtime", None)
                if (start_ts <= mtime < end_ts) or (btime is not None and start_ts <= btime < end_ts):
                    modified_map[real_p] = _make_record(root_label, real_p, st, "modified_or_created")
                else:
                    viewed_map[real_p] = _make_record(root_label, real_p, st, "viewed_only")

    for root_label, root_path, max_depth in whitelist:
        try:
            exists = root_path.exists()
        except PermissionError:
            root_statuses[root_label] = "tcc_permission_denied"
            add_warning(f"files:{root_label}: tcc_permission_denied")
            continue
        except OSError as exc:
            root_statuses[root_label] = f"error:{type(exc).__name__}"
            continue
        if not exists:
            root_statuses[root_label] = "not_found"
            continue

        try:
            real_root = os.path.realpath(root_path)
            with os.scandir(root_path) as it:
                next(it, None)
        except PermissionError:
            root_statuses[root_label] = "tcc_permission_denied"
            add_warning(f"files:{root_label}: tcc_permission_denied")
            continue
        except OSError as exc:
            root_statuses[root_label] = f"error:{type(exc).__name__}"
            continue

        root_statuses[root_label] = "ok"
        scan_deadline = min(deadline - 1.5, time.monotonic() + 3.0) if (deadline - time.monotonic()) > 3.0 else deadline
        try:
            scandir_hits, was_trunc = _scandir_collect(
                root_path, real_root, root_label, start_ts, end_ts, max_depth=max_depth, deadline=scan_deadline,
            )
            if was_trunc:
                add_warning(f"files:{root_label}: scandir_bounded")
        except PermissionError:
            root_statuses[root_label] = "tcc_permission_denied"
            add_warning(f"files:{root_label}: tcc_permission_denied")
            continue

        for real_file, st in scandir_hits:
            if real_file not in modified_map:
                modified_map[real_file] = _make_record(root_label, real_file, st, "modified_or_created")

        if spotlight_ok and (deadline - time.monotonic()) > 1.2:
            md_timeout = min(2.5, max(0.5, deadline - time.monotonic() - 0.8))
            md_mod_paths = _run_mdfind(root_path, md_mod_query, timeout=md_timeout)
            _filter_mdfind_hits(md_mod_paths, root_label, real_root, is_view_query=False, cap_deadline=deadline)

            if (deadline - time.monotonic()) > 1.0:
                md_view_paths = _run_mdfind(root_path, md_view_query, timeout=min(2.0, deadline - time.monotonic() - 0.6))
                _filter_mdfind_hits(md_view_paths, root_label, real_root, is_view_query=True, cap_deadline=deadline)

    modified_list = sorted(modified_map.values(), key=lambda r: r["_sortTs"], reverse=True)[:max_files]
    viewed_list = sorted(viewed_map.values(), key=lambda r: r["_sortTs"], reverse=True)[:max_files]

    snippets_truncated = False
    snippets_extracted = 0
    if include_doc_snippets and modified_list:
        eligible = [
            rec for rec in modified_list
            if (rec["extension"] in _HTML_EXTS or rec["extension"] in _DOC_PARSER_EXTS)
            and 0 < rec["sizeBytes"] <= MAX_SNIPPET_FILE_BYTES
        ]
        if len(eligible) > MAX_SNIPPET_FILES:
            snippets_truncated = True
        for rec in eligible[:MAX_SNIPPET_FILES]:
            remaining = deadline - time.monotonic()
            if remaining < 0.6:
                snippets_truncated = True
                add_warning("files: snippet_budget_exhausted")
                break
            per_timeout = min(SNIPPET_PARSE_TIMEOUT_SECONDS, max(0.3, remaining - 0.2))
            try:
                snippet, timed_out = _extract_snippet_isolated(Path(rec["_realPath"]), timeout=per_timeout)
                if timed_out:
                    snippets_truncated = True
                    add_warning(f"files: snippet_timeout:{rec['name'][:60]}")
                elif snippet:
                    rec["snippet"] = snippet
                    snippets_extracted += 1
            except Exception as exc:
                add_warning(f"files: snippet_error:{rec['name'][:60]}:{type(exc).__name__}")

    def _strip_internal(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{k: v for k, v in it.items() if not k.startswith("_")} for it in items]

    return {
        "spotlightEnabled": spotlight_ok,
        "rootStatuses": root_statuses,
        "snippetsExtracted": snippets_extracted,
        "snippetsTruncated": snippets_truncated,
        "modifiedOrCreated": _strip_internal(modified_list),
        "viewedOnly": _strip_internal(viewed_list),
    }


def _is_localhost_host(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    return h in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or h.endswith(".localhost") or h.startswith("127.")


def _is_excluded_browser_host(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return True
    for prefix in _EXCLUDED_AUTH_HOST_PREFIXES:
        if h.startswith(prefix) or f".{prefix}" in h:
            return True
    for dom in _EXCLUDED_SENSITIVE_DOMAINS:
        if h == dom or h.endswith("." + dom):
            return True
    for dom in _CHROME_PRIVATE_DOMAIN_MARKERS:
        if h == dom or h.endswith("." + dom):
            return True
    if ".bank." in h or h.startswith("bank.") or h.startswith("ebank.") or h.startswith("pay.") or ".pay." in h:
        return True
    return False


def _is_sensitive_download_name(file_name: str) -> bool:
    if not file_name:
        return False
    low = file_name.lower()
    return any(fnmatch.fnmatch(low, pat) for pat in _SENSITIVE_DOWNLOAD_GLOBS)


def _sanitize_browser_url(raw_url: str) -> tuple[str | None, str, bool]:
    """Return (sanitized_url_or_None, domain, is_localhost)."""
    try:
        parts = urlsplit(raw_url)
        port = parts.port
    except ValueError:
        return None, "", False
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None, "", False
    host = (parts.hostname or "").lower()
    if not host:
        return None, "", False
    if _is_localhost_host(host):
        return None, host, True
    if _is_excluded_browser_host(host):
        return None, host, False

    raw_path = parts.path or "/"
    decoded_path = _unquote_bounded(raw_path, max_rounds=2)
    path_segs = [seg.lower() for seg in decoded_path.split("/") if seg]
    if any(seg in _EXCLUDED_SENSITIVE_PATH_SEGMENTS for seg in path_segs):
        return None, host, False
    clean_path = _redact_secrets(decoded_path)

    netloc = host if port in (None, 80, 443) else f"{host}:{port}"
    kept_params: list[tuple[str, str]] = []
    if parts.query:
        for k, v in parse_qsl(parts.query, keep_blank_values=False):
            if k.lower() in _ALLOWED_QUERY_KEYS:
                decoded_v = _unquote_bounded(v, max_rounds=2)
                redacted_v = _redact_secrets(decoded_v)[:120]
                kept_params.append((k, redacted_v))
    clean_query = urlencode(kept_params, doseq=True)
    sanitized = urlunsplit((scheme, netloc, clean_path, clean_query, ""))
    return sanitized, host, False


def _webkit_us_to_shanghai_iso(us_val: Any) -> str | None:
    try:
        us = int(us_val)
    except (TypeError, ValueError):
        return None
    if us <= 0:
        return None
    unix_sec = (us // 1_000_000) - WEBKIT_EPOCH_OFFSET_SECONDS
    if unix_sec <= 0:
        return None
    try:
        return datetime.fromtimestamp(unix_sec, tz=SHANGHAI_TZ).isoformat(timespec="seconds")
    except (OSError, ValueError, OverflowError):
        return None


def _open_chrome_snapshot_ro(dst_hist: str, tmpdir: str) -> sqlite3.Connection:
    """Open snapshot read-only without immutable=1; recover torn -shm on temp copy only."""
    try:
        conn = sqlite3.connect(f"file:{dst_hist}?mode=ro", uri=True, timeout=3.0)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return conn
    except sqlite3.OperationalError:
        try:
            conn.close()  # type: ignore[name-defined]
        except Exception:
            pass
        tmp_shm = os.path.join(tmpdir, "History-shm")
        tmp_wal = os.path.join(tmpdir, "History-wal")
        if os.path.exists(tmp_shm) or os.path.exists(tmp_wal):
            if os.path.exists(tmp_shm):
                try:
                    os.unlink(tmp_shm)
                except OSError:
                    pass
            conn2 = sqlite3.connect(dst_hist, timeout=3.0)
            conn2.execute("PRAGMA query_only = ON")
            conn2.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            return conn2
        raise


def _collect_chrome_traces(
    home: Path,
    start_ts: float,
    end_ts: float,
    *,
    max_items: int,
    deadline: float,
    add_warning,
) -> dict[str, Any]:
    chrome_dir = home / "Library/Application Support/Google/Chrome"
    try:
        exists = chrome_dir.exists()
    except PermissionError:
        return {
            "status": "tcc_permission_denied",
            "message": "缺少 macOS 完全磁盘访问权限（FDA），无法读取 Google Chrome 数据目录",
            "profilesScanned": [],
            "localOpsSystemVisits": 0,
            "visits": [],
            "downloads": [],
        }
    except OSError as exc:
        return {
            "status": "error",
            "message": f"读取 Chrome 目录失败：{type(exc).__name__}",
            "profilesScanned": [],
            "localOpsSystemVisits": 0,
            "visits": [],
            "downloads": [],
        }
    if not exists:
        return {
            "status": "not_found",
            "message": "未找到 Google Chrome 数据目录",
            "profilesScanned": [],
            "localOpsSystemVisits": 0,
            "visits": [],
            "downloads": [],
        }

    try:
        entries = sorted(os.listdir(chrome_dir))
    except PermissionError:
        return {
            "status": "tcc_permission_denied",
            "message": "缺少 macOS 完全磁盘访问权限（FDA），无法读取 Google Chrome 历史与下载记录",
            "profilesScanned": [],
            "localOpsSystemVisits": 0,
            "visits": [],
            "downloads": [],
        }
    except OSError as exc:
        return {
            "status": "error",
            "message": f"读取 Chrome 目录失败：{type(exc).__name__}",
            "profilesScanned": [],
            "localOpsSystemVisits": 0,
            "visits": [],
            "downloads": [],
        }

    profile_name_map: dict[str, str] = {}
    local_state_path = chrome_dir / "Local State"
    try:
        ls_is_file = local_state_path.is_file()
    except PermissionError:
        return {
            "status": "tcc_permission_denied",
            "message": "缺少 macOS 完全磁盘访问权限（FDA），无法读取 Google Chrome Local State",
            "profilesScanned": [],
            "localOpsSystemVisits": 0,
            "visits": [],
            "downloads": [],
        }
    except OSError:
        ls_is_file = False

    if ls_is_file:
        try:
            ls_data = json.loads(local_state_path.read_text(encoding="utf-8"))
            info_cache = ((ls_data.get("profile") or {}).get("info_cache")) if isinstance(ls_data, dict) else None
            if isinstance(info_cache, dict):
                for pdir, meta in info_cache.items():
                    if isinstance(meta, dict):
                        label = str(meta.get("name") or meta.get("shortcut_name") or meta.get("gaia_name") or pdir).strip()
                        profile_name_map[pdir] = label or pdir
        except PermissionError:
            return {
                "status": "tcc_permission_denied",
                "message": "缺少 macOS 完全磁盘访问权限（FDA），无法读取 Google Chrome Local State",
                "profilesScanned": [],
                "localOpsSystemVisits": 0,
                "visits": [],
                "downloads": [],
            }
        except Exception:
            add_warning("chrome: local_state_parse_fallback")

    saw_permission_error = False
    profile_dirs: list[str] = []
    for name in entries:
        if not (name == "Default" or name.startswith("Profile ")):
            continue
        try:
            if (chrome_dir / name).is_dir():
                profile_dirs.append(name)
        except PermissionError:
            saw_permission_error = True
            add_warning(f"chrome:{name}: tcc_permission_denied")
            continue
        except OSError:
            continue

    webkit_start = (int(start_ts) + WEBKIT_EPOCH_OFFSET_SECONDS) * 1_000_000
    webkit_end = (int(end_ts) + WEBKIT_EPOCH_OFFSET_SECONDS) * 1_000_000

    aggregated_visits: dict[tuple[str, str, str], dict[str, Any]] = {}
    downloads_out: list[dict[str, Any]] = []
    local_ops_visits = 0
    profiles_scanned: list[dict[str, str]] = []
    home_str = str(home)

    for pdir in profile_dirs:
        if time.monotonic() >= deadline:
            add_warning("chrome: budget_exhausted")
            break
        hist_src = chrome_dir / pdir / "History"
        try:
            if not hist_src.is_file():
                continue
        except PermissionError:
            saw_permission_error = True
            continue
        except OSError:
            continue

        display_name = profile_name_map.get(pdir, pdir)
        tmpdir = tempfile.mkdtemp(prefix="teruisi-chrome-snap-")
        try:
            os.chmod(tmpdir, 0o700)
            dst_hist = os.path.join(tmpdir, "History")
            try:
                shutil.copy2(hist_src, dst_hist)
                for suffix in ("-wal", "-shm"):
                    aux_src = chrome_dir / pdir / f"History{suffix}"
                    try:
                        aux_exists = aux_src.is_file()
                    except PermissionError:
                        saw_permission_error = True
                        raise
                    if aux_exists:
                        try:
                            shutil.copy2(aux_src, os.path.join(tmpdir, f"History{suffix}"))
                        except PermissionError:
                            saw_permission_error = True
                            raise
                        except OSError:
                            pass
            except PermissionError:
                saw_permission_error = True
                continue
            except OSError as exc:
                add_warning(f"chrome:{pdir}: copy_error:{type(exc).__name__}")
                continue

            profiles_scanned.append({"dir": pdir, "name": display_name})
            conn = None
            try:
                conn = _open_chrome_snapshot_ro(dst_hist, tmpdir)
                cur = conn.cursor()
                try:
                    rows = cur.execute(
                        """
                        SELECT u.url, u.title, v.visit_time, v.visit_duration, v.transition
                        FROM visits v
                        JOIN urls u ON v.url = u.id
                        WHERE v.visit_time >= ? AND v.visit_time < ?
                        ORDER BY v.visit_time DESC
                        LIMIT 3000
                        """,
                        (webkit_start, webkit_end),
                    ).fetchall()
                except sqlite3.Error as exc:
                    add_warning(f"chrome:{pdir}: visits_query_error:{type(exc).__name__}")
                    rows = []

                for url_raw, title_raw, visit_time, visit_duration, transition in rows:
                    trans_core = int(transition or 0) & 0xFF
                    if trans_core in (3, 4, 8):
                        continue
                    clean_url, domain, is_local = _sanitize_browser_url(str(url_raw or ""))
                    if is_local:
                        local_ops_visits += 1
                        continue
                    if not clean_url:
                        continue
                    title = _redact_secrets(" ".join(str(title_raw or "").split()))[:160]
                    vt = int(visit_time or 0)
                    dur_sec = max(0.0, float(visit_duration or 0) / 1_000_000.0)
                    agg_key = (display_name, clean_url, title)
                    rec = aggregated_visits.get(agg_key)
                    if rec is None:
                        aggregated_visits[agg_key] = {
                            "url": clean_url,
                            "domain": domain,
                            "title": title,
                            "profile": display_name,
                            "visitCount": 1,
                            "_firstUs": vt,
                            "_lastUs": vt,
                            "totalDurationSeconds": round(dur_sec, 1),
                        }
                    else:
                        rec["visitCount"] += 1
                        if vt < rec["_firstUs"]:
                            rec["_firstUs"] = vt
                        if vt > rec["_lastUs"]:
                            rec["_lastUs"] = vt
                        rec["totalDurationSeconds"] = round(rec["totalDurationSeconds"] + dur_sec, 1)

                try:
                    dl_rows = cur.execute(
                        """
                        SELECT d.id, d.target_path, d.current_path, d.start_time, d.end_time,
                               d.received_bytes, d.total_bytes, d.state,
                               (SELECT c.url FROM downloads_url_chains c
                                WHERE c.id = d.id ORDER BY c.chain_index DESC LIMIT 1) AS source_url
                        FROM downloads d
                        WHERE d.start_time >= ? AND d.start_time < ?
                        ORDER BY d.start_time DESC
                        LIMIT 200
                        """,
                        (webkit_start, webkit_end),
                    ).fetchall()
                except sqlite3.Error as exc:
                    add_warning(f"chrome:{pdir}: downloads_query_error:{type(exc).__name__}")
                    dl_rows = []

                for _dl_id, target_path, current_path, dl_start, _dl_end, recv_b, total_b, state_int, src_url in dl_rows:
                    raw_path = str(target_path or current_path or "").strip()
                    fname = os.path.basename(raw_path) if raw_path else ""
                    if _is_sensitive_download_name(fname):
                        continue
                    if fname and _PERSONAL_RESUME_NAME_RE.search(fname):
                        continue
                    if raw_path:
                        raw_dir_parts = Path(raw_path).parts[:-1]
                        real_dir_parts = Path(os.path.realpath(raw_path)).parts[:-1]
                        if any(seg.lower() in _EXCLUDED_DIR_SEGMENTS_LOWER for seg in (*raw_dir_parts, *real_dir_parts)):
                            continue
                    src_domain = ""
                    if src_url:
                        try:
                            src_domain = (urlsplit(str(src_url)).hostname or "").lower()
                        except ValueError:
                            src_domain = ""
                    if src_domain and _is_excluded_browser_host(src_domain):
                        continue
                    rel_display = fname
                    if raw_path:
                        real_dl = os.path.realpath(raw_path)
                        for _lbl, _sub in (
                            ("Documents", "Documents"),
                            ("Downloads", "Downloads"),
                            ("Desktop", "Desktop"),
                            ("BusinessData", "运营管理系统业务数据"),
                        ):
                            allow_root = os.path.realpath(str(home / _sub))
                            if _is_within_root(allow_root, real_dl):
                                rel_parts = Path(os.path.relpath(real_dl, allow_root)).parts
                                if not _is_excluded_name_or_path(rel_parts, is_dir=False, root_label=_lbl, for_local_scan=False):
                                    rel_display = "~/" + os.path.relpath(real_dl, os.path.realpath(home_str)).replace("\\", "/")
                                break
                    downloads_out.append({
                        "fileName": fname,
                        "path": rel_display,
                        "sizeBytes": int(total_b or recv_b or 0),
                        "state": _CHROME_DOWNLOAD_STATE_MAP.get(int(state_int) if state_int is not None else -1, "unknown"),
                        "sourceDomain": src_domain,
                        "startedAt": _webkit_us_to_shanghai_iso(dl_start),
                        "profile": display_name,
                        "_startUs": int(dl_start or 0),
                    })
            except sqlite3.Error as exc:
                add_warning(f"chrome:{pdir}: sqlite_error:{type(exc).__name__}")
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    if saw_permission_error and not profiles_scanned:
        return {
            "status": "tcc_permission_denied",
            "message": "缺少 macOS 完全磁盘访问权限（FDA），无法读取 Google Chrome History 数据库",
            "profilesScanned": [],
            "localOpsSystemVisits": 0,
            "visits": [],
            "downloads": [],
        }

    visits_sorted = sorted(aggregated_visits.values(), key=lambda r: r["_lastUs"], reverse=True)[:max_items]
    visits_clean = [
        {
            "url": r["url"],
            "domain": r["domain"],
            "title": r["title"],
            "profile": r["profile"],
            "visitCount": r["visitCount"],
            "firstVisitAt": _webkit_us_to_shanghai_iso(r["_firstUs"]),
            "lastVisitAt": _webkit_us_to_shanghai_iso(r["_lastUs"]),
            "totalDurationSeconds": r["totalDurationSeconds"],
        }
        for r in visits_sorted
    ]

    downloads_sorted = sorted(downloads_out, key=lambda r: r["_startUs"], reverse=True)[:max_items]
    downloads_clean = [{k: v for k, v in r.items() if not k.startswith("_")} for r in downloads_sorted]

    return {
        "status": "ok" if not saw_permission_error else "partial_tcc_denied",
        "profilesScanned": profiles_scanned,
        "localOpsSystemVisits": local_ops_visits,
        "visits": visits_clean,
        "downloads": downloads_clean,
    }


def _read_published_receipt() -> dict[str, Any] | None:
    """Read-only lookup of <TERUISI_MAC_RUNTIME>/MAC-PUBLISHED.json returning safe fields only."""
    runtime_env = os.environ.get("TERUISI_MAC_RUNTIME", "").strip()
    if not runtime_env:
        return None
    receipt_path = Path(runtime_env) / "MAC-PUBLISHED.json"
    try:
        fd = os.open(str(receipt_path), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > 256 * 1024:
            return None
        raw = os.read(fd, 256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if not isinstance(data, dict):
        return None
    restarted_raw = data.get("restarted")
    restarted = (
        [_clean_str(x, 64) for x in restarted_raw[:20] if _clean_str(x, 64)]
        if isinstance(restarted_raw, list)
        else []
    )
    return {
        "status": _clean_str(data.get("status"), 64),
        "commit": _clean_str(data.get("commit"), 64),
        "subject": _redact_secrets(_clean_str(data.get("subject"), 200)),
        "publishedAt": _clean_str(data.get("publishedAt"), 64),
        "restarted": restarted,
    }


def _collect_git_commits(
    start_iso: str,
    end_iso: str,
    start_ts: float,
    end_ts: float,
    deadline: float,
    add_warning,
) -> dict[str, Any]:
    published_receipt = _read_published_receipt()
    repo_env = os.environ.get("TERUISI_SOURCE_REPO", "").strip()
    if not repo_env:
        return {"status": "unconfigured", "commits": [], "publishedReceipt": published_receipt}
    repo = Path(repo_env)
    try:
        has_git = (repo / ".git").exists()
    except (PermissionError, OSError):
        return {"status": "error", "commits": [], "publishedReceipt": published_receipt}
    if not has_git:
        return {"status": "not_git_repo", "commits": [], "publishedReceipt": published_receipt}
    timeout = min(5.0, max(0.5, deadline - time.monotonic()))
    try:
        res = subprocess.run(
            [
                "git", "-C", str(repo), "log", "--all", "--no-merges",
                f"--since={start_iso}", f"--until={end_iso}",
                "--format=%H%x1f%h%x1f%aI%x1f%s", "-n", "30",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            shell=False,
        )
        if res.returncode != 0:
            add_warning(f"git: rc_{res.returncode}")
            return {"status": "error", "commits": [], "publishedReceipt": published_receipt}
        raw_entries: list[tuple[str, str, str, str]] = []
        for line in res.stdout.splitlines():
            parts = line.split("\x1f", 3)
            if len(parts) != 4:
                continue
            full_hash = parts[0].strip()
            short_hash = parts[1].strip()
            committed_at = parts[2].strip()
            subject = parts[3].strip()
            try:
                iso_norm = committed_at[:-1] + "+00:00" if committed_at.endswith(("Z", "z")) else committed_at
                cdt = datetime.fromisoformat(iso_norm)
                cts = cdt.timestamp()
                if not (start_ts <= cts < end_ts):
                    continue
            except ValueError:
                pass
            raw_entries.append((full_hash, short_hash, committed_at, subject))

        main_hashes: set[str] = set()
        if raw_entries:
            for ref in ("origin/main", "main"):
                rem_t = min(2.0, max(0.3, deadline - time.monotonic()))
                rev_res = subprocess.run(
                    ["git", "-C", str(repo), "rev-list", "--max-count=300", ref],
                    capture_output=True,
                    text=True,
                    timeout=rem_t,
                    check=False,
                    shell=False,
                )
                if rev_res.returncode == 0:
                    main_hashes = {h.strip() for h in rev_res.stdout.splitlines() if h.strip()}
                    break

        commits: list[dict[str, Any]] = [
            {
                "hash": short_hash,
                "committedAt": committed_at,
                "subject": _redact_secrets(subject)[:200],
                "onMain": full_hash in main_hashes,
            }
            for full_hash, short_hash, committed_at, subject in raw_entries
        ]
        return {"status": "ok", "commits": commits, "publishedReceipt": published_receipt}
    except Exception as exc:
        add_warning(f"git: {type(exc).__name__}")
        return {"status": "error", "commits": [], "publishedReceipt": published_receipt}


def handle_git(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    now = datetime.now(SHANGHAI_TZ)
    default_date = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    start_date = _clean_str(req.get("startDate"), 32) or default_date
    end_date = _clean_str(req.get("endDate"), 32) or start_date
    if not _DATE_ONLY_RE.fullmatch(start_date) or not _DATE_ONLY_RE.fullmatch(end_date):
        return 422, {"ok": False, "error": "invalid_date", "message": "startDate 与 endDate 必须为 YYYY-MM-DD"}
    try:
        start_d = datetime.strptime(start_date, "%Y-%m-%d").date()
        end_d = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        return 422, {"ok": False, "error": "invalid_date", "message": "日期非法"}
    span_days = (end_d - start_d).days + 1
    if span_days < 1 or span_days > 7:
        return 422, {"ok": False, "error": "invalid_date_range", "message": "日期跨度必须在 1~7 天内且 endDate >= startDate"}

    budget_seconds = _clamp_int(req.get("budgetSeconds"), 10, 2, 30)
    next_day = (end_d + timedelta(days=1)).strftime("%Y-%m-%d")
    start_iso = f"{start_date}T00:00:00+08:00"
    end_iso = f"{next_day}T00:00:00+08:00"
    start_ts = datetime(start_d.year, start_d.month, start_d.day, tzinfo=SHANGHAI_TZ).timestamp()
    end_ts = datetime(end_d.year, end_d.month, end_d.day, tzinfo=SHANGHAI_TZ).timestamp() + 86400.0
    deadline = time.monotonic() + float(budget_seconds)
    warnings: list[str] = []

    git_result = _collect_git_commits(start_iso, end_iso, start_ts, end_ts, deadline, warnings.append)
    return 200, {
        "ok": True,
        "startDate": start_date,
        "endDate": end_date,
        "warnings": warnings,
        **git_result,
    }


def handle_collect(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    now = datetime.now(SHANGHAI_TZ)
    default_date = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    start_date = _clean_str(req.get("startDate"), 32) or default_date
    end_date = _clean_str(req.get("endDate"), 32) or start_date
    if not _DATE_ONLY_RE.fullmatch(start_date) or not _DATE_ONLY_RE.fullmatch(end_date):
        return 422, {"ok": False, "error": "invalid_date", "message": "startDate 与 endDate 必须为 YYYY-MM-DD"}
    try:
        start_d = datetime.strptime(start_date, "%Y-%m-%d").date()
        end_d = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        return 422, {"ok": False, "error": "invalid_date", "message": "日期非法"}
    span_days = (end_d - start_d).days + 1
    if span_days < 1 or span_days > 7:
        return 422, {"ok": False, "error": "invalid_date_range", "message": "日期跨度必须在 1~7 天内且 endDate >= startDate"}

    include_snippets = req.get("includeDocSnippets") is not False
    budget_seconds = _clamp_int(req.get("budgetSeconds"), 16, 5, 45)
    max_files = _clamp_int(req.get("maxFiles"), 60, 1, 120)
    max_browser = _clamp_int(req.get("maxBrowserItems"), 60, 1, 120)

    next_day = (end_d + timedelta(days=1)).strftime("%Y-%m-%d")
    start_iso = f"{start_date}T00:00:00+08:00"
    end_iso = f"{next_day}T00:00:00+08:00"
    start_ts = datetime(start_d.year, start_d.month, start_d.day, tzinfo=SHANGHAI_TZ).timestamp()
    end_ts = datetime(end_d.year, end_d.month, end_d.day, tzinfo=SHANGHAI_TZ).timestamp() + 86400.0

    started_at = time.monotonic()
    total_deadline = started_at + float(budget_seconds)
    # Independent per-track budgets running concurrently so file scan never starves Chrome (>=3s) or Git (>=1.5s).
    files_deadline = started_at + max(2.0, float(budget_seconds) - 0.5)
    chrome_deadline = started_at + min(float(budget_seconds), max(3.0, float(budget_seconds) * 0.45))
    git_deadline = started_at + min(float(budget_seconds), max(1.5, float(budget_seconds) * 0.25))

    warnings: list[str] = []
    warnings_lock = threading.Lock()

    def add_warning(msg: str) -> None:
        with warnings_lock:
            warnings.append(msg)

    home = _resolve_home()
    pool = ThreadPoolExecutor(max_workers=3)
    try:
        fut_files = pool.submit(
            _collect_local_files,
            home, start_iso, end_iso, start_ts, end_ts,
            include_doc_snippets=include_snippets,
            max_files=max_files,
            deadline=files_deadline,
            add_warning=add_warning,
        )
        fut_chrome = pool.submit(
            _collect_chrome_traces,
            home, start_ts, end_ts,
            max_items=max_browser,
            deadline=chrome_deadline,
            add_warning=add_warning,
        )
        fut_git = pool.submit(
            _collect_git_commits,
            start_iso, end_iso, start_ts, end_ts,
            git_deadline,
            add_warning,
        )
        wait_timeout = max(0.5, total_deadline - time.monotonic())
        done, _ = futures_wait([fut_files, fut_chrome, fut_git], timeout=wait_timeout)

        if fut_files in done:
            try:
                files_result = fut_files.result(timeout=0)
            except Exception as exc:
                add_warning(f"files: {type(exc).__name__}")
                files_result = {"spotlightEnabled": False, "rootStatuses": {}, "snippetsExtracted": 0, "snippetsTruncated": True, "modifiedOrCreated": [], "viewedOnly": []}
        else:
            fut_files.cancel()
            add_warning("files: budget_timeout")
            files_result = {"spotlightEnabled": False, "rootStatuses": {}, "snippetsExtracted": 0, "snippetsTruncated": True, "modifiedOrCreated": [], "viewedOnly": []}

        if fut_chrome in done:
            try:
                chrome_result = fut_chrome.result(timeout=0)
            except Exception as exc:
                add_warning(f"chrome: {type(exc).__name__}")
                chrome_result = {"status": "error", "profilesScanned": [], "localOpsSystemVisits": 0, "visits": [], "downloads": []}
        else:
            fut_chrome.cancel()
            add_warning("chrome: budget_timeout")
            chrome_result = {"status": "timeout", "profilesScanned": [], "localOpsSystemVisits": 0, "visits": [], "downloads": []}

        if fut_git in done:
            try:
                git_result = fut_git.result(timeout=0)
            except Exception as exc:
                add_warning(f"git: {type(exc).__name__}")
                git_result = {"status": "error", "commits": [], "publishedReceipt": _read_published_receipt()}
        else:
            fut_git.cancel()
            add_warning("git: budget_timeout")
            git_result = {"status": "timeout", "commits": [], "publishedReceipt": _read_published_receipt()}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    with warnings_lock:
        warnings_snapshot = list(warnings)

    elapsed_ms = int((time.monotonic() - started_at) * 1000)
    return 200, {
        "ok": True,
        "startDate": start_date,
        "endDate": end_date,
        "budgetSeconds": budget_seconds,
        "elapsedMs": elapsed_ms,
        "warnings": warnings_snapshot,
        "files": files_result,
        "chrome": chrome_result,
        "git": git_result,
    }


def _open_dir_chain_nofollow(base: Path, segments: tuple[str, ...], *, create_from_index: int = 1) -> int:
    """Walk directories from `base` using O_DIRECTORY | O_NOFOLLOW; returns final dir_fd."""
    if base.is_symlink():
        raise ValueError("symlink_not_allowed")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    cur_fd = os.open(str(base), dir_flags)
    try:
        for idx, seg in enumerate(segments):
            if seg in ("", ".", "..") or "/" in seg or "\\" in seg:
                raise ValueError("invalid_path_segment")
            try:
                next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if idx < create_from_index:
                    raise
                try:
                    os.mkdir(seg, 0o700, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("symlink_not_allowed") from exc
                raise
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except Exception:
        os.close(cur_fd)
        raise


def handle_archive_markdown(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    business_date = _clean_str(req.get("businessDate"), 32)
    if not _DATE_ONLY_RE.fullmatch(business_date):
        return 422, {"ok": False, "error": "invalid_business_date", "message": "businessDate 必须严格匹配 YYYY-MM-DD"}
    try:
        parsed_dt = datetime.strptime(business_date, "%Y-%m-%d")
    except ValueError:
        return 422, {"ok": False, "error": "invalid_business_date", "message": "businessDate 不是合法日历日期"}
    if not (2020 <= parsed_dt.year <= 2100):
        return 422, {"ok": False, "error": "invalid_business_date", "message": "businessDate 年份必须在 2020~2100 之间"}

    markdown = req.get("markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        return 422, {"ok": False, "error": "invalid_markdown", "message": "markdown 必须为非空字符串"}
    raw_bytes = markdown.encode("utf-8")
    if len(raw_bytes) > MAX_ARCHIVE_MARKDOWN_BYTES:
        return 413, {"ok": False, "error": "markdown_too_large", "message": "markdown 超过 512 KB 大小上限"}

    yyyy_mm = business_date[:7]
    file_name = f"{business_date}_每日工作痕迹与日志草稿.md"
    dir_segments = ("Documents", "01-工作", "每日工作痕迹台账", yyyy_mm)
    rel_segments = (*dir_segments, file_name)
    home = _resolve_home()

    dir_fd = -1
    try:
        dir_fd = _open_dir_chain_nofollow(home, dir_segments, create_from_index=0)
        # Reject existing symlink (including dangling symlink) or non-regular file at target
        try:
            existing_st = os.lstat(file_name, dir_fd=dir_fd)
            if stat.S_ISLNK(existing_st.st_mode) or not stat.S_ISREG(existing_st.st_mode):
                return 403, {"ok": False, "error": "symlink_not_allowed", "message": "目标归档文件为软链或非常规文件，拒绝覆写"}
        except FileNotFoundError:
            pass

        tmp_name = f".{file_name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(raw_bytes)
            written = 0
            while written < len(raw_bytes):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        except Exception:
            os.close(fd)
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
        os.close(fd)

        try:
            os.replace(tmp_name, file_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.fsync(dir_fd)
        except Exception:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
    except ValueError as exc:
        return 403, {"ok": False, "error": str(exc), "message": "归档路径包含软链或非法片段，拒绝写入"}
    except PermissionError:
        return 403, {"ok": False, "error": "tcc_permission_denied", "message": "缺少写入 Documents 目录权限"}
    except OSError as exc:
        return 500, {"ok": False, "error": "archive_write_failed", "message": f"原子写入台账失败：{type(exc).__name__}"}
    finally:
        if dir_fd >= 0:
            os.close(dir_fd)

    digest = hashlib.sha256(raw_bytes).hexdigest()
    rel_posix = "/".join(rel_segments)
    return 200, {
        "ok": True,
        "businessDate": business_date,
        "relativePath": rel_posix,
        "bytes": len(raw_bytes),
        "sha256": digest,
    }


class WorkTraceBridgeHandler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(SOCKET_TIMEOUT_SECONDS)

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_authenticated_json(self, *, max_bytes: int) -> dict[str, Any] | None:
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        try:
            length = int(raw_len)
        except ValueError:
            self._send(400, {"ok": False, "error": "invalid_content_length"})
            return None
        if length <= 0 or length > max_bytes:
            self._send(413, {"ok": False, "error": "invalid_payload_size"})
            return None
        ts = self.headers.get("X-Teruisi-Timestamp", "")
        sig = self.headers.get("X-Teruisi-Signature", "")
        if not _timestamp_valid(ts) or not sig:
            self._send(403, {"ok": False, "error": "invalid_hmac_signature"})
            return None
        body = self.rfile.read(length)
        if not _verify_hmac(ts, body, sig):
            self._send(403, {"ok": False, "error": "invalid_hmac_signature"})
            return None
        try:
            req = json.loads(body.decode("utf-8"))
        except ValueError:
            self._send(400, {"ok": False, "error": "invalid_json"})
            return None
        if not isinstance(req, dict):
            self._send(400, {"ok": False, "error": "invalid_json"})
            return None
        return req

    def _is_safe_loopback_request(self) -> bool:
        if self.headers.get("Origin"):
            return False
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        if not host_hdr:
            return True
        port = int(getattr(self.server, "server_port", os.environ.get("TERUISI_WORK_TRACE_BRIDGE_PORT", str(PORT))))
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost", f"[::1]:{port}", "[::1]"}
        return host_hdr in allowed

    def do_GET(self) -> None:
        if not self._is_safe_loopback_request():
            self._send(403, {"ok": False, "error": "forbidden_host_or_origin"})
            return
        if self.path == "/health":
            self._send(
                200,
                {
                    "ok": True,
                    "host": HOST,
                    "port": int(os.environ.get("TERUISI_WORK_TRACE_BRIDGE_PORT", str(PORT))),
                    "pid": os.getpid(),
                    "codeDigest": CODE_DIGEST,
                    "tccStatus": get_tcc_status(),
                },
            )
            return
        self._send(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        if not self._is_safe_loopback_request():
            self._send(403, {"ok": False, "error": "forbidden_host_or_origin"})
            return
        if self.path == "/v1/collect":
            req = self._read_authenticated_json(max_bytes=MAX_COLLECT_BODY_BYTES)
            if req is None:
                return
            status, payload = handle_collect(req)
            self._send(status, payload)
            return
        if self.path == "/v1/git":
            req = self._read_authenticated_json(max_bytes=MAX_COLLECT_BODY_BYTES)
            if req is None:
                return
            status, payload = handle_git(req)
            self._send(status, payload)
            return
        if self.path == "/v1/archive-markdown":
            req = self._read_authenticated_json(max_bytes=MAX_ARCHIVE_BODY_BYTES)
            if req is None:
                return
            status, payload = handle_archive_markdown(req)
            self._send(status, payload)
            return
        self._send(404, {"ok": False, "error": "not_found"})


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--extract-snippet":
        snippet_val = _extract_document_snippet(Path(sys.argv[2]))
        print(json.dumps({"snippet": snippet_val}, ensure_ascii=False))
        raise SystemExit(0)
    if len(_load_secret()) < 16:
        raise SystemExit(
            "TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE (0600, non-symlink, owned by current UID) or "
            "TERUISI_WORK_TRACE_BRIDGE_SECRET (>= 16 chars) must be configured."
        )
    bind_port = int(os.environ.get("TERUISI_WORK_TRACE_BRIDGE_PORT", str(PORT)))
    server = ThreadingHTTPServer((HOST, bind_port), WorkTraceBridgeHandler)
    print(f"TERUISI work-trace loopback bridge listening on http://{HOST}:{bind_port}", flush=True)
    server.serve_forever()
