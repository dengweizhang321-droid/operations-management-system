"""Snapshot evidence for the closed integration profile; no recovery keys.

Called only by the existing PostgreSQL maintenance entry point. Credentials
remain with that operator. This module never reads password hashes/key bytes,
starts a server, changes a release gate, or activates a signing role.
"""
from __future__ import annotations

import hashlib
from importlib import import_module
import json
from pathlib import Path
import re
import sys

from psycopg import sql
from protected_ai_shadow_evidence_0073 import _catalog_roots

PROFILE = "teruisi-postgres-no-new-keys-v1"
GENERATION = "0082_no_new_keys_profile"
MAX_TABLES = 512
MAX_ROWS = 100_000_000
MAX_ROLES = 128
MAX_ROW_DIGEST_BYTES = MAX_ROWS * 32
HEX = re.compile(r"[0-9a-f]{64}\Z")
ROLE = re.compile(r"teruisi_[a-z][a-z0-9_]{0,54}\Z")
SETTING = {"default_transaction_read_only", "statement_timeout",
    "idle_in_transaction_session_timeout", "lock_timeout"}
KEY_TABLE = "public.protected_business_budget_v11_verifier_keys"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))


def _require_django_app_registry():
    """Load the app registry so catalogue checks can import Django models.

    From generation153 the catalogues compare against real model classes
    (ai_assistant.pi_models), which need a populated registry; earlier
    generations only read migration modules and so never did. The maintenance
    operator runs this process with the approved libpq variables alone, so
    nothing configures Django here and the import would raise
    ImproperlyConfigured before any catalogue is read.

    Verification keeps using the caller's cursor; Django's own connection is
    never opened. The placeholder URL therefore carries no credential and only
    pins the PostgreSQL backend, which is what db_type() reads. It also keeps
    the deployed-app SQLite refusal intact, so a misconfigured environment can
    never silently compare against a different vendor's column types.
    """
    from django.apps import apps

    if apps.ready:
        return
    import os

    import django

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "teruisi_backend.settings")
    if not os.environ.get("TERUISI_DJANGO_DATABASE_URL"):
        # No database is configured for this process, so supply the whole
        # placeholder configuration rather than inherit half of one: a stray
        # production marker from a parent shell would otherwise demand real
        # credentials and block the backup on an unrelated variable.
        os.environ["TERUISI_DJANGO_ENVIRONMENT"] = "development"
        os.environ["DJANGO_DEBUG"] = "true"
        os.environ["TERUISI_DJANGO_DATABASE_URL"] = (
            "postgresql://catalogue-verification-only@127.0.0.1:5432/teruisi_sales"
            "?sslmode=disable"
        )
    django.setup()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
        ensure_ascii=True, allow_nan=False).encode("ascii")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def verify_receipt_generation(cursor, *, jd_permissions=True, ai_task_feedback_permissions=True, unified_task_permissions=True,
                              subdivision_permissions=True, schedule_thinking_cs_switch_permissions=True,
                              web_search_settings_permissions=True,
                              workflow_automation_permissions=None):
    """Exact closed catalogues and schema, never a row-count admission shortcut.

    ``workflow_automation_permissions=None`` (the default) auto-detects which
    of the two reviewed ACL states (owner-only "before" vs fully-provisioned
    "after", see tools/workflow_automation_catalog.py's module docstring) the
    four automation_* tables are actually in, via
    ``workflow_automation_catalog.grant_installed`` (the single canonical
    probe; this module no longer keeps its own duplicate of it), and verifies
    an exact match against that detected state -- never a
    relaxed "accept either" comparison. Passing an explicit True/False instead
    (as every existing migration/rehearsal/candidate call site for the other
    four `*_permissions` parameters already does for its own generation) keeps
    asserting one specific state regardless of the live ACL, for a caller that
    deliberately wants that stricter check (e.g. a rehearsal proving the
    pre-provisioning state is exactly right before provisioning runs)."""
    _require_django_app_registry()
    from integration_migration_plan import load_policy, LEGACY_CATALOGUE_SHA256, DELTA_STEP
    policy = load_policy(Path(__file__).resolve().parents[1] / "config/integration-migration-policy-v3.json")
    baseline = sorted(policy.baseline + policy.steps)
    if len(baseline) != 138 or digest(baseline) != LEGACY_CATALOGUE_SHA256:
        raise RuntimeError("reviewed baseline migration catalogue changed")
    cursor.execute("SELECT app,name FROM public.django_migrations ORDER BY app,name")
    receipts = [".".join(row) for row in cursor.fetchall()]
    from jackyun_audit_catalog import STEPS as audit_steps, verify_catalog as verify_audit_catalog
    from ai_schedule_addition_catalog import STEPS as schedule_steps, verify_catalog as verify_schedule_catalog
    parent140 = sorted([*baseline, DELTA_STEP, "finance.0007_finance_erp_targets"])
    parent142 = sorted([*parent140, *audit_steps])
    generation143 = sorted([*parent142, *schedule_steps])
    from jd_logistics_catalog import STEPS as jd_steps, verify_catalog as verify_jd_catalog
    generation146 = sorted([*generation143, *jd_steps])
    from jd_monitor_preferences_catalog import STEPS as preferences_steps, verify_catalog as verify_preferences_catalog
    generation147 = sorted([*generation146, *preferences_steps])
    from jd_product_monitoring_catalog import STEPS as monitoring_steps, verify_catalog as verify_monitoring_catalog
    generation148 = sorted([*generation147, *monitoring_steps])
    from tmall_warehouse_catalog import STEPS as tmall_steps, verify_catalog as verify_tmall_catalog
    generation149 = sorted([*generation148, *tmall_steps])
    from pi_agent_catalog import STEPS as pi_steps, verify_catalog as verify_pi_catalog
    generation150 = sorted([*generation149, *pi_steps])
    from pi_workspace_catalog import STEPS as workspace_steps, verify_catalog as verify_workspace_catalog
    generation151 = sorted([*generation150, *workspace_steps])
    from pi_business_catalog import STEPS as business_steps, verify_catalog as verify_business_catalog
    generation152 = sorted([*generation151, *business_steps])
    from pi_native_catalog import STEPS as native_steps, verify_catalog as verify_native_catalog
    generation153 = sorted([*generation152, *native_steps])
    from sales_preflight_catalog import STEPS as sales_preflight_steps, verify_index
    generation154 = sorted([*generation153, *sales_preflight_steps])
    from workflow_automation_catalog import (STEPS as workflow_automation_steps,
        verify_tables as verify_workflow_automation_tables, grant_installed as workflow_automation_grant_installed)
    # Two steps in one generation: 0010's RunPython seeds the registry rows into
    # the table 0009 creates, so 155 is not a separately installable state.
    generation156 = sorted([*generation154, *workflow_automation_steps])
    from ai_task_feedback_candidates_catalog import STEPS as feedback_candidate_steps, verify_tables as verify_feedback_candidate_tables
    generation158 = sorted([*generation156, *feedback_candidate_steps])
    from ai_unified_tasks_catalog import STEPS as unified_task_steps, verify_tables as verify_unified_task_tables
    generation159 = sorted([*generation158, *unified_task_steps])
    from ops_query_index_catalog import STEPS as ops_query_index_steps, verify_indexes as verify_ops_query_indexes
    generation162 = sorted([*generation159, *ops_query_index_steps])
    from sales_subdivision_edits_catalog import STEPS as subdivision_edit_steps, verify_tables as verify_subdivision_edit_tables
    generation163 = sorted([*generation162, *subdivision_edit_steps])
    from ai_schedule_thinking_cs_switch_catalog import STEPS as schedule_thinking_cs_switch_steps, verify_tables as verify_schedule_thinking_cs_switch_tables
    generation165 = sorted([*generation163, *schedule_thinking_cs_switch_steps])
    from ai_web_search_settings_catalog import STEPS as web_search_settings_steps, verify_tables as verify_web_search_settings_tables
    generation166 = sorted([*generation165, *web_search_settings_steps])
    web_search_settings_installed = receipts == generation166
    # Owner-only is the exact state before the ordinary Django start provisions the new table's ACL.
    verify_web_search_settings_tables(cursor, installed=web_search_settings_installed,
                                       permissions=web_search_settings_permissions)
    schedule_thinking_cs_switch_installed = receipts in (generation165, generation166)
    # Owner-only is the exact state before the ordinary Django start provisions the new table's ACL.
    verify_schedule_thinking_cs_switch_tables(cursor, installed=schedule_thinking_cs_switch_installed,
                                              permissions=schedule_thinking_cs_switch_permissions)
    subdivision_edits_installed = receipts in (generation163, generation165, generation166)
    # Owner-only is the exact state before the ordinary Django start provisions the ACL.
    verify_subdivision_edit_tables(cursor, installed=subdivision_edits_installed, permissions=subdivision_permissions)
    ops_query_indexes_installed = receipts in (generation162, generation163, generation165, generation166)
    verify_ops_query_indexes(cursor, installed=ops_query_indexes_installed)
    unified_tasks_installed = receipts in (generation159, generation162, generation163, generation165, generation166)
    verify_unified_task_tables(cursor, installed=unified_tasks_installed,
                              permissions=unified_tasks_installed and unified_task_permissions)
    feedback_candidates_installed = receipts in (generation158, generation159, generation162, generation163, generation165, generation166)
    verify_feedback_candidate_tables(cursor, installed=feedback_candidates_installed,
                                     permissions=feedback_candidates_installed and ai_task_feedback_permissions)
    workflow_automation_installed = receipts in (generation156, generation158, generation159, generation162, generation163, generation165, generation166)
    sales_preflight_installed = receipts in (generation154, generation156, generation158, generation159, generation162, generation163, generation165, generation166)
    verify_index(cursor, installed=sales_preflight_installed)
    # Unlike the three generations above (which have carried their own
    # "owner-only vs provisioned" distinction since they were added),
    # workflow_automation/156 never needed one until the 2026-12-03
    # jd-logistics task-queue unit issued its first role grant on these four
    # tables. See verify_receipt_generation's own docstring and
    # workflow_automation_catalog.grant_installed for why this one detects
    # the live ACL by default instead of assuming a fixed state like the
    # other four.
    resolved_workflow_automation_permissions = (
        workflow_automation_grant_installed(cursor) if workflow_automation_permissions is None
        else workflow_automation_permissions
    )
    verify_workflow_automation_tables(cursor, installed=workflow_automation_installed,
                                      permissions=workflow_automation_installed and resolved_workflow_automation_permissions)
    native_installed = receipts in (generation153, generation154, generation156, generation158, generation159, generation162, generation163, generation165, generation166)
    business_installed = receipts in (generation152, generation153, generation154, generation156, generation158, generation159, generation162, generation163, generation165, generation166)
    workspace_installed = receipts in (generation151, generation152, generation153, generation154, generation156, generation158, generation159, generation162, generation163, generation165, generation166)
    pi_installed = receipts in (generation150, generation151, generation152, generation153, generation154, generation156, generation158, generation159, generation162, generation163, generation165, generation166)
    verify_pi_catalog(cursor, installed=pi_installed, permissions=pi_installed and jd_permissions, workspace=workspace_installed, business=business_installed, native=native_installed)
    if pi_installed:
        verify_workspace_catalog(cursor, installed=workspace_installed, permissions=workspace_installed and jd_permissions, business=business_installed, native=native_installed)
    if workspace_installed:
        verify_business_catalog(cursor, installed=business_installed, permissions=business_installed and (native_installed or jd_permissions), native=native_installed)
    if business_installed:
        verify_native_catalog(cursor, installed=native_installed, permissions=native_installed and (sales_preflight_installed or jd_permissions))
    tmall_installed = receipts in (generation149, generation150, generation151, generation152, generation153, generation154, generation156, generation158, generation159, generation162, generation163, generation165, generation166)
    verify_tmall_catalog(cursor, installed=tmall_installed, permissions=tmall_installed and jd_permissions)
    monitoring_installed = receipts in (generation148, generation149, generation150, generation151, generation152, generation153, generation154, generation156, generation158, generation159, generation162, generation163, generation165, generation166)
    preferences_installed = receipts == generation147
    jd_installed = receipts == generation146
    if monitoring_installed:
        verify_monitoring_catalog(cursor, permissions=jd_permissions)
    elif preferences_installed:
        verify_preferences_catalog(cursor, permissions=jd_permissions)
    else:
        verify_jd_catalog(cursor, installed=jd_installed, permissions=jd_installed and jd_permissions)
    schedule_installed = receipts in (generation143, generation146, generation147, generation148, generation149, generation150, generation151, generation152, generation153, generation154, generation156, generation158, generation159, generation162, generation163, generation165, generation166)
    # A receipt-free/partial 0083 must never be mistaken for an old backup.
    # This read-only catalogue has no dependency on adoption finalization.
    verify_schedule_catalog(cursor, installed=schedule_installed)
    if receipts == baseline:
        verify_audit_catalog(cursor, installed=False)
        # A 138 receipt set with partial/unrecorded cache schema is not legacy.
        cursor.execute("SELECT count(*) FROM pg_attribute WHERE attrelid=to_regclass('public.netshop_rows') "
                       "AND NOT attisdropped AND attname=ANY(%s)", [[
            "numeric_presence_mask", "numeric_presence_null_mask", "numeric_presence_rule",
            "numeric_presence_row_hash", "numeric_presence_batch_id"]])
        if cursor.fetchone() != (0,):
            raise RuntimeError("legacy generation contains unrecorded cache columns")
        cursor.execute("SELECT EXISTS(SELECT 1 FROM pg_trigger WHERE tgname='netshop_presence_invalidate' "
                       "AND NOT tgisinternal),to_regprocedure('public.netshop_presence_invalidate()') IS NOT NULL")
        if cursor.fetchone() != (False, False):
            raise RuntimeError("legacy generation contains unrecorded cache invalidator")
        return 138
    if receipts == sorted([*baseline, DELTA_STEP]):
        verify_audit_catalog(cursor, installed=False)
        from netshop.promotion_presence import verify_cache_catalog
        verify_cache_catalog(cursor)
        return 139
    if receipts in (parent140, parent142, generation143, generation146, generation147, generation148, generation149, generation150, generation151, generation152, generation153, generation154, generation156, generation158, generation159, generation162, generation163, generation165, generation166):
        audit_installed = receipts != parent140
        verify_audit_catalog(cursor, installed=audit_installed)
        from netshop.promotion_presence import verify_cache_catalog
        verify_cache_catalog(cursor)
        cursor.execute("SELECT attname FROM pg_attribute WHERE attrelid=to_regclass('public.finance_erp_targets') AND attnum>0 AND NOT attisdropped ORDER BY attname")
        if [row[0] for row in cursor.fetchall()] != sorted(["id","period_type","period_key","platform","shop_name","sales_target_cents","version","created_at","updated_at","updated_by"]):
            raise RuntimeError("ERP-goal addition schema differs")
        cursor.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass('public.finance_erp_targets') ORDER BY conname")
        if [row[0] for row in cursor.fetchall()] != sorted(["finance_erp_targets_pkey","finance_erp_targets_version_check","fin_erp_target_scope_uq","fin_erp_target_period_ck","fin_erp_target_values_ck"]):
            raise RuntimeError("ERP-goal addition constraints differ")
        cursor.execute("SELECT t.tgtype,p.proname,t.tgenabled FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid WHERE t.tgrelid=to_regclass('public.finance_erp_targets') AND t.tgname='finance_erp_target_revision_required' AND NOT t.tgisinternal")
        if cursor.fetchall()!=[(30,"finance_source_mark_revision_required","O")]:
            raise RuntimeError("ERP-goal addition revision guard differs")
        return 166 if web_search_settings_installed else 165 if schedule_thinking_cs_switch_installed else 163 if subdivision_edits_installed else 162 if ops_query_indexes_installed else 159 if unified_tasks_installed else 158 if feedback_candidates_installed else 156 if workflow_automation_installed else 154 if sales_preflight_installed else 153 if native_installed else 152 if business_installed else 151 if workspace_installed else 150 if pi_installed else 149 if tmall_installed else 148 if monitoring_installed else 147 if preferences_installed else 146 if jd_installed else 143 if schedule_installed else 142 if audit_installed else 140
    raise RuntimeError("no-key backup migration catalogue is not a reviewed generation")


