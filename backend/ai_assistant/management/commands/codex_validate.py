"""Consume sealed Codex objects on a dedicated ai_writer, never a web thread."""
import io
import json
import os
import re
import sys
import signal
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from pandas_runner.server import Broker
from ai_assistant import codex_artifacts


def probe_document():
    """A self-contained, synthetic DOCX exercises both OOXML parsing and LibreOffice."""
    package = "http://schemas.openxmlformats.org/package/2006/"
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    word = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as doc:
        doc.writestr("[Content_Types].xml",
            f'<Types xmlns="{package}content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.'
            'wordprocessingml.document.main+xml"/></Types>')
        doc.writestr("_rels/.rels",
            f'<Relationships xmlns="{package}relationships"><Relationship Id="rId1" '
            f'Type="{office}/officeDocument" Target="word/document.xml"/></Relationships>')
        doc.writestr("word/document.xml",
            f'<w:document xmlns:w="{word}"><w:body><w:p><w:r><w:t>中文预览 123</w:t></w:r></w:p></w:body></w:document>')
    return result.getvalue()


class Converter:
    # The existing rootless broker's bounded, two-pipe CLI transport. No pandas
    # protocol, job code, database credentials, home directory or network access.
    label = "teruisi.codex-preview=v1"

    def command(self, args, **limits):
        if self.lima:
            args = self.lima.user_argv(["/usr/bin/docker", *args], docker=True)[1:]
            limits.setdefault("timeout", 10)
        return Broker.command(self, args, **limits)

    def __init__(self, docker, socket, image, state, *, lima=None):
        self.image = image
        self.lima = lima
        if not re.fullmatch("sha256:[0-9a-f]{64}", image):
            raise CommandError("请提供固定镜像 ID")
        if lima:
            # Fixed argv from Lima.user_argv. Never forward Django secrets,
            # original filenames, host directories, or a Docker socket.
            self.docker = lima.limactl
            self.env = lima.host_env()
        else:
            if not (docker and socket and docker.is_absolute() and docker.is_file() and socket.is_absolute()
                    and socket.is_socket() and socket.stat().st_uid == os.getuid()):
                raise CommandError("请提供受控 Docker 路径和本用户的 rootless 套接字")
            self.docker = str(docker)
            self.env = {"DOCKER_HOST": "unix://" + str(socket), "DOCKER_CONFIG": state, "PATH": "/usr/bin:/bin"}
        info = json.loads(self.command(["info", "--format", "{{json .}}"], maximum=128000))
        security = " ".join(info.get("SecurityOptions", []))
        if (info.get("OSType") != "linux" or "rootless" not in security or "seccomp" not in security
                or info.get("CgroupVersion") != "2" or info.get("CgroupDriver") != "systemd"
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
                          "--env=CODEX_PREVIEW_COUNTS=1", "--network=none", "--read-only", "--user=65532:65532", "--cap-drop=ALL",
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
            # Only the image can attest a completed package check. An
            # interrupted process or malformed reply must never grant access.
            if out == b"PREVIEW_FAILED\n" and ext in {"docx", "pptx", "xlsx"}:
                return "", None, "原件已通过格式检查，预览生成失败，可下载原件"
            if out == b"PREVIEW_LIMIT\n" and ext in {"docx", "pptx", "xlsx", "zip"}:
                return "", None, "预览超过 10 MiB，原件已通过格式检查"
            if head == b"REJECT":
                return None
            expected = {"docx": b"application/pdf", "pptx": b"application/pdf", "xlsx": b"application/json",
                        "zip": b"application/json"}.get(ext, b"")
            count = None
            # Old images return only the MIME. Reject any unknown suffix.
            if ext in {"html", "htm"} and head == b"OK  report=1":
                count = "report"
                head = b"OK "
            elif ext in {"docx", "pptx", "pdf", "xlsx"}:
                unit = b"sheets" if ext == "xlsx" else b"pages"
                prefix = b"OK " + expected + b" " + unit + b"="
                if head.startswith(prefix):
                    digits = head[len(prefix):]
                    if not re.fullmatch(rb"[1-9][0-9]{0,3}", digits) or int(digits) > (128 if ext == "xlsx" else 1000):
                        raise ValueError("invalid_preview_count")
                    count = int(digits)
                    head = b"OK " + expected
            if not sep or head != b"OK " + expected or bool(body) != bool(expected):
                raise ValueError("invalid_preview_response")
            result = (expected.decode(), body or None, "")
            return (*result, count) if count else result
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
        parser.add_argument("--docker", type=Path)
        parser.add_argument("--socket", type=Path)
        parser.add_argument("--lima", action="store_true")
        parser.add_argument("--probe", action="store_true")
        parser.add_argument("--image", required=True)
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        import fcntl
        import socket as sockets
        if not hasattr(sockets, "AF_UNIX"):
            raise CommandError("校验服务需要本机 Unix 套接字")
        if settings.DJANGO_PROCESS_ROLE not in {"development", "ai_writer"}:
            raise CommandError("仅 AI writer 可领取校验任务")
        lima = None
        if options["lima"]:
            if options["docker"] or options["socket"]:
                raise CommandError("Lima 使用虚拟机内固定的 Docker 入口")
            sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "tools" / "mac"))
            from lima_control import Lima
            lima = Lima()

        if options["probe"]:
            with tempfile.TemporaryDirectory() as state:
                converter = Converter(options["docker"], options["socket"], options["image"], state, lima=lima)
                result = converter.run("probe.docx", probe_document())
                if not result or result[0] != "application/pdf" or not (result[1] or b"").startswith(b"%PDF-"):
                    raise CommandError("预览转换通道自检失败")
            self.stdout.write("preview_ready")
            return
        stopping = False

        def drain(*_args):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGTERM, drain)
        with tempfile.TemporaryDirectory() as state, open(Path.home() / ".codex-preview.lock", "ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            converter = Converter(options["docker"], options["socket"], options["image"], state, lima=lima)
            marker = os.getenv("TERUISI_CODEX_PREVIEW_HEARTBEAT")
            if marker and os.getenv("TERUISI_CODEX_PREVIEW_IMAGE") != options["image"]:
                raise CommandError("转换镜像与运行配置不一致")
            renew = 0
            while not stopping:
                if marker and time.monotonic() >= renew:
                    codex_artifacts.mark_ready(Path(marker), options["image"])
                    renew = time.monotonic() + 10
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
                        preview=preview, mime=mime, reason=reason,
                        count=result[3] if result and len(result) == 4 else None)
                    self.stdout.write(json.dumps({"saved": saved, "validated": result is not None,
                                                 "durationMs": round((time.monotonic() - started) * 1000)}))
                    del raw, preview, result
                if options["once"]:
                    break
                if not claimed:
                    time.sleep(1)
                del claimed
            if marker:
                Path(marker).unlink(missing_ok=True)
