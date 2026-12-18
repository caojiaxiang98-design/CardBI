"""Keep plan evidence coupled to the full production candidate selection."""

from pathlib import Path
import re

from cardbi.p0.repository import P0_NEXT_UNIT_SQL


def test_plan_query_is_the_full_production_candidate_selection() -> None:
    source = (
        Path(__file__).resolve().parents[3]
        / "migrations/versions/20261008_08_p0_campaign_evidence.py"
    ).read_text(encoding="utf-8")
    candidate = re.search(
        r"SELECT ordinal,source_resource_id,institution_id,business_date\s+"
        r"INTO v_ordinal,v_source_resource,v_institution,v_business_date\s+"
        r"FROM p0_campaign_unit\s+WHERE .*?ORDER BY ordinal LIMIT 1;",
        source,
        flags=re.DOTALL,
    )
    assert candidate is not None
    sql = re.sub(r"\s+INTO .*?\s+FROM", " FROM", candidate[0], flags=re.DOTALL)
    sql = sql.rstrip(";").replace("p_campaign", ":campaign")
    assert re.sub(r"\s+", " ", sql).strip() == P0_NEXT_UNIT_SQL
