"""Revision10 authored SQL overlay on frozen revision08 P0 procedures.

Render in a private module namespace: never execute the old upgrade or adopt live
catalog bodies. Exact replacement anchors fail closed on source drift. Historical
rows retain NULL; attachment replay alone never grants source-start authority.
"""

import ast
import hashlib
from pathlib import Path
import re
import runpy
from typing import Any


BINDING_COLUMNS = {
    "attestation_version": "tinyint unsigned",
    "capability_profile_id": "varchar(64)",
    "capability_profile_sha256": "binary(32)",
    "profile_contract": "varchar(64)",
    "profile_root_identity_sha256": "binary(32)",
    "profile_root_acl_sha256": "binary(32)",
    "profile_mode": "varchar(32)",
}
APPROVAL_COLUMNS = {
    **BINDING_COLUMNS,
    "cli_artifact_sha256": "binary(32)",
    "cli_version": "varchar(64)",
}
FIELDS = tuple(name for name in BINDING_COLUMNS if name != "attestation_version")
DIGESTS = frozenset(name for name in FIELDS if name.endswith("sha256"))
PARAMETERS = ",".join(
    f"IN p_{name} {'CHAR(64)' if name in DIGESTS else BINDING_COLUMNS[name]}" for name in FIELDS
)
ARGUMENTS = ",".join(f"p_{name}" for name in FIELDS)
VALUES = ",".join(f"UNHEX(p_{name})" if name in DIGESTS else f"p_{name}" for name in FIELDS)


def _replace(sql: str, old: str, new: str) -> str:
    if old not in sql:
        raise ValueError("revision10 frozen SQL anchor missing")
    return sql.replace(old, new)


def _matches(alias: str) -> str:
    return " AND ".join(
        f"({alias}.{name}<=>UNHEX(p_{name}))"
        if name in DIGESTS
        else f"(BINARY {alias}.{name}<=>BINARY p_{name})"
        for name in FIELDS
    )


VALIDATE_PARAMETERS = """
    IF p_capability_profile_id IS NULL OR BINARY p_capability_profile_id<>BINARY 'smartbi-native-query-v1'
       OR p_profile_contract IS NULL OR BINARY p_profile_contract<>BINARY 'cli-existing-encrypted-profile-v1'
       OR p_profile_mode IS NULL OR BINARY p_profile_mode<>BINARY 'managed-service'
       OR p_capability_profile_sha256 IS NULL OR p_capability_profile_sha256 NOT REGEXP '^[0-9a-f]{64}$'
       OR p_profile_root_identity_sha256 IS NULL OR p_profile_root_identity_sha256 NOT REGEXP '^[0-9a-f]{64}$'
       OR p_profile_root_acl_sha256 IS NULL OR p_profile_root_acl_sha256 NOT REGEXP '^[0-9a-f]{64}$' THEN
       SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 V2 managed binding required';
    END IF;
"""


