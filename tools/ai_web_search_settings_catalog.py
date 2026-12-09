"""Exact, narrow PG17 catalog for the finite165-to-166 AiWebSearchSettings addition.

One ai_assistant migration (0093_web_search_settings), one generation: creates the
one-row ai_web_search_settings singleton (admin-editable web-search provider config
for pi_network's web_search tool). The migration's RunPython installs only an
ai_write_fence trigger (no identity to freeze) and issues no GRANT. The reader/writer
ACL on the new table is provisioned by the ordinary Django start
(ai_assistant.database_contract.provision), exactly like AiScheduleThinkingAndCsSwitch
(165) and SalesSubdivisionEdits (163): installation and finalization accept the
owner-only ACL, and every later check accepts either that or the exact reviewed grants.

Constraint/column/trigger text below is the real pg_get_constraintdef/pg_get_triggerdef
output captured from an isolated PostgreSQL 17.11 cluster (server_version_num 170011)
after applying the full verified165 parent plus this migration plus the ordinary
ACL provisioning step, never from production.
"""
import ai_schedule_thinking_cs_switch_catalog as parent

STEPS = ("ai_assistant.0093_web_search_settings",)
FILES = {
    "backend/ai_assistant/migrations/0093_web_search_settings.py":
        "ea682826d78492adf48889faae814982b5699e0642fb2f197c2020b37d0935bb",
}
OWNER = "teruisi_sales_owner"
READER = "teruisi_ai_reader"
WRITER = "teruisi_ai_writer"
NEW_TABLE = "ai_web_search_settings"
OWNER_PRIVILEGES = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"})
# Writer grant once database_contract.provision has run; reader gets zero grant (not in READ_TABLES).
NEW_TABLE_WRITER_GRANT = frozenset({"SELECT", "INSERT", "UPDATE"})
NEW_TABLE_COLUMNS = [
    ("id", "smallint", True, None, "", ""),
    ("provider", "character varying(16)", True, None, "", ""),
    ("model_id", "text", True, None, "", ""),
    ("base_url", "text", True, None, "", ""),
    ("api_key_encrypted", "text", True, None, "", ""),
    ("api_key_suffix", "character varying(8)", True, None, "", ""),
    ("version", "integer", True, None, "", ""),
    ("updated_by", "character varying(320)", True, None, "", ""),
    ("updated_at", "timestamp with time zone", True, None, "", ""),
]
NEW_TABLE_CONSTRAINTS = [
    ("ai_web_search_provider", "c", "CHECK (((provider)::text = ANY ((ARRAY[''::character varying, "
        "'bocha'::character varying, 'tavily'::character varying, 'model'::character varying])::text[])))"),
    ("ai_web_search_settings_id_check", "c", "CHECK ((id >= 0))"),
    ("ai_web_search_settings_pkey", "p", "PRIMARY KEY (id)"),
    ("ai_web_search_settings_version_check", "c", "CHECK ((version >= 0))"),
    ("ai_web_search_singleton", "c", "CHECK ((id = 1))"),
    ("ai_web_search_version", "c", "CHECK ((version >= 1))"),
]
NEW_TABLE_INDEXES = [
    ("ai_web_search_settings_pkey", True, "btree", ["id"], ["int2_ops"]),
]


