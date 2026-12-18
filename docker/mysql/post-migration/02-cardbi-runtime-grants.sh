#!/bin/sh
set -eu
LC_ALL=C
export LC_ALL

readonly CARD_BI_DEV_DATABASE='cardbi_dev'
readonly MIGRATION_ACCOUNT='cardbi_migration'
readonly INGESTION_ACCOUNT='cardbi_ingestion'
readonly COLLECTOR_ACCOUNT='cardbi_collector'
readonly OPERATOR_ACCOUNT='cardbi_operator'
readonly API_READ_ACCOUNT='cardbi_api_read'
readonly P0_DEFINER_ACCOUNT='cardbi_p0_definer'
readonly REPORT_DEFINER_ACCOUNT='cardbi_report_definer'

password_is_valid() {
    case "$1" in
        ''|*[!A-Za-z0-9_-]*) return 1 ;;
    esac
    password_length=${#1}
    [ "$password_length" -ge 32 ] && [ "$password_length" -le 128 ]
}

password_is_valid "${CARDBI_MYSQL_OPERATOR_PASSWORD-}" || {
    printf '%s\n' 'invalid database runtime grant password' >&2
    exit 1
}
password_is_valid "${CARDBI_MYSQL_API_READ_PASSWORD-}" || {
    printf '%s\n' 'invalid database runtime grant password' >&2
    exit 1
}

/bin/sh /cardbi-post-migration/00-cardbi-schema-preflight.sh final

MYSQL_PWD="${CARDBI_MYSQL_ROOT_PASSWORD:?missing root password}" mysql --protocol=socket --user=root <<SQL
CREATE USER IF NOT EXISTS '$OPERATOR_ACCOUNT'@'%' IDENTIFIED BY '$CARDBI_MYSQL_OPERATOR_PASSWORD';
CREATE USER IF NOT EXISTS '$API_READ_ACCOUNT'@'%' IDENTIFIED BY '$CARDBI_MYSQL_API_READ_PASSWORD';
CREATE USER IF NOT EXISTS '$P0_DEFINER_ACCOUNT'@'%' ACCOUNT LOCK;
CREATE USER IF NOT EXISTS '$REPORT_DEFINER_ACCOUNT'@'%' ACCOUNT LOCK;
ALTER USER '$P0_DEFINER_ACCOUNT'@'%' ACCOUNT LOCK;
ALTER USER '$REPORT_DEFINER_ACCOUNT'@'%' ACCOUNT LOCK;
# Also close installations bootstrapped before test migrations used their own
# definer. This account is the fixed local test identity, never a runtime role.
REVOKE IF EXISTS SET_ANY_DEFINER ON *.* FROM 'cardbi_test'@'%';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$MIGRATION_ACCOUNT'@'%';
# Revoke the complete runtime grant set before rebuilding the allowlist below.
# This removes legacy table-level UPDATE/DELETE grants instead of layering new
# grants over privileges left by an earlier CardBI release.
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$INGESTION_ACCOUNT'@'%';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$COLLECTOR_ACCOUNT'@'%';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$OPERATOR_ACCOUNT'@'%';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$API_READ_ACCOUNT'@'%';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$P0_DEFINER_ACCOUNT'@'%';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT CREATE, ALTER, DROP, INDEX, REFERENCES, CREATE ROUTINE, ALTER ROUTINE
  ON $CARD_BI_DEV_DATABASE.* TO '$MIGRATION_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE, DELETE ON $CARD_BI_DEV_DATABASE.alembic_version
  TO '$MIGRATION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.smartbi_extraction_unit TO '$MIGRATION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.smartbi_extraction_attempt TO '$MIGRATION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.smartbi_package TO '$MIGRATION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.smartbi_extraction_checkpoint TO '$MIGRATION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.smartbi_source_effect_resolution TO '$MIGRATION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.ingestion_batch TO '$MIGRATION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.ingestion_attempt TO '$MIGRATION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.input_version TO '$MIGRATION_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.p0_campaign TO '$MIGRATION_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.p0_campaign_unit TO '$MIGRATION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_execution_intent TO '$MIGRATION_ACCOUNT'@'%';
# The bootstrap/Alembic window is closed. Retain ordinary registration and
# reviewed maintenance EXECUTE only; reopen the next upgrade through preflight
# and bootstrap rather than leaving grant/journal recovery powers installed.
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.reconcile_p0_registration_evidence TO '$MIGRATION_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.assert_p0_downgrade_safe TO '$MIGRATION_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.assert_report_downgrade_safe TO '$MIGRATION_ACCOUNT'@'%';

