"""Run the AI assistant's local fixture suites from a development checkout."""
from pathlib import Path
import argparse
import os
import secrets
import shutil
import signal
import socket
import subprocess
import time
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]


# The existing daily scenario writes an evidence file relative to __file__.
# Run the entire PostgreSQL group from a private copy to protect prior records.
def postgres_suite(binaries, scratch, env):
    import psycopg

    cases = [
        "unified_tasks", "unified_task_daily_cycle", "unified_task_daily_scenario",
        "model_reader_projection", "model_reader_report_content", "model_reader_column_grants",
        "pi_live_acceptance_cancellation", "chat_stop", "dingtalk_schedules",
        "schedule_storage_bounds", "write_receipt_lease", "schedule_profile_migration",
        "report_library.ReportLibraryTests.test_postgres_immutable_library_and_snapshots",
        "report_detail_writer_read.ReportDetailWriterOwningTests",
        "prompt_settings.PromptSettingsTests.test_postgres_immutable_history_and_size_constraint",
        "pi_business_verification.PiBusinessConcurrencyTests",
        "pi_retained_lifecycle.PiReclaimRaceTests",
    ]
    labels = ["ai_assistant.test_" + case for case in cases]
    labels.append("ai_assistant.tests.AiDomainTests.test_postgres_payload_constraints_reject_missing_tampered_or_mutated_bytes")
    for folder in ("backend", "config"):
        shutil.copytree(ROOT / folder, scratch / folder,
                        ignore=shutil.ignore_patterns(".env*", ".venv*", "__pycache__", "*.sqlite3", ".runtime"))
    (scratch / "docs/ai-p2-20261107").mkdir(parents=True)
    data = scratch / "postgres-data"
    password = secrets.token_hex(32)
    password_file = scratch / "password"
    password_file.write_text(password, encoding="ascii")
    subprocess.run([binaries / "initdb", "--locale=C", "-E", "UTF8", "-U", "qa_admin", "-D", data,
                    "--no-sync", "--auth=scram-sha-256", f"--pwfile={password_file}"], env=env, check=True)
    password_file.unlink()
    port = 55440 + secrets.randbelow(560)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", port))
    with (scratch / "server.log").open("w") as log, subprocess.Popen(
        [binaries / "postgres", "-D", data, "-c", "unix_socket_directories=", "-h", "127.0.0.1",
         "-p", str(port), "-F"], env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
    ) as server:
        try:
            for _ in range(100):
                if server.poll() is not None:
                    raise RuntimeError("临时 PostgreSQL 启动失败")
                try:
                    conn = psycopg.connect(host="127.0.0.1", port=port, dbname="postgres", user="qa_admin",
                                           password=password, connect_timeout=2, autocommit=True)
                    break
                except psycopg.OperationalError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("临时 PostgreSQL 未就绪")
            with conn:
                if Path(conn.execute("SHOW data_directory").fetchone()[0]).resolve() != data.resolve():
                    raise RuntimeError("临时 PostgreSQL 数据目录不匹配")
                conn.execute("CREATE DATABASE teruisi_ai_rehearsal")
                roles = ["teruisi_ai_seal_writer", "teruisi_sales_owner"]
                for domain in ("ai", "finance", "netshop", "inventory", "workflow", "market", "products",
                               "access_control", "customer_service", "erp_reference"):
                    roles.extend([f"teruisi_{domain}_reader", f"teruisi_{domain}_writer"])
                for role in roles:
                    conn.execute(psycopg.sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT").format(psycopg.sql.Identifier(role)))
            env.pop("TERUISI_DJANGO_SQLITE_PATH")
            env.update(DJANGO_SECRET_KEY=secrets.token_hex(32), W12_EVIDENCE_DIR=str(scratch),
                       TERUISI_DJANGO_DATABASE_URL=f"postgresql://qa_admin:{password}@127.0.0.1:{port}/teruisi_ai_rehearsal")
            return subprocess.run([sys.executable, "-B", "manage.py", "test", "--noinput", *labels],
                                  cwd=scratch / "backend", env=env).returncode
        finally:
            if server.poll() is None:
                server.send_signal(signal.SIGINT)
                server.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, help="仅用指定目录中的 initdb 和 postgres 运行隔离数据库补测")
    args = parser.parse_args()
    node = shutil.which("node")
    if not args.postgres_bin and (not node or not (ROOT / "node_modules/tsx").is_dir()):
        raise SystemExit("需要 Node 22.13+ 和本工作树的 npm 依赖。")
    if (ROOT / "deployment.json").exists() or (ROOT / ".runtime/mac-pg-runtime").exists():
        raise SystemExit("仅在开发工作树执行。")
    runtime = ROOT / ".runtime"
    runtime.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=runtime, prefix="ai-tests-") as scratch:
        env = {
            "HOME": scratch, "TMPDIR": scratch, "LANG": "en_US.UTF-8",
            "PATH": os.pathsep.join([str(Path(node or sys.executable).parent), "/usr/bin", "/bin"]),
            "TERUISI_DJANGO_ENVIRONMENT": "test",
            "TERUISI_DJANGO_SQLITE_PATH": str(Path(scratch) / "qa.sqlite3"),
            "TERUISI_DJANGO_INTERNAL_SECRET": secrets.token_hex(32),
            "AI_SECRET_ENCRYPTION_KEY": secrets.token_hex(32),
        }
        if args.postgres_bin:
            raise SystemExit(postgres_suite(args.postgres_bin.resolve(), Path(scratch), env))
        if os.getenv("PI_TEST_BROWSER"):
            env["PI_TEST_BROWSER"] = os.environ["PI_TEST_BROWSER"]
        cases = ["ai_assistant." + path.stem for path in sorted((ROOT / "backend/ai_assistant").glob("test*.py"))
                 if not path.name.startswith("test_business_")]
        cases.extend([
            "ai_assistant.test_business_mapped_export.MappedExportPureTests",
            "ai_assistant.test_business_promotion_diagnosis.PromotionAnswerShapeTests",
            "ai_assistant.test_business_erp_rollup_materials",
            "ai_assistant.test_business_cross_source_daily_materials",
        ])
        tests = ROOT / "tests"
        units = [str(path) for pattern in ("ai-*.test.ts", "pi-*.test.ts", "django-ai-service.test.ts")
                 for path in sorted(tests.glob(pattern))]
        browser = sorted(tests.glob("ai-*-browser.test.mjs"))
        failures = []
        for label, cwd, command in [
            ("Django", ROOT / "backend", [sys.executable, "-B", "manage.py", "test", "--noinput", *cases]),
            ("TypeScript", ROOT, [node, "--import", "tsx", "--test", "--test-concurrency=3", *units]),
            ("Chrome", ROOT, [node, "--test", "--test-concurrency=2", *browser]),
        ]:
            print(f"\n=== {label} ===", flush=True)
            if subprocess.run(command, cwd=cwd, env=env).returncode:
                failures.append(label)
        if failures:
            raise SystemExit("未通过的测试组 " + ", ".join(failures))


if __name__ == "__main__":
    main()
