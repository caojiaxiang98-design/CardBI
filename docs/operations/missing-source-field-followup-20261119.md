# 缺失字段来源补查

核对日期为2026-11-19，使用已获许可的 `cardbi-v220`。本轮承接 [前轮字段复核](missing-source-field-review-20261119.md)，补查未核对的对象属性、现有即席查询入口和候选报表血缘。前轮122个视图的字段索引直接复用，本轮业务视图字段扫描数为0。

全部操作限定于帮助、目录、字段说明、元数据检索及血缘。业务行查询、导出、SQL执行和SmartBI资源修改均为0。RAW目录为 `raw/missing-source-field-followup-20261119`，每个保存响应的摘要见 `manifest.json`。

机器结论另见 `followup-summary.json`。本轮56份保存响应均通过SHA256复核，51个JSON文件均可解析；业务对象的即席打开失败单独记录为语义状态，未并入可执行入口成功项。

## 现有业务对象是否可只读输出

| 核对项 | 实际证据 | 判断 |
| --- | --- | --- |
| CLI现有即席取数入口 | `adhoc-query-help.txt` 中 `adhoc query --id <resId>` 支持参数、分页及返回总数 | CLI有读取现有即席查询的入口；本轮仅查看help，取数能力未实际执行验收 |
| 卡交易流水业务对象 | 对 `BIZOBJ.payment_hw.卡交易流水.app_hwhd_pay_order_seq` 调用 `adhoc meta`，外层 `ok=true`；`data.element.type=BUSINESS_OBJECT`，`data.metaNote` 为“打开即席查询失败，字段/SQL/绑定参数未取到”“没有找到该报表” | 取得的是对象基本信息，尚未取得可执行即席定义。外层成功不能视为可取数入口确认 |
| QR业务对象 | 对 `BIZOBJ.payment_hw.海外-（码交易）线上线下交易统计.海外-线上线下交易统计` 调用 `adhoc meta`，同样为基本对象信息及打开即席失败的 `metaNote` | QR对象字段目录仍可作为候选，不能把对象ID直接登记为已验证的即席查询ID |
| 已有即席资源发现 | `adhoc list` 分别按“卡、拒付、QR、RDR、3DS、订单”返回空列表；`catalog search` 限adhoc、关键词 `*` 也为空 | 此范围未发现现有即席ID。全文索引检索有漏检对照，空列表不足以证明全平台无即席资源 |
| 个人分析与数据集目录 | 从 `catalog discover` 返回的准确ID读取 `SELF_ANALYSIS_*`、`SELF_DATASET_*`，均为空列表 | 当前账号这两个个人目录未提供候选入口 |
| 公共分析目录 | 按返回ID读取公共报表中心及其产品目录下5个目标目录，共列出18个报表资源，均为 `SPREADSHEET_REPORT` | 所检查目录未发现adhoc类型入口。目录证据见 `reports-*.json`、`report-leaf-*.json` |
| 新建即席的能力边界 | `adhoc-create-help.txt` 列出创建、`--dry-run`及模板选项；dry-run明确包含参数默认值SQL预检 | 创建需要保存新资源；dry-run也可能涉及默认值SQL预检，本轮均未调用。尚未证明CLI可以在不保存资源的情况下直接执行任意业务对象输出 |

卡交易对象的元数据响应为 `adhoc-card-object-meta.json`，QR对象为 `adhoc-qr-object-meta.json`。二者的 `metaNote` 应纳入后续适配判断，避免只检查外层 `ok`。

## 新候选与字段含义

以下均为业务对象属性说明。尚未找到将新增属性输出为可执行结果集的现有adhoc资源。

| 对象或候选资源 | 字段及实际元数据 | 可确认内容 | 所需缺项仍如何处理 |
| --- | --- | --- | --- |
| `BIZOBJ.payment_hw.卡交易流水.payinfo_tra_pay_center`，47个属性 | `verify_3ds_flag`，“是否开启3ds验证（0：否，1：是）” | 3DS通道配置开关已定位，证据 `paycenter-verify_3ds_flag.json` | 继续缺认证事件的阶段、PENDING/REJECTED/FAILED结果及认证原订单关联；开关不能填充认证结果 |
| 同上 | `refund_flag`，“退款是否要审核 1需要审核 2不审核 默认1” | 退款审核配置已定位，证据 `paycenter-refund_flag.json` | 继续缺RDR明确标识及其退款事件归属 |
| 同上 | `card_fees_json`，“卡收单费用json（包含3DS费用、备付金、杂项费）” | 是卡收单费用配置，证据 `paycenter-card_fees_json.json` | 不能据此补BIN发卡行、卡产品或逐笔3DS认证结果 |
| 同上 | `center_type`，“通道类型：1-QR通道 2-卡通道” | 新定位到明确QR/卡通道分类维度，证据 `paycenter-center_type.json` | 仅可作为今后通道维度候选；本轮未确认1371等通道的实际取值和可执行输出入口 |
| 同上 | `small_wallet_code`，“小钱包编码” | 字段存在，证据 `paycenter-small_wallet_code.json` | 编码含义、Apple Pay/Google Pay映射及逐笔覆盖仍待核，保留候选 |
| 同上 | `acc_type`，“结算类型。0：收单机构清分，1：第三方清分” | 结算配置维度明确，证据 `paycenter-acc_type.json` | 不是发卡行或上游订单最终状态 |
| `BIZOBJ.payment.海外paymentlink订单查询.payinfo_cms_order`，36个属性 | `order_status0`，“0：待付款；1：已过期；2：付款中；3：已完成；4：转入退款；5：已取消” | 新定位到paymentlink订单生命周期说明，证据 `paymentlink-order_status0.json` | 属于支付链接订单域；与1371订单、卡交易状态及Sipay上游终态的对应未确认。付款中不能推为3DS认证PENDING |
| 同上 | `real_plat_order_no0`，别名“平台订单号”，描述“这个才是 平台订单号”；另有 `platform_order_no0` | 新定位到paymentlink对象中明确注明的平台订单引用候选，证据 `paymentlink-real_plat_order_no0.json` | 仍须验证与交易视图 `platform_order_id` 的关系；不能作为拒付事件原订单键确认 |
| 同上 | `source_flag0`，“订单来源（0-spay,1-平台）” | 说明paymentlink订单来源，证据 `paymentlink-source_flag0.json` | `spay` 没有被元数据定义为Sipay土耳其通道，保持原词，继续待核 |
| 同上 | `token0`，别名和描述仅为“token” | 仅确认存在同名属性，证据 `paymentlink-token0.json` | 未说明是卡标识或链接标识，继续待核；不能补稳定卡Token |
| `BIZOBJ.payment_hw.卡交易流水.payinfo_tra_pay_type`，12个属性 | 目录提供支付类型ID、名称、支付通道及计费规则等 | 支付类型与通道配置关系的目录存在，证据 `paytype-object.json` | 当前目录未提供明确的BIN→发卡行／卡产品字段 |

