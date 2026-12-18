-- PROPOSAL ONLY: not executed, not created in SmartBI.
-- Requires single-day/single-merchant validation, unique bill IDs and source plan review.
-- Source SQL dialect is DS.payment_hw's dialect; this is not local MySQL SQL.
SELECT
  f.id AS bill_id,
  f.date_value AS date_value,
  f.merchant_id AS merchant_id,
  f.pay_accept_name AS pay_accept_name,
  f.pay_center_name AS pay_center_name,
  f.bank_type AS bank_type,
  case f.wallet_type when 1 then '支付宝香港钱包' when 2 then '支付宝跨境钱包' when 3 then '微信跨境钱包' when 4 then '微信香港钱包' when 5 then '恒生FPS-ON-US' when 6 then '恒生FPS-OFF-US' when 7 then 'MasterCard' when 8 then 'VISA' when 9 then 'Alipay(A+)' when 11 then 'AlipayHK' when 12 then 'TNG eWallet' when 13 then 'GCash' when 14 then 'DANA' when 15 then 'Kakao Pay' when 18 then 'Boost' when 23 then 'NAVER Pay' when 24 then 'Toss' when 25 then 'OCBC' when 27 then 'Hipay' when 28 then 'MyPB' when 29 then 'MPay' else cast(f.wallet_type as varchar) end as wallet_type_name,
  f.success_count AS success_count,
  (coalesce(f.success_count,0) - coalesce(f.refund_count,0)) AS net_count,
  f.refund_count AS refund_count,
  f.mch_fee_type AS currency,
  f.mch_curr_success_fee AS mch_curr_success_fee,
  f.mch_curr_refund_fee AS mch_curr_refund_fee,
  f.mch_curr_pay_net_fee AS mch_curr_pay_net_fee
FROM haiwai.fact_accbill_hw_new f
WHERE f.date_value >= ${开始日期}
  AND f.date_value <= ${结束日期}
  AND f.merchant_id IN (${商户编号})
