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
# equivalent Node-side probe. Get-NetTCPConnection and Get-CimInstance (both ordinary
# cmdlets, unlike the static IPGlobalProperties call) are shadowed below to control the
# "owning process" side deterministically without starting any real Worker/helper service.
$listener = $null
try {
  $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Any, 0)
  $listener.Start()
  $port = $listener.LocalEndpoint.Port
  $expectedHost = '127.0.0.1'

  # 1. Transient probe: GetActiveTcpListeners sees the wildcard bind (it is still live), but the
  #    Get-NetTCPConnection recheck reports it already gone (the probe closed between the two reads).
  #    No SupervisorProcessId is required for this path; it is a universal transient signal.
  function Get-NetTCPConnection { param($State, $LocalPort, $ErrorAction) @() }
  $transientFlag = $false
  $ids = @(Get-PortProcessIds $port $expectedHost 0 ([ref]$transientFlag))
  Check ($transientFlag -eq $true -and $ids.Count -eq 0) 'transient-probe-vanished-returns-empty'
  Remove-Item Function:Get-NetTCPConnection

  # 2. Transient probe that leaves behind a genuine local-only listener once rechecked: the function
  #    must fall through to returning that local owner rather than treating it as still foreign.
  function Get-NetTCPConnection {
    param($State, $LocalPort, $ErrorAction)
    @([pscustomobject]@{ LocalAddress = '127.0.0.1'; LocalPort = $LocalPort; OwningProcess = 4242 })
  }
  $transientFlag = $false
  $ids = @(Get-PortProcessIds $port $expectedHost 0 ([ref]$transientFlag))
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

  # 5. Foreign owner with no SupervisorProcessId supplied at all (default parameter, every call site
  #    other than the startup-polling loop): must still throw immediately, unchanged from before.
  function Get-NetTCPConnection {
    param($State, $LocalPort, $ErrorAction)
    @([pscustomobject]@{ LocalAddress = '0.0.0.0'; LocalPort = $LocalPort; OwningProcess = 6666 })
  }
  function Get-CimInstance {
    param($ClassName, $Filter, $ErrorAction)
    @([pscustomobject]@{ ProcessId = 6666; Name = 'other.exe'; CommandLine = 'other.exe' })
  }
  $thrown = $null
  try { Get-PortProcessIds $port $expectedHost | Out-Null } catch { $thrown = $_ }
  Check ($thrown -ne $null -and $thrown.Exception.Message -like '*6666*') 'no-supervisor-pid-still-throws-immediately'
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

  # 7. No listener at all on the port: returns empty, default behaviour unaffected.
  $emptyIds = @(Get-PortProcessIds ($port + 1) $expectedHost)
  Check ($emptyIds.Count -eq 0) 'no-listener-returns-empty'

  [Console]::Out.WriteLine((@{passed=$true;checks=@($script:checks.ToArray())}|ConvertTo-Json -Compress))
} finally {
  if ($listener) { try { $listener.Stop() } catch {} }
  try { Remove-Item Function:Get-NetTCPConnection -ErrorAction SilentlyContinue } catch {}
  try { Remove-Item Function:Get-CimInstance -ErrorAction SilentlyContinue } catch {}
}
