"""Deferred scanner tests; all sensitive examples are synthetic and assembled."""

import json
from pathlib import Path

import pytest

from cardbi.security.evidence_scan import main, scan_paths, scan_text


@pytest.mark.parametrize(
    "text,rule",
    [
        ("pass" + "word = 'synthetic-secret'", "credential"),
        ("mysql+pymysql" + "://synthetic:fake@example.invalid/db", "dsn"),
        ("C:/" + "Users/synthetic/private.txt", "personal_path"),
        ("/" + "home/synthetic/private", "personal_path"),
        ("smart" + "biaic query --id synthetic", "source_command"),
        ("smart" + "biaic businessView query --id synthetic", "source_command"),
        ('["smart' + 'biaic","businessView","query","--id","synthetic"]', "source_command"),
        ('{"path":"C:\\\\Users\\\\synthetic\\\\private.txt"}', "personal_path"),
        ("authorization" + "_code: synthetic123", "authorization_data"),
        ("卡" + "号: " + "411111" + "1111111111", "full_pan"),
        ("411111" + "1111111111", "full_pan"),
        ("交易" + "时间," + "系统" + "流水号,机构编号,交易金额,交易状态", "source_rows"),
    ],
)
def test_sensitive_evidence_returns_rule_ids_only(text, rule):
    findings = scan_text(text)
    assert rule in findings
    assert all(isinstance(count, int) and count > 0 for count in findings.values())
    assert text not in json.dumps(findings)


def test_approved_masked_synthetic_fixture_and_business_ids():
    assert scan_text("synthetic 411111******1111 institution 101590000109") == {}
    assert scan_text("raw_count=14052 input_identity=" + "a" * 64) == {}


@pytest.mark.parametrize(
    "source",
    [
        "pass" + "word=settings.pass" + "word",
        "pass" + "word: str = field(repr=False)",
        "sec" + "ret=SmartBiSecret.from_env()",
    ],
)
def test_python_code_references_are_not_credentials(tmp_path, source):
    target = tmp_path / "source.py"
    target.write_text(source, encoding="utf-8")
    assert scan_paths((target,)).findings == {}


def test_python_environment_key_constant_is_not_a_credential(tmp_path):
    target = tmp_path / "source.py"
    target.write_text('_PASSWORD = "CARDBI_SMARTBI_PASSWORD"', encoding="utf-8")
    assert scan_paths((target,)).findings == {}


@pytest.mark.parametrize(
    "text",
    [
        "CARDBI_PASSWORD=SET_FROM_APPROVED_SECRET_STORE",
        "CARDBI_PASSWORD=GENERATE_A_32_CHARACTER_URL_SAFE_PASSWORD",
        "CARDBI_PASSWORD=SET_IN_MANAGED_NODE_ENVIRONMENT",
        "CARDBI_PASSWORD=GENERATE_A_32_TO_128_CHARACTER_URL_SAFE_PASSWORD",
        "CARDBI_PASSWORD=GENERATE_A_DIFFERENT_32_TO_128_CHARACTER_URL_SAFE_PASSWORD",
        "CARDBI_PASSWORD=GENERATE_A_DIFFERENT_32_TO_128_CHARACTER_URL_SAFE_SECRET",
        "CARDBI_PASSWORD=SET_FROM_A_DIFFERENT_APPROVED_SECRET",
        "CARDBI_PASSWORD=",
    ],
)
def test_approved_env_placeholders_are_not_credentials(text):
    assert scan_text(text) == {}


def test_empty_env_credential_does_not_consume_the_next_line():
    assert scan_text("CARDBI_PASSWORD=\nCARDBI_USERNAME=cardbi") == {}


@pytest.mark.parametrize(
    "text",
    [
        "pass" + 'word="Actual-Literal-Value-91!"',
        "CARDBI_PASS" + "WORD=Actual-Bare-Value-91!",
        '{"sec' + 'ret":"Actual-Literal-Value-91!"}',
    ],
)
def test_literal_credentials_still_fail_closed(text):
    assert scan_text(text) == {"credential": 1}


@pytest.mark.parametrize(
    "source",
    [
        'credentials = {"p' + 'assword": "Actual-Literal-Value-91!"}',
        "# p" + 'assword="Actual-Literal-Value-91!"',
        "p" + 'assword = "Actual-" + "Literal-Value-91!"',
        "def connect(p" + 'assword="Actual-Literal-Value-91!"): pass',
    ],
)
def test_python_literal_credentials_fail_closed(tmp_path, source):
    target = tmp_path / "source.py"
    target.write_text(source, encoding="utf-8")
    assert scan_paths((target,)).findings == {"credential": 1}


