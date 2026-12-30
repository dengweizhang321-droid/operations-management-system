"""Where the Mac running stack lives: derived from this file's checkout plus an optional config.

The scripts in tools/mac/stack run from the deployed running copy (the checkout
that mac_publish.py syncs into, e.g. 本机文件/运营系统迁移/系统源码). The running
copy is therefore the repository that contains this file, the same rule
tools/mac/lima_control.py uses. The rest follows from the fixed host layout:

  <hostRoot>/                  = parent of the running copy (运营系统迁移)
    <appRoot>/                 running copy; .dev.vars and .runtime/ stay out of Git
    PostgreSQL/                Postgres.app, pgdata, *.secret*, dingtalk files
    运营系统迁移到Mac/          migration material (DingTalk config template)
  <sourceRepo>                 = <hostRoot>/../..  the dev checkout publish reads from
  ~/Library/Application Support/TeruisiMac   node/dws tools, pg socket, state

Optional overrides: a JSON object at $TERUISI_MAC_STACK_CONFIG, otherwise
~/Library/Application Support/TeruisiMac/mac-stack.json. Every key is optional
and must be an absolute path: appRoot, pgRoot, sourceRepo, supportDir. With no
file the defaults above apply, which is the current layout of this Mac.

This module only computes paths. Secrets, password files, .dev.vars and the
PostgreSQL data directory are never copied into Git; the scripts read them in place.
"""
from __future__ import annotations

from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import secrets
import stat

HERE = Path(__file__).resolve().parent
CONFIG_ENV = "TERUISI_MAC_STACK_CONFIG"
PROXY_ENV = frozenset({"http_proxy", "https_proxy", "all_proxy", "no_proxy", "node_use_env_proxy"})
CONFIG_NAME = "mac-stack.json"
CONFIG_KEYS = ("appRoot", "pgRoot", "sourceRepo", "supportDir")
# Passed to mac_autoimport_helper.sh so a config override reaches the shell script too.
APP_ROOT_ENV = "TERUISI_MAC_APP_ROOT"
SUPPORT_DIR_ENV = "TERUISI_MAC_SUPPORT_DIR"


def checkout_root() -> Path:
    """tools/mac/stack/stack_layout.py -> repository root."""
    return HERE.parents[2]


def default_support_dir(home: Path) -> Path:
    return home / "Library/Application Support/TeruisiMac"


def config_path(environ: dict[str, str], home: Path) -> Path:
    raw = (environ.get(CONFIG_ENV) or "").strip()
    return Path(raw) if raw else default_support_dir(home) / CONFIG_NAME


def read_config(path: Path) -> dict[str, Path]:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("mac_stack_config_not_object")
    unknown = sorted(set(data) - set(CONFIG_KEYS))
    if unknown:
        raise ValueError("mac_stack_config_unknown_keys:" + ",".join(unknown))
    result: dict[str, Path] = {}
    for key, value in data.items():
        if not isinstance(value, str) or not value.strip() or not Path(value).is_absolute():
            raise ValueError(f"mac_stack_config_{key}_not_absolute")
        result[key] = Path(value)
    return result


