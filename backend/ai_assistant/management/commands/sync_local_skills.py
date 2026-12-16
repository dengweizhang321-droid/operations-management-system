"""Single-source sync of repository .agents/skills/* into AiSkillPackage."""
from __future__ import annotations

import json
from django.core.management.base import BaseCommand

from ai_assistant.skill_packages import sync_local_skills


class Command(BaseCommand):
    help = "将仓库 .agents/skills/ 下的业务技能单源同步到网页端 AiSkillPackage 表。"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="仅预览变更，不写入数据库。")
        parser.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 输出结果。")

    def handle(self, *args, **options):
        report = sync_local_skills(dry_run=bool(options["dry_run"]))
        if options["as_json"]:
            self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))
            return
        mode = "DRY-RUN" if report["dryRun"] else "SYNCED"
        self.stdout.write(
            f"[{mode}] 扫描 {report['root']}：共发现 {report['found']} 项技能，"
            f"新增 {report['created']}，更新 {report['updated']}，无变化 {report['unchanged']}。"
        )
        for item in report["items"]:
            self.stdout.write(f"  - {item['slug']} ({item['files']} files): {item['outcome']}")
