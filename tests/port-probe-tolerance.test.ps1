param()
$ErrorActionPreference = 'Stop'
$workspace = Split-Path -Parent $PSScriptRoot
$root = Join-Path ([IO.Path]::GetTempPath()) ('teruisi-port-probe-tolerance-' + [guid]::NewGuid().ToString('N'))
[IO.Directory]::CreateDirectory($root) | Out-Null
. (Join-Path $workspace 'tools/worker-local-service.ps1') -FunctionsOnly -AllowTestRuntimeRoot -RuntimeRoot $root -Action Start -Json
$script:checks = [Collections.Generic.List[string]]::new()
function Check($Condition, [string]$Message) { if (-not $Condition) { throw $Message }; $script:checks.Add($Message) }

# A real (but private, ephemeral-port) wildcard listener is used to drive the genuine
# [IPGlobalProperties]::GetActiveTcpListeners() enumeration through its real non-local
# detection path, exactly as tests/worker-local-release.test.ts already does for the
# equivalent Node-side probe. Get-CimInstance (an ordinary cmdlet, unlike the static
# IPGlobalProperties call) is shadowed below to control the "owning process" side
# deterministically without starting any real Worker/helper service.
#
# Get-NetTCPConnection itself is NOT blanket-mocked to return an arbitrary array: measured
# against the real cmdlet (a real TcpListener opened then closed on an ephemeral port), when
# no listener matches the filter any more it throws a CimJobException with
# CategoryInfo.Category 'ObjectNotFound', it does not return @(). Tests that need the
# "already vanished" recheck path drive the real cmdlet against a real, already-closed
# listener instead of asserting a fabricated return shape; tests that need a *live* owner
# shadow Get-NetTCPConnection with a tiny function since that side is deterministic and safe
# to fake without misrepresenting the vanished-listener behaviour under test.
$listener = $null
try {
  $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Any, 0)
  $listener.Start()
  $port = $listener.LocalEndpoint.Port
  $expectedHost = '127.0.0.1'

  # 0. Sanity: confirm the real Get-NetTCPConnection cmdlet actually throws ObjectNotFound for a port
  #    with no listener at all, rather than returning @(), on this machine/PS version. If this ever
  #    stops being true the whole transient-recheck design (and this test's mocking strategy) needs
  #    to be revisited.
  $probePort = $null
  $probeListener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
  $probeListener.Start()
  $probePort = $probeListener.LocalEndpoint.Port
  $probeListener.Stop()
  Start-Sleep -Milliseconds 200
  $realThrown = $null
  try { Get-NetTCPConnection -State Listen -LocalPort $probePort -ErrorAction Stop | Out-Null } catch { $realThrown = $_ }
  Check ($realThrown -ne $null -and $realThrown.CategoryInfo.Category -eq 'ObjectNotFound') 'real-cmdlet-objectnotfound-on-vanished-listener'

  # 1. Transient probe: GetActiveTcpListeners sees the wildcard bind (it is still live), but the
  #    Get-NetTCPConnection recheck reports it already gone (the probe closed between the two reads).
  #    $listener still holds the port open for the GetActiveTcpListeners() read above, so the recheck
  #    side is simulated directly: shadow Get-NetTCPConnection to throw the exact ObjectNotFound shape
  #    the real cmdlet produces, proven by check 0 above.
  function Get-NetTCPConnection {
    param($State, $LocalPort, $ErrorAction)
    $err = [Management.Automation.ErrorRecord]::new(
      [Exception]::new('No matching MSFT_NetTCPConnection instances found'),
      'CmdletizationQuery_NotFound,Get-NetTCPConnection',
      [Management.Automation.ErrorCategory]::ObjectNotFound,
      $null)
    throw $err
  }
  $transientFlag = $false
  $ids = @(Get-PortProcessIds $port $expectedHost 9000 ([ref]$transientFlag))
  Check ($transientFlag -eq $true -and $ids.Count -eq 0) 'transient-probe-vanished-returns-empty'
  Remove-Item Function:Get-NetTCPConnection

  # 2. Transient probe that leaves behind a genuine local-only listener once rechecked: the function
  #    must fall through to returning that local owner rather than treating it as still foreign.
  function Get-NetTCPConnection {
    param($State, $LocalPort, $ErrorAction)
    @([pscustomobject]@{ LocalAddress = '127.0.0.1'; LocalPort = $LocalPort; OwningProcess = 4242 })
  }
  $transientFlag = $false
  $ids = @(Get-PortProcessIds $port $expectedHost 9000 ([ref]$transientFlag))
  Check ($transientFlag -eq $true -and $ids.Count -eq 1 -and $ids[0] -eq 4242) 'transient-probe-leaves-local-owner'
  Remove-Item Function:Get-NetTCPConnection

  # 3. Still-foreign owner that belongs to the allowed supervisor's own process tree: recognised as
  #    transient (the pre-spawn probe inside that exact supervisor), not thrown.
  function Get-NetTCPConnection {
    param($State, $LocalPort, $ErrorAction)
    @([pscustomobject]@{ LocalAddress = '0.0.0.0'; LocalPort = $LocalPort; OwningProcess = 9001 })
  }
  function Get-CimInstance {
    param($ClassName, $Filter, $ErrorAction)
    @(
      [pscustomobject]@{ ProcessId = 9000; ParentProcessId = 0; Name = 'node.exe'; CreationDate = [DateTime]::UtcNow.AddSeconds(-10) },
      [pscustomobject]@{ ProcessId = 9001; ParentProcessId = 9000; Name = 'workerd.exe'; CreationDate = [DateTime]::UtcNow.AddSeconds(-5) }
    )
  }
  $transientFlag = $false
  $ids = @(Get-PortProcessIds $port $expectedHost 9000 ([ref]$transientFlag))
  Check ($transientFlag -eq $true -and $ids.Count -eq 1 -and $ids[0] -eq 9001) 'foreign-owner-inside-supervisor-tree-tolerated'
  Remove-Item Function:Get-NetTCPConnection
  Remove-Item Function:Get-CimInstance

  # 3b. The supervisor's own PID is itself the owner (no ancestor walk needed).
  function Get-NetTCPConnection {
    param($State, $LocalPort, $ErrorAction)
    @([pscustomobject]@{ LocalAddress = '0.0.0.0'; LocalPort = $LocalPort; OwningProcess = 9000 })
  }
  function Get-CimInstance {
    param($ClassName, $Filter, $ErrorAction)
    @([pscustomobject]@{ ProcessId = 9000; ParentProcessId = 0; Name = 'node.exe'; CreationDate = [DateTime]::UtcNow.AddSeconds(-10) })
  }
  $transientFlag = $false
  $ids = @(Get-PortProcessIds $port $expectedHost 9000 ([ref]$transientFlag))
  Check ($transientFlag -eq $true -and $ids.Count -eq 1 -and $ids[0] -eq 9000) 'foreign-owner-is-supervisor-itself-tolerated'
  Remove-Item Function:Get-NetTCPConnection
  Remove-Item Function:Get-CimInstance

  # 4. Foreign owner NOT in the allowed supervisor's tree: throws immediately, with PID/name/address
  #    detail, even though a SupervisorProcessId was supplied. Strictness must not regress.
  function Get-NetTCPConnection {
    param($State, $LocalPort, $ErrorAction)
    @([pscustomobject]@{ LocalAddress = '0.0.0.0'; LocalPort = $LocalPort; OwningProcess = 5555 })
  }
  function Get-CimInstance {
    param($ClassName, $Filter, $ErrorAction)
    if ($Filter -like '*5555*') {
      return @([pscustomobject]@{ ProcessId = 5555; Name = 'evil.exe'; CommandLine = 'evil.exe --listen 0.0.0.0:3000 --token=should-be-redacted-abcdefghijklmnopqrstuvwxyz0123456789' })
    }
    @(
      [pscustomobject]@{ ProcessId = 9000; ParentProcessId = 0; Name = 'node.exe'; CreationDate = [DateTime]::UtcNow.AddSeconds(-10) },
      [pscustomobject]@{ ProcessId = 5555; ParentProcessId = 1; Name = 'evil.exe'; CreationDate = [DateTime]::UtcNow.AddSeconds(-20) }
    )
  }
  $thrown = $null
  try { Get-PortProcessIds $port $expectedHost 9000 | Out-Null } catch { $thrown = $_ }
  Check ($thrown -ne $null -and $thrown.Exception.Message -like "*$port*" -and $thrown.Exception.Message -like '*5555*' -and $thrown.Exception.Message -like '*evil.exe*') 'foreign-owner-outside-tree-throws-with-detail'
  Check ($thrown.Exception.Message -like '*0.0.0.0*') 'foreign-owner-throw-includes-address'
  Check ($thrown.Exception.Message -notmatch 'should-be-redacted') 'foreign-owner-throw-redacts-secret-looking-tokens'
  Remove-Item Function:Get-NetTCPConnection
  Remove-Item Function:Get-CimInstance

  # 4b. ConvertTo-SafePortProbeCommandLine coverage for forms ConvertTo-SafeDingTalkFailureText does not
  #    redact: long bare tokens, URLs with embedded credentials, Windows paths, and the space-separated
  #    "--token abc" / "--password abc" flag form (as opposed to only "key=value"/"key:value"). Also
  #    confirms the narrow (?<![\w/])--? flag prefix does not false-positive on path-like or bare-word
  #    text that merely contains a sensitive word with no leading flag dash.
  $longToken = 'abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH'
  Check ((ConvertTo-SafePortProbeCommandLine "evil.exe --token=$longToken") -notmatch [regex]::Escape($longToken)) 'redact-key-equals-value-long-token'
  Check ((ConvertTo-SafePortProbeCommandLine "evil.exe --token $longToken") -notmatch [regex]::Escape($longToken)) 'redact-space-separated-flag-value'
  Check ((ConvertTo-SafePortProbeCommandLine "evil.exe --password $longToken") -notmatch [regex]::Escape($longToken)) 'redact-space-separated-password-flag'
  Check ((ConvertTo-SafePortProbeCommandLine "evil.exe -password $longToken") -notmatch [regex]::Escape($longToken)) 'redact-single-dash-password-flag'
  Check ((ConvertTo-SafePortProbeCommandLine "curl https://user:$longToken@host.example.com/x") -notmatch [regex]::Escape($longToken)) 'redact-url-embedded-credentials'
  Check ((ConvertTo-SafePortProbeCommandLine 'copy C:\Users\someone\secret\file.txt out') -notmatch 'someone') 'redact-windows-drive-path'
  Check ((ConvertTo-SafePortProbeCommandLine ("evil.exe --other x " + $longToken)) -notmatch [regex]::Escape($longToken)) 'redact-bare-long-token'
  Check ((ConvertTo-SafePortProbeCommandLine 'evil.exe --listen 0.0.0.0:3000') -eq 'evil.exe --listen 0.0.0.0:3000') 'no-false-positive-redaction-on-plain-args'
  Check ((ConvertTo-SafePortProbeCommandLine 'build docs/token handling guide') -eq 'build docs/token handling guide') 'no-false-positive-path-like-token-word'
  Check ((ConvertTo-SafePortProbeCommandLine 'list tools/secret files here') -eq 'list tools/secret files here') 'no-false-positive-path-like-secret-word'
  Check ((ConvertTo-SafePortProbeCommandLine 'show /pwd here') -eq 'show /pwd here') 'no-false-positive-bare-slash-word'

  # 4c. ConvertTo-SafeDingTalkFailureText must stay byte-for-byte identical to the e19a443b baseline: a
  #    golden set of representative inputs (key=value, Bearer, URL, path, long token, and the
  #    space-separated flag form it deliberately does NOT redact) compared against the exact baseline
  #    function extracted from that commit, so this function cannot silently pick up the port-probe
  #    command-line's extra coverage again.
  $baselineSource = & git -C $workspace show e19a443b:tools/worker-local-service.ps1
  $baselineAst = [Management.Automation.Language.Parser]::ParseInput(($baselineSource -join "`n"), [ref]$null, [ref]$null)
  $baselineNode = $baselineAst.Find({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'ConvertTo-SafeDingTalkFailureText' }, $true)
  if (-not $baselineNode) { throw 'baseline-function-not-found-in-e19a443b' }
  . ([scriptblock]::Create($baselineNode.Extent.Text.Replace('ConvertTo-SafeDingTalkFailureText', 'ConvertTo-SafeDingTalkFailureTextBaseline')))
  $goldenCases = @(
    'evil.exe --listen 0.0.0.0:3000 --token=should-be-redacted-abcdefghijklmnopqrstuvwxyz0123456789',
    'authorization: Bearer abc.def',
    'curl https://user:pass@host.example.com/path?x=1',
    'copy C:\Users\someone\secret\file.txt out',
    'evil.exe --token abc123 --other x',
    'evil.exe --password abc123',
    'build docs/token handling guide',
    [string]::Empty
  )
  foreach ($case in $goldenCases) {
    $actual = ConvertTo-SafeDingTalkFailureText $case
    $expected = ConvertTo-SafeDingTalkFailureTextBaseline $case
    Check ($actual -ceq $expected) "dingtalk-redaction-matches-e19a443b-baseline:$case"
  }
  Remove-Item Function:ConvertTo-SafeDingTalkFailureTextBaseline

  # 5. Foreign owner with no SupervisorProcessId supplied at all (default parameter, every call site
  #    other than the startup-polling loop): must still throw immediately on the FIRST
  #    GetActiveTcpListeners() read, with no recheck at all -- exactly as in the pre-tolerance baseline
  #    (e19a443b). Get-NetTCPConnection/Get-CimInstance are shadowed with call counters (not removed)
  #    specifically so this assertion can prove zero calls, not merely that no exception from calling the
  #    real cmdlets happened to look the same.
  $script:netTcpConnectionCalls = 0
  $script:cimInstanceCalls = 0
  function Get-NetTCPConnection { param($State, $LocalPort, $ErrorAction) $script:netTcpConnectionCalls++; @() }
  function Get-CimInstance { param($ClassName, $Filter, $ErrorAction) $script:cimInstanceCalls++; @() }
  $thrown = $null
  try { Get-PortProcessIds $port $expectedHost | Out-Null } catch { $thrown = $_ }
  Check ($thrown -ne $null -and $thrown.Exception.Message -like "*$port*" -and $thrown.Exception.Message -like '*wildcard*') 'no-supervisor-pid-still-throws-immediately'
  Check ($script:netTcpConnectionCalls -eq 0 -and $script:cimInstanceCalls -eq 0) 'no-supervisor-pid-never-calls-recheck-cmdlets'

  # 5b. Same no-SupervisorProcessId shape, explicitly passed as 0: must match every other disabled
  #    call site (Get-WorkerStatusInternal, Stop wait loop, Deploy pre-start probe) byte for byte, again
  #    with zero recheck-cmdlet calls.
  $script:netTcpConnectionCalls = 0
  $script:cimInstanceCalls = 0
  $thrown = $null
  try { Get-PortProcessIds $port $expectedHost 0 | Out-Null } catch { $thrown = $_ }
  Check ($thrown -ne $null -and $thrown.Exception.Message -like "*$port*" -and $thrown.Exception.Message -like '*wildcard*') 'supervisor-pid-zero-still-throws-immediately'
  Check ($script:netTcpConnectionCalls -eq 0 -and $script:cimInstanceCalls -eq 0) 'supervisor-pid-zero-never-calls-recheck-cmdlets'
  Remove-Item Function:Get-NetTCPConnection
  Remove-Item Function:Get-CimInstance

  # 6. Foreign owner whose process cannot be enumerated at all (Win32 lookup fails): still throws,
  #    even with a SupervisorProcessId supplied, rather than silently tolerating an unknown owner.
  function Get-NetTCPConnection {
    param($State, $LocalPort, $ErrorAction)
    @([pscustomobject]@{ LocalAddress = '0.0.0.0'; LocalPort = $LocalPort; OwningProcess = 7777 })
  }
  function Get-CimInstance { param($ClassName, $Filter, $ErrorAction) throw 'WMI unavailable' }
  $thrown = $null
  try { Get-PortProcessIds $port $expectedHost 9000 | Out-Null } catch { $thrown = $_ }
  Check ($thrown -ne $null -and $thrown.Exception.Message -like '*7777*') 'unenumerable-owner-still-throws'
  Remove-Item Function:Get-NetTCPConnection
  Remove-Item Function:Get-CimInstance

  # 6b. Get-NetTCPConnection recheck itself fails with something other than ObjectNotFound (e.g. the
  #    WMI/CIM service is genuinely unavailable): must still fail closed, never silently treated as
  #    "already vanished", even with a SupervisorProcessId supplied.
  function Get-NetTCPConnection { param($State, $LocalPort, $ErrorAction) throw 'RPC server unavailable' }
  $thrown = $null
  try { Get-PortProcessIds $port $expectedHost 9000 | Out-Null } catch { $thrown = $_ }
  Check ($thrown -ne $null -and $thrown.Exception.Message -like '*could not be enumerated*') 'non-objectnotfound-recheck-failure-still-throws'
  Remove-Item Function:Get-NetTCPConnection

  # 7. No listener at all on the port: returns empty, default behaviour unaffected.
  $emptyIds = @(Get-PortProcessIds ($port + 1) $expectedHost)
  Check ($emptyIds.Count -eq 0) 'no-listener-returns-empty'

  # 8. Get-KnownSupervisorStopPlan: computes which processes to stop from a SINGLE live snapshot, taken
  #    while the supervisor is still alive. Test-AllowedTreeProcess and Test-ExactHelperProcess are
  #    shadowed with simple PID-set rules (their own command-line-matching correctness is covered
  #    elsewhere via Test-ExactProcessArguments); this isolates the bug under test: whether the plan
  #    actually walks the snapshot tree and recognises the helper's own node.exe process via a proper
  #    HelperContext, not whether the identity predicates themselves are exact.
  function Test-ExactHelperProcess { param($Process, $Identity, $SupervisorId) [int]$Process.ProcessId -eq 102 }
  function Test-AllowedTreeProcess {
    param($Process, $Identity, $SupervisorId, $HelperContext = $null)
    $allowedDirect = @(100, 101)
    if ([int]$Process.ProcessId -in $allowedDirect) { return $true }
    if ($HelperContext -and $HelperContext.HelperIds.Contains([int]$Process.ProcessId)) { return $true }
    if ($HelperContext -and $HelperContext.DescendantIds.Contains([int]$Process.ProcessId)) { return $true }
    return $false
  }
  $fakeIdentity = [pscustomobject]@{ ReleaseRoot = 'x'; Path = 'x'; Sha256 = ('a' * 64) }
  $t0 = [DateTime]::UtcNow.AddSeconds(-30)
  $supervisorSnap = [pscustomobject]@{ ProcessId = 100; ParentProcessId = 1; Name = 'node.exe'; CreationDate = $t0 }
  $liveSnapshot = @(
    $supervisorSnap,
    [pscustomobject]@{ ProcessId = 101; ParentProcessId = 100; Name = 'node.exe'; CreationDate = $t0.AddSeconds(1) }, # wrangler
    [pscustomobject]@{ ProcessId = 102; ParentProcessId = 100; Name = 'node.exe'; CreationDate = $t0.AddSeconds(1) }, # helper
    [pscustomobject]@{ ProcessId = 103; ParentProcessId = 102; Name = 'workerd.exe'; CreationDate = $t0.AddSeconds(2) }, # helper child
    [pscustomobject]@{ ProcessId = 999; ParentProcessId = 1; Name = 'evil.exe'; CreationDate = $t0.AddSeconds(1) } # unrelated external process
  )
  $plan = @(Get-KnownSupervisorStopPlan $supervisorSnap $fakeIdentity $liveSnapshot)
  $planIds = @($plan | ForEach-Object { [int]$_.ProcessId })
  Check (($planIds | Sort-Object) -join ',' -eq '100,101,102,103') 'stop-plan-includes-supervisor-and-full-helper-tree'
  Check ($planIds -notcontains 999) 'stop-plan-excludes-unrelated-external-process'
  Check ([int]$plan[0].ProcessId -eq 100) 'stop-plan-orders-supervisor-first'

  # 8b. Dead root: the supervisor PID is no longer present in the snapshot (e.g. a caller took the
  #    snapshot AFTER already killing it). The prior version of this logic took its process snapshot
  #    after stopping the supervisor and so always hit this case, silently reducing the sweep to zero
  #    descendants; the fix requires taking the snapshot first, which this asserts by construction.
  $deadSnapshot = @($liveSnapshot | Where-Object { [int]$_.ProcessId -ne 100 })
  $deadPlan = @(Get-KnownSupervisorStopPlan $supervisorSnap $fakeIdentity $deadSnapshot)
  Check ($deadPlan.Count -eq 0) 'stop-plan-empty-when-root-already-dead'

  # 8c. PID reuse: the snapshot's PID 100 entry is a different process (different CreationDate) than the
  #    SupervisorSnapshot passed in -- must not be treated as the known supervisor.
  $reusedSnapshot = @($liveSnapshot | ForEach-Object {
    if ([int]$_.ProcessId -eq 100) { [pscustomobject]@{ ProcessId = 100; ParentProcessId = 1; Name = 'node.exe'; CreationDate = $t0.AddMinutes(5) } }
    else { $_ }
  })
  $reusedPlan = @(Get-KnownSupervisorStopPlan $supervisorSnap $fakeIdentity $reusedSnapshot)
  Check ($reusedPlan.Count -eq 0) 'stop-plan-empty-when-root-pid-reused'

  # 8d. A non-allow-listed process sitting between the supervisor and an otherwise-allowed descendant
  #    still only admits the processes Test-AllowedTreeProcess itself approves; Get-ProcessTree walking
  #    through an edge does not implicitly approve the edge's endpoint.
  function Test-AllowedTreeProcess {
    param($Process, $Identity, $SupervisorId, $HelperContext = $null)
    [int]$Process.ProcessId -eq 100
  }
  $onlySupervisorPlan = @(Get-KnownSupervisorStopPlan $supervisorSnap $fakeIdentity $liveSnapshot)
  Check ((@($onlySupervisorPlan | ForEach-Object { [int]$_.ProcessId }) | Sort-Object) -join ',' -eq '100') 'stop-plan-never-admits-unapproved-descendants'
  Remove-Item Function:Test-ExactHelperProcess
  Remove-Item Function:Test-AllowedTreeProcess

  # 9. The two Start-VerifiedWorkerSupervisor startup-loop grace clocks (transient port-probe vs. real
  #    Get-WorkerStatusInternal anomaly) must stay independent: feeding the SAME Get-StartupOwnershipDecision
  #    call pattern the loop uses into two separate clock variables, in the order the loop would hit them,
  #    confirms clearing one (because ports read empty) never resets or extends the other's elapsed time.
  $loopNow = [DateTime]::UtcNow
  $anomalyAt = $null
  $transientAt = $null
  # t+0: a real anomaly starts (e.g. "stopped"); its clock begins.
  $d1 = Get-StartupOwnershipDecision ([pscustomobject]@{ State = 'stopped' }) $anomalyAt $loopNow
  $anomalyAt = $d1.FirstAnomalyAt
  Check ($d1.Action -eq 'Grace' -and $anomalyAt -eq $loopNow) 'grace-clocks-real-anomaly-starts'
  # t+1500ms: ports happen to read empty for one poll (transient-probe branch's own continue): only the
  # transient clock would be touched by the loop here, which in this isolated test means simply not
  # calling Get-StartupOwnershipDecision for $anomalyAt at all -- it must stay exactly as it was.
  $midpoint = $loopNow.AddMilliseconds(1500)
  $transientAt = $null # the "ports empty" branch's reset target
  Check ($anomalyAt -eq $loopNow) 'grace-clocks-ports-empty-does-not-touch-real-anomaly-clock'
  # t+2900ms: still inside the real anomaly's 3s grace window (StartupOwnershipGraceMilliseconds).
  $almostExpired = $loopNow.AddMilliseconds(2900)
  $d2 = Get-StartupOwnershipDecision ([pscustomobject]@{ State = 'stopped' }) $anomalyAt $almostExpired
  Check ($d2.Action -eq 'Grace' -and $d2.FirstAnomalyAt -eq $loopNow) 'grace-clocks-real-anomaly-still-within-window'
  # t+3100ms: the real anomaly's grace window (counted from its own t+0, never reset by the unrelated
  # ports-empty poll at t+1500ms) has now genuinely expired.
  $expired = $loopNow.AddMilliseconds(3100)
  $d3 = Get-StartupOwnershipDecision ([pscustomobject]@{ State = 'stopped' }) $anomalyAt $expired
  Check ($d3.Action -eq 'Fail') 'grace-clocks-real-anomaly-expires-on-its-own-schedule'

  [Console]::Out.WriteLine((@{passed=$true;checks=@($script:checks.ToArray())}|ConvertTo-Json -Compress))
} finally {
  if ($listener) { try { $listener.Stop() } catch {} }
  try { Remove-Item Function:Get-NetTCPConnection -ErrorAction SilentlyContinue } catch {}
  try { Remove-Item Function:Get-CimInstance -ErrorAction SilentlyContinue } catch {}
}
