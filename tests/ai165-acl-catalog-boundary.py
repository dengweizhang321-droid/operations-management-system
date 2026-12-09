"""Narrow AI165 (AiScheduleThinkingAndCsSwitch) ACL/guard contract, standard library only; no database.

Executes the real static database_contract grant definitions and the real catalog
verify_tables function against stubbed cursor responses shaped exactly like the real
pg_get_constraintdef/ACL rows captured from an isolated PostgreSQL 17.11 rehearsal. The
independent PG rehearsal (tools/ai_schedule_thinking_cs_switch_rehearsal.py) proves the
real collection SQL and real installation/provisioning end to end; this file only proves
the gate's own decision logic and the static source-level grant/health declarations never
drift from each other without a connection.
"""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NEW_TABLE = "ai_customer_service_auto_analysis_settings"
SCHEDULE_TABLE = "ai_dingtalk_schedules"
OWNER = {("OWNER", name, False) for name in
         "SELECT INSERT UPDATE DELETE TRUNCATE REFERENCES TRIGGER MAINTAIN".split()}
WRITER_GRANT = {("teruisi_ai_writer", name, False) for name in "SELECT INSERT UPDATE".split()}
NEW_TABLE_COLUMNS = [
    ("id", "smallint", True, None, "", ""),
    ("auto_analysis_enabled", "boolean", True, None, "", ""),
    ("backlog_enabled", "boolean", True, None, "", ""),
    ("version", "integer", True, None, "", ""),
    ("updated_by", "character varying(320)", True, None, "", ""),
    ("updated_at", "timestamp with time zone", True, None, "", ""),
]
NEW_TABLE_CONSTRAINT_NAMES = [
    "ai_cs_auto_analysis_singleton", "ai_cs_auto_analysis_version",
    "ai_customer_service_auto_analysis_settings_id_check",
    "ai_customer_service_auto_analysis_settings_pkey",
    "ai_customer_service_auto_analysis_settings_version_check",
]
SCHEDULE_NEW_CONSTRAINT = ("ai_schedule_thinking_level", "c",
    "CHECK ((((thinking_level)::text = ANY ((ARRAY[''::character varying, 'off'::character varying, "
    "'minimal'::character varying, 'low'::character varying, 'medium'::character varying, "
    "'high'::character varying, 'xhigh'::character varying, 'max'::character varying])::text[])) "
    "AND (((thinking_level)::text = ''::text) OR ((content_type)::text = 'text'::text))))")


def assignment(tree, name):
    nodes = [node.value for node in tree.body if isinstance(node, ast.Assign)
             and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)]
    assert len(nodes) == 1, name
    return nodes[0]


def contract_grants():
    """The new table's literal key plus the module's real grant statements; no Django import or connection."""
    path = ROOT / "backend/ai_assistant/database_contract.py"
    tree = ast.parse(path.read_text(encoding="utf8"))
    models = assignment(tree, "MODELS")
    assert isinstance(models, ast.Dict)
    model_keys = {key.value for key in models.keys if isinstance(key, ast.Constant)} | {NEW_TABLE}
    start = next(index for index, node in enumerate(tree.body)
                 if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
                 and target.id == "READ_TABLES" for target in node.targets))
    end = next(index for index, node in enumerate(tree.body)
               if isinstance(node, ast.FunctionDef) and node.name == "provision")
    namespace = {"MODELS": dict.fromkeys(model_keys)}
    exec(compile(ast.Module(body=tree.body[start:end], type_ignores=[]), str(path), "exec"), namespace)
    assert NEW_TABLE in model_keys
    assert NEW_TABLE not in namespace["READ_TABLES"], "AI reader must have zero grant on " + NEW_TABLE
    assert tuple(namespace["WRITER_PRIVILEGES"][NEW_TABLE]) == ("SELECT", "INSERT", "UPDATE"), NEW_TABLE


def health_constraint_set():
    """health.py's static expected-constraint tuple for ai_dingtalk_schedules must list the new constraint,
    and must declare ai_write_fence on the new table -- both as plain source text, no live query."""
    path = ROOT / "backend/ai_assistant/health.py"
    text = path.read_text(encoding="utf8")
    match = re.search(r'\("ai_dingtalk_schedules",\s*\{([^}]*)\}\)', text)
    assert match, "ai_dingtalk_schedules expected-constraint tuple not found in health.py"
    names = set(re.findall(r'"([^"]+)"', match.group(1)))
    assert "ai_schedule_thinking_level" in names, "health.py must require ai_schedule_thinking_level"
    assert ('("' + NEW_TABLE + '", "ai_write_fence")') in text, "health.py must require ai_write_fence on " + NEW_TABLE


def migration_grants_absent():
    """Neither migration may issue its own GRANT; the ordinary Django start provisions the new table's ACL."""
    for name in ("0091_schedule_thinking_level.py", "0092_customer_service_auto_analysis_settings.py"):
        path = ROOT / "backend/ai_assistant/migrations" / name
        tree = ast.parse(path.read_text(encoding="utf8"))
        assert not any(isinstance(node, ast.Constant) and isinstance(node.value, str)
            and re.search(r"\bGRANT\s+(?:SELECT|INSERT|UPDATE|DELETE|ALL|EXECUTE|USAGE|CREATE)\b", node.value, re.I)
            for node in ast.walk(tree)), name + " must not grant"


