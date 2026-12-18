"""Frozen non-table SQL for revision 20261009_09.

Runtime reporting code may call this boundary, but migration SQL never imports
live report models or calculation code.
"""

REPORT_DEFINER = "cardbi_report_definer"
REPORT_ROUTINES = (
    "register_report_qualification",
    "begin_report_build",
    "store_report_dwd",
    "store_report_dws",
    "store_report_ads",
    "validate_report_build",
    "freeze_report_snapshot",
    "fail_report_build",
    "publish_report_snapshot",
    "assert_report_downgrade_safe",
)
PUBLISHED_VIEWS = (
    "published_report_snapshot",
    "published_report_metric",
    "published_report_module",
    "published_report_conclusion",
    "published_transaction_detail",
    "published_card_group_observation",
)
DROP_VIEWS = tuple(f"DROP VIEW IF EXISTS {name}" for name in reversed(PUBLISHED_VIEWS))
DROP_ROUTINES = tuple(f"DROP PROCEDURE IF EXISTS {name}" for name in reversed(REPORT_ROUTINES))


def _procedure(name: str, arguments: str, access: str, body: str) -> str:
    return f"""
CREATE DEFINER='cardbi_report_definer'@'%' PROCEDURE {name}({arguments})
SQL SECURITY DEFINER {access}
BEGIN
{body}
END
"""


ASSERT_DOWNGRADE_SQL = _procedure(
    "assert_report_downgrade_safe",
    "",
    "READS SQL DATA",
    """
  IF EXISTS(SELECT 1 FROM report_input_qualification LIMIT 1)
    OR EXISTS(SELECT 1 FROM report_manifest LIMIT 1)
    OR EXISTS(SELECT 1 FROM report_build LIMIT 1)
    OR EXISTS(SELECT 1 FROM report_snapshot LIMIT 1)
    OR EXISTS(SELECT 1 FROM report_publication_audit LIMIT 1)
    OR EXISTS(SELECT 1 FROM report_publication_pointer LIMIT 1) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='REPORT_DOWNGRADE_REFUSED';
  END IF;
""",
)

REGISTER_QUALIFICATION_SQL = _procedure(
    "register_report_qualification",
    """
  IN p_qualification_id VARCHAR(64), IN p_campaign_id VARCHAR(128),
  IN p_campaign_manifest_sha256 BINARY(32), IN p_task7_ready_sha256 BINARY(32),
  IN p_task9_handoff_sha256 BINARY(32), IN p_source_time_state VARCHAR(32),
  IN p_confirmed_source_timezone VARCHAR(128), IN p_created_at_utc DATETIME(6),
  IN p_inputs JSON""",
    "MODIFIES SQL DATA",
    """
  IF p_source_time_state NOT IN ('timezone_unconfirmed','confirmed')
     OR (p_source_time_state='confirmed') <> (p_confirmed_source_timezone IS NOT NULL)
     OR JSON_TYPE(p_inputs) <> 'ARRAY' OR JSON_LENGTH(p_inputs)=0 THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='INVALID_CONTRACT';
  END IF;
  INSERT IGNORE INTO report_input_qualification(
    qualification_id,campaign_id,campaign_manifest_sha256,task7_ready_sha256,
    task9_handoff_sha256,source_time_state,confirmed_source_timezone,created_at_utc)
  VALUES(p_qualification_id,p_campaign_id,p_campaign_manifest_sha256,p_task7_ready_sha256,
         p_task9_handoff_sha256,p_source_time_state,p_confirmed_source_timezone,p_created_at_utc);
  IF NOT EXISTS(
    SELECT 1 FROM report_input_qualification WHERE qualification_id=p_qualification_id
      AND BINARY campaign_id=BINARY p_campaign_id
      AND campaign_manifest_sha256=p_campaign_manifest_sha256
      AND task7_ready_sha256=p_task7_ready_sha256
      AND task9_handoff_sha256=p_task9_handoff_sha256
      AND BINARY source_time_state=BINARY p_source_time_state
      AND confirmed_source_timezone <=> p_confirmed_source_timezone) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='INPUT_MISMATCH';
  END IF;
  INSERT IGNORE INTO report_qualification_input(
    qualification_id,source_resource_id,institution_id,business_date,input_version_id,
    run_id,raw_sha256,accepted_content_sha256)
  SELECT p_qualification_id,j.source_resource_id,j.institution_id,j.business_date,
         UNHEX(j.input_version_id),j.run_id,UNHEX(j.raw_sha256),UNHEX(j.accepted_content_sha256)
  FROM JSON_TABLE(p_inputs,'$[*]' COLUMNS(
    source_resource_id VARCHAR(255) PATH '$.source_resource_id',
    institution_id VARCHAR(128) PATH '$.institution_id',business_date DATE PATH '$.business_date',
    input_version_id CHAR(64) PATH '$.input_version_id',run_id VARCHAR(64) PATH '$.run_id',
    raw_sha256 CHAR(64) PATH '$.raw_sha256',
    accepted_content_sha256 CHAR(64) PATH '$.accepted_content_sha256')) AS j;
  IF (SELECT COUNT(*) FROM report_qualification_input
      WHERE qualification_id=p_qualification_id) <> JSON_LENGTH(p_inputs)
     OR EXISTS(
       SELECT 1 FROM JSON_TABLE(p_inputs,'$[*]' COLUMNS(
         source_resource_id VARCHAR(255) PATH '$.source_resource_id',
         institution_id VARCHAR(128) PATH '$.institution_id',business_date DATE PATH '$.business_date',
         input_version_id CHAR(64) PATH '$.input_version_id',run_id VARCHAR(64) PATH '$.run_id',
         raw_sha256 CHAR(64) PATH '$.raw_sha256',
         accepted_content_sha256 CHAR(64) PATH '$.accepted_content_sha256')) AS j
       LEFT JOIN report_qualification_input q ON q.qualification_id=p_qualification_id
        AND BINARY q.source_resource_id=BINARY j.source_resource_id
        AND BINARY q.institution_id=BINARY j.institution_id
        AND q.business_date=j.business_date AND q.input_version_id=UNHEX(j.input_version_id)
        AND BINARY q.run_id=BINARY j.run_id AND q.raw_sha256=UNHEX(j.raw_sha256)
        AND q.accepted_content_sha256=UNHEX(j.accepted_content_sha256)
       WHERE q.qualification_id IS NULL) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='INPUT_MISMATCH';
  END IF;
  SELECT qualification_id FROM report_input_qualification
   WHERE qualification_id=p_qualification_id;
""",
)

