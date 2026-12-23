import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { applyReplayResponse, restoreReplay } from '../src/replay';
import { createReplayCacheConfig, replayCachePlan } from '../src/replayCacheData';
import { replayLatencyWindow, replayLoadWindow } from '../src/replayLatencyData';
import { createReplayThroughputConfig } from '../src/replayThroughputData';
import { replayTrendCanSettle, replayTrendHasInsufficientWindow, replayTrendPlan } from '../src/replayTrendData';

const latency = { scrapeSeconds: 15, windowSeconds: 60 };
const cache = createReplayCacheConfig({}, latency.scrapeSeconds);
const preparing = restoreReplay({
  replay_id: 'timeline', source_model: 'archive', target_model: 'gray',
  start_time: 100, end_time: 500, status: 'preparing', revision: 1
});
const running = applyReplayResponse({ status: 'running', started_at: 1000.25, revision: 2 }, preparing, 1006);

test('observations use actual dispatch time even when the first running response arrives late', () => {
  assert.equal(replayLoadWindow(preparing, 1000, latency), undefined);
  assert.equal(replayCachePlan(preparing, 1000, cache), undefined);
  assert.equal(replayLatencyWindow(preparing, 1000, latency), undefined);
  assert.equal(replayTrendPlan(preparing, 1000, latency), undefined);

  assert.equal(replayLoadWindow(running, 1006, latency)?.range.start, 1000.25);
  assert.deepEqual(replayCachePlan(running, 1006, cache)?.range, { start: 1001, end: 1006 });
  assert.equal(replayLatencyWindow(running, 1030.99, latency), undefined);
  assert.equal(replayLatencyWindow(running, 1031, latency)?.windowSeconds, 30);
  assert.equal(replayTrendPlan(running, 1060.99, latency), undefined);
  assert.equal(replayCachePlan(running, 1060.99, cache)?.rateRange, undefined);
  const first = { start: 1061, end: 1061 };
  assert.deepEqual(replayTrendPlan(running, 1061, latency)?.range, first);
  assert.deepEqual(replayCachePlan(running, 1061, cache)?.rateRange, first);
});

test('a short cancellation can yield latency and LiteLLM throughput without a full vLLM trend', () => {
  const cancelling = applyReplayResponse({
    status: 'cancelling', revision: 3, cancel_requested_at: 1010
  }, running, 1011);
  assert.equal(replayCachePlan(cancelling, 1011, cache)?.terminal, false);
  assert.equal(replayTrendHasInsufficientWindow(cancelling, latency), false);
  const ended = applyReplayResponse({
    status: 'cancelled', revision: 4, finished_at: 1015.5
  }, cancelling, 1017);
  assert.equal(replayTrendHasInsufficientWindow(ended, latency), true);
  assert.equal(replayTrendPlan(ended, 2000, latency), undefined);
  assert.equal(replayCachePlan(ended, 2000, cache)?.rateRange, undefined);
  assert.deepEqual(replayLatencyWindow(ended, 2000, latency), {
    evaluatedAt: 1046, windowSeconds: 45, settleAfter: 1076
  });
  assert.deepEqual(replayLoadWindow(ended, 2000, latency)?.range, { start: 1000.25, end: 1045.5 });

  const tokens = createReplayThroughputConfig({}, 10);
  assert.equal(replayTrendHasInsufficientWindow(ended, tokens, tokens.tailSeconds), false);
  assert.deepEqual(replayTrendPlan(ended, 2000, tokens, tokens.tailSeconds)?.range, { start: 1061, end: 1076 });
});

test('a restored task freezes each trend only after its own tail and cache delay', () => {
  const ended = restoreReplay({
    replay_id: 'timeline', status: 'succeeded', revision: 5, finished_at: 1100.75
  }, {}, running);
  const tokens = createReplayThroughputConfig({ VITE_REPLAY_THROUGHPUT_CONFIG: '{"scrapeSeconds":20,"tailSeconds":90}' });
  const early = replayTrendPlan(ended, 1120, latency)!;
  assert.equal(replayTrendCanSettle(early, 2000), false);

  const final = replayTrendPlan(ended, 1161, latency)!;
  assert.deepEqual(final.range, { start: 1061, end: 1131 });
  assert.deepEqual(replayCachePlan(ended, 1161, cache)?.rateRange, final.range);
  assert.equal(replayTrendCanSettle(final, 1160.99), false);
  assert.equal(replayTrendCanSettle(final, 1161), true);
  const pending = replayTrendPlan(ended, 1161, tokens, tokens.tailSeconds)!;
  assert.deepEqual(pending.range, { start: 1081, end: 1161 });
  assert.equal(replayTrendCanSettle(pending, 1221), false);

  const settled = replayTrendPlan(ended, 1221, tokens, tokens.tailSeconds)!;
  assert.equal(settled.range.end, 1191);
  assert.equal(replayTrendCanSettle(settled, 1221), true);
  const stale = applyReplayResponse({ status: 'running', revision: 4, started_at: 1080 }, ended, 2000);
  assert.deepEqual(replayTrendPlan(stale, 2000, latency), final);
  assert.deepEqual(replayTrendPlan(stale, 2000, tokens, tokens.tailSeconds), settled);
});
