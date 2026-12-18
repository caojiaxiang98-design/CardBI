import assert from 'node:assert/strict';
import test from 'node:test';
import { collectionDates, dayCounts, retryRequest } from '../src/collection-data.ts';

test('blank dates use the server default without sending an end date', () => {
  assert.deepEqual(collectionDates('', '', '2026-11-17'), { start_date: '2026-11-17' });
  assert.deepEqual(collectionDates('', '2026-10-29', '2026-11-17'), {
    start_date: '2026-10-29', end_date: '2026-10-29',
  });
  assert.throws(() => collectionDates('2026-11-18', '', '2026-11-17'));
});

test('source zero without export differs from a verified CSV with zero scoped rows', () => {
  assert.deepEqual(dayCounts({ source_rows: 0, status: 'no_records' }),
    [0, undefined, undefined, undefined, undefined, undefined]);
  assert.deepEqual(dayCounts({
    day: '2026-10-29', source_rows: 12, scoped_rows: 0,
    inserted_rows: 0, existing_rows: 0, duplicates: 0, status: 'no_records',
  }), [12, 12, 0, 0, 0, 0]);
});

test('retry requires explicit acknowledgement and rejects resolved units', () => {
  const unit = { id: 'a', status: 'needs_review', resolved_at: null };
  assert.throws(() => retryRequest(unit, false));
  assert.deepEqual(retryRequest(unit, true), { unit_ids: ['a'], confirmed_source_idle: true });
  assert.deepEqual(retryRequest({ ...unit, status: 'failed' }, true), {
    unit_ids: ['a'], confirmed_source_idle: false,
  });
  assert.throws(() => retryRequest({ ...unit, resolved_at: '2026-10-29' }, true));
});
