"""One-way merge of legacy ``finance_erp_targets`` rows into the master target table.

Read-only unless ``--apply`` is given.  The legacy table is never modified.

Run once right after the release that switches consumers to the master table: a
later run would refill a master sales target that someone has since cleared or
deleted, because the legacy rows are kept.
"""
from __future__ import annotations

import hashlib
import json
import uuid

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from finance.import_service import assert_active_authority
from finance.models import FinanceErpTarget, FinanceTarget
from finance.target_service import _bump_revision


def merge_erp_targets(*, apply: bool) -> dict[str, object]:
    if not apply:
        return _merge(apply=False)
    with transaction.atomic():
        assert_active_authority()
        return _merge(apply=True)


def _merge(*, apply: bool) -> dict[str, object]:
    now_text = timezone.now().isoformat()
    created, filled, unchanged, conflicts, skipped, id_mappings = [], [], [], [], [], []
    rows = list(FinanceErpTarget.objects.order_by("period_type", "period_key", "platform", "shop_name", "id"))
    for row in rows:
        entry = {
            "legacyId": row.id, "periodType": row.period_type, "periodKey": row.period_key,
            "platform": row.platform, "shopName": row.shop_name,
            "legacySalesTargetCents": row.sales_target_cents,
        }
        if bool(row.platform) != bool(row.shop_name):
            skipped.append({**entry, "reason": "platform_shop_mismatch"})
            continue
        queryset = FinanceTarget.objects.filter(
            period_type=row.period_type, period_key=row.period_key,
            platform=row.platform, shop_name=row.shop_name, category="",
        )
        master = (queryset.select_for_update() if apply else queryset).first()
        if master is None:
            identifier = row.id
            if FinanceTarget.objects.filter(id=identifier).exists():
                identifier = str(uuid.uuid4())
                id_mappings.append({"legacyId": row.id, "masterId": identifier})
            if apply:
                FinanceTarget.objects.create(
                    id=identifier, period_type=row.period_type, period_key=row.period_key,
                    platform=row.platform, shop_name=row.shop_name, category="",
                    sales_target_cents=row.sales_target_cents, version=row.version,
                    created_at=row.created_at.isoformat(), updated_at=row.updated_at.isoformat(),
                )
            created.append({**entry, "masterId": identifier})
            continue
        entry = {**entry, "masterId": master.id, "masterSalesTargetCents": master.sales_target_cents}
        if master.sales_target_cents == row.sales_target_cents:
            unchanged.append(entry)
        elif master.sales_target_cents == 0 and row.sales_target_cents > 0:
            if apply:
                master.sales_target_cents = row.sales_target_cents
                master.version += 1
                master.updated_at = now_text
                master.save(update_fields=["sales_target_cents", "version", "updated_at"])
            filled.append(entry)
        else:
            conflicts.append({**entry, "resolution": "master_kept"})
    if apply and (created or filled):
        digest = hashlib.sha256(json.dumps([created, filled], sort_keys=True).encode()).hexdigest()
        _bump_revision(f"erp-target-merge:{digest}")
    return {
        "mode": "apply" if apply else "dry-run",
        "legacyCount": len(rows),
        "counts": {
            "created": len(created), "filled": len(filled), "unchanged": len(unchanged),
            "conflicts": len(conflicts), "skipped": len(skipped),
        },
        "created": created, "filled": filled, "unchanged": unchanged,
        "conflicts": conflicts, "skipped": skipped, "idMappings": id_mappings,
    }


class Command(BaseCommand):
    help = "把存量 ERP 目标归并到主目标表；默认只读试算，--apply 才写入。"

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--dry-run", action="store_true", help="只读输出核对回执（默认）")
        mode.add_argument("--apply", action="store_true", help="在单一事务中写入")

    def handle(self, *args, **options):
        report = merge_erp_targets(apply=options["apply"])
        self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))