def _transform(name: str, sql: str) -> str:
    intent = name in {
        "evaluate_p0_execution_intent",
        "create_p0_execution_intent",
        "recover_p0_execution_intent",
    }
    if intent:
        sql = _replace(sql, "IN p_created DATETIME(6)", PARAMETERS + ", IN p_created DATETIME(6)")
        if name != "evaluate_p0_execution_intent":
            return _replace(
                sql,
                "p_cli_artifact,p_cli_version,p_created,",
                f"p_cli_artifact,p_cli_version,{ARGUMENTS},p_created,",
            )
        sql = _replace(
            sql, "IF p_token NOT REGEXP", VALIDATE_PARAMETERS + "\n IF p_token NOT REGEXP"
        )
        # Recovery proves the complete immutable payload before checking current authority.
        sql = _replace(
            sql,
            "AND i.cli_artifact_sha256=UNHEX(p_cli_artifact)",
            "AND i.attestation_version=2 AND "
            + _matches("i")
            + " AND i.cli_artifact_sha256=UNHEX(p_cli_artifact)",
        )
        sql = _replace(
            sql,
            "IF v_existing_token IS NOT NULL THEN\n                IF",
            """IF NOT EXISTS(SELECT 1 FROM p0_managed_node_approval a
            WHERE a.approval_token=(SELECT approval_token FROM p0_managed_node_approval
                WHERE BINARY campaign_id=BINARY p_campaign AND manifest_sha256=UNHEX(p_manifest)
                ORDER BY created_at_utc DESC,approval_token DESC LIMIT 1)
              AND a.attestation_version=2 AND """
            + _matches("a")
            + """
              AND a.cli_artifact_sha256=UNHEX(p_cli_artifact)
              AND BINARY a.cli_version=BINARY p_cli_version FOR SHARE) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 approved binding mismatch';
            END IF;
            IF v_existing_token IS NOT NULL AND NOT EXISTS(
                SELECT 1 FROM p0_execution_intent i WHERE i.intent_token=UNHEX(v_existing_token)
                AND i.attestation_version=2 AND """
            + _matches("i")
            + """ FOR SHARE) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 intent binding conflict';
            END IF;
            IF v_existing_token IS NOT NULL THEN
                IF""",
        )
        sql = _replace(
            sql,
            "cli_version,created_at_utc)",
            "cli_version,attestation_version," + ",".join(FIELDS) + ",created_at_utc)",
        )
        sql = _replace(
            sql,
            "NULL,UNHEX(p_cli_artifact),p_cli_version,p_created",
            "NULL,UNHEX(p_cli_artifact),p_cli_version,2," + VALUES + ",p_created",
        )
        sql = _replace(
            sql,
            "i.cli_version,i.created_at_utc",
            "i.cli_version,i.attestation_version," + _projection("i") + ",i.created_at_utc",
        )
    elif name.startswith("validate_p0_current_authorization"):
        # Both the current-read and read-view twin apply this exact discriminator.
        check = """IF NOT EXISTS(SELECT 1 FROM p0_managed_node_approval
            WHERE approval_token=v_latest_approval AND attestation_version=2
              AND capability_profile_sha256 IS NOT NULL AND profile_root_identity_sha256 IS NOT NULL
              AND profile_root_acl_sha256 IS NOT NULL AND profile_mode='managed-service' FOR SHARE)
            OR (v_intent_count=1 AND NOT EXISTS(SELECT 1 FROM p0_execution_intent i
              JOIN p0_managed_node_approval a ON a.approval_token=i.approval_token
              WHERE i.intent_token=UNHEX(p_intent) AND i.attestation_version=2 AND """
        check += " AND ".join(
            f"(BINARY i.{col}<=>BINARY a.{col})"
            for col in (*FIELDS, "cli_artifact_sha256", "cli_version")
        )
        check += """ FOR SHARE)) THEN SET p_safe=0; LEAVE proc; END IF;
            IF EXISTS(SELECT 1 FROM p0_execution_intent i
              JOIN p0_campaign_unit u ON u.campaign_id=i.campaign_id AND u.ordinal=i.ordinal
              JOIN p0_managed_node_approval a ON a.approval_token=v_latest_approval
              WHERE BINARY i.campaign_id=BINARY p_campaign AND u.formal_launch_consumed=1
              AND NOT ("""
        check += " AND ".join(
            f"(BINARY i.{col}<=>BINARY a.{col})" for col in (*FIELDS, "cli_artifact_sha256")
        )
        check += """ ) FOR SHARE)
              AND NOT EXISTS(SELECT 1 FROM p0_continuation_audit k
                WHERE BINARY k.campaign_id=BINARY p_campaign AND k.target_ordinal=p_target
                  AND k.approval_token=v_latest_approval FOR SHARE) THEN
              SET p_safe=0; LEAVE proc;
            END IF;
            SET p_safe=1;"""
        if name.endswith("_read_view"):
            check = check.replace(" FOR SHARE", "")
        sql = _replace(sql, "SET p_safe=1;", check)
    elif name == "record_p0_managed_node_approval":
        sql = _replace(
            sql,
            "IN p_operator VARCHAR(128)",
            "IN p_cli_artifact CHAR(64), IN p_cli_version VARCHAR(64), "
            + PARAMETERS
            + ", IN p_operator VARCHAR(128)",
        )
        sql = _replace(
            sql,
            "IF p_token NOT REGEXP",
            VALIDATE_PARAMETERS
            + """
            IF p_cli_artifact IS NULL OR p_cli_artifact NOT REGEXP '^[0-9a-f]{64}$'
                OR p_cli_version IS NULL OR CHAR_LENGTH(p_cli_version)=0 THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 artifact evidence required'; END IF;
            IF p_token NOT REGEXP""",
        )
        sql = _replace(
            sql,
            "AND attestation_sha256=UNHEX(p_attestation)",
            "AND attestation_version=2 AND "
            + _matches("p0_managed_node_approval")
            + " AND cli_artifact_sha256=UNHEX(p_cli_artifact) AND BINARY cli_version=BINARY p_cli_version AND attestation_sha256=UNHEX(p_attestation)",
        )
        sql = _replace(
            sql,
            "readiness_sha256,operator_identity,database_actor,created_at_utc)",
            "readiness_sha256,attestation_version,cli_artifact_sha256,cli_version,"
            + ",".join(FIELDS)
            + ",operator_identity,database_actor,created_at_utc)",
        )
        sql = _replace(
            sql,
            "UNHEX(p_readiness),p_operator,USER(),p_created",
            "UNHEX(p_readiness),2,UNHEX(p_cli_artifact),p_cli_version,"
            + VALUES
            + ",p_operator,USER(),p_created",
        )
    elif name == "attach_p0_source_evidence":
        sql = _replace(sql, "IN p_updated DATETIME(6)", PARAMETERS + ", IN p_updated DATETIME(6)")
        # Null-safe equality permits historical NULL replay without manufacturing V2.
        sql = _replace(
            sql,
            "AND i.cli_artifact_sha256=UNHEX(p_cli_artifact)",
            "AND " + _matches("i") + " AND i.cli_artifact_sha256=UNHEX(p_cli_artifact)",
        )
    elif name in {"reconcile_p0_runtime_source", "reconcile_p0_registration_evidence"}:
        token = "v_token" if name == "reconcile_p0_runtime_source" else "v_intent"
        arguments = ",".join(
            f"(SELECT {'LOWER(HEX(' + col + '))' if col in DIGESTS else col} FROM p0_execution_intent WHERE intent_token=UNHEX({token}))"
            for col in FIELDS
        )
        sql = _replace(
            sql,
            "v_rows,v_total,v_parsed,v_raw,NULL)",
            "v_rows,v_total,v_parsed,v_raw," + arguments + ",NULL)",
        )
    elif name == "inspect_p0_campaign_status":
        sql = _replace(
            sql,
            "cli_artifact_sha256,i.cli_version",
            "cli_artifact_sha256,i.cli_version,i.attestation_version," + _projection("i"),
        )
        sql = _replace(
            sql,
            "cli_artifact_sha256,cli_version\n",
            "cli_artifact_sha256,cli_version,attestation_version," + ",".join(FIELDS) + "\n",
        )
    return sql


