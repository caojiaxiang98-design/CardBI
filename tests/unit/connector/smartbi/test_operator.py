from datetime import datetime, timezone

from pymysql.err import OperationalError as PyMySqlOperationalError
import pytest
from sqlalchemy.exc import OperationalError

from cardbi.connector.smartbi.ledger import UnitIdentity
from cardbi.connector.smartbi.operator import (
    ProcessAbsenceEvidence,
    ResolutionReason,
    SourceEffectResolutionOperator,
)
from cardbi.persistence.errors import SafePersistenceError


SYNTHETIC_CREDENTIAL = "pass" + "word=DO-NOT-LEAK C:\\private"


NOW = datetime(2026, 10, 7, tzinfo=timezone.utc)


def _evidence() -> ProcessAbsenceEvidence:
    return ProcessAbsenceEvidence(
        identity=UnitIdentity("card_order2.v1", "inst-001", NOW.date()),
        unit_id=1,
        attempt_id=2,
        source_effect_generation=1,
        operator_identity="ops.user@example.internal",
        evidence_reference="urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174000",
        evidence_sha256="a" * 64,
        observed_at_utc=NOW,
        reason=ResolutionReason.PROCESS_ABSENCE_VERIFIED,
    )


@pytest.mark.parametrize("offset_hours", [-25, 1])
def test_operator_rejects_stale_or_future_observation_before_database(
    offset_hours: int,
) -> None:
    evidence = _evidence()
    if offset_hours < 0:
        observed = datetime(2026, 10, 5, 23, tzinfo=timezone.utc)
    else:
        observed = datetime(2026, 10, 7, 1, tzinfo=timezone.utc)
    evidence = ProcessAbsenceEvidence(
        identity=evidence.identity,
        unit_id=evidence.unit_id,
        attempt_id=evidence.attempt_id,
        source_effect_generation=evidence.source_effect_generation,
        operator_identity=evidence.operator_identity,
        evidence_reference=evidence.evidence_reference,
        evidence_sha256=evidence.evidence_sha256,
        observed_at_utc=observed,
        reason=evidence.reason,
    )

    with pytest.raises(ValueError, match="accepted UTC window"):
        SourceEffectResolutionOperator(object()).record(evidence, NOW)  # type: ignore[arg-type]


def test_operator_translates_secret_bearing_database_failure() -> None:
    secret = SYNTHETIC_CREDENTIAL
    failure = OperationalError(
        "INSERT",
        {},
        PyMySqlOperationalError(2013, secret),
    )

    class FailingContext:
        def __enter__(self) -> object:
            raise failure

        def __exit__(self, *_args: object) -> None:
            return None

    class FailingEngine:
        def begin(self) -> FailingContext:
            return FailingContext()

        def connect(self) -> FailingContext:
            return FailingContext()

    with pytest.raises(SafePersistenceError) as caught:
        SourceEffectResolutionOperator(FailingEngine()).record(_evidence(), NOW)  # type: ignore[arg-type]

    assert secret not in repr(caught.value)
