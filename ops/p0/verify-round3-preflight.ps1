[CmdletBinding(DefaultParameterSetName = 'Task9')]
param(
    [Parameter(Mandatory = $true)]
    [string]$BaselinePath,

    [Parameter(Mandatory = $true, ParameterSetName = 'Task7')]
    [switch]$RequireZeroFormalSource,

    [Parameter(Mandatory = $true, ParameterSetName = 'Task9')]
    [string]$ExpectedCampaignId,

    [Parameter(Mandatory = $true)]
    [string]$OutputPath
)

# PowerShell 7; fail-closed verification. Never invokes SmartBI or repairs state.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

if (-not ('CardBi.P0.BoundedJob' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Threading;

namespace CardBi.P0
{
    public sealed class BoundedJob : IDisposable
    {
        private const uint JobObjectExtendedLimitInformation = 9;
        private const uint JobObjectBasicAccountingInformation = 1;
        private const uint JobObjectLimitKillOnJobClose = 0x00002000;
        private IntPtr handle;

        [StructLayout(LayoutKind.Sequential)]
        private struct IoCounters
        {
            public ulong ReadOperationCount;
            public ulong WriteOperationCount;
            public ulong OtherOperationCount;
            public ulong ReadTransferCount;
            public ulong WriteTransferCount;
            public ulong OtherTransferCount;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct BasicLimitInformation
        {
            public long PerProcessUserTimeLimit;
            public long PerJobUserTimeLimit;
            public uint LimitFlags;
            public UIntPtr MinimumWorkingSetSize;
            public UIntPtr MaximumWorkingSetSize;
            public uint ActiveProcessLimit;
            public UIntPtr Affinity;
            public uint PriorityClass;
            public uint SchedulingClass;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct ExtendedLimitInformation
        {
            public BasicLimitInformation BasicLimitInformation;
            public IoCounters IoInfo;
            public UIntPtr ProcessMemoryLimit;
            public UIntPtr JobMemoryLimit;
            public UIntPtr PeakProcessMemoryUsed;
            public UIntPtr PeakJobMemoryUsed;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct BasicAccountingInformation
        {
            public long TotalUserTime;
            public long TotalKernelTime;
            public long ThisPeriodTotalUserTime;
            public long ThisPeriodTotalKernelTime;
            public uint TotalPageFaultCount;
            public uint TotalProcesses;
            public uint ActiveProcesses;
            public uint TotalTerminatedProcesses;
        }

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern IntPtr CreateJobObject(IntPtr securityAttributes, string name);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool SetInformationJobObject(
            IntPtr job, uint informationClass, IntPtr information, uint length);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool QueryInformationJobObject(
            IntPtr job, uint informationClass, IntPtr information, uint length,
            out uint returnedLength);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool TerminateJobObject(IntPtr job, uint exitCode);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool CloseHandle(IntPtr value);

        public BoundedJob()
        {
            handle = CreateJobObject(IntPtr.Zero, null);
            if (handle == IntPtr.Zero)
            {
                throw new Win32Exception(Marshal.GetLastWin32Error());
            }
            var limits = new ExtendedLimitInformation();
            limits.BasicLimitInformation.LimitFlags = JobObjectLimitKillOnJobClose;
            int size = Marshal.SizeOf<ExtendedLimitInformation>();
            IntPtr buffer = Marshal.AllocHGlobal(size);
            try
            {
                Marshal.StructureToPtr(limits, buffer, false);
                if (!SetInformationJobObject(
                    handle, JobObjectExtendedLimitInformation, buffer, (uint)size))
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error());
                }
            }
            catch
            {
                CloseHandle(handle);
                handle = IntPtr.Zero;
                throw;
            }
            finally
            {
                Marshal.FreeHGlobal(buffer);
            }
        }

        public void AssignProcess(Process process)
        {
            EnsureOpen();
            if (process == null)
            {
                throw new ArgumentNullException(nameof(process));
            }
            if (!AssignProcessToJobObject(handle, process.Handle))
            {
                throw new Win32Exception(Marshal.GetLastWin32Error());
            }
        }

        public void TerminateAndConfirm(int timeoutMilliseconds)
        {
            EnsureOpen();
            if (timeoutMilliseconds <= 0)
            {
                throw new ArgumentOutOfRangeException(nameof(timeoutMilliseconds));
            }
            if (!TerminateJobObject(handle, 70))
            {
                throw new Win32Exception(Marshal.GetLastWin32Error());
            }
            var watch = Stopwatch.StartNew();
            while (ActiveProcessCount() != 0 && watch.ElapsedMilliseconds < timeoutMilliseconds)
            {
                Thread.Sleep(10);
            }
            if (ActiveProcessCount() != 0)
            {
                throw new TimeoutException("bounded job did not become empty");
            }
        }

        private uint ActiveProcessCount()
        {
            int size = Marshal.SizeOf<BasicAccountingInformation>();
            IntPtr buffer = Marshal.AllocHGlobal(size);
            try
            {
                uint returned;
                if (!QueryInformationJobObject(
                    handle, JobObjectBasicAccountingInformation, buffer, (uint)size, out returned))
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error());
                }
                return Marshal.PtrToStructure<BasicAccountingInformation>(buffer).ActiveProcesses;
            }
            finally
            {
                Marshal.FreeHGlobal(buffer);
            }
        }

        private void EnsureOpen()
        {
            if (handle == IntPtr.Zero)
            {
                throw new ObjectDisposedException(nameof(BoundedJob));
            }
        }

        public void Dispose()
        {
            if (handle == IntPtr.Zero)
            {
                return;
            }
            IntPtr current = handle;
            handle = IntPtr.Zero;
            if (!CloseHandle(current))
            {
                throw new Win32Exception(Marshal.GetLastWin32Error());
            }
        }
    }
}
'@
}

function Complete-P0([int]$Code, [string]$Reason) {
    [Console]::Out.WriteLine(([ordered]@{
        schema_version = 1
        event = 'P0_PREFLIGHT'
        exit_code = $Code
        safe_error_code = $Reason
    } | ConvertTo-Json -Compress))
    exit $Code
}

