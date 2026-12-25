"""到货核销首次计算（也可随时重跑）。按货品分批提交，中断后用 --after 续跑。"""
from __future__ import annotations

from django.core.management.base import BaseCommand

from inventory import arrivals


class Command(BaseCommand):
    help = "按库存快照和广东仓发货量重算备货计划的到货"

    def add_arguments(self, parser):
        parser.add_argument("--after", default="", help="从这个货品编码之后继续")
        parser.add_argument("--limit", type=int, default=arrivals.RECALCULATE_CHUNK, help="每批货品数")

    def handle(self, *args, **options):
        cursor = options["after"]
        while True:
            page = arrivals.recalculate_page(cursor, options["limit"])
            self.stdout.write(
                f"已处理 {page['processedProducts']}/{page['totalProducts']} 个货品，本批 {page['segments']} 段"
                + ("" if page["done"] else f"；续跑参数 --after {page['nextCursor']}")
            )
            if page["done"]:
                return
            cursor = page["nextCursor"]
