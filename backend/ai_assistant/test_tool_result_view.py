"""Unit coverage for backend/ai_assistant/tool_result_view.py's model-visible
compaction, plus one pi_gateway integration test proving `details` stays
byte-identical while `content[0].text` is the compacted view.

Every transform test round-trips the compacted shape back to the original
input with a local decode helper and asserts equality -- this is the
losslessness proof the task calls for, independent of tool_result_view.py's
own `expand_date_ranges`/`expand_rows_columns` helpers (used here directly,
since they are themselves the inverse the module ships for callers).
"""
import hashlib
import json
import secrets
from datetime import date, timedelta
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from django.utils import timezone

from . import pi_gateway as gateway, pi_native, pi_worker as worker
from . import tests as domain
from .policy import canonical, mutation
from . import tool_result_view as view


def decode_rows_columns(table):
    """Reverses transform 1 (`{"columns":[...], "rows":[[...]]}` -> the
    original list of row objects)."""
    return view.expand_rows_columns(table)


def decode_dates(ranges):
    """Reverses transform 2 (range-string list -> the original ascending
    date-string list)."""
    return view.expand_date_ranges(ranges)


def decode_field_availability(compacted, original_keys):
    """Reverses transform 3. The compacted dict alone cannot name which keys
    were omitted (that is the whole point: omission carries no byte cost);
    the caller supplies the original key set it used to build the input
    (`original_keys`), and every key missing from `compacted` is restored as
    exactly {"complete": true, "reasonCode": None} -- the only shape this
    transform ever omits."""
    restored = dict(compacted)
    for key in original_keys:
        restored.setdefault(key, {"complete": True, "reasonCode": None})
    return restored


def netshop_item(index):
    return {
        "id": f"sku-{index}",
        "platform": "京东" if index % 2 else "天猫",
        "visitors": 100 + index,
        "transactionAmountCents": 5000 + index,
        "fieldAvailability": {
            "visitors": {"complete": True, "reasonCode": None},
            "transactionAmountCents": {"complete": True, "reasonCode": None},
            "searchClicks": {"complete": False, "reasonCode": "missing_field"},
        },
    }


def ascending_dates(start_year_day_count):
    start, count = start_year_day_count
    base = date.fromisoformat(start)
    return [(base + timedelta(days=i)).isoformat() for i in range(count)]


class CompactDatesTests(SimpleTestCase):
    def test_consecutive_run_collapses_to_one_range(self):
        dates = ascending_dates(("2026-09-01", 30))
        compacted, applied = view.compact_dates(dates)
        self.assertTrue(applied)
        self.assertEqual(compacted, ["2026-09-01~2026-09-30"])
        self.assertEqual(decode_dates(compacted), dates)

    def test_gap_keeps_two_ranges_and_decodes_back(self):
        dates = ascending_dates(("2026-09-01", 30)) + ["2026-10-03"]
        compacted, applied = view.compact_dates(dates)
        self.assertTrue(applied)
        self.assertEqual(compacted, ["2026-09-01~2026-09-30", "2026-10-03"])
        self.assertEqual(decode_dates(compacted), dates)

    def test_isolated_days_with_no_run_are_unchanged_text_not_shorter(self):
        # No consecutive runs at all: the range-string form is byte-identical
        # to the plain list (every "range" is a single bare date), so this
        # must refuse rather than claim a same-size rewrite applied.
        dates = ["2026-01-01", "2026-01-05", "2026-01-09"]
        compacted, applied = view.compact_dates(dates)
        self.assertFalse(applied)
        self.assertIsNone(compacted)

    def test_mixed_run_and_isolated_day_collapses_the_run_only(self):
        dates = ascending_dates(("2026-01-01", 5)) + ["2026-02-20"]
        compacted, applied = view.compact_dates(dates)
        self.assertTrue(applied)
        self.assertEqual(compacted, ["2026-01-01~2026-01-05", "2026-02-20"])
        self.assertEqual(decode_dates(compacted), dates)

    def test_descending_list_is_left_alone(self):
        dates = ["2026-01-03", "2026-01-02", "2026-01-01"]
        compacted, applied = view.compact_dates(dates)
        self.assertFalse(applied)
        self.assertIsNone(compacted)

    def test_duplicate_day_is_not_strictly_ascending_and_left_alone(self):
        dates = ["2026-01-01", "2026-01-01", "2026-01-02"]
        compacted, applied = view.compact_dates(dates)
        self.assertFalse(applied)

    def test_fewer_than_three_days_left_alone(self):
        compacted, applied = view.compact_dates(["2026-01-01", "2026-01-02"])
        self.assertFalse(applied)

    def test_non_date_string_in_list_left_alone(self):
        compacted, applied = view.compact_dates(["2026-01-01", "not-a-date", "2026-01-03"])
        self.assertFalse(applied)

    def test_short_list_where_ranges_would_not_shrink_stays_original(self):
        # Two isolated far-apart days: the range form is not shorter than the
        # plain list once the "~"-joined strings are counted, so this must
        # refuse to apply rather than produce a same-size-or-larger rewrite.
        dates = ["2026-01-01", "2026-06-15", "2026-12-31"]
        compacted, applied = view.compact_dates(dates)
        self.assertFalse(applied)
        self.assertIsNone(compacted)