function Test-ManagedPath([string]$Value, [bool]$RequireFile = $false) {
    if (-not $Value -or $Value -notmatch '^[A-Za-z]:\\[^\\]' -or
        $Value -match '(^|\\)(Users|\.smartbiaic|\.idea|\.env|\.\.?)(\\|$)') { return $false }
    try {
        if ([IO.Path]::GetFullPath($Value) -cne $Value) { return $false }
        $current = [IO.Path]::GetPathRoot($Value)
        foreach ($part in $Value.Substring($current.Length).Split('\')) {
            if (-not $part) { continue }
            $current = [IO.Path]::Combine($current, $part)
            if (Test-Path -LiteralPath $current) {
                if (((Get-Item -LiteralPath $current -Force).Attributes -band
                    [IO.FileAttributes]::ReparsePoint) -ne 0) { return $false }
            }
        }
        if ($RequireFile) { return [IO.File]::Exists($Value) }
        return [IO.Directory]::Exists($Value)
    } catch { return $false }
}

function Resolve-ManagedArgument([string]$Value) {
    try { [IO.Path]::GetFullPath($Value) }
    catch { Complete-P0 10 'INVALID_ARGUMENT' }
}

function Assert-ManagedFile([string]$Root, [string]$Value) {
    if (-not (Test-ManagedPath $Value $true) -or
        -not $Value.StartsWith($Root.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase) -or
        (Get-Item -LiteralPath $Value).Length -gt 262144) {
        Complete-P0 10 'INVALID_CONFIGURATION'
    }
}

function Assert-OutputPath([string]$Root, [string]$Value) {
    $parent = [IO.Path]::GetDirectoryName($Value)
    if (-not (Test-ManagedPath $Root) -or -not (Test-ManagedPath $parent) -or
        -not $Value.StartsWith($Root.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase) -or
        [IO.Path]::GetExtension($Value) -cne '.json' -or (Test-Path -LiteralPath $Value)) {
        Complete-P0 10 'INVALID_OUTPUT_PATH'
    }
}

function Write-ExclusiveJson([string]$Path, [object]$Value) {
    $bytes = [Text.Encoding]::UTF8.GetBytes(($Value | ConvertTo-Json -Depth 12 -Compress))
    $stream = [IO.FileStream]::new(
        $Path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None
    )
    try { $stream.Write($bytes, 0, $bytes.Length); $stream.Flush($true) }
    finally { $stream.Dispose() }
}

function Stop-BoundedProcess(
    [Diagnostics.Process]$Process, [CardBi.P0.BoundedJob]$Job
) {
    try {
        $Job.TerminateAndConfirm(5000)
        if (-not $Process.WaitForExit(5000)) {
            throw 'bounded process did not exit after job termination'
        }
    } catch {
        throw 'PROCESS_TREE_CLEANUP_UNCONFIRMED'
    }
}

function Stop-UnassignedBootstrap([Diagnostics.Process]$Process) {
    try {
        if (-not $Process.HasExited) { $Process.Kill($true) }
        if (-not $Process.WaitForExit(5000)) {
            throw 'unassigned bootstrap did not exit'
        }
    } catch {
        throw 'PROCESS_TREE_CLEANUP_UNCONFIRMED'
    }
}

function Invoke-BoundedProcess(
    [string]$Executable, [string[]]$Arguments, [hashtable]$Environment,
    [int]$TimeoutSeconds = 60, [int]$StdoutLimit = 262144, [int]$StderrLimit = 65536
) {
    $bootstrap = @'
$signal = [Console]::In.ReadLine()
if ($signal -cne 'GO') { exit 69 }
$target = $env:CARDBI_BOUND_EXECUTABLE
$encodedArguments = $env:CARDBI_BOUND_ARGUMENTS_B64
Remove-Item Env:CARDBI_BOUND_EXECUTABLE
Remove-Item Env:CARDBI_BOUND_ARGUMENTS_B64
$argumentJson = [Text.Encoding]::UTF8.GetString(
    [Convert]::FromBase64String($encodedArguments)
)
$targetArguments = @($argumentJson | ConvertFrom-Json)
& $target @targetArguments
if ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }
if ($?) { exit 0 }
exit 1
'@
    $encodedArguments = [Convert]::ToBase64String(
        [Text.Encoding]::UTF8.GetBytes(($Arguments | ConvertTo-Json -Compress -AsArray))
    )
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = [IO.Path]::Combine($PSHOME, 'pwsh.exe')
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    foreach ($argument in @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', $bootstrap)) {
        $start.ArgumentList.Add($argument)
    }
    $start.Environment.Clear()
    foreach ($name in @(
        'SYSTEMROOT', 'WINDIR', 'PATH', 'PATHEXT', 'TEMP', 'TMP', 'PSModulePath',
        'ProgramFiles', 'ProgramW6432'
    )) {
        $value = [Environment]::GetEnvironmentVariable($name, 'Process')
        if ($value) { $start.Environment[$name] = $value }
    }
    foreach ($entry in $Environment.GetEnumerator()) {
        $start.Environment[[string]$entry.Key] = [string]$entry.Value
    }
    $start.Environment['CARDBI_BOUND_EXECUTABLE'] = $Executable
    $start.Environment['CARDBI_BOUND_ARGUMENTS_B64'] = $encodedArguments
    $process = [Diagnostics.Process]::new()
    $process.StartInfo = $start
    $job = $null
    $stdout = [IO.MemoryStream]::new()
    $stderrLength = 0L
    $started = $false
    $assigned = $false
    try {
        $job = [CardBi.P0.BoundedJob]::new()
        if (-not $process.Start()) { throw 'PROCESS_START_REJECTED' }
        $started = $true
        $job.AssignProcess($process)
        $assigned = $true
        $process.StandardInput.WriteLine('GO')
        $process.StandardInput.Close()
        $outBuffer = [byte[]]::new(4096)
        $errBuffer = [byte[]]::new(4096)
        $outTask = $process.StandardOutput.BaseStream.ReadAsync($outBuffer, 0, $outBuffer.Length)
        $errTask = $process.StandardError.BaseStream.ReadAsync($errBuffer, 0, $errBuffer.Length)
        $outDone = $false
        $errDone = $false
        $clock = [Diagnostics.Stopwatch]::StartNew()
        while (-not ($outDone -and $errDone -and $process.HasExited)) {
            if ($clock.Elapsed.TotalSeconds -gt $TimeoutSeconds) {
                throw 'PROCESS_TIMEOUT'
            }
            if (-not $outDone -and $outTask.IsCompleted) {
                $count = $outTask.GetAwaiter().GetResult()
                if ($count -eq 0) { $outDone = $true }
                else {
                    if ($stdout.Length + $count -gt $StdoutLimit) {
                        throw 'OUTPUT_LIMIT'
                    }
                    $stdout.Write($outBuffer, 0, $count)
                    $outTask = $process.StandardOutput.BaseStream.ReadAsync(
                        $outBuffer, 0, $outBuffer.Length
                    )
                }
            }
            if (-not $errDone -and $errTask.IsCompleted) {
                $count = $errTask.GetAwaiter().GetResult()
                if ($count -eq 0) { $errDone = $true }
                else {
                    $stderrLength += $count
                    if ($stderrLength -gt $StderrLimit) {
                        throw 'OUTPUT_LIMIT'
                    }
                    $errTask = $process.StandardError.BaseStream.ReadAsync(
                        $errBuffer, 0, $errBuffer.Length
                    )
                }
            }
            if (-not ($outDone -and $errDone -and $process.HasExited)) {
                [Threading.Thread]::Sleep(5)
            }
        }
        $process.WaitForExit()
        $decoder = [Text.UTF8Encoding]::new($false, $true)
        [ordered]@{
            exit_code = $process.ExitCode
            stdout = $decoder.GetString($stdout.ToArray())
            stderr_length = $stderrLength
        }
    } finally {
        $cleanupFailed = $false
        if ($started) {
            try {
                if ($assigned) { Stop-BoundedProcess $process $job }
                else { Stop-UnassignedBootstrap $process }
            } catch {
                $cleanupFailed = $true
            }
        }
        if ($started) {
            try { $process.StandardInput.Dispose() }
            catch { $cleanupFailed = $true }
        }
        $stdout.Dispose()
        $process.Dispose()
        if ($null -ne $job) {
            try { $job.Dispose() }
            catch { $cleanupFailed = $true }
        }
        if ($cleanupFailed) { throw 'PROCESS_TREE_CLEANUP_UNCONFIRMED' }
    }
}