@dataclass(frozen=True)
class Layout:
    app_root: Path
    pg_root: Path
    source_repo: Path
    support_dir: Path
    home: Path

    # ---- running copy
    @property
    def host_root(self) -> Path:
        return self.app_root.parent

    @property
    def backend(self) -> Path:
        return self.app_root / "backend"

    @property
    def stack_dir(self) -> Path:
        return self.app_root / "tools/mac/stack"

    @property
    def runtime_dir(self) -> Path:
        return self.app_root / ".runtime/mac-pg-runtime"

    @property
    def venv_python(self) -> Path:
        return self.runtime_dir / "venv/bin/python"

    @property
    def logs_dir(self) -> Path:
        return self.runtime_dir / "logs"

    @property
    def pause_file(self) -> Path:
        """Publish/maintenance pause lock honoured by the supervisor."""
        return self.runtime_dir / "supervisor.pause"

    @property
    def stack_lock_file(self) -> Path:
        """Held around every `mac_verify_stack.py start`: desktop app, supervisor, publish."""
        return self.runtime_dir / "desktop-launch.lock"

    @property
    def dingtalk_enabled_file(self) -> Path:
        return self.runtime_dir / "dingtalk-enabled.json"

    # ---- PostgreSQL (data and secrets stay outside Git)
    @property
    def pg_bin(self) -> Path:
        return self.pg_root / "Postgres.app/Contents/Versions/17/bin"

    @property
    def pg_data(self) -> Path:
        return self.pg_root / "pgdata"

    @property
    def pg_sock(self) -> Path:
        return self.support_dir / "pgsocket17"

    # ---- user tools
    @property
    def node_bin_dir(self) -> Path:
        return self.support_dir / "tools/bin"

    @property
    def local_bin_dir(self) -> Path:
        return self.home / ".local/bin"

    def script(self, name: str) -> Path:
        return self.stack_dir / name

    def helper_env(self, base: dict[str, str] | None = None) -> dict[str, str]:
        """Environment for mac_autoimport_helper.sh: inherit, plus the resolved roots.

        Proxy settings of the calling shell are dropped: with them the helper sends its
        own http://localhost:3000 calls to that proxy and can no longer claim any task."""
        env = {key: value for key, value in (os.environ if base is None else base).items()
               if key.lower() not in PROXY_ENV}
        env[APP_ROOT_ENV] = str(self.app_root)
        env[SUPPORT_DIR_ENV] = str(self.support_dir)
        return env

    def approved_groups(self, role: str) -> str:
        # A production profile alone must never widen any delivery audience.
        path = self.support_dir / "weekly-groups.json"
        if role not in {"workflow_reader", "workflow_writer"}:
            return "测试群聊"
        try:
            info = path.lstat()
        except FileNotFoundError:
            return "测试群聊"
        except OSError:
            return ""
        try:
            if path.is_symlink() or not path.is_file() or info.st_size > 65536:
                return ""
            groups = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        if (not isinstance(groups, list) or not 1 <= len(groups) <= 50 or
                any(not isinstance(g, str) or not g.strip() or len(g) > 200
                    or "," in g or not g.isprintable() for g in groups)):
            return ""
        return ",".join(g.strip() for g in groups)

    def require_running_copy(self) -> None:
        """Refuse to act on a dev checkout: only the running copy has the Mac venv."""
        if not self.venv_python.is_file():
            raise SystemExit(
                f"{self.app_root} 不是 Mac 运行副本（缺少 .runtime/mac-pg-runtime/venv）。"
                f"请从运行副本执行，或在 {CONFIG_NAME} 中设置 appRoot。"
            )

    def require_source_repo(self) -> None:
        if self.source_repo.resolve() == self.app_root.resolve():
            raise SystemExit("发布来源与运行副本是同一目录，拒绝发布。")
        if not (self.source_repo / ".git").exists():
            raise SystemExit(
                f"发布来源 {self.source_repo} 不是 Git 检出。请在 {CONFIG_NAME} 中设置 sourceRepo。"
            )


def ensure_work_trace_bridge_secret(pg_root: Path, filename: str = "work_trace_bridge.secret") -> str:
    """Race-free, symlink-safe creation/reading of the 5794 HMAC secret file (0600).

    Shared across mac_verify_stack, mac_dingtalk_service, and install_work_trace_bridge:
    - Existing file is opened with O_RDONLY | O_NOFOLLOW, checked via fstat for regular file,
      current UID ownership, <= 4096 bytes, and tightened to 0600 via fchmod if loose.
    - New file is written + fsynced to a 0600 unique temp file, then atomically published via
      os.link() (never leaving a 0-byte window visible to concurrent readers).
    """
    root = Path(pg_root)
    root.mkdir(parents=True, exist_ok=True)
    target = root / filename
    uid = os.getuid()

    def _read_existing() -> str | None:
        try:
            fd = os.open(str(target), os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise RuntimeError(f"work_trace_bridge_secret_is_symlink: {target}") from exc
            raise
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise RuntimeError(f"work_trace_bridge_secret_not_regular_file: {target}")
            if st.st_uid != uid:
                raise RuntimeError(f"work_trace_bridge_secret_wrong_owner: {target}")
            if st.st_size > 4096:
                raise RuntimeError(f"work_trace_bridge_secret_too_large: {target}")
            if (st.st_mode & 0o077) != 0:
                os.fchmod(fd, 0o600)
            raw = os.read(fd, 4097)
        finally:
            os.close(fd)
        val = raw.decode("utf-8", errors="strict").strip()
        return val if len(val) >= 32 else ""

    existing = _read_existing()
    if existing:
        return existing

    val = secrets.token_hex(32)
    tmp = root / f".{filename}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (val + "\n").encode("utf-8"))
        os.fsync(fd)
    except Exception:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    os.close(fd)

    try:
        if existing is None:
            try:
                os.link(str(tmp), str(target))
                return val
            except FileExistsError:
                raced = _read_existing()
                if raced:
                    return raced
        os.replace(str(tmp), str(target))
        os.chmod(str(target), 0o600)
        return val
    finally:
        tmp.unlink(missing_ok=True)


def load(environ: dict[str, str] | None = None, home: Path | None = None,
         app_root: Path | None = None) -> Layout:
    environ = dict(os.environ if environ is None else environ)
    home = Path(home) if home is not None else Path.home()
    config = read_config(config_path(environ, home))
    root = config.get("appRoot") or Path(app_root or checkout_root())
    return Layout(
        app_root=root,
        pg_root=config.get("pgRoot") or root.parent / "PostgreSQL",
        source_repo=config.get("sourceRepo") or root.parent.parent.parent,
        support_dir=config.get("supportDir") or default_support_dir(home),
        home=home,
    )
