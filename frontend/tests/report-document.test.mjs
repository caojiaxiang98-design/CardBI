import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';

const result = await build({
  stdin: {
    contents: `export { ReportDocument } from './src/ReportDocument';`,
    resolveDir: fileURLToPath(new URL('..', import.meta.url)),
    loader: 'tsx',
  },
  bundle: true, write: false, platform: 'node', format: 'cjs', packages: 'external',
});
const require = createRequire(import.meta.url);
const compiled = { exports: {} };
new Function('require', 'module', 'exports', result.outputFiles[0].text)(require, compiled, compiled.exports);
const { ReportDocument } = compiled.exports;
const { createElement } = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const base = {
  id: 'synthetic-report', start_date: '2026-10-22', end_date: '2026-10-29',
  comparison_start_date: '2026-10-16', comparison_end_date: '2026-10-22',
  comparison_basis: 'daily_average', created_at: '2026-11-19',
};

test('long report preserves unavailable modules, zero, editorial provenance and baseline', () => {
  const html = renderToStaticMarkup(createElement(ReportDocument, { report: { ...base, chapters: [{
    id: 'events', title: '拒付情况', state: 'partial', description: '', metrics: [], tables: [],
    modules: [
      { id: 'empty', title: '拒付 RRN 明细', kind: 'table', column: 'left', state: 'unavailable', columns: ['RRN', '金额'], rows: [], description: '缺少关联字段' },
      { id: 'zero', title: '状态结构', kind: 'bars', column: 'right', state: 'available', columns: ['状态', '比例'], rows: [['成功', '0.00%']] },
      { id: 'note', title: '拒付率判定', kind: 'note', column: 'right', state: 'partial', tone: 'red', origin: 'editorial', text: '人工配置说明', bindings: ['chargeback_count'] },
    ],
  }] } }));
  for (const expected of ['2026-10-16', '2026-10-22', '日均口径', '拒付 RRN 明细', '缺少关联字段', 'RRN', '金额', '0.00%', '人工说明', '人工配置说明', 'chargeback_count']) {
    assert.ok(html.includes(expected), `missing ${expected}`);
  }
  assert.ok(!html.includes('22 / 136,030'));
});

test('historical snapshots continue rendering legacy tables and explicit empty state', () => {
  const html = renderToStaticMarkup(createElement(ReportDocument, { report: { ...base, chapters: [{
    id: 'wp', title: '香港 WP', state: 'available', description: '',
    metrics: [{ label: '笔数', value: 0, detail: '' }],
    tables: [{ title: '每日交易', columns: ['日期', '笔数'], rows: [] }],
  }] } }));
  assert.ok(html.includes('每日交易'));
  assert.ok(html.includes('无记录'));
  assert.ok(html.includes('>0</dd>'));
});

test('notes expose their metric formula, fields, coverage and expanded variables from the snapshot', () => {
  const html = renderToStaticMarkup(createElement(ReportDocument, { report: { ...base,
    metric_definitions: {
      chargeback_rate: { formula: 'configured_chargeback_count / configured_success_count * 100',
        fields: ['original_order_id', 'channel_id'], requires: '须验证原订单与通道关联',
        unit: '%', precision: 3, source: '人工配置，原订单关联待核验' },
    },
    chapters: [{ id: 'events', title: '拒付情况', state: 'partial', description: '', metrics: [], tables: [],
      modules: [{ id: 'assessment', title: '拒付率判定', kind: 'note', column: 'right', state: 'partial',
        origin: 'editorial', text: '本期数据待补齐', bindings: ['chargeback_rate', 'unknown_metric'],
        variables: { chargeback_count: 0, chargeback_rate: null, chargeback_month: '测试月份' } }],
    }],
  } }));
  for (const expected of ['拒付率', 'configured_chargeback_count / configured_success_count * 100',
    '所需字段', 'original_order_id', 'channel_id', '覆盖要求', '须验证原订单与通道关联',
    '精度', '单位', '人工配置，原订单关联待核验', 'unknown_metric', '指标说明待补齐',
    '变量展开详情', '测试月份', '>0</dd>', '>—</dd>']) {
    assert.ok(html.includes(expected), `missing ${expected}`);
  }
});
