#requires -Version 7.0
param([string]$ExamplesPath='')
$ErrorActionPreference='Stop'
$testScriptRoot=$PSScriptRoot
$testRoot=Join-Path ([IO.Path]::GetTempPath()) ('task-queue-alert-tests-'+[guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($testRoot)
# operations-system-watchdog.ps1 sets its own top-level $ProjectRoot (hardcoded
# to the main checkout) which, being dot-sourced, overwrites any same-named
# variable in this scope (PowerShell variable names are case-insensitive: that
# includes $projectRoot). Never cache a derived root in an ordinary variable
# across this dot-source; use $PSScriptRoot-relative paths directly, exactly
# like tests/operations-system-watchdog.test.ps1 does.
. (Join-Path (Split-Path -Parent $testScriptRoot) 'tools\operations-system-watchdog.ps1') -FunctionsOnly -Action Status

# As in operations-system-watchdog.test.ps1: extract the actual functions,
# replace only their dependency import, and mock all external effects. This
# prevents the inner dot-source from overwriting the mock DWS/identity functions.
$alertScript=Join-Path (Split-Path -Parent $testScriptRoot) 'tools\n8n-manual-action-alert.ps1'
$parseErrors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile($alertScript,[ref]$null,[ref]$parseErrors)
if($parseErrors.Count){throw ($parseErrors.Message -join '; ')}
foreach($name in @('Get-TaskQueueAlertContent','Invoke-ManualActionAlert')){
  $definition=$ast.Find({param($n)$n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq $name},$true)
  if(-not $definition){throw 'alert function missing'}
  $source=$definition.Extent.Text
  if($name -ceq 'Invoke-ManualActionAlert'){
    $import=". (Join-Path `$PSScriptRoot 'operations-system-watchdog.ps1') -FunctionsOnly -Action Status"
    if([regex]::Matches($source,[regex]::Escape($import)).Count -ne 1){throw 'dependency import shape changed'}
    $source=$source.Replace($import,'# Dependencies loaded by the test harness; identity and DWS are mocks.')
  }
  Invoke-Expression $source
}

$script:checks=0;$script:sends=0;$script:identities=0
$script:identityFails=$false;$script:sendFails=$false;$script:lastArguments=@();$script:activeRoot=''
function Assert-Alert($Condition,[string]$Message){if(-not $Condition){throw $Message};$script:checks++}
function Encode-Alert($Payload){[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -InputObject $Payload -Compress -Depth 4)))}
function New-TaskPayload {
  @{ruleKey='tmall-yijiu-daily';planDate='2026-12-05';logicalRunId='11111111-1111-4111-8111-111111111111';attemptId='22222222-2222-4222-8222-222222222222';errorClass='MANUAL_ACTION_CHALLENGE'}
}
function Get-WatchRecipient {
  $script:identities++
  if($script:identityFails){throw 'owner_mismatch'}
  return @{profile='fixture';user='fixture-user';bot='fixture-bot'}
}
function Invoke-WatchDws([string[]]$Arguments){
  $script:sends++;$script:lastArguments=$Arguments
  $states=@(Get-ChildItem -LiteralPath $script:activeRoot -Filter '*.json' | ForEach-Object { [IO.File]::ReadAllText($_.FullName)|ConvertFrom-Json })
  Assert-Alert (@($states|Where-Object status -CEQ 'sending').Count -ge 1) 'must persist sending before the single mock DWS call'
  if($script:sendFails){throw 'synthetic unknown delivery PRIVATE_SECRET'}
  return @{ok=$true;result=@{success=$true;errorCode=0;result=@{processQueryKey='fixture';invalidStaffIdList=@();flowControlledStaffIdList=@()}}}
}
function Preview-Task($Payload,[string]$Root){Invoke-ManualActionAlert (Encode-Alert $Payload) $false $Root $true}
function Execute-Task($Payload,[string]$Root){$script:activeRoot=$Root;Invoke-ManualActionAlert (Encode-Alert $Payload) $true $Root $true}
function Assert-Invalid($Payload){
  $caught=$false
  try{[void](Preview-Task $Payload (Join-Path $testRoot 'invalid'))}catch{$caught=$_.Exception.Message -ceq 'invalid_payload'}
  Assert-Alert $caught 'invalid schema must fail before identity/send'
}

