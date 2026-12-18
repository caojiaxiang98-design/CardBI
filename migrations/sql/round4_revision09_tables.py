"""Frozen table DDL owned exclusively by revision 20261009_09."""

_OPTIONS = "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin"

CREATE_TABLE_SQL = (
    f"""CREATE TABLE report_input_qualification (
 qualification_id VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL,
 campaign_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 campaign_manifest_sha256 BINARY(32) NOT NULL, task7_ready_sha256 BINARY(32) NOT NULL,
 task9_handoff_sha256 BINARY(32) NOT NULL,
 source_time_state VARCHAR(32) COLLATE utf8mb4_0900_bin NOT NULL,
 confirmed_source_timezone VARCHAR(128) COLLATE utf8mb4_0900_bin NULL,
 created_at_utc DATETIME(6) NOT NULL,
 CONSTRAINT report_input_qualification PRIMARY KEY (qualification_id),
 CONSTRAINT report_input_qualification_handoff UNIQUE (campaign_id,task9_handoff_sha256),
 CONSTRAINT report_input_qualification_source_time CHECK
  (source_time_state IN ('timezone_unconfirmed','confirmed'))
) {_OPTIONS}""",
    f"""CREATE TABLE report_qualification_input (
 qualification_id VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL,
 source_resource_id VARCHAR(255) COLLATE utf8mb4_0900_bin NOT NULL,
 institution_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL, business_date DATE NOT NULL,
 input_version_id BINARY(32) NOT NULL, run_id VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL,
 raw_sha256 BINARY(32) NOT NULL, accepted_content_sha256 BINARY(32) NOT NULL,
 CONSTRAINT report_qualification_input PRIMARY KEY
  (qualification_id,source_resource_id,institution_id,business_date),
 CONSTRAINT report_qualification_input_receipt FOREIGN KEY (qualification_id)
  REFERENCES report_input_qualification(qualification_id) ON DELETE RESTRICT,
 CONSTRAINT report_qualification_input_version FOREIGN KEY (input_version_id)
  REFERENCES input_version(input_version_id) ON DELETE RESTRICT
) {_OPTIONS}""",
    f"""CREATE TABLE report_manifest (
 manifest_sha256 BINARY(32) NOT NULL,
 contract_version VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL,
 build_mode VARCHAR(16) COLLATE utf8mb4_0900_bin NOT NULL, cutoff_utc DATETIME(6) NOT NULL,
 source_time_state VARCHAR(32) COLLATE utf8mb4_0900_bin NOT NULL,
 confirmed_source_timezone VARCHAR(128) COLLATE utf8mb4_0900_bin NULL,
 qualification_id VARCHAR(64) COLLATE utf8mb4_0900_bin NULL, created_at_utc DATETIME(6) NOT NULL,
 CONSTRAINT report_manifest PRIMARY KEY (manifest_sha256),
 CONSTRAINT report_manifest_qualification FOREIGN KEY (qualification_id)
  REFERENCES report_input_qualification(qualification_id) ON DELETE RESTRICT,
 CONSTRAINT report_manifest_mode CHECK (build_mode IN ('synthetic','qualified')),
 CONSTRAINT report_manifest_source_time CHECK
  (source_time_state IN ('timezone_unconfirmed','confirmed'))
) {_OPTIONS}""",
    f"""CREATE TABLE report_manifest_input (
 manifest_sha256 BINARY(32) NOT NULL,
 source_resource_id VARCHAR(255) COLLATE utf8mb4_0900_bin NOT NULL,
 institution_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL, business_date DATE NOT NULL,
 input_version_id BINARY(32) NOT NULL, run_id VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL,
 raw_sha256 BINARY(32) NOT NULL, accepted_content_sha256 BINARY(32) NOT NULL,
 CONSTRAINT report_manifest_input PRIMARY KEY
  (manifest_sha256,source_resource_id,institution_id,business_date),
 CONSTRAINT report_manifest_input_selected_version UNIQUE (manifest_sha256,input_version_id),
 CONSTRAINT report_manifest_input_manifest FOREIGN KEY (manifest_sha256)
  REFERENCES report_manifest(manifest_sha256) ON DELETE RESTRICT,
 CONSTRAINT report_manifest_input_version FOREIGN KEY (input_version_id)
  REFERENCES input_version(input_version_id) ON DELETE RESTRICT,
 INDEX ix_report_manifest_input_version (manifest_sha256,input_version_id)
) {_OPTIONS}""",
    f"""CREATE TABLE report_manifest_dependency (
 manifest_sha256 BINARY(32) NOT NULL,
 dependency_kind VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 dependency_version VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL,
 dependency_sha256 BINARY(32) NOT NULL,
 CONSTRAINT report_manifest_dependency PRIMARY KEY (manifest_sha256,dependency_kind),
 CONSTRAINT report_manifest_dependency_manifest FOREIGN KEY (manifest_sha256)
  REFERENCES report_manifest(manifest_sha256) ON DELETE RESTRICT
) {_OPTIONS}""",
    f"""CREATE TABLE report_build (
 snapshot_id BINARY(32) NOT NULL, report_id VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL,
 manifest_sha256 BINARY(32) NOT NULL, request_sha256 BINARY(32) NOT NULL,
 build_sequence BIGINT UNSIGNED NOT NULL, build_state VARCHAR(16) COLLATE utf8mb4_0900_bin NOT NULL,
 owner_token BINARY(32) NOT NULL, safe_failure_code VARCHAR(64) COLLATE utf8mb4_0900_bin NULL,
 model_json JSON NULL, created_at_utc DATETIME(6) NOT NULL, updated_at_utc DATETIME(6) NOT NULL,
 CONSTRAINT report_build PRIMARY KEY (snapshot_id),
 CONSTRAINT report_build_sequence UNIQUE (report_id,build_sequence),
 CONSTRAINT report_build_manifest FOREIGN KEY (manifest_sha256)
  REFERENCES report_manifest(manifest_sha256) ON DELETE RESTRICT,
 CONSTRAINT report_build_state CHECK
  (build_state IN ('pending','building','validated','frozen','failed')),
 CONSTRAINT report_build_positive_sequence CHECK (build_sequence>0)
) {_OPTIONS}""",
    f"""CREATE TABLE report_build_stage (
 snapshot_id BINARY(32) NOT NULL, stage VARCHAR(16) COLLATE utf8mb4_0900_bin NOT NULL,
 stage_sha256 BINARY(32) NOT NULL, stage_state VARCHAR(16) COLLATE utf8mb4_0900_bin NOT NULL,
 record_count BIGINT UNSIGNED NOT NULL, completed_at_utc DATETIME(6) NOT NULL,
 CONSTRAINT report_build_stage PRIMARY KEY (snapshot_id,stage),
 CONSTRAINT report_build_stage_build FOREIGN KEY (snapshot_id)
  REFERENCES report_build(snapshot_id) ON DELETE RESTRICT,
 CONSTRAINT report_build_stage_name CHECK (stage IN ('dwd','dws','ads','validation')),
 CONSTRAINT report_build_stage_complete CHECK (stage_state='complete')
) {_OPTIONS}""",
    f"""CREATE TABLE dwd_card_order_fact (
 snapshot_id BINARY(32) NOT NULL, fact_id BINARY(32) NOT NULL, row_version_id BINARY(32) NOT NULL,
 candidate_key_digest BINARY(32) NOT NULL, business_date DATE NOT NULL,
 source_hour BIGINT UNSIGNED NOT NULL, institution_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 payment_channel_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 owning_channel_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 merchant_id VARCHAR(255) COLLATE utf8mb4_0900_bin NOT NULL,
 currency VARCHAR(3) COLLATE utf8mb4_0900_bin NOT NULL,
 transaction_type VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 card_type VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 bin6 VARCHAR(16) COLLATE utf8mb4_0900_bin NOT NULL,
 three_ds_tag VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 payment_type_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 response_code VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 transaction_kind VARCHAR(32) COLLATE utf8mb4_0900_bin NOT NULL,
 confirmed_event_utc DATETIME(6) NULL, amount DECIMAL(65,2) NOT NULL,
 transaction_status VARCHAR(32) COLLATE utf8mb4_0900_bin NOT NULL,
 CONSTRAINT dwd_card_order_fact PRIMARY KEY (snapshot_id,fact_id),
 CONSTRAINT dwd_fact_row_version UNIQUE (snapshot_id,row_version_id),
 CONSTRAINT dwd_fact_candidate UNIQUE (snapshot_id,candidate_key_digest),
 CONSTRAINT dwd_card_order_fact_build FOREIGN KEY (snapshot_id)
  REFERENCES report_build(snapshot_id) ON DELETE RESTRICT,
 CONSTRAINT dwd_fact_kind CHECK
  (transaction_kind IN ('consumption','return','refund','preauthorization','unknown')),
 CONSTRAINT dwd_fact_status CHECK (transaction_status IN ('成功','失败')),
 CONSTRAINT dwd_fact_hour CHECK (source_hour<=23),
 INDEX ix_dwd_snapshot_business_institution (snapshot_id,business_date,institution_id)
) {_OPTIONS}""",
    f"""CREATE TABLE dwd_fact_lineage (
 snapshot_id BINARY(32) NOT NULL, fact_id BINARY(32) NOT NULL, manifest_sha256 BINARY(32) NOT NULL,
 input_version_id BINARY(32) NOT NULL, row_version_id BINARY(32) NOT NULL,
 batch_id BIGINT UNSIGNED NOT NULL, run_id VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL,
 raw_sha256 BINARY(32) NOT NULL, observed_at_utc DATETIME(6) NOT NULL,
 committed_at_utc DATETIME(6) NOT NULL,
 CONSTRAINT dwd_fact_lineage PRIMARY KEY (snapshot_id,fact_id,input_version_id,row_version_id),
 CONSTRAINT dwd_fact_lineage_fact FOREIGN KEY (snapshot_id,fact_id)
  REFERENCES dwd_card_order_fact(snapshot_id,fact_id) ON DELETE RESTRICT,
 CONSTRAINT dwd_fact_lineage_member FOREIGN KEY (input_version_id,row_version_id)
  REFERENCES input_version_member(input_version_id,row_version_id) ON DELETE RESTRICT,
 CONSTRAINT dwd_fact_lineage_selected_input FOREIGN KEY (manifest_sha256,input_version_id)
  REFERENCES report_manifest_input(manifest_sha256,input_version_id) ON DELETE RESTRICT
) {_OPTIONS}""",
    f"""CREATE TABLE dws_transaction_cell (
 snapshot_id BINARY(32) NOT NULL, cell_sha256 BINARY(32) NOT NULL, business_date DATE NOT NULL,
 source_hour BIGINT UNSIGNED NOT NULL, institution_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 payment_channel_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 owning_channel_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 merchant_id VARCHAR(255) COLLATE utf8mb4_0900_bin NOT NULL,
 currency VARCHAR(3) COLLATE utf8mb4_0900_bin NOT NULL,
 transaction_type VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 card_type VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 bin6 VARCHAR(16) COLLATE utf8mb4_0900_bin NOT NULL,
 three_ds_tag VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 payment_type_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 response_code VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 success_count BIGINT UNSIGNED NOT NULL, failed_count BIGINT UNSIGNED NOT NULL,
 attempt_amount DECIMAL(65,2) NOT NULL, success_amount DECIMAL(65,2) NOT NULL,
 CONSTRAINT dws_transaction_cell PRIMARY KEY (snapshot_id,cell_sha256),
 CONSTRAINT dws_transaction_cell_build FOREIGN KEY (snapshot_id)
  REFERENCES report_build(snapshot_id) ON DELETE RESTRICT,
 CONSTRAINT dws_transaction_cell_hour CHECK (source_hour<=23),
 INDEX ix_dws_snapshot_business_institution (snapshot_id,business_date,institution_id),
 INDEX ix_dws_snapshot_currency (snapshot_id,currency)
) {_OPTIONS}""",
    f"""CREATE TABLE dws_card_group_cell (
 snapshot_id BINARY(32) NOT NULL, group_cell_sha256 BINARY(32) NOT NULL,
 masked_card_group VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 transaction_cell_sha256 BINARY(32) NOT NULL, success_count BIGINT UNSIGNED NOT NULL,
 failed_count BIGINT UNSIGNED NOT NULL, attempt_amount DECIMAL(65,2) NOT NULL,
 success_amount DECIMAL(65,2) NOT NULL,
 CONSTRAINT dws_card_group_cell PRIMARY KEY (snapshot_id,group_cell_sha256),
 CONSTRAINT dws_card_group_transaction_cell FOREIGN KEY (snapshot_id,transaction_cell_sha256)
  REFERENCES dws_transaction_cell(snapshot_id,cell_sha256) ON DELETE RESTRICT
) {_OPTIONS}""",
    f"""CREATE TABLE ads_report_metric (
 snapshot_id BINARY(32) NOT NULL, module_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 row_ordinal BIGINT UNSIGNED NOT NULL, window_start DATE NOT NULL, window_end DATE NOT NULL,
 group_by_key VARCHAR(255) COLLATE utf8mb4_0900_bin NOT NULL, business_date DATE NULL,
 source_hour TINYINT UNSIGNED NULL, institution_id VARCHAR(128) COLLATE utf8mb4_0900_bin NULL,
 payment_channel_id VARCHAR(128) COLLATE utf8mb4_0900_bin NULL,
 owning_channel_id VARCHAR(128) COLLATE utf8mb4_0900_bin NULL,
 merchant_id VARCHAR(255) COLLATE utf8mb4_0900_bin NULL,
 dimension_currency VARCHAR(3) COLLATE utf8mb4_0900_bin NULL,
 transaction_type VARCHAR(128) COLLATE utf8mb4_0900_bin NULL,
 card_type VARCHAR(128) COLLATE utf8mb4_0900_bin NULL, bin6 VARCHAR(16) COLLATE utf8mb4_0900_bin NULL,
 three_ds_tag VARCHAR(128) COLLATE utf8mb4_0900_bin NULL,
 payment_type_id VARCHAR(128) COLLATE utf8mb4_0900_bin NULL,
 response_code VARCHAR(128) COLLATE utf8mb4_0900_bin NULL,
 metric_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 metric_version VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL,
 currency VARCHAR(3) COLLATE utf8mb4_0900_bin NOT NULL,
 metric_state VARCHAR(16) COLLATE utf8mb4_0900_bin NOT NULL,
 count_value BIGINT UNSIGNED NULL, ratio_value DECIMAL(65,18) NULL, money_value DECIMAL(65,2) NULL,
 numerator_count BIGINT UNSIGNED NULL, denominator_count BIGINT UNSIGNED NULL, reason_codes JSON NOT NULL,
 CONSTRAINT ads_report_metric PRIMARY KEY (snapshot_id,module_id,row_ordinal,metric_id,currency),
 CONSTRAINT ads_report_metric_build FOREIGN KEY (snapshot_id)
  REFERENCES report_build(snapshot_id) ON DELETE RESTRICT,
 CONSTRAINT ads_report_metric_state CHECK (metric_state IN ('available','degraded','unavailable')),
 CONSTRAINT ads_report_metric_window CHECK (window_start<=window_end),
 CONSTRAINT ads_report_metric_hour CHECK (source_hour IS NULL OR source_hour<=23),
 INDEX ix_ads_report_metric_snapshot_metric (snapshot_id,metric_id)
) {_OPTIONS}""",
    f"""CREATE TABLE ads_report_module (
 snapshot_id BINARY(32) NOT NULL, chapter_id BIGINT UNSIGNED NOT NULL,
 chapter_title VARCHAR(255) COLLATE utf8mb4_0900_bin NOT NULL,
 module_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 module_ordinal BIGINT UNSIGNED NOT NULL,
 capability_state VARCHAR(16) COLLATE utf8mb4_0900_bin NOT NULL,
 reason_codes JSON NOT NULL, required_fields JSON NOT NULL, metric_references JSON NOT NULL,
 rows_sha256 BINARY(32) NOT NULL,
 CONSTRAINT ads_report_module PRIMARY KEY (snapshot_id,module_id),
 CONSTRAINT ads_report_module_build FOREIGN KEY (snapshot_id)
  REFERENCES report_build(snapshot_id) ON DELETE RESTRICT,
 CONSTRAINT ads_report_module_chapter CHECK (chapter_id BETWEEN 1 AND 8),
 CONSTRAINT ads_report_module_state CHECK
  (capability_state IN ('available','degraded','unavailable'))
) {_OPTIONS}""",
    f"""CREATE TABLE ads_report_conclusion (
 snapshot_id BINARY(32) NOT NULL,
 conclusion_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
 conclusion_kind VARCHAR(16) COLLATE utf8mb4_0900_bin NOT NULL,
 window_start DATE NOT NULL, window_end DATE NOT NULL,
 metric_references JSON NOT NULL, limitations JSON NOT NULL,
 CONSTRAINT ads_report_conclusion PRIMARY KEY (snapshot_id,conclusion_id),
 CONSTRAINT ads_report_conclusion_build FOREIGN KEY (snapshot_id)
  REFERENCES report_build(snapshot_id) ON DELETE RESTRICT,
 CONSTRAINT ads_report_conclusion_kind CHECK (conclusion_kind IN ('fact','needs_review')),
 CONSTRAINT ads_report_conclusion_window CHECK (window_start<=window_end)
) {_OPTIONS}""",
    f"""CREATE TABLE report_snapshot (
 snapshot_id BINARY(32) NOT NULL, report_id VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL,
 manifest_sha256 BINARY(32) NOT NULL, request_sha256 BINARY(32) NOT NULL,
 build_sequence BIGINT UNSIGNED NOT NULL, dwd_sha256 BINARY(32) NOT NULL,
 dws_sha256 BINARY(32) NOT NULL, ads_sha256 BINARY(32) NOT NULL,
 validation_sha256 BINARY(32) NOT NULL, content_sha256 BINARY(32) NOT NULL,
 model_json JSON NOT NULL, frozen_at_utc DATETIME(6) NOT NULL,
 CONSTRAINT report_snapshot PRIMARY KEY (snapshot_id),
 CONSTRAINT report_snapshot_sequence UNIQUE (report_id,build_sequence),
 CONSTRAINT report_snapshot_build FOREIGN KEY (snapshot_id)
  REFERENCES report_build(snapshot_id) ON DELETE RESTRICT,
 CONSTRAINT report_snapshot_manifest FOREIGN KEY (manifest_sha256)
  REFERENCES report_manifest(manifest_sha256) ON DELETE RESTRICT
) {_OPTIONS}""",
    f"""CREATE TABLE report_publication_pointer (
 report_id VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL, snapshot_id BINARY(32) NULL,
 revision BIGINT UNSIGNED NOT NULL, updated_at_utc DATETIME(6) NOT NULL,
 CONSTRAINT report_publication_pointer PRIMARY KEY (report_id),
 CONSTRAINT report_publication_pointer_snapshot FOREIGN KEY (snapshot_id)
  REFERENCES report_snapshot(snapshot_id) ON DELETE RESTRICT,
 CONSTRAINT report_publication_pointer_state CHECK
  ((revision=0 AND snapshot_id IS NULL) OR (revision>0 AND snapshot_id IS NOT NULL))
) {_OPTIONS}""",
    f"""CREATE TABLE report_publication_audit (
 publication_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
 report_id VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL, snapshot_id BINARY(32) NOT NULL,
 revision BIGINT UNSIGNED NOT NULL, audit_sha256 BINARY(32) NOT NULL,
 published_at_utc DATETIME(6) NOT NULL,
 CONSTRAINT report_publication_audit PRIMARY KEY (publication_id),
 CONSTRAINT report_publication_audit_snapshot_once UNIQUE (report_id,snapshot_id),
 CONSTRAINT report_publication_audit_revision UNIQUE (report_id,revision),
 CONSTRAINT report_publication_audit_snapshot FOREIGN KEY (snapshot_id)
  REFERENCES report_snapshot(snapshot_id) ON DELETE RESTRICT,
 INDEX ix_report_publication_audit_report_sequence (report_id,revision)
) {_OPTIONS}""",
)

REPORT_TABLE_NAMES = (
    "report_input_qualification",
    "report_qualification_input",
    "report_manifest",
    "report_manifest_input",
    "report_manifest_dependency",
    "report_build",
    "report_build_stage",
    "dwd_card_order_fact",
    "dwd_fact_lineage",
    "dws_transaction_cell",
    "dws_card_group_cell",
    "ads_report_metric",
    "ads_report_module",
    "ads_report_conclusion",
    "report_snapshot",
    "report_publication_pointer",
    "report_publication_audit",
)
DROP_TABLE_SQL = tuple(f"DROP TABLE {name}" for name in reversed(REPORT_TABLE_NAMES))

__all__ = ["CREATE_TABLE_SQL", "DROP_TABLE_SQL", "REPORT_TABLE_NAMES"]
