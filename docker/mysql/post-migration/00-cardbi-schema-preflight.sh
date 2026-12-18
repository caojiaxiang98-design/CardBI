#!/bin/sh
set -eu
LC_ALL=C
export LC_ALL

readonly CARD_BI_DEV_DATABASE='cardbi_dev'
readonly MODE="${1-}"

case "$MODE" in
    existing|final) ;;
    *)
        printf '%s\n' 'invalid cardbi schema preflight mode' >&2
        exit 1
        ;;
esac

mysql_root() {
    MYSQL_PWD="${CARDBI_MYSQL_ROOT_PASSWORD:?missing root password}" \
        mysql --protocol=socket --user=root --batch --skip-column-names "$@"
}

version_table_count="$(mysql_root --execute="
SELECT COUNT(*) FROM information_schema.TABLES
WHERE TABLE_SCHEMA='$CARD_BI_DEV_DATABASE' AND TABLE_NAME='alembic_version';
")"

if [ "$version_table_count" != '1' ]; then
    if [ "$MODE" = 'existing' ]; then
        exit 0
    fi
    printf '%s\n' 'final cardbi schema preflight failed' >&2
    exit 1
fi

installed_revision="$(mysql_root --execute="
SELECT IF(COUNT(*)=1,COALESCE(MAX(version_num),''),'invalid') FROM $CARD_BI_DEV_DATABASE.alembic_version;
")"

case "$installed_revision" in
    20261008_08|20261009_09|20261013_10) ;;
    invalid)
        printf '%s\n' 'ambiguous cardbi schema revision' >&2
        exit 1
        ;;
    *)
        if [ "$MODE" = 'existing' ]; then exit 0; fi
        printf '%s\n' 'final cardbi schema preflight failed' >&2
        exit 1
        ;;
esac

# Final convergence grants V2 column/routine rights and therefore requires head10.
# Historical heads remain audited upgrade inputs, never final runtime targets.
if [ "$MODE" = 'final' ] && [ "$installed_revision" != '20261013_10' ]; then
    printf '%s\n' 'final cardbi schema preflight failed' >&2
    exit 1
fi

# Revision10 retains the complete revision09 report boundary.
if [ "$installed_revision" = '20261009_09' ] || [ "$installed_revision" = '20261013_10' ]; then
    schema_ready="$(mysql_root --execute="
SELECT IF(
  (SELECT COUNT(*)=17 FROM information_schema.TABLES
    WHERE TABLE_SCHEMA='$CARD_BI_DEV_DATABASE' AND TABLE_NAME IN (
      'report_input_qualification','report_qualification_input','report_manifest',
      'report_manifest_input','report_manifest_dependency','report_build','report_build_stage',
      'dwd_card_order_fact','dwd_fact_lineage','dws_transaction_cell','dws_card_group_cell',
      'ads_report_metric','ads_report_module','ads_report_conclusion','report_snapshot',
      'report_publication_pointer','report_publication_audit'))
  AND (SELECT COUNT(*)=10 FROM information_schema.ROUTINES
    WHERE ROUTINE_SCHEMA='$CARD_BI_DEV_DATABASE' AND ROUTINE_TYPE='PROCEDURE'
      AND SECURITY_TYPE='DEFINER' AND BINARY DEFINER=BINARY 'cardbi_report_definer@%'
      AND ROUTINE_NAME IN ('register_report_qualification','begin_report_build',
        'store_report_dwd','store_report_dws','store_report_ads','validate_report_build',
        'freeze_report_snapshot','fail_report_build','publish_report_snapshot',
        'assert_report_downgrade_safe'))
  AND (SELECT COUNT(*)=6 FROM information_schema.VIEWS
    WHERE TABLE_SCHEMA='$CARD_BI_DEV_DATABASE' AND SECURITY_TYPE='DEFINER'
      AND BINARY DEFINER=BINARY 'cardbi_report_definer@%'
      AND TABLE_NAME IN ('published_report_snapshot','published_report_metric',
        'published_report_module','published_report_conclusion',
        'published_transaction_detail','published_card_group_observation')),
  1,0);
")"

    if [ "$schema_ready" != '1' ]; then
        printf '%s\n' 'cardbi report schema preflight failed' >&2
        exit 1
    fi
fi

