"""Rebind AiScheduleThinkingAndCsSwitch 165 code-check bindings on the post-0093 tree.

Generation 166 (AiWebSearchSettings, migration 0093) was added on top of 165 after the
original run-mandatory-checks.py ran. verify_rehearsal_evidence and check_schema_code_digest
both bind migrationSha256 to the full repository migration digest (gate.common.migrations
globs every backend/*/migrations/*.py file), so once 0093 existed the frozen 165 evidence no
longer matched the tree, even though nothing about 165's own two migrations changed.

Adapted from run-mandatory-checks.py (165's original generator): the syntax/PowerShell/JSON
checks, the 163-era baseline extraction and the Django migration-graph checks are identical.
The only change is that the 163-to-165 migration-closure delta (graph node counts, the
before/after set-equality assertions, gate.source_delta) is computed with generation 166's
own migration file excluded from "current", so it reflects exactly what the real 163-to-165
delta looked like before 166 existed -- the same scope gate.source_delta and candidate.py's
real admission path require (root must differ from baseline by exactly gate.FILES, nothing
more). The final codeSha256/migrationSha256 bound into the recipe and proof are still the
real full-tree values (gate.code_digest(ROOT), gate.common.digest(gate.common.migrations(
ROOT))), because those are what verify_rehearsal_evidence and check_schema_code_digest.py
actually compare against -- the same full-tree digest the re-run PG17 rehearsal now records.

Only syntax and a guarded, connection-free migration/model graph are executed.
Outputs go to the separate delivery tree; no binder or production CLI runs.
"""
import argparse
import ast
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from unittest.mock import patch

sys.dont_write_bytecode = True
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--source", required=True, type=Path)
parser.add_argument("--output-root", required=True, type=Path)
parser.add_argument("--base", default="edb73b60")
args = parser.parse_args()
ROOT, DELIVERY = args.source.resolve(), args.output_root.resolve()
assert ROOT != DELIVERY, "Checks must run from an independent frozen tree"
assert not str(DELIVERY).lower().startswith("d:\\teruisi-runtime"), "Private delivery tree required"
sys.path.insert(0, str(ROOT / "tools"))
import ai_schedule_thinking_cs_switch_addition as gate
import ai_web_search_settings_addition as later_gate  # generation 166, added on top of 165

LATER_FILES = set(later_gate.FILES)  # excluded only from the 163-to-165 closure scope below

