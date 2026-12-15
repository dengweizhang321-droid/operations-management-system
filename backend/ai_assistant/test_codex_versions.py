"""File versions compare validated, bounded derived data. No database or Office parser."""
from copy import deepcopy
from django.test import SimpleTestCase

from .codex_versions import _compare_sheets, _PACKAGE


def sheet():
    return {"明细": {"rows": [[0, 2]], "formulas": {"B1": "=A1+2"}, "truncated": False,
                     "packageV1": {k: [1, "a" * 64] for k in _PACKAGE}}}


def compare(previous, current):
    result = {"cells": [], "limitations": [], "truncated": False}
    _compare_sheets(result, previous, current)
    return result


class VersionSummaryTests(SimpleTestCase):
    def test_group_changes_do_not_depend_on_cell_values(self):
        before = sheet()
        after = deepcopy(before)
        after["明细"]["packageV1"].update(charts=[1, "b" * 64], media=[0, "c" * 64])
        result = compare(before, after)
        self.assertEqual(result["changedCells"], 0)
        self.assertEqual(result["packageChanges"], [
            {"label": "图表", "before": 1, "after": 1},
            {"label": "图片与媒体", "before": 1, "after": 0},
        ])
        self.assertEqual(compare(before, before)["packageChanges"], [])

    def test_legacy_or_malformed_metadata_never_implies_an_unchanged_layout(self):
        for value in [None, {}, {"styles": ["test"]}, {**sheet()["明细"]["packageV1"], "charts": [1, "?"]}]:
            before = sheet()
            before["明细"]["packageV1"] = value
            before["明细"]["formulas"]["B1"] = "=2"
            result = compare(before, sheet())
            self.assertNotIn("packageChanges", result)
            self.assertEqual(result["cells"][0]["beforeFormula"], "=2")
            self.assertEqual(result["cells"][0]["afterFormula"], "=A1+2")
