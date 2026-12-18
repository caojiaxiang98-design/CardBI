"""Deterministic offline SmartBI CLI fixture.

This program deliberately implements only the audited ``businessView query``
surface used by CardBI tests.  It never imports a network client and all data
it emits is synthetic and manually masked.
"""

from __future__ import annotations

import csv
from datetime import date
from enum import Enum
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from typing import NoReturn

RESOURCE_ID = "Iff80808101836a1f6a1fe2e5018383a6702c4dc0"
ACCOUNT_KEY = "synthetic-private-account"
ENCRYPTED_PROFILE_MARKER = b"synthetic-opaque-encrypted-provisioning"
PARAM_INSTITUTION = "刷卡机构编号"
PARAM_START = "card_trade_time_s"
PARAM_END = "card_trade_time_e"
COLUMNS = (
    "交易时间",
    "系统流水号",
    "系统参考号",
    "第三方订单号",
    "机构编号",
    "机构名称",
    "支付通道id",
    "支付通道名称",
    "支付类型id",
    "支付类型名称",
    "所属渠道id",
    "所属渠道",
    "商户号",
    "商户名称",
    "交易类型",
    "卡类型",
    "商户币种",
    "交易金额",
    "交易状态",
    "授权码",
    "卡号前六位",
    "卡号",
    "金额区间",
    "3DS费用",
    "3DS交易标签",
    "支付通道响应码",
    "响应信息描述",
    "风控响应码",
    "风控响应描述信息",
)


class Scenario(Enum):
    """Closed fake behaviors; enum values are the only persisted audit aliases."""

    VALID = "valid"
    UTF8_BOM = "utf8_bom"
    ZERO_ROWS = "zero_rows"
    GB18030_ONLY = "gb18030_only"
    DELAYED_TIMEOUT = "delayed_timeout"
    SLOW_VALID = "slow_valid"
    CHILD_PROCESS = "child_process"
    AUTHENTICATION_FAILURE = "authentication_failure"
    NONZERO_AFTER_WRITE = "nonzero_after_write"
    CONTAMINATED_DIAGNOSTICS = "contaminated_diagnostics"
    SCHEMA_DRIFT = "schema_drift"
    MALFORMED_CSV = "malformed_csv"
    TRUNCATED_CSV = "truncated_csv"
    ROW_COUNT_MISMATCH = "row_count_mismatch"
    MALFORMED_RESULT_JSON = "malformed_result_json"
    EXPIRED_TOOL = "expired_tool"


def _die(code: str, exit_code: int = 2) -> NoReturn:
    print(code, file=sys.stderr)
    raise SystemExit(exit_code)


def _scenario(value: object) -> Scenario:
    if type(value) is not str:
        _die("FAKE_SCENARIO_REJECTED")
    try:
        return Scenario(value)
    except ValueError:
        _die("FAKE_SCENARIO_REJECTED")