def _projection(alias: str) -> str:
    return ",".join(
        f"LOWER(HEX({alias}.{col})) {col}" if col in DIGESTS else f"{alias}.{col}" for col in FIELDS
    )


def body_digest(sql: str) -> str:
    body = re.split(
        r"SQL SECURITY DEFINER\s+(?:READS SQL DATA|MODIFIES SQL DATA)\s+", sql, maxsplit=1
    )[1]
    body = re.sub(r"_utf8mb4(?='[\x20-\x7e]*?')", "", body.replace("\r\n", "\n").strip())
    return hashlib.sha256(body.encode()).hexdigest()


def render_routines(*, legacy: bool = False) -> dict[str, str]:
    source = Path(__file__).parents[1] / "versions/20261008_08_p0_campaign_evidence.py"
    module: dict[str, Any] = runpy.run_path(str(source))
    # Functions carry their own private globals, distinct from run_path's returned mapping.
    namespace = module["_create_procedures"].__globals__
    routines: dict[str, str] = {}

    def emit(sql: str) -> None:
        match = re.search(r"PROCEDURE (\w+)\(", sql)
        if match is None:
            raise ValueError("only authored P0 routine DDL may be rendered")
        name = match[1]
        sql = sql if legacy else _transform(name, sql)
        routines[name] = sql
        namespace["_AUTHORED_BODY_DIGESTS"][name] = body_digest(sql)

    namespace["_execute"] = emit
    namespace["_create_procedures"]()
    emit(namespace["_source_effect_resolution_procedure"](stable_definer=True))
    # Reuse the frozen downgrade predicate without invoking frozen upgrade DDL.
    tree = ast.parse(source.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "PROCEDURE assert_p0_downgrade_safe()" in node.value
        ):
            emit(node.value)
    namespace["_create_readiness_definition_projection"]()
    if not legacy:
        routines["rebind_p0_execution_intent"] = REBIND_SQL
        routines["inspect_p0_rebound_intent"] = INSPECT_REBOUND_SQL
        # Existing 533 catalog rows retain their frozen fingerprint. Pin every
        # additive column separately, including type/nullability/collation/default.
        exclusions = " OR ".join(
            "(c.TABLE_NAME='"
            + table
            + "' AND c.COLUMN_NAME IN ("
            + ",".join("'" + col + "'" for col in columns)
            + "))"
            for table, columns in (
                ("p0_execution_intent", BINDING_COLUMNS),
                ("p0_managed_node_approval", APPROVAL_COLUMNS),
            )
        )
        namespace["_STRUCTURAL_SCHEMA_CTE"] = _replace(
            namespace["_STRUCTURAL_SCHEMA_CTE"],
            "WHERE c.TABLE_SCHEMA=DATABASE()",
            "WHERE c.TABLE_SCHEMA=DATABASE() AND NOT (" + exclusions + ")",
        )
    namespace["_create_readiness_projection"]()
    if not legacy:
        sql = routines["inspect_p0_readiness"].replace("20261008_08", "20261013_10")
        sql = _replace(
            sql,
            "SELECT a.approval_token,a.attestation_sha256,a.readiness_sha256,a.created_at_utc",
            "SELECT a.approval_token,a.attestation_sha256,a.readiness_sha256,a.created_at_utc,a.attestation_version,a.cli_artifact_sha256,a.cli_version,"
            + ",".join("a." + col for col in FIELDS),
        )
        sql = _replace(
            sql,
            "(SELECT created_at_utc FROM approval) approval_created_at_utc,",
            "(SELECT created_at_utc FROM approval) approval_created_at_utc,"
            + ",".join(
                f"(SELECT {'LOWER(HEX(' + col + '))' if col in DIGESTS or col == 'cli_artifact_sha256' else col} FROM approval) approval_{col}"
                for col in ("attestation_version", "cli_artifact_sha256", "cli_version", *FIELDS)
            )
            + ",",
        )
        sql = _replace(
            sql,
            "expected_routines AS (",
            "expected_routines AS (SELECT 'rebind_p0_execution_intent' routine_name,'MODIFIES SQL DATA' sql_data_access,'"
            + body_digest(REBIND_SQL)
            + "' body_sha256 UNION ALL SELECT 'inspect_p0_rebound_intent','READS SQL DATA','"
            + body_digest(INSPECT_REBOUND_SQL)
            + "' UNION ALL ",
        )
        sql = sql.replace("actual_routines)=23", "actual_routines)=25").replace("))=23,", "))=25,")
        checks = []
        for table, columns in (
            ("p0_execution_intent", BINDING_COLUMNS),
            ("p0_managed_node_approval", APPROVAL_COLUMNS),
        ):
            for position, (col, kind) in enumerate(columns.items(), 1):
                collation = (
                    "COLLATION_NAME='utf8mb4_0900_bin'"
                    if kind.startswith("varchar")
                    else "COLLATION_NAME IS NULL"
                )
                checks.append(
                    f"EXISTS(SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='{table}' AND COLUMN_NAME='{col}' AND COLUMN_TYPE='{kind}' AND IS_NULLABLE='YES' AND COLUMN_DEFAULT IS NULL AND EXTRA='' AND COLUMN_COMMENT='' AND GENERATION_EXPRESSION='' AND ORDINAL_POSITION={position + (16 if table == 'p0_execution_intent' else 8)} AND {collation})"
                )
        sql = _replace(
            sql,
            "AND v_structural_sha256=",
            "AND " + " AND ".join(checks) + " AND v_structural_sha256=",
        )
        # The additive catalog rows enter the fingerprint as well as schema_exact.
        extra_rows = " UNION ALL ".join(
            f"SELECT 'v2-column','{table}.{col}',0,SHA2(CONVERT(JSON_ARRAY(COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT,EXTRA,COLLATION_NAME) USING utf8mb4),256) FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='{table}' AND COLUMN_NAME='{col}'"
            for table, columns in (
                ("p0_execution_intent", BINDING_COLUMNS),
                ("p0_managed_node_approval", APPROVAL_COLUMNS),
            )
            for col in columns
        )
        sql = _replace(
            sql,
            "SELECT 'structure','execution-lineage',0,v_structural_sha256",
            "SELECT 'structure','execution-lineage',0,v_structural_sha256 UNION ALL " + extra_rows,
        )
        routines["inspect_p0_readiness"] = sql
    return routines


