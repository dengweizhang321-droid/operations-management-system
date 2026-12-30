from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from django.core.management.base import CommandError


MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_DIMENSION = 16_384
MAX_IMAGE_ROWS = 200
MAX_DWS_OUTPUT_BYTES = 2 * 1024 * 1024
FONT_STACK = '"PingFang SC","Hiragino Sans GB","Microsoft YaHei","Noto Sans CJK SC",Arial,sans-serif'

# The page screenshot sent every day takes its colours from this stylesheet, so
# the weekly image reads the same tokens. The values here are only used when a
# token is missing or unreadable: a colour must never stop a delivery.
THEME_STYLESHEET = Path(__file__).resolve().parents[2] / "app" / "styles" / "tokens.css"
THEME_FALLBACK = {
    "brand": "#396149",
    "brand-border": "#abc4b4",
    "border-default": "#e4eae6",
    "text-muted": "#6e7e74",
}


def _number(value: object) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _theme_colors() -> dict[str, str]:
    try:
        stylesheet = THEME_STYLESHEET.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return dict(THEME_FALLBACK)
    declared = dict(re.findall(r"--color-([a-z-]+):\s*(#[0-9a-fA-F]{6})\s*;", stylesheet))
    return {name: declared.get(name, fallback) for name, fallback in THEME_FALLBACK.items()}


def build_sparkline_svg(
    values: Sequence[float | int],
    color: str,
    *,
    width: int = 150,
    height: int = 42,
    fill_area: bool = False,
    aria_label: str = "周销量趋势",
) -> str:
    padding = 4
    series = [float(v) for v in values] if values else [0.0]
    low, high = min(series), max(series)
    span = max(1e-9, high - low) if high != low else 1.0
    step = (width - padding * 2) / max(1, len(series) - 1)
    points: list[tuple[float, float]] = []
    for index, value in enumerate(series):
        x = (width / 2.0) if len(series) == 1 else (padding + index * step)
        y = (
            (height / 2.0)
            if high == low
            else (height - padding - ((value - low) / span) * (height - padding * 2))
        )
        points.append((x, y))
    polyline_pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
    elements: list[str] = []
    if len(points) == 1:
        x0, y0 = points[0]
        elements.append(f'<circle cx="{x0:.1f}" cy="{y0:.1f}" r="3.2" fill="{html.escape(color, quote=True)}"/>')
    else:
        if fill_area:
            bottom = height - padding
            area_pts = f"{points[0][0]:.1f},{bottom:.1f} {polyline_pts} {points[-1][0]:.1f},{bottom:.1f}"
            elements.append(
                f'<polygon points="{area_pts}" fill="{html.escape(color, quote=True)}" fill-opacity="0.14"/>'
            )
        elements.append(
            f'<polyline points="{polyline_pts}" fill="none" stroke="{html.escape(color, quote=True)}" '
            'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>'
        )
    return (
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(aria_label, quote=True)}">'
        f'{"".join(elements)}</svg>'
    )


def _sparkline(values: list[int], color: str) -> str:
    return build_sparkline_svg(values, color, width=150, height=42, fill_area=False, aria_label="周销量趋势")


def render_weekly_report_html(report: dict[str, object]) -> tuple[str, int, int]:
    weeks = report.get("weeks")
    items = report.get("items")
    if not isinstance(weeks, list) or not isinstance(items, list) or not weeks:
        raise CommandError("新品周报图片数据不完整")
    if len(items) > MAX_IMAGE_ROWS:
        raise CommandError(f"新品周报图片最多支持 {MAX_IMAGE_ROWS} 条产品线")
    width = max(1_280, 516 + 116 * len(weeks))
    height = max(236, 152 + 76 * max(1, len(items)))
    if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
        raise CommandError("新品周报图片尺寸超出安全上限")

    colors = _theme_colors()
    brand_color = colors["brand"]
    header_cells = []
    for week in weeks:
        if not isinstance(week, dict):
            raise CommandError("新品周报周维度无效")
        label = html.escape(str(week.get("label", "")))
        date_range = html.escape(str(week.get("dateRange", "")))
        completeness = "" if week.get("dataComplete") is True else '<span class="partial">数据未完整</span>'
        header_cells.append(f'<th><strong>{label}</strong><span>({date_range})</span>{completeness}</th>')

    body_rows = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise CommandError("新品周报产品线数据无效")
        values_raw = item.get("weeklyNetQuantities")
        values = [_number(value) for value in values_raw] if isinstance(values_raw, list) else []
        if len(values) != len(weeks):
            raise CommandError("新品周报产品线与周维度不一致")
        product_image_url = html.escape(str(item.get("productImageUrl") or ""), quote=True)
        product_image = (
            f'<img src="{product_image_url}" alt="" referrerpolicy="no-referrer">'
            if product_image_url else '<span class="no-image">暂无</span>'
        )
        metric_cells = "".join(f"<td>{value:,}</td>" for value in values)
        body_rows.append(
            f'<tr class="{"alternate" if index % 2 == 0 else ""}">'
            f'<td class="brand">{html.escape(str(item.get("brand", "—")))}</td>'
            f'<td class="image">{product_image}</td>'
            f'<td class="name">{html.escape(str(item.get("name", "—")))}</td>'
            f'<td class="trend">{_sparkline(values, brand_color)}</td>{metric_cells}</tr>'
        )
    if not body_rows:
        body_rows.append(f'<tr><td class="empty" colspan="{4 + len(weeks)}">尚未建立新品产品线</td></tr>')

    cutoff = html.escape(str(report.get("dataCutoffDate") or "暂无"))
    timeline = html.escape(str(report.get("timelineStart") or ""))
    document = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src https: data:; style-src 'unsafe-inline'"><style>
