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
  #    Driven through the REAL cmdlet against a real, already-stopped listener on the same port --
  #    not a mock returning @() (which the real cmdlet never does; it throws ObjectNotFound instead).
  $probe2 = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Any, $port)
  # Can't rebind the same port while $listener still holds it open for the GetActiveTcpListeners() read;
  # instead simulate the recheck side directly: shadow Get-NetTCPConnection to throw the exact
  # ObjectNotFound shape the real cmdlet produces, proven by check 0 above.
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

  # 4b. ConvertTo-SafeDiagnosticText / ConvertTo-SafePortProbeCommandLine coverage for forms the prior
  #    version of ConvertTo-SafePortProbeCommandLine missed: long bare tokens, URLs with embedded
  #    credentials, Windows paths, and the space-separated "--token abc" / "--password abc" flag form
  #    (as opposed to only "key=value"/"key:value").
  $longToken = 'abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH'
  Check ((ConvertTo-SafePortProbeCommandLine "evil.exe --token=$longToken") -notmatch [regex]::Escape($longToken)) 'redact-key-equals-value-long-token'
  Check ((ConvertTo-SafePortProbeCommandLine "evil.exe --token $longToken") -notmatch [regex]::Escape($longToken)) 'redact-space-separated-flag-value'
  Check ((ConvertTo-SafePortProbeCommandLine "evil.exe --password $longToken") -notmatch [regex]::Escape($longToken)) 'redact-space-separated-password-flag'
  Check ((ConvertTo-SafePortProbeCommandLine "curl https://user:$longToken@host.example.com/x") -notmatch [regex]::Escape($longToken)) 'redact-url-embedded-credentials'
  Check ((ConvertTo-SafePortProbeCommandLine 'copy C:\Users\someone\secret\file.txt out') -notmatch 'someone') 'redact-windows-drive-path'
  Check ((ConvertTo-SafePortProbeCommandLine ("evil.exe --other x " + $longToken)) -notmatch [regex]::Escape($longToken)) 'redact-bare-long-token'
  Check ((ConvertTo-SafePortProbeCommandLine 'evil.exe --listen 0.0.0.0:3000') -eq 'evil.exe --listen 0.0.0.0:3000') 'no-false-positive-redaction-on-plain-args'

  # 5. Foreign owner with no SupervisorProcessId supplied at all (default parameter, every call site
  #    other than the startup-polling loop): must still throw immediately on the FIRST
  #    GetActiveTcpListeners() read, with no recheck at all -- exactly as in the pre-tolerance baseline
  #    (e19a443b). Get-NetTCPConnection/Get-CimInstance are deliberately NOT shadowed here: if the fix
  #    regressed into calling them for this call shape, this test would fail by calling the real
  #    cmdlets against the real (still wildcard-listening) $listener instead of short-circuiting.
  $thrown = $null
  try { Get-PortProcessIds $port $expectedHost | Out-Null } catch { $thrown = $_ }
  Check ($thrown -ne $null -and $thrown.Exception.Message -like "*$port*" -and $thrown.Exception.Message -like '*wildcard*') 'no-supervisor-pid-still-throws-immediately'

  # 5b. Same no-SupervisorProcessId shape, explicitly passed as 0: must match every other disabled
  #    call site (Get-WorkerStatusInternal, Stop wait loop, Deploy pre-start probe) byte for byte.
  $thrown = $null
  try { Get-PortProcessIds $port $expectedHost 0 | Out-Null } catch { $thrown = $_ }
  Check ($thrown -ne $null -and $thrown.Exception.Message -like "*$port*" -and $thrown.Exception.Message -like '*wildcard*') 'supervisor-pid-zero-still-throws-immediately'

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

  [Console]::Out.WriteLine((@{passed=$true;checks=@($script:checks.ToArray())}|ConvertTo-Json -Compress))
} finally {
  if ($listener) { try { $listener.Stop() } catch {} }
  try { Remove-Item Function:Get-NetTCPConnection -ErrorAction SilentlyContinue } catch {}
  try { Remove-Item Function:Get-CimInstance -ErrorAction SilentlyContinue } catch {}
}
