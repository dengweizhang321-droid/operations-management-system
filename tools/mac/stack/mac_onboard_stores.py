#!/usr/bin/env python3
"""TERUISI 剩余店铺凭据弹窗录入与自动导入规则同步工具。

功能：
- 查看各账号的凭据就绪度与自动导入规则开启情况；
- 逐个为尚未录入密码的店铺弹出 macOS 原生钥匙串安全录入窗口（workflow-vault setup）；
- 每完成一个店铺的录入，自动同步开启 backend/workflow/autoimport_rules.json 中该店铺对应的全部规则。
"""

from __future__ import annotations

import argparse
import fcntl
import tempfile
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stack_layout  # noqa: E402

LAYOUT = stack_layout.load()
# Same resolution as lib/jackyun/mac-vault.ts resolveWorkflowVaultBinary().
VAULT_BIN = Path(
    (os.environ.get("TERUISI_WORKFLOW_VAULT_BIN") or "").strip()
    or LAYOUT.home / "Documents/Codex/工作流账户密码/bin/workflow-vault"
)
RULES_PATH = LAYOUT.backend / "workflow/autoimport_rules.json"


def list_vault_accounts() -> list[dict]:
    res = subprocess.run([str(VAULT_BIN), "account", "list"], capture_output=True, text=True, check=True)
    return json.loads(res.stdout).get("accounts") or []


def sync_rules_with_vault(target_key: str) -> dict:
    with (LAYOUT.runtime_dir / "mac-publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return enable_ready_rules(target_key)


def enable_ready_rules(target_key: str) -> dict:
    accounts = {a["accountKey"]: a for a in list_vault_accounts()}
    if not target_key or target_key not in accounts:
        raise SystemExit("请指定有效的 --key 账号")
    data = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    rules = data.get("rules") or []
    newly_enabled = []
    enabled_count = 0
    disabled_list = []

    for rule in rules:
        acc_key = rule.get("accountKey", "")
        vault_key = "jackyun" if acc_key == "jackyun-main" else acc_key
        acct = accounts.get(vault_key)
        ready = bool(acct and acct.get("credentialReady") is True)
        if ready and target_key == vault_key and not rule.get("manualEnableOnly") and not rule.get("enabled"):
            rule["enabled"] = True
            newly_enabled.append(rule["ruleKey"])
        if rule.get("enabled"):
            enabled_count += 1
        else:
            disabled_list.append((rule["ruleKey"], vault_key, acct.get("label") if acct else vault_key))

    if not accounts[target_key].get("credentialReady") is True:
        raise SystemExit("钥匙串未确认凭据就绪，保留定时开关")
    if newly_enabled:
        tmp = tempfile.NamedTemporaryFile(mode="w", dir=RULES_PATH.parent, delete=False, encoding="utf-8")
        try:
            with tmp:
                json.dump(data, tmp, ensure_ascii=False, indent=2)
                tmp.write("\n")
            os.replace(tmp.name, RULES_PATH)
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    return {
        "totalRules": len(rules),
        "enabledRules": enabled_count,
        "newlyEnabled": newly_enabled,
        "disabledRules": disabled_list,
    }


def print_status() -> None:
    accounts = list_vault_accounts()
    data = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    rules = data.get("rules") or []
    ready_cnt = sum(1 for a in accounts if a.get("credentialReady"))
    enabled_cnt = sum(1 for r in rules if r.get("enabled"))
    print(f"账号凭据就绪：{ready_cnt}/{len(accounts)} | 定时导入规则已开启：{enabled_cnt}/{len(rules)}\n")
    for a in accounts:
        mark = "✅ 已录入" if a.get("credentialReady") else "⏳ 待录入"
        print(f"  {mark}  {a['accountKey']:28s}  {a['label']}  (端口 {a['debugPort']})")


def onboard_interactive(target_key: str | None = None) -> None:
    accounts = list_vault_accounts()
    pending = [
        a for a in accounts
        if (target_key and a["accountKey"] == target_key)
        or (not target_key and not a.get("credentialReady"))
    ]
    if not pending:
        if target_key is not None:
            raise SystemExit("账号不存在")
        print("没有待录入账号，保留全部定时开关。")
        return

    print(f"共有 {len(pending)} 个店铺待录入账号密码（每个都会弹出系统安全密码框；点取消可跳过当前店铺）：\n")
    for idx, acct in enumerate(pending, 1):
        key = acct["accountKey"]
        label = acct["label"]
        print(f"[{idx}/{len(pending)}] 正在弹出安全密码框：{label}（{key}）...")
        res = subprocess.run([str(VAULT_BIN), "setup", key], check=False)
        if res.returncode == 0:
            summary = sync_rules_with_vault(key)
            print(f"  ✅ {label} 已加密保存！自动启用规则：{summary['newlyEnabled'] or '（已启用）'}")
            ans = input("  是否现在打开该店铺独立 Chrome 完成首次登录/过验证码？[Y/n] ").strip().lower()
            if ans in ("", "y", "yes"):
                subprocess.run([str(VAULT_BIN), "chrome", "launch", key], check=False)
                input("  请在弹出的 Chrome 中完成登录确认后，按回车继续下一个店铺...")
        else:
            print(f"  ⏭ 已跳过 {label}，稍后可随时重新运行本脚本补录。")

    print("\n--- 最终同步状态 ---")
    print_status()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("status", "sync", "onboard"), default="onboard", nargs="?")
    parser.add_argument("--key", default=None)
    args = parser.parse_args()
    LAYOUT.require_running_copy()
    if args.key is not None and not args.key.strip():
        parser.error("--key 不能为空")
    if args.action == "status":
        print_status()
    elif args.action == "sync":
        print(json.dumps(sync_rules_with_vault(args.key), ensure_ascii=False, indent=2))
    else:
        onboard_interactive(args.key)


if __name__ == "__main__":
    main()
