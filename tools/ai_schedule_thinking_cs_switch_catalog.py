"""Exact, narrow PG17 catalog for the finite163-to-165 AiScheduleThinkingAndCsSwitch addition.

Two ai_assistant migrations, one generation:
 - 0091 adds thinking_level to the existing ai_dingtalk_schedules table plus a CHECK
   constraint (ai_schedule_thinking_level); it creates no table and issues no GRANT.
 - 0092 creates the one-row ai_customer_service_auto_analysis_settings singleton; its
   RunPython installs only an ai_write_fence trigger (no identity to freeze) and issues
   no GRANT. The reader/writer ACL on the new table is provisioned by the ordinary
   Django start (ai_assistant.database_contract.provision), exactly like
   SalesSubdivisionEdits (163): installation and finalization accept the owner-only ACL,
   and every later check accepts either that or the exact reviewed grants.

Constraint/column/trigger text below is the real pg_get_constraintdef/pg_get_triggerdef
output captured from an isolated PostgreSQL 17.11 cluster (server_version_num 170011)
after applying the full verified163 parent plus these two migrations plus the ordinary
ACL provisioning step, never from production.
"""
from psycopg import sql

STEPS = ("ai_assistant.0091_schedule_thinking_level", "ai_assistant.0092_customer_service_auto_analysis_settings")
FILES = {
    "backend/ai_assistant/migrations/0091_schedule_thinking_level.py":
        "26e6ad00d239a5ef429b4234f413ad7cba2f97fc17f9886f73a2cbe43bdaeb70",
    "backend/ai_assistant/migrations/0092_customer_service_auto_analysis_settings.py":
        "34ea7c6c13811f1c2fb9f2a6f27be7a4814a2178b31d35cee8dfcb48604032ba",
}
OWNER = "teruisi_sales_owner"
READER = "teruisi_ai_reader"
WRITER = "teruisi_ai_writer"
NEW_TABLE = "ai_customer_service_auto_analysis_settings"
SCHEDULE_TABLE = "ai_dingtalk_schedules"
OWNER_PRIVILEGES = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"})
# Writer grant once database_contract.provision has run; reader gets zero grant (not in READ_TABLES).
NEW_TABLE_WRITER_GRANT = frozenset({"SELECT", "INSERT", "UPDATE"})
NEW_TABLE_COLUMNS = [
    ("id", "smallint", True, None, "", ""),
    ("auto_analysis_enabled", "boolean", True, None, "", ""),
    ("backlog_enabled", "boolean", True, None, "", ""),
    ("version", "integer", True, None, "", ""),
    ("updated_by", "character varying(320)", True, None, "", ""),
    ("updated_at", "timestamp with time zone", True, None, "", ""),
]
NEW_TABLE_CONSTRAINTS = [
    ("ai_cs_auto_analysis_singleton", "c", "CHECK ((id = 1))"),
    ("ai_cs_auto_analysis_version", "c", "CHECK ((version >= 1))"),
    ("ai_customer_service_auto_analysis_settings_id_check", "c", "CHECK ((id >= 0))"),
    ("ai_customer_service_auto_analysis_settings_pkey", "p", "PRIMARY KEY (id)"),
    ("ai_customer_service_auto_analysis_settings_version_check", "c", "CHECK ((version >= 0))"),
]
NEW_TABLE_INDEXES = [
    ("ai_customer_service_auto_analysis_settings_pkey", True, "btree", ["id"], ["int2_ops"]),
]
SCHEDULE_NEW_COLUMN = ("thinking_level", "character varying(16)")
SCHEDULE_NEW_CONSTRAINT = ("ai_schedule_thinking_level", "c",
    "CHECK ((((thinking_level)::text = ANY ((ARRAY[''::character varying, 'off'::character varying, "
    "'minimal'::character varying, 'low'::character varying, 'medium'::character varying, "
    "'high'::character varying, 'xhigh'::character varying, 'max'::character varying])::text[])) "
    "AND (((thinking_level)::text = ''::text) OR ((content_type)::text = 'text'::text))))")


def _acl(cursor, query, target):
    cursor.execute(query, [target])
    result = {}
    for role, privilege, grantable in cursor.fetchall():
        if grantable:
            raise ValueError("AiScheduleThinkingAndCsSwitch ACL must not be grantable")
        result.setdefault(role, set()).add(privilege)
    return {role: frozenset(values) for role, values in result.items()}


def _table_acl(cursor, table):
    return _acl(cursor,
        "SELECT CASE WHEN a.grantee=c.relowner THEN 'OWNER' WHEN a.grantee=0 THEN 'PUBLIC' ELSE r.rolname END,"
        "a.privilege_type,a.is_grantable FROM pg_class c "
        "CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl,acldefault('r',c.relowner))) a "
        "LEFT JOIN pg_roles r ON r.oid=a.grantee WHERE c.oid=to_regclass(%s)", "public." + table)