def catalog_module():
    import sys
    sys.path.insert(0, str(ROOT / "tools"))
    import ai_schedule_thinking_cs_switch_catalog as catalog
    assert catalog.NEW_TABLE == NEW_TABLE
    assert catalog.SCHEDULE_TABLE == SCHEDULE_TABLE
    assert catalog.NEW_TABLE_COLUMNS == NEW_TABLE_COLUMNS
    assert [row[0] for row in catalog.NEW_TABLE_CONSTRAINTS] == NEW_TABLE_CONSTRAINT_NAMES
    assert catalog.SCHEDULE_NEW_CONSTRAINT == SCHEDULE_NEW_CONSTRAINT
    assert catalog.NEW_TABLE_WRITER_GRANT == frozenset({"SELECT", "INSERT", "UPDATE"})
    return catalog


class StubCursor:
    """Replays exactly the rows a real isolated PG17 rehearsal captured, selected by query shape."""
    def __init__(self, *, table_present=True, acl_provisioned=True, reader_grant=False):
        self.table_present = table_present
        self.acl_provisioned = acl_provisioned
        self.reader_grant = reader_grant
        self._next = None

    def execute(self, query, params=None):
        q = " ".join(query.split())
        if q.startswith("SELECT a.attname,format_type(a.atttypid,a.atttypmod) FROM pg_attribute"):
            self._next = ("thinking_level", "character varying(16)")
        elif q.startswith("SELECT contype,pg_get_constraintdef(oid)"):
            self._next = SCHEDULE_NEW_CONSTRAINT[1:] + (True, False, False)
        elif q.startswith("SELECT relname FROM pg_class c JOIN pg_namespace n"):
            self._next = (NEW_TABLE,) if self.table_present else None
        elif q.startswith("SELECT pg_get_userbyid(relowner),relkind,relpersistence"):
            self._next = ("teruisi_sales_owner", "r", "p", False, False, False)
        elif q.startswith("SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull"):
            self._next = [tuple(row) for row in NEW_TABLE_COLUMNS]
        elif q.startswith("SELECT conname,contype,pg_get_constraintdef(oid)"):
            self._next = [(name, contype, definition, True, False, False)
                          for name, contype, definition in catalog.NEW_TABLE_CONSTRAINTS]
        elif q.startswith("SELECT c.relname,i.indisunique,m.amname"):
            self._next = [("ai_customer_service_auto_analysis_settings_pkey", True, "btree", ["id"], ["int2_ops"],
                           True, True, None, None)]
        elif q.startswith("SELECT t.tgname,t.tgtype,t.tgenabled"):
            self._next = [("ai_write_fence", 31, "O", "public", "ai_runtime_write_fence", "")]
        elif q.startswith("SELECT count(*) FROM pg_policy"):
            self._next = (0,)
        elif q.startswith("SELECT count(*) FROM pg_attribute WHERE attrelid=to_regclass(%s) AND attacl IS NOT NULL"):
            self._next = (0,)
        elif "aclexplode" in q:
            rows = [("OWNER", name, False) for name in
                    "SELECT INSERT UPDATE DELETE TRUNCATE REFERENCES TRIGGER MAINTAIN".split()]
            if self.acl_provisioned:
                rows += [("teruisi_ai_writer", name, False) for name in "SELECT INSERT UPDATE".split()]
            if self.reader_grant:
                rows.append(("teruisi_ai_reader", "SELECT", False))
            self._next = rows
        else:
            raise AssertionError("Unexpected probe query: " + q)

    def fetchone(self):
        return self._next

    def fetchall(self):
        return self._next


def run_with(acl_provisioned, reader_grant, *, installed=True, permissions=True, table_present=None):
    cursor = StubCursor(table_present=installed if table_present is None else table_present,
        acl_provisioned=acl_provisioned, reader_grant=reader_grant)
    catalog.verify_tables(cursor, installed=installed, permissions=permissions)


def rejects(label, **kwargs):
    try:
        run_with(**kwargs)
    except ValueError:
        return True
    raise AssertionError("AI165 ACL gate accepted: " + label)


contract_grants()
health_constraint_set()
migration_grants_absent()
catalog = catalog_module()
checks = 0

# Exact reviewed ACL state: accepted under permissions=True and permissions="either".
run_with(True, False, permissions=True)
checks += 1
run_with(True, False, permissions="either")
checks += 1
# Owner-only (unprovisioned) state: accepted under permissions=False and permissions="either".
run_with(False, False, permissions=False)
checks += 1
run_with(False, False, permissions="either")
checks += 1
# A state must match the mode it claims: owner-only rejected when the exact reviewed ACL is
# required, and the exact reviewed ACL rejected when owner-only is required.
checks += rejects("owner-only ACL accepted when provisioned=True was required", acl_provisioned=False, reader_grant=False, permissions=True)
checks += rejects("provisioned ACL accepted when owner-only (permissions=False) was required", acl_provisioned=True, reader_grant=False, permissions=False)
# The AI reader must never be grantable on this table, in either ACL state.
checks += rejects("an AI reader grant on " + NEW_TABLE + " was accepted", acl_provisioned=True, reader_grant=True, permissions=True)
checks += rejects("an AI reader grant on " + NEW_TABLE + " was accepted (owner-only)", acl_provisioned=False, reader_grant=True, permissions="either")
# installed=False with the table truly absent returns early without any ACL probe at all.
run_with(False, False, installed=False, permissions=True)
checks += 1
# installed=False but the table is actually present is rejected regardless of requested permissions.
checks += rejects("a present table was accepted as absent", acl_provisioned=True, reader_grant=False, installed=False, table_present=True, permissions=True)

print(f"AI165_ACL_CATALOG_CONTRACT_PASSED table={NEW_TABLE} checks={checks} no_database=True")