def verify_closed_profile(db, *, lock=True):
    with db.cursor() as cursor:
        cursor.execute("SELECT rolsuper FROM pg_roles WHERE rolname=current_user")
        if cursor.fetchone() != (True,):
            raise RuntimeError("no-key backup requires the existing privileged maintenance identity")
        verify_receipt_generation(cursor)
        # Hold this lock until pg_dump exits. It blocks inserts/DDL even by an
        # administrator, closing the precheck-to-dump race for private keys.
        if lock:
            cursor.execute("LOCK TABLE " + KEY_TABLE + " IN SHARE MODE")
        import_module("ai_assistant.migrations." + GENERATION).verify_catalog(cursor)
        import_module("ai_assistant.migrations.0081_readiness_catalog_probe").verify_catalog(cursor)
        cursor.execute("SELECT has_table_privilege('teruisi_sales_owner',%s,'SELECT'),"
            "has_any_column_privilege('teruisi_sales_owner',%s,'SELECT')", [KEY_TABLE] * 2)
        if cursor.fetchone() != (False, False):
            raise RuntimeError("ordinary owner has private key access")
        # NOT EXISTS exposes only a boolean and does not fetch secret bytes.
        cursor.execute("SELECT NOT EXISTS(SELECT 1 FROM " + KEY_TABLE + ")")
        if cursor.fetchone() != (True,):
            raise RuntimeError("private key material exists; plain archive refused")