function Invoke-CurrentCapture([string]$Root) {
    $temporary = [IO.Path]::Combine(
        $Root, ('round3-current-' + [Guid]::NewGuid().ToString('N') + '.json')
    )
    $capture = [IO.Path]::Combine($PSScriptRoot, 'capture-round3-host-baseline.ps1')
    if (-not [IO.File]::Exists($capture)) { Complete-P0 20 'CAPTURE_REQUIRED' }
    try {
        $captureEnvironment = @{}
        foreach ($name in @(
            'CARDBI_P0_MANAGED_NODE', 'CARDBI_P0_EVIDENCE_ROOT',
            'CARDBI_SMARTBI_NODE_ID', 'CARDBI_P0_SERVICE_ACCOUNT',
            'CARDBI_P0_SCHEDULER_TASK_NAME', 'CARDBI_SMARTBI_RAW_ROOT',
            'CARDBI_SMARTBI_STAGING_ROOT', 'CARDBI_SMARTBI_TEMP_ROOT',
            'CARDBI_SMARTBI_EXECUTABLE', 'CARDBI_SMARTBI_EXECUTABLE_SHA256',
            'CARDBI_SMARTBI_TIMEOUT_SECONDS', 'CARDBI_SMARTBI_MAX_ATTEMPTS',
            'CARDBI_SMARTBI_LEASE_SECONDS',
            'CARDBI_SMARTBI_CAPABILITY_PROFILE', 'CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256',
            'CARDBI_SMARTBI_PROFILE_MODE', 'CARDBI_SMARTBI_PROFILE_ROOT',
            'CARDBI_SMARTBI_ACCOUNT_KEY',
            'CARDBI_SMARTBI_TOOL_EXPIRES_AT_UTC',
            'CARDBI_SMARTBI_CREDENTIAL_EXPIRES_AT_UTC',
            'CARDBI_P0_PYTHON_PATH', 'CARDBI_P0_PYTHON_SHA256',
            'CARDBI_P0_DOCKER_PATH', 'CARDBI_P0_DOCKER_SHA256',
            'CARDBI_P0_TIME_SYNC_EVIDENCE_PATH', 'CARDBI_P0_TIME_SYNC_EVIDENCE_SHA256',
            'CARDBI_P0_MYSQL_TEST_HOST', 'CARDBI_P0_MYSQL_TEST_PORT',
            'CARDBI_P0_MYSQL_TEST_DATABASE', 'CARDBI_P0_MYSQL_TEST_USERNAME',
            'CARDBI_P0_ATTESTATION_PATH', 'CARDBI_P0_ATTESTATION_SHA256',
            'CARDBI_P0_MAX_ATTESTATION_AGE_SECONDS'
        )) {
            $value = [Environment]::GetEnvironmentVariable($name, 'Process')
            if ($value) { $captureEnvironment[$name] = $value }
        }
        $result = Invoke-BoundedProcess ([IO.Path]::Combine($PSHOME, 'pwsh.exe')) @(
            '-NoProfile', '-NonInteractive', '-File', $capture, '-OutputPath', $temporary
        ) $captureEnvironment 60 32768 8192
        if ($result.exit_code -ne 0 -or $result.stderr_length -ne 0 -or
            -not (Test-ManagedPath $temporary $true)) {
            Complete-P0 20 'CURRENT_FACTS_UNAVAILABLE'
        }
        try { $event = $result.stdout | ConvertFrom-Json }
        catch { Complete-P0 20 'CURRENT_FACTS_UNAVAILABLE' }
        if ($event.event -cne 'P0_PREFLIGHT' -or $event.exit_code -ne 0 -or
            $event.safe_error_code -cne 'HOST_BASELINE_CAPTURED') {
            Complete-P0 20 'CURRENT_FACTS_UNAVAILABLE'
        }
        [IO.File]::ReadAllText($temporary) | ConvertFrom-Json
    } finally {
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Force }
    }
}

function Invoke-MySql([string]$Sql) {
    $client = $env:CARDBI_P0_MYSQL_CLIENT_PATH
    $ca = $env:CARDBI_P0_MYSQL_TLS_CA_PATH
    if (-not (Test-ManagedPath $client $true) -or
        (Get-FileHash -LiteralPath $client -Algorithm SHA256).Hash.ToLowerInvariant() -cne
            $env:CARDBI_P0_MYSQL_CLIENT_SHA256) {
        Complete-P0 20 'MYSQL_CLIENT_MISMATCH'
    }
    if (-not (Test-ManagedPath $ca $true) -or
        (Get-FileHash -LiteralPath $ca -Algorithm SHA256).Hash.ToLowerInvariant() -cne
            $env:CARDBI_P0_MYSQL_TLS_CA_SHA256) {
        Complete-P0 20 'MYSQL_TLS_NOT_READY'
    }
    if ($env:CARDBI_P0_MYSQL_TEST_HOST -cne '127.0.0.1' -or
        $env:CARDBI_P0_MYSQL_TEST_PORT -cne '3307' -or
        $env:CARDBI_P0_MYSQL_TEST_DATABASE -cne 'cardbi_test' -or
        $env:CARDBI_P0_MYSQL_TEST_USERNAME -cne 'cardbi_test' -or
        -not $env:CARDBI_P0_MYSQL_TEST_PASSWORD) {
        Complete-P0 20 'MYSQL_TARGET_MISMATCH'
    }
    $tlsSql = "SHOW STATUS LIKE 'Ssl_cipher';`n" + $Sql
    $result = Invoke-BoundedProcess $client @(
        '--protocol=tcp', '--host=127.0.0.1', '--port=3307', '--user=cardbi_test',
        '--database=cardbi_test', '--ssl-mode=VERIFY_IDENTITY', "--ssl-ca=$ca",
        '--batch', '--raw', '--skip-column-names', '--execute', $tlsSql
    ) @{ MYSQL_PWD = $env:CARDBI_P0_MYSQL_TEST_PASSWORD } 60 262144 65536
    if ($result.exit_code -ne 0 -or $result.stderr_length -ne 0) {
        Complete-P0 20 'MYSQL_EVIDENCE_UNAVAILABLE'
    }
    $lines = @($result.stdout -split "`r?`n" | Where-Object { $_ })
    if ($lines.Count -lt 2) { Complete-P0 20 'MYSQL_TLS_NOT_READY' }
    $tls = $lines[0].Split("`t")
    if ($tls.Count -ne 2 -or $tls[0] -cne 'Ssl_cipher' -or
        $tls[1] -notmatch '^[A-Za-z0-9_-]{3,128}$') {
        Complete-P0 20 'MYSQL_TLS_NOT_READY'
    }
    ($lines[1..($lines.Count - 1)] -join "`n").Trim()
}

