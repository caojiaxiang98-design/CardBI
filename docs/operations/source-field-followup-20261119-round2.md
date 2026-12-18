# 1371 与拒付逐笔关联字段出口：第二轮定点核对

核对日期：2026-11-19。使用账号别名 `cardbi-v220`，23 次准确 ID 的只读元数据调用；每次显式传入账号别名。业务 query、count、export、SQL 执行均为 0。未修改 BI、登录配置、采集配置或业务代码。RAW 位于 `raw/source-field-followup-20261119-round2/`，调用及摘要见 `manifest.json`。

## 结论与交接

| 目标 | 本轮确认 | 仍未确认 | 是否可交主进程直接取样 |
| --- | --- | --- | --- |
| 新 QR 统计视图 | 准确视图 ID、10 个输出列、两个日期参数依赖均可读 | 日期参数是否实际进入查询 condition/filter；1371 实际覆盖和未支付枚举 | 否，日期约束未形成充分证据，保持 pending |
| 拒付逐笔关联 | 底表已有平台订单号、机构、RRN 候选、ARN、拒付参考号；旧 SQL 有订单关联 | 既有可执行视图输出这些拒付侧字段及支付通道；关联率、唯一性和覆盖 | 否，本轮没有新增已具备范围约束的字段出口 |

“字段已存在”与“可以通过现有 CLI 执行出口取到字段”分开记录。本轮没有以空目录推断字段不存在，也没有以表字段目录可读推断 SELECT 权限可用。

## 一、新 QR 视图的日期约束

准确 ID：`Iff808081018fdc47dc47ec8601934daccd587ecc`。名称“海外-线上线下交易统计”，别名“海外-（码交易）线上线下交易统计”，类型 `TEXT_BUSINESS_VIEW`，数据源 `DS.payment_hw`。

本轮定点取得：

| 元数据动作 | 实际结果 | 证据 |
| --- | --- | --- |
| `businessView meta --verbose-all` | `data` 只有 base、datasource、outputFields、outputParams；没有 rawSql、conditions、filters 或原始查询定义 | `qr-view-full.json` |
| `businessView lineage` | 根视图依赖 DS.payment_hw、PARAM.payment.开始日期、PARAM.payment.结束日期；无表依赖节点 | `qr-lineage.json` |
| `catalog ls` 该视图 | 10 个 BUSINESS_VIEW_FIELD 节点，没有额外条件节点 | `qr-children.json` |
| `catalog meta` 交易时间输出列及对应业务属性 | 仅基本属性，未暴露过滤表达式或 SQL | `qr-output-date-field.json`、`qr-transaction-date-attribute.json` |
| `adhoc meta --verbose-all` 同一准确 ID | 外层 ok=true，但 metaNote 明确“打开即席查询失败，字段/SQL/绑定参数未取到”“没有找到该报表” | `qr-adhoc-definition.json` |
| `businessView impact` | 根视图加 10 个输出字段节点，共11节点10边，没有引出附加报表定义 | `qr-impact.json` |

两个 outputParams 分别通过 children 引用 `PARAM.payment.开始日期`、`PARAM.payment.结束日期`；默认值是日期默认值 SQL。**这只能确认参数关联，不能证明查询具有开始/结束日期谓词。**默认值 SQL 没有执行，字段“交易时间”存在也不能替代源端过滤证据。

该视图仍只输出机构编号、机构名称、支付通道ID、支付通道名称、交易时间、交易状态、线上线下、币种、交易笔数、交易金额。没有商户和失败原因输出；交易状态的实际取值没有业务样本证据。既有 QR 业务对象的12个属性目录也没有新增商户或失败原因，见 `qr-business-object-children.json`。

因此状态为 **日期 filter binding pending / 禁止仅凭现有证据执行 query**，不是“已证明无日期过滤”。进一步需要暴露实际条件树/文本定义的只读元数据能力；本轮 CLI 的上述入口未提供该内容，没有猜测服务调用、执行 SQL、创建即席资源或改原视图。

## 二、拒付侧字段与可执行出口

复用上一轮直接字段说明：

| 需求 | 已确认底表字段 | 语义边界 |
| --- | --- | --- |
| 原订单关联 | `platform_order_id`，平台订单号 | 拒付侧关联候选；旧视图 SQL 内部用它连接订单，但未输出 |
| 机构 | `accept_org_id`，所属受理机构 | 不代表已验证与交易侧机构逐笔一致 |
| RRN | `search_refer_num`，卡组织检索参考号 | RRN 候选，非空率、格式和唯一性待样本 |
| ARN | `arn`，收单机构参考号 | 与 RRN 分开 |
| 案件/事件标识 | `chargeback_reference_id`，拒付参考号 | 唯一性与生命周期待验收 |
| 支付通道 | 底表没有直接 `pay_center_id` | `channel_id` 不是未经验证即可替代的支付通道ID |