def stream_table_roots(db):
    names = [row[0] for row in db.execute("SELECT tablename FROM pg_tables "
        "WHERE schemaname='public' ORDER BY tablename").fetchall()]
    if not names or len(names) > MAX_TABLES:
        raise RuntimeError("backup table inventory exceeds the reviewed bound")
    result = {}
    total = 0
    # Sort fixed-size row hashes in PostgreSQL, stream just the digests. No raw
    # business rows enter Python, logs, or the manifest; duplicate rows count.
    for index, name in enumerate(names):
        hasher = hashlib.sha256()
        count = 0
        with db.cursor(name="backup_rows_" + str(index)) as cursor:
            cursor.itersize = 4096
            cursor.execute(sql.SQL("SELECT sha256(convert_to(row_to_json(t)::text,'UTF8')) AS h "
                "FROM public.{} t ORDER BY h").format(sql.Identifier(name)))
            for (row_hash,) in cursor:
                if not isinstance(row_hash, bytes) or len(row_hash) != 32:
                    raise RuntimeError("invalid row digest")
                total += 1
                count += 1
                if total > MAX_ROWS:
                    raise RuntimeError("backup row count exceeds the reviewed bound")
                hasher.update(row_hash)
        result[name] = {"rows": count, "sha256": hasher.hexdigest()}
    return result


