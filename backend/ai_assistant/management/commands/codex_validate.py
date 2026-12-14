"""Consume sealed Codex objects on a dedicated ai_writer, never a web thread."""
import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from pandas_runner.server import Broker
from ai_assistant import codex_artifacts


class Converter:
    # The existing rootless broker's bounded, two-pipe CLI transport. No pandas
    # protocol, job code, database credentials, home directory or network access.
    command = Broker.command
    label = "teruisi.codex-preview=v1"

    def __init__(self, docker, socket, image, state):
        if not (docker.is_absolute() and docker.is_file() and socket.is_absolute()
                and socket.is_socket() and socket.stat().st_uid == os.getuid()
                and re.fullmatch("sha256:[0-9a-f]{64}", image)):
            raise CommandError("请提供受控 Docker 路径、本用户的 rootless 套接字和固定镜像 ID")
        self.image = image
        self.docker = str(docker)
        self.env = {"DOCKER_HOST": "unix://" + str(socket), "DOCKER_CONFIG": state, "PATH": "/usr/bin:/bin"}
        info = json.loads(self.command(["info", "--format", "{{json .}}"], maximum=128000))
        security = " ".join(info.get("SecurityOptions", []))
        if (info.get("OSType") != "linux" or "rootless" not in security or "seccomp" not in security
                or info.get("CgroupVersion") != "2"
                or any(info.get(k) is not True for k in ("MemoryLimit", "SwapLimit", "PidsLimit", "CpuCfsQuota"))):
            raise CommandError("预览运行时缺少 rootless 隔离或资源限额")
        meta = json.loads(self.command(["image", "inspect", image], maximum=128000))[0]
        if (meta["Id"] != image or meta["Os"] != "linux" or meta["Config"].get("Volumes")
                or meta["Config"]["Entrypoint"] != ["/usr/bin/python3", "-I", "-B", "/opt/validate.py"]):
            raise CommandError("转换镜像与校验入口不匹配")
        if self.command(["ps", "-aq", "--filter", "label=" + self.label]).strip():
            raise CommandError("检测到遗留的转换容器，请先核实")

    def run(self, filename, raw):
        ext = Path(filename).suffix[1:].lower()
        if not re.fullmatch("[a-z0-9]{1,8}", ext):
            return None
        name = "codex-preview-" + uuid.uuid4().hex
        try:
            self.command(["create", "--pull=never", "--name", name, "--label", self.label,
                          "--network=none", "--read-only", "--user=65532:65532", "--cap-drop=ALL",
                          "--security-opt=no-new-privileges:true", "--cpus=2", "--pids-limit=128",
                          "--memory=2g", "--memory-swap=2g", "--restart=no", "--log-driver=none",
                          "--ipc=private", "--cgroupns=private", "--ulimit=core=0:0",
                          "--ulimit=fsize=33554432:33554432",
                          "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=512m,mode=1777", "-i", self.image])
            cfg = json.loads(self.command(["inspect", name], maximum=128000))[0]
            host = cfg["HostConfig"]
            if (cfg["Image"] != self.image or cfg["Config"]["User"] != "65532:65532"
                    or host["NetworkMode"] != "none" or not host["ReadonlyRootfs"] or host["Privileged"]
                    or host.get("Binds") or host.get("Devices") or host["PidsLimit"] != 128
                    or host["CapDrop"] != ["ALL"] or host["SecurityOpt"] != ["no-new-privileges:true"]
                    or host["Memory"] != 2**31 or host["MemorySwap"] != 2**31
                    or host["NanoCpus"] != 2_000_000_000 or host["LogConfig"]["Type"] != "none"
                    or any(v.get("Type") != "tmpfs" for v in cfg.get("Mounts", []))):
                raise CommandError("转换容器隔离配置不符合要求")
            out = self.command(["start", "--attach", "--interactive", name],
                               raw=ext.encode() + b"\n" + raw, timeout=90, maximum=10 * 1024**2 + 128)
            state = json.loads(self.command(["inspect", "--format", "{{json .State}}", name]))
            if state["Running"] or state["OOMKilled"] or state["ExitCode"] != 0:
                raise ValueError("converter_failed")
            head, sep, body = out.partition(b"\n")
            if out == b"PREVIEW_LIMIT\n" and ext in {"docx", "pptx", "xlsx", "zip"}:
                return "", None, "预览超过 10 MiB，原件已通过格式检查"
            if head == b"REJECT":
                return None
            expected = {"docx": b"application/pdf", "pptx": b"application/pdf", "xlsx": b"application/json",
                        "zip": b"application/json"}.get(ext, b"")
            if not sep or head != b"OK " + expected or bool(body) != bool(expected):
                raise ValueError("invalid_preview_response")
            return expected.decode(), body or None, ""
        finally:
            try:
                self.command(["rm", "--force", name])
                if self.command(["ps", "-aq", "--filter", "name=^/" + name + "$"]).strip():
                    raise ValueError("cleanup")
            except Exception:
                raise CommandError("未确认转换容器已清理，停止领取任务") from None


class Command(BaseCommand):
    help = "在独立进程逐件校验 Codex 文件并持久化办公预览"

    def add_arguments(self, parser):
        parser.add_argument("--docker", type=Path, required=True)
        parser.add_argument("--socket", type=Path, required=True)
        parser.add_argument("--image", required=True)
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        import fcntl
        import socket as sockets
        if not hasattr(sockets, "AF_UNIX"):
            raise CommandError("校验服务需要本机 Unix 套接字")
        if settings.DJANGO_PROCESS_ROLE not in {"development", "ai_writer"}:
            raise CommandError("仅 AI writer 可领取校验任务")
        with tempfile.TemporaryDirectory() as state, open(Path.home() / ".codex-preview.lock", "ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            converter = Converter(options["docker"], options["socket"], options["image"], state)
            while True:
                close_old_connections()
                claimed = codex_artifacts.claim_validation()
                if claimed:
                    file_id, token, name, raw = claimed
                    started = time.monotonic()
                    try:
                        result = converter.run(name, raw)
                        reason = result[2] if result else "格式、内容或资源限制校验未通过"
                    except (OSError, ValueError, KeyError):
                        result, reason = None, "转换超时或运行失败"
                    mime, preview = result[:2] if result else ("", None)
                    saved = codex_artifacts.finish_validation(file_id, token, valid=result is not None,
                        preview=preview, mime=mime, reason=reason)
                    self.stdout.write(json.dumps({"saved": saved, "validated": result is not None,
                                                 "durationMs": round((time.monotonic() - started) * 1000)}))
                    del raw, preview, result
                if options["once"]:
                    return
                if not claimed:
                    time.sleep(1)
                del claimed
