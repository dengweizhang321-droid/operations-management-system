from __future__ import annotations

import uuid

from django.test import TestCase
from django.utils import timezone

from inventory.errors import InventoryApiError
from inventory.models import InventoryOperatingSettings, InventoryWriteAuthority
from inventory.query import _quality
from inventory.settings_service import read_settings, update_settings


# 与 app/settings-view.tsx 的 operatingSettingsPayload 相同的 7 个字段。
PAGE_PAYLOAD = {
    "targetDays": 30,
    "criticalDays": 7,
    "slowDays": 45,
    "stagnantDays": 90,
    "autoReplenishment": True,
    "inventoryAlert": True,
    "allowNegativeInventory": False,
}


class OperatingSettingsTests(TestCase):
    def setUp(self):
        InventoryWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid.uuid4(),
            cutover_id="operating-settings",
            migration_verify_run_id="inventory-apply-" + "1" * 32,
            activated_at=timezone.now(),
        )

    def test_page_payload_turns_on_replenishment_and_lifts_the_switch_block(self):
        self.assertFalse(read_settings()["autoReplenishment"])
        saved = update_settings(PAGE_PAYLOAD, "admin@example.test")
        self.assertTrue(saved["autoReplenishment"])
        self.assertEqual(saved["updatedBy"], "admin@example.test")
        self.assertEqual(read_settings(), saved)
        self.assertTrue(InventoryOperatingSettings.objects.get(id=1).auto_replenishment)
        rows = [{
            "key": "k", "warehouse": "w", "productCode": "p", "availableQuantity": 1, "sales30d": 1,
            "knownStockValueCents": 100, "missingCostUnits": 0,
        }]
        codes = lambda enabled: {issue["code"] for issue in _quality(rows, False, enabled)["issues"]}
        self.assertIn("AUTO_REPLENISHMENT_DISABLED", codes(False))
        self.assertNotIn("AUTO_REPLENISHMENT_DISABLED", codes(bool(saved["autoReplenishment"])))

    def test_display_only_fields_are_still_rejected(self):
        with self.assertRaisesMessage(InventoryApiError, "设置包含未知字段"):
            update_settings({**PAGE_PAYLOAD, "updatedAt": None}, "admin@example.test")
