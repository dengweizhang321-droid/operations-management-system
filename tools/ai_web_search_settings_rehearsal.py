"""Synthetic PG17 165->166 AiWebSearchSettings proof. Never accepts production input.

Builds the exact verified165 structure in a private PostgreSQL 17 cluster (the verified163
parent through the real parent gates, then AiScheduleThinkingAndCsSwitch through its real
gate), executes ai_assistant 0093 through the real AiWebSearchSettings gate (apply_steps),
checks the real catalogue with the generation's own verifier in the owner-only state and
after the ACL grants, asserts the reader/writer privileges actually enforced by
PostgreSQL, and proves that a missing table, an excess grant and a replay are refused.
Executes the PG17 binaries under the runtime tree: run only with explicit approval, from a
source tree outside the production checkout.

    D:\\teruisi-runtime\\django-sales\\venv\\Scripts\\python.exe -B tools\\ai_web_search_settings_rehearsal.py
"""
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import sales_subdivision_edits_rehearsal as parent_rehearsal  # noqa: E402  (only its helpers; nothing runs on import)
import ops_query_index_rehearsal as root_rehearsal  # noqa: E402  (assert_isolated_source/assert_private_path only)

BIN = parent_rehearsal.BIN
DATABASE = "teruisi_ai_web_search_settings_rehearsal"
FIXTURE_USER = "ai166_fixture"
PORTS = range(55562, 55572)
RESULT = ROOT / "docs/cs-switch-dingtalk-thinking-20261209/ai166-rehearsal-result.json"
VERSION = "teruisi-ai-web-search-settings-pg-rehearsal-v1"
TEMP_PREFIX = "ai166-pg17-"
CHECKS = {
    "exact165-parent", "steps-applied-by-real-gate", "exact166-catalog-owner-only", "exact166-catalog-provisioned-acl",
    "old-rows-and-ACL-preserved", "new-table-empty", "reader-writer-privileges-enforced",
    "missing-table-rejected-and-rolled-back", "excess-grant-rejected", "committed166-not-replayed",
}
ROLES = parent_rehearsal.ROLES


class ExpectedRejection(Exception):
    """Only the expected catalogue mismatch may mark a negative probe passed."""


def assert_private_port(port):
    if port == 5432 or port not in PORTS:
        raise RuntimeError("Port is not in the synthetic rehearsal range")
    return port


def assert_private_identity(settings):
    """Hard-coded private identity; a wrong host, port, database or role never proceeds."""
    assert_private_port(int(settings["PORT"]))
    if settings["HOST"] != "127.0.0.1" or settings["NAME"] != DATABASE or settings["USER"] != FIXTURE_USER:
        raise RuntimeError("Private synthetic database identity differs")


def provision_acl(connection):
    """The same grant the ordinary Django start applies (ai_assistant.database_contract.provision)."""
    from ai_assistant.database_contract import provision
    with connection.cursor() as cursor:
        cursor.execute("RESET ROLE")
    provision(connection.connection, secrets.token_hex(32), secrets.token_hex(32))
    with connection.cursor() as cursor:
        cursor.execute("SET ROLE teruisi_sales_owner")


def refuses(callback, needle):
    """True only when the callback raises the catalogue ValueError that names the expected cause."""
    try:
        callback()
    except ValueError as error:
        if needle not in str(error):
            raise
        return True
    raise RuntimeError("Expected refusal was accepted: " + needle)


