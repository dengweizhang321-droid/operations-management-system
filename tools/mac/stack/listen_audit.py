"""Read-only listener address audit for the Mac running stack (5-2C step 4).

Parses `lsof -nP -w -iTCP -sTCP:LISTEN -Fpcn` (or `-Fpn`) output and checks:
1. Internal service ports (3000, 3100, 5791-5794, 8001-8102, 8111, 8112,
   55432, 9229) may ONLY listen on 127.0.0.1 or ::1.
   (8111 and 8112 are the AI Django services alongside 8001-8102.)
2. The staff gateway port (default 8443), when enabled (or when allowed IPs
   are configured), may ONLY listen on the explicitly configured LAN IP(s) —
   never on 0.0.0.0, *, or ::. Even when disabled, a wildcard bind on the
   gateway port is flagged.

This module is pure and safe for offline unit testing via sample lsof output.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import ipaddress
import json
import os
import subprocess
import sys
from typing import Iterable, Mapping

LSOF_TIMEOUT_SECONDS = 10.0

DEFAULT_LOOPBACK_PORTS: frozenset[int] = frozenset({
    3000,
    3100,
    5791, 5792, 5793, 5794,
    *range(8001, 8103),
    8111, 8112,
    55432,
    9229,
})

DEFAULT_GATEWAY_PORT = 8443
ALLOWED_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1"})
WILDCARD_HOSTS: frozenset[str] = frozenset({"", "*", "0.0.0.0", "::", "::ffff:0.0.0.0"})


@dataclass(frozen=True)
class ListenSocket:
    host: str
    port: int
    pid: int | None = None
    command: str | None = None
    raw: str = ""


@dataclass(frozen=True)
class ListenViolation:
    port: int
    host: str
    rule: str
    reason: str
    pid: int | None = None
    command: str | None = None

    def format_line(self) -> str:
        owner_parts = []
        if self.pid is not None:
            owner_parts.append(f"PID {self.pid}")
        if self.command:
            owner_parts.append(self.command)
        owner = f"（{', '.join(owner_parts)}）" if owner_parts else ""
        display_host = self.host if self.host else "<empty>"
        return f"端口 {self.port} 非法绑定地址 {display_host}{owner}：{self.reason}"

    def to_dict(self) -> dict[str, object]:
        return {
            "port": self.port,
            "host": self.host,
            "rule": self.rule,
            "reason": self.reason,
            "pid": self.pid,
            "command": self.command,
        }


@dataclass(frozen=True)
class ListenAuditReport:
    checked_sockets: int
    violations: tuple[ListenViolation, ...]
    gateway_enabled: bool
    gateway_port: int
    allowed_gateway_ips: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return len(self.violations) == 0

    def format_lines(self) -> list[str]:
        if self.ok:
            return [f"Listen audit: ok ({self.checked_sockets} sockets checked)"]
        lines = [f"Listen audit: WARNING ({len(self.violations)} violation(s), {self.checked_sockets} sockets checked)"]
        for violation in self.violations:
            lines.append(f"  - {violation.format_line()}")
        return lines

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "checkedSockets": self.checked_sockets,
            "gatewayEnabled": self.gateway_enabled,
            "gatewayPort": self.gateway_port,
            "allowedGatewayIps": list(self.allowed_gateway_ips),
            "violations": [item.to_dict() for item in self.violations],
        }


def normalize_host(raw_host: str) -> str:
    host = raw_host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    host = host.lower()
    if host and "%" not in host:
        try:
            ip = ipaddress.ip_address(host)
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                return f"::ffff:{ip.ipv4_mapped}"
            return str(ip)
        except ValueError:
            pass
    return host


def _is_wildcard_host(value: str) -> bool:
    normalized = normalize_host(value)
    if normalized in WILDCARD_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    if ip.is_unspecified:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None and ip.ipv4_mapped.is_unspecified:
        return True
    return False


def _is_valid_non_wildcard_ip(value: str) -> bool:
    normalized = normalize_host(value)
    if _is_wildcard_host(normalized):
        return False
    try:
        ipaddress.ip_address(normalized)
        return True
    except ValueError:
        return False


def parse_lsof_listen_output(output: str) -> list[ListenSocket]:
    """Parse `lsof -nP -w -iTCP -sTCP:LISTEN -Fpcn` (or `-Fpn`) output."""
    sockets: list[ListenSocket] = []
    current_pid: int | None = None
    current_cmd: str | None = None
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        field = line[0]
        value = line[1:]
        if field == "p":
            current_pid = int(value) if value.isdigit() else None
            current_cmd = None
        elif field == "c":
            current_cmd = value
        elif field == "n":
            endpoint = value.split("->", 1)[0].strip()
            host_part, sep, port_part = endpoint.rpartition(":")
            if not sep or not port_part.isdigit():
                continue
            port = int(port_part)
            sockets.append(ListenSocket(
                host=normalize_host(host_part),
                port=port,
                pid=current_pid,
                command=current_cmd,
                raw=endpoint,
            ))
    return sockets


def collect_lsof_output(timeout: float = LSOF_TIMEOUT_SECONDS) -> str:
    """Run lsof to list listening TCP sockets; raise on query failure."""
    try:
        res = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-w", "-iTCP", "-sTCP:LISTEN", "-Fpcn"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"无法执行 lsof 查询监听端口（{type(exc).__name__}）") from exc
    if res.returncode != 0 and (res.returncode != 1 or res.stdout.strip() or res.stderr.strip()):
        detail = (res.stderr or "").strip()[:200]
        raise RuntimeError(f"lsof 退出码 {res.returncode}" + (f"：{detail}" if detail else ""))
    return res.stdout


def gateway_config_from_env(environ: Mapping[str, str] | None = None) -> tuple[bool, int, tuple[str, ...]]:
    env = os.environ if environ is None else environ
    raw_port = (env.get("TERUISI_STAFF_GATEWAY_PORT") or "").strip()
    port = DEFAULT_GATEWAY_PORT
    if raw_port.isdigit():
        parsed = int(raw_port)
        if 1 <= parsed <= 65535:
            port = parsed
    raw_ips = (env.get("TERUISI_STAFF_GATEWAY_BIND_IP") or env.get("TERUISI_STAFF_GATEWAY_IPS") or "").strip()
    ips = tuple(item.strip() for item in raw_ips.split(",") if item.strip())
    raw_enabled = (env.get("TERUISI_STAFF_GATEWAY_ENABLED") or "").strip().lower()
    enabled = raw_enabled in {"1", "true", "yes", "on"} or bool(ips)
    return enabled, port, ips


def audit_listeners(
    sockets: Iterable[ListenSocket],
    *,
    loopback_ports: Iterable[int] = DEFAULT_LOOPBACK_PORTS,
    gateway_enabled: bool = False,
    gateway_port: int = DEFAULT_GATEWAY_PORT,
    allowed_gateway_ips: Iterable[str] = (),
) -> ListenAuditReport:
    loopback_set = frozenset(loopback_ports)
    raw_allowed = tuple(normalize_host(ip) for ip in allowed_gateway_ips if ip.strip())
    enforce_gateway = gateway_enabled or bool(raw_allowed)
    valid_allowed = tuple(ip for ip in raw_allowed if _is_valid_non_wildcard_ip(ip))
    valid_allowed_set = frozenset(valid_allowed)

    violations: list[ListenViolation] = []
    if enforce_gateway:
        if not raw_allowed:
            violations.append(ListenViolation(
                port=gateway_port,
                host="<unconfigured>",
                rule="gateway_config",
                reason="已启用员工网关但未配置允许监听的指定局域网 IP",
            ))
        else:
            for ip in raw_allowed:
                if not _is_valid_non_wildcard_ip(ip):
                    violations.append(ListenViolation(
                        port=gateway_port,
                        host=ip,
                        rule="gateway_config",
                        reason="员工网关允许地址配置非法，严禁使用 0.0.0.0 / * / :: 或非 IP 值",
                    ))

    socket_list = list(sockets)
    for sock in socket_list:
        host = normalize_host(sock.host)
        if sock.port in loopback_set:
            if host not in ALLOWED_LOOPBACK_HOSTS:
                reason = (
                    "内部服务严禁监听通配地址，只能监听 127.0.0.1 或 ::1"
                    if _is_wildcard_host(host)
                    else "内部服务只能监听 127.0.0.1 或 ::1"
                )
                violations.append(ListenViolation(
                    port=sock.port,
                    host=host,
                    rule="loopback_only",
                    reason=reason,
                    pid=sock.pid,
                    command=sock.command,
                ))
        elif sock.port == gateway_port:
            if _is_wildcard_host(host):
                violations.append(ListenViolation(
                    port=sock.port,
                    host=host,
                    rule="gateway_bind",
                    reason="员工网关端口严禁监听 0.0.0.0 / * / ::，必须绑定指定局域网 IP",
                    pid=sock.pid,
                    command=sock.command,
                ))
            elif enforce_gateway and host not in valid_allowed_set:
                expected = ", ".join(valid_allowed) if valid_allowed else "（无有效配置）"
                violations.append(ListenViolation(
                    port=sock.port,
                    host=host,
                    rule="gateway_bind",
                    reason=f"员工网关端口未绑定到配置的指定局域网 IP（允许：{expected}）",
                    pid=sock.pid,
                    command=sock.command,
                ))

    return ListenAuditReport(
        checked_sockets=len(socket_list),
        violations=tuple(violations),
        gateway_enabled=enforce_gateway,
        gateway_port=gateway_port,
        allowed_gateway_ips=valid_allowed,
    )


def audit_lsof_output(
    output: str,
    *,
    loopback_ports: Iterable[int] = DEFAULT_LOOPBACK_PORTS,
    gateway_enabled: bool = False,
    gateway_port: int = DEFAULT_GATEWAY_PORT,
    allowed_gateway_ips: Iterable[str] = (),
) -> ListenAuditReport:
    return audit_listeners(
        parse_lsof_listen_output(output),
        loopback_ports=loopback_ports,
        gateway_enabled=gateway_enabled,
        gateway_port=gateway_port,
        allowed_gateway_ips=allowed_gateway_ips,
    )


def audit_system_listeners(environ: Mapping[str, str] | None = None) -> ListenAuditReport:
    enabled, port, ips = gateway_config_from_env(environ)
    return audit_lsof_output(
        collect_lsof_output(),
        gateway_enabled=enabled,
        gateway_port=port,
        allowed_gateway_ips=ips,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="巡检 Mac 本机服务与员工网关监听地址")
    parser.add_argument("--gateway-port", type=int, default=DEFAULT_GATEWAY_PORT)
    parser.add_argument("--gateway-ip", action="append", default=[])
    parser.add_argument("--gateway-enabled", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = audit_lsof_output(
            collect_lsof_output(),
            gateway_enabled=args.gateway_enabled or bool(args.gateway_ip),
            gateway_port=args.gateway_port,
            allowed_gateway_ips=args.gateway_ip,
        )
    except RuntimeError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"Listen audit: unavailable ({exc})", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        for line in report.format_lines():
            print(line)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
