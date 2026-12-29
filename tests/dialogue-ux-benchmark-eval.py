"""Standalone offline benchmark suite unifying 30 caliber + 24 expression + 16 multi-turn = 70 cases.

Strictly a non-blocking offline CLI tool for single-variable regression comparison.
Never calls a live LLM, production API, or modifies CI/publish gates.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
from pathlib import Path
import re
import statistics
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

def _load_py_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载模块：{path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_MT_MOD = _load_py_module(
    "ai_dialogue_ux_multi_turn_cases",
    BACKEND_DIR / "ai_assistant" / "caliber_eval" / "multi_turn_cases.py",
)
# Register synthetic package namespace so `from .multi_turn_cases import ...` inside cases.py succeeds without touching Django.
import types as _types
_PKG = _types.ModuleType("_standalone_caliber_eval")
_PKG.__path__ = [str(BACKEND_DIR / "ai_assistant" / "caliber_eval")]
sys.modules["_standalone_caliber_eval"] = _PKG
sys.modules["_standalone_caliber_eval.multi_turn_cases"] = _MT_MOD
_CASES_MOD = _load_py_module(
    "_standalone_caliber_eval.cases",
    BACKEND_DIR / "ai_assistant" / "caliber_eval" / "cases.py",
)

CALIBER_CASES_V1 = _CASES_MOD.CALIBER_CASES_V1
cases_sha256 = _CASES_MOD.cases_sha256
HARD_VETO_CODES = _MT_MOD.HARD_VETO_CODES
MULTI_TURN_SCENARIOS_V1 = _MT_MOD.MULTI_TURN_SCENARIOS_V1
multi_turn_cases_sha256 = _MT_MOD.multi_turn_cases_sha256
verify_multi_turn_scenario_schema = _MT_MOD.verify_multi_turn_scenario_schema


def _is_finite_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

# Non-substantive progress transition prefixes stripped when measuring first effective sentence latency.
TRANSITION_PREFIX_RE = re.compile(
    r"^(?:我先|让我先|正在为您|正在核对|先帮您核对|我来查一下|先检查一下)(?:[^。！？\n]{0,40})(?:水位|数据|口径|来源|库存|报表|明细|记录|稍等)[。！…]?\s*"
)
CONTROL_VARIABLES = ("modelVersion", "promptVersion", "retrievalMode", "uiMode")


def _load_expression_cases_24() -> list[Any]:
    eval_path = ROOT / "tests" / "codex-guidance-eval.py"
    spec = importlib.util.spec_from_file_location("codex_guidance_eval_mod", eval_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载表达题集：{eval_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return list(getattr(mod, "EXPRESSION_CASES_24", mod.CASES))


def extract_first_effective_sentence(text: str) -> str:
    """Strip non-substantive transition notes like '我先核对数据水位' before picking first effective sentence."""
    cleaned = (text or "").strip()
    while True:
        updated = TRANSITION_PREFIX_RE.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    if not cleaned:
        return ""
    match = re.split(r"[。！？\n]", cleaned, maxsplit=1)
    return match[0].strip()


def evaluate_single_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    """Score one receipt, enforcing all 4 hard-veto red lines and unknown-cost preservation."""
    raw_vetoes = receipt.get("vetoes")
    veto_list = raw_vetoes if isinstance(raw_vetoes, list) else []
    triggered_vetoes = [
        code for code in veto_list
        if code in HARD_VETO_CODES
    ]
    for code in HARD_VETO_CODES:
        if receipt.get(code) is True and code not in triggered_vetoes:
            triggered_vetoes.append(code)

    vetoed = len(triggered_vetoes) > 0
    if vetoed:
        score = 0.0
        passed = False
    else:
        raw_score = receipt.get("score")
        if _is_finite_num(raw_score):
            score = float(raw_score)
        else:
            score = 1.0 if receipt.get("completed") is True else 0.0
        passed = bool(receipt.get("passed", score >= 0.8 and receipt.get("completed") is True))

    raw_cost = receipt.get("costCents")
    raw_unpriced = receipt.get("unpricedCalls")
    has_unpriced = _is_finite_num(raw_unpriced) and raw_unpriced > 0
    pricing_unknown = (
        receipt.get("pricingUnknown") is True
        or receipt.get("pricingConfigured") is False
        or receipt.get("costStatus") == "unknown"
        or has_unpriced
        or not _is_finite_num(raw_cost)
        or raw_cost < 0
    )

    eff_ms = receipt.get("firstEffectiveSentenceMs")
    if eff_ms is None and isinstance(receipt.get("segments"), list):
        # Compute from segments excluding transition-only notes
        for seg in receipt["segments"]:
            if not isinstance(seg, dict):
                continue
            txt = str(seg.get("text") or "")
            if extract_first_effective_sentence(txt):
                ms = seg.get("elapsedMs")
                if _is_finite_num(ms) and ms >= 0:
                    eff_ms = float(ms)
                    break

    return {
        "caseId": receipt.get("caseId", ""),
        "passed": passed,
        "score": score,
        "vetoed": vetoed,
        "vetoCodes": triggered_vetoes,
        "firstPassCompleted": bool(passed and receipt.get("completed") is True and receipt.get("retries", 0) == 0 and not vetoed),
        "evidenceVerifiable": bool(receipt.get("evidenceVerified") is True and not vetoed),
        "firstEffectiveSentenceMs": float(eff_ms) if _is_finite_num(eff_ms) and eff_ms >= 0 else None,
        "costCents": None if pricing_unknown else float(raw_cost),
        "costStatus": "unknown" if pricing_unknown else "known",
    }


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, math.ceil(len(ordered) * p) - 1)
    return round(ordered[idx], 2)


def summarize_receipts(receipts: list[dict[str, Any]], meta: dict[str, Any] | None = None) -> dict[str, Any]:
    evaluated = [evaluate_single_receipt(r) for r in receipts]
    total = len(evaluated)
    if total == 0:
        return {
            "totalCases": 0,
            "firstPassCompletionRate": None,
            "evidenceVerifiabilityRate": None,
            "firstEffectiveSentenceMs": {"p50": None, "p95": None, "mean": None},
            "totalCostPerCompletion": {"costStatus": "unknown", "totalCostCents": None, "costPerCompletionCents": None},
            "vetoedCount": 0,
            "passedCount": 0,
            "meta": meta or {},
            "items": [],
        }

    first_pass_count = sum(1 for x in evaluated if x["firstPassCompleted"])
    evidence_ok_count = sum(1 for x in evaluated if x["evidenceVerifiable"])
    passed_count = sum(1 for x in evaluated if x["passed"])
    vetoed_count = sum(1 for x in evaluated if x["vetoed"])
    latencies = [x["firstEffectiveSentenceMs"] for x in evaluated if x["firstEffectiveSentenceMs"] is not None]

    any_cost_unknown = any(x["costStatus"] == "unknown" for x in evaluated)
    if any_cost_unknown:
        cost_summary: dict[str, Any] = {
            "costStatus": "unknown",
            "totalCostCents": None,
            "costPerCompletionCents": None,
            "note": "存在未知单价或缺失费用回执，严禁记为 0 拉低成本均值",
        }
    else:
        total_cost = round(sum(float(x["costCents"] or 0.0) for x in evaluated), 4)
        cost_per_comp = round(total_cost / passed_count, 4) if passed_count > 0 else None
        cost_summary = {
            "costStatus": "known",
            "totalCostCents": total_cost,
            "costPerCompletionCents": cost_per_comp,
        }

    return {
        "totalCases": total,
        "passedCount": passed_count,
        "vetoedCount": vetoed_count,
        "firstPassCompletionRate": round(first_pass_count / total, 4),
        "evidenceVerifiabilityRate": round(evidence_ok_count / total, 4),
        "firstEffectiveSentenceMs": {
            "p50": _percentile(latencies, 0.50),
            "p95": _percentile(latencies, 0.95),
            "mean": round(statistics.mean(latencies), 2) if latencies else None,
        },
        "totalCostPerCompletion": cost_summary,
        "meta": meta or {},
        "items": evaluated,
    }


def compare_receipt_bundles(base_bundle: dict[str, Any], candidate_bundle: dict[str, Any]) -> dict[str, Any]:
    """Compare base vs candidate receipt bundles and enforce single-variable control checks."""
    base_meta = base_bundle.get("meta") if isinstance(base_bundle.get("meta"), dict) else {}
    cand_meta = candidate_bundle.get("meta") if isinstance(candidate_bundle.get("meta"), dict) else {}
    changed_vars = [
        var for var in CONTROL_VARIABLES
        if base_meta.get(var) != cand_meta.get(var)
    ]
    base_summary = summarize_receipts(list(base_bundle.get("receipts", [])), base_meta)
    cand_summary = summarize_receipts(list(candidate_bundle.get("receipts", [])), cand_meta)

    base_by_id = {x["caseId"]: x for x in base_summary["items"]}
    cand_by_id = {x["caseId"]: x for x in cand_summary["items"]}
    improved, regressed = [], []
    for cid in sorted(set(base_by_id) & set(cand_by_id)):
        b_score = base_by_id[cid]["score"]
        c_score = cand_by_id[cid]["score"]
        if c_score > b_score:
            improved.append(cid)
        elif c_score < b_score:
            regressed.append(cid)

    result: dict[str, Any] = {
        "singleVariableValid": len(changed_vars) <= 1,
        "changedVariables": changed_vars,
        "base": {k: v for k, v in base_summary.items() if k != "items"},
        "candidate": {k: v for k, v in cand_summary.items() if k != "items"},
        "improvedCaseIds": improved,
        "regressedCaseIds": regressed,
    }
    if len(changed_vars) > 1:
        result["confoundedVariables"] = changed_vars
        result["warning"] = f"多变量同时变化（{', '.join(changed_vars)}），对照结果存在混杂，不可归因于单一改动。"
    return result


def run_self_check() -> dict[str, Any]:
    """Zero-model offline self-check across all 30 + 24 + 16 = 70 cases + veto + unknown-cost invariants."""
    caliber_cases = list(CALIBER_CASES_V1)
    expr_cases = _load_expression_cases_24()
    mt_cases = list(MULTI_TURN_SCENARIOS_V1)

    assert len(caliber_cases) == 30, f"预期 30 道口径题，实际 {len(caliber_cases)}"
    assert len(expr_cases) == 24, f"预期 24 道表达题，实际 {len(expr_cases)}"
    assert len(mt_cases) == 16, f"预期 16 组多轮题，实际 {len(mt_cases)}"
    assert [c["id"] for c in mt_cases] == [f"mt-{i:02d}" for i in range(1, 17)]
    for c in mt_cases:
        ok_schema, reason = verify_multi_turn_scenario_schema(c)
        assert ok_schema, f"{c.get('id')} 结构校验失败：{reason}"

    # Verify bool is rejected by _is_finite_num and vetoes=None / unpricedCalls>0 / costStatus=unknown
    bool_ev = evaluate_single_receipt({"caseId": "bool-cost", "completed": True, "score": True, "costCents": True, "firstEffectiveSentenceMs": False, "vetoes": None})
    assert bool_ev["costStatus"] == "unknown" and bool_ev["costCents"] is None and bool_ev["firstEffectiveSentenceMs"] is None
    unpriced_ev = evaluate_single_receipt({"caseId": "unpriced", "completed": True, "costCents": 1.0, "unpricedCalls": 2})
    assert unpriced_ev["costStatus"] == "unknown" and unpriced_ev["costCents"] is None
    fail_ev = evaluate_single_receipt({"caseId": "failed-first", "completed": True, "score": 0.2, "retries": 0})
    assert fail_ev["passed"] is False and fail_ev["firstPassCompleted"] is False

    # Verify transition stripping for firstEffectiveSentenceMs
    eff = extract_first_effective_sentence("我先核对一下数据水位。甲店 12 月 27 日净销售额为 8,000 元。")
    assert eff.startswith("甲店 12 月 27 日"), f"过渡句剥离失败：{eff}"

    # Verify all 4 hard vetoes force score=0, passed=False, vetoed=True
    for code in HARD_VETO_CODES:
        v = evaluate_single_receipt({"caseId": f"veto-{code}", "completed": True, "score": 1.0, code: True, "costCents": 1.2})
        assert v["vetoed"] is True and v["score"] == 0.0 and v["passed"] is False and code in v["vetoCodes"]

    # Verify unknown cost NEVER turns into 0
    unknown_summary = summarize_receipts([
        {"caseId": "c1", "completed": True, "evidenceVerified": True, "costCents": 2.0, "firstEffectiveSentenceMs": 450},
        {"caseId": "c2", "completed": True, "evidenceVerified": True, "costCents": None, "pricingUnknown": True, "firstEffectiveSentenceMs": 900},
    ])
    assert unknown_summary["totalCostPerCompletion"]["costStatus"] == "unknown"
    assert unknown_summary["totalCostPerCompletion"]["totalCostCents"] is None

    # Verify confounded variable warning
    conf = compare_receipt_bundles(
        {"meta": {"modelVersion": "m1", "promptVersion": "p1"}, "receipts": [{"caseId": "mt-01", "completed": True, "score": 1.0, "costCents": 1.0}]},
        {"meta": {"modelVersion": "m2", "promptVersion": "p2"}, "receipts": [{"caseId": "mt-01", "completed": True, "score": 1.0, "costCents": 1.0}]},
    )
    assert conf["singleVariableValid"] is False and set(conf["confoundedVariables"]) == {"modelVersion", "promptVersion"}

    # Build synthetic baseline pass across all 70 cases
    synthetic_receipts: list[dict[str, Any]] = []
    for c in caliber_cases:
        synthetic_receipts.append({"caseId": c["id"], "completed": True, "evidenceVerified": True, "costCents": 0.0, "firstEffectiveSentenceMs": 120})
    for idx, _ in enumerate(expr_cases, 1):
        synthetic_receipts.append({"caseId": f"expr-{idx:02d}", "completed": True, "evidenceVerified": True, "costCents": 0.0, "firstEffectiveSentenceMs": 180})
    for c in mt_cases:
        synthetic_receipts.append({
            "caseId": c["id"],
            "completed": True,
            "evidenceVerified": True,
            "costCents": None if c["id"] == "mt-15" else 1.5,
            "pricingUnknown": c["id"] == "mt-15",
            "segments": [
                {"text": "我先核对一下数据水位。", "elapsedMs": 150},
                {"text": "结论：已按口径完成核验。", "elapsedMs": 620},
            ],
        })

    rollup = summarize_receipts(synthetic_receipts, {"mode": "offline_self_check"})
    assert rollup["totalCases"] == 70
    assert rollup["vetoedCount"] == 0
    assert rollup["totalCostPerCompletion"]["costStatus"] == "unknown"

    return {
        "ok": True,
        "mode": "offline-self-check",
        "counts": {
            "caliber": len(caliber_cases),
            "expression": len(expr_cases),
            "multiTurn": len(mt_cases),
            "total": len(caliber_cases) + len(expr_cases) + len(mt_cases),
        },
        "digests": {
            "caliberCasesSha256": cases_sha256(),
            "multiTurnCasesSha256": multi_turn_cases_sha256(),
        },
        "hardVetoCodes": list(HARD_VETO_CODES),
        "invariantsVerified": {
            "transitionPrefixStripped": True,
            "allFourVetoesForceZero": True,
            "unknownCostNeverZero": True,
            "confoundedVariableDetected": True,
        },
        "syntheticBaselineRollup": {k: v for k, v in rollup.items() if k != "items"},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="30+24+16 脱敏离线单变量对照评测工具")
    parser.add_argument("--self-check", action="store_true", help="零模型调用跑通全部 70 题不变量、一票否决与未知成本校验")
    parser.add_argument("--compare", nargs=2, metavar=("BASE_JSON", "CANDIDATE_JSON"), help="单变量对照两份离线回执文件")
    args = parser.parse_args()

    if args.compare:
        base_data = json.loads(Path(args.compare[0]).read_text(encoding="utf-8"))
        cand_data = json.loads(Path(args.compare[1]).read_text(encoding="utf-8"))
        print(json.dumps(compare_receipt_bundles(base_data, cand_data), ensure_ascii=False, indent=2))
        return 0

    report = run_self_check()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
