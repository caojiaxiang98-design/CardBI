# 长图缺失来源字段复核

核对日期为 2026-11-19，CLI 账号别名为 `cardbi-v220`。本轮负责来源字段证据，采集实现及源端总行数问题由主代理处理。

## 核对范围与证据

从 `smartbi-cli-inventory.md` 的准确资源 ID 出发，对清单内 122 个业务视图执行 `businessView meta --only fields`，122 个均成功，共取得 1,375 个输出字段条目（包含不同视图的同名字段）。另读取四份已有视图的 SQL 定义元数据、参数元数据、两个业务对象的目录、17 个属性元数据和两份既有报表血缘。SQL 定义仅用于核对字段来源和过滤条件。

本轮业务行查询数为 0，执行 SQL 数为 0。证据位于 [RAW 复核目录](../../raw/missing-source-field-review-20261119/)。本轮写入范围为该目录及本文，采集配置与生产代码由主代理继续维护。

| 证据 | 内容 |
| --- | --- |
| `field-index.json` | 每个视图的准确 ID、名称、字段名称、别名、类型、CLI 状态、原始响应 SHA256 |
| `views/<view-id>.fields.json` | 122 份原始输出字段响应 |
| `details/overseas-sql.json`、`chargeback-sql.json`、`order2-sql.json`、`failure-sql.json` | 既有视图的只读 SQL 定义元数据 |
| `details/overseas-params.json` | 精确查询参数及交易状态别名 |
| `details/order-object-children.json` | 卡交易流水业务对象的 98 个属性目录 |
| `details/qr-object-children.json` | QR 业务对象的 12 个属性目录 |
| `attributes/*.json` | 候选字段含义的直接元数据，包括 Token、通知状态和检索参考号 |
| `details/chargeback-*-lineage.json` | 拒付与欺诈日报、月报的实际上游资源 |
| `detail-manifest.json`、`attribute-search-manifest.json` | 补查操作、资源 ID、状态及响应摘要 |
| `review-summary.json` | 汇总、只读观察时的采集配置摘要及关键语义冲突 |
| `findings.json` | 各需求的字段确认状态、语义待核状态、样本状态和证据文件引用 |

先前受限执行环境中的字段读取返回非零状态，未据此判断字段不存在。切换到获准的本机执行环境后，准确 ID 的元数据读取成功。原始响应保留 UTF-8，中文别名按 UTF-8 核对。

## 需求与字段对应

下表的字段确认仅证明元数据的输出结构和含义。具体机构、通道和日期的有值覆盖仍需后续独立验收。

