"""Exercise only launcher orchestration with synthetic config and a fake console."""

from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
STARTER = ROOT / "ops/local-validation/start-dashboard.ps1"


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("ok", "OK"),
        ("exit", "LOCAL_DASHBOARD_START_FAILED"),
        ("throw", "LOCAL_DASHBOARD_START_FAILED"),
        ("decrypt", "LOCAL_DASHBOARD_START_FAILED"),
        ("missing", "LOCAL_DASHBOARD_START_FAILED"),
        ("uppercase", "LOCAL_DASHBOARD_START_FAILED"),
        ("extra", "LOCAL_DASHBOARD_START_FAILED"),
        ("wrongdb", "LOCAL_DASHBOARD_START_FAILED"),
        ("wrongrole", "LOCAL_DASHBOARD_START_FAILED"),
        ("wrongport", "LOCAL_DASHBOARD_START_FAILED"),
        ("busy", "LOCAL_DASHBOARD_START_FAILED"),
        ("nofile", "LOCAL_DASHBOARD_START_FAILED"),
        ("blankroot", "LOCAL_DASHBOARD_START_FAILED"),
    ],
)
def test_launcher_isolates_secrets_and_restores_parent(
    tmp_path: Path, scenario: str, expected: str
) -> None:
    assert STARTER.is_file(), "The separate dashboard starter must exist"
    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    if shell is None:
        pytest.skip("PowerShell is required for Windows launcher behavior")
    # Dot sourcing defines functions only. Replace every external boundary before invocation.
    program = r"""
$ErrorActionPreference = 'Stop'
. '__STARTER__'
$script:scenario = '__SCENARIO__'
$script:reads = 0
$script:launched = $false
function Test-Path { return ($script:scenario -ne 'nofile') }
function Test-CardbiDashboardPortBusy { return ($script:scenario -eq 'busy') }
function Read-CardbiDashboardDpapi {
    param($Path)
    $script:reads++
    if ($script:scenario -eq 'decrypt') { throw 'synthetic-secret-not-for-output' }
    if ($Path.EndsWith('dashboard-cursor.dpapi')) {
        $result = [pscustomobject]@{CARDBI_DASHBOARD_CURSOR_KEY=('a' * 64)}
        if ($script:scenario -eq 'missing') { $result.CARDBI_DASHBOARD_CURSOR_KEY = '' }
        if ($script:scenario -eq 'uppercase') { $result.CARDBI_DASHBOARD_CURSOR_KEY = 'A' * 64 }
        if ($script:scenario -eq 'extra') { $result | Add-Member NoteProperty WORKER_SECRET 'bad' }
        return $result
    }
    if (-not $Path.EndsWith('runtime.dpapi')) { throw 'unexpected config path' }
    $result = [pscustomobject]@{
        CARDBI_LOCAL_CONTROL_DSN='mysql+pymysql://cardbi_local_control:synthetic@127.0.0.1:3307/cardbi_local_validation'
        CARDBI_LOCAL_READ_DSN='mysql+pymysql://cardbi_local_read:synthetic@127.0.0.1:3307/cardbi_local_validation'
        CARDBI_LOCAL_STORAGE_ROOT='D:\synthetic\reports-parent'
        CARDBI_LOCAL_WORKER_DSN='do-not-inherit'
    }
    if ($script:scenario -eq 'wrongdb') { $result.CARDBI_LOCAL_READ_DSN += '_other' }
    if ($script:scenario -eq 'wrongrole') {
        $result.CARDBI_LOCAL_CONTROL_DSN = $result.CARDBI_LOCAL_READ_DSN
    }
    if ($script:scenario -eq 'wrongport') {
        $result.CARDBI_LOCAL_READ_DSN = $result.CARDBI_LOCAL_READ_DSN.Replace(':3307/', ':3306/')
    }
    if ($script:scenario -eq 'blankroot') { $result.CARDBI_LOCAL_STORAGE_ROOT = ' ' }
    return $result
}
function Invoke-CardbiDashboardConsole {
    param($Project)
    $script:launched = $true
    $keys = @(Get-ChildItem Env: | Where-Object { $_.Name -match '^(CARDBI_|SMARTBI_)' })
    if ($keys.Count -ne 4) { throw 'environment boundary failed' }
    if ($env:CARDBI_DASHBOARD_CURSOR_KEY -cne ('a' * 64)) { throw 'cursor missing' }
    if ($env:CARDBI_LOCAL_CONTROL_DSN -notmatch 'cardbi_local_control:synthetic@') {
        throw 'control role missing'
    }
    if ($env:CARDBI_LOCAL_READ_DSN -notmatch 'cardbi_local_read:synthetic@') {
        throw 'read role missing'
    }
    if ($env:CARDBI_LOCAL_STORAGE_ROOT -ne 'D:\synthetic\reports-parent') { throw 'root missing' }
    if ($script:scenario -eq 'throw') { throw 'synthetic-secret-not-for-output' }
    if ($script:scenario -eq 'exit') { throw 'LOCAL_DASHBOARD_START_FAILED' }
}
Get-ChildItem Env: | Where-Object { $_.Name -match '^(CARDBI_|SMARTBI_)' } |
    ForEach-Object { Remove-Item -LiteralPath $_.PSPath }
$env:CARDBI_LOCAL_WORKER_DSN = 'parent-worker'
$env:CARDBI_SMARTBI_PROFILE_ROOT = 'parent-profile'
$env:CARDBI_DASHBOARD_CURSOR_KEY = 'parent-cursor'
$env:SMARTBI_ACCOUNT_KEY = 'parent-account'
$result = 'OK'
try { Start-CardbiDashboard } catch { $result = $_.Exception.Message }
if ($env:CARDBI_LOCAL_WORKER_DSN -ne 'parent-worker' -or
    $env:CARDBI_SMARTBI_PROFILE_ROOT -ne 'parent-profile' -or
    $env:CARDBI_DASHBOARD_CURSOR_KEY -ne 'parent-cursor' -or
    $env:SMARTBI_ACCOUNT_KEY -ne 'parent-account' -or
    $null -ne $env:CARDBI_LOCAL_CONTROL_DSN -or
    $null -ne $env:CARDBI_LOCAL_STORAGE_ROOT) { throw 'parent restoration failed' }
if ($script:scenario -in @('busy', 'nofile') -and $script:reads -ne 0) {
    throw 'read before prerequisites'
}
if ($script:scenario -in @('ok','exit','throw')) {
    if (-not $script:launched -or $script:reads -ne 2) { throw 'launch was not reached' }
} elseif ($script:launched) { throw 'invalid config reached launch' }
Write-Output $result
""".replace("__STARTER__", str(STARTER).replace("'", "''")).replace("__SCENARIO__", scenario)
    harness = tmp_path / "launcher-test.ps1"
    harness.write_text(program, encoding="utf-8")
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(harness)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == expected
    assert result.stderr == ""


def test_launcher_has_fixed_console_entry_and_memory_only_dpapi_loader() -> None:
    source = STARTER.read_text(encoding="utf-8")
    assert "--dashboard --actor-ref local-admin --institution-id 100570000001" in source
    assert "cardbi-local-console.exe" in source
    assert "DataProtectionScope]::CurrentUser" in source
    assert "[Array]::Clear(" in source
    assert "if ($LASTEXITCODE -ne 0)" in source
    assert "cardbi-local-worker.exe" not in source
    assert "Set-Content" not in source
    assert "WriteAll" not in source
    assert "Start-Transcript" not in source