def _parse(argv: list[str]) -> tuple[Path, str, str, Path, Path, Path | None, Scenario]:
    if argv[:2] != ["businessView", "query"]:
        _die("FAKE_CONTRACT_REJECTED")
    values: dict[str, list[str]] = {}
    index = 2
    while index < len(argv):
        flag = argv[index]
        if flag not in {
            "--id",
            "--param",
            "--output",
            "--account-key",
            "--limit",
            "--fake-scenario",
            "--fake-counter",
            "--fake-child-pid",
            "--fake-audit",
            "--fake-output-root",
        }:
            _die("FAKE_CONTRACT_REJECTED")
        if index + 1 >= len(argv):
            _die("FAKE_CONTRACT_REJECTED")
        values.setdefault(flag, []).append(argv[index + 1])
        index += 2
    if values.get("--limit") != ["0"]:
        _die("FAKE_CONTRACT_REJECTED")
    if values.get("--account-key") != [ACCOUNT_KEY]:
        _die("FAKE_ACCOUNT_REJECTED")
    if len(values.get("--fake-output-root", [])) != 1:
        _die("FAKE_CONTRACT_REJECTED")
    if values.get("--id") != [RESOURCE_ID]:
        _die("FAKE_SOURCE_REJECTED")
    if len(values.get("--output", [])) != 1 or len(values.get("--fake-scenario", [])) != 1:
        _die("FAKE_CONTRACT_REJECTED")
    if len(values.get("--fake-counter", [])) != 1:
        _die("FAKE_CONTRACT_REJECTED")
    if len(values.get("--fake-audit", [])) != 1:
        _die("FAKE_CONTRACT_REJECTED")
    if len(values.get("--fake-child-pid", [])) > 1:
        _die("FAKE_CONTRACT_REJECTED")
    params: dict[str, list[str]] = {}
    for item in values.get("--param", []):
        if "=" not in item:
            _die("FAKE_SCOPE_REJECTED")
        name, value = item.split("=", 1)
        params.setdefault(name, []).append(value)
    if set(params) != {PARAM_INSTITUTION, PARAM_START, PARAM_END}:
        _die("FAKE_SCOPE_REJECTED")
    if any(len(item) != 1 or not item[0] for item in params.values()):
        _die("FAKE_SCOPE_REJECTED")
    institution = params[PARAM_INSTITUTION][0]
    start = params[PARAM_START][0]
    if start != params[PARAM_END][0]:
        _die("FAKE_SCOPE_REJECTED")
    try:
        if date.fromisoformat(start).isoformat() != start:
            _die("FAKE_SCOPE_REJECTED")
    except ValueError:
        _die("FAKE_SCOPE_REJECTED")
    if institution not in {"101590000109", "100570000001"}:
        _die("FAKE_SCOPE_REJECTED")
    scenario = _scenario(values["--fake-scenario"][0])
    output = Path(values["--output"][0])
    root = Path(values["--fake-output-root"][0])
    try:
        if (
            not output.is_absolute()
            or not root.is_absolute()
            or output == root
            or not output.is_relative_to(root)
            or any(part == ".." for part in output.parts)
        ):
            _die("FAKE_OUTPUT_REJECTED")
        _reject_links(root)
        _reject_links(output)
        if output.exists() and (not output.is_file() or output.stat().st_size != 0):
            _die("FAKE_DUPLICATE_OUTPUT_REJECTED")
    except OSError:
        _die("FAKE_OUTPUT_REJECTED")
    return (
        output,
        institution,
        start,
        Path(values["--fake-counter"][0]),
        Path(values["--fake-audit"][0]),
        Path(values["--fake-child-pid"][0]) if values.get("--fake-child-pid") else None,
        scenario,
    )


def _reject_links(path: Path) -> None:
    for component in (*reversed(path.parents), path):
        if not component.exists() and not component.is_symlink():
            continue
        details = component.lstat()
        if stat.S_ISLNK(details.st_mode) or int(getattr(details, "st_file_attributes", 0)) & 0x400:
            _die("FAKE_PATH_REJECTED")


def _validate_profile() -> None:
    home = Path(os.environ.get("HOME", ""))
    if not home.is_absolute() or Path.cwd().resolve() != home.resolve():
        _die("FAKE_PROFILE_REJECTED")
    if any(part.casefold() == ".smartbiaic" for part in home.parts):
        _die("FAKE_PROFILE_REJECTED")
    config = home / ".smartbiaic" / "config.json"
    try:
        _reject_links(config)
        # This fixture recognizes only its inert marker, never real CLI credentials.
        valid = config.read_bytes() == ENCRYPTED_PROFILE_MARKER
    except OSError:
        valid = False
    if not valid:
        _die("FAKE_PROFILE_REJECTED")


def _claim_launch(counter: Path, output: Path) -> None:
    """Keep duplicate protection outside the collector workspace, like the oracle.

    A receipt is never removed after an uncertain launch. Distinct outside-P0
    workspaces can still exercise explicitly authorized ledger retries.
    """
    receipts = counter.with_name(counter.name + ".launches")
    receipts.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256(os.path.normcase(str(output)).encode("utf-8")).hexdigest()
    try:
        with (receipts / identity).open("xb") as stream:
            stream.write(b"synthetic-source-launch\n")
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        _die("FAKE_DUPLICATE_LAUNCH_REJECTED")


