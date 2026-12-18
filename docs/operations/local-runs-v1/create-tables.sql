-- Review DDL for local head 20261105_l06 after 20261026_l05.
-- Deploy through the injected-connection l06 migration; do not manually stamp.
USE `cardbi_local_validation`;

CREATE TABLE local_dashboard_run_v1 (
	run_id VARCHAR(32) COLLATE utf8mb4_0900_bin NOT NULL, 
	actor_ref VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL, 
	idempotency_key_sha256 VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL, 
	payload_sha256 VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL, 
	window_start DATE NOT NULL, 
	window_end DATE NOT NULL, 
	institution_ids JSON NOT NULL, 
	state VARCHAR(16) COLLATE utf8mb4_0900_bin NOT NULL, 
	owner VARCHAR(32) COLLATE utf8mb4_0900_bin, 
	fence BIGINT UNSIGNED NOT NULL, 
	lease_seconds INTEGER UNSIGNED NOT NULL, 
	lease_expires_at_utc DATETIME(6), 
	created_at_utc DATETIME(6) NOT NULL, 
	updated_at_utc DATETIME(6) NOT NULL, 
	report_id VARCHAR(64) COLLATE utf8mb4_0900_bin, 
	safe_error VARCHAR(64) COLLATE utf8mb4_0900_bin, 
	parent_run_id VARCHAR(32) COLLATE utf8mb4_0900_bin, 
	PRIMARY KEY (run_id), 
	CONSTRAINT uq_ldrun_actor_key UNIQUE (actor_ref, idempotency_key_sha256), 
	CONSTRAINT ck_ldrun_state CHECK (state IN ('queued','running','ready','failed','unknown')), 
	CONSTRAINT ck_ldrun_window CHECK (window_start<=window_end), 
	CONSTRAINT ck_ldrun_lease_seconds CHECK (lease_seconds>=5 AND lease_seconds<=300), 
	CONSTRAINT ck_ldrun_lease CHECK ((state='running' AND owner IS NOT NULL AND lease_expires_at_utc IS NOT NULL) OR (state<>'running' AND owner IS NULL AND lease_expires_at_utc IS NULL)), 
	CONSTRAINT ck_ldrun_ready CHECK (state<>'ready' OR report_id IS NOT NULL)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE INDEX ix_ldrun_actor ON local_dashboard_run_v1 (actor_ref, created_at_utc);

CREATE INDEX ix_ldrun_claim ON local_dashboard_run_v1 (state, created_at_utc, run_id);

CREATE TABLE local_dashboard_run_unit_v1 (
	unit_id VARCHAR(32) COLLATE utf8mb4_0900_bin NOT NULL, 
	run_id VARCHAR(32) COLLATE utf8mb4_0900_bin NOT NULL, 
	attempt_id VARCHAR(32) COLLATE utf8mb4_0900_bin NOT NULL, 
	institution_id VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL, 
	business_date DATE NOT NULL, 
	state VARCHAR(16) COLLATE utf8mb4_0900_bin NOT NULL, 
	prior_attempt_id VARCHAR(32) COLLATE utf8mb4_0900_bin, 
	reused_attempt_id VARCHAR(32) COLLATE utf8mb4_0900_bin, 
	raw_sha256 VARCHAR(64) COLLATE utf8mb4_0900_bin, 
	safe_error VARCHAR(64) COLLATE utf8mb4_0900_bin, 
	source_slot INTEGER, 
	reserved_at_utc DATETIME(6), 
	PRIMARY KEY (unit_id), 
	CONSTRAINT uq_ldunit_attempt UNIQUE (attempt_id), 
	CONSTRAINT uq_ldunit_scope UNIQUE (run_id, institution_id, business_date), 
	CONSTRAINT uq_ldunit_slot UNIQUE (institution_id, business_date, source_slot), 
	CONSTRAINT ck_ldunit_state CHECK (state IN ('pending','reserved','reused','ready','failed','unknown')), 
	CONSTRAINT ck_ldunit_slot CHECK (source_slot IS NULL OR source_slot=1), 
	CONSTRAINT ck_ldunit_reserved CHECK (state<>'reserved' OR (source_slot=1 AND reserved_at_utc IS NOT NULL)), 
	CONSTRAINT ck_ldunit_raw CHECK ((state<>'ready' AND state<>'reused') OR raw_sha256 IS NOT NULL), 
	CONSTRAINT fk_ldunit_run FOREIGN KEY(run_id) REFERENCES local_dashboard_run_v1 (run_id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE local_dashboard_run_event_v1 (
	event_id VARCHAR(32) COLLATE utf8mb4_0900_bin NOT NULL, 
	run_id VARCHAR(32) COLLATE utf8mb4_0900_bin NOT NULL, 
	unit_id VARCHAR(32) COLLATE utf8mb4_0900_bin, 
	actor_ref VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL, 
	action VARCHAR(64) COLLATE utf8mb4_0900_bin NOT NULL, 
	created_at_utc DATETIME(6) NOT NULL, 
	PRIMARY KEY (event_id), 
	CONSTRAINT fk_ldevent_run FOREIGN KEY(run_id) REFERENCES local_dashboard_run_v1 (run_id), 
	CONSTRAINT fk_ldevent_unit FOREIGN KEY(unit_id) REFERENCES local_dashboard_run_unit_v1 (unit_id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE INDEX ix_ldevent_run ON local_dashboard_run_event_v1 (run_id, created_at_utc);

CREATE INDEX ix_ldevent_unit ON local_dashboard_run_event_v1 (unit_id);