function Get-ExactCount([string]$Value) {
    if ($Value -notmatch '^\d+$') { Complete-P0 20 'INVALID_DATABASE_EVIDENCE' }
    [long]$Value
}

function Test-Digest([string]$Value) {
    $Value -match '^[0-9a-f]{64}$'
}

function Get-TestDatabaseSchemaEvidence {
    $sql = @"
SELECT DATABASE(),COUNT(*),COALESCE(MIN(version_num),''),COALESCE(MAX(version_num),'')
FROM alembic_version;
"@
    $fields = (Invoke-MySql $sql).Split("`t")
    if ($fields.Count -ne 4 -or $fields[0] -cne 'cardbi_test' -or
        (Get-ExactCount $fields[1]) -ne 1 -or $fields[2] -cne '20261013_10' -or
        $fields[3] -cne '20261013_10') {
        Complete-P0 20 'TEST_SCHEMA_MISMATCH'
    }
    [ordered]@{
        database_identity = 'cardbi_test'
        target = '127.0.0.1:3307/cardbi_test'
        schema_head = '20261013_10'
        schema_head_exact = $true
        schema_evidence_source = 'test_alembic_version'
    }
}

function Get-FrozenScopeCensus {
    $sql = @"
WITH frozen_scope AS (
  SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0' source_resource_id,
         '101590000109' institution_id,DATE('2026-08-01') business_date
  UNION ALL SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0','100570000001',DATE('2026-08-01')
  UNION ALL SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0','101590000109',DATE('2026-08-02')
  UNION ALL SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0','100570000001',DATE('2026-08-02')
  UNION ALL SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0','101590000109',DATE('2026-08-03')
  UNION ALL SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0','100570000001',DATE('2026-08-03')
  UNION ALL SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0','101590000109',DATE('2026-08-04')
  UNION ALL SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0','100570000001',DATE('2026-08-04')
  UNION ALL SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0','101590000109',DATE('2026-08-05')
  UNION ALL SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0','100570000001',DATE('2026-08-05')
  UNION ALL SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0','101590000109',DATE('2026-08-06')
  UNION ALL SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0','100570000001',DATE('2026-08-06')
  UNION ALL SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0','101590000109',DATE('2026-08-07')
  UNION ALL SELECT 'Iff80808101836a1f6a1fe2e5018383a6702c4dc0','100570000001',DATE('2026-08-07')
), source_units AS (
  SELECT u.unit_id FROM frozen_scope f JOIN smartbi_extraction_unit u
    ON BINARY u.source_resource_id=BINARY f.source_resource_id
   AND BINARY u.institution_id=BINARY f.institution_id AND u.business_date=f.business_date
), source_attempts AS (
  SELECT a.attempt_id,a.unit_id,a.source_launch_id FROM source_units u
  JOIN smartbi_extraction_attempt a ON a.unit_id=u.unit_id
), packages AS (
  SELECT p.package_id,p.attempt_id FROM source_units u JOIN smartbi_package p ON p.unit_id=u.unit_id
), batches AS (
  SELECT b.batch_id FROM frozen_scope f JOIN ingestion_batch b
    ON BINARY b.source_resource_id=BINARY f.source_resource_id
   AND BINARY b.institution_id=BINARY f.institution_id AND b.business_date=f.business_date
), input_attempts AS (
  SELECT a.attempt_id,a.run_id FROM batches b JOIN ingestion_attempt a ON a.batch_id=b.batch_id
), committed_inputs AS (
  SELECT v.input_version_id FROM batches b JOIN input_version v ON v.batch_id=b.batch_id
), intents AS (
  SELECT i.intent_token FROM frozen_scope f JOIN p0_execution_intent i
    ON BINARY i.source_resource_id=BINARY f.source_resource_id
   AND BINARY i.institution_id=BINARY f.institution_id AND i.business_date=f.business_date
)
SELECT (SELECT COUNT(*) FROM frozen_scope),
       (SELECT COUNT(*) FROM source_units),
       (SELECT COUNT(*) FROM source_attempts),
       (SELECT COUNT(*) FROM source_attempts WHERE source_launch_id IS NOT NULL),
       (SELECT COUNT(*) FROM packages),
       (SELECT COUNT(*) FROM input_attempts),
       (SELECT COUNT(*) FROM committed_inputs),
       (SELECT COUNT(*) FROM intents),
       (SELECT COUNT(*) FROM source_attempts a WHERE NOT EXISTS
          (SELECT 1 FROM p0_campaign_unit u WHERE u.smartbi_attempt_id=a.attempt_id))
       +(SELECT COUNT(*) FROM packages p WHERE NOT EXISTS
          (SELECT 1 FROM p0_campaign_unit u WHERE u.smartbi_package_id=p.package_id))
       +(SELECT COUNT(*) FROM input_attempts a WHERE NOT EXISTS
          (SELECT 1 FROM p0_campaign_unit u WHERE BINARY LOWER(HEX(u.intent_token))=BINARY a.run_id))
       +(SELECT COUNT(*) FROM committed_inputs v WHERE NOT EXISTS
          (SELECT 1 FROM p0_campaign_unit u WHERE u.input_version_id=v.input_version_id))
       +(SELECT COUNT(*) FROM intents i WHERE NOT EXISTS
          (SELECT 1 FROM p0_campaign_unit u WHERE u.intent_token=i.intent_token));
"@
    $fields = (Invoke-MySql $sql).Split("`t")
    if ($fields.Count -ne 9) { Complete-P0 20 'INVALID_DATABASE_EVIDENCE' }
    $counts = @()
    foreach ($field in $fields) { $counts += Get-ExactCount $field }
    if ($counts[0] -ne 14 -or $counts[1] -gt 14) {
        Complete-P0 20 'CAMPAIGN_SCOPE_MISMATCH'
    }
    [ordered]@{
        frozen_unit_count = $counts[0]
        registered_source_unit_count = $counts[1]
        durable_attempt_count = $counts[2]
        contained_child_count = $counts[3]
        package_count = $counts[4]
        input_attempt_count = $counts[5]
        committed_input_count = $counts[6]
        execution_intent_count = $counts[7]
        unattached_evidence_count = $counts[8]
    }
}

