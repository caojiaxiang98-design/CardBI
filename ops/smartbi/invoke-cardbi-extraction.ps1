[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('card_order2.v1')][string]$SourceAlias,
    [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9_.-]{1,128}$')][string]$Institution,
    [ValidatePattern('^\d{4}-\d{2}-\d{2}$')][string]$BusinessDate,
    [ValidateSet('Explicit','PreviousBusinessDay')][string]$BusinessDatePolicy = 'Explicit',
    [Parameter(Mandatory)][string]$PythonPath,
    [ValidateRange(1,86400)][int]$MaximumRuntimeSeconds = 7200,
    [switch]$PreflightOnly
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$ConfirmPreference = 'None'
$maximumOutputCharacters = 65536
$stableExitCodes = @(0,10,20,30,40,50)
$wrapperStage = 'INITIALIZATION'
$preflightTimeoutSeconds = [Math]::Min(30, $MaximumRuntimeSeconds)

function Test-CanonicalLocalPath([string]$Value) {
    if (-not $Value -or $Value -notmatch '^[A-Za-z]:\\[^\\]' -or $Value -match '^(\\\\|\\\\\?\\|\\\\\.\\)' -or $Value -match '(^|\\)\.\.?($|\\)') { return $false }
    try {
        if ([IO.Path]::GetFullPath($Value) -cne $Value) { return $false }
        $root = [IO.Path]::GetPathRoot($Value)
        $relative = $Value.Substring($root.Length)
        $current = $root
        foreach ($part in ($relative -split '\\')) {
            if (-not $part) { continue }
            $current = [IO.Path]::Combine($current, $part)
            if (Test-Path -LiteralPath $current) {
                $item = Get-Item -LiteralPath $current -Force
                if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { return $false }
            }
        }
        return $true
    } catch { return $false }
}

function Write-SafeEvent([string]$LogPath, [string]$Event, [string]$Code) {
    $payload = [ordered]@{ event = $Event; safe_error_code = $Code } | ConvertTo-Json -Compress
    [IO.File]::AppendAllText($LogPath, $payload + [Environment]::NewLine, [Text.UTF8Encoding]::new($false))
}

function Get-Sha256([string]$Path) {
    $stream = [IO.File]::OpenRead($Path)
    $algorithm = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($algorithm.ComputeHash($stream))).Replace('-', '') }
    finally { $algorithm.Dispose(); $stream.Dispose() }
}

function CreateTempFile([string]$Root, [string]$Suffix) {
    for ($attempt = 0; $attempt -lt 10; $attempt++) {
        $name = ([IO.Path]::GetRandomFileName() + $Suffix)
        $path = Join-Path $Root $name
        try {
            $stream = [IO.FileStream]::new($path, [IO.FileMode]::CreateNew, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None, 4096, [IO.FileOptions]::SequentialScan)
            return [pscustomobject]@{ Path = $path; Stream = $stream }
        } catch [IO.IOException] {}
    }
    throw 'temporary capture allocation failed'
}

