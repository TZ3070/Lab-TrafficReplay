import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { localizeMessage, readLanguage, rememberLanguage, translate } from '../src/i18n';

function withLocalStorage(storage: Pick<Storage, 'getItem' | 'setItem'>, run: () => void): void {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: storage });
  try {
    run();
  } finally {
    if (original) Object.defineProperty(globalThis, 'localStorage', original);
    else delete (globalThis as { localStorage?: Storage }).localStorage;
  }
}

test('translation selects language, interpolates own values, and preserves unknown placeholders', () => {
  assert.equal(translate('en', '观测于 {time}', { time: '08:30' }), 'Observed at 08:30');
  assert.equal(translate('zh', '观测于 {time}', { time: '08:30' }), '观测于 08:30');
  const values = Object.assign(Object.create({ total: 10 }), { completed: 0 });
  assert.equal(translate('en', '已完成 {completed} / {total} 个请求', values), '0 of {total} requests completed');
  assert.equal(translate('en', '未知文案 {name}'), '未知文案 {name}');
  assert.equal(translate('en', '未知文案 {name}', { other: 'value' }), '未知文案 {name}');
});

test('error localization translates known messages without rewriting unknown upstream details', () => {
  assert.equal(localizeMessage('en', 'Prometheus 查询失败'), 'Prometheus query failed');
  assert.equal(
    localizeMessage('en', '指标模型 qwen-v3 对应多个回放别名，请配置唯一对应关系'),
    'Metric model qwen-v3 maps to multiple replay aliases. Configure a unique mapping.'
  );
  assert.equal(localizeMessage('en', 'upstream timeout for model qwen-v3'), 'upstream timeout for model qwen-v3');
  assert.equal(localizeMessage('zh', 'Prometheus 查询失败'), 'Prometheus 查询失败');
});

test('language preference defaults safely, reads supported values, and tolerates storage failures', () => {
  withLocalStorage({ getItem: () => null, setItem: () => undefined }, () => {
    assert.equal(readLanguage(), 'zh');
  });
  withLocalStorage({ getItem: () => 'en', setItem: () => undefined }, () => {
    assert.equal(readLanguage(), 'en');
  });
  withLocalStorage({ getItem: () => 'fr', setItem: () => undefined }, () => {
    assert.equal(readLanguage(), 'zh');
  });
  withLocalStorage({
    getItem: () => { throw new Error('storage unavailable'); },
    setItem: () => { throw new Error('storage unavailable'); }
  }, () => {
    assert.equal(readLanguage(), 'zh');
    assert.doesNotThrow(() => rememberLanguage('en'));
  });
});

test('language preference is persisted under the application key', () => {
  let saved: [string, string] | undefined;
  withLocalStorage({
    getItem: () => null,
    setItem: (key, value) => { saved = [key, value]; }
  }, () => rememberLanguage('en'));
  assert.deepEqual(saved, ['trafficReplay.language', 'en']);
});