BEGIN_BUILD_SQL = _procedure(
    "begin_report_build",
    """
  IN p_snapshot_id BINARY(32), IN p_report_id VARCHAR(64),
  IN p_manifest_sha256 BINARY(32), IN p_request_sha256 BINARY(32),
  IN p_owner_token BINARY(32), IN p_contract_version VARCHAR(64),
  IN p_build_mode VARCHAR(16), IN p_cutoff_utc DATETIME(6),
  IN p_source_time_state VARCHAR(32), IN p_confirmed_source_timezone VARCHAR(128),
  IN p_qualification_id VARCHAR(64), IN p_created_at_utc DATETIME(6),
  IN p_inputs JSON, IN p_dependencies JSON""",
    "MODIFIES SQL DATA",
    """
  DECLARE v_sequence BIGINT UNSIGNED;
  IF p_build_mode NOT IN ('synthetic','qualified')
     OR JSON_TYPE(p_inputs)<>'ARRAY' OR JSON_LENGTH(p_inputs)=0
     OR JSON_TYPE(p_dependencies)<>'ARRAY' THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='INVALID_CONTRACT';
  END IF;
  IF p_build_mode='qualified' AND NOT EXISTS(
      SELECT 1 FROM report_input_qualification q
       WHERE q.qualification_id=p_qualification_id
         AND q.source_time_state=p_source_time_state
         AND q.confirmed_source_timezone <=> p_confirmed_source_timezone
         AND (SELECT COUNT(*) FROM report_qualification_input qi
               WHERE qi.qualification_id=q.qualification_id)=JSON_LENGTH(p_inputs)) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='UNQUALIFIED_INPUT';
  END IF;
  IF p_build_mode='qualified' AND EXISTS(
      SELECT 1 FROM JSON_TABLE(p_inputs,'$[*]' COLUMNS(
        source_resource_id VARCHAR(255) PATH '$.source_resource_id',
        institution_id VARCHAR(128) PATH '$.institution_id',business_date DATE PATH '$.business_date',
        input_version_id CHAR(64) PATH '$.input_version_id',run_id VARCHAR(64) PATH '$.run_id',
        raw_sha256 CHAR(64) PATH '$.raw_sha256',
        accepted_content_sha256 CHAR(64) PATH '$.accepted_content_sha256')) AS j
      LEFT JOIN report_qualification_input q ON q.qualification_id=p_qualification_id
       AND BINARY q.source_resource_id=BINARY j.source_resource_id
       AND BINARY q.institution_id=BINARY j.institution_id AND q.business_date=j.business_date
       AND q.input_version_id=UNHEX(j.input_version_id) AND BINARY q.run_id=BINARY j.run_id
       AND q.raw_sha256=UNHEX(j.raw_sha256)
       AND q.accepted_content_sha256=UNHEX(j.accepted_content_sha256)
      WHERE q.qualification_id IS NULL) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='UNQUALIFIED_INPUT';
  END IF;
  INSERT IGNORE INTO report_manifest(
    manifest_sha256,contract_version,build_mode,cutoff_utc,source_time_state,
    confirmed_source_timezone,qualification_id,created_at_utc)
  VALUES(p_manifest_sha256,p_contract_version,p_build_mode,p_cutoff_utc,p_source_time_state,
         p_confirmed_source_timezone,p_qualification_id,p_created_at_utc);
  IF NOT EXISTS(SELECT 1 FROM report_manifest WHERE manifest_sha256=p_manifest_sha256
      AND BINARY contract_version=BINARY p_contract_version AND build_mode=p_build_mode
      AND cutoff_utc=p_cutoff_utc AND source_time_state=p_source_time_state
      AND confirmed_source_timezone <=> p_confirmed_source_timezone
      AND qualification_id <=> p_qualification_id) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='INPUT_MISMATCH';
  END IF;
  INSERT IGNORE INTO report_manifest_input(
    manifest_sha256,source_resource_id,institution_id,business_date,input_version_id,
    run_id,raw_sha256,accepted_content_sha256)
  SELECT p_manifest_sha256,j.source_resource_id,j.institution_id,j.business_date,
         UNHEX(j.input_version_id),j.run_id,UNHEX(j.raw_sha256),UNHEX(j.accepted_content_sha256)
  FROM JSON_TABLE(p_inputs,'$[*]' COLUMNS(
    source_resource_id VARCHAR(255) PATH '$.source_resource_id',
    institution_id VARCHAR(128) PATH '$.institution_id',business_date DATE PATH '$.business_date',
    input_version_id CHAR(64) PATH '$.input_version_id',run_id VARCHAR(64) PATH '$.run_id',
    raw_sha256 CHAR(64) PATH '$.raw_sha256',
    accepted_content_sha256 CHAR(64) PATH '$.accepted_content_sha256')) AS j;
  INSERT IGNORE INTO report_manifest_dependency(
    manifest_sha256,dependency_kind,dependency_version,dependency_sha256)
  SELECT p_manifest_sha256,j.dependency_kind,j.dependency_version,UNHEX(j.dependency_sha256)
  FROM JSON_TABLE(p_dependencies,'$[*]' COLUMNS(
    dependency_kind VARCHAR(128) PATH '$.kind',dependency_version VARCHAR(64) PATH '$.version',
    dependency_sha256 CHAR(64) PATH '$.sha256')) AS j;
  IF (SELECT COUNT(*) FROM report_manifest_input WHERE manifest_sha256=p_manifest_sha256)
       <> JSON_LENGTH(p_inputs)
     OR (SELECT COUNT(*) FROM report_manifest_dependency WHERE manifest_sha256=p_manifest_sha256)
       <> JSON_LENGTH(p_dependencies)
     OR EXISTS(
       SELECT 1 FROM JSON_TABLE(p_inputs,'$[*]' COLUMNS(
         source_resource_id VARCHAR(255) PATH '$.source_resource_id',
         institution_id VARCHAR(128) PATH '$.institution_id',business_date DATE PATH '$.business_date',
         input_version_id CHAR(64) PATH '$.input_version_id',run_id VARCHAR(64) PATH '$.run_id',
         raw_sha256 CHAR(64) PATH '$.raw_sha256',
         accepted_content_sha256 CHAR(64) PATH '$.accepted_content_sha256')) AS j
       LEFT JOIN report_manifest_input m ON m.manifest_sha256=p_manifest_sha256
        AND BINARY m.source_resource_id=BINARY j.source_resource_id
        AND BINARY m.institution_id=BINARY j.institution_id AND m.business_date=j.business_date
        AND m.input_version_id=UNHEX(j.input_version_id) AND BINARY m.run_id=BINARY j.run_id
        AND m.raw_sha256=UNHEX(j.raw_sha256)
        AND m.accepted_content_sha256=UNHEX(j.accepted_content_sha256)
       WHERE m.manifest_sha256 IS NULL)
     OR EXISTS(
       SELECT 1 FROM JSON_TABLE(p_dependencies,'$[*]' COLUMNS(
         dependency_kind VARCHAR(128) PATH '$.kind',dependency_version VARCHAR(64) PATH '$.version',
         dependency_sha256 CHAR(64) PATH '$.sha256')) AS j
       LEFT JOIN report_manifest_dependency d ON d.manifest_sha256=p_manifest_sha256
        AND BINARY d.dependency_kind=BINARY j.dependency_kind
        AND BINARY d.dependency_version=BINARY j.dependency_version
        AND d.dependency_sha256=UNHEX(j.dependency_sha256)
       WHERE d.manifest_sha256 IS NULL) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='INPUT_MISMATCH';
  END IF;
  IF EXISTS(SELECT 1 FROM report_build WHERE snapshot_id=p_snapshot_id) THEN
    IF NOT EXISTS(SELECT 1 FROM report_build WHERE snapshot_id=p_snapshot_id
       AND BINARY report_id=BINARY p_report_id AND manifest_sha256=p_manifest_sha256
       AND request_sha256=p_request_sha256 AND owner_token=p_owner_token) THEN
      SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='INPUT_MISMATCH';
    END IF;
  ELSE
    INSERT IGNORE INTO report_publication_pointer(report_id,snapshot_id,revision,updated_at_utc)
      VALUES(p_report_id,NULL,0,p_created_at_utc);
    SELECT revision INTO v_sequence FROM report_publication_pointer
      WHERE report_id=p_report_id FOR UPDATE;
    SELECT COALESCE(MAX(build_sequence),0)+1 INTO v_sequence FROM report_build
      WHERE report_id=p_report_id;
    INSERT INTO report_build(snapshot_id,report_id,manifest_sha256,request_sha256,
      build_sequence,build_state,owner_token,safe_failure_code,created_at_utc,updated_at_utc)
    VALUES(p_snapshot_id,p_report_id,p_manifest_sha256,p_request_sha256,v_sequence,'building',
      p_owner_token,NULL,p_created_at_utc,p_created_at_utc);
  END IF;
  SELECT HEX(snapshot_id) snapshot_id,report_id,HEX(manifest_sha256) manifest_sha256,
         HEX(request_sha256) request_sha256,build_sequence,build_state
    FROM report_build WHERE snapshot_id=p_snapshot_id;
""",
)