ENV = {k: v for k, v in os.environ.items() if k.upper() in {
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA", "USERPROFILE"}}
ENV.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", GIT_TERMINAL_PROMPT="0")
REL = "docs/cs-switch-dingtalk-thinking-20261209"
OUT = DELIVERY / REL
OUT.mkdir(parents=True, exist_ok=True)


def run(command, timeout=60):
    result = subprocess.run(command, cwd=ROOT, env=ENV, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError("Code check failed: " + repr(command) + "\n" +
                           result.stderr.decode("utf8", "replace")[-5000:])
    return result.stdout


def write(name, data):
    file = OUT / name
    file.write_text(json.dumps(data, ensure_ascii=True, indent=2) + "\n", encoding="utf8", newline="\n")
    return REL + "/" + name, gate.common.sha(file)


assert run(["git", "status", "--porcelain"]).strip() == b"", "Frozen source must be clean"
commit = run(["git", "rev-parse", "HEAD"]).decode().strip()
files = {name: gate.common.sha(ROOT / name) for name in gate.CODE_FILES}
assert len(files) == len(gate.CODE_FILES)
code_sha = gate.code_digest(ROOT)
for name, digest in files.items():
    assert hashlib.sha256(run(["git", "show", "HEAD:" + name])).hexdigest() == digest, name
supplemental_names = ["backend/teruisi_backend/settings.py", "tools/check_schema_code_digest.py",
                      "tools/check_catalog_baselines.py", "tools/manual-maintenance-continuation.mjs",
                      "tools/postgres_no_key_backup.py", "tests/schema-addition-enumeration-consistency.test.mjs",
                      "tests/main-schema-release.test.mjs", "tests/manual-maintenance-continuation.test.mjs",
                      "tests/ai165-acl-catalog-boundary.py", "tools/ai_schedule_thinking_cs_switch_rehearsal.py",
                      "tools/ai_schedule_addition_catalog.py", "tools/publish-prepared-main.mjs",
                      REL + "/run-mandatory-checks-165-rebind.py"]
supplemental = {name: gate.common.sha(ROOT / name) for name in supplemental_names}
selected = list(dict.fromkeys([*files, *supplemental]))
groups = {suffix: [name for name in selected if Path(name).suffix == suffix]
          for suffix in (".py", ".mjs", ".ps1", ".psm1", ".json")}
for name in groups[".py"]: compile((ROOT / name).read_bytes(), name, "exec", dont_inherit=True)
print(json.dumps({"phase": "python-syntax", "files": len(groups[".py"])}), flush=True)
for name in groups[".mjs"]: run(["node", "--check", name])
print(json.dumps({"phase": "node-syntax", "files": len(groups[".mjs"])}), flush=True)
ps_results = []
with tempfile.TemporaryDirectory(prefix="ai-schedule-thinking-cs-switch-source-checks-") as scratch_name:
    scratch = Path(scratch_name)
    ps_files = groups[".ps1"] + groups[".psm1"]
    paths = scratch / "paths.json"
    paths.write_text(json.dumps([str(ROOT / p) for p in ps_files]), encoding="utf8")
    script = scratch / "parse.ps1"
    script.write_text("param([string]$InputFile)\n$ErrorActionPreference='Stop'\n"
        "$files=ConvertFrom-Json ([IO.File]::ReadAllText($InputFile))\n"
        "$count=0; foreach($file in $files){$e=$null;[void][Management.Automation.Language.Parser]::ParseFile($file,[ref]$null,[ref]$e);"
        "if(@($e).Count){throw ('Syntax refused: '+$file)};$count++}\n"
        "@{status='passed';files=$count;version=$PSVersionTable.PSVersion.ToString()}|ConvertTo-Json -Compress\n",
        encoding="utf-8-sig", newline="\r\n")
    for host in ("powershell.exe", "pwsh.exe"):
        executable = shutil.which(host)
        assert executable, "Required PowerShell host missing: " + host
        result = json.loads(run([executable, "-NoProfile", "-NonInteractive", "-File", str(script), str(paths)]))
        assert result["status"] == "passed" and result["files"] == len(ps_files)
        ps_results.append({"host": host, **result})
    print(json.dumps({"phase": "powershell-syntax", "hosts": ps_results}), flush=True)
    for name in groups[".json"]: gate.common.read(ROOT / name)
    archive = run(["git", "archive", args.base, "backend"])
    baseline = scratch / "baseline163"
    baseline.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar.getmembers():
            if not member.isfile() or "/migrations/" not in member.name or not member.name.endswith(".py"): continue
            target = baseline / member.name
            assert baseline in target.resolve().parents
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(tar.extractfile(member).read())
    before, current_full = gate.common.migrations(baseline), gate.common.migrations(ROOT)
    # Real full current tree now also has generation 166's own migration (0093), added after
    # 165 was finalized. Scope the 163-to-165 closure to what existed at 165's own time: drop
    # 166's migration before re-deriving the delta gate.source_delta itself requires.
    assert set(current_full) & LATER_FILES == LATER_FILES, "Expected generation166 migration present on disk"
    current = {p: v for p, v in current_full.items() if p not in LATER_FILES}
    assert set(current) == set(before) | set(gate.FILES)
    assert not set(before) & set(gate.FILES)
    assert all(current[p] == v for p, v in before.items())
    assert all(current[p] == v for p, v in gate.FILES.items())
    # gate.source_delta(root, baseline) requires root's own migration set to equal exactly
    # baseline | gate.FILES; call it against the 165-era view, not the real ROOT with 0093.
    scoped_root = scratch / "scoped165"
    for name, _ in current.items():
        target = scoped_root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    scoped_delta_sha = gate.source_delta(scoped_root, baseline)
    # The recipe/proof/rehearsal all bind the real full-tree digest (with 0093 present): this
    # is what verify_rehearsal_evidence and check_schema_code_digest.py actually compare.
    migration_sha = gate.common.digest(current_full)
    assert migration_sha != scoped_delta_sha, "Expected the full tree to differ from the 165-era scope once 0093 exists"
    project_nodes = {Path(p).parts[1] + "." + Path(p).stem for p in current_full if Path(p).stem != "__init__"}
    builtin = {"contenttypes.0001_initial", "contenttypes.0002_remove_content_type_name"}
    scoped165_nodes = {Path(p).parts[1] + "." + Path(p).stem for p in current if Path(p).stem != "__init__"}
    assert len(scoped165_nodes | builtin) == 165
    assert len((scoped165_nodes - set(gate.STEPS)) | builtin) == 163
    assert len(project_nodes | builtin) == 166  # real current tree: 165 generations + 0093
    settings_tree = ast.parse((ROOT / "backend/teruisi_backend/settings.py").read_bytes())
    installed = next(ast.literal_eval(n.value) for n in settings_tree.body if isinstance(n, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id == "INSTALLED_APPS" for t in n.targets))
    sys.path.insert(0, str(ROOT / "backend"))
    from django.conf import settings
    settings.configure(INSTALLED_APPS=installed, DATABASES={"default": {"ENGINE": "django.db.backends.dummy"}},
                       DEFAULT_AUTO_FIELD="django.db.models.BigAutoField", USE_TZ=True, SECRET_KEY="private-source-graph")
    from django.db.backends.base.base import BaseDatabaseWrapper
    import psycopg
    def no_connection(*unused, **kwargs): raise AssertionError("Database connection forbidden in source checks")
    with patch.object(BaseDatabaseWrapper, "ensure_connection", no_connection), patch.object(psycopg, "connect", no_connection):
        import django
        django.setup()
        from django.apps import apps
        from django.db.migrations.loader import MigrationLoader
        from django.db.migrations.state import ProjectState
        from django.db.migrations.autodetector import MigrationAutodetector
        loader = MigrationLoader(None)
        # The real on-disk graph at ROOT genuinely has 166 nodes now (0093 included); the
        # migration-graph/autodetector checks run against the real, current, full disk state.
        assert {".".join(n) for n in loader.disk_migrations} == project_nodes | builtin
        operations = {step: [type(op).__name__ for op in loader.disk_migrations[tuple(step.split(".", 1))].operations]
                      for step in gate.STEPS}
        assert all(op.reversible for step in gate.STEPS
                   for op in loader.disk_migrations[tuple(step.split(".", 1))].operations)
        gate.verify_defaults(loader.project_state(loader.graph.leaf_nodes()).apps)
        assert not MigrationAutodetector(loader.project_state(), ProjectState.from_apps(apps)).changes(graph=loader.graph)
    closure = {"status": "passed", "fromGeneration": 163, "toGeneration": 165, "baselineCommit": args.base,
               "migrationSha256": migration_sha, "stepFiles": gate.FILES, "added": sorted(set(current) - set(before)),
               "graphMigrationNodes": 166, "scoped165GraphMigrationNodes": 165, "operations": operations,
               "modelsMatchMigrationState": True, "databaseContacted": False, "installedParentVerified": False,
               "laterGenerationMigrationsExcludedFromScope": sorted(LATER_FILES),
               "scoped165DeltaSha256": scoped_delta_sha}
assert files == {name: gate.common.sha(ROOT / name) for name in gate.CODE_FILES}
assert supplemental == {name: gate.common.sha(ROOT / name) for name in supplemental}
execution = {"version": "teruisi-schema-mandatory-code-execution-v1", "checkedAt": datetime.now(timezone.utc).isoformat(),
             "baseCommit": commit, "productionTouched": False, "functionalValidationPerformed": False,
             "fullBackupOrRestorePerformed": False, "checks": sorted(gate.CHECKS), "codeSha256": code_sha,
             "migrationSha256": migration_sha, "sourceFiles": files, "supplementalSourceFiles": supplemental,
             "syntax": {"python": {"status": "passed", "files": groups[".py"]},
                        "node": {"status": "passed", "files": groups[".mjs"]},
                        "powershell": {"status": "passed", "files": ps_files, "hosts": ps_results}},
             "migrationClosure": closure, "jsonSyntax": {"status": "passed", "files": groups[".json"]},
             "executionScriptSha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
execution_path, execution_sha = write("ai-schedule-thinking-cs-switch-execution.json", execution)
rehearsal_name = gate.REHEARSAL_PATH
rehearsal_ref = {"path": rehearsal_name, "sha256": gate.common.sha(ROOT / rehearsal_name)}
proof = {"version": "ai-schedule-thinking-cs-switch-mandatory-code-checks-v1", "status": "code-checked",
         "checkedAt": execution["checkedAt"], "productionTouched": False, "functionalValidationPerformed": False,
         "fullBackupOrRestorePerformed": False, "generations": [163, 165], "parentVariants": [[163, 165]],
         "steps": list(gate.STEPS), "codeSha256": code_sha, "migrationSha256": migration_sha,
         "checks": sorted(gate.CHECKS), "evidence": {"path": execution_path, "sha256": execution_sha},
         "rehearsalEvidence": rehearsal_ref}
gate.verify_rehearsal_evidence(ROOT, proof)  # final full-tree binding must match the re-run rehearsal
proof_path, proof_sha = write("ai-schedule-thinking-cs-switch-checks.json", proof)
recipe = {"version": "teruisi-main-schema-recipe-v1", "additionKind": "AiScheduleThinkingAndCsSwitch",
          "fromGeneration": 163, "toGeneration": 165, "steps": list(gate.STEPS), "stepFiles": gate.FILES,
          "validation": proof_path, "validationSha256": proof_sha, "codeSha256": code_sha}
recipe_file = DELIVERY / "config/main-schema-releases/ai-0091-0092.json"
recipe_file.parent.mkdir(parents=True, exist_ok=True)
recipe_file.write_text(json.dumps(recipe, indent=2) + "\n", encoding="utf8", newline="\n")
print(json.dumps({"status": "code-checked", "codeFileCount": len(files), "codeSha256": code_sha,
                  "sourceCommit": commit, "checks": proof_path}), flush=True)