function New-ControlledProcess([string]$FilePath, [string]$Arguments, [bool]$IncludeExtractionSecrets) {
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = $FilePath
    $start.Arguments = $Arguments
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.EnvironmentVariables.Clear()
    foreach ($name in @('SYSTEMROOT','WINDIR','PATH','PATHEXT','TEMP','TMP')) {
        $value = [Environment]::GetEnvironmentVariable($name, 'Process')
        if ($value) { $start.EnvironmentVariables[$name] = $value }
    }
    $preflightEnvironment = @(
        'CARDBI_SMARTBI_NODE_ID','CARDBI_DISTRIBUTION_ROOT','CARDBI_APPROVED_VERSION'
    )
    $collectorEnvironment = @(
        'CARDBI_SMARTBI_CAPABILITY_PROFILE','CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256',
        'CARDBI_SMARTBI_PROFILE_MODE','CARDBI_SMARTBI_PROFILE_ROOT','CARDBI_SMARTBI_ACCOUNT_KEY',
        'CARDBI_SMARTBI_EXECUTABLE','CARDBI_SMARTBI_RAW_ROOT','CARDBI_SMARTBI_STAGING_ROOT',
        'CARDBI_SMARTBI_TEMP_ROOT','CARDBI_SMARTBI_NODE_ID','CARDBI_SMARTBI_TIMEOUT_SECONDS',
        'CARDBI_SMARTBI_MAX_ATTEMPTS','CARDBI_SMARTBI_LEASE_SECONDS',
        'CARDBI_SMARTBI_TOOL_EXPIRES_AT_UTC','CARDBI_SMARTBI_CREDENTIAL_EXPIRES_AT_UTC',
        'CARDBI_SMARTBI_EXECUTABLE_SHA256','CARDBI_MAX_PACKAGE_BYTES','CARDBI_LOG_ROOT',
        'CARDBI_MYSQL_PROFILE',
        'CARDBI_MYSQL_HOST','CARDBI_MYSQL_PORT','CARDBI_MYSQL_COLLECTOR_DATABASE',
        'CARDBI_MYSQL_COLLECTOR_USERNAME','CARDBI_MYSQL_COLLECTOR_PASSWORD','CARDBI_MYSQL_TLS',
        'CARDBI_MYSQL_TLS_CA_PATH','CARDBI_MYSQL_POOL_SIZE','CARDBI_MYSQL_POOL_MAX_OVERFLOW',
        'CARDBI_MYSQL_POOL_WAIT_SECONDS','CARDBI_MYSQL_POOL_RECYCLE_SECONDS',
        'CARDBI_MYSQL_CONNECT_TIMEOUT_SECONDS','CARDBI_MYSQL_READ_TIMEOUT_SECONDS',
        'CARDBI_MYSQL_WRITE_TIMEOUT_SECONDS','CARDBI_MYSQL_STATEMENT_TIMEOUT_MS',
        'CARDBI_MYSQL_LOCK_WAIT_TIMEOUT_SECONDS','CARDBI_MYSQL_RETRY_COUNT',
        'CARDBI_MYSQL_RETRY_BACKOFF_MS'
    )
    $selectedEnvironment = if ($IncludeExtractionSecrets) { $preflightEnvironment + $collectorEnvironment } else { $preflightEnvironment }
    foreach ($name in $selectedEnvironment) {
        $value = [Environment]::GetEnvironmentVariable($name, 'Process')
        if ($null -ne $value) { $start.EnvironmentVariables[$name] = $value }
    }
    $start.EnvironmentVariables['PYTHONNOUSERSITE'] = '1'
    $start.EnvironmentVariables['PYTHONSAFEPATH'] = '1'
    $start.EnvironmentVariables['PYTHONUNBUFFERED'] = '1'
    $process = [Diagnostics.Process]::new()
    $process.StartInfo = $start
    return $process
}

function Invoke-BoundedProcess([string]$FilePath, [string]$Arguments, [int]$TimeoutSeconds, [string]$TempRoot, [bool]$IncludeExtractionSecrets = $false) {
    $process = New-ControlledProcess $FilePath $Arguments $IncludeExtractionSecrets
    $stdoutCapture = $null
    $stderrCapture = $null
    $stdoutBuffer = [byte[]]::new(4096)
    $stderrBuffer = [byte[]]::new(4096)
    $stdoutTask = $null
    $stderrTask = $null
    $stderrCount = 0L
    try {
        $stdoutCapture = CreateTempFile $TempRoot '.stdout.tmp'
        $stderrCapture = CreateTempFile $TempRoot '.stderr.tmp'
        $script:wrapperStage = 'PROCESS_START'
        if (-not $process.Start()) { throw 'process start failed' }
        $stdoutTask = $process.StandardOutput.BaseStream.ReadAsync($stdoutBuffer, 0, $stdoutBuffer.Length)
        $stderrTask = $process.StandardError.BaseStream.ReadAsync($stderrBuffer, 0, $stderrBuffer.Length)
        $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
        $script:wrapperStage = 'PROCESS_MONITOR'
        $stdoutComplete = $false
        $stderrComplete = $false
        while (-not ($process.HasExited -and $stdoutComplete -and $stderrComplete)) {
            if (-not $stdoutComplete -and $stdoutTask.IsCompleted) {
                $count = $stdoutTask.GetAwaiter().GetResult()
                if ($count -eq 0) { $stdoutComplete = $true }
                else {
                    $stdoutCapture.Stream.Write($stdoutBuffer, 0, $count)
                    $stdoutTask = $process.StandardOutput.BaseStream.ReadAsync($stdoutBuffer, 0, $stdoutBuffer.Length)
                }
            }
            if (-not $stderrComplete -and $stderrTask.IsCompleted) {
                $count = $stderrTask.GetAwaiter().GetResult()
                if ($count -eq 0) { $stderrComplete = $true }
                else {
                    $stderrCapture.Stream.Write($stderrBuffer, 0, $count)
                    $stderrCount += $count
                    $stderrTask = $process.StandardError.BaseStream.ReadAsync($stderrBuffer, 0, $stderrBuffer.Length)
                }
            }
            if ($stdoutCapture.Stream.Length + $stderrCapture.Stream.Length -gt $maximumOutputCharacters) {
                try { $process.Kill($true) } catch { try { $process.Kill() } catch {} }
                [void]$process.WaitForExit(5000)
                return [pscustomobject]@{ ExitCode = 40; TimedOut = $false; Overflow = $true; Stdout = ''; HadStderr = ($stderrCount -gt 0) }
            }
            if ([DateTime]::UtcNow -ge $deadline) {
                try { $process.Kill($true) } catch { try { $process.Kill() } catch {} }
                [void]$process.WaitForExit(5000)
                return [pscustomobject]@{ ExitCode = 50; TimedOut = $true; Overflow = $false; Stdout = ''; HadStderr = ($stderrCount -gt 0) }
            }
            if (-not ($process.HasExited -and $stdoutComplete -and $stderrComplete)) { Start-Sleep -Milliseconds 10 }
        }
        [void]$process.WaitForExit()
        $script:wrapperStage = 'PROCESS_READ'
        $exitCode = $process.ExitCode
        $stdoutCapture.Stream.Flush()
        $stdoutCapture.Stream.Position = 0
        $reader = [IO.StreamReader]::new($stdoutCapture.Stream, [Text.UTF8Encoding]::new($false, $true), $true, 4096, $true)
        try { $stdoutText = $reader.ReadToEnd() } finally { $reader.Dispose() }
        return [pscustomobject]@{ ExitCode = $exitCode; TimedOut = $false; Overflow = $false; Stdout = $stdoutText; HadStderr = ($stderrCount -gt 0) }
    } finally {
        if ($stdoutCapture) { $stdoutCapture.Stream.Dispose(); [IO.File]::Delete($stdoutCapture.Path) }
        if ($stderrCapture) { $stderrCapture.Stream.Dispose(); [IO.File]::Delete($stderrCapture.Path) }
        $process.Dispose()
    }
}

