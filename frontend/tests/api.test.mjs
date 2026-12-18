import assert from 'node:assert/strict';
import test from 'node:test';
import { api } from '../src/api.ts';

test('local API sends collection requests without authentication headers', async context => {
  const payload = { start_date: '2026-11-06', end_date: '2026-11-06' };
  const fetch = context.mock.method(globalThis, 'fetch', async () =>
    new Response(JSON.stringify({ job_id: 'local-test' }), { status: 202 }));

  assert.deepEqual(await api('collection/jobs', { body: payload }), { job_id: 'local-test' });
  const [path, options] = fetch.mock.calls[0].arguments;
  assert.equal(path, '/api/collection/jobs');
  assert.equal(new Headers(options.headers).has('Authorization'), false);
  assert.deepEqual(JSON.parse(options.body), payload);
});