def _expected_new_table_acl(provisioned):
    result = {"OWNER": OWNER_PRIVILEGES}
    if provisioned:
        result[WRITER] = NEW_TABLE_WRITER_GRANT
    return result


def verify_tables(cursor, *, installed=True, permissions=True):
    """permissions: True = exact reviewed ACL, False = owner only, "either" = one of the two.

    installed=False means "the 0091 column/constraint are present (0091 never has its own
    owner-only/provisioned distinction: it changes an existing, already-provisioned table
    and issues no GRANT) but the new 0092 table is absent" -- the state right after 0091
    applies and before 0092 does, inside the same migration transaction chain. Once both
    steps of this one generation are applied, 0091's column/constraint and 0092's table are
    always both present together; this generation has no partially-installed state that
    survives past apply_steps.
    """
    cursor.execute("SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND relname=%s AND relkind IN ('r','p','v','m','f')", [NEW_TABLE])
    present = cursor.fetchone() is not None
    if present != installed:
        raise ValueError("AiScheduleThinkingAndCsSwitch new table absent, partial or unrecorded")
    if not installed:
        return
    # Only probe 0091's column/constraint once this generation is actually installed: at any
    # earlier generation ai_dingtalk_schedules exists (far earlier than this one) but
    # thinking_level genuinely does not, and that must never raise here.
    target = "public." + SCHEDULE_TABLE
    cursor.execute("SELECT a.attname,format_type(a.atttypid,a.atttypmod) FROM pg_attribute a "
        "WHERE a.attrelid=to_regclass(%s) AND a.attname=%s", [target, SCHEDULE_NEW_COLUMN[0]])
    if cursor.fetchone() != SCHEDULE_NEW_COLUMN:
        raise ValueError("AiScheduleThinkingAndCsSwitch thinking_level column differs or is missing")
    cursor.execute("SELECT contype,pg_get_constraintdef(oid),convalidated,condeferrable,condeferred "
        "FROM pg_constraint WHERE conrelid=to_regclass(%s) AND conname=%s", [target, SCHEDULE_NEW_CONSTRAINT[0]])
    row = cursor.fetchone()
    if row is None or (row[0], row[1]) != SCHEDULE_NEW_CONSTRAINT[1:] or row[2:] != (True, False, False):
        raise ValueError("AiScheduleThinkingAndCsSwitch ai_schedule_thinking_level constraint differs or is missing")
    target = "public." + NEW_TABLE
    cursor.execute("SELECT pg_get_userbyid(relowner),relkind,relpersistence,relrowsecurity,relforcerowsecurity,relispartition "
        "FROM pg_class WHERE oid=to_regclass(%s)", [target])
    if cursor.fetchone() != (OWNER, "r", "p", False, False, False):
        raise ValueError("AiScheduleThinkingAndCsSwitch new table identity differs")
    cursor.execute("SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,pg_get_expr(d.adbin,d.adrelid),"
        "a.attidentity,a.attgenerated FROM pg_attribute a "
        "LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum "
        "WHERE a.attrelid=to_regclass(%s) AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum", [target])
    if [tuple(row) for row in cursor.fetchall()] != [tuple(row) for row in NEW_TABLE_COLUMNS]:
        raise ValueError("AiScheduleThinkingAndCsSwitch new table columns differ")
    cursor.execute("SELECT conname,contype,pg_get_constraintdef(oid),convalidated,condeferrable,condeferred "
        "FROM pg_constraint WHERE conrelid=to_regclass(%s) ORDER BY conname", [target])
    rows = cursor.fetchall()
    if ([row[:3] for row in rows] != [tuple(row) for row in NEW_TABLE_CONSTRAINTS]
            or any(row[3:] != (True, False, False) for row in rows)):
        raise ValueError("AiScheduleThinkingAndCsSwitch new table constraints differ")
    cursor.execute("SELECT c.relname,i.indisunique,m.amname,"
        "ARRAY(SELECT a.attname FROM unnest(i.indkey) WITH ORDINALITY k(num,ord) "
        "JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.num ORDER BY k.ord),"
        "ARRAY(SELECT o.opcname FROM unnest(i.indclass) WITH ORDINALITY k(num,ord) "
        "JOIN pg_opclass o ON o.oid=k.num ORDER BY k.ord),"
        "i.indisvalid,i.indisready,pg_get_expr(i.indpred,i.indrelid),pg_get_expr(i.indexprs,i.indrelid) "
        "FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_am m ON m.oid=c.relam "
        "WHERE i.indrelid=to_regclass(%s) ORDER BY c.relname", [target])
    indexes = cursor.fetchall()
    if ([(r[0], r[1], r[2], list(r[3]), list(r[4])) for r in indexes] != [tuple(row) for row in NEW_TABLE_INDEXES]
            or any(r[5:] != (True, True, None, None) for r in indexes)):
        raise ValueError("AiScheduleThinkingAndCsSwitch new table indexes differ")
    cursor.execute("SELECT t.tgname,t.tgtype,t.tgenabled,n.nspname,p.proname,encode(t.tgargs,'hex') "
        "FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid JOIN pg_namespace n ON n.oid=p.pronamespace "
        "WHERE t.tgrelid=to_regclass(%s) AND NOT t.tgisinternal ORDER BY t.tgname", [target])
    if cursor.fetchall() != [("ai_write_fence", 31, "O", "public", "ai_runtime_write_fence", "")]:
        raise ValueError("AiScheduleThinkingAndCsSwitch new table trigger differs")
    cursor.execute("SELECT count(*) FROM pg_policy WHERE polrelid=to_regclass(%s)", [target])
    if cursor.fetchone() != (0,):
        raise ValueError("AiScheduleThinkingAndCsSwitch new table must not have policies")
    cursor.execute("SELECT count(*) FROM pg_attribute WHERE attrelid=to_regclass(%s) AND attacl IS NOT NULL", [target])
    if cursor.fetchone() != (0,):
        raise ValueError("AiScheduleThinkingAndCsSwitch new table must not have column ACL")
    modes = {True: (True,), False: (False,), "either": (False, True)}[permissions]
    actual = _table_acl(cursor, NEW_TABLE)
    reader_present = READER in actual
    if reader_present:
        raise ValueError("AiScheduleThinkingAndCsSwitch new table must never grant the AI reader")
    for provisioned in modes:
        if actual == _expected_new_table_acl(provisioned):
            return
    raise ValueError("AiScheduleThinkingAndCsSwitch new table ACL differs")


