# Starts only the approved local Web process. Never starts a collection Worker.
$ErrorActionPreference = 'Stop'
$taskProject = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$taskRoot = Join-Path $taskProject 'raw\local-validation\console-runtime'
$taskCipher = Join-Path $taskRoot 'runtime.dpapi'
if (-not (Test-Path -LiteralPath $taskCipher -PathType Leaf)) {
    throw 'Local deployment configuration is missing.'
}
if (Get-NetTCPConnection -LocalPort 8091 -State Listen -ErrorAction SilentlyContinue) {
    throw 'Port 8091 is already in use; no process was stopped.'
}
Add-Type -AssemblyName System.Security
$taskBytes = [Security.Cryptography.ProtectedData]::Unprotect(
    [IO.File]::ReadAllBytes($taskCipher), $null,
    [Security.Cryptography.DataProtectionScope]::CurrentUser
)
try {
    $taskConfig = [Text.Encoding]::UTF8.GetString($taskBytes) | ConvertFrom-Json
    # Keep Worker/profile/source authority out of the Web environment.
    Get-ChildItem Env:CARDBI_LOCAL_* | ForEach-Object { Remove-Item -LiteralPath $_.PSPath }
    foreach ($taskKey in @('CARDBI_LOCAL_CONTROL_DSN', 'CARDBI_LOCAL_READ_DSN', 'CARDBI_LOCAL_STORAGE_ROOT')) {
        $taskValue = $taskConfig.$taskKey
        if ([string]::IsNullOrWhiteSpace($taskValue)) { throw 'Incomplete local Web configuration.' }
        [Environment]::SetEnvironmentVariable($taskKey, $taskValue, 'Process')
    }
    & (Join-Path $taskProject '.venv\Scripts\cardbi-local-console.exe') --actor-ref local-admin --institution-id 100570000001
} finally {
    [Array]::Clear($taskBytes, 0, $taskBytes.Length)
    foreach ($taskKey in @('CARDBI_LOCAL_CONTROL_DSN', 'CARDBI_LOCAL_READ_DSN', 'CARDBI_LOCAL_STORAGE_ROOT')) {
        [Environment]::SetEnvironmentVariable($taskKey, $null, 'Process')
    }
    $taskConfig = $null
    $taskValue = $null
}
