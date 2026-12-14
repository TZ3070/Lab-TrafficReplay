import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import LatencyCard from '../src/LatencyCard';
import ReplayProgress from '../src/ReplayProgress';
import { emptyMetrics, parseLatencyVector } from '../src/data';
import { applyReplayResponse, restoreReplay } from '../src/replay';
import { retainReplayLatency, type ReplayLatencyMetrics } from '../src/replayLatencyData';
import type { Replay } from '../src/types';

test('latency card keeps the last sample visible and localizes a replay query error', () => {
  const markup = renderToStaticMarkup(createElement(LatencyCard, {
    metricKey: 'ttft',
    metric: { value: 0.123, error: 'Prometheus 查询失败' },
    loading: false,
    language: 'en',
    kind: 'replay'
  }));

  assert(markup.includes('data-replay-metric="ttft"'));
  assert(markup.includes('0.123'));
  assert(markup.includes('Query failed · Showing previous data'));
  assert(markup.includes('<summary>Error details</summary>'));
  assert(markup.includes('Prometheus query failed'));
});

test('latency card distinguishes loading with no sample from an empty completed query', () => {
  const loading = renderToStaticMarkup(createElement(LatencyCard, {
    metricKey: 'e2e', metric: {}, loading: true, language: 'en'
  }));
  const empty = renderToStaticMarkup(createElement(LatencyCard, {
    metricKey: 'e2e', metric: {}, loading: false, language: 'en'
  }));

  assert(loading.includes('Querying…'));
  assert(!loading.includes('No samples'));
  assert(empty.includes('No samples · Check metrics and model labels'));
  assert(!empty.includes('Querying…'));
});

test('replay progress exposes indeterminate accessible state until the total is known', () => {
  const replay = restoreReplay({
    replay_id: 'preparing-task', source_model: 'archive', target_model: 'target',
    start_time: 100, end_time: 200, status: 'preparing',
    progress: { ready: false, sent: 0, completed: 0 }
  });
  const markup = renderToStaticMarkup(createElement(ReplayProgress, { replay, language: 'en' }));

  assert(markup.includes('class="replay-progress-track indeterminate"'));
  assert(markup.includes('role="progressbar"'));
  assert(markup.includes('aria-valuetext="Total request count is not yet known"'));
  assert(!markup.includes('aria-valuenow='));
});

test('replay progress reports the known count and completed requests accessibly', () => {
  const replay = restoreReplay({
    replay_id: 'failed-task', source_model: 'archive', target_model: 'target',
    start_time: 100, end_time: 200, status: 'failed', failed_count: 1,
    progress: { ready: true, total: 10, sent: 10, completed: 9 }
  });
  const markup = renderToStaticMarkup(createElement(ReplayProgress, { replay, language: 'en' }));

  assert(markup.includes('aria-valuemin="0"'));
  assert(markup.includes('aria-valuemax="10"'));
  assert(markup.includes('aria-valuenow="9"'));
  assert(markup.includes('90%'));
  assert(markup.includes('1 failed'));
});

test('PD latency rows survive an outage, then disappear after a successful empty observation', () => {
  const model = 'Qwen-Gray';
  const vector = (samples: [string, string][]) => parseLatencyVector({
    status: 'success', data: { resultType: 'vector', result: samples.map(([role, value], engine) => ({
      metric: { model_name: model, role, engine: String(engine) }, value: [100, value]
    })) }
  }, model);
  const render = ({ ttft }: ReplayLatencyMetrics) => renderToStaticMarkup(createElement(LatencyCard, {
    metricKey: 'ttft', kind: 'replay', metric: ttft, observedAt: ttft.observedAt, language: 'en', loading: false
  }));
  const ttft = vector([['prefill', '0.1'], ['prefill', '0.3'], ['prefill', 'NaN'], ['decode', '0']]);
  const initial = retainReplayLatency(emptyMetrics, { ...emptyMetrics, ttft }, 100);
  const stale = retainReplayLatency(initial, { ...emptyMetrics, ttft: { error: 'HTTP 503' } }, 130);
  const staleCard = render(stale);
  assert.match(staleCard, /Qwen-Gray · prefill<\/span><strong[^>]*>0\.2 /);
  assert.match(staleCard, /Qwen-Gray · decode<\/span><strong[^>]*>0 /);
  assert.match(staleCard, /Showing previous data/);
  assert.match(staleCard, /Observed at 1970\/01\/01 08:01:40/);

  const cleared = retainReplayLatency(stale, { ...emptyMetrics, ttft: vector([]) }, 160);
  const emptyCard = render(cleared);
  assert.match(emptyCard, /No samples/);
  assert.match(emptyCard, /Observed at 1970\/01\/01 08:02:40/);
  assert.doesNotMatch(emptyCard, /Qwen-Gray|HTTP 503|Showing previous data/);
});

test('a delayed poll cannot reopen a cancelled replay or change its visible and accessible counts', () => {
  const render = (replay: Replay) => renderToStaticMarkup(createElement(ReplayProgress, { replay, language: 'en' }));
  const running = restoreReplay({
    replay_id: 'cancel-race', source_model: 'archive', target_model: 'gray',
    start_time: 100, end_time: 200, status: 'running', revision: 1,
    progress: { ready: true, total: 80, sent: 64, completed: 40 }
  });
  const pending = applyReplayResponse({ status: 'cancelling', revision: 3 }, running, 310);
  const late = applyReplayResponse({ status: 'running', revision: 2, completed_count: 60 }, pending, 311);
  assert.match(render(late), /Cancelling\. Waiting for submitted requests/);
  assert.match(render(late), /aria-valuenow="40"/);

  const stopped = applyReplayResponse({
    status: 'cancelled', revision: 4, completed_count: 50, failed_count: 2, finished_at: 312
  }, late, 313);
  const final = render(applyReplayResponse({ status: 'running', revision: 5, completed_count: 80 }, stopped, 314));
  assert.match(final, /Task stopped\. Showing actual progress/);
  assert.match(final, /62\.5%/);
  assert.match(final, /aria-valuenow="50"/);
  assert.match(final, /aria-valuetext="50 of 80 requests completed"/);
  assert.match(final, /2 failed/);
  assert.doesNotMatch(final, /Cancelling|100%/);
});