function Invoke-Readiness {
    $campaign = 'round3-p0-capability-validation-v1'
    $manifest = $env:CARDBI_P0_MANIFEST_SHA256
    if (-not (Test-Digest $manifest)) { Complete-P0 10 'INVALID_CONFIGURATION' }
    $python = $env:CARDBI_P0_PYTHON_PATH
    if (-not (Test-ManagedPath $python $true) -or
        (Get-FileHash -LiteralPath $python -Algorithm SHA256).Hash.ToLowerInvariant() -cne
            $env:CARDBI_P0_PYTHON_SHA256) {
        Complete-P0 20 'PYTHON_ARTIFACT_MISMATCH'
    }
    $environment = @{ CARDBI_P0_ROLE = 'operator' }
    foreach ($name in @(
        'CARDBI_P0_MANAGED_NODE', 'CARDBI_P0_EVIDENCE_ROOT',
        'CARDBI_P0_ATTESTATION_PATH', 'CARDBI_P0_ATTESTATION_SHA256',
        'CARDBI_P0_OPERATOR_GRANTS_PATH', 'CARDBI_P0_MINIMUM_DISK_BYTES',
        'CARDBI_P0_MAX_ATTESTATION_AGE_SECONDS',
        'CARDBI_SMARTBI_EXECUTABLE', 'CARDBI_SMARTBI_EXECUTABLE_SHA256',
        'CARDBI_SMARTBI_RAW_ROOT', 'CARDBI_SMARTBI_STAGING_ROOT',
        'CARDBI_SMARTBI_TEMP_ROOT', 'CARDBI_SMARTBI_NODE_ID',
        'CARDBI_SMARTBI_TIMEOUT_SECONDS', 'CARDBI_SMARTBI_MAX_ATTEMPTS',
        'CARDBI_SMARTBI_LEASE_SECONDS',
        'CARDBI_SMARTBI_CAPABILITY_PROFILE', 'CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256',
        'CARDBI_SMARTBI_PROFILE_MODE', 'CARDBI_SMARTBI_PROFILE_ROOT',
        'CARDBI_SMARTBI_ACCOUNT_KEY',
        'CARDBI_SMARTBI_TOOL_EXPIRES_AT_UTC',
        'CARDBI_SMARTBI_CREDENTIAL_EXPIRES_AT_UTC',
        'CARDBI_MYSQL_PROFILE', 'CARDBI_MYSQL_HOST', 'CARDBI_MYSQL_PORT',
        'CARDBI_MYSQL_TLS', 'CARDBI_MYSQL_TLS_CA_PATH',
        'CARDBI_MYSQL_OPERATOR_DATABASE', 'CARDBI_MYSQL_OPERATOR_USERNAME',
        'CARDBI_MYSQL_OPERATOR_PASSWORD', 'CARDBI_MYSQL_POOL_SIZE',
        'CARDBI_MYSQL_POOL_MAX_OVERFLOW', 'CARDBI_MYSQL_POOL_WAIT_SECONDS',
        'CARDBI_MYSQL_POOL_RECYCLE_SECONDS', 'CARDBI_MYSQL_CONNECT_TIMEOUT_SECONDS',
        'CARDBI_MYSQL_READ_TIMEOUT_SECONDS', 'CARDBI_MYSQL_WRITE_TIMEOUT_SECONDS',
        'CARDBI_MYSQL_STATEMENT_TIMEOUT_MS', 'CARDBI_MYSQL_LOCK_WAIT_TIMEOUT_SECONDS',
        'CARDBI_MYSQL_RETRY_COUNT', 'CARDBI_MYSQL_RETRY_BACKOFF_MS'
    )) {
        $value = [Environment]::GetEnvironmentVariable($name, 'Process')
        if (-not $value) { Complete-P0 20 'NOT_READY' }
        $environment[$name] = $value
    }
    $result = Invoke-BoundedProcess $python @(
        '-I', '-m', 'cardbi.operations.p0_validate', 'readiness',
        '--campaign-id', $campaign, '--manifest-sha256', $manifest
    ) $environment 60 65536 16384
    if ($result.exit_code -ne 0 -or $result.stderr_length -ne 0) {
        Complete-P0 20 'NOT_READY'
    }
    try { $event = $result.stdout | ConvertFrom-Json }
    catch { Complete-P0 20 'NOT_READY' }
    $payload = $event.payload
    if ($event.schema_version -ne 1 -or $event.event -cne 'P0_RESULT' -or
        $event.command -cne 'readiness' -or $event.exit_code -ne 0 -or
        $payload.ready -ne $true -or $payload.capability_state -cne 'available' -or
        @($payload.finding_codes).Count -ne 0 -or $payload.unit_count -ne 14 -or
        -not (Test-Digest $payload.readiness_sha256) -or
        $payload.attestation_sha256 -cne $env:CARDBI_P0_ATTESTATION_SHA256 -or
        $payload.census.source_units -ne 14 -or $payload.census.source_attempts -ne 0 -or
        $payload.census.contained_child_launches -ne 0 -or
        $payload.census.packages -ne 0 -or $payload.census.input_versions -ne 0 -or
        $payload.census.execution_intents -ne 0) {
        Complete-P0 20 'NOT_READY'
    }
    [ordered]@{
        database_identity = 'cardbi_dev'
        readiness = 'READY'
        production_schema_exact = $true
        production_grants_exact = $true
        production_approval_exact = $true
        production_attestation_valid = $true
        production_tls_ready = $true
        readiness_sha256 = $payload.readiness_sha256
    }
}

function Verify-ZeroEffect {
    $testSchema = Get-TestDatabaseSchemaEvidence
    $census = Get-FrozenScopeCensus
    $effectTotal = $census.durable_attempt_count + $census.contained_child_count +
        $census.package_count + $census.input_attempt_count +
        $census.committed_input_count + $census.execution_intent_count +
        $census.unattached_evidence_count
    if ($effectTotal -ne 0) { Complete-P0 20 'EXISTING_EFFECT' }
    # This authoritative command independently proves exact schema/grants/approval,
    # canonical attestation, effective production TLS, and READY state.
    $readiness = Invoke-Readiness
    if ($readiness.database_identity -cne 'cardbi_dev' -or
        $readiness.readiness -cne 'READY' -or -not $readiness.production_schema_exact -or
        -not $readiness.production_grants_exact -or
        -not $readiness.production_approval_exact -or
        -not $readiness.production_attestation_valid -or
        -not $readiness.production_tls_ready) {
        Complete-P0 20 'NOT_READY'
    }
    [ordered]@{
        test_database_evidence = [ordered]@{
            identity = $testSchema.database_identity
            target = $testSchema.target
            schema_head = $testSchema.schema_head
            schema_head_exact = $testSchema.schema_head_exact
            schema_evidence_source = $testSchema.schema_evidence_source
            frozen_scope = $census
        }
        production_readiness_evidence = $readiness
    }
}

