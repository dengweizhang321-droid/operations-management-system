"""Run the 30-case golden business caliber regression benchmark.

Default mode is ``offline`` (zero API cost, millisecond runtime, verifies code
and specification invariants). Paid live model evaluation requires explicitly
passing ``--mode live --model-id <id> --confirm-paid``.
"""
from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from ai_assistant.caliber_eval import engine


class Command(BaseCommand):
    help = "运行 30 题核心业务口径金标自检（默认零付费 offline 契约层，可选显式 live 模型实测）。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--mode",
            choices=["offline", "live"],
            default="offline",
            help="offline=零付费代码与口径不变量自检（默认）；live=调用指定系统模型按冻结输入评分。",
        )
        parser.add_argument(
            "--domain",
            action="append",
            dest="domains",
            help="按业务域过滤（可重复传参）：sales_margin / subdivision_combo / inventory_replenishment / netshop_promotion / market_ranking / freshness_governance。",
        )
        parser.add_argument("--model-id", default="", help="live 模式下指定 AiModels.id。")
        parser.add_argument(
            "--confirm-paid",
            action="store_true",
            help="live 模式必须显式确认产生模型 API 费用，防止误触付费请求。",
        )
        parser.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 输出完整评测报告。")

    def handle(self, *args, **options):
        mode = options["mode"]
        domains = options.get("domains") or None
        if mode == "offline":
            report = engine.run_offline(domains=domains)
        else:
            if not options.get("confirm_paid"):
                raise CommandError("live 模式会真实调用付费模型，必须同时显式传入 --confirm-paid 与 --model-id。")
            model_id = (options.get("model_id") or "").strip()
            if not model_id:
                raise CommandError("live 模式必须提供 --model-id。")
            report = self._run_live(model_id=model_id, domains=domains)

        if options.get("as_json"):
            self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            self.stdout.write(
                f"[{report['mode']}] {report['version']} ({report['casesSha256'][:12]}): "
                f"{report['passed']}/{report['total']} passed, {report['failed']} failed"
            )
            for item in report["results"]:
                mark = "PASS" if item["passed"] else "FAIL"
                self.stdout.write(f"  [{mark}] {item['id']} ({item['domain']}): {item['detail']}")
        if not report["ok"]:
            raise CommandError(f"业务口径金标自检未全部通过：{report['failed']} 项失败")

    def _run_live(self, *, model_id: str, domains: list[str] | None) -> dict:
        from ai_assistant import models as m, provider
        from ai_assistant.configuration import endpoint

        model_row = m.AiModels.objects.filter(id=model_id, enabled=True).first()
        if model_row is None:
            raise CommandError(f"未找到已启用的模型：{model_id}")
        selected = engine.select_cases(domains)
        results = []
        passed = 0
        system_prompt = (
            "你是智能管理系统业务口径核验助手。仅根据题目给出的事实与系统业务口径计算，"
            "严格返回一个 JSON 对象，只包含题目要求的字段名与精确数值/布尔值/字符串，不要输出多余解释。"
        )
        for case in selected:
            user_text = f"题目：{case['question']}\n输入数据：{json.dumps(case['frozen_input'], ensure_ascii=False)}"
            reply = provider.complete(
                endpoint(model_row),
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_text},
                ],
                tools=[],
                timeout=30,
            )
            text = reply.get("text", "") if isinstance(reply, dict) else str(reply)
            ok, detail = engine.evaluate_answer(case, text)
            if ok:
                passed += 1
            results.append({
                "id": case["id"],
                "domain": case["domain"],
                "title": case["title"],
                "passed": ok,
                "detail": detail,
            })
        return {
            "mode": "live",
            "modelId": model_id,
            "version": engine.CALIBER_VERSION,
            "casesSha256": engine.cases_sha256(),
            "total": len(selected),
            "passed": passed,
            "failed": len(selected) - passed,
            "ok": passed == len(selected),
            "results": results,
        }