字段说明 RAW：`raw/missing-source-field-next-20261119/refuse-field-*.json`。已有拒付视图 ID 为 `Iff8080810182d4c6d4c68a31018364d4606c50ec`；复用旧 SQL `raw/missing-source-field-review-20261119/details/chargeback-sql.json`，不重复读整批122视图。旧 SQL 明确存在 `a.platform_order_id=b.platform_order_id`，但 SELECT 没有输出这些拒付关联键，不能靠金额、脱敏卡号或交易时间猜配原订单。

### 本轮沿底表及绑定目录获得的证据

| 检查对象 | 返回内容 | 对出口的结论 |
| --- | --- | --- |
| `TAB.payment.ods.payinfo_tra_refuse_order` 的 catalog meta | BASETABLE，fullPath 指向 history2023/BI/payment；展示路径为历史连接 | 不应假定它是当前交易源；元数据可读不证明数据时效或执行权限 |
| payment 与 payment_hw 拒付表 impact | 各42节点41边：根节点及41字段节点；没有 view/report 节点 | 此调用没有给出消费者清单，不代表没有下游引用 |
| `FIELD.payment_hw.ods.payinfo_tra_refuse_order.platform_order_id` impact | 只有根节点，edges=null | 没有引出可执行出口；不能判定没有消费者 |
| payment、payment_hw 的 TABLE_RELATIONSHIP_VIEW 绑定目录 | 两处成功空列表 | 所查目录没有子节点，不是无权限证据 |
| payment 财务、运营绑定目录 | 财务12节点；运营2节点，名称未引出拒付明细候选 | 未继续扫描无关视图；没有发现需要取样的新拒付出口 |
| `TAB.payment_hw.haiwai.dws_card_pay_chargeback_statistic` | 19个汇总列，含拒付日期、商户、所属渠道、金额/笔数/3DS汇总 | 无 platform_order_id、RRN、ARN、accept_org_id 或拒付参考号，不能补逐笔关联 |
| `DS.hwhd`、`DS.hwcloud_new` 的绑定视图目录 | 前者成功空列表；后者4个AUB挂账/海外私有云统计节点 | 没有新的拒付明细出口线索 |
| `SCHEMA.hwhd.APP_HWHD` | 4个表节点，含 PAY_ORDER 与 PAY_ORDER_PREPAY_PARTITION | 只有订单/预下单目录线索，没有新增拒付事件出口；没有执行表查询 |

对应证据：`refuse-table-meta.json`、`refuse-table-impact.json`、`refuse-table-hw-impact.json`、`refuse-hw-order-field-impact.json`、`*-relation-directory.json`、`payment-finance-directory.json`、`payment-operations-directory.json`、`chargeback-statistic-columns.json`、`hwhd-bound-view-directory.json`、`hwcloud-new-bound-view-directory.json`、`hwhd-order-schema-directory.json`。

离线复用122视图字段索引，按上述字段名查找已有输出引用，保存 `cached-field-token-matches.json`；仅检索本地缓存，没有重新调用122份元数据。9个词串候选中，既有“海外卡交易流水查询”包含交易侧 platform_order_id/search_refer_num，其余为交易汇总/商户/监控字段，没有新增拒付侧字段出口。词串命中本身不作语义确认。

## 状态区分与下一步边界

- **已确认**：底表字段语义；QR输出结构与日期参数依赖；本轮目录及血缘实际返回结构。
- **元数据空结果**：三个绑定目录成功返回空列表；字段影响面没有消费者边；不是业务“无记录”。
- **元数据不完整/入口不适用**：QR即席打开失败；完整业务视图元数据未暴露过滤树。不能把外层 ok=true 当作完整定义读取成功。
- **权限未知**：本轮未收到显式权限拒绝；不能由空目录或“没有找到该报表”认定有权限/无权限。底表实际执行权限没有验证。
- **业务字段空值、零值、无记录**：本轮未评估，没有查询业务值，不生成样本覆盖统计。
- **Worldpay**：按用户现有条件不依赖外部链接，也不再询问；当前已查血缘/目录仍未定位一个明确的Worldpay拒付监控可执行ID，不能宣布不存在。

目前没有新候选满足“实际输出所需字段＋确定的源端日期范围”两项条件，故没有交主进程执行新的业务抽样。继续暂停未确认的QR查询；钱包与欺诈占用诊断由主进程处理，本侧没有触碰远端会话。

## 证据验收

23次响应均可解析JSON，stdout SHA256已逐项复核，所有调用显式选择 `cardbi-v220`。源码写集仅本文件和指定 RAW 子目录；未修改 config/业务代码。元数据 JSON 内出现的 SQL/字段名属于定义证据，未执行且未读取对应业务值。