function Get-ExactUnitExecutionEvidence([string]$Campaign) {
    $manifest = $env:CARDBI_P0_MANIFEST_SHA256
    $sql = @"
SELECT u.ordinal,u.formal_launch_consumed,COUNT(a.attempt_id) durable_attempt_count,
       COALESCE(SUM(a.source_launch_id IS NOT NULL),0) contained_child_count,
       CASE
         WHEN u.formal_launch_consumed=0 AND COUNT(a.attempt_id)=0
           THEN 'not_attempted'
         WHEN u.formal_launch_consumed=1 AND COUNT(a.attempt_id)=1
          AND SUM(a.attempt_id=u.smartbi_attempt_id AND a.unit_id=u.smartbi_unit_id)=1
          AND SUM(a.source_launch_id IS NOT NULL)=0
          AND SUM(a.status='failed' AND a.source_effect_state IN ('none','stopped')
              AND a.source_effect_unknown_at_utc IS NULL
              AND a.source_effect_resolution IS NULL
              AND a.source_effect_resolved_at_utc IS NULL
              AND a.safe_error_code IN ('SMARTBI_TIMEOUT','SMARTBI_CONNECTION_RESET',
                  'SMARTBI_SOURCE_UNAVAILABLE','SMARTBI_ROW_COUNT_MISMATCH'))=1
           THEN 'failed_before_child'
         WHEN u.formal_launch_consumed=1 AND COUNT(a.attempt_id)=1
          AND SUM(a.attempt_id=u.smartbi_attempt_id AND a.unit_id=u.smartbi_unit_id)=1
          AND SUM(a.source_launch_id IS NOT NULL)=1 AND SUM(a.status='failed'
              AND a.safe_error_code IS NOT NULL
              AND a.source_effect_state IN ('none','stopped'))=1
           THEN 'known_failed_after_child'
         WHEN u.formal_launch_consumed=1 AND COUNT(a.attempt_id)=1
          AND SUM(a.attempt_id=u.smartbi_attempt_id AND a.unit_id=u.smartbi_unit_id)=1
          AND SUM(a.source_launch_id IS NOT NULL)=1 AND SUM(a.status='extracted'
              AND a.safe_error_code IS NULL
              AND a.source_effect_state IN ('none','stopped'))=1
           THEN 'not_failed'
         ELSE 'unknown'
       END safe_failure_class
FROM p0_campaign c JOIN p0_campaign_unit u ON u.campaign_id=c.campaign_id
LEFT JOIN smartbi_extraction_unit s
  ON BINARY s.source_resource_id=BINARY u.source_resource_id
 AND BINARY s.institution_id=BINARY u.institution_id AND s.business_date=u.business_date
LEFT JOIN smartbi_extraction_attempt a ON a.unit_id=s.unit_id
WHERE BINARY c.campaign_id=BINARY '$Campaign' AND c.manifest_sha256=UNHEX('$manifest')
GROUP BY u.ordinal,u.formal_launch_consumed ORDER BY u.ordinal;
"@
    $lines = @((Invoke-MySql $sql) -split "`r?`n" | Where-Object { $_ })
    if ($lines.Count -ne 14) { Complete-P0 20 'CAMPAIGN_SCOPE_MISMATCH' }
    $lines
}

function Assert-ApprovedUnitContinuation(
    [string]$Campaign,
    [int]$Affected,
    [int]$Target
) {
    $manifest = $env:CARDBI_P0_MANIFEST_SHA256
    if ($Affected -lt 1 -or $Target -le $Affected -or $Target -gt 14) {
        Complete-P0 20 'CONTINUATION_EVIDENCE_MISMATCH'
    }
    $sql = @"
START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY;
CALL validate_p0_affected_chains_read_view(
    '$Campaign','$manifest',$Target,@p0_prior_chains_safe);
SELECT COALESCE(@p0_prior_chains_safe,0),
       COUNT(DISTINCT k.continuation_token),COUNT(DISTINCT at.attempt_id)
FROM p0_continuation_audit k
JOIN p0_campaign_unit f
  ON BINARY f.campaign_id=BINARY k.campaign_id
 AND f.ordinal=k.affected_ordinal
JOIN p0_campaign_unit t
  ON BINARY t.campaign_id=BINARY k.campaign_id
 AND t.ordinal=k.target_ordinal
JOIN p0_managed_node_approval a
  ON a.approval_token=k.approval_token
 AND BINARY a.campaign_id=BINARY k.campaign_id
 AND a.manifest_sha256=k.manifest_sha256
 AND a.readiness_sha256=k.renewed_readiness_sha256
JOIN p0_execution_intent i
  ON i.intent_token=t.intent_token
 AND BINARY i.campaign_id=BINARY k.campaign_id
 AND i.ordinal=k.target_ordinal
 AND i.manifest_sha256=k.manifest_sha256
 AND i.approval_token=k.approval_token
 AND i.readiness_sha256=k.renewed_readiness_sha256
JOIN smartbi_extraction_unit s
  ON s.unit_id=t.smartbi_unit_id
 AND BINARY s.source_resource_id=BINARY t.source_resource_id
 AND BINARY s.institution_id=BINARY t.institution_id
 AND s.business_date=t.business_date
JOIN smartbi_extraction_attempt at
  ON at.attempt_id=t.smartbi_attempt_id AND at.unit_id=t.smartbi_unit_id
WHERE BINARY k.campaign_id=BINARY '$Campaign'
  AND k.manifest_sha256=UNHEX('$manifest')
  AND k.affected_ordinal=$Affected AND k.target_ordinal=$Target
  AND k.scope_assessment='unit_local'
  AND k.classified_cause IN ('source_change','candidate_key_failure',
      'same_key_content_change','incomplete_extraction')
  AND k.target_ordinal>k.affected_ordinal
  AND f.control_state='halted' AND f.formal_launch_consumed=1
  AND t.formal_launch_consumed=1
  AND a.created_at_utc>f.updated_at_utc
  AND a.created_at_utc<=k.created_at_utc
  AND k.created_at_utc<=i.created_at_utc
  AND i.created_at_utc<=at.started_at_utc
  AND at.started_at_utc<=UTC_TIMESTAMP(6)
  AND at.attempt_kind='source' AND at.source_attempt=1 AND at.retry_ordinal=1
  AND BINARY at.source_run_id=BINARY LOWER(HEX(i.intent_token))
  AND ((at.source_launch_id IS NULL AND at.source_launched_at_utc IS NULL)
    OR (at.source_launch_id IS NOT NULL
      AND at.source_launched_at_utc>=at.source_effect_started_at_utc))
  AND NOT EXISTS (
      SELECT 1 FROM p0_managed_node_approval newer
      WHERE BINARY newer.campaign_id=BINARY k.campaign_id
        AND newer.manifest_sha256=k.manifest_sha256
        AND newer.created_at_utc<=COALESCE(at.source_effect_started_at_utc,at.started_at_utc)
        AND (newer.created_at_utc>a.created_at_utc
          OR (newer.created_at_utc=a.created_at_utc
            AND newer.approval_token>a.approval_token)))
  AND NOT EXISTS (
      SELECT 1 FROM p0_campaign_unit prior
      WHERE BINARY prior.campaign_id=BINARY k.campaign_id
        AND prior.ordinal<k.target_ordinal
        AND (prior.control_state NOT IN ('complete','halted')
          OR prior.formal_launch_consumed<>1
          OR prior.updated_at_utc>k.created_at_utc))
  AND NOT EXISTS (
      SELECT 1 FROM p0_campaign_unit prior
      WHERE BINARY prior.campaign_id=BINARY k.campaign_id
        AND prior.control_state='halted' AND prior.formal_launch_consumed=1
        AND prior.ordinal<k.target_ordinal AND prior.ordinal>k.affected_ordinal);
COMMIT;
"@
    $fields = (Invoke-MySql $sql).Split("`t")
    if ($fields.Count -ne 3 -or
        (Get-ExactCount $fields[0]) -ne 1 -or
        (Get-ExactCount $fields[1]) -ne 1 -or
        (Get-ExactCount $fields[2]) -ne 1) {
        Complete-P0 20 'CONTINUATION_EVIDENCE_MISMATCH'
    }
}