def _store_stage(name: str, stage: str, table_sql: str) -> str:
    return _procedure(
        name,
        """
  IN p_snapshot_id BINARY(32), IN p_owner_token BINARY(32),
  IN p_stage_sha256 BINARY(32), IN p_record_count BIGINT UNSIGNED,
  IN p_payload JSON, IN p_completed_at_utc DATETIME(6)""",
        "MODIFIES SQL DATA",
        f"""
  DECLARE v_state VARCHAR(16); DECLARE v_owner BINARY(32);
  SELECT build_state,owner_token INTO v_state,v_owner FROM report_build
    WHERE snapshot_id=p_snapshot_id FOR UPDATE;
  IF v_state IS NULL OR v_owner<>p_owner_token OR v_state<>'building' THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='BUILD_FAILED';
  END IF;
  IF EXISTS(SELECT 1 FROM report_build_stage WHERE snapshot_id=p_snapshot_id AND stage='{stage}') THEN
    IF NOT EXISTS(SELECT 1 FROM report_build_stage WHERE snapshot_id=p_snapshot_id AND stage='{stage}'
       AND stage_sha256=p_stage_sha256 AND record_count=p_record_count) THEN
      SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='DIGEST_MISMATCH';
    END IF;
  ELSE
{table_sql}
    INSERT INTO report_build_stage(snapshot_id,stage,stage_sha256,stage_state,record_count,completed_at_utc)
      VALUES(p_snapshot_id,'{stage}',p_stage_sha256,'complete',p_record_count,p_completed_at_utc);
  END IF;
  SELECT stage,HEX(stage_sha256) stage_sha256,record_count FROM report_build_stage
    WHERE snapshot_id=p_snapshot_id AND stage='{stage}';
""",
    )