def enforce_privileges(connection):
    """What PostgreSQL itself enforces for the reader and writer roles, rolled back afterwards."""
    from django.db import transaction, DatabaseError
    results = {}

    def attempt(cursor, statement):
        cursor.execute("SAVEPOINT probe")
        try:
            cursor.execute(statement)
        except DatabaseError:
            cursor.execute("ROLLBACK TO SAVEPOINT probe")
            return False
        cursor.execute("RELEASE SAVEPOINT probe")
        return True

    insert = ("INSERT INTO ai_web_search_settings(id,provider,model_id,base_url,api_key_encrypted,api_key_suffix,"
              "version,updated_by,updated_at) VALUES (1,'',' ',' ',' ',' ',1,'x',now())")
    # ai_write_fence (0003_runtime_fencing) only matters for current_user='teruisi_ai_writer', and
    # requires a matching ai_write_authority row plus the teruisi.ai_epoch/teruisi.ai_cutover session
    # GUCs the real mutation() context manager sets for the writer process (backend/ai_assistant/policy.py).
    import uuid
    epoch, cutover = str(uuid.uuid4()), "ai166-rehearsal-fixture"
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("RESET ROLE")
            cursor.execute("INSERT INTO ai_write_authority(id,status,authority_epoch,cutover_id,migration_verify_run_id,activated_at) "
                "VALUES (1,'postgres',%s,%s,'ai166-rehearsal-fixture',now()) "
                "ON CONFLICT (id) DO UPDATE SET status='postgres',authority_epoch=%s,cutover_id=%s,"
                "migration_verify_run_id='ai166-rehearsal-fixture',activated_at=now()",
                [epoch, cutover, epoch, cutover])
            cursor.execute("SET LOCAL ROLE teruisi_ai_reader")
            results["reader"] = {
                "select": attempt(cursor, "SELECT 1 FROM ai_web_search_settings LIMIT 1"),
                "write": attempt(cursor, insert)}
            cursor.execute("RESET ROLE")
            cursor.execute("SELECT set_config('teruisi.ai_epoch',%s,true),set_config('teruisi.ai_cutover',%s,true)", [epoch, cutover])
            cursor.execute("SET LOCAL ROLE teruisi_ai_writer")
            results["writer"] = {
                "insert": attempt(cursor, insert),
                "update": attempt(cursor, "UPDATE ai_web_search_settings SET version=version+1"),
                "delete": attempt(cursor, "DELETE FROM ai_web_search_settings"),
                "truncate": attempt(cursor, "TRUNCATE ai_web_search_settings")}
            raise ExpectedRejection()
    except ExpectedRejection:
        pass
    if results != {
        "reader": {"select": False, "write": False},
        "writer": {"insert": True, "update": True, "delete": False, "truncate": False},
    }:
        raise RuntimeError("Reader/writer privileges differ from the reviewed contract: " + json.dumps(results))
    with connection.cursor() as cursor:
        cursor.execute("SET ROLE teruisi_sales_owner")
    return results