属性的准确资源ID可在上述JSON中读取，例如 `BIZATTR.payment_hw.卡交易流水.verify_3ds_flag`。本轮仅读取属性名称与说明，未取得任何配置字段的业务值。

## 未核对报表血缘的补查

| 资源 | 新查证据 | 结论 |
| --- | --- | --- |
| Risk Control Daily Report `Iff8080810196434843481cd30196d278564f77f9` | `risk-daily-lineage.json` 返回22个放款／还款汇总及异常交易上游视图 | 上游视图ID均已在前轮122视图字段索引内，本轮复用索引，没有重新扫描其字段。此次血缘未引出新的拒付、认证或卡产品输出候选 |
| Risk Control Hour Report `Iff808081019e298e298e8629019ebff54b9d3dc9` | `risk-hour-lineage.json` 返回10个小时级放款／还款视图 | 同样全部在前轮字段索引内，未发现此前未核对的新视图ID |

前轮已核对的拒付日报、月报及其业务视图定义，本轮沿用既有证据。

## CLI指引与实际帮助的差异

对照主线程导出的 `raw/source-gap-diagnosis-20261119/cli-guide/reference/02_command_reference.md`，记录以下实际能力证据。

| 指引内容 | 当前实际help | 本轮结论 |
| --- | --- | --- |
| `datasource query --sql ...` 为只读SQL入口 | `actual-datasource-help.txt` 的动作列表不含query；`datasource query --help` 输出与父命令help完全相同 | 不能根据文档把该动作当作已存在入口。未执行SQL |
| `businessTheme meta` 可读主题结构 | `businessTheme --help` 返回exit5，stderr识别为 `unknown command`；根help不列出businessTheme | 当前CLI该动作未确认可用，不能按文档直接调用 |
| `api call` 可访问服务 | `api --help` 同样返回exit5及 `unknown command`；根help不列出api | 当前CLI该动作未确认可用，未尝试服务调用 |
| `adhoc query` 读取现有即席 | 实际help明确列出query与meta | 命令入口存在，所需已有即席资源ID尚未找到 |

帮助与失败状态保存在 `root-help-no-account.txt`、`actual-datasource-help.txt`、`actual-datasource-query-help.txt` 和 `manifest.json`。本轮早期带账号参数的根help失败，随后保存了不带账号参数的成功根help，以成功响应核对动作列表。未知命令保留为能力差异，未判为账号或业务数据权限问题。

两个以斜杠路径寻址的目录检查返回exit2，后续改用服务器返回的准确目录ID完成对应目录检查。该路径失败不用于推断目录或字段不存在。

## 搜索结果与覆盖边界

本轮对 `chargeback`、`threeds`、`Challenge`、`ECI`、`发卡`、`Sipay`、`异步`、`原订单`、`卡产品` 做元数据搜索，限定adhoc、businessView、businessTheme，均为零命中。对已由准确ID取得元数据的“海外卡交易流水查询”做名称正对照，结果也为零命中。记录见 `search-0.json` 至 `search-8.json` 及 `search-positive-control.json`。

因此，本轮确认的是检索未返回候选，而非全平台缺少相关来源。目录检查的结论也仅限列出的个人与公共目标目录。

## 给主代理的结果

新增可确认的定义主要是3DS验证开关、退款审核开关、QR/卡通道类型，以及paymentlink订单状态和平台订单引用。它们提供了进一步判断候选含义的证据，尚未补齐所需的拒付事件键、RDR标识、认证结果、上游终态或发卡行卡产品。

继续保留的缺项包括拒付原订单号／RRN／支付通道ID／案件标识，明确RDR标识，3DS认证阶段、结果、原因及原订单关联，Sipay上游最终状态与终态映射，BIN发卡行和卡产品字典，以及稳定卡Token的含义与作用域。1371的未支付状态也仍待匹配。前轮 `notify_state` 和 `wallyt_token_id` 的候选边界沿用。

主线程同步钱包7日preview已有实际有值记录，但计数路径异常。该信息按主线程提供的诊断状态记录，归为计数路径问题；本侧没有读取或重新查询这些业务行，未将其登记为空值、零值或无记录。

本轮写入仅为本文及新的RAW证据目录。后续若发现现有即席资源，应先按准确ID读取输出字段、参数与血缘，再由主线程决定取数验收范围。
