-- Increment only; existing account hosts follow the checked-in deployment grants.
-- Apply with l06 (20261105_l06); worker qualification must recognize its exact head/inventory.
-- Verify these identities before applying. No accounts or credentials created.
GRANT SELECT, INSERT, UPDATE (run_id) ON `cardbi_local_validation`.`local_dashboard_run_v1` TO 'cardbi_local_control'@'172.22.0.1';
GRANT SELECT, INSERT ON `cardbi_local_validation`.`local_dashboard_run_unit_v1` TO 'cardbi_local_control'@'172.22.0.1';
GRANT INSERT ON `cardbi_local_validation`.`local_dashboard_run_event_v1` TO 'cardbi_local_control'@'172.22.0.1';
GRANT SELECT ON `cardbi_local_validation`.`local_dashboard_run_v1` TO 'cardbi_local_read'@'172.22.0.1';
GRANT SELECT ON `cardbi_local_validation`.`local_dashboard_run_unit_v1` TO 'cardbi_local_read'@'172.22.0.1';
GRANT SELECT, UPDATE ON `cardbi_local_validation`.`local_dashboard_run_v1` TO 'cardbi_local_worker'@'172.22.0.1';
GRANT SELECT, UPDATE ON `cardbi_local_validation`.`local_dashboard_run_unit_v1` TO 'cardbi_local_worker'@'172.22.0.1';
GRANT INSERT ON `cardbi_local_validation`.`local_dashboard_run_event_v1` TO 'cardbi_local_worker'@'172.22.0.1';