| 需求 | 候选视图 ID / 对象 ID | 实际输出字段 | 关联键 | 元数据新证据 | 结论 |
| --- | --- | --- | --- | --- | --- |
| 1371 商户与原始失败响应 | `Iff80808101a17d377d371c6c01a1bf6c45e23c1e` 海外卡交易流水查询 | `merchant_id` 商户号、`merchant_name` 商户名称、`thi_code` 响应码、`thi_msg` 响应描述、`risk_code` 风控响应码、`risk_msg` 风控响应信息；范围字段 `org_id`、`pay_center_id`、`trade_date` | `platform_order_id` 系统参考号，`mch_order_id` 系统流水号 | `views/<id>.fields.json` 输出 48 字段；参数目录含通道编号、受理机构号、起止日期 | **字段含义已确认**。1371 历史目标期无记录的状态保留，未新增该通道业务样本。失败分类规则仍待核 |
| 1371 未支付状态 | 同上；补充 `BIZOBJ.payment_hw.海外-（码交易）线上线下交易统计.海外-线上线下交易统计` | 流水 `trade_state`、`trade_state_name`；QR 对象有交易状态、支付通道 ID、交易时间、交易笔数 | 流水有订单键，QR 对象为汇总属性 | `details/overseas-sql.json` 明确 1=初始、2=成功、3=失败；`attributes/qr-state.json` 未说明枚举；QR 对象 12 字段无商户和失败响应 | **未支付映射待核**。初始状态不能自动等同长图的 Unpaid。QR 业务对象的可执行视图仍待定位 |
| 拒付 RRN | 拒付侧 `Iff8080810182d4c6d4c68a31018364d4606c50ec`；交易侧 `Iff80808101a17d377d371c6c01a1bf6c45e23c1e` | 拒付侧无 RRN；交易侧 `search_refer_num` 别名检索参考号，`acquirer_ref_no` 别名收单参考号 | 交易侧订单键存在，拒付侧输出缺原订单键 | `attributes/search_refer_num.json` 明确“卡组织检索参考号”；`attributes/acquirer_ref_no.json` 为“收单参考号” | **交易侧检索参考号含义确认，拒付侧缺字段**。卡组织检索参考号是长图 RRN 的候选，须通过事件关联验收。两种参考号分别记录 |
| 拒付原订单号、支付通道 ID 和受理机构 | `Iff8080810182d4c6d4c68a31018364d4606c50ec` | 当前 19 个输出字段含渠道编号、商户号、交易时间、拒付时间、原因等；无原订单号、支付通道 ID、受理机构号 | 定义内部 `a.platform_order_id=b.platform_order_id`，未输出 | `details/chargeback-sql.json` 内部关联确认；`a.channel_id` 关联 `ods.payinfo_cms_channel`；两份拒付日报/月报血缘仍指向此视图 | **内部关联已确认，所需输出字段仍缺失**。渠道编号不能映射为支付通道 ID。当前视图可读取元数据，缺项应登记为输出缺失 |
| 退款等订单的原交易关联 | `Iff80808101a17d377d371c6c01a1bf6c45e23c1e`；属性 `BIZATTR.payment_hw.卡交易流水.original_platform_order_id` | `original_platform_order_id` 原系统参考号 | 对原交易 `platform_order_id` 的关联候选 | 属性描述明确“原交易流水号（OrderId），用于退款，撤销和原授权完成订单” | **原交易引用语义已确认**，可供主代理后续验证退款等关联；尚不能补上拒付事件侧缺失的键 |
| 香港 WP 的 RDR 标识 | 交易候选同上；钱包日结候选 `Iff808081019fb209b2094185019ff9315332602a`、`Iff80808101a17d377d371c6c01a1bf6c494c3c30` | 流水有交易类型、原交易键、冲正标识；日结有退款笔数、金额及钱包类型，未见明确 RDR 字段 | 逐笔退款可候选使用原交易键，日结为汇总粒度 | 122 份字段列表中未确认明确 RDR 标识；原交易键用途得到属性证据支持 | **RDR 字段待定位**。普通退款、冲正、钱包类型均不足以确定 Visa RDR |
| 3DS 认证结果、未完成原因和原订单 | `Iff80808101836a1f6a1fe2e5018383a6702c4dc0` 刷卡交易订单2；补充卡交易流水业务对象 | 订单2有系统参考号、系统流水号、3DS 交易标签、3DS 费用和交易状态；对象 `threeds_tag` | 订单2订单键可用，独立认证事件键缺失 | `attributes/threeds_tag.json` 明确 0=非3DS、1=3DS；122 个视图未见可确认的认证阶段／结果输出。失败新增原因视图输出 `platform_order_id`、`new_trade_msg` | **3DS 标签及订单键已确认**。PENDING / REJECTED / FAILED 等认证结果、ECI、Challenge 及原因仍待定位。普通失败消息保留为原始失败响应候选 |
| 失败新增响应关联 | `Iff8080810196434843481cd30197c50541ab6742` | `merchant_id`、`merchant_name`、`biz_date`、`new_trade_msg`、`platform_order_id` | `platform_order_id` | `details/failure-sql.json` 显示 `fld_n3=1` 的风控文案，否则取 `fld_s7`；限定 `center_id` 为 10002571、10002526，且失败、非冲正 | **字段及限定范围确认**。不可直接推为所有通道的 3DS 原因分类，1388 与1261的覆盖和关联沿用既有验收状态 |
| 稳定卡 Token | `Iff80808101a17d377d371c6c01a1bf6c45e23c1e`；属性 `BIZATTR.payment_hw.卡交易流水.wallyt_token_id` | 视图输出 `wallyt_token_id`，别名“BDO 商户号”；业务属性描述“进行消费的Token” | 有同一订单键，可供将来评估 Token 与商户、通道的关系 | `attributes/wallyt_token_id.json` 与视图字段别名存在语义冲突；定义直接取 `o.wallyt_token_id` | **候选保留，稳定性未确认**。属性描述支持继续调查 Token，视图别名存在冲突。跨商户作用域、空值覆盖及一对一卡片关系均未验证 |
| BIN 对应发卡行、国家和卡产品 | 订单2 `Iff80808101836a1f6a1fe2e5018383a6702c4dc0`；流水 `Iff80808101a17d377d371c6c01a1bf6c45e23c1e` | 订单2有卡号前六位、卡类型；流水 `card_type` 的别名为卡组织 | 仍需有版本和有效期的 BIN6/BIN8 字典键 | 122 份视图输出未找到可确认的 BIN→发卡行／国家／产品等级映射 | **BIN6 与原始卡种已确认，字典字段待定位**。卡组织字段不能直接表达发卡行、MADA 产品或卡等级 |
| Sipay 本地与上游异步结果 | 流水视图同上；业务对象 `BIZOBJ.payment_hw.卡交易流水.app_hwhd_pay_order_seq` | 视图有 `trade_state`、`thi_code`、`thi_msg`、`modify_time`；对象另有 `notify_state`、`notify_time`、`original_third_order_id` | 视图有 `platform_order_id`、`third_order_id`；对象原第三方流水号候选 | `attributes/notify_state.json` 明确 0=未通知、1=已通知；`notify_time.json` 为成功通知时间；没有明确上游最终交易状态输出 | **本地交易状态和通知状态含义确认**。通知字段仅证明通知是否完成，Sipay 上游最终 SUCCESS 及结果映射仍缺来源。不能据此计算长图的状态不一致笔数 |

