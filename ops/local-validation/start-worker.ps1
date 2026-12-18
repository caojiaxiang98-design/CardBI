# Run in a dedicated interactive PowerShell. Starts the Worker, never submits a job.
$ErrorActionPreference = 'Stop'
$taskProject = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$taskCipher = Join-Path $taskProject 'raw\local-validation\console-runtime\runtime.dpapi'
$taskPrevious = @{}
$taskBytes = $null
$taskConfig = $null
$taskChanged = $false
$taskRequired = @('CONTROL_DSN','READ_DSN','WORKER_DSN','EXECUTABLE','EXECUTABLE_SHA256','CAPABILITY_PROFILE','CAPABILITY_SHA256','PROFILE_ROOT','STORAGE_ROOT','BINDING_GENERATION')
$taskOptional = @('SOURCE_TIMEOUT_SECONDS','PROFILE_MODE','LISTEN_HOST','LISTEN_PORT')
try {
    Add-Type -AssemblyName System.Security
    $taskBytes = [Security.Cryptography.ProtectedData]::Unprotect(
        [IO.File]::ReadAllBytes($taskCipher), $null,
        [Security.Cryptography.DataProtectionScope]::CurrentUser)
    $taskConfig = [Text.Encoding]::UTF8.GetString($taskBytes) | ConvertFrom-Json
    foreach ($taskName in $taskRequired) {
        if ([string]::IsNullOrWhiteSpace($taskConfig.('CARDBI_LOCAL_' + $taskName))) {
            throw 'LOCAL_WORKER_CONFIGURATION_INCOMPLETE'
        }
    }
    foreach ($taskEntry in @(Get-ChildItem Env: | Where-Object { $_.Name -match '^(CARDBI_|SMARTBI_)' })) {
        $taskPrevious[$taskEntry.Name] = $taskEntry.Value
    }
    $taskChanged = $true
    foreach ($taskKey in $taskPrevious.Keys) { Remove-Item -LiteralPath ('Env:' + $taskKey) }
    foreach ($taskName in ($taskRequired + $taskOptional)) {
        $taskKey = 'CARDBI_LOCAL_' + $taskName
        $taskValue = $taskConfig.$taskKey
        if ($null -ne $taskValue) { [Environment]::SetEnvironmentVariable($taskKey, $taskValue, 'Process') }
    }
    & (Join-Path $taskProject '.venv\Scripts\cardbi-local-worker.exe') --actor-ref local-admin --institution-id 100570000001 --worker-id local-worker --dashboard
    if ($LASTEXITCODE -ne 0) { throw 'LOCAL_WORKER_START_FAILED' }
} catch {
    Write-Error 'LOCAL_WORKER_START_FAILED'
    exit 1
} finally {
    if ($taskChanged) {
        foreach ($taskEntry in @(Get-ChildItem Env: | Where-Object { $_.Name -match '^(CARDBI_|SMARTBI_)' })) {
            Remove-Item -LiteralPath $taskEntry.PSPath
        }
        foreach ($taskKey in $taskPrevious.Keys) { [Environment]::SetEnvironmentVariable($taskKey, $taskPrevious[$taskKey], 'Process') }
    }
    if ($null -ne $taskBytes) { [Array]::Clear($taskBytes, 0, $taskBytes.Length) }
    $taskPrevious.Clear()
    $taskConfig = $taskValue = $taskEntry = $null
}