function Verify-ExactUnits([string]$Campaign) {
    if ($Campaign -cne 'round3-p0-capability-validation-v1' -or
        -not (Test-Digest $env:CARDBI_P0_MANIFEST_SHA256)) {
        Complete-P0 10 'INVALID_CONFIGURATION'
    }
    $testSchema = Get-TestDatabaseSchemaEvidence
    $execution = @(Get-ExactUnitExecutionEvidence $Campaign)
    $sql = "CALL inspect_p0_campaign_status('$Campaign','$($env:CARDBI_P0_MANIFEST_SHA256)');"
    $lines = @((Invoke-MySql $sql) -split "`r?`n" | Where-Object { $_ })
    if ($lines.Count -ne 14) { Complete-P0 20 'CAMPAIGN_SCOPE_MISMATCH' }
    $formal = 0; $attempts = 0; $children = 0; $raw = 0; $inputs = 0; $failed = 0
    $attempted = 0; $unattempted = 0; $safeStopSeen = $false
    $unattemptedSuffix = $false; $stoppingOrdinal = $null
    for ($index = 0; $index -lt 14; $index++) {
        $field = $lines[$index].Split("`t")
        $bound = $execution[$index].Split("`t")
        if ($field.Count -ne 27 -or $bound.Count -ne 5 -or
            (Get-ExactCount $field[0]) -ne ($index + 1) -or
            (Get-ExactCount $bound[0]) -ne ($index + 1)) {
            Complete-P0 20 'INVALID_DATABASE_EVIDENCE'
        }
        $formal_launch_consumed = Get-ExactCount $field[5]
        $durable_attempt_count = Get-ExactCount $field[10]
        $contained_child_count = Get-ExactCount $field[11]
        $derived_state = $field[9]
        $safe_failure_class = $bound[4]
        if ($formal_launch_consumed -ne (Get-ExactCount $bound[1]) -or
            $durable_attempt_count -ne (Get-ExactCount $bound[2]) -or
            $contained_child_count -ne (Get-ExactCount $bound[3]) -or
            $formal_launch_consumed -notin @(0, 1) -or
            $durable_attempt_count -notin @(0, 1) -or
            $contained_child_count -notin @(0, 1)) {
            Complete-P0 20 'SOURCE_COUNT_MISMATCH'
        }
        if ($formal_launch_consumed -eq 0 -and $durable_attempt_count -eq 0 -and
            $contained_child_count -eq 0) {
            if (-not $safeStopSeen) { Complete-P0 20 'SAFE_STOP_EVIDENCE_MISSING' }
            if ($field[4] -cne 'registered' -or $field[6] -cne 'not_attempted' -or
                $field[7] -cne 'absent' -or $field[8] -cne 'absent' -or
                $derived_state -cne 'not_attempted' -or
                $safe_failure_class -cne 'not_attempted') {
                Complete-P0 20 'UNKNOWN_OR_CONTRADICTORY_UNIT'
            }
            foreach ($position in 12..26) {
                if ($field[$position] -cne 'NULL') {
                    Complete-P0 20 'UNKNOWN_OR_CONTRADICTORY_UNIT'
                }
            }
            $unattempted++
            $unattemptedSuffix = $true
            continue
        }
        if ($unattemptedSuffix) { Complete-P0 20 'ATTEMPT_AFTER_SAFE_STOP' }
        if ($safeStopSeen) {
            Assert-ApprovedUnitContinuation $Campaign $stoppingOrdinal ($index + 1)
        }
        if ($formal_launch_consumed -ne 1 -or $durable_attempt_count -ne 1) {
            Complete-P0 20 'SOURCE_COUNT_MISMATCH'
        }
        if ($field[6] -eq 'unknown' -or $field[7] -eq 'unknown' -or
            $field[8] -eq 'unknown' -or $derived_state -eq 'unresolved' -or
            $derived_state -notin @('failed', 'raw_complete', 'input_committed') -or
            $safe_failure_class -eq 'unknown') {
            Complete-P0 20 'UNKNOWN_OR_CONTRADICTORY_UNIT'
        }
        if ($contained_child_count -eq 0) {
            if ($safe_failure_class -cne 'failed_before_child' -or
                $derived_state -cne 'failed') {
                Complete-P0 20 'UNKNOWN_OR_CONTRADICTORY_UNIT'
            }
        } elseif ($derived_state -eq 'failed') {
            if ($safe_failure_class -cne 'known_failed_after_child') {
                Complete-P0 20 'UNKNOWN_OR_CONTRADICTORY_UNIT'
            }
        } elseif ($safe_failure_class -cne 'not_failed') {
            Complete-P0 20 'UNKNOWN_OR_CONTRADICTORY_UNIT'
        }
        if (-not (Test-Digest $field[24]) -or -not (Test-Digest $field[25]) -or
            $field[26] -notmatch '^\d+\.\d+\.\d+$') {
            Complete-P0 20 'TOOL_EVIDENCE_MISMATCH'
        }
        if ($field[7] -eq 'complete') {
            if ($contained_child_count -ne 1) {
                Complete-P0 20 'UNKNOWN_OR_CONTRADICTORY_UNIT'
            }
            foreach ($position in 12..15) { [void](Get-ExactCount $field[$position]) }
            if ($field[12] -cne $field[13] -or $field[12] -cne $field[14] -or
                $field[12] -cne $field[15] -or -not (Test-Digest $field[22])) {
                Complete-P0 20 'RAW_LINEAGE_MISMATCH'
            }
            $raw++
        } elseif ($field[22] -cne 'NULL') { Complete-P0 20 'RAW_LINEAGE_MISMATCH' }
        if ($field[8] -eq 'committed') {
            if ($field[4] -cne 'complete' -or $contained_child_count -ne 1 -or
                $field[7] -cne 'complete' -or
                -not (Test-Digest $field[23])) {
                Complete-P0 20 'INPUT_LINEAGE_MISMATCH'
            }
            $quality = @()
            foreach ($position in 16..21) { $quality += Get-ExactCount $field[$position] }
            if ($quality[0] -ne (Get-ExactCount $field[15]) -or
                $quality[1] -ne (Get-ExactCount $field[14]) -or
                ($quality[2] + $quality[3] + $quality[4] + $quality[5]) -ne $quality[1]) {
                Complete-P0 20 'INPUT_QUALITY_MISMATCH'
            }
            $inputs++
        } elseif ($field[23] -cne 'NULL') { Complete-P0 20 'INPUT_LINEAGE_MISMATCH' }
        if ($derived_state -eq 'failed') {
            if ($field[4] -cne 'halted') {
                Complete-P0 20 'UNKNOWN_OR_CONTRADICTORY_UNIT'
            }
            $failed++
        } elseif ($field[8] -ne 'committed' -and $field[4] -cne 'halted') {
            Complete-P0 20 'UNKNOWN_OR_CONTRADICTORY_UNIT'
        }
        if ($field[4] -ceq 'halted') {
            $safeStopSeen = $true
            $stoppingOrdinal = $index + 1
        }
        $attempted++
        $formal += $formal_launch_consumed
        $attempts += $durable_attempt_count
        $children += $contained_child_count
    }
    if ($formal -ne $attempted -or $attempts -ne $attempted -or
        $attempted + $unattempted -ne 14) {
        Complete-P0 20 'UNKNOWN_OR_CONTRADICTORY_UNIT'
    }
    $coverageState = if ($unattempted -eq 0) { 'complete' } else { 'incomplete_safe_stop' }
    $outcomeState = if ($unattempted -gt 0) {
        'stopped_incomplete'
    } elseif ($failed -gt 0) {
        'complete_with_known_failures'
    } elseif ($inputs -eq 14) {
        'all_input_committed'
    } else {
        'complete_with_raw_pending_input'
    }
    [ordered]@{
        test_database_evidence = $testSchema
        unit_count = 14
        verified_unit_count = 14
        evidence_integrity = 'verified'
        coverage_state = $coverageState
        outcome_state = $outcomeState
        complete_coverage = ($unattempted -eq 0)
        attempted_units = $attempted
        unattempted_units = $unattempted
        stopping_ordinal = $stoppingOrdinal
        formal_launch_consumed = $formal
        durable_attempt_count = $attempts
        contained_child_count = $children
        raw_complete_units = $raw
        input_committed_units = $inputs
        failed_units = $failed
        safe_failure_class = 'verified_per_attempted_unit'
        derived_state = 'verified_per_unit'
    }
}

