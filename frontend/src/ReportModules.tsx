import type { MetricDefinition, ReportModule } from './ReportDocument';
import { states } from './ReportDocument';

export function ReportModules({ modules, metricDefinitions }: {
  modules: ReportModule[]; metricDefinitions?: Record<string, MetricDefinition>;
}) {
  return <div className="long-report-modules">
    <div className="module-column module-left">
      {modules.filter(module => module.column === 'left').map(module => <Module key={module.id} module={module} metricDefinitions={metricDefinitions} />)}
    </div>
    <div className="module-column module-right">
      {modules.filter(module => module.column === 'right').map(module => <Module key={module.id} module={module} metricDefinitions={metricDefinitions} />)}
    </div>
    {modules.filter(module => module.column === 'full').map(module => <div className="module-full" key={module.id}>
      <Module module={module} metricDefinitions={metricDefinitions} />
    </div>)}
  </div>;
}

function Module({ module, metricDefinitions }: {
  module: ReportModule; metricDefinitions?: Record<string, MetricDefinition>;
}) {
  return <section className={`report-module module-${module.kind} tone-${module.tone || 'blue'}`} aria-label={module.title}>
    <header className="module-heading">
      <h3>{module.title}</h3>
      {module.state !== 'available' && <span className={`badge ${module.state}`}>{states[module.state]}</span>}
      {module.origin && <span className="module-origin">{module.origin === 'editorial' ? '人工说明' : '计算结论'}</span>}
    </header>
    {module.kind === 'table' && <ReportTable title={module.title} columns={module.columns || []}
      rows={module.rows || []} emptyText={emptyText(module)} />}
    {module.kind === 'bars' && <BarRows module={module} />}
    {module.kind === 'note' && <p className="module-text">{module.text || emptyText(module)}</p>}
    {module.description && <p className="module-description">{module.description}</p>}
    {module.bindings && module.bindings.length > 0 && <details className="metric-bindings">
      <summary>关联指标</summary>
      <ul>{module.bindings.map(binding => <li key={binding}>
        <MetricDetails id={binding} definition={metricDefinitions?.[binding]} />
      </li>)}</ul>
    </details>}
    {module.kind === 'note' && module.variables && Object.keys(module.variables).length > 0 &&
      <details className="metric-bindings">
        <summary>变量展开详情</summary>
        <dl className="metric-definition">{Object.entries(module.variables).map(([key, value]) => <div key={key}>
          <dt>{metricNames[key] || key}{metricNames[key] && <code>{key}</code>}</dt>
          <dd>{value == null ? '—' : value === '' ? '空值' : String(value)}</dd>
        </div>)}</dl>
      </details>}
  </section>;
}

const metricNames: Record<string, string> = {
  consumption_count: '消费交易笔数', daily_count: '日均交易笔数', volume_change: '日均笔数环比',
  success_rate: '交易成功率', success_rate_change: '成功率环比变化', success_amount: '成功交易金额',
  daily_amount_change: '日均成功金额环比', average_success_amount: '成功交易笔均金额',
  merchant_comparison: '商户维度环比', card_brand: '卡组织交易分布', three_ds_tag: '3DS 标签分析',
  amount_band_failure: '金额档失败率', failure_share: '失败原因占比', bin_share: 'BIN6 交易占比',
  hourly_success: '小时成功率', wallet_success: '钱包成功笔数与金额', chargeback_rate: '拒付率',
  chargeback_structure: '拒付结构', pending_analysis: '认证未完成分析', failure_recovery: '失败后成功恢复比例',
  rdr: 'RDR 退款分析', cross_merchant_cards: '同卡跨商户卡数', cross_merchant_share: '跨商户卡交易占比',
  async_mismatch: '本地与上游异步状态不一致笔数', unpaid: '未支付笔数',
  chargeback_month: '拒付统计月份', chargeback_count: '拒付笔数', chargeback_success_count: '成功交易分母',
  failure_categories: '映射后的失败原因分类', wallet_card_rate: '钱包与卡组交叉成功率',
  high_frequency_failure: '高频卡失败交易占比', unpaid_amount_share: '未支付金额相对成功金额占比',
  unpaid_amount_bands: '未支付金额档分布',
};

function MetricDetails({ id, definition }: { id: string; definition?: MetricDefinition }) {
  return <div className="bound-metric">
    <strong>{definition?.name || metricNames[id] || id}</strong>
    <code className="metric-id">{id}</code>
    {definition ? <dl className="metric-definition">
      <div><dt>公式</dt><dd>{definition.formula}</dd></div>
      {definition.fields && <div><dt>所需字段</dt><dd>{definition.fields.join('、') || '—'}</dd></div>}
      {definition.requires && <div><dt>覆盖要求</dt><dd>{Array.isArray(definition.requires) ? definition.requires.join('；') : definition.requires}</dd></div>}
      {definition.unit && <div><dt>单位</dt><dd>{definition.unit === 'percentage_points' ? '百分点' : definition.unit}</dd></div>}
      {definition.precision != null && <div><dt>精度</dt><dd>{definition.precision} 位小数</dd></div>}
      {definition.source && <div><dt>来源</dt><dd>{definition.source}</dd></div>}
    </dl> : <p>指标说明待补齐</p>}
  </div>;
}

function emptyText(module: ReportModule) {
  if (module.state === 'no_records') return '当前范围无记录';
  if (module.state === 'available') return '无记录';
  return '数据待补齐';
}

export function ReportTable({ title, columns, rows, emptyText = '无记录' }: {
  title: string; columns: string[]; rows: string[][]; emptyText?: string;
}) {
  return <div className="table-scroll" tabIndex={0} role="region" aria-label={title}>
    <table aria-label={title}>
      <thead><tr>{columns.map((column, index) => <th key={index} scope="col">{column}</th>)}</tr></thead>
      <tbody>{rows.length > 0 ? rows.map((row, index) => <tr key={index}
        className={/合计|小计/.test(row[0]) ? 'total-row' : undefined}>
        {row.map((value, cell) => <td key={cell} className={cellTone(value)}>{value ?? '—'}</td>)}
      </tr>) : <tr><td className="module-empty" colSpan={Math.max(columns.length, 1)}>{emptyText}</td></tr>}</tbody>
    </table>
  </div>;
}

function cellTone(value: string) {
  if (/^[↑+]/.test(value)) return 'value-up';
  if (/^[↓−-]\d/.test(value)) return 'value-down';
  return undefined;
}

function BarRows({ module }: { module: ReportModule }) {
  if (!module.rows?.length) return <p className="module-empty">{emptyText(module)}</p>;
  return <ol className="bar-rows" aria-label={module.title}>
    {module.rows.map((row, index) => {
      // The API supplies the percentage. Scaling its track is presentation only.
      const percentage = /^\s*(\d+(?:\.\d+)?)\s*%?\s*$/.exec(row[1] || '');
      const width = percentage ? Math.min(100, Number(percentage[1])) : 0;
      return <li key={index}>
        <span className="bar-label">{row[0]}</span>
        <span className="bar-track" aria-hidden="true"><span style={{ width: `${width}%` }} /></span>
        <strong>{row.slice(1).join(' · ')}</strong>
      </li>;
    })}
  </ol>;
}