STORE_DWD_SQL = _store_stage(
    "store_report_dwd",
    "dwd",
    """
    INSERT IGNORE INTO dwd_card_order_fact(
      snapshot_id,fact_id,row_version_id,candidate_key_digest,business_date,source_hour,
      institution_id,payment_channel_id,owning_channel_id,merchant_id,currency,
      transaction_type,card_type,bin6,three_ds_tag,payment_type_id,response_code,
      transaction_kind,confirmed_event_utc,amount,transaction_status)
    SELECT p_snapshot_id,UNHEX(j.fact_id),UNHEX(j.row_version_id),UNHEX(j.candidate_key_digest),
      j.business_date,j.source_hour,j.institution_id,j.payment_channel_id,j.owning_channel_id,
      j.merchant_id,j.currency,j.transaction_type,j.card_type,j.bin6,j.three_ds_tag,
      j.payment_type_id,j.response_code,j.transaction_kind,j.confirmed_event_utc,j.amount,j.transaction_status
    FROM JSON_TABLE(p_payload,'$.facts[*]' COLUMNS(
      fact_id CHAR(64) PATH '$.fact_id',row_version_id CHAR(64) PATH '$.row_version_id',
      candidate_key_digest CHAR(64) PATH '$.candidate_key_digest',business_date DATE PATH '$.business_date',
      source_hour BIGINT UNSIGNED PATH '$.source_hour',institution_id VARCHAR(128) PATH '$.institution_id',
      payment_channel_id VARCHAR(128) PATH '$.payment_channel_id',owning_channel_id VARCHAR(128) PATH '$.owning_channel_id',
      merchant_id VARCHAR(255) PATH '$.merchant_id',currency CHAR(3) PATH '$.currency',
      transaction_type VARCHAR(128) PATH '$.transaction_type',card_type VARCHAR(128) PATH '$.card_type',
      bin6 VARCHAR(16) PATH '$.bin6',three_ds_tag VARCHAR(128) PATH '$.three_ds_tag',
      payment_type_id VARCHAR(128) PATH '$.payment_type_id',response_code VARCHAR(128) PATH '$.response_code',
      transaction_kind VARCHAR(32) PATH '$.transaction_kind',
      confirmed_event_utc DATETIME(6) PATH '$.confirmed_event_utc' NULL ON EMPTY,
      amount DECIMAL(65,2) PATH '$.amount',transaction_status VARCHAR(32) PATH '$.transaction_status')) AS j;
    INSERT IGNORE INTO dwd_fact_lineage(snapshot_id,fact_id,manifest_sha256,input_version_id,
      row_version_id,batch_id,run_id,raw_sha256,observed_at_utc,committed_at_utc)
    SELECT p_snapshot_id,UNHEX(j.fact_id),UNHEX(j.manifest_sha256),UNHEX(j.input_version_id),
      UNHEX(j.row_version_id),j.batch_id,j.run_id,UNHEX(j.raw_sha256),j.observed_at_utc,j.committed_at_utc
    FROM JSON_TABLE(p_payload,'$.lineage[*]' COLUMNS(
      fact_id CHAR(64) PATH '$.fact_id',manifest_sha256 CHAR(64) PATH '$.manifest_sha256',
      input_version_id CHAR(64) PATH '$.input_version_id',row_version_id CHAR(64) PATH '$.row_version_id',
      batch_id BIGINT UNSIGNED PATH '$.batch_id',run_id VARCHAR(64) PATH '$.run_id',
      raw_sha256 CHAR(64) PATH '$.raw_sha256',observed_at_utc DATETIME(6) PATH '$.observed_at_utc',
      committed_at_utc DATETIME(6) PATH '$.committed_at_utc')) AS j;
    IF (SELECT COUNT(*) FROM dwd_card_order_fact WHERE snapshot_id=p_snapshot_id)
       <> JSON_LENGTH(p_payload,'$.facts')
       OR (SELECT COUNT(*) FROM dwd_fact_lineage WHERE snapshot_id=p_snapshot_id)
       <> JSON_LENGTH(p_payload,'$.lineage')
       OR p_record_count<>JSON_LENGTH(p_payload,'$.facts') THEN
      SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='MEMBER_MISMATCH';
    END IF;
""",
)

