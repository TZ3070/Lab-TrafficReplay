import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { applyThroughputResult, emptyThroughputData, parseThroughput } from '../src/replayThroughputData';

function observation(values: [number, string][], end = 175) {
  const result = [{ metric: { requested_model: 'gray' }, values }];
  return parseThroughput(
    { status: 'success', data: { resultType: 'matrix', result } }, 'gray',
    { range: { start: 100, end }, evaluatedAt: end }, 15
  );
}

test('output arriving first only forms totals at matching finite samples, including real zeros', () => {
  const output = observation([[175, '8'], [145, '1e308'], [100, '0'], [130, '3'], [160, '+Inf']]);
  const input = observation([[145, '1e308'], [115, '7'], [100, '0'], [160, '20'], [175, '2.5']]);
  const pending = applyThroughputResult(emptyThroughputData(), 'output', output, 1);
  assert.deepEqual(pending.total.points, []);
  assert.equal(pending.total.batch, undefined);
  const complete = applyThroughputResult(pending, 'input', input, 1);
  assert.deepEqual(complete.total.points, [
    { timestamp: 100, value: 0 },
    { timestamp: 115, value: undefined },
    { timestamp: 130, value: undefined },
    { timestamp: 145, value: undefined },
    { timestamp: 160, value: undefined },
    { timestamp: 175, value: 10.5 }
  ]);
  assert.equal(complete.total.observedAt, 175);
  assert.equal(complete.total.error, undefined);
});

test('alternating failures at a frozen end time cannot combine two individually fresh directions', () => {
  const input = applyThroughputResult(emptyThroughputData(), 'input', observation([[175, '7']]), 1);
  const initial = applyThroughputResult(input, 'output', observation([[175, '3']]), 1);
  let data = applyThroughputResult(initial, 'input', { points: [], error: 'HTTP 503' }, 2);
  data = applyThroughputResult(data, 'output', observation([[175, '14']]), 2);
  assert.equal(data.input.batch, 1);
  assert.equal(data.output.batch, 2);
  assert.equal(data.total.points.at(-1)?.value, 10);
  assert.ok(data.total.error);

  data = applyThroughputResult(data, 'input', observation([[175, '9']]), 3);
  assert.equal(data.input.error, undefined);
  assert.equal(data.input.observedAt, data.output.observedAt);
  assert.equal(data.total.batch, 1, 'the same end time does not make two retries a single batch');
  data = applyThroughputResult(data, 'output', { points: [], error: 'timeout' }, 3);
  assert.equal(data.output.points.at(-1)?.value, 14);
  assert.equal(data.total.points.at(-1)?.value, 10);

  data = applyThroughputResult(data, 'output', observation([[160, '4']]), 4);
  data = applyThroughputResult(data, 'input', observation([[160, '2'], [175, '8']]), 4);
  assert.equal(data.total.batch, 4);
  assert.equal(data.total.error, undefined);
  assert.deepEqual(data.total.points.slice(-2), [
    { timestamp: 160, value: 6 }, { timestamp: 175, value: undefined }
  ]);
  assert.equal(initial.total.points.at(-1)?.value, 10);
});