function Test-ExactKeys($Event, [string[]]$Required, [string[]]$Optional) {
    $keys = @($Event.psobject.Properties.Name)
    return -not @($Required | Where-Object { $_ -notin $keys }).Count -and -not @($keys | Where-Object { $_ -notin ($Required + $Optional) }).Count
}

function Test-BoundedCounter($Value, [long]$Minimum = 0) {
    return ($Value -is [int] -or $Value -is [long]) -and [long]$Value -ge $Minimum -and [long]$Value -le 9223372036854775807
}

function Test-CanonicalDate([object]$Value) {
    if ($Value -isnot [string] -or $Value -notmatch '^\d{4}-\d{2}-\d{2}$') { return $false }
    $parsed = [DateTime]::MinValue
    return [DateTime]::TryParseExact($Value, 'yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::None, [ref]$parsed) -and $parsed.ToString('yyyy-MM-dd') -ceq $Value
}

function Test-SafeObservedVersion($Value) {
    # Match the Python event boundary: opaque UTF-8 audit text, never version dispatch.
    if ($Value -isnot [string] -or -not $Value -or $Value -cne $Value.Trim()) { return $false }
    try { if ([Text.UTF8Encoding]::new($false, $true).GetByteCount($Value) -gt 256) { return $false } }
    catch { return $false }
    for ($index = 0; $index -lt $Value.Length; $index++) {
        $category = [Globalization.CharUnicodeInfo]::GetUnicodeCategory($Value, $index).ToString()
        if ($category -in @('Control','Format','Surrogate','PrivateUse','OtherNotAssigned','LineSeparator','ParagraphSeparator')) { return $false }
        if ([char]::IsHighSurrogate($Value[$index])) { $index++ }
    }
    if ($Value -match '(?i)(?:[\\/]|--|\b(?:access token|api key|session cookie|authorization code|transaction id|order id|account key)\b\s*[:=]|\b(?:CARDBI_)?SYNTHETIC_CREDENTIAL(?:_[0-9]+)?\b|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|\bBearer\s+\S+|\d{12,19})') { return $false }
    foreach ($assignment in [regex]::Matches($Value, '(?<![A-Za-z0-9_-])([A-Za-z][A-Za-z0-9_-]*)\s*[:=]')) {
        $segments = $assignment.Groups[1].Value.ToLowerInvariant() -split '[_-]+'
        if (@($segments | Where-Object { $_ -in @('credential','credentials','passphrase','passwd','password','pwd','secret','secrets','token','tokens') }).Count -or ($segments -join '') -in @('accesskey','accesstoken','accountkey','apikey',('authorization' + 'code'),'bearertoken','clientsecret','clienttoken','idtoken','orderid','privatekey','refreshtoken','secretkey','sessioncookie','sessionkey','stderr','stdout','transactionid','username')) { return $false }
    }
    return $true
}

function Test-SafeChildEvent($Event) {
    if ($Event -isnot [pscustomobject] -or $Event.event -isnot [string]) { return $false }
    if ($Event.event -eq 'PACKAGE_READY') {
        return (Test-ExactKeys $Event @('event','run_id','row_count') @()) -and [string]$Event.run_id -match '^run-[a-f0-9]{32}$' -and (Test-BoundedCounter $Event.row_count)
    }
    $identity = @('event','run_id','source_alias','institution_alias','business_date','state')
    if ([string]$Event.run_id -notmatch '^[0-7][0-9A-HJKMNP-TV-Z]{25}$' -or [string]$Event.source_alias -notmatch '^source\.[a-z0-9-]{1,48}$' -or [string]$Event.institution_alias -notmatch '^institution\.[a-f0-9]{16}$' -or -not (Test-CanonicalDate $Event.business_date)) { return $false }
    if ($null -ne $Event.tool_version -and -not (Test-SafeObservedVersion $Event.tool_version)) { return $false }
    if ($null -ne $Event.capability_profile_id -or $null -ne $Event.capability_profile_sha256) {
        if ($Event.capability_profile_id -isnot [string] -or $Event.capability_profile_id -cne 'smartbi-native-query-v1' -or $Event.capability_profile_sha256 -isnot [string] -or $Event.capability_profile_sha256 -cnotmatch '^[a-f0-9]{64}$') { return $false }
    }
    if ($Event.event -eq 'SMARTBI_EXTRACTION') {
        $required = $identity + @('stage','attempt','duration_ms')
        $optional = @('raw_row_count','parsed_row_count','accepted_count','duplicate_count','conflict_count','quarantined_count','safe_error_code','tool_version','capability_profile_id','capability_profile_sha256')
        if (-not (Test-ExactKeys $Event $required $optional) -or [string]$Event.state -notin @('started','succeeded','retrying','failed') -or [string]$Event.stage -notin @('invocation','source_result','raw_package','checkpoint') -or -not (Test-BoundedCounter $Event.attempt 1) -or [long]$Event.attempt -gt 6 -or -not (Test-BoundedCounter $Event.duration_ms)) { return $false }
        foreach ($name in @('raw_row_count','parsed_row_count','accepted_count','duplicate_count','conflict_count','quarantined_count')) { if ($null -ne $Event.$name -and -not (Test-BoundedCounter $Event.$name)) { return $false } }
        if ($null -ne $Event.safe_error_code -and [string]$Event.safe_error_code -notin @('AUTHENTICATION_FAILED','SOURCE_SCHEMA_MISMATCH','SOURCE_COUNT_MISMATCH','TRANSIENT_FAILURE','TOOL_EXPIRED','CREDENTIAL_EXPIRED','UNMAPPED_SOURCE_ERROR')) { return $false }
        return (($Event.state -in @('failed','retrying')) -eq ($null -ne $Event.safe_error_code))
    }
    if ($Event.event -eq 'SMARTBI_HEALTH') {
        $required = $identity + @('tool_expiry_state','credential_expiry_state','disk_status','consecutive_transient_failures','alert_codes')
        $optional = @('tool_version','checkpoint_age_seconds','safe_error_code','capability_profile_id','capability_profile_sha256')
        if (-not (Test-ExactKeys $Event $required $optional) -or [string]$Event.state -notin @('healthy','degraded','unhealthy') -or [string]$Event.tool_expiry_state -notin @('healthy','near_expiry','expired','unknown') -or [string]$Event.credential_expiry_state -notin @('healthy','near_expiry','expired','unknown') -or [string]$Event.disk_status -notin @('healthy','low') -or -not (Test-BoundedCounter $Event.consecutive_transient_failures)) { return $false }
        if ($null -ne $Event.checkpoint_age_seconds -and -not (Test-BoundedCounter $Event.checkpoint_age_seconds)) { return $false }
        if ($null -ne $Event.safe_error_code -and [string]$Event.safe_error_code -notin @('AUTHENTICATION_FAILED','SOURCE_SCHEMA_MISMATCH','SOURCE_COUNT_MISMATCH','TRANSIENT_FAILURE','TOOL_EXPIRED','CREDENTIAL_EXPIRED','UNMAPPED_SOURCE_ERROR')) { return $false }
        if ($Event.alert_codes -isnot [Array] -or @($Event.alert_codes).Count -gt 11 -or @($Event.alert_codes | Where-Object { $_ -isnot [string] -or [string]$_ -notin @('TOOL_EXPIRED','CREDENTIAL_EXPIRED','TOOL_NEAR_EXPIRY','CREDENTIAL_NEAR_EXPIRY','AUTHENTICATION_FAILURE','SOURCE_SCHEMA_MISMATCH','SOURCE_COUNT_MISMATCH','MISSING_LAST_SUCCESS','CHECKPOINT_STALE','DISK_LOW','REPEATED_TRANSIENT_FAILURE') }).Count) { return $false }
        return $true
    }
    return $false
}

try {
    $wrapperStage = 'INPUT_VALIDATION'
    if ($BusinessDatePolicy -eq 'PreviousBusinessDay') {
        $china = [TimeZoneInfo]::FindSystemTimeZoneById('China Standard Time')
        $BusinessDate = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $china).Date.AddDays(-1).ToString('yyyy-MM-dd')
    }
    if (-not $BusinessDate) { exit 10 }
    $pathVariables = @('CARDBI_SMARTBI_EXECUTABLE','CARDBI_LOG_ROOT','CARDBI_SMARTBI_RAW_ROOT','CARDBI_SMARTBI_STAGING_ROOT','CARDBI_SMARTBI_TEMP_ROOT','CARDBI_DISTRIBUTION_ROOT')
    if (-not (Test-CanonicalLocalPath $PythonPath)) { exit 30 }
    foreach ($name in $pathVariables) {
        $value = [Environment]::GetEnvironmentVariable($name, 'Process')
        if (-not (Test-CanonicalLocalPath $value)) { exit 30 }
    }
    if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf) -or -not (Test-Path -LiteralPath $env:CARDBI_SMARTBI_EXECUTABLE -PathType Leaf) -or -not (Test-Path -LiteralPath $env:CARDBI_LOG_ROOT -PathType Container) -or -not (Test-Path -LiteralPath $env:CARDBI_SMARTBI_RAW_ROOT -PathType Container) -or -not (Test-Path -LiteralPath $env:CARDBI_SMARTBI_STAGING_ROOT -PathType Container) -or -not (Test-Path -LiteralPath $env:CARDBI_SMARTBI_TEMP_ROOT -PathType Container) -or -not (Test-Path -LiteralPath $env:CARDBI_DISTRIBUTION_ROOT -PathType Container)) { exit 30 }
    if ($env:CARDBI_APPROVED_VERSION -notmatch '^\d+\.\d+\.\d+$' -or $env:CARDBI_SMARTBI_EXECUTABLE_SHA256 -notmatch '^[a-fA-F0-9]{64}$') { exit 30 }
    $stamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')
    $safeUnit = "$SourceAlias-$Institution-$BusinessDate-$stamp"
    $safeLog = Join-Path $env:CARDBI_LOG_ROOT "$safeUnit.jsonl"

    $actualCliHash = Get-Sha256 $env:CARDBI_SMARTBI_EXECUTABLE
    $wrapperStage = 'PYTHON_VERSION'
    if ($actualCliHash -cne ($env:CARDBI_SMARTBI_EXECUTABLE_SHA256).ToUpperInvariant()) { Write-SafeEvent $safeLog 'PREFLIGHT_FAILED' 'SMARTBI_ARTIFACT_INVALID'; exit 30 }
    $pythonVersion = Invoke-BoundedProcess $PythonPath '--version' $preflightTimeoutSeconds $env:CARDBI_SMARTBI_TEMP_ROOT
    if ($pythonVersion.TimedOut) { Write-SafeEvent $safeLog 'PREFLIGHT_FAILED' 'PYTHON_PREFLIGHT_TIMEOUT'; exit 50 }
    if ($pythonVersion.Overflow) { Write-SafeEvent $safeLog 'PREFLIGHT_FAILED' 'PYTHON_VERSION_OUTPUT_LIMIT'; exit 30 }
    if ($pythonVersion.ExitCode -ne 0) { Write-SafeEvent $safeLog 'PREFLIGHT_FAILED' 'PYTHON_VERSION_COMMAND_FAILED'; exit 30 }
    if ($pythonVersion.Stdout.Trim() -notmatch '^Python 3\.14\.\d+$') { Write-SafeEvent $safeLog 'PREFLIGHT_FAILED' 'PYTHON_VERSION_UNSUPPORTED'; exit 30 }

    $importCode = "import importlib.metadata,json,pathlib,cardbi;print(json.dumps({'marker':'CARDBI_IMPORT_OK','version':importlib.metadata.version('cardbi'),'origin':str(pathlib.Path(cardbi.__file__).resolve().parent)}))"
    $wrapperStage = 'PYTHON_IMPORT'
    $pythonImport = Invoke-BoundedProcess $PythonPath ("-I -c `"$importCode`"") $preflightTimeoutSeconds $env:CARDBI_SMARTBI_TEMP_ROOT
    if ($pythonImport.TimedOut) { Write-SafeEvent $safeLog 'PREFLIGHT_FAILED' 'PYTHON_PREFLIGHT_TIMEOUT'; exit 50 }
    try { $importEvidence = $pythonImport.Stdout | ConvertFrom-Json } catch { $importEvidence = $null }
    $originValid = $importEvidence -and (Test-CanonicalLocalPath ([string]$importEvidence.origin)) -and ([IO.Path]::GetFullPath([string]$importEvidence.origin).StartsWith([IO.Path]::GetFullPath($env:CARDBI_DISTRIBUTION_ROOT) + '\',[StringComparison]::OrdinalIgnoreCase) -or [IO.Path]::GetFullPath([string]$importEvidence.origin) -ceq [IO.Path]::GetFullPath($env:CARDBI_DISTRIBUTION_ROOT))
    if ($pythonImport.Overflow -or $pythonImport.ExitCode -ne 0 -or $importEvidence.marker -ne 'CARDBI_IMPORT_OK' -or $importEvidence.version -cne $env:CARDBI_APPROVED_VERSION -or -not $originValid) { Write-SafeEvent $safeLog 'PREFLIGHT_FAILED' 'PYTHON_ORIGIN_INVALID'; exit 30 }
    if ($PreflightOnly) { Write-SafeEvent $safeLog 'PREFLIGHT_READY' 'NONE'; exit 0 }

    $arguments = "-I -m cardbi.operations.smartbi_extract --source-alias $SourceAlias --institution $Institution --business-date $BusinessDate"
    $wrapperStage = 'EXTRACTION'
    $result = Invoke-BoundedProcess $PythonPath $arguments $MaximumRuntimeSeconds $env:CARDBI_SMARTBI_TEMP_ROOT $true
    if ($result.TimedOut) { Write-SafeEvent $safeLog 'EXTRACTION_INTERRUPTED' 'WRAPPER_TIMEOUT'; exit 50 }
    if ($result.Overflow) { Write-SafeEvent $safeLog 'EXTRACTION_FAILED' 'CHILD_OUTPUT_LIMIT'; exit 40 }
    if ($result.ExitCode -notin $stableExitCodes) { Write-SafeEvent $safeLog 'EXTRACTION_FAILED' 'UNEXPECTED_CHILD_EXIT'; exit 40 }
    if (-not $result.Stdout.Trim() -and $result.HadStderr) { Write-SafeEvent $safeLog 'EXTRACTION_FAILED' 'CHILD_STDERR_DISCARDED'; if ($result.ExitCode -eq 0) { exit 40 } else { exit $result.ExitCode } }
    if (-not $result.Stdout.Trim() -and $result.ExitCode -ne 0) { Write-SafeEvent $safeLog 'EXTRACTION_FAILED' 'CHILD_NO_SAFE_OUTPUT'; exit $result.ExitCode }
    foreach ($line in ($result.Stdout -split "`r?`n")) {
        if (-not $line) { continue }
        try { $event = $line | ConvertFrom-Json } catch { Write-SafeEvent $safeLog 'EXTRACTION_FAILED' 'UNSAFE_CHILD_OUTPUT'; exit 40 }
        if (-not (Test-SafeChildEvent $event)) { Write-SafeEvent $safeLog 'EXTRACTION_FAILED' 'UNSAFE_CHILD_OUTPUT'; exit 40 }
        [IO.File]::AppendAllText($safeLog, ($event | ConvertTo-Json -Compress) + [Environment]::NewLine, [Text.UTF8Encoding]::new($false))
    }
    exit $result.ExitCode
} catch {
    if ($safeLog) { Write-SafeEvent $safeLog 'EXTRACTION_FAILED' "WRAPPER_INTERNAL_$wrapperStage" }
    exit 40
}
