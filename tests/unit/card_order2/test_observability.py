from datetime import date

import pytest

from cardbi.observability.safe_events import (
    CardOrder2Event,
    EventStage,
    InstitutionAlias,
    SourceAlias,
)


def test_card_order_event_contains_only_safe_aggregate_fields() -> None:
    event = CardOrder2Event(
        run_id="01K5N7PYN6H0W7M4G3N9C3D2AA",
        source_alias=SourceAlias("source.card-order-2"),
        institution_alias=InstitutionAlias("institution.synthetic-a"),
        business_date=date(2026, 8, 1),
        stage=EventStage.CARD_ORDER2_CLASSIFIED,
        duration_ms=12,
        accepted_count=2,
        duplicate_count=1,
        conflict_count=0,
        quarantined_count=0,
    )
    assert event.as_dict() == {
        "run_id": "01K5N7PYN6H0W7M4G3N9C3D2AA",
        "source_alias": "source.card-order-2",
        "institution_alias": "institution.synthetic-a",
        "business_date": "2026-08-01",
        "stage": "card_order2_classified",
        "duration_ms": 12,
        "accepted_count": 2,
        "duplicate_count": 1,
        "conflict_count": 0,
        "quarantined_count": 0,
    }


def test_card_order_event_rejects_string_stage_even_when_value_matches() -> None:
    with pytest.raises(TypeError, match="stage must be an EventStage"):
        CardOrder2Event(
            run_id="01K5N7PYN6H0W7M4G3N9C3D2AA",
            source_alias=SourceAlias("source.card-order-2"),
            institution_alias=InstitutionAlias("institution.synthetic-a"),
            business_date=date(2026, 8, 1),
            stage="card_order2_classified",  # type: ignore[arg-type]
            duration_ms=1,
            accepted_count=1,
            duplicate_count=0,
            conflict_count=0,
            quarantined_count=0,
        )
