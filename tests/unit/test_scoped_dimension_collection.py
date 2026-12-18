"""Dimension views use an explicit key scope and an observation date."""
import importlib.util
from pathlib import Path
import sys


def load_collector(monkeypatch):
    monkeypatch.syspath_prepend("ops/local-validation")
    spec = importlib.util.spec_from_file_location(
        "scoped_collector", "ops/local-validation/collect-source-facts.py"
    )
    collector = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(collector)
    return collector


def test_mcc_observation_date_is_not_a_source_parameter(monkeypatch, tmp_path, capsys):
    collector = load_collector(monkeypatch)
    calls = []

    def count(args, timeout, **kwargs):
        calls.append(args)
        return '{"ok":true,"data":{"totalRows":0}}'

    monkeypatch.setattr(collector, "EVIDENCE", tmp_path)
    monkeypatch.setattr(collector, "run", count)
    monkeypatch.setattr(sys, "argv", ["collector", "mcc", "2026-11-18", "--mcc-id", "9880"])

    assert collector.main() == 0
    assert len(calls) == 1
    assert "行业MCC内码=9880" in calls[0]
    source_params = [calls[0][i + 1] for i, arg in enumerate(calls[0]) if arg == '--param']
    assert not any("2026-11-18" in value for value in source_params)
    assert '"status": "no_records"' in capsys.readouterr().out


def test_mcc_preview_and_export_must_agree_without_total(monkeypatch, tmp_path, capsys):
    collector = load_collector(monkeypatch)
    calls = []

    def run(args, timeout, **kwargs):
        calls.append(args)
        target = args[args.index("--output") + 1]
        code = "5999" if "query" in args else "5732"
        Path(target).write_text(
            f"行业MCC内码,行业类别,行业类别名称,通道族\n9880,{code},类别,卡\n",
            encoding="utf-8",
        )
        return '{"ok":true,"data":{"rowCount":1}}'

    monkeypatch.setattr(collector, "EVIDENCE", tmp_path)
    monkeypatch.setattr(collector, "run", run)
    monkeypatch.setattr(sys, "argv", ["collector", "mcc", "2026-11-18", "--mcc-id", "9880"])

    assert collector.main() == 1
    assert len(calls) == 2
    assert "Dimension preview and export differ" in capsys.readouterr().out
