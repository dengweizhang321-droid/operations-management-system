#requires -Version 7.0
[CmdletBinding()]
param(
  [Parameter(Mandatory)][ValidateLength(1,8192)][ValidatePattern('^[A-Za-z0-9+/]+={0,2}$')][string]$PayloadBase64,
  [switch]$Execute,
  [switch]$TaskQueue,
  [string]$StateRoot=(Join-Path $env:LOCALAPPDATA 'TERUISI\n8n-manual-action-alert')
)
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)

function Get-TaskQueueAlertContent($Payload){
  # Claim response: autoimport.py returns ruleKey/planDate/logicalRunId/attemptId;
  # automation_models.py stores UUIDField IDs and DateField plan_date.
  $fields=@('ruleKey','planDate','logicalRunId','attemptId','errorClass')
  if($Payload -isnot [pscustomobject] -or @($Payload.PSObject.Properties).Count -ne $fields.Count -or @($Payload.PSObject.Properties.Name|Where-Object {$_ -cnotin $fields}).Count){throw 'invalid_payload'}
  if($Payload.ruleKey -isnot [string] -or $Payload.ruleKey -cnotmatch '^[a-z0-9][a-z0-9-]{0,63}\z'){throw 'invalid_payload'}
  $date=[DateTime]::MinValue
  if($Payload.planDate -isnot [string] -or $Payload.planDate -cnotmatch '^\d{4}-\d{2}-\d{2}\z' -or -not [DateTime]::TryParseExact($Payload.planDate,'yyyy-MM-dd',[Globalization.CultureInfo]::InvariantCulture,[Globalization.DateTimeStyles]::None,[ref]$date)){throw 'invalid_payload'}
  foreach($id in @($Payload.logicalRunId,$Payload.attemptId)){
    if($id -isnot [string] -or $id -cnotmatch '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\z'){throw 'invalid_payload'}
  }
  if($Payload.errorClass -isnot [string] -or $Payload.errorClass.Length -gt 512){throw 'invalid_payload'}
  # Invalid free text is normalized too; only static table text can be shown.
  $code=if($Payload.errorClass -cmatch '^[A-Z][A-Z0-9_]{0,119}\z'){$Payload.errorClass}else{'UNKNOWN_REASON'}
  $taskRules=@{
    'jd-logistics-daily'='京东物流 / 志高商用设备旗舰店'
    'jd-promotion-equipment-daily'='京东推广 / 志高商用设备旗舰店'
    'jd-promotion-cutmeat-daily'='京东推广 / 志高切肉机旗舰店'
    'jd-market-ranking-daily'='京东市场榜单 / 志高商用洗碗机旗舰店'
    'jd-cs-equipment-daily'='京东客服 / 志高商用设备旗舰店'
    'jd-cs-chudian-daily'='京东客服 / 志高商用厨电旗舰店'
    'jd-cs-dishwasher-daily'='京东客服 / 志高商用洗碗机旗舰店'
    'jd-cs-cutmeat-daily'='京东客服 / 志高切肉机旗舰店'
    'jd-products-equipment-daily'='京东商品 / 志高商用设备旗舰店'
    'jd-products-chudian-daily'='京东商品 / 志高商用厨电旗舰店'
    'jd-products-cutmeat-daily'='京东商品 / 志高切肉机旗舰店'
    'jd-products-dishwasher-daily'='京东商品 / 志高商用洗碗机旗舰店'
    'tmall-yijiu-daily'='天猫每日导入 / 天猫-志高亿玖专卖店'
    'tmall-lili-daily'='天猫每日导入 / 天猫-志高丽力专卖店'
    'tmall-tuofeng-daily'='天猫每日导入 / 天猫-志高拓丰专卖店'
    'tmall-cuizhiwang-daily'='天猫每日导入 / 天猫-志高炊之王专卖店'
    'tmall-masitu-daily'='天猫每日导入 / 天猫-志高马思图专卖店'
    'tmall-yiyong-daily'='天猫每日导入 / 天猫-志高亿用专卖店'
    'jackyun-daily'='吉客云五表'
  }
  $taskHints=@{
    'generic'=@('本轮任务已暂停，需要人工核查','到运行记录查看该任务，核查店铺登录、验证或活动清单，按原恢复入口处理')
    'challenge'=@('出现验证码或安全验证，需要人工在页面上通过','打开该店铺的浏览器，人工完成验证码或安全验证')
    'credential'=@('本机加密凭据缺失、损坏或被平台拒绝','核对并重新录入该店铺的本机凭据，确认平台接受后再恢复')
    'locked'=@('登录或操作被平台限流、暂时锁定','等待平台限制解除，避免反复尝试登录或提交')
    'identity'=@('页面店铺或账号身份与计划不符','核对任务绑定店铺与当前登录身份，使用该店铺对应的浏览器')
    'submitUnknown'=@('业务点击或提交结果未决，远端可能已受理','先核查远端任务与本地活动清单，按原恢复入口处理，禁止直接重复提交')
    'session'=@('登录态缺失或已失效，需要人工登录','打开该店铺的浏览器完成人工登录，确认进入目标店铺页面')
    'loginPending'=@('登录状态在限定时间内未能确认','打开该店铺的浏览器，核查登录页面和控件，完成登录或验证')
    'content'=@('已下载文件或汇总内容未通过校验','核对该店铺本地活动清单与已下载文件，按原恢复入口处理，避免重复下载或提交')
    'source'=@('来源数据尚未就绪','核查来源平台的数据发布时间，确认数据已就绪后再恢复')
    'loginGate'=@('店铺登录或身份验证需要人工处理','打开该店铺的浏览器核查登录和身份验证；遇验证码则完成验证，凭据被拒则重新录入，锁定则等待解除')
    'customerGate'=@('登录闸发现验证码、凭据被拒或临时锁定','打开该店铺的浏览器核查登录闸；完成验证码、重新录入被拒凭据，或等待平台解除锁定')
    'taskLost'=@('下载任务已失败、丢失或存在多个候选，无法自动恢复','核对该店铺下载中心与本地活动清单，按原恢复入口处理，禁止猜测接管或重复建任务')
    'jackyunLoginGate'=@('吉客云登录失败、验证码、凭据被拒或锁定、专用浏览器未完成首次登录配置','打开吉客云专用浏览器登录或完成验证')
    'jackyunImportUnknown'=@('原导入结果或规则版本无法确认，需人工核对','到数据导入页核对导入结果后重新排队')
  }
  $taskReasons=@{
    'TERMINAL_MANUAL_ACTION'='generic'
    'MANUAL_ACTION_CHALLENGE'='challenge'
    'MANUAL_ACTION_CREDENTIAL'='credential'
    'MANUAL_ACTION_LOCKED'='locked'
    'MANUAL_ACTION_IDENTITY'='identity'
    'MANUAL_ACTION_SUBMIT_UNKNOWN'='submitUnknown'
    'MANUAL_ACTION_SOURCE_NOT_READY'='source'
    'MANUAL_ACTION_SESSION_ABSENT'='session'
    'MANUAL_ACTION_LOGIN_PENDING'='loginPending'
    'MANUAL_ACTION_CONTENT_INVALID'='content'
    'JD_LOGISTICS_LOGIN_CHALLENGE_MANUAL_ACTION'='challenge'
    'JD_LOGISTICS_LOGIN_CREDENTIAL_REJECTED_MANUAL_ACTION'='credential'
    'JD_LOGISTICS_LOGIN_CREDENTIAL_UNAVAILABLE_MANUAL_ACTION'='credential'
    'JD_LOGISTICS_LOGIN_LOCKED_MANUAL_ACTION'='locked'
    'JD_LOGISTICS_LOGIN_SUBMISSION_UNKNOWN_MANUAL_ACTION'='submitUnknown'
    'JD_LOGISTICS_LOGIN_NOT_COMPLETED_MANUAL_ACTION'='loginPending'
    'JD_LOGISTICS_LOGIN_FORM_NOT_READY_MANUAL_ACTION'='loginPending'
    'JD_LOGISTICS_LOGIN_CONTROL_AMBIGUOUS'='loginPending'
    'JD_LOGISTICS_LOGIN_ORIGIN_REJECTED'='identity'
    'JD_LOGISTICS_LOGIN_STORE_MISMATCH'='identity'
    'JD_LOGISTICS_LOGIN_REQUIRED'='session'
    'JD_PROMOTION_LOGIN_MANUAL_ACTION'='loginGate'
    'JD_PROMOTION_DOWNLOAD_TASK_LOST_MANUAL_ACTION'='taskLost'
    'JD_PROMOTION_DOWNLOAD_TASK_UNRESOLVED_MANUAL_ACTION'='submitUnknown'
    'JD_MARKET_LOGIN_MANUAL_ACTION'='loginGate'
    'JD_PRODUCTS_LOGIN_MANUAL_ACTION'='loginGate'
    'PAGE_STORE_IDENTITY_MISMATCH_MANUAL_ACTION'='identity'
    'STORE_REGISTRY_MISMATCH_MANUAL_ACTION'='identity'
    'PLAN_STORE_IDENTITY_MISMATCH_MANUAL_ACTION'='identity'
    'JD_IDENTITY_RATE_LIMIT_MANUAL_ACTION'='locked'
    'LOGIN_GATE_MANUAL_ACTION'='customerGate'
    'MANUAL_ACTION_LOGIN_REQUIRED'='jackyunLoginGate'
    'MANUAL_ACTION_IMPORT_RESULT_UNKNOWN'='jackyunImportUnknown'
  }
  # Deliberate difference from n8n v1/v2: unknown task-table codes still
  # alert with fixed generic wording; automatic monitoring must not drop them.
  $label=if($taskRules.ContainsKey($Payload.ruleKey)){$taskRules[$Payload.ruleKey]}else{'自动导入任务（未登记链路/店铺）'}
  $kind=if($taskReasons.ContainsKey($code)){$taskReasons[$code]}else{'generic'}
  $hint=$taskHints[$kind]
  $key=Get-WatchTextHash ("task-queue-v1|$($Payload.ruleKey)|$($Payload.planDate)|$($Payload.logicalRunId)|$($Payload.attemptId)")
  $message=@('【运营自动化】需要人工处理',('流程：'+$label),('上海时间：'+[DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(8)).ToString('yyyy-MM-dd HH:mm:ss')),('原因：'+$hint[0]),('请你处理：'+$hint[1]),'下一步：处理后到 运行记录 点「重新排队」') -join "`n"
  return @{key=$key;message=$message}
}