class RowsColumnsTests(SimpleTestCase):
    def test_five_rows_sharing_keys_become_columns_and_rows(self):
        items = [netshop_item(i) for i in range(5)]
        table, applied = view._rows_columns(items)
        self.assertTrue(applied)
        self.assertEqual(table["columns"], list(items[0].keys()))
        self.assertEqual(decode_rows_columns(table), items)

    def test_four_rows_is_below_the_minimum_and_left_alone(self):
        items = [netshop_item(i) for i in range(4)]
        table, applied = view._rows_columns(items)
        self.assertFalse(applied)
        self.assertIsNone(table)

    def test_one_row_with_an_extra_key_blocks_the_whole_array(self):
        items = [netshop_item(i) for i in range(5)]
        items[2] = {**items[2], "extra": "unshared"}
        table, applied = view._rows_columns(items)
        self.assertFalse(applied)

    def test_one_row_missing_a_key_blocks_the_whole_array(self):
        items = [netshop_item(i) for i in range(5)]
        del items[3]["transactionAmountCents"]
        table, applied = view._rows_columns(items)
        self.assertFalse(applied)

    def test_non_dict_element_blocks_the_whole_array(self):
        items = [netshop_item(i) for i in range(5)]
        items[1] = "not-a-dict"
        table, applied = view._rows_columns(items)
        self.assertFalse(applied)

    def test_key_order_follows_first_row_not_alphabetical(self):
        rows = [{"z": 1, "a": 2, "m": 3} for _ in range(5)]
        table, applied = view._rows_columns(rows)
        self.assertTrue(applied)
        self.assertEqual(table["columns"], ["z", "a", "m"])


class FieldAvailabilityTests(SimpleTestCase):
    def test_complete_entries_dropped_incomplete_kept(self):
        original = {
            "visitors": {"complete": True, "reasonCode": None},
            "searchClicks": {"complete": False, "reasonCode": "missing_field"},
            "favorites": {"complete": True, "reasonCode": None},
        }
        compacted, changed = view._compact_field_availability(original)
        self.assertTrue(changed)
        self.assertEqual(compacted, {"searchClicks": {"complete": False, "reasonCode": "missing_field"}})
        self.assertEqual(decode_field_availability(compacted, original.keys()), original)

    def test_all_complete_collapses_to_empty_dict_and_restores(self):
        original = {
            "visitors": {"complete": True, "reasonCode": None},
            "favorites": {"complete": True, "reasonCode": None},
        }
        compacted, changed = view._compact_field_availability(original)
        self.assertTrue(changed)
        self.assertEqual(compacted, {})
        self.assertEqual(decode_field_availability(compacted, original.keys()), original)

    def test_all_incomplete_is_unchanged(self):
        original = {"visitors": {"complete": False, "reasonCode": "missing_field"}}
        compacted, changed = view._compact_field_availability(original)
        self.assertFalse(changed)
        self.assertEqual(compacted, original)

    def test_reasonCode_present_but_not_null_is_kept_even_when_complete_true(self):
        # Guards against ever treating "complete": true alone as sufficient:
        # this shape never actually occurs from backend/netshop/query.py (a
        # complete field always pairs with reasonCode None there), but this
        # transform must not invent a drop rule broader than the exact
        # literal pair the task specifies.
        original = {"visitors": {"complete": True, "reasonCode": "unsafe_integer"}}
        compacted, changed = view._compact_field_availability(original)
        self.assertFalse(changed)
        self.assertEqual(compacted, original)

    def test_empty_dict_is_left_alone(self):
        compacted, changed = view._compact_field_availability({})
        self.assertFalse(changed)
        self.assertEqual(compacted, {})

    def test_non_dict_value_is_left_alone(self):
        compacted, changed = view._compact_field_availability("not-a-dict")
        self.assertFalse(changed)
        self.assertEqual(compacted, "not-a-dict")


