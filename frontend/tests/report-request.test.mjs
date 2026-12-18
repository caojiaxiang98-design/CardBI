import assert from 'node:assert/strict';
import test from 'node:test';
import { reportRequest } from '../src/report-request.ts';

function form(entries = {}) {
  const data = new FormData();
  for (const [key, value] of Object.entries({ start: '2026-10-22', end: '2026-10-29', ...entries })) data.set(key, value);
  return data;
}

test('comparison supports overlapping periods and forwards configured variables without calculating ratios', () => {
  const body = reportRequest(form({ comparison_start: '2026-10-16', comparison_end: '2026-10-22',
    chargeback_month: '测试月份', chargeback_count: '2', chargeback_success_count: '120',
    chargeback_assessment: '合成测试说明', currency: 'usd' }));
  assert.equal(body.comparison_start_date, '2026-10-16');
  assert.equal(body.comparison_end_date, '2026-10-22');
  assert.equal(body.currency, 'USD');
  assert.deepEqual(body.narrative_variables, { chargeback_month: '测试月份', chargeback_count: '2', chargeback_success_count: '120' });
  assert.deepEqual(body.narrative_overrides, { chargeback_assessment: '合成测试说明' });
});

test('empty values preserve server computation, zero numerator is valid, denominator zero is rejected', () => {
  assert.deepEqual(reportRequest(form()).narrative_variables, {});
  assert.equal(reportRequest(form({ chargeback_count: '0', chargeback_success_count: '1' })).narrative_variables.chargeback_count, '0');
  assert.throws(() => reportRequest(form({ chargeback_count: '1' })), /同时填写/);
  assert.throws(() => reportRequest(form({ chargeback_count: '1', chargeback_success_count: '0' })), /正整数/);
  assert.throws(() => reportRequest(form({ comparison_start: '2026-10-16' })), /完整填写/);
});

test('fixed note templates retain placeholders and reject repeated module ids', () => {
  const data = form();
  data.append('narrative_note_id', 'chargeback-assessment');
  data.append('narrative_note_text', '本期 {{chargeback_count}} 笔，人工复核。');
  assert.equal(reportRequest(data).narrative_overrides['chargeback-assessment'], '本期 {{chargeback_count}} 笔，人工复核。');
  data.append('narrative_note_id', 'chargeback-assessment');
  data.append('narrative_note_text', '重复项');
  assert.throws(() => reportRequest(data), /不能重复/);
});
