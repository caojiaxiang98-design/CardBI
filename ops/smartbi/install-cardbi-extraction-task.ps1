[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9_.\\$-]{1,128}$')][string]$ServiceAccount,
    [Parameter(Mandatory)][ValidateSet('card_order2.v1')][string]$SourceAlias,
    [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9_.-]{1,128}$')][string]$Institution,
    [Parameter(Mandatory)][string]$RunnerPath,
    [Parameter(Mandatory)][string]$PythonPath,
    [ValidatePattern('^([01]\d|2[0-3]):[0-5]\d$')][string]$DailyAt = '02:00',
    [switch]$PreflightOnly
)
$ErrorActionPreference = 'Stop'
function Test-CanonicalLocalPath([string]$Value) {
    if (-not $Value -or $Value -notmatch '^[A-Za-z]:\\[^\\]' -or $Value -match '^(\\\\|\\\\\?\\|\\\\\.\\)' -or $Value -match '(^|\\)\.\.?($|\\)') { return $false }
    try { return [IO.Path]::GetFullPath($Value) -ceq $Value } catch { return $false }
}
if (-not (Test-CanonicalLocalPath $RunnerPath) -or -not (Test-CanonicalLocalPath $PythonPath)) { throw 'Approved canonical local paths are required.' }
if (-not (Test-Path -LiteralPath $RunnerPath -PathType Leaf)) { throw 'Runner path is invalid.' }
if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) { throw 'Python path is invalid.' }
$taskName = "CardBI-SmartBI-$SourceAlias-$Institution"
$preflightArgument = if ($PreflightOnly) { ' -PreflightOnly' } else { '' }
$argument = "-NoProfile -NonInteractive -ExecutionPolicy AllSigned -File `"$RunnerPath`" -SourceAlias `"$SourceAlias`" -Institution `"$Institution`" -BusinessDatePolicy PreviousBusinessDay -PythonPath `"$PythonPath`"$preflightArgument"
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $argument -WorkingDirectory (Split-Path -Parent $RunnerPath)
$dailyTrigger = New-ScheduledTaskTrigger -Daily -At $DailyAt
$startupTrigger = New-ScheduledTaskTrigger -AtStartup
$triggers = @($dailyTrigger, $startupTrigger)
$principal = New-ScheduledTaskPrincipal -UserId $ServiceAccount -LogonType ServiceAccount -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 3) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 15)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers -Principal $principal -Settings $settings -Force | Out-Null
