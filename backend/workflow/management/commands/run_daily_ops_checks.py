"""Run scheduled daily operations checks (12:30 gap reconcile & 00:10 Jackyun link check)."""

from __future__ import annotations

from datetime import date
import json

from django.core.management.base import BaseCommand, CommandError

from workflow import autoimport_daily_gap as gap_checks


class Command(BaseCommand):
    help = "运行日常运营自动化巡检（12:30 自动导入日对账 gap 与 00:10 吉客云跨表断链核查 jackyun-links）。"

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--check",
            choices=("gap", "jackyun-links", "all"),
            default="all",
            help="要运行的核查项：gap（12:30 日对账）、jackyun-links（00:10 跨表断链）或 all（全部）",
        )
        parser.add_argument(
            "--date",
            dest="day",
            default="",
            help="检查日期 YYYY-MM-DD（默认北京时间今天）",
        )
        parser.add_argument(
            "--lookback-days",
            type=int,
            default=7,
            help="jackyun-links 扫描销售与网店明细的回看天数（默认 7，最大 90）",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="只计算并输出摘要，不更新指纹去重状态（CLI 默认安全不消费通知指纹）",
        )
        parser.add_argument(
            "--commit-digest",
            action="store_true",
            help="显式将本次核查指纹写入状态文件（默认不写入，防止手工排查吞掉正式告警）",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="忽略同内容指纹去重，强制标记为需通知",
        )

    def handle(self, *args, **options) -> None:
        day: date | None = None
        if options["day"]:
            try:
                day = date.fromisoformat(str(options["day"]).strip())
            except ValueError as error:
                raise CommandError(f"--date 必须为 YYYY-MM-DD，收到 {options['day']!r}") from error

        check_mode = str(options["check"])
        dry_run = bool(options["dry_run"])
        commit_digest = bool(options["commit_digest"]) and not dry_run
        force = bool(options["force"])
        lookback_days = int(options["lookback_days"])

        output: dict[str, object] = {"check": check_mode}
        if check_mode in ("gap", "all"):
            gap_res = gap_checks.run_daily_gap_reconcile(
                day,
                dry_run=dry_run,
                force=force,
                commit_digest=commit_digest,
            )
            output["gap"] = {
                "date": gap_res["date"],
                "dataDate": gap_res["dataDate"],
                "status": gap_res["status"],
                "shouldNotify": gap_res["shouldNotify"],
                "deduplicated": gap_res["deduplicated"],
                "digestCommitted": gap_res.get("digestCommitted", False),
                "gapDigest": gap_res["gapDigest"],
                "counts": gap_res["counts"],
                "digestText": gap_res["digestText"],
            }
        if check_mode in ("jackyun-links", "all"):
            link_res = gap_checks.run_jackyun_post_import_link_check(
                day,
                lookback_days=lookback_days,
                dry_run=dry_run,
                force=force,
                commit_digest=commit_digest,
            )
            output["jackyunLinks"] = {
                "date": link_res["date"],
                "windowStart": link_res["windowStart"],
                "status": link_res["status"],
                "shouldNotify": link_res["shouldNotify"],
                "deduplicated": link_res["deduplicated"],
                "digestCommitted": link_res.get("digestCommitted", False),
                "issueCount": link_res["issueCount"],
                "digestHash": link_res["digestHash"],
                "counts": link_res["counts"],
                "digestText": link_res["digestText"],
            }

        self.stdout.write(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