## 数据覆盖与接入状态分开记录

| 项目 | 字段元数据状态 | 已有样本／值状态 | 接入观察 |
| --- | --- | --- | --- |
| 1371 商户、原始响应及交易状态 | 流水视图输出确认 | `report-source-coverage.md` 记录的 2025、2026 年 10/22–29 目标范围均为零记录；本轮不取业务行 | 已有候选来源，目标覆盖与 Unpaid 映射待验证，不能登记为无字段 |
| 交易侧检索参考号、收单参考号、原系统参考号和冲正标识 | 输出及属性语义确认 | 本轮未评估非空率、零值率及关联率 | 只读观察时配置已含 `retrieval_reference_no`、`acquirer_reference_no`、`original_system_reference_no`、`reversal_flag`。主代理正在并行修改，落库效果另行验收 |
| 拒付 RRN、原订单号、支付通道 ID | 事件侧输出缺失 | 拒付已有非空事件批次，缺这些输出字段与无事件记录是两种状态 | 保留为输出缺项，不能用已有事件量替代通道拒付量 |
| 钱包类型2 | 字段已确认 | 既有 RAW 批次117有2行，`wallet_type_secondary` 空值2行；退款笔数、退款金额零值各2行 | 字段已有配置，实际空值单独登记。此信息不证明 RDR 或 Apple Pay/Google Pay 枚举 |
| Token 与通知状态 | 业务对象字段存在，Token 含义冲突需核 | 本轮无行级证据，填充率和稳定性未核 | 当前来源配置未见这两项映射；通知属性尚无已确认输出它的可执行业务视图。候选和未接入分别保留 |
| 3DS 认证、RDR、发卡行产品、上游最终状态 | 当前核对范围内未确认对应输出 | 未取数，不能登记为空值或零记录 | 待定位字段或可执行来源 |