def _increment_counter(
    path: Path,
    audit: Path | None = None,
    scenario: Scenario | None = None,
    business_date: str | None = None,
) -> int:
    """Commit the authoritative count, then append corroborating audit evidence.

    The atomic counter is the acceptance oracle.  The JSONL audit is intentionally
    secondary: an audit write failure fails the fake invocation but never rolls
    back or weakens the already durable invocation count.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(f"{path.name}.lock")
    deadline = time.monotonic() + 20
    while True:
        try:
            lock.mkdir()
            break
        except FileExistsError, PermissionError:
            # Windows can report access denied, rather than already exists,
            # while another process owns the lock directory.  Treat both as
            # contention; persistent permission failures still time out closed.
            if time.monotonic() >= deadline:
                raise TimeoutError("counter lock acquisition timed out") from None
            time.sleep(0.005)
    try:
        try:
            count = int(path.read_text(encoding="ascii"))
        except FileNotFoundError:
            count = 0
        descriptor, temporary = tempfile.mkstemp(prefix="counter-", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="ascii") as stream:
                stream.write(str(count + 1))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
        updated = count + 1
        if audit is not None:
            if scenario is None or business_date is None:
                raise ValueError("audit fields required")
            _append_audit(audit, scenario, business_date, updated)
        return updated
    finally:
        lock.rmdir()


def _append_audit(path: Path, scenario: Scenario, business_date: str, count: int) -> None:
    if type(scenario) is not Scenario:
        raise TypeError("scenario must be a canonical fixture enum")
    payload = {
        "fixture": "fake_smartbi_cli.v1",
        "scenario": scenario.value,
        "business_date": business_date,
        "count": count,
    }
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _row(institution: str, business_date: str, gb_only: bool = False) -> tuple[str, ...]:
    institution_name = "合成机构·仅离线" if gb_only else "Synthetic Institution"
    return (
        f"{business_date.replace('-', '/')} 00:46",
        "202608012158****0000",
        "2030000000000000000000000001",
        "378**091",
        institution,
        institution_name,
        "1017.00",
        "Synthetic Card Payment",
        "1000**66",
        "MC/VISA POS",
        "103000000000",
        "SYNTHETIC-STANDARD",
        "M0001",
        "SYNTHETIC MERCHANT",
        "消费",
        "Visa",
        "PHP",
        "4682.88",
        "成功",
        "******",
        "41**96",
        "411111******1111",
        "1000以上",
        "0.00",
        "non 3DS",
        "0",
        "",
        "ACCEPTED",
        "",
    )


def _write_csv(path: Path, institution: str, business_date: str, scenario: Scenario) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = COLUMNS if scenario is not Scenario.SCHEMA_DRIFT else (*COLUMNS[:-1], "漂移列")
    encoding = (
        "gb18030"
        if scenario is Scenario.GB18030_ONLY
        else "utf-8-sig"
        if scenario is Scenario.UTF8_BOM
        else "utf-8"
    )
    with path.open("w", encoding=encoding, newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        if scenario is not Scenario.ZERO_ROWS:
            writer.writerow(_row(institution, business_date, scenario is Scenario.GB18030_ONLY))
        if scenario is Scenario.MALFORMED_CSV:
            stream.write('"unterminated')
    if scenario is Scenario.TRUNCATED_CSV:
        with path.open("ab") as stream:
            stream.write(b'"truncated')
    return 0 if scenario is Scenario.ZERO_ROWS else 1


def _result(output: Path, rows: int, scenario: Scenario) -> bytes:
    if scenario is Scenario.MALFORMED_RESULT_JSON:
        return b'{"status":'
    total = rows + 1 if scenario is Scenario.ROW_COUNT_MISMATCH else rows
    payload = {
        "ok": True,
        "data": {"outputPath": str(output), "rowCount": rows},
        "meta": {"totalRows": total},
    }
    if scenario is Scenario.EXPIRED_TOOL:
        payload["tool"] = {"expiresAt": "2020-01-01T00:00:00Z"}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def main() -> int:
    if sys.argv[1:] == ["--version"]:
        print("future-synthetic-2099.1")
        return 0
    output, institution, business_date, counter, audit, child_pids, scenario = _parse(sys.argv[1:])
    _validate_profile()
    _claim_launch(counter, output)
    _increment_counter(counter, audit, scenario, business_date)
    if scenario is Scenario.DELAYED_TIMEOUT:
        time.sleep(5)
    if scenario is Scenario.SLOW_VALID:
        time.sleep(2)
    if scenario is Scenario.CHILD_PROCESS:
        if child_pids is None:
            _die("FAKE_CONTRACT_REJECTED")
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        with child_pids.open("a", encoding="ascii", newline="\n") as stream:
            stream.write(f"{child.pid}\n")
            stream.flush()
            os.fsync(stream.fileno())
        time.sleep(30)
    if scenario is Scenario.AUTHENTICATION_FAILURE:
        print("authentication failed", file=sys.stderr)
        return 7
    rows = _write_csv(output, institution, business_date, scenario)
    if scenario is Scenario.NONZERO_AFTER_WRITE:
        print("source unavailable", file=sys.stderr)
        return 8
    if scenario is Scenario.CONTAMINATED_DIAGNOSTICS:
        print("p" + "assword=DO-NOT-LEAK C:\\private\\profile", file=sys.stderr)
        return 9
    sys.stdout.buffer.write(_result(output, rows, scenario))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
