import { strict as assert } from 'node:assert';
import { test, type TestContext } from 'node:test';
import { applyReplayResponse, restoreReplay } from '../src/replay';
import { readPending, readSnapshot, savePending, saveSnapshot } from '../src/replayStorage';

function useStorage(t: TestContext, name: 'localStorage' | 'sessionStorage') {
  const original = Object.getOwnPropertyDescriptor(globalThis, name);
  const data = new Map<string, string>();
  const storage = {
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => data.set(key, value),
    removeItem: (key: string) => data.delete(key)
  };
  Object.defineProperty(globalThis, name, { configurable: true, value: storage });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, name, original);
    else Reflect.deleteProperty(globalThis, name);
  });
  return data;
}

const body = { source_model: 'archive', target_model: 'gray', start_time: 100, end_time: 190, speed: 2 };
const task = restoreReplay({
  ...body, replay_id: 'previous', status: 'running', revision: 6, started_at: 300,
  completed_count: 8, target: { metrics_labels: { model_name: 'gray-v2', deployment: 'canary' } }
});
const history = {
  modelId: 'archive', seconds: 180, range: { start: 60, end: 240 },
  selection: { start: 100, end: 190 }, relative: true, targetModelId: 'gray'
};

test('a damaged history window or task only invalidates its own part of the saved page', t => {
  const local = useStorage(t, 'localStorage');
  saveSnapshot('lab', { replay: task, history });
  const key = [...local.keys()][0];
  const saved = JSON.parse(local.get(key)!);
  local.set(key, JSON.stringify({ ...saved, replay: { ...saved.replay, status: 'obsolete' } }));
  assert.deepEqual(readSnapshot('lab'), { history, replay: undefined });

  local.set(key, JSON.stringify({ ...saved, history: { ...history, range: { start: 240, end: 60 } } }));
  const recovered = readSnapshot('lab');
  assert.equal(recovered.history, undefined);
  assert.equal(recovered.replay?.id, 'previous');
  assert.deepEqual(recovered.replay?.metricsLabels, task.metricsLabels);
  local.set(key, '{"replay":');
  assert.equal(readSnapshot('lab').replay, undefined);
  assert.equal(readSnapshot('lab').history, undefined);
  saveSnapshot('lab', { history });
  assert.deepEqual(readSnapshot('lab').history, history);
});

test('an unconfirmed retry needs the exact saved body and an unambiguous model pair', t => {
  const session = useStorage(t, 'sessionStorage');
  const pending = { key: 'retry-1', body, signature: JSON.stringify(body), context: { ...task, id: '' } };
  savePending('lab', pending);
  assert.deepEqual(readPending('lab')?.body, body);
  const key = [...session.keys()][0];
  const changed = { ...body, target_model: 'other' };
  session.set(key, JSON.stringify({ ...pending, body: changed }));
  assert.equal(readPending('lab'), undefined, 'a changed target cannot reuse the original signature');

  for (const invalid of [
    { ...body, model_id: 'legacy' }, { ...body, target_model: undefined },
    { ...body, source_model: '  ' }, { ...body, speed: '2' }, { ...body, end_time: 100 }
  ]) {
    session.set(key, JSON.stringify({ ...pending, body: invalid, signature: JSON.stringify(invalid) }));
    assert.equal(readPending('lab'), undefined, JSON.stringify(invalid));
  }
  savePending('lab', pending);
  assert.equal(readPending('lab')?.key, 'retry-1');
});

test('refresh resumes cancellation with its revision but a different active task starts independently', t => {
  useStorage(t, 'localStorage');
  const cancelling = applyReplayResponse({
    status: 'cancelling', cancel_requested_at: 310, revision: 7
  }, task, 311);
  saveSnapshot('lab', { replay: { ...cancelling, statusError: 'connection lost' }, history });
  const cached = readSnapshot('lab').replay!;
  assert.equal(cached.statusError, undefined);
  assert.equal(cached.revision, 7);
  const resumed = restoreReplay({
    replay_id: 'previous', status: 'running', revision: 6, completed_count: 12
  }, {}, cached);
  assert.equal(resumed.revision, 7);
  assert.equal(resumed.status, 'cancelling');
  assert.equal(resumed.cancelRequestedAt, 310);
  assert.equal(resumed.completedCount, 8);
  assert.throws(() => restoreReplay({ replay_id: 'new', status: 'queued' }, {}, cached), /模型或历史区间/);

  const replacement = restoreReplay({
    replay_id: 'new', source_model: 'archive-b', target_model: 'green', status: 'queued',
    revision: 1, start_time: 400, end_time: 460
  }, {}, cached);
  assert.equal(replacement.status, 'queued');
  assert.equal(replacement.metricsName, 'green');
  assert.deepEqual(replacement.source, { start: 400, end: 460 });
  assert.equal(replacement.metricsLabels, undefined);
  assert.equal(replacement.cancelRequestedAt, undefined);
  assert.equal(replacement.completedCount, undefined);
  assert.equal(replacement.speed, undefined);
});
