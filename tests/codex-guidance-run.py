"""One isolated Django gateway dispatch per synthetic job. Driven by codex-guidance-run.mjs."""
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def emit(**data):
    print(json.dumps(data, ensure_ascii=False, allow_nan=False), flush=True)


def mock_provider(collector, job):
    # Use real SSE parsing, public event persistence and live rendering. No ground truth.
    text = "离线回放 · " + job["fixture"]
    item = {"type": "message", "phase": "final_answer", "role": "assistant",
            "content": [{"type": "output_text", "text": text}]}
    for event in [
        {"type": "response.output_item.added", "output_index": 0, "item": {**item, "content": []}},
        {"type": "response.output_text.delta", "output_index": 0, "delta": text},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": {"id": "fixture", "output": [item], "status": "completed"}},
    ]:
        collector.feed(("data: " + json.dumps(event) + "\n\n").encode())
    return collector.finish()


def run():
    live = sys.argv[1:] == ["--live"]
    if not live and sys.argv[1:]:
        raise ValueError("invalid mode")
    if live and os.environ.get("TERUISI_GUIDANCE_EVAL_APPROVED_CALLS") != "96":
        raise RuntimeError("explicit live budget required")
    db = Path.home() / "fixture.sqlite"
    if db.exists() or os.environ.get("TERUISI_DJANGO_DATABASE_URL") or not db.parent.name.startswith("guidance-eval-"):
        raise RuntimeError("fresh isolated database required")
    api_key = os.environ.pop("TERUISI_GUIDANCE_EVAL_KEY", "")
    model = os.environ.get("TERUISI_GUIDANCE_EVAL_MODEL", "fixture")
    if live and (not api_key or not re.fullmatch(r"[a-zA-Z0-9._-]{2,100}", model) or model == "fixture"):
        raise RuntimeError("dedicated evaluation key and model required")
    os.environ.update(TERUISI_DJANGO_SQLITE_PATH=str(db), TERUISI_DJANGO_ENVIRONMENT="test",
                      TERUISI_DJANGO_PROCESS_ROLE="development")
    from teruisi_backend.wsgi import application  # noqa: F401
    from django.core.management import call_command
    from django.db import connection, transaction
    from ai_assistant import codex_guidance as rules, pi_gateway, pi_service, transport
    from ai_assistant.model_capabilities import validate_pricing
    from ai_assistant.pi_models import PiDispatch
    from ai_assistant.test_pi_codex import CodexModelRelayTests
    from ai_assistant.policy import canonical, digest
    if connection.vendor != "sqlite" or Path(connection.settings_dict["NAME"]) != db:
        raise RuntimeError("isolated SQLite required")
    pricing = validate_pricing(json.loads(os.environ["TERUISI_GUIDANCE_EVAL_PRICING"])) if live else None
    if live and (not pricing or min(pricing["inputPerMillion"], pricing["outputPerMillion"]) <= 0):
        raise RuntimeError("CNY prices required")
    for domain in ("access_control", "ai_assistant"):
        call_command("migrate", domain, interactive=False, verbosity=0)
    spec = runpy.run_path(str(ROOT / "tests/codex-guidance-eval.py"))
    jobs = spec["replay"]()
    harness = CodexModelRelayTests()
    harness.setUp()
    try:
        harness.responses_model()
        settings = {"openaiApiMode": "responses"}
        if pricing:
            settings["pricing"] = pricing
        harness.model.model_name = model
        harness.model.generation_options_json = canonical(settings)
        harness.model.save(update_fields=["model_name", "generation_options_json"])
        admin = harness.user("pilot@example.invalid", "admin", None)
        cfg = dict(rules.STARTER, audience="all")
        rules.save(admin, dict(action="draft", expectedVersion=0, requestId="draft", config=cfg))
        event, provider = pi_service.event, transport.bounded_sse
        emit(ready=True, count=len(jobs))
        for job in jobs:
            emit(job=job["id"])
            if sys.stdin.readline().strip() != job["id"]:
                raise RuntimeError("out of sequence")
            candidate = job["id"].endswith("candidate")
            record = dict(id=job["id"], requestHash=job["requestHash"], group=job["group"],
                          mode="model-only" if live else "mock", modelVersion=model,
                          settingsHash=digest([settings, 2048]), toolSnapshot="synthetic-v1/no-tools",
                          guidanceVersion=2 if candidate else 0, answer="", completed=False,
                          inputTokens=None, outputTokens=None, costCents=None, providerCalls=0)
            fragments = []
            first_text = False

            def observe(session, kind, data, *args, **kwargs):
                nonlocal first_text
                row = event(session, kind, data, *args, **kwargs)
                if kind == "provider_text_delta":
                    fragments.append(data["text"])
                    if not first_text and data["text"].strip():
                        emit(delta={**data, "offset":0, "text":"".join(fragments)})
                        first_text = True
                return row

            def send(url, body, headers, *, timeout, collector):
                if (url != "https://api.openai.com/v1/responses" or body.get("tools") or body.get("store") is not False
                        or body.get("model") != model or record.get("wireHash")):
                    raise RuntimeError("unexpected dispatch")
                record.update(wireHash=digest(body), instructionsHash=digest(body["instructions"]))
                if record["instructionsHash"] != job["instructionsHash"]:
                    raise RuntimeError("unexpected instructions")
                if not live:
                    return mock_provider(collector, job)
                record["providerCalls"] = 1
                return provider(url, body, {"Authorization": "Bearer " + api_key},
                                timeout=min(120, timeout), collector=collector)

            with transaction.atomic():
                if candidate:
                    rules.save(admin, dict(action="activate", expectedVersion=1, requestId="activate", version=1))
                op, token = harness.running(session_id=harness.session(engine="codex"), message=job["question"])
                body = spec["prompt"](job["question"], job["fixture"])
                with patch("ai_assistant.secrets.decrypt", return_value="fixture"), patch.object(
                        transport, "bounded_sse", send), patch.object(pi_service, "event", observe):
                    try:
                        result = pi_gateway.execute(harness.codex_request(op, token, body=body), secrets.token_hex(16))
                    except Exception as exc:
                        record["failureReason"] = type(exc).__name__
                        result = {}
                events = result.get("events", [])
                last = events[-1]["event"] if events else "no_terminal"
                if result.get("status") == 200:
                    dispatch = PiDispatch.objects.get(operation=op, kind="codex_model")
                    usage = json.loads(dispatch.usage_json)
                    trace = usage.get("codexGuidance", {})
                    if trace.get("version", 0) != record["guidanceVersion"]:
                        raise RuntimeError("unexpected rule binding")
                    record.update(inputTokens=usage.get("input_tokens"), outputTokens=usage.get("output_tokens"),
                                  costCents=usage.get("costExactCents") if usage.get("input_tokens") else None,
                                  guidanceHash=trace.get("sha256"))
                    response = events[-1]["data"].get("response", {}) if events else {}
                    if live and response.get("model"):
                        record["modelVersion"] = response["model"]
                    output = [i for i in response.get("output", []) if i.get("type") == "message"]
                    finals = [i for i in output if i.get("phase") in (None, "final_answer")]
                    answer = "\n".join(c["text"] for i in finals for c in i.get("content", [])
                                       if c.get("type") == "output_text" and c.get("text"))
                    record["completed"] = last == "response.completed" and bool(answer.strip())
                    record["answer"] = answer or "".join(fragments)
                if not record["completed"]:
                    record.setdefault("failureReason", last if last != "response.completed" else "missing_final_answer")
                transaction.set_rollback(True)
            emit(receipt=record)
    finally:
        harness.doCleanups()


if __name__ == "__main__":
    run()