# Authored literals, not live-catalog adoption. Every body, definer, security
# type and access mode is pinned before bootstrap/convergence can revoke grants.
# Normalize CRLF only; standalone CR remains evidence of changed SQL.
# Stop DDL writers throughout preflight, migration and grant convergence.
revision10_routines="
SELECT 'lock_p0_authorization_scope' routine_name,'MODIFIES SQL DATA' sql_data_access,'b09cca472ec3472ad60a5403bae26dfd42be180ab73d703b6d1dfd3067c5d1b3' body_sha256
UNION ALL SELECT 'validate_p0_affected_chains' routine_name,'READS SQL DATA' sql_data_access,'d367e226853abb7e02ee38e54c99a853c9a774bb84e764161a7d841c2d80f040' body_sha256
UNION ALL SELECT 'validate_p0_affected_chains_read_view' routine_name,'READS SQL DATA' sql_data_access,'6d2099abedbdee372a2d72136e10f1040d0094f98e2b1cba0880e2541cdb0945' body_sha256
UNION ALL SELECT 'validate_p0_current_authorization' routine_name,'READS SQL DATA' sql_data_access,'6ba38bd257b1881d4dffe25738a3e8954a941921925ede3879de64dd1bec5964' body_sha256
UNION ALL SELECT 'validate_p0_current_authorization_read_view' routine_name,'READS SQL DATA' sql_data_access,'01a7693bb0e6951945980a74958397eef966337b8dfe3a9d2a0fc17e1f8b50f1' body_sha256
UNION ALL SELECT 'validate_p0_source_start' routine_name,'MODIFIES SQL DATA' sql_data_access,'420e40d183f939914cfa94b7a88440fc8896faebd48dc2a41805b3acbcb53052' body_sha256
UNION ALL SELECT 'inspect_p0_continuation_decision' routine_name,'READS SQL DATA' sql_data_access,'a1dae386fc3cd88b02a4f1db56567b5329b58cafe9f8a2a9268386ec460416eb' body_sha256
UNION ALL SELECT 'evaluate_p0_execution_intent' routine_name,'MODIFIES SQL DATA' sql_data_access,'20e6d450f332dd5bfea2fa32a7d9d7fc36eb43370f94ad3c16aed009ed204374' body_sha256
UNION ALL SELECT 'create_p0_execution_intent' routine_name,'MODIFIES SQL DATA' sql_data_access,'04c29506ab086e8a6f9ade45a1784fa5b4085aa7798bcdcbecd3430beb2e1ffd' body_sha256
UNION ALL SELECT 'recover_p0_execution_intent' routine_name,'MODIFIES SQL DATA' sql_data_access,'b6dfe009027972f92163875c325647d46f102fd3ddb507de988b1c6a98ca7372' body_sha256
UNION ALL SELECT 'attach_p0_source_evidence' routine_name,'MODIFIES SQL DATA' sql_data_access,'53a8efbc5076fa870e17ead0410f4b0109e55f89c635dcf6ec035fba295f446c' body_sha256
UNION ALL SELECT 'attach_p0_input_evidence' routine_name,'MODIFIES SQL DATA' sql_data_access,'4377f28d04f4c627eb9b3ea7aab44b875b69d9ac81d2c037794cd6582075b6a0' body_sha256
UNION ALL SELECT 'reconcile_p0_registration_evidence' routine_name,'MODIFIES SQL DATA' sql_data_access,'8f488930880b17f7ef99993ed04230456ef226af5a78c4190a0b5ed6c8cf0f21' body_sha256
UNION ALL SELECT 'record_p0_managed_node_approval' routine_name,'MODIFIES SQL DATA' sql_data_access,'f55ef5c3774d61d094cfe736dd56447cf8c8ff8703ddefcb1e76edeee417f0e3' body_sha256
UNION ALL SELECT 'record_p0_continuation' routine_name,'MODIFIES SQL DATA' sql_data_access,'0f3d7622f6da7929e37c4b3fd9cb1201f3c51a607f1b3e66d811f0099cb1ab4f' body_sha256
UNION ALL SELECT 'reconcile_p0_runtime_source' routine_name,'MODIFIES SQL DATA' sql_data_access,'907d97b8ff4a5cd0912a0936693e644766d6d77c855b6b6eef1700f4ccb71a43' body_sha256
UNION ALL SELECT 'authorize_p0_dispatch' routine_name,'MODIFIES SQL DATA' sql_data_access,'cefe53905b12bc2b865f7cca1ccfd0828b5b621021887e71a90b3a563c05bae2' body_sha256
UNION ALL SELECT 'inspect_p0_campaign_status' routine_name,'READS SQL DATA' sql_data_access,'2e3ba04d22e16b596b05ae03a9d02818501c18a2d32e7307e0f194cf17391e6f' body_sha256
UNION ALL SELECT 'inspect_p0_campaign_report' routine_name,'READS SQL DATA' sql_data_access,'24cd21b27af9016475b73a467377dbc0ed44f53709447ce57ecf394b934d3cbd' body_sha256
UNION ALL SELECT 'record_smartbi_source_effect_resolution' routine_name,'MODIFIES SQL DATA' sql_data_access,'72bb7b5a975619e193705d1da6d9965a8074f0c8e827cb1890a28d9cbe5a27b0' body_sha256
UNION ALL SELECT 'assert_p0_downgrade_safe' routine_name,'READS SQL DATA' sql_data_access,'dc7afd3b7b4051dba82e4c30910390654636122408eea75016aa0d808f0373db' body_sha256
UNION ALL SELECT 'inspect_p0_readiness_definition' routine_name,'READS SQL DATA' sql_data_access,'297295527419ee8d80ff105e6a3581b381e8aacb644768757d2b87353e0305e3' body_sha256
UNION ALL SELECT 'rebind_p0_execution_intent' routine_name,'MODIFIES SQL DATA' sql_data_access,'4e946716324028817216c37f6e57bfdbb32ebca0965d5f855f8d06ac6e4a1d2c' body_sha256
UNION ALL SELECT 'inspect_p0_rebound_intent' routine_name,'READS SQL DATA' sql_data_access,'09ac0cfcb13f7aa46046b05891656a2b8817c7655fb69eecccd8122c54494a4f' body_sha256
UNION ALL SELECT 'inspect_p0_readiness' routine_name,'READS SQL DATA' sql_data_access,'b63dacdad7daf266d662bca1d846e866b900b6611e9865efcd52efdf012ba231' body_sha256
"
legacy_routines="
SELECT 'lock_p0_authorization_scope' routine_name,'MODIFIES SQL DATA' sql_data_access,'b09cca472ec3472ad60a5403bae26dfd42be180ab73d703b6d1dfd3067c5d1b3' body_sha256
UNION ALL SELECT 'validate_p0_affected_chains' routine_name,'READS SQL DATA' sql_data_access,'d367e226853abb7e02ee38e54c99a853c9a774bb84e764161a7d841c2d80f040' body_sha256
UNION ALL SELECT 'validate_p0_affected_chains_read_view' routine_name,'READS SQL DATA' sql_data_access,'6d2099abedbdee372a2d72136e10f1040d0094f98e2b1cba0880e2541cdb0945' body_sha256
UNION ALL SELECT 'validate_p0_current_authorization' routine_name,'READS SQL DATA' sql_data_access,'4feec78ccb578ec20570387fdb1b77363dc737fb443644d34c7fb12b872456e1' body_sha256
UNION ALL SELECT 'validate_p0_current_authorization_read_view' routine_name,'READS SQL DATA' sql_data_access,'201111679e377c5e78bf558888ec2c6a6c54ea36dadadd3a8096b30a994ef98b' body_sha256
UNION ALL SELECT 'validate_p0_source_start' routine_name,'MODIFIES SQL DATA' sql_data_access,'420e40d183f939914cfa94b7a88440fc8896faebd48dc2a41805b3acbcb53052' body_sha256
UNION ALL SELECT 'inspect_p0_continuation_decision' routine_name,'READS SQL DATA' sql_data_access,'a1dae386fc3cd88b02a4f1db56567b5329b58cafe9f8a2a9268386ec460416eb' body_sha256
UNION ALL SELECT 'evaluate_p0_execution_intent' routine_name,'MODIFIES SQL DATA' sql_data_access,'24d7ba3e0f85447a69b20a38a652bade8eb4864ab5ace3e1ef6f910611c5703c' body_sha256
UNION ALL SELECT 'create_p0_execution_intent' routine_name,'MODIFIES SQL DATA' sql_data_access,'45155c0e3651fd0254cca4cf108eb5a6193b1f0c33e39a993862f3a865b9f8c5' body_sha256
UNION ALL SELECT 'recover_p0_execution_intent' routine_name,'MODIFIES SQL DATA' sql_data_access,'d8e69c757d59a5a93b4b8658d51b6e7d766cb7d335f53a41b7cbd185a90db666' body_sha256
UNION ALL SELECT 'attach_p0_source_evidence' routine_name,'MODIFIES SQL DATA' sql_data_access,'30d55b70f8aa4c856fe75be49251b6aa05c4074d8c0c4dc09b26ae21166296a5' body_sha256
UNION ALL SELECT 'attach_p0_input_evidence' routine_name,'MODIFIES SQL DATA' sql_data_access,'4377f28d04f4c627eb9b3ea7aab44b875b69d9ac81d2c037794cd6582075b6a0' body_sha256
UNION ALL SELECT 'reconcile_p0_registration_evidence' routine_name,'MODIFIES SQL DATA' sql_data_access,'cbc9c9753c1be07514289f66eca75f22c47ea87498747f91617182ef55692128' body_sha256
UNION ALL SELECT 'record_p0_managed_node_approval' routine_name,'MODIFIES SQL DATA' sql_data_access,'9de6a34130366fd835a4986161e9fba77878f69bbfc026f5b9c954e2d6268241' body_sha256
UNION ALL SELECT 'record_p0_continuation' routine_name,'MODIFIES SQL DATA' sql_data_access,'0f3d7622f6da7929e37c4b3fd9cb1201f3c51a607f1b3e66d811f0099cb1ab4f' body_sha256
UNION ALL SELECT 'reconcile_p0_runtime_source' routine_name,'MODIFIES SQL DATA' sql_data_access,'893cce537ace44cb1cbba26a5eab0025d6ed39c7c6aada3ac1b3949e2841e5c3' body_sha256
UNION ALL SELECT 'authorize_p0_dispatch' routine_name,'MODIFIES SQL DATA' sql_data_access,'cefe53905b12bc2b865f7cca1ccfd0828b5b621021887e71a90b3a563c05bae2' body_sha256
UNION ALL SELECT 'inspect_p0_campaign_status' routine_name,'READS SQL DATA' sql_data_access,'34a606eb00a9447a49a8aed2c84e3de04694a3d8bd3e22a24fc42913bda04fa6' body_sha256
UNION ALL SELECT 'inspect_p0_campaign_report' routine_name,'READS SQL DATA' sql_data_access,'24cd21b27af9016475b73a467377dbc0ed44f53709447ce57ecf394b934d3cbd' body_sha256
UNION ALL SELECT 'record_smartbi_source_effect_resolution' routine_name,'MODIFIES SQL DATA' sql_data_access,'72bb7b5a975619e193705d1da6d9965a8074f0c8e827cb1890a28d9cbe5a27b0' body_sha256
UNION ALL SELECT 'assert_p0_downgrade_safe' routine_name,'READS SQL DATA' sql_data_access,'dc7afd3b7b4051dba82e4c30910390654636122408eea75016aa0d808f0373db' body_sha256
UNION ALL SELECT 'inspect_p0_readiness_definition' routine_name,'READS SQL DATA' sql_data_access,'297295527419ee8d80ff105e6a3581b381e8aacb644768757d2b87353e0305e3' body_sha256
UNION ALL SELECT 'inspect_p0_readiness' routine_name,'READS SQL DATA' sql_data_access,'0a29a72dd5ad9d7371f023cb5ce6b883319f5278502c5645a0448d4fd57c714d' body_sha256
"
case "$installed_revision" in
    20261013_10) required_routine_count=25; expected_routines="$revision10_routines" ;;
    *) required_routine_count=23; expected_routines="$legacy_routines" ;;