STORE_DWS_SQL = _store_stage(
    "store_report_dws",
    "dws",
    """
    INSERT IGNORE INTO dws_transaction_cell(
      snapshot_id,cell_sha256,business_date,source_hour,institution_id,payment_channel_id,
      owning_channel_id,merchant_id,currency,transaction_type,card_type,bin6,three_ds_tag,
      payment_type_id,response_code,success_count,failed_count,attempt_amount,success_amount)
    SELECT p_snapshot_id,UNHEX(j.cell_sha256),j.business_date,j.source_hour,j.institution_id,
      j.payment_channel_id,j.owning_channel_id,j.merchant_id,j.currency,j.transaction_type,
      j.card_type,j.bin6,j.three_ds_tag,j.payment_type_id,j.response_code,j.success_count,
      j.failed_count,j.attempt_amount,j.success_amount
    FROM JSON_TABLE(p_payload,'$.cells[*]' COLUMNS(
      cell_sha256 CHAR(64) PATH '$.cell_sha256',business_date DATE PATH '$.business_date',
      source_hour BIGINT UNSIGNED PATH '$.source_hour',institution_id VARCHAR(128) PATH '$.institution_id',
      payment_channel_id VARCHAR(128) PATH '$.payment_channel_id',owning_channel_id VARCHAR(128) PATH '$.owning_channel_id',
      merchant_id VARCHAR(255) PATH '$.merchant_id',currency CHAR(3) PATH '$.currency',
      transaction_type VARCHAR(128) PATH '$.transaction_type',card_type VARCHAR(128) PATH '$.card_type',
      bin6 VARCHAR(16) PATH '$.bin6',three_ds_tag VARCHAR(128) PATH '$.three_ds_tag',
      payment_type_id VARCHAR(128) PATH '$.payment_type_id',response_code VARCHAR(128) PATH '$.response_code',
      success_count BIGINT UNSIGNED PATH '$.success_count',failed_count BIGINT UNSIGNED PATH '$.failed_count',
      attempt_amount DECIMAL(65,2) PATH '$.attempt_amount',success_amount DECIMAL(65,2) PATH '$.success_amount')) AS j;
    INSERT IGNORE INTO dws_card_group_cell(snapshot_id,group_cell_sha256,masked_card_group,
      transaction_cell_sha256,success_count,failed_count,attempt_amount,success_amount)
    SELECT p_snapshot_id,UNHEX(j.group_cell_sha256),j.masked_card_group,
      UNHEX(j.transaction_cell_sha256),j.success_count,j.failed_count,j.attempt_amount,j.success_amount
    FROM JSON_TABLE(p_payload,'$.card_groups[*]' COLUMNS(
      group_cell_sha256 CHAR(64) PATH '$.group_cell_sha256',masked_card_group VARCHAR(128) PATH '$.masked_card_group',
      transaction_cell_sha256 CHAR(64) PATH '$.transaction_cell_sha256',
      success_count BIGINT UNSIGNED PATH '$.success_count',failed_count BIGINT UNSIGNED PATH '$.failed_count',
      attempt_amount DECIMAL(65,2) PATH '$.attempt_amount',success_amount DECIMAL(65,2) PATH '$.success_amount')) AS j;
    IF (SELECT COUNT(*) FROM dws_transaction_cell WHERE snapshot_id=p_snapshot_id)
       <> JSON_LENGTH(p_payload,'$.cells') OR p_record_count<>JSON_LENGTH(p_payload,'$.cells') THEN
      SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='MEMBER_MISMATCH';
    END IF;
""",
)