def role_contract(db):
    roles = db.execute("SELECT rolname,rolcanlogin,rolinherit,rolsuper,rolcreatedb,"
        "rolcreaterole,rolreplication,rolbypassrls,rolconnlimit "
        "FROM pg_roles WHERE rolname LIKE 'teruisi\\_%' ESCAPE '\\' ORDER BY rolname").fetchall()
    database = db.execute("SELECT current_database()").fetchone()[0]
    settings = db.execute("SELECT r.rolname,COALESCE(d.datname,''),s.setconfig "
        "FROM pg_db_role_setting s JOIN pg_roles r ON r.oid=s.setrole "
        "LEFT JOIN pg_database d ON d.oid=s.setdatabase "
        "WHERE r.rolname LIKE 'teruisi\\_%' ESCAPE '\\' ORDER BY r.rolname,d.datname").fetchall()
    contract = {"roles": [list(row) for row in roles],
        "settings": [list(row) for row in settings]}
    validate_roles(contract, database)
    if db.execute("SELECT count(*) FROM pg_auth_members m JOIN pg_roles p ON p.oid=m.roleid "
            "JOIN pg_roles c ON c.oid=m.member WHERE p.rolname LIKE 'teruisi\\_%' ESCAPE '\\' "
            "OR c.rolname LIKE 'teruisi\\_%' ESCAPE '\\'").fetchone() != (0,):
        raise RuntimeError("backup roles have unreviewed memberships")
    return contract


