[CmdletBinding(SupportsShouldProcess)]
param()

$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$statePath = Join-Path $projectRoot 'raw/local-validation/remote-runtime/runtime.json'
if (!(Test-Path -LiteralPath $statePath)) { return }
$state = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
$launcherPath = Join-Path $projectRoot 'ops/local-validation/start-remote-access.py'
$tunnelPath = Join-Path $projectRoot 'raw/tools/cloudflared/cloudflared.exe'

foreach ($kind in @('tunnel', 'gateway')) {
    $recordedId = $state.($kind + '_pid')
    if (!$recordedId) { continue }
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $([int]$recordedId)"
    if (!$process) { continue }
    if ($kind -eq 'tunnel') {
        $matchesTask = ($process.ExecutablePath -ieq $tunnelPath) -and
            ($process.CommandLine -like '*--url http://127.0.0.1:8088*')
    } else {
        $matchesTask = ($process.CommandLine -like "*$launcherPath*gateway*")
    }
    if (!$matchesTask) { throw "Recorded $kind process does not match this project; stopped nothing further." }
    if ($PSCmdlet.ShouldProcess("CardBI $kind process $recordedId", 'Stop')) {
        Stop-Process -Id ([int]$recordedId) -ErrorAction Stop
    }
}
