import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { chartTime } from '../src/chartTime';
import { normalizeRange, promPath, queryTiming } from '../src/data';
import { updateLoadAxis } from '../src/loadAxis';
import { fromInput, toInput } from '../src/time';
import type { LoadData } from '../src/types';

test('a reverse brush across Shanghai New Year round-trips to the same API seconds as typed input', () => {
  const midnight = Date.parse('2025-12-31T16:00:00Z') / 1000;
  const window = { start: midnight - 900, end: midnight + 900 };
  const axis = chartTime(window);
  const selected = normalizeRange(
    axis.fromAxis(midnight * 1000 + 8250), axis.fromAxis(midnight * 1000 - 4750), window
  );
  assert.deepEqual(selected, { start: midnight - 5, end: midnight + 8 });
  assert.equal(toInput(selected.start), '2025-12-31T23:59:55');
  assert.equal(toInput(selected.end), '2026-01-01T00:00:08');
  assert.deepEqual(selected, { start: fromInput('2025-12-31T23:59:55'), end: fromInput('2026-01-01T00:00:08') });
  assert.equal(selected.end - selected.start, 13);
});

test('a pinned leap-day window clips drag endpoints and keeps its original query range', () => {
  const end = fromInput('2024-03-01T00:00');
  const window = queryTiming(86400, end);
  const axis = chartTime(window);
  assert.equal(axis.format(axis.min), '02/29\n00:00');
  assert.equal(axis.format(axis.max), '03/01\n00:00');
  const clipped = normalizeRange(axis.fromAxis(axis.max + 5700), end - 90, window);
  assert.deepEqual(clipped, { start: end - 90, end });
  const outside = normalizeRange(end + 1, end + 12, window);
  assert.equal(outside.start, outside.end);
  const query = new URL(promPath('up', window), 'http://localhost').searchParams;
  assert.equal(query.get('start'), String(end - 86400));
  assert.equal(query.get('end'), String(end));
  assert.equal(query.get('step'), '1440');
});

function load(running: number, waiting: number): LoadData {
  const row = (value: number) => [{ id: 'model', name: 'model', points: [{ timestamp: 100, value }] }];
  return { running: row(running), waiting: row(waiting), errors: [] };
}

test('switching just the source model drops its old peak while the active replay keeps refreshing', () => {
  const old = load(900, 400);
  const replay = load(30, 5);
  const initial = updateLoadAxis(undefined, 'model-a', 'task', old, replay);
  const switching = updateLoadAxis(initial, 'model-b', 'task', old, replay);
  assert.deepEqual(switching.max, { running: 40, waiting: 10 });
  const refreshed = updateLoadAxis(switching, 'model-b', 'task', old, load(45, 12));
  assert.deepEqual(refreshed.max, { running: 60, waiting: 20 });
  const history = load(20, 40);
  const loaded = updateLoadAxis(refreshed, 'model-b', 'task', history, refreshed.replay);
  assert.deepEqual(loaded.max, { running: 60, waiting: 50 });
  const nextTask = updateLoadAxis(loaded, 'model-b', 'next-task', history, loaded.replay);
  assert.deepEqual(nextTask.max, { running: 30, waiting: 50 });
});