STORE_ADS_SQL = _store_stage(
    "store_report_ads",
    "ads",
    """
    INSERT IGNORE INTO ads_report_module(snapshot_id,chapter_id,chapter_title,module_id,
      module_ordinal,capability_state,reason_codes,required_fields,metric_references,rows_sha256)
    SELECT p_snapshot_id,j.chapter_id,j.chapter_title,j.module_id,j.module_ordinal,
      j.capability_state,j.reason_codes,j.required_fields,j.metric_references,UNHEX(j.rows_sha256)
    FROM JSON_TABLE(p_payload,'$.modules[*]' COLUMNS(
      chapter_id BIGINT UNSIGNED PATH '$.chapter_id',chapter_title VARCHAR(255) PATH '$.chapter_title',
      module_id VARCHAR(128) PATH '$.module_id',module_ordinal BIGINT UNSIGNED PATH '$.module_ordinal',
      capability_state VARCHAR(16) PATH '$.capability_state',reason_codes JSON PATH '$.reason_codes',
      required_fields JSON PATH '$.required_fields',metric_references JSON PATH '$.metric_references',
      rows_sha256 CHAR(64) PATH '$.rows_sha256')) AS j;
    INSERT IGNORE INTO ads_report_metric(snapshot_id,module_id,row_ordinal,window_start,window_end,
      group_by_key,business_date,source_hour,institution_id,payment_channel_id,owning_channel_id,
      merchant_id,dimension_currency,transaction_type,card_type,bin6,three_ds_tag,payment_type_id,
      response_code,metric_id,metric_version,currency,metric_state,count_value,ratio_value,
      money_value,numerator_count,denominator_count,reason_codes)
    SELECT p_snapshot_id,j.module_id,j.row_ordinal,j.window_start,j.window_end,j.group_by_key,
      j.business_date,j.source_hour,j.institution_id,j.payment_channel_id,j.owning_channel_id,
      j.merchant_id,j.dimension_currency,j.transaction_type,j.card_type,j.bin6,j.three_ds_tag,
      j.payment_type_id,j.response_code,j.metric_id,j.metric_version,j.currency,j.metric_state,
      j.count_value,j.ratio_value,j.money_value,j.numerator_count,j.denominator_count,j.reason_codes
    FROM JSON_TABLE(p_payload,'$.metrics[*]' COLUMNS(
      module_id VARCHAR(128) PATH '$.module_id',row_ordinal BIGINT UNSIGNED PATH '$.row_ordinal',
      window_start DATE PATH '$.window_start',window_end DATE PATH '$.window_end',
      group_by_key VARCHAR(255) PATH '$.group_by_key',business_date DATE PATH '$.business_date' NULL ON EMPTY,
      source_hour TINYINT UNSIGNED PATH '$.source_hour' NULL ON EMPTY,
      institution_id VARCHAR(128) PATH '$.institution_id' NULL ON EMPTY,
      payment_channel_id VARCHAR(128) PATH '$.payment_channel_id' NULL ON EMPTY,
      owning_channel_id VARCHAR(128) PATH '$.owning_channel_id' NULL ON EMPTY,
      merchant_id VARCHAR(255) PATH '$.merchant_id' NULL ON EMPTY,
      dimension_currency CHAR(3) PATH '$.dimension_currency' NULL ON EMPTY,
      transaction_type VARCHAR(128) PATH '$.transaction_type' NULL ON EMPTY,
      card_type VARCHAR(128) PATH '$.card_type' NULL ON EMPTY,bin6 VARCHAR(16) PATH '$.bin6' NULL ON EMPTY,
      three_ds_tag VARCHAR(128) PATH '$.three_ds_tag' NULL ON EMPTY,
      payment_type_id VARCHAR(128) PATH '$.payment_type_id' NULL ON EMPTY,
      response_code VARCHAR(128) PATH '$.response_code' NULL ON EMPTY,
      metric_id VARCHAR(128) PATH '$.metric_id',metric_version VARCHAR(64) PATH '$.metric_version',
      currency CHAR(3) PATH '$.currency',metric_state VARCHAR(16) PATH '$.metric_state',
      count_value BIGINT UNSIGNED PATH '$.count_value' NULL ON EMPTY,
      ratio_value DECIMAL(65,18) PATH '$.ratio_value' NULL ON EMPTY,
      money_value DECIMAL(65,2) PATH '$.money_value' NULL ON EMPTY,
      numerator_count BIGINT UNSIGNED PATH '$.numerator_count' NULL ON EMPTY,
      denominator_count BIGINT UNSIGNED PATH '$.denominator_count' NULL ON EMPTY,
      reason_codes JSON PATH '$.reason_codes')) AS j;
    INSERT IGNORE INTO ads_report_conclusion(snapshot_id,conclusion_id,conclusion_kind,
      window_start,window_end,metric_references,limitations)
    SELECT p_snapshot_id,j.conclusion_id,j.conclusion_kind,j.window_start,j.window_end,
      j.metric_references,j.limitations
    FROM JSON_TABLE(p_payload,'$.conclusions[*]' COLUMNS(
      conclusion_id VARCHAR(128) PATH '$.conclusion_id',conclusion_kind VARCHAR(16) PATH '$.conclusion_kind',
      window_start DATE PATH '$.window_start',window_end DATE PATH '$.window_end',
      metric_references JSON PATH '$.metric_references',limitations JSON PATH '$.limitations')) AS j;
    IF (SELECT COUNT(*) FROM ads_report_module WHERE snapshot_id=p_snapshot_id)
       <> JSON_LENGTH(p_payload,'$.modules')
       OR (SELECT COUNT(*) FROM ads_report_metric WHERE snapshot_id=p_snapshot_id)
       <> JSON_LENGTH(p_payload,'$.metrics')
       OR (SELECT COUNT(*) FROM ads_report_conclusion WHERE snapshot_id=p_snapshot_id)
       <> JSON_LENGTH(p_payload,'$.conclusions')
       OR p_record_count<>JSON_LENGTH(p_payload,'$.metrics') THEN
      SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='MEMBER_MISMATCH';
    END IF;
    UPDATE report_build SET model_json=JSON_EXTRACT(p_payload,'$.model')
      WHERE snapshot_id=p_snapshot_id;
""",
)

VALIDATE_SQL = _procedure(
    "validate_report_build",
    """
  IN p_snapshot_id BINARY(32), IN p_owner_token BINARY(32),
  IN p_dwd_sha256 BINARY(32), IN p_dws_sha256 BINARY(32), IN p_ads_sha256 BINARY(32),
  IN p_validation_sha256 BINARY(32), IN p_passed BOOLEAN, IN p_completed_at_utc DATETIME(6)""",
    "MODIFIES SQL DATA",
    """
  DECLARE v_state VARCHAR(16); DECLARE v_owner BINARY(32);
  SELECT build_state,owner_token INTO v_state,v_owner FROM report_build
    WHERE snapshot_id=p_snapshot_id FOR UPDATE;
  IF v_owner<>p_owner_token OR v_state NOT IN ('building','validated') OR p_passed<>1
     OR NOT EXISTS(SELECT 1 FROM report_build_stage WHERE snapshot_id=p_snapshot_id AND stage='dwd' AND stage_sha256=p_dwd_sha256)
     OR NOT EXISTS(SELECT 1 FROM report_build_stage WHERE snapshot_id=p_snapshot_id AND stage='dws' AND stage_sha256=p_dws_sha256)
     OR NOT EXISTS(SELECT 1 FROM report_build_stage WHERE snapshot_id=p_snapshot_id AND stage='ads' AND stage_sha256=p_ads_sha256) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='VALIDATION_FAILED';
  END IF;
  INSERT IGNORE INTO report_build_stage(snapshot_id,stage,stage_sha256,stage_state,record_count,completed_at_utc)
    VALUES(p_snapshot_id,'validation',p_validation_sha256,'complete',1,p_completed_at_utc);
  IF NOT EXISTS(SELECT 1 FROM report_build_stage WHERE snapshot_id=p_snapshot_id
      AND stage='validation' AND stage_sha256=p_validation_sha256) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='DIGEST_MISMATCH';
  END IF;
  UPDATE report_build SET build_state='validated',updated_at_utc=p_completed_at_utc
    WHERE snapshot_id=p_snapshot_id AND build_state='building';
  SELECT build_state FROM report_build WHERE snapshot_id=p_snapshot_id;
""",
)

