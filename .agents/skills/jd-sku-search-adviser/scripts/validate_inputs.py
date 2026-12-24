#!/usr/bin/env python3
"""Read-only JD single-SKU JSON/CSV checks. Run with python -I; stdout is UTF-8 JSON.

Requires pandas only (reads .json / .jsonl / .csv / .tsv without external columnar binaries); installs nothing.
Only explicit additive whitelists are summed. No bids, budgets, or API writes.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import json
import math
from numbers import Integral, Real
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo

try:
    import pandas as pd
except ImportError:
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps({"ok": False, "error": {"code": "dependency_missing", "message": "缺少 pandas；请由环境管理员准备依赖，脚本不会自动安装"}}, ensure_ascii=False, allow_nan=False))
    raise SystemExit(2)

NATURAL_ADDITIVE = ("exposure", "clicks", "orders", "sales", "qty")
NATURAL_SAFE = ("exposure", "clicks")
PAID_ADDITIVE = (
    "impressions", "clicks", "spend", "direct_orders", "direct_amount",
    "indirect_orders", "indirect_amount", "total_orders", "total_amount",
)
PAID_SAFE = ("impressions", "clicks", "spend")
NATURAL_REQUIRED = (
    "shop", "date", "sku", "keyword", "rank_value", *NATURAL_ADDITIVE,
)
PAID_REQUIRED = (
    "shop", "date", "search_term", "keyword", "plan_id", "plan_name",
    "follow_sku_id", "smart_sku_id", *PAID_ADDITIVE,
)
# These are this validator's optional normalization fields, NOT export API parameters.
MODE_SOURCES = {
    "backend_material": "provided_material_not_independently_checked",
    "system_api_material": "provided_material_not_independently_checked",
    "plan_name_inference": "weak_name_evidence",
}
VERIFIED_MODE_SOURCES = {"backend_material", "system_api_material"}
PAID_GRAIN = (
    "shop", "date", "plan_id", "unit_id", "scene_id", "scene_name",
    "bidword_id", "keyword_type", "category_id", "follow_sku_id",
    "smart_sku_id", "search_term", "keyword", "actual_mode", "actual_mode_source",
)
UNKNOWN_MODE = "未提供实际模式"
UNKNOWN_SOURCE = "not_provided"


class InputError(Exception):
    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code, self.message, self.details = code, message, details


class JSONArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise InputError("arguments", message)


def emit(value):
    # Avoid locale-dependent escaping or NaN/Infinity (invalid JSON).
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2))


def iso_day(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise InputError("date_format", f"{label} 必须为 YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise InputError("date_format", f"{label} 不是有效日期") from exc


def window(start, end):
    if (start is None) != (end is None):
        raise InputError("date_pair", "--date-from 与 --date-to 必须成对提供")
    if start is None:
        end_day = datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1)
        return end_day - timedelta(days=6), end_day, "default_7_days_to_yesterday_Asia/Shanghai"
    start_day, end_day = iso_day(start, "date-from"), iso_day(end, "date-to")
    if start_day > end_day:
        raise InputError("date_order", "开始日不能晚于结束日")
    return start_day, end_day, "explicit_inclusive"


def id_text(value, label):
    if pd.isna(value):
        raise InputError("missing_dimension", f"{label} 缺失")
    if isinstance(value, bool) or isinstance(value, Real) and not isinstance(value, Integral):
        raise InputError("unsafe_identifier", f"{label} 必须是文本或整数，浮点编号不安全")
    result = str(value)
    if not result or result.strip() != result or result == "-":
        raise InputError("missing_dimension", f"{label} 为空、含首尾空格或为未知编号")
    return result


def require_text(df, columns, label):
    for column in columns:
        if df[column].isna().any() or not df[column].map(
            lambda value: isinstance(value, str) and bool(value) and value.strip() == value
        ).all():
            raise InputError("missing_dimension", f"{label}.{column} 须为非空文本；不自动补零或改写 '-' ")


SUPPORTED_INPUT_SUFFIXES = (".json", ".jsonl", ".csv", ".tsv")


def _load_tabular_file(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return pd.read_csv(path, dtype={"sku": "object", "follow_sku_id": "object", "smart_sku_id": "object", "plan_id": "object"}, keep_default_na=True)
    if suffix == ".tsv":
        return pd.read_csv(path, sep="\t", dtype={"sku": "object", "follow_sku_id": "object", "smart_sku_id": "object", "plan_id": "object"}, keep_default_na=True)
    if suffix == ".jsonl":
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return pd.DataFrame(rows)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("rows"), list):
        raw = raw["rows"]
    elif isinstance(raw, dict) and isinstance(raw.get("items"), list):
        raw = raw["items"]
    if not isinstance(raw, list):
        raise ValueError("JSON root must be a list of row objects or {'rows': [...]}")
    return pd.DataFrame(raw)


def read_frame(path, label, required):
    if not path.is_file() or path.suffix.lower() not in SUPPORTED_INPUT_SUFFIXES:
        raise InputError("input_file", f"{label} 必须为存在的 JSON/CSV 文件（支持 {', '.join(SUPPORTED_INPUT_SUFFIXES)}）", file=str(path))
    try:
        frame = _load_tabular_file(path)
    except Exception as exc:
        raise InputError("table_read", f"{label} 读取失败：{type(exc).__name__}，请检查 JSON/CSV 文件格式") from exc
    if frame.empty:
        raise InputError("empty_table", f"{label} 为空表；先核参数、权限和导入，不以 0 继续分析")
    if not frame.columns.is_unique:
        raise InputError("duplicate_columns", f"{label} 存在重复列名")
    missing = sorted(set(required) - set(frame.columns))
    if missing:
        raise InputError("required_columns", f"{label} 缺少必需列；先核 describe_system_datasets，不能猜列或手抄补数", missing=missing)
    return frame.copy()


def scope(frame, label, shop, sku, sku_columns, start, end, warnings):
    require_text(frame, ["shop"], label)
    shops = sorted(frame["shop"].unique().tolist())
    if shops != [shop]:
        raise InputError("shop_scope", f"{label} 不仅含请求店铺，或店铺不符；不自动过滤", observed=shops)
    for column in sku_columns:
        values = []
        unknown = 0
        for value in frame[column]:
            # An absent intelligent SKU is not an alternative SKU and not evidence of binding.
            if column == "smart_sku_id" and (pd.isna(value) or value in ("", "-")):
                values.append(None)
                unknown += 1
            else:
                values.append(id_text(value, f"{label}.{column}"))
        observed = sorted({value for value in values if value is not None})
        if observed not in ([sku], []) or (not observed and column != "smart_sku_id"):
            raise InputError("sku_scope", f"{label}.{column} 含非请求 SKU 或多 SKU；智能 SKU 也不能混入", observed=observed)
        frame[column] = values
        if unknown:
            warnings.append({"code": "smart_sku_unknown", "dataset": label, "rows": unknown,
                             "message": "智能 SKU 缺失，跟单 SKU 仍唯一；不能据此声称智能推荐或成交商品已核实"})
    days = []
    for value in frame["date"]:
        try:
            if pd.isna(value) or isinstance(value, (int, float)):
                raise ValueError("missing or numeric date")
            stamp = pd.Timestamp(value)
            if stamp.tzinfo is not None or stamp != stamp.normalize():
                raise ValueError("timezone or time component")
            day = stamp.date()
        except (ValueError, TypeError, OverflowError) as exc:
            raise InputError("invalid_row_date", f"{label}.date 缺失或不是无时区的日粒度日期") from exc
        if day < start or day > end:
            raise InputError("date_scope", f"{label} 含请求区间以外日期；不截取或移动区间", observed=day.isoformat())
        days.append(day.isoformat())
    frame["date"] = days


def validate_numbers(frame, columns, label):
    for column in columns:
        series = frame[column]
        if series.map(lambda value: isinstance(value, bool)).any():
            raise InputError("invalid_numeric", f"{label}.{column} 不能是布尔值")
        try:
            converted = pd.to_numeric(series, errors="raise")
            if converted.isna().any() or not converted.map(lambda value: math.isfinite(float(value))).all():
                raise ValueError("non-finite")
            frame[column] = converted
        except (ValueError, TypeError, OverflowError) as exc:
            raise InputError("invalid_numeric", f"{label}.{column} 含空值、非数值或无穷；未知不作 0。负数不删除") from exc


def check_grain(frame, keys, label):
    duplicated = frame.duplicated(list(keys), keep=False)
    if duplicated.any():
        raise InputError("duplicate_grain", f"{label} 业务维度重复；核重复导入或缺失拆分维度，不自动去重", rows=int(duplicated.sum()), grain=list(keys))


def sums(frame, columns):
    # Never use DataFrame.sum(numeric_only=True): rates, prices, ranks, people and IDs are not additive.
    result = {}
    for column in columns:
        value = math.fsum(float(value) for value in frame[column])
        if not math.isfinite(value):
            raise InputError("numeric_overflow", f"{column} 合计超出安全数值范围")
        result[column] = value
    return result


def ratio(numerator, denominator):
    # Keep negative adjustments. Do not turn invalid denominators into 0%, or clamp results.
    if denominator <= 0:
        return None
    value = numerator / denominator
    return value if math.isfinite(value) else None


def coverage(frame, start, end):
    observed = sorted(frame["date"].unique().tolist())
    expected = [(start + timedelta(days=index)).isoformat() for index in range((end - start).days + 1)]
    return {"rows": len(frame), "observed_from": observed[0], "observed_to": observed[-1],
            "observed_days": observed, "missing_days": sorted(set(expected) - set(observed)),
            "complete_observed_day_coverage": set(expected) == set(observed),
            "note": "有行日不等于该日已完整导入；缺词/缺日不等于真实 0，须核导入记录"}


def negatives(frame, columns):
    return {column: int(frame[column].lt(0).sum()) for column in columns}


def check_partition(frame, groups, columns):
    if sum(group["rows"] for group in groups) != len(frame):
        raise InputError("reconciliation", "分组行数未覆盖全部输入")
    for column, expected in sums(frame, columns).items():
        actual = math.fsum(group["base_totals"][column] for group in groups)
        if not math.isclose(expected, actual, rel_tol=1e-12, abs_tol=1e-8):
            raise InputError("reconciliation", f"{column} 分组基础量与完整输入不一致")


def natural_output(frame, start, end):
    require_text(frame, ["keyword"], "natural")
    validate_numbers(frame, NATURAL_ADDITIVE, "natural")
    check_grain(frame, ("shop", "date", "sku", "keyword"), "natural")
    ranks = []
    for value in frame["rank_value"]:
        if pd.isna(value) or value in ("", "-"):
            ranks.append(None)
            continue
        try:
            if isinstance(value, bool):
                raise ValueError("boolean rank")
            number = float(value)
            if not math.isfinite(number) or number <= 0 or not number.is_integer():
                raise ValueError("rank")
            ranks.append(int(number))
        except (ValueError, TypeError, OverflowError) as exc:
            raise InputError("rank_value", "排名必须是正整数或未知；不得用 0、负数、最大值填缺失") from exc
    frame["__best_rank"] = pd.Series(ranks, index=frame.index, dtype="object")
    groups = []
    for keyword, part in frame.groupby("keyword", sort=True, dropna=False):
        base = sums(part, NATURAL_ADDITIVE)
        observed_ranks = [value for value in part["__best_rank"] if value is not None]
        groups.append({"keyword": keyword, "rows": len(part), "observed_days": sorted(part["date"].unique().tolist()),
                       "base_totals": base, "best_rank": min(observed_ranks) if observed_ranks else None,
                       "recomputed": {"ctr": ratio(base["clicks"], base["exposure"]),
                                      "order_per_click_signal": ratio(base["orders"], base["clicks"])},
                       "note": "同词跨日归因信号；非纯自然流量，不能与付费相减或当整店成交"})
    check_partition(frame, groups, NATURAL_ADDITIVE)
    return {
        "coverage": coverage(frame, start, end),
        "dimensions": {"shops": sorted(frame["shop"].unique().tolist()), "skus": sorted(frame["sku"].unique().tolist()),
                       "keyword_count": len(groups), "keywords": [group["keyword"] for group in groups]},
        "safe_base_totals": sums(frame, NATURAL_SAFE),
        "safe_base_note": "仅该完整商品词表的曝光/点击次数合计，不是整店人数或纯自然流量；不跨词给成交总量",
        "by_keyword": groups,
        "negative_rows_preserved": negatives(frame, NATURAL_ADDITIVE),
        "not_summed_columns": sorted(set(frame.columns) - set(NATURAL_ADDITIVE) - {"__best_rank"}),
        "rank_unknown_rows": sum(value is None for value in ranks),
        "dash_keyword_rows": int(frame["keyword"].eq("-").sum()),
        "all_rows_partitioned_and_base_totals_reconciled": True,
    }


def prepare_modes(frame, warnings):
    has_mode, has_source = "actual_mode" in frame, "actual_mode_source" in frame
    if has_mode != has_source:
        raise InputError("required_columns", "可选实际模式必须同时带 actual_mode 与 actual_mode_source；不能按名称冒充实证")
    if not has_mode:
        frame["actual_mode"], frame["actual_mode_source"] = UNKNOWN_MODE, UNKNOWN_SOURCE
        warnings.append({"code": "actual_mode_unknown", "message": "未提供实际模式材料；按计划分别保留基础量，不出成交 ROI/CVR，计划名不自动映射"})
        return
    require_text(frame, ["actual_mode", "actual_mode_source"], "paid")
    unknown_modes = {"-", "未知", "未提供实际模式", "unknown", "not_provided", "none", "null", "nan"}
    if frame["actual_mode"].map(lambda value: value.casefold() in unknown_modes).any():
        raise InputError("mode_unknown_placeholder", "未知模式不能用已提供材料的标签放行；请保留无模式输入或补真实材料")
    invalid = sorted(set(frame["actual_mode_source"]) - set(MODE_SOURCES))
    if invalid:
        raise InputError("mode_source", "模式来源不在明确证据枚举中；先核模式材料", observed=invalid)
    if frame["actual_mode_source"].eq("plan_name_inference").any():
        warnings.append({"code": "weak_mode_evidence", "message": "按计划名称推断仅弱证据，非后台确认；该组不计算成交 ROI/CVR"})


def paid_output(frame, start, end, warnings):
    require_text(frame, ["keyword", "search_term", "plan_name"], "paid")
    frame["plan_id"] = [id_text(value, "paid.plan_id") for value in frame["plan_id"]]
    validate_numbers(frame, PAID_ADDITIVE, "paid")
    prepare_modes(frame, warnings)
    grain = [key for key in PAID_GRAIN if key in frame.columns]
    check_grain(frame, grain, "paid")
    groups = []
    for (plan_id, mode, source), part in frame.groupby(["plan_id", "actual_mode", "actual_mode_source"], sort=True, dropna=False):
        base = sums(part, PAID_ADDITIVE)
        mode_supplied = source in VERIFIED_MODE_SOURCES
        groups.append({
            "plan_id": plan_id, "plan_names": sorted(part["plan_name"].unique().tolist()),
            "actual_mode": mode, "actual_mode_source": source,
            "mode_evidence": MODE_SOURCES.get(source, "unknown"),
            "rows": len(part), "coverage": coverage(part, start, end),
            "base_totals": base,
            "recomputed": {
                "ctr": ratio(base["clicks"], base["impressions"]),
                "observed_cpc": ratio(base["spend"], base["clicks"]),
                "direct_roi": ratio(base["direct_amount"], base["spend"]) if mode_supplied else None,
                "indirect_roi": ratio(base["indirect_amount"], base["spend"]) if mode_supplied else None,
                "direct_orders_per_click": ratio(base["direct_orders"], base["clicks"]) if mode_supplied else None,
            },
            "attribution_ratio_gate": "supplied_mode_material_check_still_required" if mode_supplied else "blocked_unverified_actual_mode",
            "keyword_unknown_rows": int(part["keyword"].eq("-").sum()),
            "non_search_attribution_rows": int(part["search_term"].eq("-").sum()),
            "negative_rows_preserved": negatives(part, PAID_ADDITIVE),
            "note": "仅本计划×所供模式×证据来源，不合并其他组；直接/间接分开，间接非本品成交；30天归因可能未成熟",
        })
    # Internal partition reconciliation does not publish or use cross-plan attribution totals or ROI.
    check_partition(frame, groups, PAID_ADDITIVE)
    for total, left, right in (("total_amount", "direct_amount", "indirect_amount"), ("total_orders", "direct_orders", "indirect_orders")):
        mismatch = sum(not math.isclose(float(a), float(b) + float(c), rel_tol=1e-9, abs_tol=1e-6)
                       for a, b, c in zip(frame[total], frame[left], frame[right]))
        if mismatch:
            warnings.append({"code": "attribution_components_mismatch", "column": total, "rows": mismatch,
                             "message": "来源总列与直接+间接不一致，保留原值，先核口径；不重写成看似对齐"})
    return {
        "coverage": coverage(frame, start, end),
        "dimensions": {
            "shops": sorted(frame["shop"].unique().tolist()),
            "follow_skus": sorted(frame["follow_sku_id"].unique().tolist()),
            "smart_skus": sorted(frame["smart_sku_id"].dropna().unique().tolist()),
            "keyword_values": sorted(frame["keyword"].unique().tolist()),
            "search_term_count_including_dash": int(frame["search_term"].nunique()),
            "keyword_unknown_rows": int(frame["keyword"].eq("-").sum()),
            "non_search_attribution_rows": int(frame["search_term"].eq("-").sum()),
            "plan_ids": sorted(frame["plan_id"].unique().tolist()),
            "plan_mode_group_count": len(groups),
        },
        "safe_base_totals": sums(frame, PAID_SAFE),
        "safe_base_note": "仅同份完整付费明细的曝光/点击次数和花费合计，非跨来源合计；不输出跨计划成交总量或 ROI",
        "by_plan_mode": groups,
        "negative_rows_preserved": negatives(frame, PAID_ADDITIVE),
        "not_summed_columns": sorted(set(frame.columns) - set(PAID_ADDITIVE)),
        "all_rows_partitioned_and_base_totals_reconciled": True,
    }


def run(args):
    start, end, window_source = window(args.date_from, args.date_to)
    if not args.shop or args.shop.strip() != args.shop:
        raise InputError("arguments", "--shop 必须为一家店的完整名称")
    sku = id_text(args.sku, "--sku")
    if not re.fullmatch(r"\d+", sku):
        raise InputError("arguments", "--sku 必须是单个数字 SKU，不接受逗号列表")
    natural_path, paid_path = Path(args.natural).resolve(), Path(args.paid).resolve()
    if natural_path == paid_path:
        raise InputError("same_input", "自然商品词与付费明细不能使用同一个文件")
    natural = read_frame(natural_path, "natural", NATURAL_REQUIRED)
    paid = read_frame(paid_path, "paid", PAID_REQUIRED)
    warnings = []
    scope(natural, "natural", args.shop, sku, ["sku"], start, end, warnings)
    scope(paid, "paid", args.shop, sku, ["follow_sku_id", "smart_sku_id"], start, end, warnings)
    natural_result = natural_output(natural, start, end)
    paid_result = paid_output(paid, start, end, warnings)
    for label, result in (("natural", natural_result), ("paid", paid_result)):
        if result["coverage"]["missing_days"]:
            warnings.append({"code": "observed_days_missing", "dataset": label,
                             "missing_days": result["coverage"]["missing_days"],
                             "message": "区间保持原请求；缺日可能未导入或无榜单记录，不补零、不悄然前移"})
    return {
        "schema_version": "1.0", "ok": True,
        "status": "validated_with_warnings" if warnings else "validated",
        "scope": {"shop": args.shop, "sku": sku, "date_from": start.isoformat(), "date_to": end.isoformat(),
                  "window_source": window_source, "timezone_for_default": "Asia/Shanghai"},
        "files": {"natural": str(natural_path), "paid": str(paid_path)},
        "natural": natural_result, "paid": paid_result, "warnings": warnings,
        "limits": [
            "本脚本只检验所供文件范围、结构和统计，不证明用户权限或系统导出全量；导出权限与行数须另核。",
            "本脚本未访问后台，不验证 SKU 属性、网店 SKU 唯一映射、模式材料真伪、价格、bid、预算或保本 ROI。",
            "所有缺失比率为 null，不是 0；比率分母必须大于 0。成交归因可能未满30天。",
            "商品词下自然排名不代表纯自然流量；两张表不同盘，禁止相减、并表求总或跨模式算成交 ROI。",
            "按名称推断或未知实际模式时，付费成交 ROI/CVR 被阻断；核验模式后方可补充相应字段重跑。",
        ],
    }


def main():
    parser = JSONArgumentParser(description=__doc__)
    parser.add_argument("--natural", required=True, help="完整商品词排名 JSON/CSV")
    parser.add_argument("--paid", required=True, help="完整付费搜索词 JSON/CSV")
    parser.add_argument("--sku", required=True, help="单一京东 SKU")
    parser.add_argument("--shop", required=True, help="单一店铺完整名，精确比较")
    parser.add_argument("--date-from", help="YYYY-MM-DD；须与 --date-to 成对")
    parser.add_argument("--date-to", help="YYYY-MM-DD；均不传时取北京时间昨日止7天")
    try:
        result = run(parser.parse_args())
    except InputError as exc:
        emit({"ok": False, "error": {"code": exc.code, "message": exc.message, **exc.details}})
        return 2
    except Exception as exc:
        emit({"ok": False, "error": {"code": "unexpected_error", "message": f"校验中止：{type(exc).__name__}；不得继续出报告"}})
        return 3
    emit(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