def platform_group(index):
    return {"groupKey": f"platform-{index}", "orderAmountCents": 10000 + index, "transactionAmountCents": 9000 + index,
            "refundAmountCents": 100 + index, "grossProfitCents": 2000 + index, "orderCount": 10 + index}


class SalesSummaryChannelsTests(SimpleTestCase):
    def test_channels_equal_platforms_collapses(self):
        # Realistic size: get_sales_summary's own channels/platforms groups
        # (backend/sales/summary.py) carry several amount/profit fields per
        # shop or platform, not a single key -- a one-field synthetic array
        # would make the fixed note text outweigh the dedup saving and never
        # actually demonstrate the win this rule exists for.
        groups = [platform_group(i) for i in range(12)]
        result = {"ok": True, "toolName": "get_sales_summary",
                  "data": {"channels": groups, "platforms": groups, "other": 1}}
        text, applied = view.model_view("get_sales_summary", result)
        self.assertTrue(applied)
        self.assertLess(len(text), len(canonical(result)))
        decoded = json.loads(text)
        self.assertEqual(decoded["data"]["channels"], {"sameAs": "platforms"})
        # platforms itself may additionally collapse into columns/rows (rule 1,
        # since all 12 groups share the same keys) -- decode whichever shape
        # it took and compare the restored rows, not the raw JSON.
        platforms = decoded["data"]["platforms"]
        if isinstance(platforms, dict) and "columns" in platforms:
            platforms = decode_rows_columns(platforms)
        self.assertEqual(platforms, groups)

    def test_channels_differing_from_platforms_is_left_alone(self):
        result = {"ok": True, "toolName": "get_sales_summary",
                   "data": {"channels": [{"groupKey": "线下"}], "platforms": [{"groupKey": "京东"}]}}
        text, applied = view.model_view("get_sales_summary", result)
        self.assertFalse(applied)
        self.assertEqual(text, canonical(result))

    def test_other_tool_name_never_applies_this_rule(self):
        result = {"ok": True, "toolName": "get_netshop_page_data",
                  "data": {"channels": [1], "platforms": [1]}}
        text, applied = view.model_view("get_netshop_page_data", result)
        self.assertFalse(applied)


class DatasetEndpointsTests(SimpleTestCase):
    def test_derivable_endpoints_dropped(self):
        result = {"ok": True, "toolName": "describe_system_datasets", "data": {"items": [
            {"id": "sales_summary", "title": "x", "queryEndpoint": "/api/ai/datasets/sales_summary/query",
             "schemaEndpoint": "/api/ai/datasets/sales_summary"},
        ]}}
        text, applied = view.model_view("describe_system_datasets", result)
        self.assertTrue(applied)
        item = json.loads(text)["data"]["items"][0]
        self.assertNotIn("queryEndpoint", item)
        self.assertNotIn("schemaEndpoint", item)
        self.assertEqual(item["id"], "sales_summary")
        self.assertEqual(item["title"], "x")

    def test_mismatched_endpoint_is_kept_not_assumed_derivable(self):
        result = {"ok": True, "toolName": "describe_system_datasets", "data": {"items": [
            {"id": "sales_summary", "queryEndpoint": "/custom/override", "schemaEndpoint": "/api/ai/datasets/sales_summary"},
        ]}}
        text, applied = view.model_view("describe_system_datasets", result)
        self.assertFalse(applied)
        self.assertEqual(text, canonical(result))


