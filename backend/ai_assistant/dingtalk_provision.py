"""One-time operator verification through DWS; never imported by delivery workers."""
import json
import os
import shutil
import subprocess
from pathlib import Path
from .policy import AiError


def _command():
    if os.name == "nt":
        launcher = shutil.which("dws.cmd") or shutil.which("dws.ps1")
        root = Path(launcher).parent if launcher else None
        node = shutil.which("node.exe")
        cli = root / "node_modules/dingtalk-workspace-cli/bin/dws.js" if root else None
        if not node or not cli or not cli.is_file():
            raise AiError("DWS 不可用", "channel_unavailable", 503)
        return [node, str(cli)]
    found = shutil.which("dws")
    if not found:
        fallback = Path.home() / ".local/bin/dws"
        found = str(fallback) if fallback.is_file() else ""
    return [found]


def _unwrap(payload):
    # dws >= 1.0.7x wraps developer commands as {"ok", "outcome", "data"}.
    if isinstance(payload, dict) and "data" in payload and "outcome" in payload and isinstance(payload["data"], dict):
        return payload["data"]
    return payload


def _run(args, profile):
    result = subprocess.run([*_command(), *args, "--profile", profile, "--format", "json"],
        capture_output=True, timeout=30, check=False,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    if result.returncode or len(result.stdout) > 1048576 or len(result.stderr) > 1048576:
        raise ValueError()
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict) or payload.get("success") is False or payload.get("ok") is False or payload.get("error"):
        raise ValueError()
    return payload


def _resolve_profile(config):
    """Newer dws stores organization profiles by corpId only; verify the bound user explicitly."""
    profile = config["profile"]
    try:
        _run(["contact", "user", "get-self"], profile)
        return profile
    except Exception:
        pass
    corp, _, user_id = profile.partition(":")
    if corp != config["corpId"] or not user_id:
        raise AiError("DWS 组织身份无法核验", "access_denied", 403)
    try:
        me = _run(["contact", "user", "get-self"], corp)
    except Exception:
        raise AiError("DWS 调用失败或结果未确认", "channel_unavailable", 503) from None
    result = me.get("result")
    record = result[0] if isinstance(result, list) and result else result if isinstance(result, dict) else {}
    employee = record.get("orgEmployeeModel", record) if isinstance(record, dict) else {}
    if str(employee.get("userId")) != user_id or employee.get("corpId", corp) != corp:
        raise AiError("DWS 当前登录账号与绑定账号不一致", "access_denied", 403)
    return corp


_PROFILE_CACHE = {}


def dws(args, profile):
    try:
        return _unwrap(_run(args, _PROFILE_CACHE.get(profile, profile)))
    except AiError:
        raise
    except Exception:
        raise AiError("DWS 调用失败或结果未确认", "channel_unavailable", 503) from None


def robot(config):
    # A live read lets DWS refresh an expired access token using the existing
    # refresh grant. Profile listing alone only reports the cached expiry.
    resolved = _resolve_profile(config)
    _PROFILE_CACHE[config["profile"]] = resolved
    profile = dws(["profile", "list"], config["profile"])
    matches = [p for p in profile.get("profiles", []) if p.get("profile") in (config["profile"], resolved)
               and p.get("corpId") == config["corpId"] and p.get("status") == "active"]
    if len(matches) != 1:
        raise AiError("DWS 组织身份无法核验", "access_denied", 403)
    apps = dws(["dev", "app", "list", "--robot-name", config["robotName"], "--page-size", "100"], config["profile"])
    matches = [a for a in apps.get("items", []) if a.get("robotName") == config["robotName"]]
    if len(matches) != 1 or matches[0].get("unifiedAppId") != config["unifiedAppId"]:
        raise AiError("机器人应用身份不唯一", "access_denied", 403)
    item = dws(["dev", "app", "robot", "get", "--unified-app-id", config["unifiedAppId"]], config["profile"])
    if any(item.get(k) != v for k, v in {"name": config["robotName"], "robotCode": config["robotCode"], "mode": "STREAM", "configured": True, "robotStatus": "ONLINE"}.items()):
        raise AiError("机器人配置不匹配或不可用", "access_denied", 403)


def _groups_from(payload):
    result = payload.get("result", payload)
    if isinstance(result, dict):
        return result.get("groups", result.get("items", [])), result.get("hasMore")
    return [], None


def verify_group(config, group):
    groups, has_more = _groups_from(dws(["chat", "search", "--query", group["name"], "--limit", "100", "--cursor", "0"], config["profile"]))
    matches = [g for g in groups if isinstance(g, dict) and g.get("title") == group["name"]]
    if has_more is True or len(matches) != 1 or matches[0].get("openConversationId") != group["id"]:
        raise AiError("指定群身份不唯一或已变化", "access_denied", 403)
    reply = dws(["chat", "group", "bots", "--group", group["id"]], config["profile"])
    result = reply.get("result", reply)
    bots = result.get("bots", []) if isinstance(result, dict) else []
    installed = [b for b in bots if b.get("name") == config["robotName"]]
    if len(installed) != 1 or installed[0].get("robotCode") != config["robotCode"] or installed[0].get("status") not in (1, "1", None):
        raise AiError("志高助手未唯一安装到指定群或已停用", "access_denied", 403)


def credentials(config):
    robot(config)
    for group in config["groups"]:
        verify_group(config, group)
    item = dws(["dev", "app", "credentials", "get", "--unified-app-id", config["unifiedAppId"]], config["profile"])
    if item.get("unifiedAppId") != config["unifiedAppId"] or item.get("appKey") != config["robotCode"] or not isinstance(item.get("appSecret"), str) or not item["appSecret"]:
        raise AiError("应用凭据身份核验失败", "access_denied", 403)
    return item["appKey"], item["appSecret"]