def _acl(cursor, query, target):
    cursor.execute(query, [target])
    result = {}
    for role, privilege, grantable in cursor.fetchall():
        if grantable:
            raise ValueError("AiWebSearchSettings ACL must not be grantable")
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
    """permissions: True = exact reviewed ACL, False = owner only, "either" = one of the two."""
    cursor.execute("SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND relname=%s AND relkind IN ('r','p','v','m','f')", [NEW_TABLE])
    present = cursor.fetchone() is not None
    if present != installed:
        raise ValueError("AiWebSearchSettings new table absent, partial or unrecorded")
    if not installed:
        return
    target = "public." + NEW_TABLE
    cursor.execute("SELECT pg_get_userbyid(relowner),relkind,relpersistence,relrowsecurity,relforcerowsecurity,relispartition "
        "FROM pg_class WHERE oid=to_regclass(%s)", [target])
    if cursor.fetchone() != (OWNER, "r", "p", False, False, False):
        raise ValueError("AiWebSearchSettings new table identity differs")
    cursor.execute("SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,pg_get_expr(d.adbin,d.adrelid),"
        "a.attidentity,a.attgenerated FROM pg_attribute a "
        "LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum "
        "WHERE a.attrelid=to_regclass(%s) AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum", [target])
    if [tuple(row) for row in cursor.fetchall()] != [tuple(row) for row in NEW_TABLE_COLUMNS]:
        raise ValueError("AiWebSearchSettings new table columns differ")
    cursor.execute("SELECT conname,contype,pg_get_constraintdef(oid),convalidated,condeferrable,condeferred "
        "FROM pg_constraint WHERE conrelid=to_regclass(%s) ORDER BY conname", [target])
    rows = cursor.fetchall()
    if ([row[:3] for row in rows] != [tuple(row) for row in NEW_TABLE_CONSTRAINTS]
            or any(row[3:] != (True, False, False) for row in rows)):
        raise ValueError("AiWebSearchSettings new table constraints differ")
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
        raise ValueError("AiWebSearchSettings new table indexes differ")
    cursor.execute("SELECT t.tgname,t.tgtype,t.tgenabled,n.nspname,p.proname,encode(t.tgargs,'hex') "
        "FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid JOIN pg_namespace n ON n.oid=p.pronamespace "
        "WHERE t.tgrelid=to_regclass(%s) AND NOT t.tgisinternal ORDER BY t.tgname", [target])
    if cursor.fetchall() != [("ai_write_fence", 31, "O", "public", "ai_runtime_write_fence", "")]:
        raise ValueError("AiWebSearchSettings new table trigger differs")
    cursor.execute("SELECT count(*) FROM pg_policy WHERE polrelid=to_regclass(%s)", [target])
    if cursor.fetchone() != (0,):
        raise ValueError("AiWebSearchSettings new table must not have policies")
    cursor.execute("SELECT count(*) FROM pg_attribute WHERE attrelid=to_regclass(%s) AND attacl IS NOT NULL", [target])
    if cursor.fetchone() != (0,):
        raise ValueError("AiWebSearchSettings new table must not have column ACL")
    modes = {True: (True,), False: (False,), "either": (False, True)}[permissions]
    actual = _table_acl(cursor, NEW_TABLE)
    reader_present = READER in actual
    if reader_present:
        raise ValueError("AiWebSearchSettings new table must never grant the AI reader")
    for provisioned in modes:
        if actual == _expected_new_table_acl(provisioned):
            return
    raise ValueError("AiWebSearchSettings new table ACL differs")


def verify_catalog(cursor, *, installed=True, permissions=True, root_permissions=None):
    """``root_permissions`` reaches all the way down to workflow_automation/156;
    see ops_query_index_catalog.verify_catalog's docstring for why it is a
    distinct knob, and why its default is ``None`` (auto-detect).
    """
    # Nothing in 165's closed catalogue or grants changes in any state.
    parent.verify_catalog(cursor, installed=True, permissions=True, root_permissions=root_permissions)
    verify_tables(cursor, installed=installed, permissions=permissions)


def preservation(cursor):
    """The new table is empty before install; the verified165 digest (over columns that
    exist both before and after this generation) is the whole preserved state; called
    both before and after apply_steps."""
    return parent.preservation(cursor)


def verify_initial_values(cursor):
    """Only meaningful once this generation is actually installed: the new table stays empty."""
    from psycopg import sql
    cursor.execute(sql.SQL("SELECT EXISTS(SELECT 1 FROM {} LIMIT 1)").format(sql.Identifier(NEW_TABLE)))
    if cursor.fetchone() != (False,):
        raise ValueError("Schema-only AiWebSearchSettings adoption cannot seed or import business rows")


def verify_defaults(apps):
    parent.verify_defaults(apps)
    settings = apps.get_model("ai_assistant", "AiWebSearchSettings")
    if settings._meta.db_table != NEW_TABLE:
        raise ValueError("AiWebSearchSettings migration-state table differs")
    values = settings()
    if (values.id, values.provider, values.model_id, values.base_url, values.api_key_encrypted,
            values.api_key_suffix, values.version, values.updated_by) != (1, "", "", "", "", "", 1, ""):
        raise ValueError("AiWebSearchSettings settings migration-state defaults differ")
