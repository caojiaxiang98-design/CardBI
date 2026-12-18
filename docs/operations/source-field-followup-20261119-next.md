# 来源字段后续补查

2026-11-19，账号别名 `cardbi-v220`。本轮按用户给出的“Worldpay拒付监控”线索补查目录，复用此前122视图字段索引及三份缺字段复核文档。写入范围仅本文与 `raw/missing-source-field-next-20261119/`。

新增证据集中在数据源绑定目录和底表字段目录。Worldpay监控资源仍未定位，但拒付底表的原订单引用、机构及检索参考号字段已取得直接字段说明。另定位到一份旧索引之外的QR业务视图及其日期输出参数。业务取样、导出和SQL执行均为0。

## Worldpay线索的实际检查

| 检查 | 结果及证据 | 状态 |
| --- | --- | --- |
| `catalog search` 按Worldpay、拒付监控，各limit20 | 均成功返回空列表，见 `search-worldpay.json`、`search-refuse-monitor.json` | 元数据检索空结果 |
| `spreadSheet list`、`businessView list`、`dashboard list` 按Worldpay | 均成功返回空列表，见 `list-sheet-worldpay.json`、`list-view-worldpay.json`、`dashboard-worldpay.json` | 名称列表空结果 |
| 公用页面、门户、PC发布目录 | PUBLIC_PAGES、PORTAL_PAGE为空，PC发布下的hfwlt目录也为空 | 所查目录无子节点 |
| `DS.payment`、`DS.payment_hw`、`DS.jingwai` 下的数据源绑定视图目录 | 取得此前未深入核对的目录；按返回ID读取海外运营、监控、产品、风控、新风控及境外运营／财务等少量目标目录 | 未返回名称为Worldpay拒付监控的节点 |

这些调用均返回成功，未观察到显式无权限错误。空目录或空检索结果不证明全平台不存在该资源，也不证明当前账号拥有该资源权限。此前已有名称正对照漏检，因此没有重复依靠全文检索扩大缺失结论。

Worldpay拒付监控当前仍为“具体资源ID／可执行出口待定位”。本轮没有准确ID可供读取该监控的定义，不能宣称已检查其输出或已被拒绝访问。若主进程从BI界面取得该资源ID或准确目录，可继续定点读取定义和引用。

## 新确认的拒付底表字段

从服务器返回的schema目录逐级按准确ID读取：

`DS.payment` → `SCHEMA.payment.ods` → `TAB.payment.ods.payinfo_tra_refuse_order`。

表目录返回41列，见 `columns-chargeback.json`。下列字段另外调用 `catalog meta --id FIELD.payment.ods.payinfo_tra_refuse_order.<字段>`，保存直接别名和说明。

| 字段 | 实际说明 | 对需求的映射与边界 | RAW文件 |
| --- | --- | --- | --- |
| `platform_order_id` | 平台订单号 | 拒付侧原交易关联键的直接候选；旧拒付视图内部也用此字段连接订单。实际关联率未验收 | `refuse-field-platform_order_id.json` |
| `accept_org_id` | 所属受理机构 | 拒付侧机构字段已定位；未验证与交易侧机构编码的逐笔一致性 | `refuse-field-accept_org_id.json` |
| `search_refer_num` | 卡组织检索参考号 | 拒付侧RRN候选，含义得到直接支持；格式、非空覆盖和唯一性未取样 | `refuse-field-search_refer_num.json` |
| `arn` | 收单机构参考号 | 独立的收单机构参考号，保留与检索参考号的区别 | `refuse-field-arn.json` |
| `chargeback_reference_id` | 拒付参考号 | 拒付事件／案件标识候选，唯一性及生命周期待核 | `refuse-field-chargeback_reference_id.json` |
| `refund` | 退款标识（1：已退款，2：未发起退款） | 确认退款状态含义，不能映射为Visa RDR标识 | `refuse-field-refund.json` |

`DS.payment_hw` 下的 `TAB.payment_hw.ods.payinfo_tra_refuse_order` 也返回41列，字段名称集合与payment侧相同，见 `columns-chargeback-hw.json`。这是两份数据源元数据的一致性，不证明两端实际数据内容或同步时点相同。

