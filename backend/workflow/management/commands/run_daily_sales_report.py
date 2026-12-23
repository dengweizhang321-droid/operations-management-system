from __future__ import annotations

from datetime import date
import json

from django.core.management.base import BaseCommand, CommandError

from workflow import daily_sales_report as dsr


class Command(BaseCommand):
    help = "生成自品牌销售额日报（18列 2x DPI PNG），带数据齐备等待窗与缺失模块标注。"

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--date",
            dest="day",
            default="",
            help="报表日 YYYY-MM-DD（默认北京时间 T-1）",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="只计算和生成图片，不执行投递",
        )
        parser.add_argument(
            "--output",
            "--out",
            dest="output",
            default="",
            help="将生成的 2x DPI PNG 写入该路径",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="跳过数据齐备等待窗，强制按当前数据生成",
        )

    def handle(self, *args, **options) -> None:
        day: date | None = None
        if options["day"]:
            try:
                day = date.fromisoformat(str(options["day"]).strip())
            except ValueError as error:
                raise CommandError(f"--date 必须为 YYYY-MM-DD，收到 {options['day']!r}") from error

        result = dsr.run_daily_sales_report(
            day,
            dry_run=bool(options["dry_run"]),
            force=bool(options["force"]),
            output_path=str(options["output"]).strip() or None,
        )
        summary = {
            "status": result["status"],
            "date": result["date"],
            "completeness": result["completeness"],
            "missingSources": result["missingSources"],
            "bytes": result.get("bytes"),
            "pixelWidth": result.get("pixelWidth"),
            "pixelHeight": result.get("pixelHeight"),
            "outputPath": result.get("outputPath"),
            "reason": result.get("reason") or result.get("readiness", {}).get("reason"),
        }
        self.stdout.write(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
