# 拒付 / RDR 来源离线核验（2026-11-20）

仅检索本地缓存与文档；未调用 SmartBI CLI、网络、数据库，未创建或修改 BI 资源、运行时、配置或技能。唯一写入为本文。其他聊天说法仅作线索。没有参与认证或钱包工作。

## 直接证据与结论

以下路径均相对仓库根目录。

| 目标 | 精确证据与 JSON 路径 | 结论 |
| --- | --- | --- |
| TRA_REFUSE_ORDER.PLATFORM_ORDER_ID | `raw/missing-source-field-next-20261119/columns-chargeback.json` 的 `data[].{name,resId}`：`FIELD.payment.ods.payinfo_tra_refuse_order.platform_order_id`；同目录 `refuse-field-platform_order_id.json` 为直接字段定义 | 本地证明的是 ODS 映射名 `payinfo_tra_refuse_order`，不能据此证明另一个物理库中大写表的结构完全相同 |
| 拒付 ID | 同一列目录 `data[]` 有 `id`，resId=`FIELD.payment.ods.payinfo_tra_refuse_order.id`；另有 `chargeback_reference_id` | 列存在；无主键约束、唯一性、版本生命周期或非空率证据。不能直接宣布 ID 为案件去重键 |
| 原订单关联 | `raw/missing-source-field-review-20261119/details/chargeback-sql.json` 的 `data.rawSql`：`ods.payinfo_tra_refuse_order a left join ods.app_hwhd_pay_order_seq b on a.platform_order_id=b.platform_order_id` | 既有定义确有关联；SELECT 未输出 a.id、a.platform_order_id、拒付参考号或 RRN。SQL 内部存在不等于可执行出口输出存在 |
| 案件去重 | 上述 SQL 无 DISTINCT、GROUP BY 或窗口去重；列目录有 id、chargeback_reference_id、update_time | 未证明一订单一案件，也未证明关联为一对一。应保留同订单多案件与修订可能；案件数及去重规则 unavailable，不能按订单、金额、时间或脱敏卡号合并 |
| RDR | 本次缓存名称检索未发现 `rdrRefundFlag`；`refuse-field-refund.json` 定义 refund 为“退款标识（1：已退款，2：未发起退款）” | `EXTRA_FEE_INFO.rdrRefundFlag` 的路径、类型、枚举、适用业务范围和实际 OUTPUT 均未得到本地证据支持。普通退款状态不能替代 RDR |
| 退款号 / 订单关联 | `raw/missing-source-field-next-20261119/columns-refund.json` 的 `data[].{name,resId}` 有 refund_no、order_no、refundid、transaction_id、out_refund_no；resId 前缀为 `FIELD.payment.ods.app_hwhd_pay_refund.` | 实际缓存表名是 app_hwhd_pay_refund，并非已证实的 app_hwhd_pay_refund_order。目录没有提供这些字段之间或至平台订单号的等值关联定义，不能凭名称认定 join |
| 商户 ACTIVATE_TIME | `raw/missing-source-field-review-20261119/views/Iff80808101a17d377d371c6c01a1bf6c479b3c27.fields.json` 的 `data.outputFields[]`：name=activate_time、alias=激活时间、dataType=DATETIME | 已证明为既有视图实际输出；同时输出 merchant_id、accept_org_id、pay_center_id、activate_status、create_time、center_create_time。商户激活时间与通道开通时间是不同输出 |

## 既有出口及候选参数

1. **海外商户基础信息及交易配置查询**：`Iff80808101a17d377d371c6c01a1bf6c479b3c27`。activate_time 的直接输出证据如上。`docs/operations/smartbi-cli-inventory.md` 记录参数：商户号、商户名称、受理机构号、所属渠道号、审核状态、激活状态、开通通道ID、商户创建开始日期、商户创建结束日期。候选限定为精确商户号＋受理机构号，按需开通通道ID；参数绑定仅有清单证据，未在本轮取得该视图原始条件定义。创建日期参数不是激活日期过滤。可能一商户多通道，商户维度需另验一致性；无业务值覆盖证据。
2. **海外卡交易流水查询**：`Iff80808101a17d377d371c6c01a1bf6c45e23c1e`。输出缓存 `raw/missing-source-field-review-20261119/views/<该ID>.fields.json`；既有复核文档确认 platform_order_id、original_platform_order_id、search_refer_num 等输出。直接参数缓存 `details/overseas-params.json` 的 `data.customParams[]` 提供开始日期、结束日期、商户号、通道编号、受理机构号、交易状态、交易类型等；交易类型别名列 PAY/REFUND/PREAUTH/CAPTURE/PAY_CANCEL/RV_PAY。可作为指定机构、商户、通道、短日期范围和 REFUND 类型的候选订单出口；不能代替退款底表 refund_no 的已验证 join，也不能识别 RDR。原交易引用含义证据另见 `docs/operations/missing-source-field-review-20261119.md`，关联率未验收。
3. **既有拒付视图**：`Iff8080810182d4c6d4c68a31018364d4606c50ec`。输出缓存 `raw/missing-source-field-review-20261119/views/<该ID>.fields.json`；19列不含上述案件/订单键。`details/chargeback-sql.json:data.rawSql` 引用 `PARAM.payment.card_trade_time_s`、`PARAM.payment.card_trade_time_e`，实际时间谓词为 `chargeback_time >= start - 31` 且 `< end + 1`。不能把传入单日当成只取单日；机构/支付通道过滤未在该 SQL 证明。此出口不满足拒付逐笔关联或案件去重要求。

没有定位到满足“拒付 ID＋原订单键”或“明确 RDR 标识＋退款号关联”的既有视图/报表输出。已有日报/月报引用拒付视图的结论见 `docs/operations/source-field-followup-20261119-round2.md`，不构成新字段出口。

## 搜索边界与可用性

使用 rg -l 文件名检索，再读取指定元数据；raw 检索使用 --no-ignore，补做大小写不敏感搜索，避免默认忽略 raw 导致假阴性。只对相关列目录投影字段名、对商户元数据检查输出结构；没有打印业务行或敏感值。未读取其他代理认证/钱包运行文件内容。检索无命中仅表示本次缓存范围未发现，不证明源系统不存在字段或权限被拒绝。

可用结论：商户激活时间有现成 OUTPUT；交易侧订单引用有候选出口；拒付 ID、案件去重、退款号 join 和 RDR 标识仍缺可用输出及语义/唯一性验收。所有参数仅作后续获准验证候选，本轮未执行，也没有建议创建资源绕过限制。
