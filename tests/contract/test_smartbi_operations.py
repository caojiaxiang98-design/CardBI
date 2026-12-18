from pathlib import Path
import re
import subprocess
import json


ROOT = Path(__file__).parents[2]
OPS = ROOT / "ops" / "smartbi"


def _read(name: str) -> str:
    return (OPS / name).read_text(encoding="utf-8")


def test_invocation_script_is_noninteractive_bounded_and_environment_only() -> None:
    script = _read("invoke-cardbi-extraction.ps1")

    assert "[ValidateSet('card_order2.v1')]" in script
    assert "[ValidatePattern(" in script
    assert "PreviousBusinessDay" in script
    assert "$ConfirmPreference = 'None'" in script
    assert "CARDBI_SMARTBI_EXECUTABLE" in script
    assert "CARDBI_LOG_ROOT" in script
    assert "ProcessStartInfo" in script and "WaitForExit" in script
    assert "Kill" in script
    assert "EnvironmentVariables.Clear()" in script
    assert "PYTHONNOUSERSITE" in script and "PYTHONSAFEPATH" in script
    assert "RedirectStandardError" in script
    assert ".err.log" not in script
    assert "--version" in script
    assert "CARDBI_IMPORT_OK" in script
    assert "health --json" not in script
    assert "CARDBI_SMARTBI_EXECUTABLE_SHA256" in script
    assert "Security.Cryptography.SHA256" in script
    assert "CARDBI_DISTRIBUTION_ROOT" in script
    assert "CARDBI_APPROVED_VERSION" in script
    assert "ReadToEndAsync" not in script
    assert "CreateTempFile" in script
    assert "Delete(" in script
    assert "Write-Host" not in script
    assert "Write-Output" not in script
    assert "%USERPROFILE%" not in script
    assert ".smartbiaic/config.json" not in script
    assert "--limit" not in script


def test_scheduler_installer_uses_service_account_without_password_or_overlap() -> None:
    script = _read("install-cardbi-extraction-task.ps1")

    assert "ServiceAccount" in script
    assert "Password" not in script
    assert "IgnoreNew" in script
    assert "StartWhenAvailable" in script
    assert "RestartCount" in script and "RestartInterval" in script
    assert "Daily" in script
    assert "-AtStartup" in script
    assert "$triggers = @($dailyTrigger, $startupTrigger)" in script
    assert "-Trigger $triggers" in script
    assert "Register-ScheduledTask" in script
    assert "-BusinessDatePolicy PreviousBusinessDay" in script
    assert "%USERPROFILE%" not in script


def test_scheduler_installer_registers_daily_and_startup_without_host_mutation(
    tmp_path: Path,
) -> None:
    runner = tmp_path / "runner.ps1"
    python = tmp_path / "python.exe"
    capture = tmp_path / "capture.json"
    runner.write_text("# fixture", encoding="utf-8")
    python.write_bytes(b"fixture")
    harness = tmp_path / "harness.ps1"
    harness.write_text(
        """
function New-ScheduledTaskAction { param($Execute,$Argument,$WorkingDirectory) [pscustomobject]@{kind='action';argument=$Argument} }
function New-ScheduledTaskTrigger { param([switch]$Daily,[switch]$AtStartup,$At) if($Daily){'daily'}elseif($AtStartup){'startup'} }
function New-ScheduledTaskPrincipal { param($UserId,$LogonType,$RunLevel) [pscustomobject]@{user=$UserId;logon=$LogonType} }
function New-ScheduledTaskSettingsSet { param([switch]$StartWhenAvailable,$MultipleInstances,$ExecutionTimeLimit,$RestartCount,$RestartInterval) [pscustomobject]@{overlap=$MultipleInstances;restart=$RestartCount;available=$StartWhenAvailable.IsPresent} }
function Register-ScheduledTask { param($TaskName,$Action,$Trigger,$Principal,$Settings,[switch]$Force) [pscustomobject]@{name=$TaskName;triggers=@($Trigger);overlap=$Settings.overlap;restart=$Settings.restart;force=$Force.IsPresent;argument=$Action.argument} | ConvertTo-Json -Compress | Set-Content -LiteralPath $env:CARDBI_TEST_CAPTURE -Encoding UTF8 }
& $env:CARDBI_INSTALLER -ServiceAccount 'DOMAIN\\fixture$' -SourceAlias 'card_order2.v1' -Institution 'fixture' -RunnerPath $env:CARDBI_TEST_RUNNER -PythonPath $env:CARDBI_TEST_PYTHON -DailyAt '02:00'
""",
        encoding="utf-8-sig",
    )
    environment = {
        **__import__("os").environ,
        "CARDBI_TEST_CAPTURE": str(capture),
        "CARDBI_INSTALLER": str(OPS / "install-cardbi-extraction-task.ps1"),
        "CARDBI_TEST_RUNNER": str(runner),
        "CARDBI_TEST_PYTHON": str(python),
    }
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(harness)],
        capture_output=True,
        text=True,
        env=environment,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert capture.is_file(), completed.stdout + completed.stderr
    registered = json.loads(capture.read_text(encoding="utf-8-sig"))
    assert registered["triggers"] == ["daily", "startup"]
    assert registered["overlap"] == "IgnoreNew"
    assert registered["restart"] == 2
    assert registered["force"] is True
    assert "-BusinessDatePolicy PreviousBusinessDay" in registered["argument"]