FREEZE_SQL = _procedure(
    "freeze_report_snapshot",
    """
  IN p_snapshot_id BINARY(32), IN p_owner_token BINARY(32),
  IN p_content_sha256 BINARY(32), IN p_frozen_at_utc DATETIME(6)""",
    "MODIFIES SQL DATA",
    """
  DECLARE v_state VARCHAR(16); DECLARE v_owner BINARY(32);
  SELECT build_state,owner_token INTO v_state,v_owner FROM report_build
    WHERE snapshot_id=p_snapshot_id FOR UPDATE;
  IF v_owner<>p_owner_token OR v_state NOT IN ('validated','frozen')
     OR (SELECT COUNT(*) FROM report_build_stage WHERE snapshot_id=p_snapshot_id)<>4
     OR NOT EXISTS(SELECT 1 FROM report_build WHERE snapshot_id=p_snapshot_id
                    AND model_json IS NOT NULL) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='MISSING_EVIDENCE';
  END IF;
  INSERT IGNORE INTO report_snapshot(snapshot_id,report_id,manifest_sha256,request_sha256,
    build_sequence,dwd_sha256,dws_sha256,ads_sha256,validation_sha256,content_sha256,
    model_json,frozen_at_utc)
  SELECT b.snapshot_id,b.report_id,b.manifest_sha256,b.request_sha256,b.build_sequence,
    MAX(CASE WHEN s.stage='dwd' THEN s.stage_sha256 END),
    MAX(CASE WHEN s.stage='dws' THEN s.stage_sha256 END),
    MAX(CASE WHEN s.stage='ads' THEN s.stage_sha256 END),
    MAX(CASE WHEN s.stage='validation' THEN s.stage_sha256 END),
    p_content_sha256,b.model_json,p_frozen_at_utc
  FROM report_build b JOIN report_build_stage s ON s.snapshot_id=b.snapshot_id
  WHERE b.snapshot_id=p_snapshot_id GROUP BY b.snapshot_id,b.report_id,b.manifest_sha256,
    b.request_sha256,b.build_sequence;
  IF NOT EXISTS(SELECT 1 FROM report_snapshot WHERE snapshot_id=p_snapshot_id
      AND content_sha256=p_content_sha256) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='DIGEST_MISMATCH';
  END IF;
  UPDATE report_build SET build_state='frozen',updated_at_utc=p_frozen_at_utc
    WHERE snapshot_id=p_snapshot_id AND build_state='validated';
  SELECT HEX(content_sha256) content_sha256,model_json FROM report_snapshot
    WHERE snapshot_id=p_snapshot_id;
""",
)

FAIL_SQL = _procedure(
    "fail_report_build",
    """
  IN p_snapshot_id BINARY(32), IN p_owner_token BINARY(32),
  IN p_safe_failure_code VARCHAR(64), IN p_failed_at_utc DATETIME(6)""",
    "MODIFIES SQL DATA",
    """
  UPDATE report_build SET build_state='failed',safe_failure_code=p_safe_failure_code,
    updated_at_utc=p_failed_at_utc WHERE snapshot_id=p_snapshot_id
    AND owner_token=p_owner_token AND build_state IN ('pending','building','validated');
  IF ROW_COUNT()=0 AND NOT EXISTS(SELECT 1 FROM report_build WHERE snapshot_id=p_snapshot_id
      AND owner_token=p_owner_token AND build_state='failed' AND safe_failure_code=p_safe_failure_code) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='BUILD_FAILED';
  END IF;
""",
)

PUBLISH_SQL = _procedure(
    "publish_report_snapshot",
    """
  IN p_report_id VARCHAR(64), IN p_snapshot_id BINARY(32),
  IN p_expected_snapshot_id BINARY(32), IN p_expected_revision BIGINT UNSIGNED,
  IN p_audit_sha256 BINARY(32), IN p_published_at_utc DATETIME(6)""",
    "MODIFIES SQL DATA",
    """
  DECLARE v_snapshot BINARY(32); DECLARE v_revision BIGINT UNSIGNED;
  DECLARE v_candidate_sequence BIGINT UNSIGNED; DECLARE v_current_sequence BIGINT UNSIGNED;
  SELECT snapshot_id,revision INTO v_snapshot,v_revision FROM report_publication_pointer
    WHERE report_id=p_report_id FOR UPDATE;
  IF EXISTS(SELECT 1 FROM report_publication_audit WHERE report_id=p_report_id
       AND snapshot_id=p_snapshot_id) THEN
    IF NOT EXISTS(SELECT 1 FROM report_publication_audit WHERE report_id=p_report_id
        AND snapshot_id=p_snapshot_id AND audit_sha256=p_audit_sha256) THEN
      SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='PUBLICATION_CONFLICT';
    END IF;
  ELSE
    IF v_revision<>p_expected_revision OR NOT (v_snapshot <=> p_expected_snapshot_id) THEN
      SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='PUBLICATION_CONFLICT';
    END IF;
    SELECT build_sequence INTO v_candidate_sequence FROM report_snapshot
      WHERE snapshot_id=p_snapshot_id AND report_id=p_report_id FOR UPDATE;
    IF v_candidate_sequence IS NULL THEN
      SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='MISSING_EVIDENCE';
    END IF;
    SET v_current_sequence=0;
    IF v_snapshot IS NOT NULL THEN
      SELECT build_sequence INTO v_current_sequence FROM report_snapshot WHERE snapshot_id=v_snapshot;
    END IF;
    IF v_candidate_sequence<=v_current_sequence OR v_revision=18446744073709551615 THEN
      SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='PUBLICATION_CONFLICT';
    END IF;
    UPDATE report_publication_pointer SET snapshot_id=p_snapshot_id,revision=v_revision+1,
      updated_at_utc=p_published_at_utc WHERE report_id=p_report_id AND revision=v_revision;
    INSERT INTO report_publication_audit(report_id,snapshot_id,revision,audit_sha256,published_at_utc)
      VALUES(p_report_id,p_snapshot_id,v_revision+1,p_audit_sha256,p_published_at_utc);
  END IF;
  SELECT report_id,HEX(snapshot_id) snapshot_id,revision,HEX(audit_sha256) audit_sha256
    FROM report_publication_audit WHERE report_id=p_report_id AND snapshot_id=p_snapshot_id;
""",
)