批次117的既有证据为 `raw/local-validation/console-runtime/evidence/scoped-wallet_daily-52ab9cdfe1b3432e90f8332db40d0e77/batches.jsonl`，业务日为 2026-10-19，源端2行、范围内2行、重复0、查库2行。本轮仅读取批次统计元数据。该文件中的空值和零值是既有验收结果，与本轮字段目录核对分开使用。

## 交给主代理的证据与剩余缺项

1. `search_refer_num` 的直接属性说明是“卡组织检索参考号”。交易侧可以保留该字段语义，拒付侧 RRN 及事件与原订单关联仍缺输出。
2. `original_platform_order_id` 已确认用于退款、撤销、原授权完成订单的原交易引用。关联完整性与通道覆盖需另行验证。
3. `notify_state` 是通知完成状态，`tc_tag` 是 TC 上送标记，`threeds_tag` 是3DS标签。三者分别描述不同状态，均不足以填充上游最终结果或3DS认证结果。
4. Token 属性与视图别名不一致，继续保留候选。可验证点是同一 Token 在不同商户／通道的作用域、填充率及生命周期，元数据本身未给出稳定性保证。
5. 仍缺1371未支付枚举、拒付事件原订单键／RRN／支付通道 ID／案件标识、明确 RDR 标识、独立3DS认证结果与原因、BIN发卡行与产品字典、Sipay上游最终状态及终态映射。

这些证据供主代理决定后续采集修改。业务行样本与接入验收应另开范围记录。

## 搜索与结论边界

8个只读元数据搜索词均返回零命中，包括已知拒付定义实际包含的 `payinfo_tra_refuse_order`。该对照说明全文索引存在漏检，因此搜索零命中单独记录。本文的缺项结论限定在此次成功读取的122个视图输出、两个业务对象目录及所列属性，无法据此判断其他权限范围或尚未列举资源。

拒付日报和月报的血缘均指向既有订单、拒付、欺诈视图，本轮未从中发现新的含原订单键的拒付输出视图。所有缺项继续按日期范围定义，拒付来源不限月份。

## 附录：第二类项目漏接修复证据

2026-11-19 主代理补充了 `card_orders` 的 Westward 1388 采集范围，并实际采集 2026-10-22。本项登记为**来源字段已确认、项目采集范围漏接已修复**。采集及独立查库验收由主代理执行，本字段复核任务只读取既有批次元数据并附记结果。

| 核对项 | 验收结果 |
| --- | --- |
| 来源视图 | 刷卡交易订单2，`Iff80808101836a1f6a1fe2e5018383a6702c4dc0` |
| 参数范围 | 机构 `101560001122`，业务日 `2026-10-22`；导入前筛选支付通道 `1388` |
| 源端／文件／唯一流水号 | 主代理报告三者均为12,312；批次元数据记载 `source_rows=12312`、`duplicates=0` |
| 筛选与入库 | 通道筛选后12,281行，写入批次121，状态 `committed`，新增12,281行，已存在0行 |
| 查库 | 批次元数据 `database_rows=12281`；主代理另行报告独立查库验收通过 |
| BIN6 | `bin6` 空值0行 |
| 3DS 标签 | `three_ds_tag_raw` 空值0行 |
| 3DS 费用 | `three_ds_fee` 空值0行，数值零12,281行；零费用作为实际零值保留 |
| 原始响应空值 | `payment_response_description`、`risk_response_code`、`risk_response_description` 各空值12,281行，分别保留空值状态 |

既有 RAW 证据为 `raw/local-validation/console-runtime/evidence/scoped-card_orders-23c7d146e2cd433a894815033d79fc31/batches.jsonl`。本任务已核对其中的来源、范围、批次、行数及字段空值／零值统计。完整文件行数与唯一流水号数采用主代理提供的验收结论。

这次修复补上了 Westward 1388 在该业务日的 BIN6、3DS 标签及费用覆盖。后续报告应按实际日期覆盖启用对应指标。3DS 认证结果及未完成原因继续待定位，Token 稳定性与 Sipay 上游终态仍按正文候选结论保留。业务对象是否已有只读可执行入口，由主代理继续通过 `adhoc/query` 帮助核对。