def validate_roles(value, database):
    if (type(value) is not dict or set(value) != {"roles", "settings"}
            or type(value["roles"]) is not list or not 1 <= len(value["roles"]) <= MAX_ROLES
            or type(value["settings"]) is not list or len(value["settings"]) > MAX_ROLES * 2):
        raise RuntimeError("invalid backup role contract")
    names = set()
    for row in value["roles"]:
        if (type(row) is not list or len(row) != 9 or not isinstance(row[0], str)
                or not ROLE.fullmatch(row[0]) or row[0] in names
                or any(type(flag) is not bool for flag in row[1:8])
                or any(row[3:8]) or type(row[8]) is not int or not -1 <= row[8] <= 1000):
            raise RuntimeError("privileged or invalid backup role")
        names.add(row[0])
    keys = set()
    for row in value["settings"]:
        if (type(row) is not list or len(row) != 3 or row[0] not in names
                or row[1] not in ("", database) or (row[0], row[1]) in keys
                or type(row[2]) is not list or len(row[2]) > len(SETTING)):
            raise RuntimeError("invalid role settings scope")
        keys.add((row[0], row[1]))
        seen = set()
        for item in row[2]:
            if type(item) is not str or "=" not in item:
                raise RuntimeError("invalid role setting")
            key, setting = item.split("=", 1)
            if (key not in SETTING or key in seen or not re.fullmatch(
                    r"(?:on|off|[0-9]{1,9}(?:ms|s|min)?)", setting)):
                raise RuntimeError("unreviewed role setting")
            seen.add(key)


def policy_rows(db):
    return db.execute("SELECT schemaname,tablename,policyname,permissive,roles,cmd,qual,"
        "with_check FROM pg_policies ORDER BY 1,2,3").fetchall()


def normalized_policies(rows):
    from postgres_restore_semantics import normalize_dump_expression
    if not isinstance(rows, (list, tuple)) or len(rows) > 512:
        raise RuntimeError("RLS policy witness exceeds bound")
    normalized = []
    for row in rows:
        if (not isinstance(row, (list, tuple)) or len(row) != 8
                or not all(isinstance(row[i], str) for i in (0,1,2,3,5))
                or not isinstance(row[4], (list, tuple)) or len(row[4]) > MAX_ROLES
                or not all(isinstance(role, str) for role in row[4])
                or any(value is not None and (not isinstance(value, str) or len(value) > 262144)
                    for value in row[6:])):
            raise RuntimeError("invalid RLS policy witness")
        normalized.append([*row[:4], list(row[4]), row[5],
            *(normalize_dump_expression(value) if value is not None else None for value in row[6:])])
    return normalized


