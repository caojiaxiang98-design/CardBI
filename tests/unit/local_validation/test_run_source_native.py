"""Fresh contained Python child emits actual native file shape; never invokes SmartBI."""

from datetime import UTC, datetime
import os

import pytest

from cardbi.local_validation.dashboard.local_runs import source
from cardbi.local_validation.source import PersonalLocalSourceRunner as NativeRunner
from tests.unit.local_validation.test_source import setup, protected_facts
from tests.unit.local_validation.test_storage import abundant_space

pytestmark = pytest.mark.skipif(os.name != "nt", reason="contained native Windows source fixture")


def test_new_file_shape_without_total_flows_through_containment_and_observed_adapter(tmp_path, monkeypatch):
    _, original, _, _, child, store, settings = setup(tmp_path)
    from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMNS, CARD_ORDER2_COLUMN_INDEX
    row = [""] * len(CARD_ORDER2_COLUMNS)
    for name, value in {"交易时间": "2026-09-01 12:30:45", "系统流水号": "synthetic-new-row",
        "机构编号": "100570000001", "商户币种": "PHP", "交易金额": "12.34",
        "交易状态": "成功", "3DS费用": "0", "交易类型": "消费"}.items():
        row[CARD_ORDER2_COLUMN_INDEX[name]] = value
    child.script.write_text(
        "import csv,json,pathlib,sys\n"
        "args=sys.argv[5:]\n"
        "counter=pathlib.Path(sys.argv[2]);counter.write_text('1')\n"
        "output=pathlib.Path(args[args.index('--output')+1])\n"
        f"columns={CARD_ORDER2_COLUMNS!r}\n"
        f"row={row!r}\n"
        "with output.open('w',encoding='utf-8-sig',newline='') as f:\n"
        " w=csv.writer(f);w.writerow(columns);w.writerow(row)\n"
        "print(json.dumps({'ok':True,'data':{'path':str(output),'size':output.stat().st_size,"
        "'rowCount':1,'columns':columns,'format':'csv'},'meta':{'resId':args[args.index('--id')+1]}}))\n",
        encoding="utf-8")

    class Repo:
        reservations = 0
        events = []

        def reserve_launch(self, attempt_id, owner):
            self.reservations += 1
            assert self.reservations == 1
            return {"reserved_at_utc": datetime.now(UTC)}

        def event(self, attempt_id, owner, action):
            self.events.append(action)

    def runner(settings, repository, **callbacks):
        return NativeRunner(settings, repository, process_supervisor=child, artifact_store=store,
            acl_reader=protected_facts, free_bytes=abundant_space, **callbacks)

    monkeypatch.setattr(source, "PersonalLocalSourceRunner", runner)
    monkeypatch.setattr(source, "profile_generation", lambda settings: original.reuse_key.binding_generation)
    run = {"run_id": "a" * 32, "actor_ref": original.confirmed_by,
           "created_at_utc": datetime.now(UTC), "owner": "synthetic-owner", "fence": 1}
    unit = {"attempt_id": "b" * 32, "institution_id": "100570000001",
            "business_date": "2026-09-01", "ordinal": 0}
    repository = Repo()
    observed = source.collect_unit(settings, repository, run, unit,
                                  lease_valid=lambda: True, cancellation_requested=lambda: False)
    assert repository.reservations == 1
    assert repository.events == ["contained", "resumed", "cleanup"]
    assert child.counter.read_text() == "1"
    assert observed.returned_rows == observed.classification.accepted_count == 1
    assert observed.classification.accepted_records[0].time_precision.value == "second"
    assert not (settings.evidence_root / unit["attempt_id"] / "receipt.json").exists()
