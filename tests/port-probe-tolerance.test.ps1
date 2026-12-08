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

  # 4b-ii. New ConvertTo-SafePortProbeCommandLine-only coverage: quoted separate flag/value args, a
  #    quoted value containing an embedded space (must be redacted as one unit, not split at the
  #    space), a slash-prefixed flag, and a forward-slash drive path. ConvertTo-SafeDingTalkFailureText
  #    is asserted to NOT redact any of these (it is untouched and stays on the e19a443b baseline rules).
  Check ((ConvertTo-SafePortProbeCommandLine 'evil.exe "--token" "s3cr3tvalue"') -notmatch 's3cr3tvalue') 'redact-quoted-flag-and-quoted-value'
  Check ((ConvertTo-SafePortProbeCommandLine 'evil.exe --token "s3cr3t value"') -notmatch 's3cr3t value') 'redact-quoted-value-with-embedded-space-as-one-unit'
  Check ((ConvertTo-SafePortProbeCommandLine 'evil.exe --password "my secret pass"') -notmatch 'my secret pass') 'redact-quoted-value-with-multiple-embedded-spaces'
  Check ((ConvertTo-SafePortProbeCommandLine 'evil.exe /password s3cr3t') -notmatch 's3cr3t\b') 'redact-slash-prefixed-flag-with-credential-shaped-value'
  Check ((ConvertTo-SafePortProbeCommandLine 'copy C:/Users/someone/secret/file.txt out') -notmatch 'someone') 'redact-forward-slash-drive-path'
  # The slash-flag rule must stay restricted to credential-shaped values: a bare dictionary word after a
  # slash-prefixed sensitive key (not quoted, no digit) is NOT redacted, exactly like the pre-existing
  # "show /pwd here" non-match test above -- "/pwd here" and "/password s3cr3t" are syntactically
  # identical shapes (slash + sensitive-key word + space + bare word), so only the value's own shape can
  # tell a real flag from ordinary prose.
  Check ((ConvertTo-SafePortProbeCommandLine 'show /pwd here') -eq 'show /pwd here') 'slash-flag-restriction-still-spares-bare-word-value'
  Check ((ConvertTo-SafePortProbeCommandLine 'evil.exe /password plainword') -eq 'evil.exe /password plainword') 'slash-flag-restriction-spares-plain-alphabetic-value'
  # ConvertTo-SafeDingTalkFailureText itself must remain completely untouched by any of the above forms.
  Check ((ConvertTo-SafeDingTalkFailureText 'evil.exe "--token" "s3cr3tvalue"') -eq 'evil.exe "--token" "s3cr3tvalue"') 'dingtalk-fn-unaffected-by-quoted-flag-form'
  Check ((ConvertTo-SafeDingTalkFailureText 'evil.exe /password s3cr3t') -eq 'evil.exe /password s3cr3t') 'dingtalk-fn-unaffected-by-slash-flag-form'
  Check ((ConvertTo-SafeDingTalkFailureText 'copy C:/Users/someone/secret/file.txt out') -match 'someone') 'dingtalk-fn-unaffected-by-forward-slash-path-form'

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

  # 8e. Stop-KnownSupervisorPlanEntry must report success ONLY when a fresh re-check after the retry loop
  #    confirms the exact snapshot identity is actually gone -- never merely "Kill() was attempted". This
  #    is the exact bug fixed in this round: the previous version counted every attempted entry as
  #    stopped unconditionally, so the caller's own process.Kill() fallback never ran even when the known
  #    supervisor was still alive. A real ScriptMethod (Add-Member), not a plain property holding a
  #    scriptblock, is used for the mocked Kill() so .Kill() actually invokes it rather than failing with
  #    an unrelated "method not found" that would make the test pass for the wrong reason.
  $entrySnap = [pscustomobject]@{ ProcessId = 200; ParentProcessId = 1; Name = 'node.exe'; CreationDate = $t0 }

  # Kill() throws on its first (and, by the retry loop's own catch { break }, only) call attempt; the
  # loop does NOT keep calling Kill() across every remaining retry budget slot -- it breaks out of the
  # for loop as soon as any single Kill() attempt throws. The process is still reported alive (same
  # identity) at the final re-check: must report NOT stopped.
  $script:killAttempts = 0
  function Get-CimInstance { param($ClassName, $Filter, $ErrorAction) $entrySnap }
  function Get-Process {
    param($Id, $ErrorAction)
    $handle = [pscustomobject]@{ HasExited = $false }
    $handle | Add-Member -MemberType ScriptMethod -Name Kill -Value { $script:killAttempts++; throw 'access denied' }
    return $handle
  }
  $stopped = Stop-KnownSupervisorPlanEntry $entrySnap 3 1
  Check ($stopped -eq $false -and $script:killAttempts -eq 1) 'stop-entry-kill-throws-reports-not-stopped'
  Remove-Item Function:Get-CimInstance
  Remove-Item Function:Get-Process

  # Kill() is actually invoked and succeeds (no-op), and the SAME identity is reported gone on the very
  # next re-check at the top of the retry loop (simulating the process exiting right after being killed):
  # must report stopped.
  $script:killCalls = 0
  function Get-CimInstance {
    param($ClassName, $Filter, $ErrorAction)
    if ($script:killCalls -gt 0) { return $null }
    return $entrySnap
  }
  function Get-Process {
    param($Id, $ErrorAction)
    $handle = [pscustomobject]@{ HasExited = $false }
    $handle | Add-Member -MemberType ScriptMethod -Name Kill -Value { $script:killCalls++ }
    return $handle
  }
  $stopped = Stop-KnownSupervisorPlanEntry $entrySnap 3 1
  Check ($stopped -eq $true -and $script:killCalls -eq 1) 'stop-entry-kill-succeeds-then-confirmed-absent-reports-stopped'
  Remove-Item Function:Get-CimInstance
  Remove-Item Function:Get-Process

  # The PID still resolves but to a different creation identity (process exited, PID reused by something
  # else) right from the first retry-loop read: the loop never even calls Kill() on the wrong process,
  # and still reports stopped, since the ORIGINAL snapshot identity is gone.
  function Get-CimInstance {
    param($ClassName, $Filter, $ErrorAction)
    [pscustomobject]@{ ProcessId = 200; ParentProcessId = 1; Name = 'other.exe'; CreationDate = $t0.AddMinutes(5) }
  }
  function Get-Process { param($Id, $ErrorAction) throw 'must not be called for a reused PID' }
  $stopped = Stop-KnownSupervisorPlanEntry $entrySnap 3 1
  Check ($stopped -eq $true) 'stop-entry-pid-reused-still-reports-stopped'
  Remove-Item Function:Get-CimInstance
  Remove-Item Function:Get-Process

  # 9. Get-StartupPollRoundDecision: the pure function the startup loop calls once per poll, combining
  #    port-read results, the transient-probe signal, the strict Get-WorkerStatusInternal outcome (or its
  #    SupervisorProcessId retry outcome), and the two independent grace clocks into one Continue/Ready/Fail
  #    decision. Exercised directly (not via Get-StartupOwnershipDecision alone, which only covers the
  #    inner Status-based decision) so the round-level wiring itself -- which clock gets fed by which
  #    branch, and which Fail path throws immediately vs. defers to the caller's richer report -- is
  #    actually under test, not just asserted never to have been touched.
  $t = [DateTime]::UtcNow
  function NewRound([bool]$PortsEmpty, [bool]$ProbeWasTransient, [string]$StrictOutcome = $null, [object]$Status = $null, [string]$Detail = $null) {
    return [pscustomobject]@{ PortsEmpty = $PortsEmpty; ProbeWasTransient = $ProbeWasTransient; StrictOutcome = $StrictOutcome; Status = $Status; Detail = $Detail }
  }

  # 9a. Ports empty: Continue, and ONLY the transient clock is cleared; a real anomaly clock already
  #    running must survive untouched (this is the exact bug fixed in the prior round: it used to reset
  #    both clocks here).
  $r = Get-StartupPollRoundDecision (NewRound $true $false) $t $t $t.AddMilliseconds(100)
  Check ($r.Action -eq 'Continue' -and $r.TransientProbeAnomalyAt -eq $null -and $r.StartupAnomalyAt -eq $t) 'round-ports-empty-clears-only-transient-clock'

  # 9b. Transient probe signal (tolerant pre-check already recognised it): feeds the transient clock,
  #    starting it fresh if it was previously null, and does not touch the real-anomaly clock. The
  #    StartupAnomalyAt argument is deliberately a bogus non-datetime marker to prove this branch passes
  #    it straight through unexamined, never even reading it as a date.
  $r = Get-StartupPollRoundDecision (NewRound $false $true) 'startupAnomalyAt-must-survive-untouched' $null $t
  Check ($r.Action -eq 'Continue' -and $r.StartupAnomalyAt -eq 'startupAnomalyAt-must-survive-untouched' -and $r.TransientProbeAnomalyAt -ne $null) 'round-transient-probe-starts-transient-clock'

  # 9c. Transient clock exceeds its 3 s grace: Fail, and FailImmediately is true (the caller throws right
  #    away with a fixed message), never deferring to the richer Status-based report.
  $r = Get-StartupPollRoundDecision (NewRound $false $true) $null $t ($t.AddMilliseconds(3100))
  Check ($r.Action -eq 'Fail' -and $r.FailImmediately -eq $true -and $r.FailureReason -eq 'state=transient_port_probe_grace_exceeded') 'round-transient-clock-fails-after-grace'

  # 9d. Strict read succeeded with a real anomaly state ("stopped"): behaves exactly like
  #    Get-StartupOwnershipDecision alone would (Grace while within window)...
  $r = Get-StartupPollRoundDecision (NewRound $false $false 'Status' ([pscustomobject]@{ State = 'stopped' })) $null $t $t
  Check ($r.Action -eq 'Continue' -and $r.StartupAnomalyAt -eq $t) 'round-status-anomaly-starts-real-clock'
  # ...and once that SAME clock exceeds grace, Fail -- but FailImmediately is FALSE: the loop must break
  # and build its own richer message from ReadyStatus (process-exit detection, stderr tail), exactly as
  # the pre-refactor code's post-loop block did via its own $readyStatus variable.
  $r = Get-StartupPollRoundDecision (NewRound $false $false 'Status' ([pscustomobject]@{ State = 'stopped' })) $t $null ($t.AddMilliseconds(3100))
  Check ($r.Action -eq 'Fail' -and $r.FailImmediately -eq $false -and $r.ReadyStatus.State -eq 'stopped') 'round-status-anomaly-fails-without-immediate-throw'

  # 9e. Strict read succeeded with "exact_release": Ready, ReadyStatus populated, matching
  #    Get-StartupOwnershipDecision's own Ready semantics unchanged.
  $r = Get-StartupPollRoundDecision (NewRound $false $false 'Status' ([pscustomobject]@{ State = 'exact_release' })) $t $null $t
  Check ($r.Action -eq 'Ready' -and $r.ReadyStatus.State -eq 'exact_release') 'round-status-ready-unchanged'

  # 9f. Strict read hit the marked wildcard exception; the SupervisorProcessId retry recognised it as
  #    the same transient probe: folds into the transient clock, exactly like the tolerant pre-check path,
  #    NOT a hard fail.
  $r = Get-StartupPollRoundDecision (NewRound $false $false 'RetryTransient') $t $null $t
  Check ($r.Action -eq 'Continue' -and $r.TransientProbeAnomalyAt -ne $null -and $r.StartupAnomalyAt -eq $t) 'round-strict-wildcard-retry-transient-folds-into-transient-clock'

  # 9g. Strict read hit the marked wildcard exception; the retry found a genuinely foreign owner (or the
  #    retry itself failed): Fail immediately, with the retry's own (already-redacted) detail as the
  #    failure reason, no grace at all.
  $r = Get-StartupPollRoundDecision (NewRound $false $false 'RetryForeign' $null 'Port 3000 has a wildcard...pid=5555, name=evil.exe') $t $t $t
  Check ($r.Action -eq 'Fail' -and $r.FailImmediately -eq $true -and $r.FailureReason -like '*5555*') 'round-strict-wildcard-retry-foreign-fails-immediately-with-detail'

  # 9h. The transient clock must only measure CONSECUTIVE transient hits, not elapsed time since the
  #    first-ever transient hit regardless of what happened in between. Reproduces the exact scenario
  #    from independent review: 0ms transient, 500ms Wait(starting_exact_release), 2500ms Wait, 3600ms
  #    transient again -- helper binds port 5791 immediately while wrangler takes several seconds to bind
  #    3000, which is ordinary startup progress (two Status/Wait rounds), not a continuously-running
  #    anomaly. None of these four rounds may Fail.
  function Drive([object[]]$Rounds) {
    $startupAt = $null; $transientAt = $null
    $results = @()
    foreach ($entry in $Rounds) {
      $d = Get-StartupPollRoundDecision $entry.Round $startupAt $transientAt $entry.At
      $startupAt = $d.StartupAnomalyAt; $transientAt = $d.TransientProbeAnomalyAt
      $results += $d
    }
    return $results
  }
  $sequence = @(
    @{ Round = (NewRound $false $true); At = $t }                                   # 0ms: transient (helper 5791 only)
    @{ Round = (NewRound $false $false 'Status' ([pscustomobject]@{ State = 'starting_exact_release' })); At = $t.AddMilliseconds(500) }
    @{ Round = (NewRound $false $false 'Status' ([pscustomobject]@{ State = 'starting_exact_release' })); At = $t.AddMilliseconds(2500) }
    @{ Round = (NewRound $false $true); At = $t.AddMilliseconds(3600) }               # 3600ms: a FRESH transient hit
  )
  $results = Drive $sequence
  Check (@($results | Where-Object { $_.Action -eq 'Fail' }).Count -eq 0) 'round-transient-non-consecutive-across-wait-does-not-fail'
  Check ($results[3].TransientProbeAnomalyAt -eq $t.AddMilliseconds(3600)) 'round-transient-non-consecutive-hit-restarts-its-own-clock'

  # 9i. The same transient signal, but with no intervening non-transient round, still fails once its own
  #    clock has genuinely run past the 3 s grace continuously.
  $continuousSequence = @(
    @{ Round = (NewRound $false $true); At = $t }
    @{ Round = (NewRound $false $true); At = $t.AddMilliseconds(1000) }
    @{ Round = (NewRound $false $true); At = $t.AddMilliseconds(3500) }
  )
  $continuousResults = Drive $continuousSequence
  Check ($continuousResults[2].Action -eq 'Fail' -and $continuousResults[2].FailImmediately -eq $true) 'round-transient-consecutive-exceeding-grace-still-fails'

  # 9j. A real Get-WorkerStatusInternal anomaly's own clock must not be disturbed by an intervening
  #    transient-probe round landing in between two Status reads of the SAME anomaly: this is the
  #    counterpart to 9h, confirming the fix did not start clearing $StartupAnomalyAt anywhere.
  $mixedSequence = @(
    @{ Round = (NewRound $false $false 'Status' ([pscustomobject]@{ State = 'stopped' })); At = $t }
    @{ Round = (NewRound $false $true); At = $t.AddMilliseconds(500) }
    @{ Round = (NewRound $false $false 'Status' ([pscustomobject]@{ State = 'stopped' })); At = $t.AddMilliseconds(3100) }
  )
  $mixedResults = Drive $mixedSequence
  Check ($mixedResults[0].StartupAnomalyAt -eq $t) 'round-mixed-real-anomaly-clock-starts'
  Check ($mixedResults[2].Action -eq 'Fail' -and $mixedResults[2].FailImmediately -eq $false -and $mixedResults[2].StartupAnomalyAt -eq $t) 'round-mixed-real-anomaly-clock-unaffected-by-intervening-transient'

  [Console]::Out.WriteLine((@{passed=$true;checks=@($script:checks.ToArray())}|ConvertTo-Json -Compress))
} finally {
  if ($listener) { try { $listener.Stop() } catch {} }
  try { Remove-Item Function:Get-NetTCPConnection -ErrorAction SilentlyContinue } catch {}
  try { Remove-Item Function:Get-CimInstance -ErrorAction SilentlyContinue } catch {}
}
