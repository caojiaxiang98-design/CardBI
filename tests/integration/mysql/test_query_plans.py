"""MySQL 8.4 query-plan evidence for Round 1B operational lookups."""

from datetime import date, datetime, timedelta, timezone
import re

from sqlalchemy import Connection, Engine, event, text

from cardbi.connector.smartbi.ledger import (
    P0_START_ATTEMPT_CENSUS_SQL,
    AttemptIdentity,
    AttemptKind,
    UnitIdentity,
    _ExtractionLedgerRepository,
)
from cardbi.p0.contract import build_round3_manifest
from cardbi.p0.repository import (
    P0_ATTEMPT_CENSUS_SQL,
    P0_INPUT_LINEAGE_SQL,
    P0_NEXT_UNIT_SQL,
    P0_PACKAGE_CENSUS_SQL,
    P0CampaignRepository,
)
from cardbi.persistence import CommitDisposition, MySqlInputCommitRepository
from tests.integration.mysql.test_input_commit import _committable_command
from tests.integration.mysql.test_p0_current_authorization import (
    _continued_intent,
    _halt,
    _installed_test_procedure,
    _renewal,
)
from tests.integration.mysql.test_p0_campaign import (
    _attach_exact_source,
    _delete_p0_evidence,
    _insert_matching_round2_and_input_evidence,
    _record_initial_approval,
)
from tests.integration.mysql.p0_capability_fixtures import BINDING


