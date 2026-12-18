-- Run only after confirming this is the intended SmartBI source database connection.
-- Replace schema/table names if the actual source metadata differs.
-- These probes return no business records. Success validates access to the named columns,
-- not access to every table, actual row visibility, or absence of write privileges.

-- Chargeback table: original-order reference.
SELECT platform_order_id
FROM ods.payinfo_tra_refuse_order
WHERE 1 = 0;

-- Order table: join key.
SELECT platform_order_id
FROM ods.app_hwhd_pay_order_seq
WHERE 1 = 0;
