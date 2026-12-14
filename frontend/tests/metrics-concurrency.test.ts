import { strict as assert } from 'node:assert';
import { test, type TestContext } from 'node:test';
import { ApiError, requestPrometheus } from '../src/data';

function mockMetrics(t: TestContext, fetch: typeof globalThis.fetch) {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'window');
  Object.defineProperty(globalThis, 'window', { configurable: true, value: { setTimeout } });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'window', original);
    else Reflect.deleteProperty(globalThis, 'window');
  });
  t.mock.method(globalThis, 'fetch', fetch);
  let now = Date.parse('2026-01-01T00:00:00Z');
  t.mock.method(Date, 'now', () => now);
  return (ms: number) => now += ms;
}

for (const lateStatus of [200, 503]) {
  test(`late HTTP ${lateStatus} cannot replace, evict or extend the final replay sample`, async t => {
    const path = `/api/late-${lateStatus}/query?query=ttft`;
    let releaseEarly!: (response: Response) => void;
    let releaseFinal!: (response: Response) => void;
    const earlyResponse = new Promise<Response>(resolve => { releaseEarly = resolve; });
    const finalResponse = new Promise<Response>(resolve => { releaseFinal = resolve; });
    let calls = 0;
    const advance = mockMetrics(t, async () => {
      calls++;
      if (calls === 1) return earlyResponse;
      if (calls === 2) return finalResponse;
      return Response.json({ sample: calls });
    });

    const early = requestPrometheus(path);
    const freshAfter = advance(1000);
    const final = requestPrometheus(path, { freshAfter });
    assert.equal(calls, 2, 'settling must bypass the pending pre-deadline query');
    assert.equal(requestPrometheus(path, { freshAfter }), final);
    advance(2000);
    releaseFinal(Response.json({ sample: 2 }));
    assert.deepEqual(await final, { sample: 2 });

    advance(5000);
    releaseEarly(Response.json({ sample: 1 }, { status: lateStatus }));
    if (lateStatus === 200) assert.deepEqual(await early, { sample: 1 });
    else await assert.rejects(early, { status: 503 });
    advance(24999);
    assert.deepEqual(await requestPrometheus(path), { sample: 2 });
    assert.equal(calls, 2);
    advance(1);
    assert.deepEqual(await requestPrometheus(path), { sample: 3 }, 'TTL starts at the final response');
  });
}

test('a shared non-JSON proxy error allows one immediate retry for all waiting consumers', async t => {
  const path = '/api/proxy-retry/query?query=ttft';
  let calls = 0;
  mockMetrics(t, async () => ++calls === 1
    ? new Response('<html>Bad gateway</html>', { status: 502 })
    : Response.json({ sample: 0 }));

  const read = () => requestPrometheus(path);
  const failed = await Promise.allSettled([read(), read()]);
  assert.equal(calls, 1);
  for (const result of failed) {
    assert(result.status === 'rejected' && result.reason instanceof ApiError);
    assert.equal(result.reason.status, 502);
    assert.match(result.reason.message, /非 JSON/);
  }
  assert.deepEqual(await Promise.all([read(), read()]), [{ sample: 0 }, { sample: 0 }]);
  assert.deepEqual(await read(), { sample: 0 });
  assert.equal(calls, 2);
});

test('an HTTP-date rate limit covers both gray query routes until the exact retry time', async t => {
  const instant = '/api/retry-date/query?query=load';
  const range = '/api/retry-date/query_range?query=load';
  const calls: string[] = [];
  const advance = mockMetrics(t, async path => {
    calls.push(String(path));
    return calls.length === 1
      ? Response.json({ error: 'busy' }, { status: 429, headers: {
        'Retry-After': new Date(Date.now() + 8000).toUTCString()
      } })
      : Response.json({ sample: 12 });
  });

  await assert.rejects(requestPrometheus(instant), { status: 429, retryAfterMs: 8000 });
  advance(7999);
  await assert.rejects(requestPrometheus(range), { status: 429, retryAfterMs: 1 });
  assert.deepEqual(calls, [instant]);
  advance(1);
  assert.deepEqual(await requestPrometheus(range), { sample: 12 });
  assert.deepEqual(calls, [instant, range]);
});
