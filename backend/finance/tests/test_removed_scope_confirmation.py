"""A monthly workbook with fewer accounting scopes than the system holds is held back."""

from __future__ import annotations

import copy

from django.test import TestCase

from finance.errors import FinanceApiError
from finance.import_service import import_finance_payload
from finance.models import FinanceImportBatch, FinanceLine, FinanceWriteAuthority
from finance.tests.factories import prepared_payload

ACTOR = "a@example.test"


def _without_one_shop(payload: dict, file_hash: str) -> dict:
    result = copy.deepcopy(payload)
    result["rawFileHash"] = file_hash * 64
    for month in result["months"]:
        month["lines"] = [line for line in month["lines"] if line["scopeKey"] != "shop:天猫:同名店"]
        month["shopCount"] = 1
    return result


class RemovedScopeConfirmationTests(TestCase):
    def setUp(self):
        FinanceWriteAuthority.objects.filter(id=1).update(status="postgres")
        self.full = prepared_payload("2026-08")
        import_finance_payload(self.full, ACTOR)

    def _refused(self, payload: dict) -> str:
        before = (FinanceLine.objects.count(), FinanceImportBatch.objects.count())
        with self.assertRaises(FinanceApiError) as caught:
            import_finance_payload(payload, ACTOR)
        self.assertEqual(caught.exception.code, "finance_scope_removal_unconfirmed")
        self.assertEqual((FinanceLine.objects.count(), FinanceImportBatch.objects.count()), before)
        return caught.exception.payload["confirmRemovalToken"]

    def test_refused_without_token_and_written_with_it(self):
        smaller = _without_one_shop(self.full, "1")
        token = self._refused(smaller)
        self.assertTrue(import_finance_payload({**smaller, "confirmRemovalToken": token}, ACTOR)["ok"])
        self.assertFalse(FinanceLine.objects.filter(scope_key="shop:天猫:同名店").exists())

    def test_token_does_not_confirm_a_file_with_other_content(self):
        token = self._refused(_without_one_shop(self.full, "1"))
        changed = _without_one_shop(self.full, "2")
        line = next(line for line in changed["months"][0]["lines"] if line["amountCents"])
        line["amountCents"] += 100
        self._refused({**changed, "confirmRemovalToken": token})
