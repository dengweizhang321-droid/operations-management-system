# 一次性生产维护：刷新 PostgreSQL 统计信息并放宽自动 ANALYZE 触发阈值。
# 只读业务数据、不改任何表数据，不停服、不重启；须用户明确授权后执行。
# 1) autovacuum_analyze_scale_factor 0.1 -> 0.02：大表约 2% 变化即自动刷新统计，
#    避免异常关机清零计数器后，大表永远攒不到 10% 而统计停在数月前。
# 2) 立即对全库执行 ANALYZE，修正当前过期的统计（库存快照直方图仍停在 2026-07）。
$ErrorActionPreference = "Stop"
$runtime = "D:\teruisi-runtime\django-sales"
$payload = Get-Content (Join-Path $runtime "secrets\credentials.dpapi.json") -Raw | ConvertFrom-Json
$secure = ConvertTo-SecureString ([string]$payload.postgresSuperuser)
$env:PGPASSWORD = [System.Management.Automation.PSCredential]::new("x", $secure).GetNetworkCredential().Password
$env:PGCLIENTENCODING = "UTF8"
$psql = Join-Path $runtime "postgresql-17.11\bin\psql.exe"
$sql = @'
ALTER SYSTEM SET autovacuum_analyze_scale_factor = 0.02;
SELECT pg_reload_conf();
SET statement_timeout = 0;
\timing on
ANALYZE;
\timing off
SHOW autovacuum_analyze_scale_factor;
SELECT relname, greatest(last_analyze, last_autoanalyze) AS analyzed
FROM pg_stat_user_tables
WHERE relname IN ('netshop_rows', 'inventory_stock_lines', 'inventory_age_lines', 'market_ranking_entries', 'market_master_audit_logs')
ORDER BY relname;
'@
try {
  $sql | & $psql -h 127.0.0.1 -p 5432 -U postgres -d teruisi_sales -X -v ON_ERROR_STOP=1
  if ($LASTEXITCODE -ne 0) { throw "psql 退出码 $LASTEXITCODE" }
} finally {
  Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
}