try {
    if ($env:CARDBI_P0_MANAGED_NODE -cne 'approved') { Complete-P0 20 'MANAGED_NODE_REQUIRED' }
    if ($PSVersionTable.PSVersion.Major -lt 7) { Complete-P0 10 'INVALID_ARGUMENT' }
    $root = $env:CARDBI_P0_EVIDENCE_ROOT
    $BaselinePath = Resolve-ManagedArgument $BaselinePath
    $OutputPath = Resolve-ManagedArgument $OutputPath
    Assert-ManagedFile $root $BaselinePath
    Assert-OutputPath $root $OutputPath
    $approvedHash = $env:CARDBI_P0_HOST_BASELINE_SHA256
    if ($approvedHash -notmatch '^[0-9a-f]{64}$' -or
        (Get-FileHash -LiteralPath $BaselinePath -Algorithm SHA256).Hash.ToLowerInvariant() -cne
            $approvedHash) {
        Complete-P0 20 'BASELINE_MISMATCH'
    }
    $baseline = [IO.File]::ReadAllText($BaselinePath) | ConvertFrom-Json
    if ($baseline.schema_version -ne 3 -or $baseline.event -cne 'P0_HOST_BASELINE' -or
        $baseline.source_requests_this_capture -ne 0 -or
        $baseline.attestation_sha256 -cne $env:CARDBI_P0_ATTESTATION_SHA256 -or
        $baseline.attestation.canonical_body_sha256 -cne $baseline.attestation_sha256) {
        Complete-P0 20 'BASELINE_MISMATCH'
    }
    try {
        $observed = [DateTimeOffset]::ParseExact(
            $baseline.observed_at_utc, 'yyyy-MM-ddTHH:mm:ssZ',
            [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::AssumeUniversal
        )
    } catch { Complete-P0 20 'BASELINE_MISMATCH' }
    $age = ([DateTimeOffset]::UtcNow - $observed).TotalSeconds
    if ($age -lt 0 -or $age -gt 86400) { Complete-P0 20 'BASELINE_STALE' }
    $current = Invoke-CurrentCapture $root
    if ($current.attestation_sha256 -cne $baseline.attestation_sha256 -or
        ($current.attestation | ConvertTo-Json -Depth 12 -Compress) -cne
            ($baseline.attestation | ConvertTo-Json -Depth 12 -Compress) -or
        ($current.facts | ConvertTo-Json -Depth 12 -Compress) -cne
            ($baseline.facts | ConvertTo-Json -Depth 12 -Compress)) {
        Complete-P0 20 'HOST_FACT_DRIFT'
    }
    if ($baseline.facts.mysql_test.target -cne '127.0.0.1:3307/cardbi_test' -or
        -not $baseline.facts.scheduler_enabled) {
        Complete-P0 20 'MYSQL_TARGET_MISMATCH'
    }
    $mode = if ($RequireZeroFormalSource) { 'task7_zero_effect' } else { 'task9_exact_units' }
    $database = if ($RequireZeroFormalSource) {
        Verify-ZeroEffect
    } else {
        Verify-ExactUnits $ExpectedCampaignId
    }
    $verificationStatus = if ($RequireZeroFormalSource) {
        'ready'
    } else {
        'evidence_verified'
    }
    $result = [ordered]@{
        schema_version = 3
        event = 'P0_PREFLIGHT_VERIFICATION'
        status = $verificationStatus
        mode = $mode
        source_requests_this_verification = 0
        baseline_sha256 = $approvedHash
        attestation_sha256 = $baseline.attestation_sha256
        host_facts_unchanged = $true
        host_3306_identity_start_restart_unchanged = $true
        mysql_target = '127.0.0.1:3307/cardbi_test'
        mysql_effective_tls = 'verify_identity'
        database_evidence = $database
        observed_at_utc = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
    }
    Write-ExclusiveJson $OutputPath $result
    if ($RequireZeroFormalSource) { Complete-P0 0 'PREFLIGHT_READY' }
    Complete-P0 0 'EVIDENCE_VERIFIED'
} catch {
    if ($_.Exception.Message -eq 'OUTPUT_LIMIT') { Complete-P0 20 'OUTPUT_LIMIT' }
    if ($_.Exception.Message -eq 'PROCESS_TIMEOUT') { Complete-P0 20 'PROCESS_TIMEOUT' }
    if ($_.Exception.Message -eq 'PROCESS_TREE_CLEANUP_UNCONFIRMED') {
        Complete-P0 20 'PROCESS_TREE_CLEANUP_UNCONFIRMED'
    }
    Complete-P0 60 'PREFLIGHT_INTERNAL'
}
