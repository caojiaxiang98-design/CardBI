"""Synthetic fixed-input invariants. Execution is deferred by user instruction."""

from dataclasses import replace
from datetime import UTC, date, datetime
import hashlib
import json
import subprocess
import sys
from typing import cast

import pytest
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from cardbi.contracts.report_facts import FixedInputBundle, FixedInputRow, InputEvidence
from cardbi.contracts.report_input import SnapshotContractError
from tests.helpers.report_snapshots import digest, manifest, persisted_record, selection
from cardbi.warehouse.inputs import validate_fixed_inputs


def framed_identity(candidate: str, content: str) -> str:
    result = hashlib.sha256()
    for part in ("cardbi.card-order2.row-version.v1", candidate, content):
        value = part.encode("utf-8")
        result.update(len(value).to_bytes(8, "big"))
        result.update(value)
    return result.hexdigest()


def record(label: str = "one", **changes: object):
    base = persisted_record()
    key, content = digest("key:" + label), digest("content:" + label)
    base = replace(
        base,
        candidate_key_digest=key,
        canonical_digest=content,
        row_version_id=framed_identity(key, content),
        transaction_time_source_text="2020/1/1 08:46",
        transaction_time_utc=datetime(2020, 1, 1, 0, 46, tzinfo=UTC),
        payment_channel_id="1,017.00",
        owning_channel_id="00042",
        payment_type_id="00066",
        merchant_id="",
        merchant_name="Synthetic same name",
        bin6="004321",
        masked_card_group="004321******4321",
        three_ds_fee_tag="non 3DS",
        payment_response_code="00",
    )
    return replace(base, **changes)