def verify_catalog(cursor, *, installed=True, permissions=True, root_permissions=None):
    """``root_permissions`` reaches all the way down to workflow_automation/156;

    see ops_query_index_catalog.verify_catalog's docstring for why it is a
    distinct knob from this generation's own ``permissions``, and why its
    default is ``None`` (auto-detect) rather than a fixed state.
    """
    import sales_subdivision_edits_catalog as parent
    # Nothing in 163's closed catalogue or grants changes in any state.
    parent.verify_catalog(cursor, installed=True, permissions=True, root_permissions=root_permissions)
    verify_tables(cursor, installed=installed, permissions=permissions)


def preservation(cursor):
    """The new table is empty before install, and 0091's ADD COLUMN backfills every existing
    row's thinking_level to its default ('') -- itself part of what the reviewed migration
    proves, not prior state to preserve. The verified163 digest (over columns that exist both
    before and after this generation) is the whole preserved state; called both before and
    after apply_steps, so it must never reference a column that is absent before install."""
    import sales_subdivision_edits_catalog as parent
    return parent.preservation(cursor)


def verify_initial_values(cursor):
    """Only meaningful once this generation is actually installed (the new table and the
    thinking_level column both exist): the new table stays empty, and 0091's ADD COLUMN
    backfill left every pre-existing schedule row at the column's blank default."""
    cursor.execute(sql.SQL("SELECT EXISTS(SELECT 1 FROM {} LIMIT 1)").format(sql.Identifier(NEW_TABLE)))
    if cursor.fetchone() != (False,):
        raise ValueError("Schema-only AiScheduleThinkingAndCsSwitch adoption cannot seed or import business rows")
    cursor.execute("SELECT count(*) FROM ai_dingtalk_schedules WHERE thinking_level<>''")
    if cursor.fetchone() != (0,):
        raise ValueError("AiScheduleThinkingAndCsSwitch expects every existing schedule's thinking_level still blank")


def verify_defaults(apps):
    import sales_subdivision_edits_catalog as parent
    parent.verify_defaults(apps)
    schedule = apps.get_model("ai_assistant", "AiDingTalkSchedule")
    settings = apps.get_model("ai_assistant", "AiCustomerServiceAutoAnalysisSettings")
    if (schedule._meta.db_table != SCHEDULE_TABLE or settings._meta.db_table != NEW_TABLE):
        raise ValueError("AiScheduleThinkingAndCsSwitch migration-state tables differ")
    values = schedule()
    if values.thinking_level != "":
        raise ValueError("AiScheduleThinkingAndCsSwitch thinking_level migration-state default differs")
    values = settings()
    if (values.id, values.auto_analysis_enabled, values.backlog_enabled, values.version, values.updated_by) != (1, False, False, 1, ""):
        raise ValueError("AiScheduleThinkingAndCsSwitch settings migration-state defaults differ")