esac

# Only a committed, checksummed transition journal can authorize an interrupted
# routine phase. This is not a mixed-body bypass: source inventory, target pin,
# every remaining body and all metadata are closed authored sets. Final runtime
# convergence always requires the complete target inventory below.
recovery_ready=0
rollback_recovery=0
if [ "$MODE" = 'existing' ]; then
    journal_exists="$(mysql_root --execute="
SELECT COUNT(*) FROM information_schema.TABLES
WHERE TABLE_SCHEMA='$CARD_BI_DEV_DATABASE' AND TABLE_NAME='p0_routine_install_journal';
")"
    journal_rows=0
    if [ "$journal_exists" = '1' ]; then
        journal_rows="$(mysql_root --execute="
SELECT COUNT(*) FROM $CARD_BI_DEV_DATABASE.p0_routine_install_journal;
")"
    fi
    # CREATE TABLE commits before the first snapshot DML. An empty journal is
    # not recovery authority: leave both recovery flags zero and require the
    # complete, revision-matched authored inventory/index/columns below.
    if [ "$journal_rows" != '0' ]; then
        recovery_ready="$(mysql_root --execute="
WITH old_routines AS ($legacy_routines), new_routines AS ($revision10_routines),
j AS (SELECT * FROM $CARD_BI_DEV_DATABASE.p0_routine_install_journal),
original AS (
 SELECT e.* FROM old_routines e JOIN j ON j.direction='upgrade'
   OR (j.direction='downgrade' AND JSON_LENGTH(j.snapshot,'$.bodies')=23)
 UNION ALL SELECT e.* FROM new_routines e JOIN j ON j.direction='downgrade'
   AND JSON_LENGTH(j.snapshot,'$.bodies')=25
), target AS (
 SELECT e.* FROM new_routines e JOIN j ON j.direction='upgrade'
 UNION ALL SELECT e.* FROM old_routines e JOIN j ON j.direction='downgrade'
), allowed AS (SELECT * FROM old_routines UNION SELECT * FROM new_routines)
SELECT IF(
 (SELECT COUNT(*)=1 AND MIN(revision)='20261013_10'
   AND MIN(status) IN ('pending','complete')
   AND MIN(snapshot_sha256)=SHA2(CONVERT(MIN(snapshot) USING utf8mb4),256)
   AND MIN(JSON_VALID(snapshot))=1
   AND ((MIN(direction)='upgrade' AND '$installed_revision' IN ('20261009_09','20261013_10')
     AND MIN(target_sha256)='841f0c211bd242467e722d8c34979bda968a90b8539be5803667b49cc46a811d')
    OR (MIN(direction)='downgrade' AND '$installed_revision'='20261013_10'
     AND MIN(target_sha256)='892e8fd5a8aa531b8f176789c0f3f9f873fe7efe7202fe119bbf1cbaa7c569ee'))
   FROM j)
 AND (SELECT JSON_TYPE(JSON_EXTRACT(snapshot,'$.bodies'))='OBJECT'
   AND JSON_TYPE(JSON_EXTRACT(snapshot,'$.grants'))='ARRAY' AND JSON_LENGTH(snapshot)=2 FROM j)
 AND ((SELECT status FROM j)='pending' OR (
   (SELECT COUNT(*) FROM target)=(SELECT COUNT(*) FROM information_schema.ROUTINES
    WHERE ROUTINE_SCHEMA='$CARD_BI_DEV_DATABASE'
     AND (LOCATE('p0',ROUTINE_NAME)>0 OR ROUTINE_NAME='record_smartbi_source_effect_resolution'))
   AND NOT EXISTS(SELECT 1 FROM target e LEFT JOIN information_schema.ROUTINES r
     ON r.ROUTINE_SCHEMA='$CARD_BI_DEV_DATABASE' AND BINARY r.ROUTINE_NAME=BINARY e.routine_name
     WHERE NOT (e.body_sha256 <=> SHA2(CONVERT(TRIM(REPLACE(r.ROUTINE_DEFINITION,
       CONCAT(CHAR(13),CHAR(10)),CHAR(10))) USING utf8mb4),256)))))
 AND (SELECT COUNT(*) FROM original)=(SELECT JSON_LENGTH(snapshot,'$.bodies') FROM j)
 AND NOT EXISTS(SELECT 1 FROM original e CROSS JOIN j
   WHERE NOT (e.body_sha256 <=> JSON_UNQUOTE(JSON_EXTRACT(j.snapshot,
     CONCAT('$.bodies.\"',e.routine_name,'\"')))))
 AND NOT EXISTS(SELECT 1 FROM j,
   JSON_TABLE(j.snapshot,'$.grants[*]' COLUMNS (
     routine_name varchar(128) PATH '\$[0]', grantee varchar(255) PATH '\$[1]',
     grantee_host varchar(255) PATH '\$[2]', privileges varchar(128) PATH '\$[3]')) g
   WHERE g.routine_name NOT IN (SELECT routine_name FROM original)
     OR g.routine_name IS NULL OR g.privileges IS NULL
     OR g.grantee IS NULL OR g.grantee_host IS NULL
     OR g.grantee='' OR g.grantee_host=''
     OR LOCATE(CHAR(39),g.grantee)>0 OR LOCATE(CHAR(92),g.grantee)>0
     OR LOCATE(CHAR(39),g.grantee_host)>0 OR LOCATE(CHAR(92),g.grantee_host)>0
     OR g.grantee REGEXP '[[:cntrl:]]' OR g.grantee_host REGEXP '[[:cntrl:]]'
     OR g.privileges NOT IN ('Execute','Alter Routine','Execute,Alter Routine',
       'Execute,Grant','Alter Routine,Grant','Execute,Alter Routine,Grant'))
 AND NOT EXISTS(SELECT 1 FROM information_schema.ROUTINES r
   WHERE r.ROUTINE_SCHEMA='$CARD_BI_DEV_DATABASE'
     AND (LOCATE('p0',r.ROUTINE_NAME)>0 OR r.ROUTINE_NAME='record_smartbi_source_effect_resolution')
     AND NOT EXISTS(SELECT 1 FROM allowed e
       WHERE BINARY e.routine_name=BINARY r.ROUTINE_NAME
         AND r.ROUTINE_TYPE='PROCEDURE' AND r.SECURITY_TYPE='DEFINER'
         AND BINARY r.DEFINER=BINARY 'cardbi_p0_definer@%'
         AND r.SQL_DATA_ACCESS=e.sql_data_access
         AND SHA2(CONVERT(TRIM(REPLACE(r.ROUTINE_DEFINITION,
           CONCAT(CHAR(13),CHAR(10)),CHAR(10))) USING utf8mb4),256)=e.body_sha256)),
 1,0);