41列中没有直接的 `pay_center_id`／支付通道ID列；有 `channel_id`，沿用既有定义中的所属渠道语义。候选关联路径为拒付 `platform_order_id` 对订单 `platform_order_id`，再通过交易侧已有支付类型／支付通道映射取得通道。前轮 `details/chargeback-sql.json` 已证明旧拒付视图内部包含前一段关联，实际逐笔关联和通道归属仍待主进程验收。

这些字段存在于底表元数据，旧拒付视图仍未输出它们。本轮确认了字段目录可读，尚未找到一份既有可执行视图同时输出这些字段，亦未验证直接底表取数能力。不能把“缺可执行字段出口”继续登记为“底表没有字段”。

## 新的可执行资源候选

数据源绑定目录 `DS.payment_hw / BusinessView` 返回：

| 项目 | 结果 |
| --- | --- |
| 视图名称 | 海外-线上线下交易统计，别名海外-（码交易）线上线下交易统计 |
| 准确ID | `Iff808081018fdc47dc47ec8601934daccd587ecc` |
| 类型 | `TEXT_BUSINESS_VIEW` |
| 路径 | `DATASOURCES\hfwlt\数据仓库\payment_hw\BusinessView\海外-线上线下交易统计` |
| 输出 | 机构编号、机构名称、支付通道ID、支付通道名称、交易时间、交易状态、线上线下、币种、交易笔数、交易金额，共10列 |
| 日期参数 | 完整元数据的 `outputParams` 中有开始日期、结束日期；分别引用 `PARAM.payment.开始日期`、`PARAM.payment.结束日期` |
| 未暴露的范围参数 | 本次元数据未列出机构或支付通道参数 |
| 证据 | `bound-qr-fields.json`、`bound-qr-full.json` |

这是此前仅找到业务对象的QR统计线索所对应的新业务视图ID，旧122视图索引不含此ID。本轮只对这1份新视图读取字段与完整定义，没有重扫既有视图。

注意 `--only params` 返回空对象，`--only sql` 也返回空对象，但 `--verbose-all` 实际给出了日期 `outputParams`。不能把私有参数维度为空视为完全无参数，也不能把缺少raw SQL当作无查询定义。

这是可交主进程继续评估小范围验证的资源候选。应先核对CLI如何传入上述输出参数、日期限制是否实际生效，再由主进程决定是否按单日验证；机构、通道参数和1371实际覆盖尚未确认。本侧未调用query/export，未使用参数默认值进行取数。状态枚举、商户、响应和未支付映射仍待核。

## 其他缺项的本轮状态

| 需求 | 新检查证据 | 结论 |
| --- | --- | --- |
| 3DS认证阶段／结果 | `TAB.payment.ods.app_hwhd_pay_order_seq` 返回98列，基础订单表返回88列；未取得独立认证结果含义的新字段说明 | 标签、费用及扩展字段不能填充认证细分，继续待核 |
| Sipay上游终态 | 上述基础订单目录中状态候选为 `trade_state`、`notify_state`，沿用前轮已确认语义 | 未定位明确上游终态或映射，不能将通知状态替代交易结果 |
| RDR标识 | 拒付表 `refund` 已取得明确说明；退款表目录另有83列 | 当前新证据仅确认退款状态，不足以识别RDR，继续待定位 |
| BIN发卡行／卡产品 | 少量相关schema和源绑定目录未引出明确的BIN字典候选 | 仍待定位；本轮未扫描全库字段或全平台资源，不能扩大为不存在 |

列目录中出现的敏感字段名称仅用于识别资源结构，本轮没有读取字段业务值，没有打印账号密码、会话或卡号。

## 交接及状态区分

- **可交主进程继续判断是否抽样的资源**是新QR视图ID及其日期输出参数；范围限制需先核对，本侧未触发取数。
- **字段已定位、出口待找**的是拒付平台订单号、机构、检索参考号、ARN及拒付参考号。此组值得沿Worldpay监控实际资源或已有事件出口继续核对。
- **元数据空列表**是Worldpay名称检索和列出的空目录；**无输出**仅限具体元数据动作没有该维度；**无权限**本轮没有显式错误证据。
- **业务样本空、字段值空、零值**本轮均未评估，不用元数据空结果替代这些状态。

所有实际调用及响应摘要见 `manifest.json`，结构化结论见 `findings.json`。本轮主进程继续独占业务取数，未进行count补查或采集实现修改。