REBIND_SQL = f"""
CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE rebind_p0_execution_intent(
    IN p_token CHAR(64), IN p_new_token CHAR(64), IN p_campaign VARCHAR(128), IN p_manifest CHAR(64),
    IN p_cli_artifact CHAR(64), IN p_cli_version VARCHAR(64), {PARAMETERS}, IN p_created DATETIME(6)
) SQL SECURITY DEFINER MODIFIES SQL DATA
proc: BEGIN
    DECLARE v_approval BINARY(32) DEFAULT NULL;
    DECLARE v_readiness BINARY(32) DEFAULT NULL;
    {VALIDATE_PARAMETERS}
    IF p_new_token IS NULL OR p_new_token NOT REGEXP '^[0-9a-f]{{64}}$'
       OR BINARY p_new_token=BINARY p_token THEN
       SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 rebind requires a new launch token';
    END IF;
    CALL lock_p0_authorization_scope(p_campaign);
    IF NOT EXISTS(SELECT 1 FROM p0_campaign WHERE BINARY campaign_id=BINARY p_campaign
        AND manifest_sha256=UNHEX(p_manifest) FOR SHARE)
       OR NOT EXISTS(SELECT 1 FROM p0_execution_intent WHERE intent_token=UNHEX(p_token)
        AND BINARY campaign_id=BINARY p_campaign AND manifest_sha256=UNHEX(p_manifest) FOR UPDATE)
       OR EXISTS(SELECT 1 FROM p0_campaign_unit WHERE BINARY campaign_id=BINARY p_campaign
        AND (formal_launch_consumed<>0 OR smartbi_attempt_id IS NOT NULL OR smartbi_package_id IS NOT NULL
             OR input_version_id IS NOT NULL) FOR SHARE)
       OR EXISTS(SELECT 1 FROM p0_campaign_unit u JOIN smartbi_extraction_unit s
         ON s.source_resource_id=u.source_resource_id AND s.institution_id=u.institution_id
         AND s.business_date=u.business_date JOIN smartbi_extraction_attempt a ON a.unit_id=s.unit_id
         WHERE BINARY u.campaign_id=BINARY p_campaign FOR SHARE)
       OR EXISTS(SELECT 1 FROM p0_campaign_unit u JOIN smartbi_extraction_unit s
         ON s.source_resource_id=u.source_resource_id AND s.institution_id=u.institution_id
         AND s.business_date=u.business_date JOIN smartbi_package p ON p.unit_id=s.unit_id
         WHERE BINARY u.campaign_id=BINARY p_campaign FOR SHARE)
       OR EXISTS(SELECT 1 FROM p0_campaign_unit u JOIN ingestion_batch b
         ON b.source_resource_id=u.source_resource_id AND b.institution_id=u.institution_id
         AND b.business_date=u.business_date JOIN input_version iv ON iv.batch_id=b.batch_id
         WHERE BINARY u.campaign_id=BINARY p_campaign FOR SHARE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 rebind requires zero effect';
    END IF;
    SELECT approval_token,readiness_sha256 INTO v_approval,v_readiness FROM p0_managed_node_approval
    WHERE BINARY campaign_id=BINARY p_campaign AND manifest_sha256=UNHEX(p_manifest)
    ORDER BY created_at_utc DESC,approval_token DESC LIMIT 1 FOR SHARE;
    IF p_created IS NULL OR p_created>UTC_TIMESTAMP(6) OR NOT EXISTS(
        SELECT 1 FROM p0_managed_node_approval a WHERE a.approval_token=v_approval
        AND a.attestation_version=2 AND {_matches("a")}
        AND a.cli_artifact_sha256=UNHEX(p_cli_artifact) AND BINARY a.cli_version=BINARY p_cli_version
        AND a.created_at_utc<=p_created FOR SHARE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 rebind approval mismatch';
    END IF;
    UPDATE p0_execution_intent SET intent_token=UNHEX(p_new_token),approval_token=v_approval,readiness_sha256=v_readiness,
        attestation_version=2,cli_artifact_sha256=UNHEX(p_cli_artifact),cli_version=p_cli_version,
        {",".join(col + "=" + ("UNHEX(p_" + col + ")" if col in DIGESTS else "p_" + col) for col in FIELDS)},
        created_at_utc=p_created WHERE intent_token=UNHEX(p_token);
END
"""


INSPECT_REBOUND_SQL = f"""
CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE inspect_p0_rebound_intent(
    IN p_token CHAR(64), IN p_campaign VARCHAR(128), IN p_manifest CHAR(64)
) SQL SECURITY DEFINER READS SQL DATA
SELECT LOWER(HEX(i.intent_token)) intent_token,i.campaign_id,i.ordinal,
    LOWER(HEX(i.manifest_sha256)) manifest_sha256,LOWER(HEX(i.approval_token)) approval_token,
    LOWER(HEX(i.readiness_sha256)) readiness_sha256,i.source_resource_id,i.source_alias,
    i.institution_id,i.business_date,i.source_start_date,i.source_end_date,i.source_limit,
    LOWER(HEX(i.cli_artifact_sha256)) cli_artifact_sha256,i.cli_version,i.created_at_utc,
    i.attestation_version,{_projection("i")}
FROM p0_execution_intent i WHERE i.intent_token=UNHEX(p_token)
    AND BINARY i.campaign_id=BINARY p_campaign AND i.manifest_sha256=UNHEX(p_manifest)
"""