try{
  $previewRoot=Join-Path $testRoot 'preview-must-not-exist'
  $tmall=Preview-Task (New-TaskPayload) $previewRoot
  Assert-Alert ($tmall.status -ceq 'local_preview' -and -not $tmall.executed -and $tmall.exitCode -eq 0) 'preview contract'
  Assert-Alert ($tmall.message.Contains('天猫-志高亿玖专卖店') -and $tmall.message.Contains('出现验证码或安全验证')) 'known Tmall message'
  Assert-Alert ($tmall.message.Contains('打开该店铺的浏览器') -and $tmall.message.Contains('处理后到 运行记录 点「重新排队」')) 'task-table action wording'
  Assert-Alert ($tmall.message -match '上海时间：\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}') 'Shanghai time format'
  $payload=New-TaskPayload;$payload.ruleKey='jd-promotion-cutmeat-daily';$payload.errorClass='JD_PROMOTION_LOGIN_MANUAL_ACTION'
  $jd=Preview-Task $payload $previewRoot
  Assert-Alert ($jd.message.Contains('京东推广 / 志高切肉机旗舰店') -and $jd.message.Contains('店铺登录或身份验证需要人工处理')) 'known JD message'
  $payload.ruleKey='unknown-rule';$payload.errorClass='UNKNOWN_VALID_REASON'
  $unknown=Preview-Task $payload $previewRoot
  Assert-Alert ($unknown.status -ceq 'local_preview' -and $unknown.message.Contains('未登记链路/店铺') -and $unknown.message.Contains('本轮任务已暂停，需要人工核查')) 'unknown codes must still preview'
  $payload=New-TaskPayload;$payload.errorClass='PRIVATE_RAW_EXCEPTION <url and token>'
  $freeText=Preview-Task $payload $previewRoot
  Assert-Alert ($freeText.status -ceq 'local_preview' -and $freeText.message.Contains('本轮任务已暂停，需要人工核查') -and -not $freeText.message.Contains('PRIVATE_RAW_EXCEPTION')) 'malformed error text must normalize without leaking'
  Assert-Alert ($script:sends -eq 0 -and $script:identities -eq 0 -and -not (Test-Path -LiteralPath $previewRoot)) 'preview must not resolve recipients, send or write state'
  foreach($message in @($tmall.message,$jd.message,$unknown.message,$freeText.message)){
    Assert-Alert ($message -notmatch 'n8n|execution|等下一轮定时|不要手动重跑') 'no legacy wording in task mode'
  }

  # All live ruleKeys must have a name matching the actual account registry.
  # $ProjectRoot was overwritten by the dot-source above (see the note near the
  # top): resolve this worktree's root fresh instead of trusting any cached var.
  $repoRoot=Split-Path -Parent $testScriptRoot
  $rules=([IO.File]::ReadAllText((Join-Path $repoRoot 'backend\workflow\autoimport_rules.json'))|ConvertFrom-Json).rules
  $stores=@()
  foreach($file in @('config\jd-store-accounts.json','config\tmall-store-accounts.json')){
    $stores+=@(([IO.File]::ReadAllText((Join-Path $repoRoot $file))|ConvertFrom-Json).stores)
  }
  foreach($rule in $rules){
    $payload=New-TaskPayload;$payload.ruleKey=$rule.ruleKey
    $result=Preview-Task $payload $previewRoot
    if($rule.accountKey -ceq 'jackyun-main'){
      # jackyun-main (docs/jackyun-daily-task-queue-20261206/方案.md §4 补写
      # "监控方案甲"): the one Jackyun ERP account, not a JD/Tmall storefront
      # -- it has no entry in either store registry file, so this checks the
      # fixed "吉客云" wording instead of a registry shopName match.
      Assert-Alert $result.message.Contains('吉客云') ('rule name missing: '+$rule.ruleKey)
      continue
    }
    $store=@($stores|Where-Object storeKey -CEQ $rule.accountKey)
    Assert-Alert ($store.Count -eq 1 -and $result.message.Contains($store[0].shopName)) ('rule name missing: '+$rule.ruleKey)
  }
  # Every currently mapped code must resolve to its static, non-generic hint.
  $contentDefinition=$ast.Find({param($n)$n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq 'Get-TaskQueueAlertContent'},$true)
  $reasonTable=[regex]::Match($contentDefinition.Extent.Text,'(?s)\$taskReasons=@\{(.*?)\r?\n  \}').Groups[1].Value
  $codes=[regex]::Matches($reasonTable,"'([A-Z_]+)'=")|ForEach-Object {$_.Groups[1].Value}
  Assert-Alert ($codes.Count -ge 31) 'reason coverage table unexpectedly shrank'
  foreach($code in $codes){
    $payload=New-TaskPayload;$payload.errorClass=$code;$result=Preview-Task $payload $previewRoot
    Assert-Alert ($result.status -ceq 'local_preview' -and ($code -ceq 'TERMINAL_MANUAL_ACTION' -or -not $result.message.Contains('原因：本轮任务已暂停，需要人工核查'))) ('reason mapping missing: '+$code)
  }
  $payload=New-TaskPayload;$payload.extra='PRIVATE_RAW';Assert-Invalid $payload
  $payload=New-TaskPayload;$payload.planDate='2026-02-30';Assert-Invalid $payload
  $payload=New-TaskPayload;$payload.logicalRunId='run-1';Assert-Invalid $payload
  $payload=New-TaskPayload;$payload.attemptId="22222222-2222-4222-8222-222222222222`n";Assert-Invalid $payload
  $payload=New-TaskPayload;$payload.ruleKey='unknown rule free text';Assert-Invalid $payload
  $payload=New-TaskPayload;[void]$payload.Remove('errorClass');Assert-Invalid $payload
  Assert-Invalid @((New-TaskPayload))

  # Use the actual shared delivery state machine and real local files/Mutex.
  $payload=New-TaskPayload;$sendRoot=Join-Path $testRoot 'sent'
  $result=Execute-Task $payload $sendRoot
  Assert-Alert ($result.status -ceq 'sent' -and $result.executed -and $script:sends -eq 1) 'first delivery'
  Assert-Alert (($script:lastArguments[0..3] -join ' ') -ceq 'chat +messages-send --as bot' -and $script:lastArguments -contains '--users' -and $script:lastArguments -notcontains '--groups') 'verified bot sends only to owner user'
  $result=Execute-Task $payload $sendRoot
  Assert-Alert ($result.status -ceq 'sent' -and $result.suppressed -and $script:sends -eq 1) 'same attempt is suppressed'
  $payload.errorClass='MANUAL_ACTION_LOCKED';$result=Execute-Task $payload $sendRoot
  Assert-Alert ($result.suppressed -and $script:sends -eq 1) 'cause changes do not bypass dedup'
  $payload.attemptId='33333333-3333-4333-8333-333333333333';$result=Execute-Task $payload $sendRoot
  Assert-Alert ($result.status -ceq 'sent' -and $script:sends -eq 2) 'operator requeue permits one new send'
  $payload.planDate='2026-12-06';$result=Execute-Task $payload $sendRoot
  Assert-Alert ($script:sends -eq 3) 'another planDate is independent'

  $script:sendFails=$true;$payload=New-TaskPayload;$unknownRoot=Join-Path $testRoot 'unknown'
  $result=Execute-Task $payload $unknownRoot
  Assert-Alert ($result.status -ceq 'unknown' -and $script:sends -eq 4) 'ambiguous send persists unknown'
  $result=Execute-Task $payload $unknownRoot
  Assert-Alert ($result.suppressed -and $script:sends -eq 4) 'unknown never replays'
  $script:sendFails=$false
  $sendingRoot=Join-Path $testRoot 'interrupted';[void][IO.Directory]::CreateDirectory($sendingRoot)
  $key=(Get-TaskQueueAlertContent ([pscustomobject]$payload)).key
  Write-WatchJson (Join-Path $sendingRoot ($key+'.json')) @{version=1;key=$key;status='sending'}
  $result=Execute-Task $payload $sendingRoot
  Assert-Alert ($result.status -ceq 'unknown' -and $result.suppressed -and $script:sends -eq 4) 'interrupted sending never replays'

  $script:identityFails=$true;$identityRoot=Join-Path $testRoot 'identity'
  $result=Execute-Task $payload $identityRoot
  Assert-Alert ($result.status -ceq 'identity_failed' -and $script:sends -eq 4) 'identity failure cannot send'
  $script:identityFails=$false;$result=Execute-Task $payload $identityRoot
  Assert-Alert ($result.status -ceq 'sent' -and $script:sends -eq 5) 'explicit new invocation may recheck pre-send identity failure'
  $saved=[IO.File]::ReadAllText((Join-Path $unknownRoot ($key+'.json')))
  Assert-Alert ($saved -notmatch 'PRIVATE_SECRET|fixture-user|fixture-bot|PRIVATE_RAW|专卖店') 'delivery state excludes sensitive/free text'

  # Old n8n v1/v2 keep their original schemas, hints and strict unknown refusal.
  $v1=@{version=1;workflowId='TmallYiyongDaily2026';logicalExecutionId='123';failedExecutionId='124';code='manual_action_challenge'}
  $legacy=Invoke-ManualActionAlert (Encode-Alert $v1) $false $previewRoot
  Assert-Alert ($legacy.status -ceq 'local_preview' -and $legacy.message.Contains('天猫亿用') -and $legacy.message.Contains('等下一轮定时，不要手动重跑')) 'n8n v1 unchanged'
  $v1.code='unknown_reason';$refused=$false
  try{[void](Invoke-ManualActionAlert (Encode-Alert $v1) $false $previewRoot)}catch{$refused=$_.Exception.Message -ceq 'invalid_payload'}
  Assert-Alert $refused 'n8n v1 must still reject unknown codes'
  $v2=@{version=2;kind='schedule_watch';workflowId='N8nScheduleWatch';code='schedule_missing_execution';anchorEpoch=1796428800;executionId=''}
  $legacy=Invoke-ManualActionAlert (Encode-Alert $v2) $false $previewRoot
  Assert-Alert ($legacy.status -ceq 'local_preview' -and $legacy.message.Contains('n8n 外部巡检')) 'n8n v2 unchanged'
  $v2.code='unknown_reason';$refused=$false
  try{[void](Invoke-ManualActionAlert (Encode-Alert $v2) $false $previewRoot)}catch{$refused=$_.Exception.Message -ceq 'invalid_payload'}
  Assert-Alert $refused 'n8n v2 must still reject unknown codes'

  # Real CLI parameter routing in preview mode; no -Execute and no DWS call.
  # Capture via redirection and read back as UTF-8 explicitly: the `&` operator
  # decodes a child process's stdout using the console's inherited codepage
  # (GB2312 on this host), which truncates/corrupts the Chinese message even
  # though the child script sets [Console]::OutputEncoding to UTF-8 itself.
  $pwsh=(Get-Process -Id $PID).Path
  $cliOutPath=Join-Path $testRoot 'cli-stdout.txt'
  $cliProcess=Start-Process -FilePath $pwsh -ArgumentList @('-NoProfile','-NonInteractive','-File',$alertScript,'-TaskQueue','-PayloadBase64',(Encode-Alert (New-TaskPayload)),'-StateRoot',$previewRoot) -RedirectStandardOutput $cliOutPath -NoNewWindow -PassThru -Wait
  $cli=[IO.File]::ReadAllText($cliOutPath,[Text.UTF8Encoding]::new($false))
  Assert-Alert ($cliProcess.ExitCode -eq 0 -and ($cli|ConvertFrom-Json).status -ceq 'local_preview' -and -not (Test-Path -LiteralPath $previewRoot)) 'TaskQueue CLI preview routing'
  if($ExamplesPath){
    $examples=@('# 发送通道修复：ps1 local_preview 示例','', '真实执行 ps1 任务表 preview 路径；DWS 和身份发送均为替身，未真实发送。','')
    foreach($item in @(@('天猫',$tmall.message),@('京东',$jd.message),@('未知规则及原因',$unknown.message))){$examples+=@(('## '+$item[0]),'','```text',$item[1],'```','')}
    [IO.File]::WriteAllText([IO.Path]::GetFullPath($ExamplesPath),($examples -join "`n"),[Text.UTF8Encoding]::new($false))
  }
  @{ok=$true;checks=$script:checks;mockSends=$script:sends}|ConvertTo-Json -Compress
}finally{
  # testRoot is a freshly created, absolute OS temp child; do not follow links.
  if([IO.Path]::GetDirectoryName($testRoot) -ne [IO.Path]::GetTempPath().TrimEnd('\','/')){throw 'unexpected test cleanup root'}
  Remove-Item -LiteralPath $testRoot -Recurse -Force
}
