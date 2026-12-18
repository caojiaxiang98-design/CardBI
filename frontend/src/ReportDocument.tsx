import { ReportModules, ReportTable } from './ReportModules';

export type ReportChart = {
  title: string;
  labels: string[];
  series: { name: string; values: (number | null)[] }[];
};

export type ModuleState = 'available' | 'partial' | 'unavailable' | 'no_records';

export type MetricDefinition = {
  name?: string;
  formula: string;
  fields?: string[];
  requires?: string | string[];
  unit?: string;
  precision?: number;
  source?: string;
};

export type ReportModule = {
  id: string;
  title: string;
  kind: 'table' | 'bars' | 'note';
  column: 'left' | 'right' | 'full';
  state: ModuleState;
  description?: string;
  columns?: string[];
  rows?: string[][];
  text?: string;
  tone?: 'blue' | 'red';
  origin?: 'computed' | 'editorial';
  bindings?: string[];
  variables?: Record<string, string | number | boolean | null>;
};

type Chapter = {
  id: string;
  title: string;
  state: ModuleState;
  description: string;
  metrics: { label: string; value: string | number | null; detail: string; tone?: 'blue' | 'green' | 'red' }[];
  tables: { title: string; columns: string[]; rows: string[][] }[];
  chart?: ReportChart | null;
  modules?: ReportModule[];
};

export type Report = {
  id: string;
  start_date: string;
  end_date: string;
  created_at: string;
  currency?: string | null;
  payment_channel_id?: string | null;
  comparison_start_date?: string | null;
  comparison_end_date?: string | null;
  comparison_basis?: 'daily_average';
  metric_definitions?: Record<string, MetricDefinition>;
  chapters: Chapter[];
};

export const states: Record<ModuleState, string> = {
  available: '可用', partial: '部分覆盖', unavailable: '不可用', no_records: '无记录',
};

export function ReportDocument({ report }: { report: Report }) {
  return <article className="report">
    <header className="report-banner">
      <div><h1>CardBI · 交易数据分析</h1><p>消费、交易质量与事件数据</p></div>
      <div className="banner-period">
        <strong>{report.start_date} 至 {report.end_date}</strong>
        <p>{report.currency || '全部币种'} · {report.payment_channel_id ? `通道 ${report.payment_channel_id}` : '全部通道'}</p>
        <ComparisonPeriod report={report} />
      </div>
    </header>
    {report.chapters.map(chapter => <section className="chapter" key={chapter.id}>
      <header className="chapter-heading">
        <h2>{chapter.title}</h2>
        <div className="chapter-meta">
          <span>{report.start_date} 至 {report.end_date}</span>
          <ComparisonPeriod report={report} />
          <span className={`badge ${chapter.state}`}>{states[chapter.state]}</span>
        </div>
      </header>
      {chapter.metrics.length > 0 && <dl className="metrics">
        {chapter.metrics.map((metric, index) => <div key={index} className={`metric-${metric.tone || metricTone(metric.label)}`}>
          <dt>{metric.label}</dt>
          <dd>{metric.value ?? '—'}</dd>
          {metric.detail && <p>{metric.detail}</p>}
        </div>)}
      </dl>}
      {chapter.modules ? <ReportModules modules={chapter.modules} metricDefinitions={report.metric_definitions} /> : <>
        {chapter.chart && <Chart chart={chapter.chart} />}
        {chapter.tables.length > 0 && <div className="report-tables">
          {chapter.tables.map((table, index) => <section className="report-table" key={index}>
            <h3>{table.title}</h3>
            <ReportTable {...table} />
          </section>)}
        </div>}
      </>}
      {chapter.description && <p className={`chapter-note ${chapter.state}`}>{chapter.description}</p>}
    </section>)}
    <footer className="report-footer">
      <span>报告编号 {report.id}</span><span>生成时间 {report.created_at}</span>
    </footer>
  </article>;
}

function ComparisonPeriod({ report }: { report: Report }) {
  if (!report.comparison_start_date || !report.comparison_end_date) return null;
  return <p className="comparison-period">环比基数 {report.comparison_start_date} 至 {report.comparison_end_date}（日均口径）</p>;
}

function metricTone(label: string) {
  if (/失败|未支付|拒付|状态不一致/.test(label)) return 'red';
  if (/成功金额|成功率/.test(label)) return 'green';
  return 'blue';
}

const colors = ['#1855cc', '#226946', '#9e3b14', '#7252a1', '#007483', '#b42347'];
const axisFormat = new Intl.NumberFormat('zh-CN', { maximumSignificantDigits: 4 });

function Chart({ chart }: { chart: ReportChart }) {
  const left = 98;
  const right = 944;
  const top = 16;
  const bottom = 202;
  const values = chart.series.flatMap(series => series.values).filter(value => value !== null);
  if (!values.length || !chart.labels.length) {
    return <section className="chart"><h3>{chart.title}</h3><p className="muted">无可绘制的数据点。</p></section>;
  }
  const low = values.reduce((min, value) => Math.min(min, value), 0);
  const high = values.reduce((max, value) => Math.max(max, value), 0);
  const range = high - low || 1;
  const x = (index: number) => chart.labels.length === 1
    ? (left + right) / 2
    : left + index * (right - left) / (chart.labels.length - 1);
  const y = (value: number) => bottom - (value - low) / range * (bottom - top);
  const stride = Math.max(1, Math.ceil((chart.labels.length - 1) / 6));
  const ticks = high === low ? [low] : Array.from({ length: 5 }, (_, index) => low + range * index / 4);

  return <section className="chart">
    <h3>{chart.title}</h3>
    <ul className="legend">{chart.series.map((series, index) => <li key={index}>
      <span style={{ backgroundColor: colors[index % colors.length] }} />{series.name}
    </li>)}</ul>
    <div className="chart-scroll" tabIndex={0} role="region" aria-label={chart.title}>
      <svg role="img" aria-label={chart.title} viewBox="0 0 1040 238" width="1040" height="238">
        {ticks.map(tick => <g key={tick}>
          <line x1={left} x2={right} y1={y(tick)} y2={y(tick)} stroke="#dce6f4" />
          <text x={left - 10} y={y(tick) + 4} textAnchor="end" fill="#49627f" fontSize="13">{axisFormat.format(tick)}</text>
        </g>)}
        {chart.labels.map((label, index) => (chart.labels.length - 1 - index) % stride === 0 &&
          <text key={index} x={x(index)} y={bottom + 22} textAnchor="middle" fill="#49627f" fontSize="13">{label}</text>)}
        {chart.series.map((series, index) => {
          const color = colors[index % colors.length];
          let penDown = false;
          const path = chart.labels.map((_, point) => {
            const value = series.values[point];
            if (value == null) {
              penDown = false;
              return '';
            }
            const command = penDown ? 'L' : 'M';
            penDown = true;
            return `${command}${x(point)},${y(value)}`;
          }).join(' ');
          return <g key={index}>
            <path d={path} fill="none" stroke={color} strokeWidth="2.5" />
            {chart.labels.map((label, point) => {
              const value = series.values[point];
              return value == null ? null : <circle key={point} cx={x(point)} cy={y(value)} r="3.5" fill={color}>
                <title>{label} · {series.name} · {value}</title>
              </circle>;
            })}
          </g>;
        })}
      </svg>
    </div>
  </section>;
}