GRANT SELECT ON $CARD_BI_DEV_DATABASE.smartbi_extraction_unit TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.alembic_version TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT INSERT (source_resource_id,institution_id,business_date,status,lease_owner,
  lease_expires_at_utc,fencing_token,created_at_utc,updated_at_utc)
  ON $CARD_BI_DEV_DATABASE.smartbi_extraction_unit TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT UPDATE (updated_at_utc) ON $CARD_BI_DEV_DATABASE.smartbi_extraction_unit
  TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.smartbi_extraction_attempt TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.smartbi_package TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.smartbi_extraction_checkpoint TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.ingestion_batch TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.ingestion_attempt TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.input_version TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.input_version_member TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_campaign TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT, UPDATE (control_state,formal_launch_consumed,smartbi_unit_id,
  smartbi_attempt_id,smartbi_package_id,input_version_id,intent_token,cli_row_count,
  cli_total_rows,parsed_row_count,manifest_raw_row_count,updated_at_utc)
  ON $CARD_BI_DEV_DATABASE.p0_campaign_unit TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.p0_execution_intent TO '$P0_DEFINER_ACCOUNT'@'%';
# Only the locked definer can change an intent's prelaunch approval/binding.
# rebind_p0_execution_intent proves zero effect under existing scope locks.
GRANT UPDATE (intent_token,approval_token,readiness_sha256,attestation_version,cli_artifact_sha256,
  cli_version,capability_profile_id,capability_profile_sha256,profile_contract,
  profile_root_identity_sha256,profile_root_acl_sha256,profile_mode,created_at_utc)
  ON $CARD_BI_DEV_DATABASE.p0_execution_intent TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.p0_managed_node_approval TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.p0_continuation_audit TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.smartbi_source_effect_resolution TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.lock_p0_authorization_scope TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.validate_p0_affected_chains TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.validate_p0_affected_chains_read_view TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.validate_p0_current_authorization_read_view TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.validate_p0_current_authorization TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.validate_p0_source_start TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.inspect_p0_continuation_decision TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.record_smartbi_source_effect_resolution TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.create_p0_execution_intent TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.evaluate_p0_execution_intent TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.recover_p0_execution_intent TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.rebind_p0_execution_intent TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.inspect_p0_rebound_intent TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.reconcile_p0_registration_evidence TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.assert_p0_downgrade_safe TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.attach_p0_source_evidence TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.attach_p0_input_evidence TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.record_p0_managed_node_approval TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.record_p0_continuation TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.inspect_p0_readiness TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.inspect_p0_readiness_definition TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.reconcile_p0_runtime_source TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.authorize_p0_dispatch TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.inspect_p0_campaign_status TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.inspect_p0_campaign_report TO '$P0_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE, DELETE ON $CARD_BI_DEV_DATABASE.ingestion_batch TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE, DELETE ON $CARD_BI_DEV_DATABASE.ingestion_attempt TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.ods_card_order_version TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.ods_card_order_conflict_version TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE, DELETE ON $CARD_BI_DEV_DATABASE.ods_card_order_current TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE, DELETE ON $CARD_BI_DEV_DATABASE.ingestion_row_finding TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.input_version TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.input_version_member TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE, DELETE ON $CARD_BI_DEV_DATABASE.ingestion_checkpoint TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE ON $CARD_BI_DEV_DATABASE.smartbi_extraction_unit TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE ON $CARD_BI_DEV_DATABASE.smartbi_extraction_attempt TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.smartbi_package TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE ON $CARD_BI_DEV_DATABASE.smartbi_extraction_checkpoint TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_campaign TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_campaign_unit TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_execution_intent TO '$INGESTION_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.attach_p0_input_evidence TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE ON $CARD_BI_DEV_DATABASE.smartbi_extraction_unit TO '$COLLECTOR_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.smartbi_extraction_attempt TO '$COLLECTOR_ACCOUNT'@'%';