def read_policy_witness(path, approved_sha256):
    path = Path(path)
    if (not HEX.fullmatch(str(approved_sha256)) or not path.is_file() or path.is_symlink()
            or path.stat().st_nlink != 1 or path.stat().st_size > 1024*1024):
        raise RuntimeError("invalid policy witness file")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != approved_sha256:
        raise RuntimeError("policy witness file changed")
    def unique(items):
        result = {}
        for key, value in items:
            if key in result: raise RuntimeError("duplicate policy witness key")
            result[key] = value
        return result
    value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
    if type(value) is not dict or set(value) != {"readOnly","policies"} or value["readOnly"] is not True:
        raise RuntimeError("invalid policy witness shape")
    normalized_policies(value["policies"])
    return value["policies"]


def sequence_health(db, *, require_uncached=False):
    rows = db.execute("SELECT ns.nspname,s.relname,nt.nspname,t.relname,a.attname,"
        "ps.increment_by,ps.cycle,ps.max_value,ps.cache_size FROM pg_class s JOIN pg_namespace ns ON ns.oid=s.relnamespace "
        "JOIN pg_depend d ON d.objid=s.oid AND d.classid='pg_class'::regclass "
        "AND d.refclassid='pg_class'::regclass AND d.deptype IN ('a','i') "
        "JOIN pg_class t ON t.oid=d.refobjid JOIN pg_namespace nt ON nt.oid=t.relnamespace "
        "JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum=d.refobjsubid "
        "JOIN pg_sequences ps ON ps.schemaname=ns.nspname AND ps.sequencename=s.relname "
        "WHERE ns.nspname='public' ORDER BY s.relname").fetchall()
    if len(rows) > 512:
        raise RuntimeError("sequence health inventory exceeds bound")
    count = db.execute("SELECT count(*) FROM pg_sequences WHERE schemaname='public'").fetchone()[0]
    if len(rows) != count or len({(row[0],row[1]) for row in rows}) != count:
        raise RuntimeError("sequence ownership cannot be proved")
    for schema, sequence, table_schema, table, column, increment, cycle, limit, cache in rows:
        if increment <= 0 or cycle:
            raise RuntimeError("sequence health requires increasing noncycling sequences")
        if require_uncached and cache != 1:
            raise RuntimeError("cached live sequence next value cannot be proved")
        last, called = db.execute(sql.SQL("SELECT last_value,is_called FROM {}.{}").format(
            sql.Identifier(schema),sql.Identifier(sequence))).fetchone()
        maximum = db.execute(sql.SQL("SELECT max({}) FROM {}.{}").format(
            sql.Identifier(column),sql.Identifier(table_schema),sql.Identifier(table))).fetchone()[0]
        next_value = last + increment if called else last
        if next_value > limit:
            raise RuntimeError("sequence next value is exhausted")
        if maximum is not None and next_value <= maximum:
            raise RuntimeError("sequence next value does not exceed existing identifiers")
    return True


def release_catalog(db):
    db.execute("SET LOCAL TIME ZONE 'UTC'")
    db.execute("SET LOCAL search_path=pg_catalog,public")
    db.execute("SET LOCAL extra_float_digits=3")
    verify_closed_profile(db, lock=False)
    verify_profile_scope(db)
    catalog = collect_catalog(db)
    migrations = db.execute("SELECT app,name FROM public.django_migrations ORDER BY app,name").fetchall()
    return {"schemaSha256": digest({"catalog":catalog,"migrations":migrations}),
        "rolesSha256":digest(role_contract(db)), "sequencesValid":sequence_health(db, require_uncached=True)}