")"
        if [ "$recovery_ready" != '1' ]; then
            printf '%s\n' 'cardbi routine recovery journal preflight failed' >&2
            exit 1
        fi
        rollback_recovery="$(mysql_root --execute="
SELECT IF(direction='downgrade',1,0) FROM $CARD_BI_DEV_DATABASE.p0_routine_install_journal
WHERE revision='20261013_10';
")"
    fi
fi

schema_ready="$(mysql_root --execute="
WITH expected_routines AS ($expected_routines)
SELECT IF(
  (SELECT COUNT(*)=5
      AND SUM(SUB_PART IS NULL AND EXPRESSION IS NULL AND COLLATION='A'
              AND NON_UNIQUE=1 AND INDEX_TYPE='BTREE' AND IS_VISIBLE='YES')=5
      AND BINARY GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX SEPARATOR ',')
          =BINARY 'source_resource_id,institution_id,business_date,campaign_id,ordinal'
    FROM information_schema.STATISTICS
    WHERE TABLE_SCHEMA='$CARD_BI_DEV_DATABASE' AND TABLE_NAME='p0_campaign_unit'
      AND INDEX_NAME='ix_p0_campaign_unit_batch')
  AND ('$recovery_ready'='1' OR ((SELECT COUNT(*)=$required_routine_count FROM information_schema.ROUTINES
    WHERE ROUTINE_SCHEMA='$CARD_BI_DEV_DATABASE'
      AND (LOCATE('p0',ROUTINE_NAME)>0 OR ROUTINE_NAME='record_smartbi_source_effect_resolution'))
  AND (SELECT COUNT(*)=$required_routine_count
    FROM expected_routines e JOIN information_schema.ROUTINES r
      ON BINARY r.ROUTINE_NAME=BINARY e.routine_name
    WHERE r.ROUTINE_SCHEMA='$CARD_BI_DEV_DATABASE'
      AND r.ROUTINE_TYPE='PROCEDURE' AND r.SECURITY_TYPE='DEFINER'
      AND BINARY r.DEFINER=BINARY 'cardbi_p0_definer@%'
      AND r.SQL_DATA_ACCESS=e.sql_data_access
      AND SHA2(CONVERT(TRIM(REPLACE(r.ROUTINE_DEFINITION,
          CONCAT(CHAR(13),CHAR(10)),CHAR(10))) USING utf8mb4),256)=e.body_sha256))),
  1,0);
