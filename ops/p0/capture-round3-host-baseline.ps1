[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$OutputPath
)

# PowerShell 7; read-only host capture. Never invokes SmartBI or changes services.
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

function Get-BytesDigest([byte[]]$Bytes) {
    [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($Bytes)).ToLowerInvariant()
}

function Get-TextDigest([string]$Value) {
    Get-BytesDigest ([Text.Encoding]::UTF8.GetBytes($Value))
}

function Test-Digest([string]$Value) {
    $Value -match '^[0-9a-f]{64}$'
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

function Get-FileDigest([string]$Value) {
    if (-not (Test-ManagedPath $Value $true)) { throw 'INVALID_MANAGED_ARTIFACT' }
    (Get-FileHash -LiteralPath $Value -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Resolve-ManagedArgument([string]$Value) {
    try { [IO.Path]::GetFullPath($Value) }
    catch { Complete-P0 10 'INVALID_ARGUMENT' }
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

function Invoke-Docker([string]$Docker, [string[]]$Arguments) {
    $result = Invoke-BoundedProcess $Docker $Arguments @{} 30 32768 8192
    if ($result.exit_code -ne 0 -or $result.stderr_length -ne 0) {
        throw 'DOCKER_FACT_UNAVAILABLE'
    }
    $result.stdout.Trim()
}

function Get-DockerInstanceFact([string]$Docker, [int]$Port, [bool]$RequireLoopback = $false) {
    $ids = @((Invoke-Docker $Docker @(
        'ps', '--no-trunc', '--filter', "publish=$Port", '--format', '{{.ID}}'
    )) -split "`r?`n" | Where-Object { $_ })
    if ($ids.Count -ne 1 -or $ids[0] -notmatch '^[0-9a-f]{64}$') {
        throw 'DOCKER_FACT_UNAVAILABLE'
    }
    $id = $ids[0]
    $started = Invoke-Docker $Docker @('inspect', '--format', '{{.State.StartedAt}}', $id)
    $restarts = Invoke-Docker $Docker @('inspect', '--format', '{{.RestartCount}}', $id)
    $state = Invoke-Docker $Docker @('inspect', '--format', '{{.State.Status}}', $id)
    $ports = Invoke-Docker $Docker @(
        'inspect', '--format', '{{json .NetworkSettings.Ports}}', $id
    )
    if ($started -notmatch '^\d{4}-\d{2}-\d{2}T' -or $restarts -notmatch '^\d+$' -or
        $state -cne 'running' -or -not $ports) {
        throw 'DOCKER_FACT_UNAVAILABLE'
    }
    if ($RequireLoopback -and
        $ports -notmatch '"HostIp":"127\.0\.0\.1","HostPort":"3307"') {
        Complete-P0 20 'MYSQL_TARGET_MISMATCH'
    }
    [ordered]@{
        identity_sha256 = Get-TextDigest $id
        started_at_utc = $started
        restart_count = [long]$restarts
        port_binding_sha256 = Get-TextDigest $ports
    }
}

function ConvertTo-CanonicalXml([Xml.XmlNode]$Node) {
    if ($Node.NodeType -in @([Xml.XmlNodeType]::Text, [Xml.XmlNodeType]::CDATA)) {
        return [Security.SecurityElement]::Escape($Node.Value)
    }
    if ($Node.NodeType -ne [Xml.XmlNodeType]::Element) { return '' }
    $builder = [Text.StringBuilder]::new()
    $qualifiedName = '{' + $Node.NamespaceURI + '}' + $Node.LocalName
    [void]$builder.Append('<').Append($qualifiedName)
    $attributes = @($Node.Attributes | Sort-Object NamespaceURI, LocalName)
    foreach ($attribute in $attributes) {
        $attributeName = '{' + $attribute.NamespaceURI + '}' + $attribute.LocalName
        [void]$builder.Append(' ').Append($attributeName).Append('="')
        [void]$builder.Append([Security.SecurityElement]::Escape($attribute.Value)).Append('"')
    }
    [void]$builder.Append('>')
    foreach ($child in $Node.ChildNodes) {
        if ($child.NodeType -in @(
            [Xml.XmlNodeType]::Element, [Xml.XmlNodeType]::Text, [Xml.XmlNodeType]::CDATA
        )) {
            [void]$builder.Append((ConvertTo-CanonicalXml $child))
        }
    }
    [void]$builder.Append('</').Append($qualifiedName).Append('>')
    $builder.ToString()
}

function Get-SchedulerFact([Security.Principal.WindowsIdentity]$Identity) {
    $scheduler = @(Get-ScheduledTask -TaskName $env:CARDBI_P0_SCHEDULER_TASK_NAME)
    if ($scheduler.Count -ne 1 -or $scheduler[0].Principal.UserId -cne $Identity.Name) {
        Complete-P0 20 'SCHEDULER_MISMATCH'
    }
    $task = $scheduler[0]
    $schedulerIdentity = $task.TaskPath + $task.TaskName
    [xml]$xml = Export-ScheduledTask -TaskName $task.TaskName -TaskPath $task.TaskPath
    $namespace = [Xml.XmlNamespaceManager]::new($xml.NameTable)
    $namespace.AddNamespace('t', $xml.DocumentElement.NamespaceURI)
    $principal = $xml.SelectSingleNode('/t:Task/t:Principals', $namespace)
    $actions = $xml.SelectSingleNode('/t:Task/t:Actions', $namespace)
    $triggers = $xml.SelectSingleNode('/t:Task/t:Triggers', $namespace)
    $settings = $xml.SelectSingleNode('/t:Task/t:Settings', $namespace)
    if ($null -eq $principal -or $null -eq $actions -or
        $null -eq $triggers -or $null -eq $settings) {
        Complete-P0 20 'SCHEDULER_MISMATCH'
    }
    $enabledNode = $settings.SelectSingleNode('t:Enabled', $namespace)
    $enabled = if ($null -eq $enabledNode) { $true } else { $enabledNode.InnerText -ceq 'true' }
    if (-not $enabled) { Complete-P0 20 'SCHEDULER_DISABLED' }
    $principalCanonical = ConvertTo-CanonicalXml $principal
    $actionsCanonical = ConvertTo-CanonicalXml $actions
    $triggersCanonical = ConvertTo-CanonicalXml $triggers
    $settingsCanonical = ConvertTo-CanonicalXml $settings
    $wholeTaskCanonical = ConvertTo-CanonicalXml $xml.DocumentElement
    [ordered]@{
        identity_sha256 = Get-TextDigest $schedulerIdentity
        principal_sha256 = Get-TextDigest $principalCanonical
        logon_type = [string]$task.Principal.LogonType
        run_level = [string]$task.Principal.RunLevel
        actions_sha256 = Get-TextDigest $actionsCanonical
        triggers_sha256 = Get-TextDigest $triggersCanonical
        settings_sha256 = Get-TextDigest $settingsCanonical
        enabled = $enabled
        scheduler_configuration_sha256 = Get-TextDigest $wholeTaskCanonical
    }
}

function Get-HostFacts([string]$Root) {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    if ($identity.Name -cne $env:CARDBI_P0_SERVICE_ACCOUNT) {
        Complete-P0 20 'SERVICE_ACCOUNT_MISMATCH'
    }
    $scheduler = Get-SchedulerFact $identity
    $roots = [ordered]@{
        evidence = $Root
        raw = $env:CARDBI_SMARTBI_RAW_ROOT
        staging = $env:CARDBI_SMARTBI_STAGING_ROOT
        temp = $env:CARDBI_SMARTBI_TEMP_ROOT
    }
    if ((@($roots.Values) | Select-Object -Unique).Count -ne 4) {
        Complete-P0 20 'ROOTS_OVERLAP'
    }
    $aclRecords = @()
    $sourceAclRecords = @()
    foreach ($entry in $roots.GetEnumerator()) {
        $directory = [string]$entry.Value
        if (-not (Test-ManagedPath $directory)) { Complete-P0 10 'INVALID_CONFIGURATION' }
        foreach ($other in $roots.Values) {
            if ($directory -cne $other -and
                $directory.StartsWith($other.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
                Complete-P0 20 'ROOTS_OVERLAP'
            }
        }
        $acl = Get-Acl -LiteralPath $directory
        $access = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
        if (-not $acl.AreAccessRulesProtected -or -not $access.Count) {
            Complete-P0 20 'ACL_UNVERIFIED'
        }
        foreach ($rule in $access) {
            if ($rule.AccessControlType -eq 'Allow' -and
                $rule.IdentityReference.Value -notin @(
                    $identity.User.Value, 'S-1-5-18', 'S-1-5-32-544'
                )) {
                Complete-P0 20 'ACL_UNVERIFIED'
            }
        }
        $aclRecord = [ordered]@{
            root_sha256 = Get-TextDigest $directory
            acl_sha256 = Get-TextDigest $acl.Sddl
        }
        $aclRecords += $aclRecord
        if ($entry.Key -in @('raw', 'staging', 'temp')) { $sourceAclRecords += $aclRecord }
    }
    $aclRecords = @($aclRecords | Sort-Object root_sha256)
    $sourceAclRecords = @($sourceAclRecords | Sort-Object root_sha256)
    if ($sourceAclRecords.Count -ne 3) { Complete-P0 20 'ACL_UNVERIFIED' }
    $cliHash = Get-FileDigest $env:CARDBI_SMARTBI_EXECUTABLE
    $pythonHash = Get-FileDigest $env:CARDBI_P0_PYTHON_PATH
    $dockerHash = Get-FileDigest $env:CARDBI_P0_DOCKER_PATH
    $timeFile = $env:CARDBI_P0_TIME_SYNC_EVIDENCE_PATH
    if (-not $timeFile.StartsWith($Root.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
        Complete-P0 10 'INVALID_CONFIGURATION'
    }
    $timeHash = Get-FileDigest $timeFile
    if ($cliHash -cne $env:CARDBI_SMARTBI_EXECUTABLE_SHA256 -or
        $pythonHash -cne $env:CARDBI_P0_PYTHON_SHA256 -or
        $dockerHash -cne $env:CARDBI_P0_DOCKER_SHA256 -or
        $timeHash -cne $env:CARDBI_P0_TIME_SYNC_EVIDENCE_SHA256) {
        Complete-P0 20 'ARTIFACT_IDENTITY_MISMATCH'
    }
    if ($env:CARDBI_P0_MYSQL_TEST_HOST -cne '127.0.0.1' -or
        $env:CARDBI_P0_MYSQL_TEST_PORT -cne '3307' -or
        $env:CARDBI_P0_MYSQL_TEST_DATABASE -cne 'cardbi_test' -or
        $env:CARDBI_P0_MYSQL_TEST_USERNAME -cne 'cardbi_test') {
        Complete-P0 20 'MYSQL_TARGET_MISMATCH'
    }
    $target = Get-DockerInstanceFact $env:CARDBI_P0_DOCKER_PATH 3307 $true
    [ordered]@{
        node_identity_sha256 = Get-TextDigest $env:CARDBI_SMARTBI_NODE_ID
        service_account_sha256 = Get-TextDigest $identity.Name
        os_identity_sha256 = Get-TextDigest ([Environment]::OSVersion.VersionString)
        scheduler_identity_sha256 = $scheduler.identity_sha256
        scheduler_principal_sha256 = $scheduler.principal_sha256
        scheduler_logon_type = $scheduler.logon_type
        scheduler_run_level = $scheduler.run_level
        scheduler_actions_sha256 = $scheduler.actions_sha256
        scheduler_triggers_sha256 = $scheduler.triggers_sha256
        scheduler_settings_sha256 = $scheduler.settings_sha256
        scheduler_enabled = $scheduler.enabled
        scheduler_configuration_sha256 = $scheduler.scheduler_configuration_sha256
        cli_artifact_sha256 = $cliHash
        python_artifact_sha256 = $pythonHash
        docker_artifact_sha256 = $dockerHash
        time_sync_evidence_sha256 = $timeHash
        evidence_root_sha256 = Get-TextDigest $roots.evidence
        raw_root_sha256 = Get-TextDigest $roots.raw
        staging_root_sha256 = Get-TextDigest $roots.staging
        temp_root_sha256 = Get-TextDigest $roots.temp
        root_acl_evidence_sha256 = Get-TextDigest (
            $aclRecords | ConvertTo-Json -Depth 5 -Compress
        )
        source_root_acl_evidence_sha256 = Get-TextDigest (
            $sourceAclRecords | ConvertTo-Json -Depth 5 -Compress
        )
        host_3306 = Get-DockerInstanceFact $env:CARDBI_P0_DOCKER_PATH 3306
        mysql_test = [ordered]@{
            target = '127.0.0.1:3307/cardbi_test'
            instance_identity_sha256 = $target.identity_sha256
            started_at_utc = $target.started_at_utc
            restart_count = $target.restart_count
            port_binding_sha256 = $target.port_binding_sha256
        }
    }
}

function Get-CanonicalAttestationEvidence([object]$Facts) {
    $path = $env:CARDBI_P0_ATTESTATION_PATH
    if (-not $path.StartsWith($env:CARDBI_P0_EVIDENCE_ROOT.TrimEnd('\') + '\',
            [StringComparison]::OrdinalIgnoreCase) -or -not (Test-ManagedPath $path $true) -or
        (Get-Item -LiteralPath $path).Length -gt 65536) {
        Complete-P0 10 'INVALID_CONFIGURATION'
    }
    $python = @'
import hashlib
import json
import os
from datetime import UTC
from pathlib import Path
from cardbi.connector.smartbi.settings import SmartBiSettings
from cardbi.p0.attestation import ManagedNodeAttestation, ManagedNodeAttestationV2
from cardbi.connector.smartbi.bindings import artifact_inspector, existing_profile
from cardbi.p0.profile_evidence import observe_profile_binding

def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

def instant(value):
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

document = Path(os.environ["CARDBI_P0_ATTESTATION_PATH"]).read_bytes()
attestation = ManagedNodeAttestation.from_json_bytes(document)
settings = SmartBiSettings.from_env()
if type(attestation) is not ManagedNodeAttestationV2:
    raise ValueError("p0.current_attestation_required")
if settings.profile_mode.value != "managed-service":
    raise ValueError("p0.managed_profile_required")
artifact = artifact_inspector(settings).inspect()
if (
    artifact.executable_sha256 != attestation.cli_artifact_sha256
    or artifact.reported_version != attestation.cli_version
    or artifact.capability_profile_id != attestation.capability_profile_id
    or artifact.capability_profile_sha256 != attestation.capability_profile_sha256
    or observe_profile_binding(existing_profile(settings), attestation.binding) != attestation.binding
):
    raise ValueError("p0.managed_binding_mismatch")
canonical_body_sha256 = hashlib.sha256(attestation.canonical_body_bytes()).hexdigest()
print(json.dumps({
    "canonical_body_sha256": canonical_body_sha256,
    "attestation_document_sha256": hashlib.sha256(document).hexdigest(),
    "attestation_sha256": attestation.attestation_sha256,
    "node_identity_sha256": digest(attestation.node_identity),
    "os_identity_sha256": digest(attestation.os_identity),
    "service_account_sha256": digest(attestation.service_account),
    "scheduler_identity_sha256": digest(attestation.scheduler_identity),
    "cli_artifact_sha256": attestation.cli_artifact_sha256,
    "cli_version": attestation.cli_version,
    "cli_expires_at_utc": instant(attestation.cli_expires_at_utc),
    "raw_root_sha256": digest(attestation.raw_root),
    "staging_root_sha256": digest(attestation.staging_root),
    "temp_root_sha256": digest(attestation.temp_root),
    "approved_root_acl_evidence_sha256": attestation.root_acl_evidence_sha256,
    "time_sync_evidence_sha256": attestation.time_sync_evidence_sha256,
    "observed_at_utc": instant(attestation.observed_at_utc),
    "settings_node_identity_sha256": digest(settings.node_id),
    "settings_cli_artifact_sha256": settings.executable_sha256,
    "observed_cli_version": artifact.reported_version,
    "settings_cli_expires_at_utc": instant(settings.tool_expires_at),
    "credential_expires_at_utc": instant(settings.credential_expires_at),
    "settings_raw_root_sha256": digest(str(settings.raw_root)),
    "settings_staging_root_sha256": digest(str(settings.staging_root)),
    "settings_temp_root_sha256": digest(str(settings.temp_root)),
}, sort_keys=True, separators=(",", ":")))
'@
    $environment = @{}
    foreach ($name in @(
        'CARDBI_P0_ATTESTATION_PATH', 'CARDBI_SMARTBI_EXECUTABLE',
        'CARDBI_SMARTBI_RAW_ROOT', 'CARDBI_SMARTBI_STAGING_ROOT',
        'CARDBI_SMARTBI_TEMP_ROOT', 'CARDBI_SMARTBI_NODE_ID',
        'CARDBI_SMARTBI_TIMEOUT_SECONDS', 'CARDBI_SMARTBI_MAX_ATTEMPTS',
        'CARDBI_SMARTBI_LEASE_SECONDS',
        'CARDBI_SMARTBI_CAPABILITY_PROFILE', 'CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256',
        'CARDBI_SMARTBI_PROFILE_MODE', 'CARDBI_SMARTBI_PROFILE_ROOT',
        'CARDBI_SMARTBI_ACCOUNT_KEY',
        'CARDBI_SMARTBI_TOOL_EXPIRES_AT_UTC',
        'CARDBI_SMARTBI_CREDENTIAL_EXPIRES_AT_UTC',
        'CARDBI_SMARTBI_EXECUTABLE_SHA256'
    )) {
        $value = [Environment]::GetEnvironmentVariable($name, 'Process')
        if (-not $value) { Complete-P0 10 'INVALID_CONFIGURATION' }
        $environment[$name] = $value
    }
    $result = Invoke-BoundedProcess $env:CARDBI_P0_PYTHON_PATH @('-I', '-c', $python) `
        $environment 30 32768 8192
    if ($result.exit_code -ne 0 -or $result.stderr_length -ne 0) {
        Complete-P0 20 'ATTESTATION_INVALID'
    }
    try { $evidence = $result.stdout | ConvertFrom-Json }
    catch { Complete-P0 20 'ATTESTATION_INVALID' }
    if (-not (Test-Digest $evidence.canonical_body_sha256) -or
        $evidence.canonical_body_sha256 -cne $evidence.attestation_sha256 -or
        $evidence.attestation_sha256 -cne $env:CARDBI_P0_ATTESTATION_SHA256 -or
        $evidence.attestation_document_sha256 -cne (Get-FileDigest $path) -or
        $evidence.node_identity_sha256 -cne $Facts.node_identity_sha256 -or
        $evidence.os_identity_sha256 -cne $Facts.os_identity_sha256 -or
        $evidence.service_account_sha256 -cne $Facts.service_account_sha256 -or
        $evidence.scheduler_identity_sha256 -cne $Facts.scheduler_identity_sha256 -or
        $evidence.cli_artifact_sha256 -cne $Facts.cli_artifact_sha256 -or
        $evidence.observed_cli_version -cne $evidence.cli_version -or
        $evidence.time_sync_evidence_sha256 -cne $Facts.time_sync_evidence_sha256 -or
        $evidence.raw_root_sha256 -cne $Facts.raw_root_sha256 -or
        $evidence.staging_root_sha256 -cne $Facts.staging_root_sha256 -or
        $evidence.temp_root_sha256 -cne $Facts.temp_root_sha256 -or
        $evidence.settings_node_identity_sha256 -cne $evidence.node_identity_sha256 -or
        $evidence.settings_cli_artifact_sha256 -cne $evidence.cli_artifact_sha256 -or
        $evidence.settings_cli_expires_at_utc -cne $evidence.cli_expires_at_utc -or
        $evidence.settings_raw_root_sha256 -cne $evidence.raw_root_sha256 -or
        $evidence.settings_staging_root_sha256 -cne $evidence.staging_root_sha256 -or
        $evidence.settings_temp_root_sha256 -cne $evidence.temp_root_sha256 -or
        -not (Test-Digest $evidence.approved_root_acl_evidence_sha256) -or
        $evidence.approved_root_acl_evidence_sha256 -cne
            $Facts.source_root_acl_evidence_sha256) {
        Complete-P0 20 'ATTESTATION_MISMATCH'
    }
    $maximumAge = $env:CARDBI_P0_MAX_ATTESTATION_AGE_SECONDS
    if ($maximumAge -notmatch '^[1-9]\d*$' -or [long]$maximumAge -gt 86400) {
        Complete-P0 10 'INVALID_CONFIGURATION'
    }
    try {
        $observed = [DateTimeOffset]::ParseExact(
            $evidence.observed_at_utc, 'yyyy-MM-ddTHH:mm:ssZ',
            [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::AssumeUniversal
        )
        $cliExpiry = [DateTimeOffset]::ParseExact(
            $evidence.cli_expires_at_utc, 'yyyy-MM-ddTHH:mm:ssZ',
            [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::AssumeUniversal
        )
        $credentialExpiry = [DateTimeOffset]::ParseExact(
            $evidence.credential_expires_at_utc, 'yyyy-MM-ddTHH:mm:ssZ',
            [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::AssumeUniversal
        )
    } catch { Complete-P0 20 'ATTESTATION_INVALID' }
    $now = [DateTimeOffset]::UtcNow
    $age = ($now - $observed).TotalSeconds
    if ($age -lt 0 -or $age -gt [long]$maximumAge) { Complete-P0 20 'ATTESTATION_STALE' }
    if ($cliExpiry -le $now) { Complete-P0 20 'CLI_ARTIFACT_EXPIRED' }
    if ($credentialExpiry -le $now) { Complete-P0 20 'CREDENTIAL_EXPIRED' }
    # Facts retain the held-artifact observation, never a settings default or env assertion.
    $Facts.cli_version = $evidence.observed_cli_version
    [ordered]@{
        canonical_body_sha256 = $evidence.canonical_body_sha256
        attestation_document_sha256 = $evidence.attestation_document_sha256
        observed_at_utc = $evidence.observed_at_utc
        cli_expires_at_utc = $evidence.cli_expires_at_utc
        credential_expires_at_utc = $evidence.credential_expires_at_utc
        approved_root_acl_evidence_sha256 = $evidence.approved_root_acl_evidence_sha256
    }
}

try {
    if ($env:CARDBI_P0_MANAGED_NODE -cne 'approved') { Complete-P0 20 'MANAGED_NODE_REQUIRED' }
    if ($PSVersionTable.PSVersion.Major -lt 7) { Complete-P0 10 'INVALID_ARGUMENT' }
    $root = $env:CARDBI_P0_EVIDENCE_ROOT
    if (-not $env:CARDBI_SMARTBI_NODE_ID -or -not $env:CARDBI_P0_SERVICE_ACCOUNT -or
        -not $env:CARDBI_P0_SCHEDULER_TASK_NAME) {
        Complete-P0 10 'INVALID_CONFIGURATION'
    }
    $OutputPath = Resolve-ManagedArgument $OutputPath
    Assert-OutputPath $root $OutputPath
    $facts = Get-HostFacts $root
    $attestation = Get-CanonicalAttestationEvidence $facts
    $baseline = [ordered]@{
        schema_version = 3
        event = 'P0_HOST_BASELINE'
        source_requests_this_capture = 0
        observed_at_utc = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
        attestation_sha256 = $attestation.canonical_body_sha256
        attestation = $attestation
        facts = $facts
    }
    Write-ExclusiveJson $OutputPath $baseline
    Complete-P0 0 'HOST_BASELINE_CAPTURED'
} catch {
    if ($_.Exception.Message -eq 'OUTPUT_LIMIT') { Complete-P0 20 'OUTPUT_LIMIT' }
    if ($_.Exception.Message -eq 'PROCESS_TIMEOUT') { Complete-P0 20 'PROCESS_TIMEOUT' }
    if ($_.Exception.Message -eq 'PROCESS_TREE_CLEANUP_UNCONFIRMED') {
        Complete-P0 20 'PROCESS_TREE_CLEANUP_UNCONFIRMED'
    }
    Complete-P0 60 'BASELINE_INTERNAL'
}