GRANT UPDATE (status,safe_error_code,package_candidate_identity,package_candidate_sha256,
  orphan_candidate_name,orphan_volume_id,orphan_object_id,orphan_state,orphan_claim_owner,
  orphan_claim_token,orphan_claim_expires_at_utc,orphan_failure_code,orphan_updated_at_utc,
  orphan_kind,orphan_location,finished_at_utc,source_effect_state,source_effect_started_at_utc,
  source_effect_stopped_at_utc,source_effect_generation,source_effect_unknown_at_utc,
  source_launch_id,source_launch_pid,source_launched_at_utc)
  ON $CARD_BI_DEV_DATABASE.smartbi_extraction_attempt TO '$COLLECTOR_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.smartbi_package TO '$COLLECTOR_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE ON $CARD_BI_DEV_DATABASE.smartbi_extraction_checkpoint TO '$COLLECTOR_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.smartbi_source_effect_resolution TO '$COLLECTOR_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_campaign TO '$COLLECTOR_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_campaign_unit TO '$COLLECTOR_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_execution_intent TO '$COLLECTOR_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_managed_node_approval TO '$COLLECTOR_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_continuation_audit TO '$COLLECTOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.create_p0_execution_intent TO '$COLLECTOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.recover_p0_execution_intent TO '$COLLECTOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.validate_p0_source_start TO '$COLLECTOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.attach_p0_source_evidence TO '$COLLECTOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.reconcile_p0_runtime_source TO '$COLLECTOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.authorize_p0_dispatch TO '$COLLECTOR_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.smartbi_source_effect_resolution TO '$OPERATOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.record_smartbi_source_effect_resolution TO '$OPERATOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.record_p0_managed_node_approval TO '$OPERATOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.rebind_p0_execution_intent TO '$OPERATOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.inspect_p0_rebound_intent TO '$OPERATOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.record_p0_continuation TO '$OPERATOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.inspect_p0_continuation_decision TO '$OPERATOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.inspect_p0_readiness TO '$OPERATOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.inspect_p0_readiness_definition TO '$OPERATOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.inspect_p0_campaign_status TO '$OPERATOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.inspect_p0_campaign_report TO '$OPERATOR_ACCOUNT'@'%';

# Revision 09 report boundary. The locked definer owns the minimum table rights;
# runtime identities can only call reviewed procedures or read published views.
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.report_input_qualification TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.report_qualification_input TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.report_manifest TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.report_manifest_input TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.report_manifest_dependency TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE ON $CARD_BI_DEV_DATABASE.report_build TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.report_build_stage TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.dwd_card_order_fact TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.dwd_fact_lineage TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.dws_transaction_cell TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.dws_card_group_cell TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.ads_report_metric TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.ads_report_module TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.ads_report_conclusion TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.report_snapshot TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE ON $CARD_BI_DEV_DATABASE.report_publication_pointer TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT, INSERT ON $CARD_BI_DEV_DATABASE.report_publication_audit TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.input_version TO '$REPORT_DEFINER_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.input_version_member TO '$REPORT_DEFINER_ACCOUNT'@'%';

GRANT SELECT ON $CARD_BI_DEV_DATABASE.report_build TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.report_build_stage TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.report_snapshot TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.report_publication_pointer TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.report_publication_audit TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.report_input_qualification TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.report_qualification_input TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.input_version TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.input_version_member TO '$INGESTION_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.ods_card_order_version TO '$INGESTION_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.begin_report_build TO '$INGESTION_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.store_report_dwd TO '$INGESTION_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.store_report_dws TO '$INGESTION_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.store_report_ads TO '$INGESTION_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.validate_report_build TO '$INGESTION_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.freeze_report_snapshot TO '$INGESTION_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.fail_report_build TO '$INGESTION_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.publish_report_snapshot TO '$INGESTION_ACCOUNT'@'%';

GRANT SELECT ON $CARD_BI_DEV_DATABASE.report_input_qualification TO '$OPERATOR_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.report_qualification_input TO '$OPERATOR_ACCOUNT'@'%';
GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.register_report_qualification TO '$OPERATOR_ACCOUNT'@'%';

GRANT SELECT ON $CARD_BI_DEV_DATABASE.published_report_snapshot TO '$API_READ_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.published_report_metric TO '$API_READ_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.published_report_module TO '$API_READ_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.published_report_conclusion TO '$API_READ_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.published_transaction_detail TO '$API_READ_ACCOUNT'@'%';
GRANT SELECT ON $CARD_BI_DEV_DATABASE.published_card_group_observation TO '$API_READ_ACCOUNT'@'%';
FLUSH PRIVILEGES;
SQL