def test_environment_example_has_names_but_no_usable_secrets() -> None:
    example = _read("cardbi-extraction.env.example")
    required = {
        "CARDBI_SMARTBI_ACCOUNT_KEY",
        "CARDBI_SMARTBI_CAPABILITY_PROFILE",
        "CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256",
        "CARDBI_SMARTBI_PROFILE_MODE",
        "CARDBI_SMARTBI_PROFILE_ROOT",
        "CARDBI_SMARTBI_EXECUTABLE",
        "CARDBI_SMARTBI_RAW_ROOT",
        "CARDBI_SMARTBI_STAGING_ROOT",
        "CARDBI_SMARTBI_TEMP_ROOT",
        "CARDBI_LOG_ROOT",
        "CARDBI_DISTRIBUTION_ROOT",
        "CARDBI_APPROVED_VERSION",
        "CARDBI_SMARTBI_EXECUTABLE_SHA256",
        "CARDBI_MYSQL_COLLECTOR_PASSWORD",
    }
    names = {line.split("=", 1)[0] for line in example.splitlines() if "=" in line}
    assert required <= names
    assert not re.search(r"(?im)^(?:.*PASSWORD|.*TOKEN)=.+$", example)
    assert "%USERPROFILE%" not in example
    assert ".smartbiaic/config.json" not in example


def test_production_extraction_boundary_never_loads_operator_credentials() -> None:
    example = _read("cardbi-extraction.env.example")
    wrapper = _read("invoke-cardbi-extraction.ps1")

    assert "CARDBI_MYSQL_OPERATOR_" not in example
    assert "CARDBI_MYSQL_OPERATOR_" not in wrapper


def test_runbook_covers_managed_collector_recovery_and_local_login_prohibition() -> None:
    runbook = (ROOT / "docs" / "operations" / "round-2-smartbi-collector.md").read_text(
        encoding="utf-8"
    )
    for phrase in (
        "生产环境不支持本地 CLI 登录",
        "最小权限",
        "凭据迁移",
        "不得打印",
        "凭据迁移与加密服务 profile 配置",
        "旧明文临时 profile 流程已退役",
        "不得将其作为临时文件删除",
        "不读取、解析、复制、解密或创建配置",
        "不从个人 profile 搬运配置",
        "临时导出验证后删除",
        "managed-service",
        "cli-existing-encrypted-profile-v1",
        "SourceEvidenceV2",
        "--limit 0",
        "不得按版本白名单",
        "续期",
        "ACL",
        "磁盘",
        "保留期",
        "健康检查",
        "重试",
        "包恢复",
        "模式漂移",
        "行数不一致",
        "告警",
        "官方 API",
        "Get-ScheduledTaskInfo",
        "Unregister-ScheduledTask",
        "invoke-cardbi-extraction.ps1",
        "install-cardbi-extraction-task.ps1",
        "退出码",
        "| `0` |",
        "| `10` |",
        "| `20` |",
        "| `30` |",
        "| `40` |",
        "| `50` |",
        "回滚",
        "卸载",
        "安装失败",
    ):
        assert phrase in runbook