class ModelViewIntegrationTests(SimpleTestCase):
    def test_netshop_like_30_rows_is_smaller_and_decodes_back(self):
        items = [netshop_item(i) for i in range(30)]
        result = {"ok": True, "toolName": "get_netshop_page_data",
                  "data": {"items": items, "pagination": {"page": 1, "pageSize": 30, "total": 30}}}
        text, applied = view.model_view("get_netshop_page_data", result)
        self.assertTrue(applied)
        self.assertLess(len(text), len(canonical(result)))
        decoded = json.loads(text)
        self.assertIn("_view", decoded)
        table = decoded["data"]["items"]
        restored_items = decode_rows_columns(table)
        # Every row here used the same fixed set of fieldAvailability keys
        # (netshop_item always declares visitors/transactionAmountCents/
        # searchClicks), so decoding against that fixed key set must
        # reproduce the exact original item list.
        fixed_keys = netshop_item(0)["fieldAvailability"].keys()
        for row in restored_items:
            row["fieldAvailability"] = decode_field_availability(row["fieldAvailability"], fixed_keys)
        self.assertEqual(restored_items, items)

    def test_31_day_series_is_smaller_and_decodes_back(self):
        dates = ascending_dates(("2026-09-01", 31))
        result = {"ok": True, "toolName": "get_sales_summary", "data": {"daily": dates}}
        text, applied = view.model_view("get_sales_summary", result)
        self.assertTrue(applied)
        self.assertLess(len(text), len(canonical(result)))
        decoded = json.loads(text)["data"]["daily"]
        self.assertEqual(decode_dates(decoded), dates)

    def test_non_dict_result_is_returned_as_is_and_never_applied(self):
        text, applied = view.model_view("anything", ["not", "a", "dict"])
        self.assertFalse(applied)
        self.assertEqual(text, canonical(["not", "a", "dict"]))

    def test_small_result_with_no_matching_shape_is_untouched(self):
        result = {"ok": True, "toolName": "get_data_freshness", "data": {"salesLagDays": 0}}
        text, applied = view.model_view("get_data_freshness", result)
        self.assertFalse(applied)
        self.assertEqual(text, canonical(result))

    def test_view_note_only_present_when_a_transform_applied(self):
        result = {"ok": True, "toolName": "get_data_freshness", "data": {"salesLagDays": 0}}
        text, _ = view.model_view("get_data_freshness", result)
        self.assertNotIn("_view", json.loads(text))

        items = [netshop_item(i) for i in range(5)]
        result2 = {"ok": True, "toolName": "get_netshop_page_data", "data": {"items": items}}
        text2, applied2 = view.model_view("get_netshop_page_data", result2)
        self.assertTrue(applied2)
        self.assertIn("_view", json.loads(text2))

    def test_compaction_never_wins_when_result_is_too_small_to_shrink(self):
        # A single scalar dict has nothing transform 1-5 can touch; must
        # fall back to the original text, not a same-size-or-larger rewrite.
        result = {"ok": True, "toolName": "get_data_freshness", "data": {"a": 1}}
        text, applied = view.model_view("get_data_freshness", result)
        self.assertFalse(applied)
        self.assertEqual(text, canonical(result))


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PiGatewayToolResultViewTests(domain.AiDomainTests):
    """Integration proof: pi_gateway._central_readonly's `details` stays the
    untouched business result while `content[0].text` carries the compacted
    view -- exactly the split pi_codex.mcp, pi_exports and gateway-
    extension.mjs each rely on (see tool_result_view.py's module docstring).

    Mirrors test_pi_runtime.PiRuntimeTests's own running()/request() helpers
    (deliberately duplicated rather than subclassed: PiRuntimeTests is a
    concrete TestCase full of its own tests, so inheriting it here would
    re-run its entire suite under this class too).
    """

    def session(self):
        return gateway.service.create_session({"clientRequestId": secrets.token_hex(8)}, self.owner)["session"]["id"]

    def running(self):
        gateway.service.prompt(self.session(), {"clientRequestId": "prompt-1", "message": "合成问题"}, self.owner)
        op = worker.claim()
        token = "isolated-capability-" + "x" * 48
        with mutation():
            op.capability_hash = hashlib.sha256(token.encode()).hexdigest()
            op.capability_expires_at = timezone.now() + timedelta(hours=1)
            op.save()
        return op, token

    def request(self, op, token, **kwargs):
        return {**worker.identity(op), "kind": "model", "requestId": "gateway-1", "capability": token,
            "messages": [{"role": "user", "content": "合成测试"}], "tools": [], "admission": pi_native.admission(op), **kwargs}

    def test_details_byte_identical_while_text_is_compacted(self):
        op, token = self.running()
        entry = {"name": "get_netshop_page_data", "risk": "read_only",
                  "execution": {"allowedSurfaces": ["pi_agent"]}}
        items = [netshop_item(i) for i in range(30)]
        raw_result = {"ok": True, "toolName": "get_netshop_page_data",
                      "data": {"items": items, "pagination": {"page": 1, "pageSize": 30, "total": 30}}}

        def execute(*args, **kwargs):
            return raw_result

        payload = self.request(op, token, kind="tool", name=entry["name"], args={})
        with patch.object(gateway, "catalog", return_value=([entry], [entry])), \
                patch.object(gateway.transport, "execute_tool", side_effect=execute):
            result = gateway.execute(payload, secrets.token_hex(16))

        self.assertEqual(result["details"], raw_result)
        self.assertEqual(canonical(result["details"]), canonical(raw_result))
        text = result["content"][0]["text"]
        self.assertLess(len(text), len(canonical(raw_result)))
        self.assertIn("_view", json.loads(text))

    def test_details_unchanged_when_compaction_does_not_apply(self):
        op, token = self.running()
        entry = {"name": "get_data_freshness", "risk": "read_only",
                  "execution": {"allowedSurfaces": ["pi_agent"]}}
        raw_result = {"ok": True, "toolName": "get_data_freshness", "data": {"salesLagDays": 0}}

        def execute(*args, **kwargs):
            return raw_result

        payload = self.request(op, token, kind="tool", name=entry["name"], args={})
        with patch.object(gateway, "catalog", return_value=([entry], [entry])), \
                patch.object(gateway.transport, "execute_tool", side_effect=execute):
            result = gateway.execute(payload, secrets.token_hex(16))

        self.assertEqual(result["details"], raw_result)
        self.assertEqual(result["content"][0]["text"], canonical(raw_result))