@pytest.mark.parametrize(
    "source",
    [
        "p" + "assword = 938271645",
        'value = "Actual-Literal-Value-91!"\np' + "assword = value",
        'value = "Actual-Literal-Value-91!"\np' + "assword = value\nvalue = None",
        "def first():\n"
        + '    value = "Actual-Literal-Value-91!"\n    p'
        + "assword = value\n"
        + "def second():\n"
        + '    value = "Another-Literal-Value-92!"\n    p'
        + "assword = value",
    ],
)
def test_python_non_string_and_indirect_literal_credentials_fail_closed(tmp_path, source):
    target = tmp_path / "source.py"
    target.write_text(source, encoding="utf-8")
    expected = 2 if "def second" in source else 1
    assert scan_paths((target,)).findings == {"credential": expected}


def test_python_indirect_credential_uses_lexical_scope(tmp_path):
    target = tmp_path / "source.py"
    target.write_text(
        'value = "Actual-Literal-Value-91!"\n'
        "def first():\n"
        "    value = None\n"
        "def second():\n"
        "    p" + "assword = value\n",
        encoding="utf-8",
    )
    assert scan_paths((target,)).findings == {"credential": 1}


def test_python_indirect_credential_does_not_cross_function_scopes(tmp_path):
    target = tmp_path / "source.py"
    target.write_text(
        "def first():\n"
        '    value = "Actual-Literal-Value-91!"\n'
        "def second(value):\n"
        "    p" + "assword = value\n",
        encoding="utf-8",
    )
    assert scan_paths((target,)).findings == {}


@pytest.mark.parametrize(
    "text",
    [
        '{"p' + 'assword":\n  "Actual-Literal-Value-91!"}',
        "p" + 'assword:\n  "Actual-Literal-Value-91!"',
        "p" + "assword:\n  Actual-Literal-Value-91!",
        "p" + "assword: |\n  Actual-Literal-Value-91!",
        '{"p' + 'assword":\n  938271645}',
    ],
)
def test_multiline_structured_credentials_fail_closed(text):
    assert scan_text(text) == {"credential": 1}


@pytest.mark.parametrize(
    "text",
    [
        "p" + "assword: |2\n  Actual-Literal-Value-91!",
        "p" + "assword: |-2\n\n  Actual-Literal-Value-91!",
        "p" + "assword: |\n  # explanatory text\n  Actual-Literal-Value-91!",
        "p" + "assword:\n  # configured by deployment\n  Actual-Literal-Value-91!",
    ],
)
def test_multiline_structured_credentials_with_yaml_indicators_and_gaps_fail_closed(text):
    assert scan_text(text) == {"credential": 1}


def test_prefix_shaped_credential_is_not_an_approved_placeholder():
    for value in (
        "synthetic-but-could-be-real",
        "SET_real-credential",
        "GENERATE_real-credential",
        '"{not-a-reference"',
    ):
        assert scan_text("p" + f"assword={value}") == {"credential": 1}


@pytest.mark.parametrize(
    "source",
    [
        "p" + 'assword = field(default="Actual-Literal-Value-91!")',
        "p" + 'assword = os.getenv("KEY", "Actual-Literal-Value-91!")',
        "def build(): return SmartBiSec" + 'ret("user", "Actual-Literal-Value-91!", "url")',
        'credentials = {"pa' + 'ss" + "word": "Actual-Literal-Value-91!"}',
    ],
)
def test_python_credential_construction_fails_closed(tmp_path, source):
    target = tmp_path / "source.py"
    target.write_text(source, encoding="utf-8")
    assert scan_paths((target,)).findings == {"credential": 1}


def test_authorization_csv_value_is_detected_but_python_field_inventory_is_clean(tmp_path):
    assert scan_text("authorization" + "_code,ABC123") == {"authorization_data": 1}
    inventory = tmp_path / "inventory.py"
    inventory.write_text('fields = ["a' + 'uthorization_code", "raw_values"]', encoding="utf-8")
    assert scan_paths((inventory,)).findings == {}


def test_python_authorization_mapping_fails_closed(tmp_path):
    target = tmp_path / "mapping.py"
    target.write_text('record = {"raw_authorization' + '_code": "ABC123"}', encoding="utf-8")
    assert scan_paths((target,)).findings == {"authorization_data": 1}