def child():
    import django
    django.setup()
    from django.db import connection, transaction
    import ai_web_search_settings_addition as gate
    import ai_web_search_settings_catalog as catalog
    from postgres_no_key_backup import verify_receipt_generation
    started = time.monotonic()
    assert_private_identity(connection.settings_dict)
    import sales_subdivision_edits_addition as sub_gate
    import sales_subdivision_edits_catalog as sub_catalog
    base162 = parent_rehearsal.build_parent162(connection)
    with connection.cursor() as cursor:
        before162 = sub_catalog.preservation(cursor)
    sub_gate.apply_steps(connection, base162, before162)
    with connection.cursor() as cursor:
        cursor.execute("RESET ROLE")
    parent_rehearsal.provision_acl(connection)
    from django.db.migrations.recorder import MigrationRecorder
    base163 = {".".join(node) for node in MigrationRecorder(connection).applied_migrations()}
    with connection.cursor() as cursor:
        cursor.execute("SET ROLE teruisi_sales_owner")
        if verify_receipt_generation(cursor) != 163 or len(base163) != 163:
            raise RuntimeError("Expected exact verified163 parent")
    import ai_schedule_thinking_cs_switch_addition as schedule_gate
    import ai_schedule_thinking_cs_switch_catalog as schedule_catalog
    import ai_schedule_thinking_cs_switch_rehearsal as schedule_rehearsal
    schedule_rehearsal.load_synthetic_schedules(connection)
    with connection.cursor() as cursor:
        before163 = schedule_catalog.preservation(cursor)
    schedule_gate.apply_steps(connection, base163, before163)
    with connection.cursor() as cursor:
        cursor.execute("RESET ROLE")
    schedule_rehearsal.provision_acl(connection)
    base165 = {".".join(node) for node in MigrationRecorder(connection).applied_migrations()}
    with connection.cursor() as cursor:
        cursor.execute("SET ROLE teruisi_sales_owner")
        if verify_receipt_generation(cursor) != 165 or len(base165) != 165:
            raise RuntimeError("Expected exact verified165 parent")
    checks = []
    with connection.cursor() as cursor:
        catalog.verify_catalog(cursor, installed=False)
        before = catalog.preservation(cursor)
    checks.append("exact165-parent")
    apply_started = time.monotonic()
    gate.apply_steps(connection, base165, before)
    apply_seconds = round(time.monotonic() - apply_started, 3)
    checks.append("steps-applied-by-real-gate")
    with connection.cursor() as cursor:
        if verify_receipt_generation(cursor, web_search_settings_permissions=False) != 166:
            raise RuntimeError("Expected exact166 after the step")
        catalog.verify_catalog(cursor, permissions=False)
        catalog.verify_catalog(cursor, permissions="either")
        refuses(lambda: catalog.verify_tables(cursor, permissions=True), "ACL differs")
    checks.append("exact166-catalog-owner-only")
    with connection.cursor() as cursor:
        catalog.verify_initial_values(cursor)
    checks.append("new-table-empty")
    with connection.cursor() as cursor:
        cursor.execute("RESET ROLE")
    provision_acl(connection)
    with connection.cursor() as cursor:
        if verify_receipt_generation(cursor) != 166:
            raise RuntimeError("Expected exact166 with the provisioned ACL")
        catalog.verify_catalog(cursor, permissions=True)
        catalog.verify_catalog(cursor, permissions="either")
        refuses(lambda: catalog.verify_tables(cursor, permissions=False), "ACL differs")
        cursor.execute("SELECT 1")
        if catalog.preservation(cursor) != before:
            raise RuntimeError("The step or the grants changed prior rows or ACL")
    checks += ["exact166-catalog-provisioned-acl", "old-rows-and-ACL-preserved"]
    enforce_privileges(connection)
    checks.append("reader-writer-privileges-enforced")

    def probe(statement, verifier):
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(statement)
                try:
                    verifier(cursor)
                except ValueError as error:
                    raise ExpectedRejection() from error
                raise RuntimeError("Deviation was accepted: " + statement)
        except ExpectedRejection:
            return True
    with connection.cursor() as cursor:
        cursor.execute("RESET ROLE")
    if probe("DROP TABLE public.ai_web_search_settings", lambda c: catalog.verify_catalog(c)):
        checks.append("missing-table-rejected-and-rolled-back")
    if probe("GRANT DELETE ON public.ai_web_search_settings TO teruisi_ai_writer",
              lambda c: catalog.verify_catalog(c)):
        checks.append("excess-grant-rejected")
    with connection.cursor() as cursor:
        cursor.execute("SET ROLE teruisi_sales_owner")
        catalog.verify_catalog(cursor)
    try:
        gate.apply_steps(connection, base165, before)
    except ValueError:
        checks.append("committed166-not-replayed")
    else:
        raise RuntimeError("Committed migration replay was accepted")
    if set(checks) != CHECKS:
        raise RuntimeError("PG rehearsal check set is incomplete: " + json.dumps(sorted(checks)))
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('server_version_num')::integer")
        server_version = cursor.fetchone()[0]
    directory = Path(os.environ["AI166_REHEARSAL_DIR"])
    (directory / "result.json").write_text(json.dumps({
        "version": VERSION, "status": "passed", "generations": [165, 166], "checks": sorted(checks),
        "productionTouched": False, "fullBackupOrRestorePerformed": False,
        "database": {"name": DATABASE, "user": FIXTURE_USER, "port": int(connection.settings_dict["PORT"]), "serverVersionNumber": server_version},
        "applyStepsSeconds": apply_seconds, "totalSeconds": round(time.monotonic() - started, 3),
        "migrationSha256": gate.common.digest(gate.common.migrations(ROOT)),
        "catalogSha256": gate.catalog_digest()}, indent=2), encoding="utf8")


