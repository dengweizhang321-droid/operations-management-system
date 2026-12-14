"""npm service entry points. Never sync files, migrate or write a receipt."""
import argparse
from pathlib import Path
import subprocess
import sys

import mac_publish as stack
from stack_process import acquire_lock


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("status", "start", "stop", "restart", "restart-full", "logs"))
    action = parser.parse_args().action
    if sys.platform != "darwin" or Path(__file__).resolve().parents[3] != stack.LAYOUT.app_root:
        parser.error("请在 Mac 运行副本执行")
    stack.LAYOUT.require_running_copy()
    if action == "logs":
        for log in sorted(stack.LAYOUT.logs_dir.glob("*.log")):
            if log.is_file() and not log.is_symlink():
                print(log)
        return
    command = [str(stack.VENV_PYTHON), str(stack.VERIFY_STACK_SCRIPT)]
    if action == "status":
        raise SystemExit(subprocess.call([*command, "status"]))
    lock = acquire_lock(stack.PUBLISH_LOCK, 0.5)
    if not lock:
        parser.error("服务维护或备份正在进行")
    with lock, stack.maintenance_window(True) as (_, deferred):
        if deferred:
            parser.error(deferred)
        if action == "restart":
            stack.restart_worker_only()
        elif action == "restart-full":
            stack.restart_django_and_worker()
        else:
            subprocess.run([*command, action], check=True)
            if action == "stop":
                print("已请求停止应用服务，守护进程仍会拉起服务。")


if __name__ == "__main__":
    main()