@pytest.mark.parametrize(
    "source",
    [
        "authorization" + '_code = "ABC123"',
        "publish(authorization" + '_code="ABC123")',
        "def publish(authorization" + '_code="ABC123"): pass',
    ],
)
def test_python_authorization_values_fail_closed(tmp_path, source):
    target = tmp_path / "authorization.py"
    target.write_text(source, encoding="utf-8")
    assert scan_paths((target,)).findings == {"authorization_data": 1}


@pytest.mark.parametrize(
    "source",
    [
        "raw_authorization" + '_code = field(default="ABC123")',
        "source_authorization" + '_code = os.getenv("KEY", "ABC123")',
        "# authorization" + "_code=ABC123",
    ],
)
def test_wrapped_or_commented_python_authorization_values_fail_closed(tmp_path, source):
    target = tmp_path / "authorization.py"
    target.write_text(source, encoding="utf-8")
    assert scan_paths((target,)).findings == {"authorization_data": 1}


def test_binary_and_non_utf8_fail_closed(tmp_path):
    binary = tmp_path / "synthetic.bin"
    binary.write_bytes(b"\x00\xff")
    assert scan_paths((binary,)).findings == {"unscannable": 1}
    binary.write_bytes(b"\xff")
    assert scan_paths((binary,)).findings == {"unscannable": 1}


def test_known_text_artifacts_are_scanned_instead_of_rejected(tmp_path):
    files = (
        tmp_path / "script.py.mako",
        tmp_path / "COMPLETE",
        tmp_path / "data.csv.sha256",
    )
    for target in files:
        target.write_text("approved text artifact", encoding="utf-8")
    result = scan_paths(files)
    assert result.files_scanned == 3
    assert result.findings == {}


@pytest.mark.parametrize(
    "name,content",
    [
        ("synthetic.pdf", b"%PDF-1.7 synthetic ascii"),
        ("synthetic.zip", b"PK\x03\x04synthetic ascii"),
        ("synthetic.docx", b"synthetic utf8"),
        ("synthetic.png", b"synthetic utf8"),
    ],
)
def test_packaged_or_binary_document_types_are_never_treated_as_clean(tmp_path, name, content):
    target = tmp_path / name
    target.write_bytes(content)
    assert scan_paths((target,)).findings == {"unscannable_container": 1}


@pytest.mark.parametrize("content", [b"%PDF-1.7 ascii", b"PK\x03\x04ascii"])
def test_container_magic_fails_closed_even_with_text_extension(tmp_path, content):
    target = tmp_path / "renamed.txt"
    target.write_bytes(content)
    assert scan_paths((target,)).findings == {"unscannable_container": 1}


def test_link_is_not_followed_or_target_exposed(tmp_path):
    target = tmp_path / "private.txt"
    target.write_text("safe", encoding="utf-8")
    link = tmp_path / "linked.txt"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("link creation unavailable")
    result = scan_paths((link,))
    assert result.findings == {"unsafe_path": 1}
    assert "private" not in result.to_json()


def test_windows_reparse_bit_rejected(monkeypatch, tmp_path):
    target = tmp_path / "evidence.txt"
    target.write_text("safe", encoding="utf-8")
    import cardbi.security.evidence_scan as scanner

    monkeypatch.setattr(scanner, "is_windows_reparse_point", lambda details: True)
    assert scan_paths((target,)).findings == {"unsafe_path": 1}


def test_read_failure_is_redacted(monkeypatch, tmp_path):
    target = tmp_path / "evidence.txt"
    target.write_text("safe", encoding="utf-8")

    def fail(self):
        raise OSError("synthetic sensitive path")

    monkeypatch.setattr(Path, "read_bytes", fail)
    result = scan_paths((target,))
    assert result.findings == {"unscannable": 1}
    assert "synthetic" not in result.to_json()


def test_scanner_cli_redacts_paths_and_rejects_extra_args(tmp_path, capsys):
    target = tmp_path / "synthetic.txt"
    target.write_text("pass" + "word=synthetic", encoding="utf-8")
    assert main(["--evidence-root", str(tmp_path)]) == 40
    output = capsys.readouterr()
    assert output.err == ""
    payload = json.loads(output.out)
    assert set(payload) == {"schema_version", "event", "files_scanned", "findings", "clean"}
    assert str(target) not in output.out
    assert main(["--evidence-root", str(tmp_path), "--extra"]) == 10