def launch():
    root_rehearsal.assert_isolated_source()
    scratch = Path(tempfile.gettempdir()).resolve()  # the user's temp directory, never inside the worktree or runtime tree
    root_rehearsal.assert_private_path(scratch)
    directory = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=scratch))
    root_rehearsal.assert_private_path(directory)
    port = None
    for candidate in PORTS:
        try:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", candidate))
            port = candidate
            break
        except OSError:
            pass
    if port is None:
        raise RuntimeError("No isolated port")
    assert_private_port(port)
    password = secrets.token_hex(32)
    pwfile = directory / "password"
    pwfile.write_text(password, encoding="ascii")
    env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA", "USERPROFILE"}}
    env.update(PGHOST="127.0.0.1", PGPORT=str(port), PGUSER=FIXTURE_USER, PGPASSWORD=password,
        PGDATABASE=DATABASE, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", DJANGO_SETTINGS_MODULE="teruisi_backend.settings",
        PYTHONPYCACHEPREFIX=str(directory / "isolated-empty-bytecode-cache"),
        TERUISI_DJANGO_DATABASE_URL=f"postgresql://{FIXTURE_USER}:{password}@127.0.0.1:{port}/{DATABASE}",
        TERUISI_DJANGO_PROCESS_ROLE="development", TERUISI_DJANGO_ENVIRONMENT="test",
        TERUISI_DJANGO_INTERNAL_SECRET=secrets.token_hex(32), DJANGO_SECRET_KEY=secrets.token_hex(32),
        PYTHONPATH=str(directory) + os.pathsep + str(ROOT / "backend") + os.pathsep + str(ROOT / "tools"),
        AI166_REHEARSAL_DIR=str(directory))
    # HONEST LIMIT: this sitecustomize patch only guards Python-level socket.connect. psycopg/libpq connects in C
    # and is NOT stopped by it. The real database defences are (1) the private env built from scratch above,
    # (2) assert_private_identity() on the only Django connection before any query, and (3) the fixed
    # synthetic port range. Do not treat this patch as a barrier against a database connection.
    (directory / "sitecustomize.py").write_text("import socket\n_original=socket.socket.connect\ndef connect(sock,address):\n"
        f"    if not isinstance(address,tuple) or address[0]!='127.0.0.1' or address[1]!={port}:\n"
        "        raise RuntimeError('AiWebSearchSettings rehearsal forbids external/production network')\n"
        "    return _original(sock,address)\nsocket.socket.connect=connect\n", encoding="utf8")
    command = root_rehearsal.command
    started, stopped, succeeded = False, False, False
    try:
        print(json.dumps({"phase": "init", "directory": str(directory), "port": port}), flush=True)
        command([BIN / "initdb.exe", "-D", directory / "data", "-U", FIXTURE_USER, "--auth=scram-sha-256", "--encoding=UTF8", "--locale=C", "--pwfile", pwfile], "init", env, directory)
        with (directory / "data/postgresql.conf").open("a", encoding="ascii") as out:
            out.write(f"\nlisten_addresses='127.0.0.1'\nport={port}\nmax_connections=40\nshared_buffers=32MB\nmax_locks_per_transaction=256\n")
        command([BIN / "pg_ctl.exe", "-D", directory / "data", "-l", directory / "postgres.log", "-w", "-t", "30", "start"], "start", env, directory)
        started = True
        command([BIN / "createdb.exe", DATABASE], "createdb", env, directory)
        for role in ROLES:
            command([BIN / "psql.exe", "-v", "ON_ERROR_STOP=1", "-c", f"CREATE ROLE {role} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"], role, env, directory)
        command([sys.executable, __file__, "--child", *sys.argv[1:]], "rehearsal", env, directory)
        succeeded = True
    finally:
        if started:
            command([BIN / "pg_ctl.exe", "-D", directory / "data", "-m", "fast", "-w", "-t", "30", "stop"], "stop", env, directory)
            stopped = True
        pwfile.unlink(missing_ok=True)
        data = directory / "data"
        if data.exists() and (stopped or not started):
            if (directory.resolve().parent != scratch or not directory.name.startswith(TEMP_PREFIX)
                    or data.resolve() != directory.resolve() / "data" or data.is_symlink()):
                raise RuntimeError("Unexpected private cleanup target")
            shutil.rmtree(data)
        cleanup = {"started": started, "stopped": stopped, "privateDataRemoved": not data.exists(), "passwordFileRemoved": not pwfile.exists(), "childExitZero": succeeded}
        (directory / "cleanup.json").write_text(json.dumps(cleanup), encoding="utf8")
        print(json.dumps({"phase": "cleanup", "directory": str(directory), **cleanup}), flush=True)
        if not succeeded:
            for log in directory.glob("*.log"):
                print("---", log.name, "---", file=sys.stderr)
                print(log.read_text(encoding="utf8", errors="replace")[-4000:], file=sys.stderr)
    result = json.loads((directory / "result.json").read_text(encoding="utf8"))
    result["cleanup"] = cleanup
    RESULT.parent.mkdir(parents=True, exist_ok=True)
    RESULT.write_text(json.dumps(result, indent=2) + "\n", encoding="utf8", newline="\n")
    if directory.parent == scratch and directory.name.startswith(TEMP_PREFIX) and not directory.is_symlink():
        shutil.rmtree(directory)  # success: logs are no longer needed; on failure they are retained


if __name__ == "__main__":
    child() if "--child" in sys.argv else launch()
