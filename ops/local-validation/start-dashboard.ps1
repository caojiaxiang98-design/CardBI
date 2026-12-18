# Local dashboard Web only. Run in a dedicated interactive PowerShell -NoProfile session.
# Dot sourcing defines functions without reading configuration or starting any process.

function Read-CardbiDashboardDpapi {
    param([Parameter(Mandatory = $true)][string]$Path)
    $taskBytes = $null
    try {
        Add-Type -AssemblyName System.Security
        $taskBytes = [Security.Cryptography.ProtectedData]::Unprotect(
            [IO.File]::ReadAllBytes($Path), $null,
            [Security.Cryptography.DataProtectionScope]::CurrentUser
        )
        return ([Text.Encoding]::UTF8.GetString($taskBytes) | ConvertFrom-Json -ErrorAction Stop)
    } catch {
        throw 'LOCAL_DASHBOARD_START_FAILED'
    } finally {
        if ($null -ne $taskBytes) { [Array]::Clear($taskBytes, 0, $taskBytes.Length) }
    }
}

function Test-CardbiDashboardPortBusy {
    return [bool]@([Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners() |
        Where-Object { $_.Port -eq 8091 }).Count
}

function Invoke-CardbiDashboardConsole {
    param([Parameter(Mandatory = $true)][string]$Project)
    # Do not capture, pipe, redirect, or log: the CLI requires a terminal for its bootstrap code.
    & (Join-Path $Project '.venv\Scripts\cardbi-local-console.exe') --dashboard --actor-ref local-admin --institution-id 100570000001
    if ($LASTEXITCODE -ne 0) { throw 'LOCAL_DASHBOARD_START_FAILED' }
}

function Start-CardbiDashboard {
    $ErrorActionPreference = 'Stop'
    $taskProject = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
    $taskRoot = Join-Path $taskProject 'raw\local-validation\console-runtime'
    $taskCipher = Join-Path $taskRoot 'runtime.dpapi'
    $taskCursorCipher = Join-Path $taskRoot 'dashboard-cursor.dpapi'
    $taskConfig = $null
    $taskCursorConfig = $null
    $taskValue = $null
    $taskPrevious = @{}
    $taskEnvironmentChanged = $false
    $taskWebKeys = @(
        'CARDBI_LOCAL_CONTROL_DSN', 'CARDBI_LOCAL_READ_DSN', 'CARDBI_LOCAL_STORAGE_ROOT',
        'CARDBI_DASHBOARD_CURSOR_KEY'
    )
    try {
        foreach ($taskPath in @($taskCipher, $taskCursorCipher,
                (Join-Path $taskProject '.venv\Scripts\cardbi-local-console.exe'))) {
            if (-not (Test-Path -LiteralPath $taskPath -PathType Leaf)) {
                throw 'LOCAL_DASHBOARD_START_FAILED'
            }
        }
        # No process stopping or fallback to another port. Fail before decrypting if occupied.
        if (Test-CardbiDashboardPortBusy) {
            throw 'LOCAL_DASHBOARD_START_FAILED'
        }
        $taskConfig = Read-CardbiDashboardDpapi -Path $taskCipher
        $taskCursorConfig = Read-CardbiDashboardDpapi -Path $taskCursorCipher
        if (@($taskCursorConfig.PSObject.Properties).Count -ne 1 -or
            $taskCursorConfig.PSObject.Properties.Name -cne 'CARDBI_DASHBOARD_CURSOR_KEY' -or
            $taskCursorConfig.CARDBI_DASHBOARD_CURSOR_KEY -isnot [string] -or
            $taskCursorConfig.CARDBI_DASHBOARD_CURSOR_KEY -cnotmatch '\A[0-9a-f]{64}\z') {
            throw 'LOCAL_DASHBOARD_START_FAILED'
        }
        foreach ($taskRole in @('control', 'read')) {
            $taskKey = 'CARDBI_LOCAL_' + $taskRole.ToUpperInvariant() + '_DSN'
            $taskValue = $taskConfig.$taskKey
            # Deliberately pin the explicitly approved instance/schema and existing role names.
            $taskPattern = '\Amysql\+pymysql://cardbi_local_' + $taskRole +
                ':[^@\s]+@127\.0\.0\.1:3307/cardbi_local_validation\z'
            if ($taskValue -isnot [string] -or $taskValue -cnotmatch $taskPattern) {
                throw 'LOCAL_DASHBOARD_START_FAILED'
            }
        }
        $taskValue = $taskConfig.CARDBI_LOCAL_STORAGE_ROOT
        if ($taskValue -isnot [string] -or [string]::IsNullOrWhiteSpace($taskValue) -or
            $taskValue -ne $taskValue.Trim() -or $taskValue -match '[\x00-\x1f]') {
            throw 'LOCAL_DASHBOARD_START_FAILED'
        }
        # The native console inherits only these four application settings. Remove any
        # inherited local Worker, source/profile, formal DB, or stale dashboard settings.
        foreach ($taskEntry in @(Get-ChildItem Env: | Where-Object {
                    $_.Name -match '^(CARDBI_|SMARTBI_)'
                })) {
            $taskPrevious[$taskEntry.Name] = $taskEntry.Value
        }
        $taskEnvironmentChanged = $true
        foreach ($taskKey in $taskPrevious.Keys) {
            Remove-Item -LiteralPath ('Env:' + $taskKey) -ErrorAction SilentlyContinue
        }
        foreach ($taskKey in $taskWebKeys) {
            $taskValue = if ($taskKey -eq 'CARDBI_DASHBOARD_CURSOR_KEY') {
                $taskCursorConfig.$taskKey
            } else { $taskConfig.$taskKey }
            [Environment]::SetEnvironmentVariable($taskKey, $taskValue, 'Process')
        }
        Invoke-CardbiDashboardConsole -Project $taskProject
    } catch {
        # Never surface decrypt/JSON/path/DSN exception details or secret-bearing commands.
        throw 'LOCAL_DASHBOARD_START_FAILED'
    } finally {
        if ($taskEnvironmentChanged) {
            foreach ($taskKey in $taskWebKeys) {
                Remove-Item -LiteralPath ('Env:' + $taskKey) -ErrorAction SilentlyContinue
            }
            foreach ($taskKey in $taskPrevious.Keys) {
                [Environment]::SetEnvironmentVariable($taskKey, $taskPrevious[$taskKey], 'Process')
            }
        }
        $taskPrevious.Clear()
        $taskConfig = $null
        $taskCursorConfig = $null
        $taskValue = $null
        $taskEntry = $null
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    try { Start-CardbiDashboard } catch {
        Write-Error 'LOCAL_DASHBOARD_START_FAILED'
        exit 1
    }
}