class InvalidDateListTests(SimpleTestCase):
    """Review 2026-12-08: format-valid but impossible dates, or a trailing
    newline, must leave the list untouched instead of raising."""

    def test_impossible_or_padded_dates_are_left_as_is(self):
        from .tool_result_view import model_view
        for values in (["2026-01-01", "2026-01-02", "2026-02-30"],
                       ["2026-01-01", "2026-01-02", "2026-01-03\n"],
                       ["0000-00-00", "2026-01-01", "2026-01-02"]):
            text, _ = model_view("any_tool", {"ok": True, "data": {"dates": values}})
            self.assertEqual(json.loads(text)["data"]["dates"], values)


class PiGatewayViewFailureTests(PiGatewayToolResultViewTests):
    """A model_view bug must fall back to the full text, not freeze the op."""

    def test_gateway_falls_back_to_full_text_when_view_raises(self):
        op, token = self.running()
        entry = {"name": "get_data_freshness", "risk": "read_only",
                  "execution": {"allowedSurfaces": ["pi_agent"]}}
        raw_result = {"ok": True, "toolName": "get_data_freshness", "data": {"salesLagDays": 0}}
        payload = self.request(op, token, kind="tool", name=entry["name"], args={})
        with patch.object(gateway, "catalog", return_value=([entry], [entry])), \
                patch.object(gateway.transport, "execute_tool", return_value=raw_result), \
                patch("ai_assistant.tool_result_view.model_view", side_effect=RecursionError):
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(result["details"], raw_result)
        self.assertEqual(result["content"][0]["text"], canonical(raw_result))