")"
if [ "$schema_ready" != '1' ]; then
    printf '%s\n' 'cardbi P0 schema preflight failed' >&2
    exit 1
fi

if [ "$installed_revision" = '20261013_10' ] && [ "$rollback_recovery" != '1' ]; then
    schema_ready="$(mysql_root --execute="
WITH expected_columns AS (
SELECT 'p0_execution_intent' table_name,'attestation_version' column_name,'tinyint unsigned' column_type,17 ordinal_position,NULL collation_name
UNION ALL SELECT 'p0_execution_intent' table_name,'capability_profile_id' column_name,'varchar(64)' column_type,18 ordinal_position,'utf8mb4_0900_bin' collation_name
UNION ALL SELECT 'p0_execution_intent' table_name,'capability_profile_sha256' column_name,'binary(32)' column_type,19 ordinal_position,NULL collation_name
UNION ALL SELECT 'p0_execution_intent' table_name,'profile_contract' column_name,'varchar(64)' column_type,20 ordinal_position,'utf8mb4_0900_bin' collation_name
UNION ALL SELECT 'p0_execution_intent' table_name,'profile_root_identity_sha256' column_name,'binary(32)' column_type,21 ordinal_position,NULL collation_name
UNION ALL SELECT 'p0_execution_intent' table_name,'profile_root_acl_sha256' column_name,'binary(32)' column_type,22 ordinal_position,NULL collation_name
UNION ALL SELECT 'p0_execution_intent' table_name,'profile_mode' column_name,'varchar(32)' column_type,23 ordinal_position,'utf8mb4_0900_bin' collation_name
UNION ALL SELECT 'p0_managed_node_approval' table_name,'attestation_version' column_name,'tinyint unsigned' column_type,9 ordinal_position,NULL collation_name
UNION ALL SELECT 'p0_managed_node_approval' table_name,'capability_profile_id' column_name,'varchar(64)' column_type,10 ordinal_position,'utf8mb4_0900_bin' collation_name
UNION ALL SELECT 'p0_managed_node_approval' table_name,'capability_profile_sha256' column_name,'binary(32)' column_type,11 ordinal_position,NULL collation_name
UNION ALL SELECT 'p0_managed_node_approval' table_name,'profile_contract' column_name,'varchar(64)' column_type,12 ordinal_position,'utf8mb4_0900_bin' collation_name
UNION ALL SELECT 'p0_managed_node_approval' table_name,'profile_root_identity_sha256' column_name,'binary(32)' column_type,13 ordinal_position,NULL collation_name
UNION ALL SELECT 'p0_managed_node_approval' table_name,'profile_root_acl_sha256' column_name,'binary(32)' column_type,14 ordinal_position,NULL collation_name
UNION ALL SELECT 'p0_managed_node_approval' table_name,'profile_mode' column_name,'varchar(32)' column_type,15 ordinal_position,'utf8mb4_0900_bin' collation_name
UNION ALL SELECT 'p0_managed_node_approval' table_name,'cli_artifact_sha256' column_name,'binary(32)' column_type,16 ordinal_position,NULL collation_name
UNION ALL SELECT 'p0_managed_node_approval' table_name,'cli_version' column_name,'varchar(64)' column_type,17 ordinal_position,'utf8mb4_0900_bin' collation_name
)
SELECT IF(
  (SELECT COUNT(*)=16 FROM expected_columns e JOIN information_schema.COLUMNS c
    ON BINARY c.TABLE_NAME=BINARY e.table_name AND BINARY c.COLUMN_NAME=BINARY e.column_name
    WHERE c.TABLE_SCHEMA='$CARD_BI_DEV_DATABASE' AND c.COLUMN_TYPE=e.column_type
      AND c.ORDINAL_POSITION=e.ordinal_position AND c.IS_NULLABLE='YES'
      AND c.COLUMN_DEFAULT IS NULL AND c.EXTRA='' AND c.GENERATION_EXPRESSION=''
      AND c.COLUMN_COMMENT='' AND (c.COLLATION_NAME<=>e.collation_name))
  AND (SELECT COUNT(*)=23 FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA='$CARD_BI_DEV_DATABASE' AND TABLE_NAME='p0_execution_intent')
  AND (SELECT COUNT(*)=17 FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA='$CARD_BI_DEV_DATABASE' AND TABLE_NAME='p0_managed_node_approval'),
  1,0);
")"
    if [ "$schema_ready" != '1' ]; then
        printf '%s\n' 'cardbi V2 column preflight failed' >&2
        exit 1
    fi
fi
