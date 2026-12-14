import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import {
  deriveKvCurrent, emptyCacheData, parseCacheResult, retainReplayCache
} from '../src/replayCacheData';

const matrix = (result: unknown[]) => ({ status: 'success', data: { resultType: 'matrix', result } });
const grid = { start: 100, end: 160, step: 15 };

test('gaps and reordered KV samples preserve instance identity and the first peak after completion', () => {
  const a = {
    metric: { __name__: 'kv_usage', model_name: 'gray', instance: 'a', engine: '0' },
    values: [[145, '62'], [130, '95'], [160, 'NaN'], [100, '0']]
  };
  const b = {
    metric: { engine: '0', instance: 'b', model_name: 'gray' },
    values: [[160, '12'], [130, '95'], [115, '95']]
  };
  const trend = parseCacheResult(matrix([a, b]), 'kv', 'matrix', 160, grid);
  assert.deepEqual(trend.series[0].points.map(point => point.value), [0, undefined, 95, 62, undefined]);
  const running = deriveKvCurrent(trend, false);
  assert.equal(running.name, 'engine=0 · instance=a');
  assert.equal(running.value, 62);
  assert.equal(running.observedAt, 145);

  const peak = deriveKvCurrent(trend, true);
  assert.equal(peak.name, 'engine=0 · instance=b');
  assert.equal(peak.value, 95);
  assert.equal(peak.observedAt, 115);

  const alias = { metric: { engine: '0', instance: 'a', model_name: 'gray' }, values: [[160, '71']] };
  const refreshed = parseCacheResult(matrix([b, alias]), 'kv', 'matrix', 160, grid);
  assert.equal(refreshed.series[1].id, trend.series[0].id);
  assert.throws(() => parseCacheResult(matrix([a, alias]), 'kv', 'matrix', 160, grid), /重复序列/);
});

test('independent counter failures retain only the affected observations until an empty or zero result arrives', () => {
  const rate = (at: number, value: string) => parseCacheResult(
    matrix([{ metric: {}, values: [[at, value]] }]), 'hitRate', 'matrix', at
  );
  const tokens = (at: number) => parseCacheResult(
    matrix([{ metric: {}, values: [[100, '130'], [at, '250']] }]), 'hitTokens', 'matrix', at
  );
  const initial = emptyCacheData();
  initial.hitRate.current = rate(130, '40');
  initial.hitTokens.trend = tokens(130);

  const partial = emptyCacheData();
  partial.hitRate.current = { series: [], error: 'rate timeout' };
  partial.hitRate.trend = rate(145, '57');
  partial.hitTokens.current = tokens(145);
  partial.hitTokens.trend = { series: [], error: 'HTTP 503' };
  const retained = retainReplayCache(initial, partial);
  assert.deepEqual(retained.hitRate.current, { ...initial.hitRate.current, error: 'rate timeout' });
  assert.deepEqual(retained.hitTokens.trend, { ...initial.hitTokens.trend, error: 'HTTP 503' });
  assert.equal(retained.hitRate.trend.value, 57);
  assert.equal(retained.hitTokens.current.observedAt, 145);

  const retry = emptyCacheData();
  retry.hitRate.current = rate(160, '0');
  retry.hitTokens.trend = parseCacheResult(matrix([]), 'hitTokens', 'matrix', 160);
  const recovered = retainReplayCache(retained, retry);
  assert.equal(recovered.hitRate.current.value, 0);
  assert.equal(recovered.hitRate.current.error, undefined);
  assert.equal(recovered.hitTokens.trend.error, undefined);
  assert.equal(recovered.hitTokens.trend.observedAt, 160);
  assert.deepEqual(recovered.hitTokens.trend.series, []);
  assert.equal(initial.hitRate.current.error, undefined);
});
