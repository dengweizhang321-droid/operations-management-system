#!/usr/bin/env python3
"""Regression checks using supplied real JSON/CSV inputs as read-only baselines.

Run this script with python -I. All subprocesses also use -I. Mutations are
written only to temporary directories inside this skill package and removed.
No source input file is rewritten. The final stdout line is UTF-8 JSON.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import pandas as pd

PACKAGE = Path(__file__).resolve().parents[1]
VALIDATOR = PACKAGE / "scripts" / "validate_inputs.py"
OPTIONS = None


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _load_frame(path: Path) -> pd.DataFrame:
    if path.suffix.lower() == ".csv":
        return pd.read_csv(path, dtype={"sku": "object", "follow_sku_id": "object", "smart_sku_id": "object", "plan_id": "object"})
    if path.suffix.lower() == ".tsv":
        return pd.read_csv(path, sep="\t", dtype={"sku": "object", "follow_sku_id": "object", "smart_sku_id": "object", "plan_id": "object"})
    if path.suffix.lower() == ".jsonl":
        return pd.DataFrame([json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()])
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("rows"), list):
        raw = raw["rows"]
    return pd.DataFrame(raw)


def _dump_frame(df: pd.DataFrame, path: Path) -> None:
    def _clean(val):
        if isinstance(val, pd.Timestamp):
            return None if pd.isna(val) else val.isoformat()
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return "NaN" if math.isnan(val) else ("Infinity" if val > 0 else "-Infinity")
        try:
            if pd.isna(val):
                return None
        except (TypeError, ValueError):
            pass
        return val.item() if hasattr(val, "item") and not isinstance(val, (str, bytes, bool, int, float)) else val

    records = [{str(col): _clean(row[idx]) for idx, col in enumerate(df.columns)} for row in df.itertuples(index=False, name=None)]
    path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")


class ValidatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.npath = Path(OPTIONS.natural).resolve()
        cls.ppath = Path(OPTIONS.paid).resolve()
        cls.hashes = {str(path): digest(path) for path in (cls.npath, cls.ppath)}
        cls.natural = _load_frame(cls.npath)
        cls.paid = _load_frame(cls.ppath)
        cls.temp = tempfile.TemporaryDirectory(prefix=".validator-tests-", dir=PACKAGE)
        cls.addClassCleanup(cls.temp.cleanup)

    @classmethod
    def tearDownClass(cls):
        for path, before in cls.hashes.items():
            if digest(path) != before:
                raise AssertionError("只读输入被改变：" + path)

    def invoke(self, natural=None, paid=None, replace=None, omit=()):
        npath, ppath = self.npath, self.ppath
        folder = Path(self.temp.name) / self._testMethodName
        if natural is not None or paid is not None:
            folder.mkdir(exist_ok=True)
        if natural is not None:
            npath = folder / "natural.json"
            _dump_frame(natural, npath)
        if paid is not None:
            ppath = folder / "paid.json"
            _dump_frame(paid, ppath)
        flags = {"--natural": str(npath), "--paid": str(ppath), "--sku": OPTIONS.sku,
                 "--shop": OPTIONS.shop, "--date-from": OPTIONS.date_from, "--date-to": OPTIONS.date_to}
        flags.update(replace or {})
        command = [sys.executable, "-I", str(VALIDATOR)]
        for flag, value in flags.items():
            if flag not in omit:
                command.extend([flag, value])
        result = subprocess.run(command, capture_output=True, check=False, cwd=PACKAGE, timeout=60)
        payload = json.loads(result.stdout.decode("utf-8"))
        self.assertNotIn(b"NaN", result.stdout)
        self.assertNotIn(b"Infinity", result.stdout)
        return result.returncode, payload

    def accepted(self, **kwargs):
        code, payload = self.invoke(**kwargs)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        return payload

    def rejected(self, expected, **kwargs):
        code, payload = self.invoke(**kwargs)
        self.assertNotEqual(code, 0)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], expected, payload)
        return payload

    def test_01_real_complete_baseline(self):
        data = self.accepted()
        self.assertEqual(data["natural"]["coverage"]["rows"], len(self.natural))
        self.assertEqual(data["natural"]["dimensions"]["keyword_count"], self.natural.keyword.nunique())
        self.assertEqual(data["paid"]["coverage"]["rows"], len(self.paid))
        for metric in ("impressions", "clicks", "spend"):
            self.assertAlmostEqual(data["paid"]["safe_base_totals"][metric], math.fsum(self.paid[metric]), places=7)
        for group in data["paid"]["by_plan_mode"]:
            part = self.paid[self.paid.plan_id.astype(str).eq(group["plan_id"])]
            for metric, amount in group["base_totals"].items():
                self.assertAlmostEqual(amount, math.fsum(part[metric]), places=7)
            self.assertIsNone(group["recomputed"]["direct_roi"])
        self.assertNotIn("direct_amount", data["paid"]["safe_base_totals"])
        self.assertNotIn("orders", data["natural"]["safe_base_totals"])

    def test_02_empty_natural(self):
        self.rejected("empty_table", natural=self.natural.iloc[:0].copy())

    def test_03_empty_paid(self):
        self.rejected("empty_table", paid=self.paid.iloc[:0].copy())

    def test_04_required_natural(self):
        self.rejected("required_columns", natural=self.natural.drop(columns="rank_value"))

    def test_05_required_paid(self):
        self.rejected("required_columns", paid=self.paid.drop(columns="direct_amount"))

    def test_06_other_shop_natural(self):
        frame = self.natural.copy()
        frame.loc[frame.index[0], "shop"] = "越界测试店"
        self.rejected("shop_scope", natural=frame)

    def test_07_other_shop_paid(self):
        frame = self.paid.copy()
        frame.loc[frame.index[0], "shop"] = "越界测试店"
        self.rejected("shop_scope", paid=frame)

    def test_08_multiple_natural_skus(self):
        frame = self.natural.copy()
        frame.loc[frame.index[0], "sku"] = "999999999999"
        self.rejected("sku_scope", natural=frame)

    def test_09_multiple_follow_skus(self):
        frame = self.paid.copy()
        frame.loc[frame.index[0], "follow_sku_id"] = "999999999999"
        self.rejected("sku_scope", paid=frame)

    def test_10_multiple_smart_skus(self):
        frame = self.paid.copy()
        frame.loc[frame.index[0], "smart_sku_id"] = "999999999999"
        self.rejected("sku_scope", paid=frame)

    def test_11_natural_outside_window(self):
        frame = self.natural.copy()
        frame.loc[frame.index[0], "date"] = pd.Timestamp(OPTIONS.date_from) - pd.Timedelta(days=1)
        self.rejected("date_scope", natural=frame)

    def test_12_paid_outside_window(self):
        frame = self.paid.copy()
        frame.loc[frame.index[0], "date"] = pd.Timestamp(OPTIONS.date_to) + pd.Timedelta(days=1)
        self.rejected("date_scope", paid=frame)

    def test_13_missing_date(self):
        frame = self.natural.copy()
        frame.loc[frame.index[0], "date"] = pd.NaT
        self.rejected("invalid_row_date", natural=frame)

    def test_14_date_pair(self):
        self.rejected("date_pair", omit=("--date-to",))

    def test_15_bad_date(self):
        self.rejected("date_format", replace={"--date-from": "20261028"})

    def test_16_date_order(self):
        self.rejected("date_order", replace={"--date-from": OPTIONS.date_to, "--date-to": OPTIONS.date_from})

    def test_17_unknown_numeric_is_not_zero(self):
        frame = self.paid.copy()
        frame.loc[frame.index[0], "spend"] = float("nan")
        self.rejected("invalid_numeric", paid=frame)

    def test_18_infinite_numeric(self):
        frame = self.paid.copy()
        frame.loc[frame.index[0], "spend"] = float("inf")
        self.rejected("invalid_numeric", paid=frame)

    def test_19_negative_adjustments_are_retained(self):
        natural, paid = self.natural.copy(), self.paid.copy()
        natural.loc[natural.index[0], "sales"] = -12.5
        paid.loc[paid.index[0], "spend"] = -2.5
        data = self.accepted(natural=natural, paid=paid)
        self.assertEqual(data["natural"]["negative_rows_preserved"]["sales"], 1)
        self.assertEqual(data["paid"]["negative_rows_preserved"]["spend"], 1)
        self.assertAlmostEqual(data["paid"]["safe_base_totals"]["spend"], math.fsum(paid.spend), places=7)
        word = natural.iloc[0].keyword
        group = next(group for group in data["natural"]["by_keyword"] if group["keyword"] == word)
        self.assertAlmostEqual(group["base_totals"]["sales"], math.fsum(natural[natural.keyword.eq(word)].sales), places=7)

    def test_20_two_dash_semantics_preserved(self):
        data = self.accepted()["paid"]["dimensions"]
        self.assertEqual(data["keyword_unknown_rows"], int(self.paid.keyword.eq("-").sum()))
        self.assertEqual(data["non_search_attribution_rows"], int(self.paid.search_term.eq("-").sum()))
        self.assertIn("-", data["keyword_values"])

    def test_21_partial_coverage_never_moves_window(self):
        first_day = self.natural.date.min()
        frame = self.natural[self.natural.date.ne(first_day)].copy()
        data = self.accepted(natural=frame)
        self.assertEqual(data["scope"]["date_from"], OPTIONS.date_from)
        self.assertIn(pd.Timestamp(first_day).date().isoformat(), data["natural"]["coverage"]["missing_days"])
        self.assertIn("observed_days_missing", [warning["code"] for warning in data["warnings"]])

    def test_22_actual_mode_partitions_and_ratio(self):
        frame = self.paid.copy()
        frame["actual_mode"] = ["材料模式甲" if index % 2 else "材料模式乙" for index in range(len(frame))]
        frame["actual_mode_source"] = "backend_material"
        groups = self.accepted(paid=frame)["paid"]["by_plan_mode"]
        self.assertGreater(len(groups), frame.plan_id.nunique())
        for group in groups:
            part = frame[frame.plan_id.astype(str).eq(group["plan_id"]) & frame.actual_mode.eq(group["actual_mode"])]
            spend = math.fsum(part.spend)
            self.assertAlmostEqual(group["base_totals"]["spend"], spend, places=7)
            if spend > 0:
                self.assertAlmostEqual(group["recomputed"]["direct_roi"], math.fsum(part.direct_amount) / spend, places=10)
            else:
                self.assertIsNone(group["recomputed"]["direct_roi"])
            self.assertNotIn("total_roi", group["recomputed"])

    def test_23_name_inference_is_weak_not_verified(self):
        frame = self.paid.copy()
        frame["actual_mode"], frame["actual_mode_source"] = "快车", "plan_name_inference"
        data = self.accepted(paid=frame)
        for group in data["paid"]["by_plan_mode"]:
            self.assertEqual(group["mode_evidence"], "weak_name_evidence")
            self.assertIsNone(group["recomputed"]["direct_roi"])
        self.assertIn("weak_mode_evidence", [warning["code"] for warning in data["warnings"]])

    def test_24_mode_needs_source(self):
        frame = self.paid.copy()
        frame["actual_mode"] = "快车"
        self.rejected("required_columns", paid=frame)

    def test_25_mode_source_not_silently_trusted(self):
        frame = self.paid.copy()
        frame["actual_mode"], frame["actual_mode_source"] = "快车", "guessed"
        self.rejected("mode_source", paid=frame)

    def test_26_duplicate_natural(self):
        self.rejected("duplicate_grain", natural=pd.concat([self.natural, self.natural.iloc[:1]], ignore_index=True))

    def test_27_duplicate_paid(self):
        self.rejected("duplicate_grain", paid=pd.concat([self.paid, self.paid.iloc[:1]], ignore_index=True))

    def test_28_rank_min_not_mean_and_people_not_added(self):
        data = self.accepted()["natural"]
        for group in data["by_keyword"]:
            part = self.natural[self.natural.keyword.eq(group["keyword"])]
            self.assertEqual(group["best_rank"], int(part.rank_value.min()))
            for forbidden in ("rank_value", "buyers", "click_people", "exposure_people", "search_users_mid", "final_price", "ctr", "conv_rate", "aov"):
                self.assertNotIn(forbidden, group["base_totals"])

    def test_29_unknown_numeric_column_not_summed(self):
        frame = self.paid.copy()
        frame["unknown_ratio_or_people"] = 12345.0
        data = self.accepted(paid=frame)["paid"]
        self.assertIn("unknown_ratio_or_people", data["not_summed_columns"])
        for group in data["by_plan_mode"]:
            self.assertNotIn("unknown_ratio_or_people", group["base_totals"])

    def test_30_missing_smart_sku_explicit_warning(self):
        frame = self.paid.copy()
        frame.loc[frame.index[0], "smart_sku_id"] = ""
        data = self.accepted(paid=frame)
        self.assertIn("smart_sku_unknown", [warning["code"] for warning in data["warnings"]])

    def test_31_float_identifier_rejected(self):
        frame = self.natural.copy()
        frame["sku"] = frame.sku.astype(float)
        self.rejected("unsafe_identifier", natural=frame)

    def test_32_default_seven_days_to_yesterday(self):
        namespace = runpy.run_path(str(VALIDATOR), run_name="validator_under_test")
        function = namespace["window"]
        class FrozenDatetime:
            @classmethod
            def now(cls, timezone):
                return datetime(2031, 5, 9, 11, tzinfo=timezone)
        with mock.patch.dict(function.__globals__, {"datetime": FrozenDatetime}):
            start, end, source = function(None, None)
        self.assertEqual(start.isoformat(), "2031-05-02")
        self.assertEqual(end.isoformat(), "2031-05-08")
        self.assertEqual((end - start).days, 6)
        self.assertIn("Asia/Shanghai", source)

    def test_33_rank_dash_unknown_not_zero(self):
        frame = self.natural.copy()
        frame["rank_value"] = frame.rank_value.astype(str)
        word = frame.iloc[0].keyword
        frame.loc[frame.keyword.eq(word), "rank_value"] = "-"
        data = self.accepted(natural=frame)["natural"]
        group = next(group for group in data["by_keyword"] if group["keyword"] == word)
        self.assertIsNone(group["best_rank"])
        self.assertEqual(data["rank_unknown_rows"], int(frame.keyword.eq(word).sum()))

    def test_34_null_denominator_not_zero_percent(self):
        frame = self.paid.copy()
        frame["actual_mode"], frame["actual_mode_source"] = "材料模式", "system_api_material"
        frame["spend"], frame["clicks"] = 0.0, 0.0
        data = self.accepted(paid=frame)["paid"]
        for group in data["by_plan_mode"]:
            self.assertIsNone(group["recomputed"]["direct_roi"])
            self.assertIsNone(group["recomputed"]["observed_cpc"])
            self.assertIsNone(group["recomputed"]["direct_orders_per_click"])

    def test_35_attribution_mismatch_warn_not_rewrite(self):
        frame = self.paid.copy()
        frame.loc[frame.index[0], "total_amount"] = 123.0
        data = self.accepted(paid=frame)
        self.assertIn("attribution_components_mismatch", [warning["code"] for warning in data["warnings"]])
        group = next(group for group in data["paid"]["by_plan_mode"] if group["plan_id"] == str(frame.iloc[0].plan_id))
        part = frame[frame.plan_id.eq(frame.iloc[0].plan_id)]
        self.assertAlmostEqual(group["base_totals"]["total_amount"], math.fsum(part.total_amount), places=7)

    def test_36_cli_errors_are_utf8_json(self):
        self.rejected("arguments", omit=("--sku",))

    def test_37_numeric_dash_not_converted_to_zero(self):
        frame = self.paid.copy()
        frame["spend"] = frame.spend.astype(str)
        frame.loc[frame.index[0], "spend"] = "-"
        self.rejected("invalid_numeric", paid=frame)

    def test_38_unknown_mode_cannot_masquerade_as_verified(self):
        frame = self.paid.copy()
        frame["actual_mode"], frame["actual_mode_source"] = "未知", "backend_material"
        self.rejected("mode_unknown_placeholder", paid=frame)

    def test_39_boolean_rank_rejected(self):
        frame = self.natural.copy()
        frame["rank_value"] = True
        self.rejected("rank_value", natural=frame)


def main():
    global OPTIONS
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("natural", "paid", "sku", "shop", "date-from", "date-to"):
        parser.add_argument("--" + flag, required=True)
    OPTIONS = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ValidatorTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    hashes = getattr(ValidatorTests, "hashes", {})
    unchanged = all(digest(path) == before for path, before in hashes.items()) and bool(hashes)
    print(json.dumps({"tests_run": result.testsRun, "failures": len(result.failures),
                      "errors": len(result.errors), "source_input_unchanged": unchanged,
                      "source_sha256": hashes, "isolated_python": True,
                      "success": result.wasSuccessful() and unchanged}, ensure_ascii=False, allow_nan=False, indent=2))
    return 0 if result.wasSuccessful() and unchanged else 1


if __name__ == "__main__":
    raise SystemExit(main())