REPORT_ROUTINE_SQL = (
    REGISTER_QUALIFICATION_SQL,
    BEGIN_BUILD_SQL,
    STORE_DWD_SQL,
    STORE_DWS_SQL,
    STORE_ADS_SQL,
    VALIDATE_SQL,
    FREEZE_SQL,
    FAIL_SQL,
    PUBLISH_SQL,
    ASSERT_DOWNGRADE_SQL,
)

PUBLISHED_VIEW_SQL = (
    """CREATE DEFINER='cardbi_report_definer'@'%' SQL SECURITY DEFINER VIEW published_report_snapshot AS
    SELECT s.snapshot_id,s.report_id,s.manifest_sha256,s.request_sha256,s.build_sequence,
           s.content_sha256,s.model_json,s.frozen_at_utc,a.revision,a.published_at_utc
    FROM report_snapshot s JOIN report_publication_audit a
      ON a.report_id=s.report_id AND a.snapshot_id=s.snapshot_id""",
    """CREATE DEFINER='cardbi_report_definer'@'%' SQL SECURITY DEFINER VIEW published_report_metric AS
    SELECT m.* FROM ads_report_metric m JOIN report_snapshot s ON s.snapshot_id=m.snapshot_id
    JOIN report_publication_audit a ON a.report_id=s.report_id AND a.snapshot_id=s.snapshot_id""",
    """CREATE DEFINER='cardbi_report_definer'@'%' SQL SECURITY DEFINER VIEW published_report_module AS
    SELECT m.* FROM ads_report_module m JOIN report_snapshot s ON s.snapshot_id=m.snapshot_id
    JOIN report_publication_audit a ON a.report_id=s.report_id AND a.snapshot_id=s.snapshot_id""",
    """CREATE DEFINER='cardbi_report_definer'@'%' SQL SECURITY DEFINER VIEW published_report_conclusion AS
    SELECT c.* FROM ads_report_conclusion c JOIN report_snapshot s ON s.snapshot_id=c.snapshot_id
    JOIN report_publication_audit a ON a.report_id=s.report_id AND a.snapshot_id=s.snapshot_id""",
    """CREATE DEFINER='cardbi_report_definer'@'%' SQL SECURITY DEFINER VIEW published_transaction_detail AS
    SELECT f.snapshot_id,f.fact_id,f.business_date,f.source_hour,f.institution_id,
      f.payment_channel_id,f.owning_channel_id,f.merchant_id,f.currency,f.transaction_type,
      f.card_type,f.bin6,f.three_ds_tag,f.payment_type_id,f.response_code,f.transaction_kind,
      f.confirmed_event_utc,f.amount,f.transaction_status
    FROM dwd_card_order_fact f JOIN report_snapshot s ON s.snapshot_id=f.snapshot_id
    JOIN report_publication_audit a ON a.report_id=s.report_id AND a.snapshot_id=s.snapshot_id""",
    """CREATE DEFINER='cardbi_report_definer'@'%' SQL SECURITY DEFINER VIEW published_card_group_observation AS
    SELECT g.snapshot_id,g.group_cell_sha256,g.masked_card_group,g.transaction_cell_sha256,
      c.business_date,c.source_hour,c.institution_id,c.payment_channel_id,c.owning_channel_id,
      c.merchant_id,c.currency,c.transaction_type,c.card_type,c.bin6,c.three_ds_tag,
      c.payment_type_id,c.response_code,g.success_count,g.failed_count,g.attempt_amount,g.success_amount
    FROM dws_card_group_cell g JOIN dws_transaction_cell c ON c.snapshot_id=g.snapshot_id
      AND c.cell_sha256=g.transaction_cell_sha256 JOIN report_snapshot s ON s.snapshot_id=g.snapshot_id
    JOIN report_publication_audit a ON a.report_id=s.report_id AND a.snapshot_id=s.snapshot_id""",
)

__all__ = [
    "ASSERT_DOWNGRADE_SQL",
    "DROP_ROUTINES",
    "DROP_VIEWS",
    "PUBLISHED_VIEW_SQL",
    "PUBLISHED_VIEWS",
    "REPORT_DEFINER",
    "REPORT_ROUTINES",
    "REPORT_ROUTINE_SQL",
]
