from __future__ import annotations

from django.test import SimpleTestCase

from sales.subdivision_combos import allocate


def _line(
    key: str,
    code: str,
    qty: int,
    cents: int,
    *,
    order_no: str = "ORD-1",
    online_order_no: str = "ONLINE-1",
    platform: str = "京东",
    shop_name: str = "测试店",
    channel: str = "京东旗舰",
) -> dict[str, object]:
    return {
        "source_line_key": key,
        "order_no": order_no,
        "online_order_no": online_order_no,
        "platform": platform,
        "shop_name": shop_name,
        "channel": channel,
        "product_code": code,
        "product_name": code,
        "quantity": qty,
        "business_date": "2026-11-10",
        "resolved_category": "开水器",
        "is_net_quantity_row": True,
        "allocated_amount_cents": cents,
        "cost_amount_cents": cents // 2,
        "gross_profit_cents": cents - cents // 2,
    }


DEFINITIONS = {
    "COMBO-1": {
        "name": "开水器+底座套装",
        "target": "套装开水器",
        "ratios": {"BOILER": 1, "BASE": 1},
    }
}


class SubdivisionCombosAllocationTests(SimpleTestCase):
    def test_split_shipment_joins_by_online_order_no(self) -> None:
        from fractions import Fraction

        defs = {
            "COMBO-1": {
                "name": "开水器+底座套装",
                "target": "套装开水器",
                "ratios": {"BOILER": Fraction(1, 1), "BASE": Fraction(1, 1)},
            }
        }
        lines = [
            _line("l1", "BOILER", 1, 10000, order_no="ORD-A", online_order_no="JD-100"),
            _line("l2", "BASE", 1, 2000, order_no="ORD-B", online_order_no="JD-100"),
        ]
        pieces = allocate(lines, defs)
        self.assertEqual(len(pieces), 2)
        self.assertEqual(sum(p["sets"] for p in pieces), 1)
        self.assertEqual(sum(p["amounts"]["allocated_amount_cents"] for p in pieces), 12000)

    def test_partial_accessory_return_attributes_refund_back_to_combo_without_reducing_sets(self) -> None:
        from fractions import Fraction

        defs = {
            "COMBO-1": {
                "name": "开水器+底座套装",
                "target": "套装开水器",
                "ratios": {"BOILER": Fraction(1, 1), "BASE": Fraction(1, 1)},
            }
        }
        lines = [
            _line("p1", "BOILER", 1, 10000, order_no="ORD-1", online_order_no="JD-200"),
            _line("p2", "BASE", 1, 2000, order_no="ORD-1", online_order_no="JD-200"),
            # Cross-order partial return of accessory only, linked via same platform order no
            _line("r1", "BASE", -1, -2000, order_no="RET-99", online_order_no="JD-200"),
        ]
        pieces = allocate(lines, defs)
        self.assertEqual(len(pieces), 3)
        refund_piece = [p for p in pieces if p["line"]["source_line_key"] == "r1"][0]
        self.assertEqual(refund_piece["parent"], "COMBO-1")
        self.assertEqual(refund_piece["sets"], 0)
        self.assertEqual(refund_piece["amounts"]["allocated_amount_cents"], -2000)
        self.assertEqual(sum(p["sets"] for p in pieces), 1)
        self.assertEqual(sum(p["amounts"]["allocated_amount_cents"] for p in pieces), 10000)

    def test_full_set_return_reduces_sets_and_does_not_double_attribute(self) -> None:
        from fractions import Fraction

        defs = {
            "COMBO-1": {
                "name": "开水器+底座套装",
                "target": "套装开水器",
                "ratios": {"BOILER": Fraction(1, 1), "BASE": Fraction(1, 1)},
            }
        }
        lines = [
            _line("p1", "BOILER", 1, 10000, order_no="ORD-1", online_order_no="JD-300"),
            _line("p2", "BASE", 1, 2000, order_no="ORD-1", online_order_no="JD-300"),
            _line("r1", "BOILER", -1, -10000, order_no="RET-1", online_order_no="JD-300"),
            _line("r2", "BASE", -1, -2000, order_no="RET-1", online_order_no="JD-300"),
        ]
        pieces = allocate(lines, defs)
        self.assertEqual(sum(p["sets"] for p in pieces), 0)
        self.assertEqual(sum(p["amounts"]["allocated_amount_cents"] for p in pieces), 0)

    def test_2a_partial_primary_equipment_return_deducts_sets(self) -> None:
        from fractions import Fraction

        defs = {
            "COMBO-1": {
                "name": "开水器+赠品套装",
                "target": "套装开水器",
                "ratios": {"BOILER": Fraction(1, 1), "GIFT": Fraction(1, 1)},
            }
        }
        lines = [
            _line("p1", "BOILER", 1, 10000, order_no="ORD-1", online_order_no="JD-400"),
            {**_line("p2", "GIFT", 1, 500, order_no="ORD-1", online_order_no="JD-400"), "resolved_category": "赠品配件"},
            _line("r1", "BOILER", -1, -10500, order_no="RET-1", online_order_no="JD-400"),
        ]
        pieces = allocate(lines, defs)
        self.assertEqual(sum(p["sets"] for p in pieces), 0)
        self.assertEqual(sum(p["amounts"]["allocated_amount_cents"] for p in pieces), 0)

    def test_1a_online_spec_code_disambiguates_duplicate_ratio_and_handles_substitute_child(self) -> None:
        from fractions import Fraction

        defs = {
            "A-COMBO": {
                "name": "平台A套装",
                "target": "细分A",
                "ratios": {"BOILER": Fraction(1, 1), "BASE": Fraction(1, 1)},
            },
            "Z-COMBO": {
                "name": "平台Z套装",
                "target": "细分Z",
                "ratios": {"BOILER": Fraction(1, 1), "BASE": Fraction(1, 1)},
            },
        }
        lines = [
            {**_line("p1", "BOILER", 1, 10000, order_no="ORD-1", online_order_no="JD-500"), "online_spec_code": "Z-COMBO"},
            {**_line("p2", "SUB-BASE", 1, 2000, order_no="ORD-1", online_order_no="JD-500"), "online_spec_code": "Z-COMBO", "resolved_category": "配件"},
        ]
        pieces = allocate(lines, defs)
        self.assertEqual(len(pieces), 2)
        self.assertTrue(all(p["parent"] == "Z-COMBO" for p in pieces))
        self.assertEqual(sum(p["sets"] for p in pieces), 1)
        self.assertEqual(sum(p["amounts"]["allocated_amount_cents"] for p in pieces), 12000)