def test_operational_queries_use_bounded_named_indexes(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    command = _committable_command(
        date(2026, 9, 1),
        run_id="query-plan-run",
        rows=tuple((f"plan-key-{index}", f"plan-content-{index}") for index in range(100)),
    )
    with mysql_engine.connect() as connection:
        result = MySqlInputCommitRepository(connection).commit(command)
        assert result.disposition is CommitDisposition.COMMITTED
        batch_id = connection.execute(
            text(
                "SELECT batch_id FROM ingestion_batch "
                "WHERE source_resource_id=:source AND institution_id=:institution "
                "AND business_date=:business_date"
            ),
            {
                "source": command.batch_identity.source_resource_id,
                "institution": command.batch_identity.institution_id,
                "business_date": command.batch_identity.business_date,
            },
        ).scalar_one()
        parameters = {
            "source": command.batch_identity.source_resource_id,
            "institution": command.batch_identity.institution_id,
            "business_date": command.batch_identity.business_date,
            "batch_id": batch_id,
            "candidate": bytes.fromhex(command.accepted_versions[0].candidate_key_digest),
            "input_id": bytes.fromhex(result.input_version_id or ""),
        }
        plans = {
            "batch": (
                "ingestion_batch_identity",
                _explain(
                    connection,
                    "SELECT batch_id FROM ingestion_batch "
                    "WHERE source_resource_id=:source AND institution_id=:institution "
                    "AND business_date=:business_date",
                    parameters,
                ),
            ),
            "current": (
                "PRIMARY",
                _explain(
                    connection,
                    "SELECT c.row_version_id, v.canonical_digest "
                    "FROM ods_card_order_current c JOIN ods_card_order_version v "
                    "ON v.row_version_id=c.row_version_id "
                    "WHERE c.candidate_key_digest=:candidate",
                    parameters,
                ),
            ),
            "membership": (
                "PRIMARY",
                _explain(
                    connection,
                    "SELECT row_version_id FROM input_version_member "
                    "WHERE input_version_id=:input_id",
                    parameters,
                ),
            ),
            "attempt": (
                "ingestion_attempt_identity",
                _explain(
                    connection,
                    "SELECT attempt_id, status FROM ingestion_attempt "
                    "WHERE batch_id=:batch_id ORDER BY run_id, attempt_number",
                    parameters,
                ),
            ),
            "checkpoint": (
                "ingestion_checkpoint_identity",
                _explain(
                    connection,
                    "SELECT confirmed_business_date FROM ingestion_checkpoint "
                    "WHERE source_resource_id=:source AND institution_id=:institution",
                    parameters,
                ),
            ),
        }

    for index_name, plan in plans.values():
        assert index_name in plan
        assert "actual time=" in plan or "Rows fetched before execution" in plan
    assert "Table scan on ods_card_order_version" not in plans["current"][1]


def _explain(connection: Connection, sql: str, parameters: dict[str, object]) -> str:
    json_plan = connection.execute(text(f"EXPLAIN FORMAT=JSON {sql}"), parameters).scalar_one()
    analyzed = connection.execute(text(f"EXPLAIN ANALYZE {sql}"), parameters).scalars()
    return f"{json_plan}\n" + "\n".join(str(value) for value in analyzed)


def test_smartbi_due_and_identity_lookups_use_bounded_indexes(
    mysql_admin_connection: Connection, migrated_schema: None
) -> None:
    mysql_admin_connection.execute(
        text(
            "INSERT INTO smartbi_extraction_unit "
            "(source_resource_id,institution_id,business_date,status,lease_expires_at_utc,"
            "fencing_token,created_at_utc,updated_at_utc) VALUES "
            "(:source,:institution,:business_date,'running',:expires,1,:created,:created)"
        ),
        [
            {
                "source": f"source-{index:04d}",
                "institution": f"institution-{index % 10}",
                "business_date": date(2026, 9, 23),
                "expires": "2026-09-23 01:00:00",
                "created": "2026-09-23 00:00:00",
            }
            for index in range(1000)
        ],
    )
    due = _explain(
        mysql_admin_connection,
        "SELECT unit_id FROM smartbi_extraction_unit "
        "WHERE status=:status AND lease_expires_at_utc <= :cutoff "
        "ORDER BY business_date, unit_id LIMIT 10",
        {"status": "running", "cutoff": "2026-09-23 01:30:00"},
    )
    identity = _explain(
        mysql_admin_connection,
        "SELECT unit_id FROM smartbi_extraction_unit "
        "WHERE source_resource_id=:source AND institution_id=:institution "
        "AND business_date=:business_date",
        {
            "source": "source-0500",
            "institution": "institution-0",
            "business_date": date(2026, 9, 23),
        },
    )

    assert "ix_smartbi_unit_due" in due
    assert "rows=10" in due
    assert "uq_smartbi_unit_identity" in identity
    assert "rows=1" in identity


def _exact_intent_fact_projection(routine: str, binding) -> tuple[str, dict[str, str]]:
    """Project the installed routine's actual exact-fact SQL for offline EXPLAIN setup."""
    exact_fact = re.search(
        r"SELECT COUNT\(\*\) INTO v_fact_count FROM p0_execution_intent i\s+"
        r"JOIN p0_campaign_unit u .*?i.source_limit IS NULL FOR SHARE;",
        routine,
        flags=re.DOTALL,
    )
    assert exact_fact is not None
    sql = exact_fact[0].rstrip(";").replace("INTO v_fact_count", "")
    binding_parameters = binding.mapping()
    for variable, bind in {
        "p_token": ":intent",
        "p_campaign": ":campaign",
        "p_manifest": ":manifest",
        "v_ordinal": ":ordinal",
        "p_cli_artifact": ":cli_artifact",
        "p_cli_version": ":cli_version",
        "p_created": ":created",
        **{"p_" + name: ":" + name for name in binding_parameters},
    }.items():
        sql = re.sub(r"\b" + variable + r"\b", bind, sql)
    return sql, binding_parameters


def test_p0_campaign_evidence_lookups_use_bounded_named_indexes(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    manifest = build_round3_manifest()
    repository = P0CampaignRepository(mysql_engine)
    repository.register(manifest)
    _record_initial_approval(repository, manifest)
    intent = repository.create_intent(
        manifest.campaign_id,
        manifest.manifest_sha256,
        cli_artifact_sha256="c" * 64,
        cli_version="1.0.0",
        managed_binding=BINDING,
    )
    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, package_id, input_version_id = (
            _insert_matching_round2_and_input_evidence(
                connection, manifest, source_run_id=intent.intent_token
            )
        )
        _seed_selective_p0_plan_volume(connection)
    assert input_version_id is not None
    assert package_id is not None
    _attach_exact_source(
        repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=source_unit_id,
        smartbi_attempt_id=source_attempt_id,
        smartbi_package_id=package_id,
    )
    repository.attach_input_evidence(
        manifest.campaign_id, 1, manifest.manifest_sha256, input_version_id.hex()
    )
    parameters = {
        "campaign": manifest.campaign_id,
        "source": manifest.units[0].batch_identity.source_resource_id,
        "institution": manifest.units[0].batch_identity.institution_id,
        "business_date": manifest.units[0].batch_identity.business_date,
        "unit": source_unit_id,
        "package": package_id,
        "attempt": source_attempt_id,
        "input": input_version_id.hex(),
        "ordinal": 1,
        "manifest": manifest.manifest_sha256,
    }
    try:
        with mysql_engine.connect() as connection:
            # Explain the installed procedure's actual candidate, removing only
            # procedural destinations and replacing its parameter with a bind.
            routine = _installed_test_procedure("evaluate_p0_execution_intent")
            candidate = re.search(
                r"SELECT ordinal,source_resource_id,institution_id,business_date\s+"
                r"INTO v_ordinal,v_source_resource,v_institution,v_business_date\s+"
                r"FROM p0_campaign_unit\s+WHERE .*?ORDER BY ordinal LIMIT 1;",
                routine,
                flags=re.DOTALL,
            )
            assert candidate is not None
            production_sql = re.sub(r"\s+INTO .*?\s+FROM", " FROM", candidate[0], flags=re.DOTALL)
            production_sql = production_sql.rstrip(";").replace("p_campaign", ":campaign")

            def normalize(sql: str) -> str:
                return re.sub(r"\s+", " ", sql).strip().lower()

            assert normalize(production_sql) == normalize(P0_NEXT_UNIT_SQL)
            current_census = re.search(
                r"SELECT COUNT\(\*\),MIN\(a.attempt_id\)\s+INTO v_attempts,v_attempt\s+"
                r"FROM smartbi_extraction_attempt a WHERE a.unit_id=v_source_unit FOR SHARE;",
                routine,
            )
            assert current_census is not None
            census_sql = re.sub(r"\s+INTO .*?\s+FROM", " FROM", current_census[0], flags=re.DOTALL)
            census_sql = census_sql.rstrip(";").replace("v_source_unit", ":unit")
            chain_routine = _installed_test_procedure("validate_p0_affected_chains")
            chain = re.search(
                r"SELECT COUNT\(\*\) INTO v_exact\s+FROM p0_campaign_unit u\s+"
                r"JOIN smartbi_extraction_unit s .*?a.source_effect_generation<=1 FOR SHARE;",
                chain_routine,
                flags=re.DOTALL,
            )
            assert chain is not None
            chain_sql = chain[0].rstrip(";").replace("INTO v_exact", "")
            for variable, bind in {
                "p_campaign": ":campaign",
                "p_manifest": ":manifest",
                "v_ordinal": ":ordinal",
                "v_unit": ":unit",
                "v_attempt": ":attempt",
                "v_intent": "UNHEX(:intent)",
            }.items():
                chain_sql = chain_sql.replace(variable, bind)
            input_chain = re.search(
                r"SELECT COUNT\(\*\) INTO v_exact FROM input_version iv\s+"
                r"JOIN ingestion_batch ib .*?LOWER\(HEX\(v_intent\)\) FOR SHARE;",
                chain_routine,
                flags=re.DOTALL,
            )
            assert input_chain is not None
            input_chain_sql = input_chain[0].rstrip(";").replace("INTO v_exact", "")
            for variable, bind in {
                "p_campaign": ":campaign",
                "v_ordinal": ":ordinal",
                "v_unit": ":unit",
                "v_attempt": ":attempt",
                "v_package": ":package",
                "v_input": "UNHEX(:input)",
                "v_intent": "UNHEX(:intent)",
            }.items():
                input_chain_sql = input_chain_sql.replace(variable, bind)
            parameters["intent"] = connection.exec_driver_sql(
                "SELECT LOWER(HEX(intent_token)) FROM p0_execution_intent WHERE ordinal=1"
            ).scalar_one()
            assert intent.managed_binding is not None
            exact_fact_sql, binding_parameters = _exact_intent_fact_projection(
                routine, intent.managed_binding
            )
            parameters.update(binding_parameters)
            parameters.update(
                connection.exec_driver_sql(
                    "SELECT LOWER(HEX(cli_artifact_sha256)) cli_artifact,cli_version,"
                    "created_at_utc created FROM p0_execution_intent WHERE ordinal=1"
                )
                .mappings()
                .one()
            )
            plans = {
                "next_unit": _explain(
                    connection,
                    production_sql,
                    parameters,
                ),
                "source_attempt": _explain(
                    connection,
                    P0_ATTEMPT_CENSUS_SQL,
                    parameters,
                ),
                "current_attempt_census": _explain(connection, census_sql, parameters),
                "start_attempt_allowance": _explain(
                    connection, P0_START_ATTEMPT_CENSUS_SQL, parameters
                ),
                "current_affected_chain": _explain(connection, chain_sql, parameters),
                "current_complete_input_chain": _explain(connection, input_chain_sql, parameters),
                "current_exact_intent_fact": _explain(connection, exact_fact_sql, parameters),
                "package": _explain(
                    connection,
                    P0_PACKAGE_CENSUS_SQL,
                    parameters,
                ),
                "input_lineage": _explain(
                    connection,
                    P0_INPUT_LINEAGE_SQL,
                    parameters,
                ),
            }
            # utf8mb4_0900_bin preserves case/leading-zero identity without
            # wrapping the indexed column in a cast or binary conversion.
            for campaign in (manifest.campaign_id.upper(), "0" + manifest.campaign_id):
                assert connection.execute(text(production_sql), {"campaign": campaign}).all() == []
    finally:
        with mysql_engine.begin() as connection:
            _delete_p0_evidence(connection)

    assert "ix_p0_campaign_unit_next" in plans["next_unit"]
    assert "ix_smartbi_attempt_unit_status" in plans["source_attempt"]
    assert "ix_smartbi_attempt_unit_status" in plans["current_attempt_census"]
    assert "uq_smartbi_attempt_unit_target" in plans["start_attempt_allowance"]
    assert "PRIMARY" in plans["current_affected_chain"]
    assert "PRIMARY" in plans["current_complete_input_chain"]
    assert "PRIMARY" in plans["current_exact_intent_fact"]
    assert "uq_smartbi_package_unit_attempt_target" in plans["package"]
    assert "PRIMARY" in plans["input_lineage"]
    assert '"access_type": "const"' in plans["input_lineage"]
    for plan in plans.values():
        assert "Table scan on p0_campaign_unit" not in plan
        assert "Table scan on smartbi_extraction_attempt" not in plan
        assert "Table scan on smartbi_package" not in plan
        assert "Table scan on ingestion_batch" not in plan
        assert _max_actual_milliseconds(plan) < 1000
        assert _max_actual_rows(plan) <= 2


def _max_actual_milliseconds(plan: str) -> float:
    values = [
        float(value) for value in re.findall(r"actual time=[0-9.eE+-]+\.\.([0-9.eE+-]+)", plan)
    ]
    assert values
    return max(values)


def test_p0_start_scope_and_intent_queries_are_bounded_at_selective_volume(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = P0CampaignRepository(mysql_engine)
    manifest, *_ = _halt(repository, mysql_engine)
    repository.record_continuation(_renewal(mysql_engine, manifest))
    intent = _continued_intent(mysql_engine, manifest)
    with mysql_engine.begin() as connection:
        _seed_selective_p0_plan_volume(connection)
        connection.exec_driver_sql(
            "INSERT INTO p0_managed_node_approval "
            "(approval_token,campaign_id,manifest_sha256,attestation_sha256,readiness_sha256,"
            "operator_identity,database_actor,created_at_utc) "
            "SELECT UNHEX(SHA2(CONCAT('plan-approval-',campaign_id),256)),campaign_id,"
            "manifest_sha256,UNHEX(REPEAT('a',64)),UNHEX(REPEAT('b',64)),"
            "'ops.plan',USER(),created_at_utc FROM p0_campaign "
            "WHERE campaign_id LIKE 'noise-campaign-%%'"
        )
    assert intent.ordinal == 2
    batch = manifest.units[1].batch_identity
    ledger = _ExtractionLedgerRepository(mysql_engine, initial_checkpoint_date=date(2026, 7, 31))
    lease = ledger.acquire_unit(
        UnitIdentity(batch.source_resource_id, batch.institution_id, batch.business_date),
        "start-plan",
        timedelta(minutes=5),
        datetime.now(timezone.utc),
    )
    assert lease is not None
    queries: list[tuple[str, dict]] = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT") and (
            "FROM p0_campaign_unit" in statement or "FROM p0_execution_intent" in statement
        ):
            queries.append((re.sub(r"%\((\w+)\)s", r":\1", statement), parameters))

    event.listen(mysql_engine, "before_cursor_execute", capture)
    try:
        ledger.start_attempt(
            lease,
            AttemptIdentity("plan-bound-attempt", intent.intent_token, 1, 1, AttemptKind.SOURCE),
            datetime.now(timezone.utc),
        )
        assert len(queries) >= 2
        with mysql_engine.connect() as connection:
            for sql, parameters in queries:
                plan = _explain(connection, sql, parameters)
                assert "Table scan on p0_campaign_unit" not in plan
                assert "Table scan on p0_execution_intent" not in plan
                assert _max_actual_rows(plan) <= 2
                assert _max_actual_milliseconds(plan) < 1000
                if "FROM p0_campaign_unit" in sql:
                    assert "ix_p0_campaign_unit_batch" in plan
                else:
                    assert "uq_p0_execution_intent_campaign_unit" in plan
            # Explain the installed shared gate, start wrapper, and scope lock:
            # strip only procedural INTO destinations and substitute bindings.
            # The campaign has 14 rows amid 3,584 unrelated scope rows.
            bindings = {
                "p_campaign": manifest.campaign_id,
                "p_manifest": manifest.manifest_sha256,
                "p_target": 2,
                "p_ordinal": 2,
                "p_token": intent.intent_token,
                "p_intent": intent.intent_token,
                "v_blocking_ordinal": 1,
                "v_source": batch.source_resource_id,
                "v_institution": batch.institution_id,
                "v_date": batch.business_date,
            }
            checked = 0
            for routine_name in (
                "lock_p0_authorization_scope",
                "validate_p0_current_authorization",
                "validate_p0_source_start",
            ):
                routine = _installed_test_procedure(routine_name)
                for statement in re.findall(r"(?m)^\s*SELECT\b.*?;", routine, re.DOTALL):
                    if "FROM " not in statement:
                        continue
                    sql = (
                        re.sub(r"\s+INTO\b.*?(?=\s+FROM\b)", "", statement, flags=re.DOTALL)
                        .strip()
                        .rstrip(";")
                    )
                    for variable in bindings:
                        sql = re.sub(rf"\b{variable}\b", f":{variable}", sql)
                    plan = _explain(connection, sql, bindings)
                    assert _max_actual_rows(plan) <= 14
                    assert _max_actual_milliseconds(plan) < 1000
                    assert "Table scan on " not in plan
                    assert any(
                        index in plan
                        for index in (
                            "PRIMARY",
                            "uq_p0_campaign_unit_identity",
                            "ix_p0_campaign_unit_next",
                            "uq_p0_execution_intent_campaign_unit",
                            "uq_smartbi_unit_identity",
                            "uq_p0_continuation_target",
                            "ix_p0_managed_node_approval_campaign",
                        )
                    ), plan
                    checked += 1
            assert checked >= 12
    finally:
        event.remove(mysql_engine, "before_cursor_execute", capture)
        with mysql_engine.begin() as connection:
            _delete_p0_evidence(connection)


def _max_actual_rows(plan: str) -> float:
    values = [float(value) for value in re.findall(r"rows=([0-9.]+) loops=", plan)]
    assert values
    return max(values)


def _seed_selective_p0_plan_volume(connection: Connection) -> None:
    now = datetime(2026, 10, 8, 0, 30)
    campaigns = [
        {
            "campaign": f"noise-campaign-{index:04d}",
            "manifest": index.to_bytes(32, "big"),
            "now": now,
        }
        for index in range(1, 257)
    ]
    connection.execute(
        text(
            "INSERT INTO p0_campaign "
            "(campaign_id,contract_version,manifest_sha256,timezone,"
            "source_timestamp_semantics,created_at_utc,created_by,registered_at_utc) "
            "VALUES (:campaign,1,:manifest,'Asia/Shanghai','timezone_unconfirmed',"
            ":now,'query-plan-volume',:now)"
        ),
        campaigns,
    )
    connection.execute(
        text(
            "INSERT INTO p0_campaign_unit "
            "(campaign_id,ordinal,source_resource_id,source_alias,institution_id,"
            "institution_name,business_date,control_state,formal_launch_consumed,"
            "created_at_utc,updated_at_utc) VALUES "
            "(:campaign,:ordinal,:source,'card_order2.v1',:institution,"
            "'Noise Institution','2026-08-01','registered',0,:now,:now)"
        ),
        [
            {
                "campaign": campaign["campaign"],
                "ordinal": ordinal,
                "source": f"noise-source-{campaign_index:04d}-{ordinal:02d}",
                "institution": f"noise-inst-{campaign_index:04d}",
                "now": now,
            }
            for campaign_index, campaign in enumerate(campaigns, start=1)
            for ordinal in range(1, 15)
        ],
    )
    connection.execute(
        text(
            "INSERT INTO smartbi_extraction_unit "
            "(source_resource_id,institution_id,business_date,status,fencing_token,"
            "created_at_utc,updated_at_utc) VALUES "
            "(:source,:institution,'2026-08-01','acknowledged',1,:now,:now)"
        ),
        [
            {
                "source": f"plan-source-{index:04d}",
                "institution": f"plan-inst-{index % 32:02d}",
                "now": now,
            }
            for index in range(1, 1025)
        ],
    )
    units = connection.execute(
        text(
            "SELECT unit_id,source_resource_id FROM smartbi_extraction_unit "
            "WHERE source_resource_id LIKE 'plan-source-%%' ORDER BY unit_id"
        )
    ).all()
    connection.execute(
        text(
            "INSERT INTO smartbi_extraction_attempt "
            "(unit_id,run_id,source_run_id,source_attempt,retry_ordinal,attempt_kind,"
            "fencing_token,status,source_effect_state,source_effect_generation,"
            "source_effect_started_at_utc,source_effect_stopped_at_utc,started_at_utc,"
            "finished_at_utc) VALUES "
            "(:unit,:run,:source_run,1,1,'source',1,'extracted','stopped',1,"
            ":now,:now,:now,:now)"
        ),
        [
            {
                "unit": unit_id,
                "run": f"plan-run-{index:04d}",
                "source_run": f"{index:064x}",
                "now": now,
            }
            for index, (unit_id, _source) in enumerate(units, start=1)
        ],
    )
    attempts = connection.execute(
        text(
            "SELECT a.unit_id,a.attempt_id,a.source_run_id "
            "FROM smartbi_extraction_attempt a JOIN smartbi_extraction_unit u "
            "ON u.unit_id=a.unit_id WHERE u.source_resource_id LIKE 'plan-source-%%' "
            "ORDER BY a.attempt_id"
        )
    ).all()
    connection.execute(
        text(
            "INSERT INTO smartbi_package "
            "(unit_id,attempt_id,relative_identity,package_sha256,verified_at_utc,"
            "confirmed_at_utc) VALUES (:unit,:attempt,:identity,:digest,:now,:now)"
        ),
        [
            {
                "unit": unit_id,
                "attempt": attempt_id,
                "identity": f"noise/{source_run}",
                "digest": index.to_bytes(32, "big"),
                "now": now,
            }
            for index, (unit_id, attempt_id, source_run) in enumerate(attempts, start=1)
        ],
    )
    connection.execute(
        text(
            "INSERT INTO ingestion_batch "
            "(source_resource_id,institution_id,business_date,status,created_at_utc,"
            "updated_at_utc) VALUES "
            "(:source,:institution,'2026-08-01','committed',:now,:now)"
        ),
        [
            {
                "source": f"plan-input-source-{index:04d}",
                "institution": f"plan-input-inst-{index % 32:02d}",
                "now": now,
            }
            for index in range(1, 1025)
        ],
    )
    batches = (
        connection.execute(
            text(
                "SELECT batch_id FROM ingestion_batch "
                "WHERE source_resource_id LIKE 'plan-input-source-%%' ORDER BY batch_id"
            )
        )
        .scalars()
        .all()
    )
    input_rows = [
        {
            "batch": batch_id,
            "run": f"plan-input-run-{index:04d}",
            "raw": (1 << 248 | index).to_bytes(32, "big"),
            "input": (2 << 248 | index).to_bytes(32, "big"),
            "accepted": (3 << 248 | index).to_bytes(32, "big"),
            "now": now,
        }
        for index, batch_id in enumerate(batches, start=1)
    ]
    connection.execute(
        text(
            "INSERT INTO ingestion_attempt "
            "(batch_id,run_id,attempt_number,stage,status,started_at_utc,finished_at_utc,"
            "raw_sha256,raw_size_bytes,schema_version,parser_version,dedup_version,raw_count,"
            "parsed_count,accepted_count,duplicate_count,conflict_count,quarantined_count) "
            "VALUES (:batch,:run,1,'input_commit','committed',:now,:now,:raw,1,'v1','v1',"
            "'v1',0,0,0,0,0,0)"
        ),
        input_rows,
    )
    connection.execute(
        text(
            "INSERT INTO input_version "
            "(input_version_id,batch_id,run_id,attempt_number,raw_sha256,schema_version,"
            "parser_version,dedup_version,accepted_content_sha256,raw_count,parsed_count,"
            "accepted_count,duplicate_count,conflict_count,quarantined_count,committed_at_utc) "
            "VALUES (:input,:batch,:run,1,:raw,'v1','v1','v1',:accepted,0,0,0,0,0,0,:now)"
        ),
        input_rows,
    )
    connection.execute(
        text(
            "UPDATE ingestion_attempt SET committed_input_version_id=:input "
            "WHERE batch_id=:batch AND run_id=:run AND attempt_number=1"
        ),
        input_rows,
    )