function Invoke-ManualActionAlert([string]$EncodedPayload,[bool]$SendEnabled,[string]$AlertRoot,[bool]$TaskQueueMode=$false){
  # Function scope contains the watchdog's script parameters and variables.
  # FunctionsOnly returns before Status/Check/install/state operations.
  . (Join-Path $PSScriptRoot 'operations-system-watchdog.ps1') -FunctionsOnly -Action Status
  $workflows=@{
    J8kY2mQ5vR7sT4pN='吉客云五表'; JdN8nM3uL7tI2026='京东多店铺'; JdN8nSilentCopy2026='京东多店铺静默'
    JdMarketDaily2026='京东市场榜单'; JdMarketSilentCopy2026='京东市场榜单静默'
    JdPromotionDaily2026='京东推广设备店'; JdPromotionCutMeat2026='京东推广切肉机店'
    M4xY8kQ2vR6sT9pC='天猫亿久'; TmallLiliDaily2026='天猫丽力'; TmallTuofengDaily2026='天猫拓丰'
    TmallCuizhiwangDaily2026='天猫炊之王'; TmallMasituDaily2026='天猫马思图'; TmallYiyongDaily2026='天猫亿用'
    JdCustomerService2026='京东客服设备店'; JdCustomerServiceCutMeat2026='京东客服切肉机店'
    JdCustomerServiceChudian2026='京东客服厨电店'; JdCustomerServiceDishwasher2026='京东客服洗碗机店'
    JdLogisticsDaily2026='京东物流'
  }
  # No remote/raw exception text or caller-provided label enters the message.
  # Each key is one cause, so the message says what to actually do. The generic
  # terminal_manual_action remains the fallback for an unclassified failure.
  # Keys must stay identical to the classifier's allowlist in
  # tools/n8n-hourly-retry-policy.mjs: an unknown code is rejected as
  # invalid_payload and no alert goes out at all.
  $hints=@{
    terminal_manual_action=@('原流程已停止自动重试，需核查失败原因','到 n8n 打开原 execution，按失败节点说明处理登录、验证或来源问题；确认原状态后再恢复')
    manual_action_challenge=@('出现验证码或安全验证，需要人工在页面上通过','打开该店铺的浏览器，人工完成验证码或安全验证；通过后等下一轮定时，不要手动重跑')
    manual_action_credential=@('本机加密凭据缺失、损坏或被平台拒绝','重新录入该店铺的本机凭据后再恢复；这一类不是扫码能解决的，不要反复重跑')
    manual_action_locked=@('登录或操作被平台限流、暂时锁定','先不要重试，等平台限制解除后再跑下一轮；反复尝试会延长锁定')
    manual_action_identity=@('页面店铺或账号身份与计划不符','核对该流程绑定的店铺与当前登录身份；不要在另一个店铺的 Profile 上重试')
    manual_action_submit_unknown=@('业务点击或提交结果未决，远端可能已受理','先核查远端是否已生成任务或数据，再决定下一步；禁止直接重发，会造成重复')
    manual_action_source_not_ready=@('来源数据尚未就绪','等来源平台发布当日数据后再跑；这不是本机故障，不需要处理登录')
    manual_action_session_absent=@('登录态缺失或已失效，需要人工登录','打开该店铺的浏览器完成人工登录，确认进入目标页面后再恢复')
    manual_action_login_pending=@('登录状态在限定时间内未确认，多为页面加载慢','通常下一轮定时会自行恢复，一般不需要处理登录；连续多轮同样失败再去核查会话')
    manual_action_content_invalid=@('已下载文件或汇总内容未通过确定性校验，重试只会得到相同结果','到 n8n 打开原 execution 查看失败节点，核对该店铺本地活动清单与已下载文件；不要反复重跑，也不要重新登录')
    manual_action_repeated_failure=@('同一节点的同一错误已连续出现 4 次，已停止每小时自动重试','到 n8n 打开失败 execution 查看错误并处理根因；处理后从原工作流手动运行一次，成功即自动清零计数；不要反复重跑，也不要重新登录')
    execution_mode_not_automatic=@('本次触发方式不参与自动重试','到 n8n 查看原 execution 与业务状态，确认下一步人工处理方式')
    retry_dispatch_result_unknown=@('重试 Webhook 派发结果未知，可能已受理','核查该流程最近的 execution 与原计划；禁止直接再次派发')
    retry_context_wait_expired_manual_action=@('等待原计划核验已达 72 小时上限','核查原计划为何未完成，按原恢复入口处理，禁止盲目重跑')
    retry_context_unverified_manual_action=@('原计划无法核验','检查共享 helper 和原计划证据，再按原恢复入口处理')
    retry_reservation_result_unknown_manual_action=@('重试名额预留结果未知','核查是否已有重试被受理；禁止直接再次派发')
    retry_already_reserved_or_unverified_manual_action=@('名额已被占用或校验不通过','核查已有 execution 和预留证据，再决定恢复方式')
  }
  $decodedPayload=[Text.UTF8Encoding]::new($false,$true).GetString([Convert]::FromBase64String($EncodedPayload))
  $payload=if($TaskQueueMode){ConvertFrom-Json -InputObject $decodedPayload -NoEnumerate}else{$decodedPayload|ConvertFrom-Json}
  if($payload -isnot [pscustomobject]){throw 'invalid_payload'}
  if($TaskQueueMode){
    $taskContent=Get-TaskQueueAlertContent $payload
    $key=$taskContent.key;$message=$taskContent.message
  }elseif($payload.version -eq 2){
    # The external read-only monitor has no execution ID when a schedule never ran.
    # Keep a separate schema/key; never fabricate an execution for the v1 sender.
    $fields=@('version','kind','workflowId','code','anchorEpoch','executionId')
    if($payload.code -ceq 'error_workflow_failed'){$fields+=@('failureCount')}
    if(($payload.version -isnot [int] -and $payload.version -isnot [long]) -or @($payload.PSObject.Properties).Count -ne $fields.Count -or @($payload.PSObject.Properties.Name|Where-Object {$_ -cnotin $fields}).Count -or $payload.kind -cne 'schedule_watch'){throw 'invalid_payload'}
    $watchHints=@{
      schedule_not_ready='定时流程未就绪：启用状态、已发布版本或本调度周期 execution 存在缺口'
      schedule_inactive='声明了定时调度，但流程不存在、已归档或未启用'
      schedule_unpublished='声明了定时调度，但没有已发布版本'
      schedule_missing_execution='最近一个已到期调度窗口内没有定时 execution'
      schedule_invalid='目录中的调度规则无法核验，不能判断是否漏跑'
      error_workflow_missing='已启用流程没有配置错误工作流；共享错误流自身需靠外部巡检'
      error_workflow_failed='共享错误工作流最近 24 小时有失败执行'
      inspection_unavailable='巡检无法完整读取目录或 n8n 元数据，不能视为正常'
    }
    $workflow=$payload.workflowId; $code=$payload.code; $failed=$payload.executionId
    if($workflow -isnot [string] -or $workflow -cnotmatch '^[A-Za-z0-9_-]{1,128}$' -or $code -isnot [string] -or $code -cnotin @($watchHints.Keys) -or $failed -isnot [string] -or ($failed -ne '' -and $failed -cnotmatch '^[1-9][0-9]{0,19}$') -or ($code -ceq 'error_workflow_failed' -and -not $failed)){throw 'invalid_payload'}
    if(($payload.anchorEpoch -isnot [int] -and $payload.anchorEpoch -isnot [long]) -or $payload.anchorEpoch -lt 0 -or $payload.anchorEpoch -gt 4102444800){throw 'invalid_payload'}
    if($code -ceq 'error_workflow_failed'){
      if(($payload.failureCount -isnot [int] -and $payload.failureCount -isnot [long]) -or $payload.failureCount -lt 1 -or $payload.failureCount -gt 1000){throw 'invalid_payload'}
      $watchHints[$code]="最近 24 小时发生 $($payload.failureCount) 次失败"
    }
    $anchor=[DateTimeOffset]::FromUnixTimeSeconds($payload.anchorEpoch).ToOffset([TimeSpan]::FromHours(8)).ToString('yyyy-MM-dd HH:mm:ss')
    $label=if($workflows.ContainsKey($workflow)){$workflows[$workflow]}elseif($workflow -ceq 'TeruisiHourlyRetry2026'){'每小时安全重试错误流'}elseif($workflow -ceq 'TmallWarehouseDaily2026'){'天猫入仓监控'}elseif($workflow -ceq 'N8nScheduleWatch'){'n8n 外部巡检'}else{"n8n 工作流 $workflow"}
    if($code -ceq 'error_workflow_failed'){
      $key=Get-WatchTextHash ("schedule-watch-v1|$workflow|$code|$($payload.anchorEpoch)")
    }else{
      $key=Get-WatchTextHash ("schedule-watch-v1|$workflow|$code|$($payload.anchorEpoch)|$failed")
    }
    $executionLabel=if($code -ceq 'error_workflow_failed'){'最新失败 execution：'}else{'失败 execution：'}
    $message=@('【运营自动化】巡检需要人工处理',('流程：'+$label),('检查项：'+$watchHints[$code]),('观察锚点（北京时间）：'+$anchor),$(if($failed){$executionLabel+$failed}else{'未关联 execution'}),'请你处理：核查启用状态、已发布版本、调度与执行记录；不要给共享错误流绑定自身，不要盲目补跑或重复导入') -join "`n"
  }else{
  if($payload.version -ne 1 -or @($payload.PSObject.Properties.Name|Where-Object {$_ -cnotin @('version','workflowId','logicalExecutionId','failedExecutionId','code')}).Count){throw 'invalid_payload'}
  $workflow=[string]$payload.workflowId; $logical=[string]$payload.logicalExecutionId; $failed=[string]$payload.failedExecutionId; $code=[string]$payload.code
  if($workflow -cnotin @($workflows.Keys) -or $code -cnotin @($hints.Keys) -or $logical -cnotmatch '^[1-9][0-9]{0,19}$' -or $failed -cnotmatch '^[1-9][0-9]{0,19}$'){throw 'invalid_payload'}
  $key=Get-WatchTextHash ("manual-action-v1|$workflow|$logical|$code")
  $message=@('【运营自动化】需要人工处理',('流程：'+$workflows[$workflow]),('上海时间：'+[DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(8)).ToString('yyyy-MM-dd HH:mm:ss')),('原因：'+$hints[$code][0]),'影响：本轮尚未完成，已完成部分保留，以原计划及批次证据为准',("原逻辑 execution：$logical；失败 execution：$failed"),('请你处理：'+$hints[$code][1])) -join "`n"
  }
  if(-not $SendEnabled){return @{status='local_preview';executed=$false;message=$message;exitCode=0}}
  $AlertRoot=[IO.Path]::GetFullPath($AlertRoot).TrimEnd([char[]]@('\','/'))
  if(-not [IO.Path]::GetDirectoryName($AlertRoot)){throw 'invalid_alert_root'}
  if($AlertRoot -ieq $WatchdogRoot -or $AlertRoot.StartsWith($WatchdogRoot+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'invalid_alert_root'}
  [void][IO.Directory]::CreateDirectory($AlertRoot)
  if((Get-Item -LiteralPath $AlertRoot -Force).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'invalid_alert_root'}
  # DWS transport only needs a working directory. Keep its cwd separate from
  # the watchdog root; never read/write watchdog state or installation data.
  $WatchdogRoot=$AlertRoot
  $path=Join-Path $AlertRoot ($key+'.json')
  $mutex=[Threading.Mutex]::new($false,('Local\TERUISI.ManualActionAlert.'+(Get-WatchTextHash $AlertRoot.ToLowerInvariant())))
  $held=$false
  try{
    try{$held=$mutex.WaitOne(0)}catch [Threading.AbandonedMutexException]{$held=$true}
    if(-not $held){return @{status='busy';executed=$false;exitCode=2}}
    $previous=$null
    if(Test-Path -LiteralPath $path){
      $stateFile=Get-Item -LiteralPath $path -Force
      if($stateFile.PSIsContainer -or $stateFile.Attributes -band [IO.FileAttributes]::ReparsePoint -or $stateFile.Length -gt 1048576){throw 'invalid_notification_state'}
      # Keep arrays as arrays: a single-element JSON array must not unwrap
      # into an apparently valid record. Only absence permits first delivery.
      $previous=ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($path)) -NoEnumerate
      if($previous -isnot [pscustomobject] -or ($previous.version -isnot [int] -and $previous.version -isnot [long]) -or $previous.version -ne 1 -or $previous.key -isnot [string] -or $previous.key -cne $key -or $previous.status -isnot [string] -or $previous.status -cnotin @('identity_failed','sending','sent','unknown')){throw 'invalid_notification_state'}
    }
    if($previous -and $previous.status -cin @('sending','sent','unknown')){
      $status=if($previous.status -ceq 'sent'){'sent'}else{'unknown'}
      return @{status=$status;executed=$false;suppressed=$true;exitCode=$(if($status -ceq 'sent'){0}else{3})}
    }
    $record=@{version=1;key=$key;status='identity_check';at=[DateTimeOffset]::UtcNow.ToString('o')}
    $sending=$false
    try{
      $recipient=Get-WatchRecipient
      $arguments=@('chat','+messages-send','--as','bot','--profile',$recipient.profile,'--robot-code',$recipient.bot,'--users',$recipient.user,'--text',$message,'--yes')
      # Durable reservation before the single non-idempotent call. No retries.
      $record.status='sending';Write-WatchJson $path $record;$sending=$true
      $sent=Invoke-WatchDws $arguments
      $inner=$sent.result.result
      $undelivered=@(@($inner.invalidStaffIdList)+@($inner.flowControlledStaffIdList)|Where-Object {$null -ne $_})
      if($sent.ok -ne $true -or $sent.result.success -ne $true -or $sent.result.errorCode -ne 0 -or $inner.processQueryKey -isnot [string] -or -not $inner.processQueryKey -or $undelivered.Count -ne 0){throw 'delivery_unconfirmed'}
      $record.status='sent';Write-WatchJson $path $record
      return @{status='sent';executed=$true;exitCode=0}
    }catch{
      $record.status=if($sending){'unknown'}else{'identity_failed'}
      $known=@('owner_profile_ambiguous','owner_ambiguous','owner_mismatch','owner_search_ambiguous','bot_ambiguous','dws_rejected','delivery_unconfirmed')
      $record.reason=if($_.Exception.Message -cin $known){$_.Exception.Message}else{'notification_unconfirmed'}
      # If persisting unknown fails, the durable sending record still prevents replay.
      try{Write-WatchJson $path $record}catch{}
      return @{status=$record.status;reason=$record.reason;executed=$sending;exitCode=$(if($sending){3}else{2})}
    }
  }finally{if($held){$mutex.ReleaseMutex()};$mutex.Dispose()}
}
try{
  if($TaskQueue -and -not $PSBoundParameters.ContainsKey('StateRoot')){$StateRoot=Join-Path $env:LOCALAPPDATA 'TERUISI\autoimport-needs-human-alert'}
  $result=Invoke-ManualActionAlert $PayloadBase64 ([bool]$Execute) $StateRoot ([bool]$TaskQueue)
  $exitCode=[int]$result.exitCode;$result.Remove('exitCode')
  $result|ConvertTo-Json -Compress -Depth 4
  exit $exitCode
}catch{
  # Never emit exception text/ProcessEvidence: they may contain identity or CLI output.
  @{status='not_sent';reason='notification_preflight_failed';executed=$false}|ConvertTo-Json -Compress
  exit 2
}