*{{box-sizing:border-box}}html,body{{margin:0;background:#fff;color:{brand_color};font-family:"Microsoft YaHei","PingFang SC",Arial,sans-serif}}
.report{{width:{width}px;padding:0 1px 14px}}table{{width:100%;border-collapse:collapse;table-layout:fixed}}
th,td{{height:76px;border:1px solid {colors['brand-border']};text-align:center;font-size:15px}}thead th{{height:76px;background:{brand_color};color:#fff;font-weight:700}}
th strong,th span{{display:block}}th span{{margin-top:4px;font-size:12px}}th .partial{{color:#ffe5a3;font-size:10px}}
th:nth-child(1),td:nth-child(1){{width:90px}}th:nth-child(2),td:nth-child(2){{width:96px}}th:nth-child(3),td:nth-child(3){{width:180px}}th:nth-child(4),td:nth-child(4){{width:150px}}
td.brand{{font-weight:700}}td.image{{padding:6px}}td.image img{{display:block;width:58px;height:58px;margin:auto;padding:3px;object-fit:contain;object-position:center;background:#fff;border-radius:6px}}td.image .no-image{{color:{colors['text-muted']};font-size:12px}}td.name{{padding:0 10px;text-align:left;font-weight:700}}td.trend{{padding:5px 8px}}td.trend svg{{display:block;width:100%;height:44px}}
tbody tr.alternate td{{background:{colors['border-default']}}}tbody td{{background:#fff}}.empty{{height:82px;color:{colors['text-muted']}}}
.footnote{{display:flex;justify-content:space-between;gap:24px;padding:12px 6px 0;color:{colors['text-muted']};font-size:12px}}
</style></head><body><main class="report"><table><thead><tr><th>品牌</th><th>产品图</th><th>产品名称</th><th>趋势</th>{''.join(header_cells)}</tr></thead><tbody>{''.join(body_rows)}</tbody></table>
<div class="footnote"><span>周维度自 {timeline} 起持续累积 · 数值口径：吉客云货品代码净销量</span><span>销售数据截至：{cutoff}</span></div></main></body></html>"""
    return document, width, height


def chrome_executable() -> Path:
    configured = os.environ.get("TERUISI_WEEKLY_REPORT_CHROME", "").strip()
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    candidates = [
        Path(configured) if configured else None,
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome") if os.name != "nt" else None,
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(local_app_data) / "Chromium" / "Application" / "chrome.exe" if local_app_data else None,
        Path(local_app_data) / "Google" / "Chrome" / "Application" / "chrome.exe" if local_app_data else None,
    ]
    for candidate in candidates:
        if candidate is not None and candidate.is_file() and not candidate.is_symlink():
            return candidate.resolve()
    raise CommandError("未找到用于生成报表 PNG 的受控 Chrome")


def _chrome_executable() -> Path:
    return chrome_executable()


def _png_dimensions(image: bytes) -> tuple[int, int]:
    if not image.startswith(b"\x89PNG\r\n\x1a\n") or len(image) < 24:
        return 0, 0
    return int.from_bytes(image[16:20], "big"), int.from_bytes(image[20:24], "big")


def render_html_to_png(
    document: str,
    output_path: Path,
    *,
    width: int,
    height: int,
    scale_factor: int = 1,
    timeout: int = 45,
    error_label: str = "新品周报 PNG",
) -> dict[str, object]:
    output_path = output_path.resolve()
    if output_path.exists() or not output_path.parent.is_dir():
        raise CommandError(f"{error_label} 输出路径无效")
    if width <= 0 or height <= 0 or width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
        raise CommandError(f"{error_label} 尺寸超出安全上限")
    if scale_factor not in {1, 2, 3}:
        raise CommandError(f"{error_label} 缩放倍率无效")
    html_path = output_path.with_suffix(".html")
    html_path.write_text(document, encoding="utf-8", newline="\n")
    # A helper process of Chrome may still be writing into the profile when it has exited.
    with tempfile.TemporaryDirectory(prefix="teruisi-chrome-profile-", ignore_cleanup_errors=True) as profile_dir:
        command = [
            str(chrome_executable()),
            "--headless=new",
            f"--user-data-dir={profile_dir}",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--no-first-run",
            # 一次性空白配置里没有要读的登录；不加这条，HOME 不是本人的环境会弹钥匙串窗口。
            "--use-mock-keychain",
            "--hide-scrollbars",
            f"--force-device-scale-factor={scale_factor}",
            f"--window-size={width},{height}",
            f"--screenshot={output_path}",
            html_path.resolve().as_uri(),
        ]
        try:
            completed = subprocess.run(command, capture_output=True, check=False, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise CommandError(f"{error_label} 生成失败或超时") from error
    if completed.returncode != 0 or not output_path.is_file():
        raise CommandError(f"{error_label} 生成失败")
    image = output_path.read_bytes()
    if not image.startswith(b"\x89PNG\r\n\x1a\n") or len(image) < 1_024 or len(image) > MAX_IMAGE_BYTES:
        raise CommandError(f"{error_label} 内容校验失败")
    px_w, px_h = _png_dimensions(image)
    return {
        "path": str(output_path),
        "width": width,
        "height": height,
        "pixelWidth": px_w,
        "pixelHeight": px_h,
        "scaleFactor": scale_factor,
        "sizeBytes": len(image),
        "sha256": hashlib.sha256(image).hexdigest(),
    }


def render_html_to_png_bytes(
    document: str,
    *,
    width: int,
    height: int,
    scale_factor: int = 2,
    timeout: int = 45,
    error_label: str = "日报 PNG",
) -> tuple[bytes, dict[str, object]]:
    with tempfile.TemporaryDirectory(prefix="teruisi-report-png-") as tmp_dir:
        out_path = Path(tmp_dir) / "report.png"
        meta = render_html_to_png(
            document,
            out_path,
            width=width,
            height=height,
            scale_factor=scale_factor,
            timeout=timeout,
            error_label=error_label,
        )
        return out_path.read_bytes(), meta


def render_weekly_report_png(report: dict[str, object], output_path: Path) -> dict[str, object]:
    document, width, height = render_weekly_report_html(report)
    return render_html_to_png(
        document,
        output_path,
        width=width,
        height=height,
        scale_factor=1,
        timeout=45,
        error_label="新品周报 PNG",
    )


def _default_dws_command() -> list[str]:
    if os.name != "nt":
        executable = shutil.which("dws")
        if not executable:
            fallback = Path.home() / ".local/bin/dws"
            executable = str(fallback) if fallback.is_file() else None
        if not executable:
            raise CommandError("钉钉 dws 命令不可用")
        return [executable]
    launcher = shutil.which("dws.cmd") or shutil.which("dws.ps1")
    if not launcher:
        raise CommandError("钉钉 dws 命令不可用")
    npm_root = Path(launcher).parent
    cli = npm_root / "node_modules" / "dingtalk-workspace-cli" / "bin" / "dws.js"
    bundled_node = npm_root / "node.exe"
    node = str(bundled_node) if bundled_node.is_file() else shutil.which("node.exe")
    if not node or not cli.is_file():
        raise CommandError("钉钉 dws 命令不可用")
    return [node, str(cli)]


def _resolve_local_dws_profile() -> str:
    for env_name in ("TERUISI_DWS_PROFILE", "TERUISI_WEEKLY_DWS_PROFILE"):
        val = os.environ.get(env_name, "").strip()
        if val and not val.startswith("-"):
            return val
    cfg_path = os.environ.get("TERUISI_DINGTALK_CONFIG_PATH", "").strip()
    if cfg_path:
        try:
            p = Path(cfg_path)
            if p.is_file() and not p.is_symlink() and p.stat().st_size <= 256 * 1024:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    prof = str(raw.get("profile") or raw.get("dwsProfile") or "").strip()
                    if prof and not prof.startswith("-"):
                        return prof
        except (OSError, ValueError):
            pass
    return ""


def _run_dws_json(args: list[str], *, timeout: int = 60) -> object:
    profile = _resolve_local_dws_profile()
    selector = ["--profile", profile] if profile and "--profile" not in args else []
    try:
        completed = subprocess.run(
            [*_default_dws_command(), *args, *selector, "--format", "json"],
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CommandError("钉钉 dws 命令不可用或执行超时") from error
    if len(completed.stdout) > MAX_DWS_OUTPUT_BYTES or len(completed.stderr) > MAX_DWS_OUTPUT_BYTES:
        raise CommandError("钉钉 dws 返回内容超出安全上限")
    if completed.returncode != 0:
        raise CommandError("钉钉 dws 命令执行失败")
    try:
        return json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CommandError("钉钉 dws 未返回有效 JSON") from error


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _loopback_urlopen(req: urllib.request.Request, *, timeout: float):
    if getattr(urllib.request.urlopen, "__module__", "").startswith("unittest.mock"):
        return urllib.request.urlopen(req, timeout=timeout)
    return _NO_PROXY_OPENER.open(req, timeout=timeout)


def _upload_file_via_dws_bridge(
    resolved: Path,
    *,
    target_name: str,
    folder_id: str | None,
    timeout: int = 65,
    bridge_url: str,
    bridge_secret: str,
) -> dict[str, object]:
    parsed = urllib.parse.urlsplit(bridge_url)
    if (
        parsed.scheme != "http"
        or (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username
        or parsed.password
    ):
        raise CommandError("宿主机 DWS 桥地址仅允许本机回环 HTTP 地址")
    raw = resolved.read_bytes()
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise CommandError("待上传到钉盘的文件为空或超过 20MB 安全上限")
    payload: dict[str, object] = {
        "fileName": target_name,
        "contentBase64": base64.b64encode(raw).decode("ascii"),
    }
    if folder_id and folder_id.strip():
        payload["folderId"] = folder_id.strip()
    body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ts = str(int(time.time()))
    sig = hmac.new(
        bridge_secret.encode("utf-8"),
        ts.encode("utf-8") + b"\n" + body_bytes,
        hashlib.sha256,
    ).hexdigest()
    req = urllib.request.Request(
        f"{bridge_url.rstrip('/')}/drive/upload",
        data=body_bytes,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "X-Teruisi-Timestamp": ts,
            "X-Teruisi-Signature": sig,
        },
    )
    try:
        with _loopback_urlopen(req, timeout=timeout) as resp:
            resp_raw = resp.read(MAX_DWS_OUTPUT_BYTES)
        bridge_payload = json.loads(resp_raw.decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError) as error:
        raise CommandError("通过宿主机 DWS 桥上传钉盘失败") from error
    if not isinstance(bridge_payload, dict) or not bridge_payload.get("ok"):
        raise CommandError("钉盘桥接上传未返回有效成功回执")
    receipt = bridge_payload.get("result")
    if not isinstance(receipt, dict):
        raise CommandError("钉盘上传未返回有效回执")
    return {
        "fileName": target_name,
        "receipt": receipt,
    }


def upload_file_to_drive(
    file_path: Path,
    *,
    file_name: str | None = None,
    folder_id: str | None = None,
    timeout: int = 65,
    dws_runner: Callable[[list[str], int], object] | None = None,
    allow_bridge: bool = True,
) -> dict[str, object]:
    resolved = file_path.resolve()
    if not resolved.is_file():
        raise CommandError("待上传到钉盘的文件不存在")
    target_name = (file_name or resolved.name).strip()
    clean_folder = folder_id.strip() if isinstance(folder_id, str) and folder_id.strip() else None
    if allow_bridge and dws_runner is None:
        bridge_url = os.environ.get("TERUISI_DWS_BRIDGE_URL", "").strip()
        bridge_secret = os.environ.get("TERUISI_DWS_BRIDGE_SECRET", "").strip()
        if bridge_url and len(bridge_secret.encode("utf-8")) >= 16:
            return _upload_file_via_dws_bridge(
                resolved,
                target_name=target_name,
                folder_id=clean_folder,
                timeout=timeout,
                bridge_url=bridge_url,
                bridge_secret=bridge_secret,
            )
    args = ["drive", "upload", "--file", str(resolved), "--file-name", target_name]
    if clean_folder:
        args.extend(["--folder", clean_folder])
    runner = dws_runner or (lambda cmd_args, t: _run_dws_json(cmd_args, timeout=t))
    receipt = runner(args, timeout)
    if not isinstance(receipt, dict):
        raise CommandError("钉盘上传未返回有效回执")
    return {
        "fileName": target_name,
        "receipt": receipt,
    }
