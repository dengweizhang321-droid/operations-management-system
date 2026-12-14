"""Report only the known obsolete Mac migration entry points. Never follow links."""
import argparse
import json
from pathlib import Path

STACK = ("mac_autoimport_helper.sh", "mac_daemon_supervisor.py", "mac_dingtalk_service.py",
         "mac_onboard_stores.py", "mac_postgres_backup.py", "mac_publish.py", "mac_verify_stack.py")
LAUNCHERS = ("main.applescript", "start.py", "发布到Mac运行版.command",
             "录入剩余店铺密码并开启定时导入.command", "运营管理系统（本地版）.app")


def inspect(repo: Path):
    local = repo / "本机文件"
    if not (repo / ".git").exists() or not local.is_dir() or local.is_symlink():
        raise SystemExit("请指定含本机文件的外层仓库")
    for directory, names in (("启动器", LAUNCHERS), ("运营系统迁移", STACK)):
        base = local / directory
        if base.is_symlink():
            raise SystemExit("拒绝跟随链接目录")
        for name in names:
            entry = base / name
            if entry.is_symlink():
                state = "link-review"
            elif entry.is_file() or (name.endswith(".app") and entry.is_dir()):
                state = "present"
            else:
                state = "absent-or-unexpected"
            yield {"entry": str(entry.relative_to(repo)), "state": state}
    link = local / "Mac 运行副本"
    state = "not-link"
    if link.is_symlink():
        old = Path.home() / "Library/Application Support/TeruisiMac/local"
        state = "old-target" if link.readlink() == old else "different-target"
    yield {"entry": str(link.relative_to(repo)), "state": state}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("repo", type=Path)
    print(json.dumps(list(inspect(parser.parse_args().repo)), ensure_ascii=False, indent=2))
