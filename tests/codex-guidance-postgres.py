"""Use the disposable socket-only fixture from the file preview regression."""
from pathlib import Path
from importlib import import_module
import re
import runpy
from django.apps import apps
from django.db import connection, DatabaseError, transaction
from django.db.migrations.state import ProjectState

ROOT = Path(__file__).resolve().parents[1]


def exercise(directory):
    from ai_assistant import database_contract as contract, table_manifest as manifest
    from ai_assistant.models import CodexGuidanceRevision as Revision, CodexGuidanceRelease as Release
    from ai_assistant.control_models import AiWriteAuthority
    assert set(manifest.AI_TABLES) == set(contract.MODELS)
    with connection.cursor() as cur:
        cur.execute("SELECT current_setting('data_directory'),current_setting('listen_addresses')")
        path, listen = cur.fetchone()
        assert Path(path).resolve() == directory.resolve() and not listen
        guards = (ROOT / "backend/ai_assistant/migrations/0003_runtime_fencing.py").read_text()
        for name in ("ai_runtime_write_fence", "ai_immutable_record_guard"):
            cur.execute(re.search(r"CREATE FUNCTION " + name + r"\(\).*?END \$\$", guards, re.S).group())
        cur.execute("CREATE ROLE teruisi_ai_reader")
        cur.execute("CREATE ROLE teruisi_ai_writer")
    with connection.schema_editor() as editor:
        editor.create_model(AiWriteAuthority)
    state = ProjectState.from_apps(apps)
    for model in (Revision, Release):
        state.remove_model("ai_assistant", model._meta.model_name)
    with connection.schema_editor() as editor:
        mod = import_module("ai_assistant.migrations.0096_codex_guidance")
        mod.Migration("0096_codex_guidance", "ai_assistant").apply(state, editor)
    print("Isolated PostgreSQL", connection.pg_version, "0096 applied")
    Revision.objects.create(version=1, action="draft", config_json="{}", request_key="t", request_hash="0"*64,
                            config_hash="1"*64, created_by="demo@example.invalid")
    Release.objects.create(version=1, bindings_json="{}")
    for model in (Revision, Release):
        name = model._meta.db_table
        with connection.cursor() as cur:
            for role, expected in (("teruisi_ai_reader", {"SELECT"}), ("teruisi_ai_writer", {"SELECT", "INSERT"})):
                cur.execute("SELECT privilege_type FROM information_schema.role_table_grants WHERE table_name=%s AND grantee=%s",
                            [name, role])
                assert {r[0] for r in cur.fetchall()} == expected
            assert set(contract.WRITER_PRIVILEGES[name]) == {"SELECT", "INSERT"}
            for statement in ("UPDATE " + name + " SET version=9", "DELETE FROM " + name):
                try:
                    with transaction.atomic():
                        cur.execute(statement)
                except DatabaseError as error:
                    assert "ai_immutable_evidence" in str(error)
                else:
                    raise AssertionError("missing immutable guard")
        print(name, "grants and immutable guard OK")


if __name__ == "__main__":
    runpy.run_path(str(ROOT / "tests/codex-preview-postgres.py"))["main"](exercise)