def collect_catalog(db, *, legacy_catalog=False):
    catalog = _catalog_roots(db, logical_restore=True, sequence_positions=False)["sections"]
    # Include properties omitted by the historical synthetic collector.
    details = {
        "triggers": db.execute("SELECT c.relname,t.tgname,pg_get_triggerdef(t.oid) "
            "FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n "
            "ON n.oid=c.relnamespace WHERE n.nspname='public' AND NOT t.tgisinternal "
            "ORDER BY c.relname,t.tgname").fetchall(),
        "defaultAcl": db.execute("SELECT pg_get_userbyid(d.defaclrole),COALESCE(n.nspname,''),"
            "d.defaclobjtype,d.defaclacl::text FROM pg_default_acl d LEFT JOIN pg_namespace n "
            "ON n.oid=d.defaclnamespace ORDER BY 1,2,3").fetchall(),
        "policies": policy_rows(db),
        "functionAttributes": db.execute("SELECT p.proname,pg_get_function_identity_arguments(p.oid),"
            "p.provolatile,p.proisstrict,p.proleakproof,p.proparallel,p.prorettype::regtype::text,"
            "p.proretset FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
            "WHERE n.nspname='public' ORDER BY 1,2").fetchall(),
        "extensions": db.execute("SELECT extname,extversion,pg_get_userbyid(extowner) "
            "FROM pg_extension ORDER BY extname").fetchall(),
    }
    if legacy_catalog:
        # Compatibility with the first, pre-adoption v1 evidence shape.
        details["functions"] = details.pop("functionAttributes")
    else:
        # Preserve the original function body/owner/ACL root. Additional
        # attributes must not overwrite it under the same section name.
        details["policies"] = normalized_policies(details["policies"])
    catalog.update({key: digest(rows) for key, rows in details.items()})
    return catalog


def verify_profile_scope(db):
    schemas = db.execute("SELECT nspname FROM pg_namespace WHERE nspname NOT LIKE 'pg_%' "
        "AND nspname NOT IN ('public','information_schema')").fetchall()
    if schemas or db.execute("SELECT count(*) FROM pg_largeobject_metadata").fetchone() != (0,):
        raise RuntimeError("unreviewed schema or large objects in no-key backup")


def collect(db, *, legacy_catalog=False):
    verify_closed_profile(db)
    db.execute("SET LOCAL TIME ZONE 'UTC'")
    db.execute("SET LOCAL search_path=pg_catalog,public")
    db.execute("SET LOCAL extra_float_digits=3")
    verify_profile_scope(db)
    roles = role_contract(db)
    if db.execute("SELECT count(*) FROM pg_sequences WHERE schemaname='public' "
            "AND (increment_by<=0 OR cycle)").fetchone() != (0,):
        raise RuntimeError("sequence lower-bound recovery requires noncycling increasing sequences")
    catalog = collect_catalog(db, legacy_catalog=legacy_catalog)
    tables = stream_table_roots(db)
    sequences = {}
    for (name,) in db.execute("SELECT sequencename FROM pg_sequences WHERE schemaname='public' "
            "ORDER BY sequencename").fetchall():
        last, called = db.execute(sql.SQL("SELECT last_value,is_called FROM public.{}").format(
            sql.Identifier(name))).fetchone()
        sequences[name] = {"minimumLastValue": last, "isCalled": called}
    content = {"profile": PROFILE, "roles": roles, "tables": tables, "catalog": catalog}
    return {**content, "contentSha256": digest(content), "sequenceLowerBounds": sequences,
        "archiveEncrypted": False, "newRecoveryKeyGenerated": False, "privateKeyRows": 0}


def verify_restored(expected, actual, *, source_policy_rows=None, restored_policy_rows=None):
    validate_evidence(expected)
    validate_evidence(actual)
    if actual["catalog"].get("policies") != expected["catalog"].get("policies"):
        # Legacy evidence stored only a raw policy digest. A witness must match
        # that exact archived digest before narrow parser equivalence is used.
        if (source_policy_rows is None or restored_policy_rows is None
                or digest(source_policy_rows) != expected["catalog"].get("policies")
                or digest(restored_policy_rows) != actual["catalog"].get("policies")
                or normalized_policies(source_policy_rows) != normalized_policies(restored_policy_rows)):
            raise RuntimeError("restored RLS policies differ without a bound equivalence witness")
        actual = {**actual, "catalog": {**actual["catalog"], "policies": expected["catalog"]["policies"]}}
        actual["contentSha256"] = digest({key: actual[key] for key in ("profile","roles","tables","catalog")})
    if actual["contentSha256"] != expected["contentSha256"]:
        raise RuntimeError("restored rows/roles/owner/ACL differ from backup snapshot")
    if set(expected["sequenceLowerBounds"]) != set(actual["sequenceLowerBounds"]):
        raise RuntimeError("restored sequence inventory differs")
    for name, before in expected["sequenceLowerBounds"].items():
        after = actual["sequenceLowerBounds"][name]
        if (after["minimumLastValue"] < before["minimumLastValue"]
                or before["isCalled"] and not after["isCalled"]):
            raise RuntimeError("restored sequence is behind the backup snapshot")
    return actual


