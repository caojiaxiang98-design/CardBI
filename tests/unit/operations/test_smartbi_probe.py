import json

from cardbi.operations.smartbi_probe import main
from cardbi.connector.smartbi.probe import SmartBiProbeSummary


ARGS = [
    "--source-alias",
    "card_order2.v1",
    "--institution",
    "synthetic-inst",
    "--business-date",
    "2026-09-23",
    "--account-reference",
    "synthetic-account",
    "--mode",
    "personal-nonformal",
    "--limit",
    "1",
]


def test_operation_prints_only_canonical_summary_once(capsys):
    calls = []
    summary = SmartBiProbeSummary("validated", 1, 99, "valid", "utf-8", "a" * 64, "b" * 64, None)

    class Probe:
        def probe(self, request, *, limit):
            calls.append((request, limit))
            return summary

    assert main(ARGS, probe_factory=lambda account: Probe()) == 0
    assert capsys.readouterr().out == summary.canonical_json() + "\n"
    assert len(calls) == 1
    assert calls[0][1] == 1


def test_probe_operation_failure_and_interrupt_hide_exception(capsys):
    for exception, expected in [(RuntimeError("synthetic-private"), 30), (KeyboardInterrupt(), 50)]:

        def fail(_account):
            raise exception

        assert main(ARGS, probe_factory=fail) == expected
        assert "synthetic-private" not in capsys.readouterr().out


def test_invalid_probe_args_never_construct_dependencies(capsys) -> None:
    code = main(
        ["--mode", "managed-service"],
        probe_factory=lambda *_: (_ for _ in ()).throw(AssertionError()),
    )
    assert code != 0
    assert (
        json.loads(capsys.readouterr().out)["safe_error_code"] == "SMARTBI_PROBE_ARGUMENT_INVALID"
    )