def accepted_digest(records) -> str:
    return hashlib.sha256(
        json.dumps(
            sorted(item.canonical_digest for item in records),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def member_digest(input_id: str, records) -> str:
    return hashlib.sha256(
        json.dumps(
            {
                "domain": "cardbi.report-members.v1",
                "input_version_id": input_id,
                "row_version_ids": sorted(item.row_version_id for item in records),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def bundle(groups=None) -> FixedInputBundle:
    groups = ((selection(1), (record(),)),) if groups is None else groups
    selected, evidence, rows = [], [], []
    for chosen, records in groups:
        chosen = replace(chosen, accepted_content_sha256=accepted_digest(records))
        selected.append(chosen)
        committed = datetime(2020, 1, 2, tzinfo=UTC)
        evidence.append(
            InputEvidence(
                chosen,
                committed,
                len(records),
                len(records),
                len(records),
                0,
                0,
                0,
                member_digest(chosen.input_version_id, records),
                True,
            )
        )
        rows.extend(
            FixedInputRow(
                item,
                chosen,
                1,
                datetime(2020, 1, 1, 12, tzinfo=UTC),
                committed,
            )
            for item in records
        )
    return FixedInputBundle(manifest(tuple(selected)), tuple(evidence), tuple(rows))


def test_fixed_complete_and_zero_row_inputs_are_distinct_from_missing_evidence():
    validate_fixed_inputs(bundle())
    empty = bundle(((selection(1), ()),))
    validate_fixed_inputs(empty)
    assert empty.evidence[0].accepted_count == 0
    with pytest.raises(SnapshotContractError, match="INPUT_MISMATCH"):
        replace(empty, evidence=())


@pytest.mark.parametrize("tamper", ("members", "accepted", "identity"))
def test_missing_or_tampered_member_is_rejected(tamper):
    fixed = bundle()
    with pytest.raises(SnapshotContractError):
        if tamper == "members":
            fixed = replace(fixed, rows=())
        elif tamper == "accepted":
            chosen = replace(fixed.rows[0].selection, accepted_content_sha256=digest("wrong"))
            fixed = replace(
                fixed,
                manifest=manifest((chosen,)),
                evidence=(replace(fixed.evidence[0], selection=chosen),),
                rows=(replace(fixed.rows[0], selection=chosen),),
            )
        else:
            fixed = replace(
                fixed,
                rows=(
                    replace(
                        fixed.rows[0],
                        record=replace(
                            fixed.rows[0].record,
                            row_version_id=digest("wrong identity"),
                        ),
                    ),
                ),
            )
        validate_fixed_inputs(fixed)


def test_member_receipt_digest_is_verified():
    fixed = bundle()
    fixed = replace(fixed, evidence=(replace(fixed.evidence[0], member_sha256=digest("wrong")),))
    with pytest.raises(SnapshotContractError, match="MEMBER_MISMATCH"):
        validate_fixed_inputs(fixed)


def test_original_provenance_cannot_postdate_selected_commit():
    fixed = bundle()
    fixed = replace(
        fixed,
        rows=(
            replace(
                fixed.rows[0],
                committed_at_utc=datetime(2020, 1, 3, tzinfo=UTC),
            ),
        ),
    )
    with pytest.raises(SnapshotContractError, match="INVALID_TIME"):
        validate_fixed_inputs(fixed)


def test_incomplete_extraction_is_rejected_before_dwd():
    fixed = bundle()
    fixed = replace(
        fixed,
        evidence=(
            replace(
                fixed.evidence[0],
                raw_count=2,
                complete=False,
            ),
        ),
    )
    with pytest.raises(SnapshotContractError, match="COVERAGE_INCOMPLETE"):
        validate_fixed_inputs(fixed)


def test_same_candidate_different_versions_across_dates_is_rejected():
    first = record()
    content = digest("changed content")
    second = replace(
        first,
        canonical_digest=content,
        row_version_id=framed_identity(first.candidate_key_digest, content),
    )
    fixed = bundle(((selection(1), (first,)), (selection(2), (second,))))
    with pytest.raises(SnapshotContractError, match="CONFLICTING_VERSION"):
        validate_fixed_inputs(fixed)


def test_same_version_multiple_members_preserves_lineage():
    first = record()
    fixed = bundle(((selection(1), (first,)), (selection(2), (first,))))
    validate_fixed_inputs(fixed)
    assert len(fixed.rows) == 2
    assert {row.selection.batch_identity.business_date for row in fixed.rows} == {
        date(2020, 1, 1),
        date(2020, 1, 2),
    }
    assert {row.record.first_observed_run_id for row in fixed.rows} == {selection(1).run_id}


def test_same_version_with_different_payload_is_rejected():
    first = record()
    fixed = bundle(
        ((selection(1), (first,)), (selection(2), (replace(first, amount_text="9.00"),)))
    )
    with pytest.raises(SnapshotContractError, match="CONFLICTING_VERSION"):
        validate_fixed_inputs(fixed)


def test_empty_candidate_is_not_promoted_to_fact():
    fixed = bundle()
    with pytest.raises(SnapshotContractError):
        fixed = replace(
            fixed,
            rows=(
                replace(
                    fixed.rows[0],
                    record=replace(
                        fixed.rows[0].record,
                        candidate_key_digest="",
                    ),
                ),
            ),
        )
        validate_fixed_inputs(fixed)


def test_fresh_import_does_not_load_source_execution_or_credentials():
    # This subprocess is a FUTURE test; it is not executed during implementation.
    source = """
import importlib.abc, sys
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if (fullname.startswith(('cardbi.connector.smartbi', 'cardbi.p0'))
                or fullname in ('cardbi.security.credentials', 'cardbi.operations.p0_validate')):
            raise AssertionError('forbidden execution dependency')
sys.meta_path.insert(0, Guard())
import cardbi.warehouse.inputs
import cardbi.warehouse.dwd
import cardbi.warehouse.input_repository
assert not any(name.startswith(('cardbi.connector.smartbi', 'cardbi.p0')) for name in sys.modules)
"""
    outcome = subprocess.run([sys.executable, "-c", source], capture_output=True, check=False)
    assert outcome.returncode == 0, "warehouse import violated dependency isolation"


def test_reader_failure_contains_no_driver_exception_chain():
    from cardbi.warehouse.input_repository import MySqlFixedInputReader

    class UnavailableEngine:
        def connect(self):
            raise SQLAlchemyError("synthetic sensitive connection detail")

    reader = MySqlFixedInputReader(cast(Engine, UnavailableEngine()))
    with pytest.raises(SnapshotContractError) as caught:
        reader.read(bundle().manifest)
    assert caught.value.code == "SOURCE_UNAVAILABLE"
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "sensitive" not in repr(caught.value)
