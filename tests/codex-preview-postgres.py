"""Run with the backend venv and PG_BIN pointing at a PostgreSQL bin directory.

Exercise migrations and the real validation commit on a disposable Unix socket.
Only the outer domain lock, authorization and the converter response are simulated.
"""
import datetime
import importlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from unittest.mock import patch

import django
from django.apps import apps
from django.conf import settings
from django.db import connection, DatabaseError, transaction
from django.db.migrations.state import ProjectState
from django.utils import timezone

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))


def exercise(directory):
    from ai_assistant import codex_artifacts as files
    from ai_assistant.control_models import AiWriteAuthority
    from ai_assistant.pi_models import PiSession, PiOperation, PiFile, CodexArtifact, CodexPart, PiEvent

    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('data_directory'),current_setting('listen_addresses')")
        path, listen = cursor.fetchone()
        if Path(path).resolve() != directory.resolve() or listen:
            raise RuntimeError("Unexpected database environment")
        print("Isolated PostgreSQL", connection.pg_version)
        guards = (BACKEND / "ai_assistant/migrations/0003_runtime_fencing.py").read_text()
        for name in ("ai_runtime_write_fence", "ai_immutable_record_guard"):
            cursor.execute(re.search(r"CREATE FUNCTION " + name + r"\(\).*?END \$\$", guards, re.S).group())
    with connection.schema_editor() as editor:
        for model in (AiWriteAuthority, PiSession, PiOperation, PiFile, PiEvent):
            editor.create_model(model)
    state = ProjectState.from_apps(apps)
    for name in ("codexpart", "codexartifact"):
        state.remove_model("ai_assistant", name)
    for version in ("0094_codex_artifacts", "0095_codex_preview_metadata"):
        with connection.schema_editor() as editor:
            module = importlib.import_module("ai_assistant.migrations." + version)
            state = module.Migration(version, "ai_assistant").apply(state, editor)
        print(version, "applied")

    session = PiSession.objects.create(id="s", owner_email="test@example.invalid",
        client_request_id="c", request_digest="0"*64, actor_role="analyst")
    cases = [("xlsx", 3), ("docx", 2), ("html", None), ("html", "report"), ("pdf", 1), ("pptx", 1)]
    with patch.object(files, "mutation", transaction.atomic), patch.object(files, "_can_validate", return_value=True):
        for i, (ext, count) in enumerate(cases):
            item = CodexArtifact.objects.create(id="codex-art-" + str(i), session=session,
                owner_email=session.owner_email, client_request_id="q"+str(i), request_digest="1"*64,
                generation=1, scope_json="null", file_name="demo."+ext, mime_type=files.MIME[ext],
                size_bytes=50, sha256="2"*64, direction="output", validation_status="processing",
                preview_token="lease", preview_status="pending",
                preview_lease_until=timezone.now() + datetime.timedelta(minutes=4))
            mime, body = {"xlsx": ("application/json", b'{"sheets":[]}'),
                          "docx": ("application/pdf", b"%PDF-test"),
                          "pptx": ("application/pdf", b"%PDF-test")}.get(ext, ("", None))
            saved = files.finish_validation(item.pk, "lease", valid=True, preview=body, mime=mime,
                                             reason="", count=count)
            item.refresh_from_db()
            assert saved and item.validation_status == "passed" and item.manifest_json == "{}"
            if body:
                assert item.preview_status == "ready"
                assert bytes(CodexPart.objects.get(artifact=item, purpose="preview").payload) == body
            meta = files.file_record(item)["manifest"]
            if count == "report":
                assert meta["reportTemplate"] is True
            elif count:
                assert meta["previewCount"] == count
            try:
                with transaction.atomic():
                    CodexArtifact.objects.filter(pk=item.pk).update(manifest_json='{"changed":true}')
            except DatabaseError as error:
                assert "ai_immutable_identity" in str(error)
            else:
                raise AssertionError("Original manifest was mutable")
            print(ext, count, "saved, immutable guard intact")


def main(run_checks=exercise):
    if not __debug__:
        raise RuntimeError("Run without -O")
    pg_bin = Path(os.environ["PG_BIN"]).resolve()
    with tempfile.TemporaryDirectory(prefix="codex-pg-", dir="/tmp") as work:
        cluster = Path(work) / "db"
        def run(command, *args):
            subprocess.run([pg_bin / command, *args], check=True, stdout=subprocess.DEVNULL,
                           env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, timeout=45)
        run("initdb", "-D", cluster, "--no-locale", "-E", "UTF8", "-U", "cx_test",
            "--auth-local=trust", "--auth-host=reject")
        try:
            run("pg_ctl", "-D", cluster, "-l", Path(work)/"test.log", "-o",
                f"-h '' -k {work} -p 58169 -F", "-w", "start")
            db = {"ENGINE": "django.db.backends.postgresql", "NAME": "postgres",
                  "HOST": work, "PORT": "58169", "USER": "cx_test"}
            settings.configure(INSTALLED_APPS=["ai_assistant"], DATABASES={"default": db},
                               USE_TZ=True, DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
                               DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test", SECRET_KEY="isolated")
            django.setup()
            try:
                run_checks(cluster)
            finally:
                connection.close()
        finally:
            if (cluster / "postmaster.pid").exists():
                run("pg_ctl", "-D", cluster, "-w", "-m", "fast", "stop")


if __name__ == "__main__":
    main()