def validate_evidence(value):
    wanted = {"profile", "roles", "tables", "catalog", "contentSha256", "sequenceLowerBounds",
        "archiveEncrypted", "newRecoveryKeyGenerated", "privateKeyRows"}
    if (type(value) is not dict or set(value) != wanted or value["profile"] != PROFILE
            or value["archiveEncrypted"] is not False or value["newRecoveryKeyGenerated"] is not False
            or type(value["privateKeyRows"]) is not int or value["privateKeyRows"] != 0):
        raise RuntimeError("invalid no-key archive evidence")
    for section in ("tables", "catalog", "sequenceLowerBounds"):
        if type(value[section]) is not dict or len(value[section]) > MAX_TABLES:
            raise RuntimeError("invalid bounded evidence section")
    for name, row in value["tables"].items():
        if (not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name) or type(row) is not dict
                or set(row) != {"rows", "sha256"} or type(row["rows"]) is not int
                or not 0 <= row["rows"] <= MAX_ROWS or not HEX.fullmatch(str(row["sha256"]))):
            raise RuntimeError("invalid table evidence")
    if not value["tables"] or any(not HEX.fullmatch(str(item)) for item in value["catalog"].values()):
        raise RuntimeError("empty or invalid content evidence")
    for row in value["sequenceLowerBounds"].values():
        if (type(row) is not dict or set(row) != {"minimumLastValue", "isCalled"}
                or type(row["minimumLastValue"]) is not int or type(row["isCalled"]) is not bool):
            raise RuntimeError("invalid sequence evidence")
    core = {key: value[key] for key in ("profile", "roles", "tables", "catalog")}
    if value["contentSha256"] != digest(core):
        raise RuntimeError("no-key evidence digest mismatch")


def provision_restore_roles(db, contract, *, expected_database, expected_port):
    """Only a fresh isolated cluster. LOGIN flags have NULL credentials until
    an explicit runtime recovery supplies its separately held credentials.
    """
    validate_roles(contract, expected_database)
    identity = db.execute("SELECT current_database(),inet_server_addr()::text,inet_server_port(),"
        "rolsuper FROM pg_roles WHERE rolname=current_user").fetchone()
    if (identity is None or identity[0] != "postgres" or identity[1] not in ("127.0.0.1", "127.0.0.1/32")
            or identity[2] != expected_port or not 55432 <= expected_port <= 55999 or identity[3] is not True):
        raise RuntimeError("role restoration requires a fresh loopback rehearsal cluster")
    if db.execute("SELECT count(*) FROM pg_roles WHERE rolname LIKE 'teruisi\\_%' ESCAPE '\\'"
            ).fetchone() != (0,):
        raise RuntimeError("restore cluster already contains application roles")
    for name, login, inherit, *flags in contract["roles"]:
        db.execute(sql.SQL("CREATE ROLE {} {} {} NOSUPERUSER NOCREATEDB NOCREATEROLE "
            "NOREPLICATION NOBYPASSRLS CONNECTION LIMIT {} PASSWORD NULL").format(
            sql.Identifier(name), sql.SQL("LOGIN" if login else "NOLOGIN"),
            sql.SQL("INHERIT" if inherit else "NOINHERIT"), sql.Literal(flags[-1])))


def apply_restore_role_settings(db, contract, database):
    validate_roles(contract, database)
    for name, scope, values in contract["settings"]:
        for item in values:
            key, value = item.split("=", 1)
            clause = sql.SQL(" IN DATABASE {} ").format(sql.Identifier(scope)) if scope else sql.SQL(" ")
            db.execute(sql.SQL("ALTER ROLE {}{}").format(sql.Identifier(name), clause)
                + sql.SQL("SET {}={}").format(sql.Identifier(key), sql.Literal(value)))


def read_manifest(path, approved_sha256, archive, database):
    path = Path(path)
    if (not isinstance(approved_sha256, str) or not HEX.fullmatch(approved_sha256)
            or not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1
            or path.stat().st_size > 4 * 1024 * 1024):
        raise RuntimeError("no-key restore requires an approved bounded manifest")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != approved_sha256:
        raise RuntimeError("backup manifest changed")
    def unique(items):
        result = {}
        for key, value in items:
            if key in result:
                raise RuntimeError("duplicate backup manifest key")
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=unique)
    if (not isinstance(value, dict) or value.get("version") != "teruisi-postgres-daily-backup-v2-no-keys"
            or value.get("status") != "completed" or value.get("database", {}).get("name") != database):
        raise RuntimeError("unreviewed backup manifest")
    profile = value.get("profileEvidence")
    validate_evidence(profile)
    validate_roles(profile["roles"], database)
    with Path(archive).open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if value.get("dump", {}).get("sha256") != actual:
        raise RuntimeError("backup archive changed")
    return profile
