"""Synthetic WSGI feed for codex-stream-replay.mjs. No live credentials or persistent state."""
import json
import os
from pathlib import Path
import sys
import threading
import time

from waitress import create_server

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "backend"))


def run():
    db = Path(os.environ["HOME"]) / "fixture.sqlite"
    if db.exists() or os.environ.get("TERUISI_DJANGO_DATABASE_URL"):
        raise RuntimeError("fresh_private_database_required")
    os.environ.update(TERUISI_DJANGO_SQLITE_PATH=str(db), TERUISI_DJANGO_ENVIRONMENT="test")
    from teruisi_backend.wsgi import application
    from django.core.management import call_command
    from django.db import connection
    from ai_assistant import tests, pi_service
    from ai_assistant.pi_models import PiSession, PiOperation
    from ai_assistant.policy import canonical, mutation

    if connection.vendor != "sqlite" or Path(connection.settings_dict["NAME"]) != db:
        raise RuntimeError("isolated_sqlite_required")
    for app in ("access_control", "ai_assistant"):
        call_command("migrate", app, interactive=False, verbosity=0)
    connection.cursor().execute("PRAGMA journal_mode=WAL")
    fixture = tests.AiDomainTests()
    fixture.setUp()
    fixture.model.generation_options_json = canonical({"openaiApiMode": "responses"})
    fixture.model.save(update_fields=["generation_options_json"])

    def session(i):
        sid = pi_service.create_session({"clientRequestId": f"test-{i}", "engine": "codex"},
                                        fixture.owner)["session"]["id"]
        op = pi_service.prompt(sid, {"clientRequestId": "p1", "message": "合成事件",
                                      "modelId": fixture.model.id}, fixture.owner)["operation"]["id"]
        return PiSession.objects.get(pk=sid), PiOperation.objects.get(pk=op)

    rows = [session(i) for i in range(9)]
    for index in (1, 2):
        pi_service.upload(rows[-1][0].pk, {"clientRequestId": f"file-{index}", "fileName": f"文档{index}.txt",
                                         "mimeType": "text/plain", "base64": "dGVzdA=="}, fixture.owner)
    server = create_server(application, host="127.0.0.1", port=0, threads=12)
    done = threading.Event()

    def serve():
        while not done.is_set():
            server.asyncore.loop(timeout=.05, count=1, map=server._map)

    thread = threading.Thread(target=serve)
    thread.start()
    print(json.dumps(dict(port=server.effective_port, model=fixture.model.id, target=rows[-1][1].pk, ids=[s.id for s, _ in rows],
                          principal=vars(fixture.owner))), flush=True)
    try:
        if sys.stdin.readline().strip() != "start":
            return
        offset = 0
        for idx in range(24):
            time.sleep(.164)
            kind = "provider_text_delta" if idx % 2 == 0 else "tool_end"
            text = f"样例【{idx}】"
            data = dict(index=idx, text=text)
            if kind == "provider_text_delta":
                data.update(messageId="msg-1", offset=offset)
                offset += len(text)
            else:
                data.update(toolCallId=f"t{idx}", name="system_tool", tool="get_data_freshness")
            with mutation():
                for row, op in rows[:8]:
                    pi_service.event(row, kind, data, op)
            print(json.dumps(dict(index=idx, t=time.time()*1000)), flush=True)
        time.sleep(.5)
        with mutation():
            for row, _ in rows[:8]:
                row.active_operation_id = ""
                row.save(update_fields=["active_operation_id"])
        sys.stdin.readline()
    finally:
        done.set()
        thread.join()
        server.task_dispatcher.shutdown()
        server.close()
        connection.close()


if __name__ == "__main__":
    run()
