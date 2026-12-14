// Run after npm run build. Serve the bundle and all API responses inside Playwright.
const assert = require('node:assert/strict');
const { test } = require('node:test');
const path = require('node:path');
const { chromium, expect } = require('@playwright/test');

const dist = path.resolve(__dirname, '../dist');
const now = Date.parse('2026-01-01T00:00:00Z') / 1000;
const button = (page, name) => page.getByRole('button', { name, exact: true });

async function dashboard(t, api) {
  const executablePath = process.env.CHECK_CHROME_PATH ||
    (process.platform === 'win32' ? 'C:/Program Files/Google/Chrome/Application/chrome.exe' : undefined);
  const browser = await chromium.launch({ executablePath, headless: true });
  t.after(() => browser.close());
  const page = await browser.newPage({ timezoneId: 'UTC', viewport: { width: 1440, height: 1080 } });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.clock.install({ time: new Date((now - 10) * 1000) });
  await page.clock.pauseAt(new Date(now * 1000));
  await page.route('**/*', async route => {
    const request = route.request();
    const { origin, pathname, searchParams } = new URL(request.url());
    if (origin === 'https://fonts.googleapis.com' && pathname === '/css2') {
      return route.fulfill({ contentType: 'text/css', body: '' });
    }
    if (pathname === '/') return route.fulfill({ path: path.join(dist, 'index.html') });
    if (pathname.startsWith('/assets/')) {
      return route.fulfill({ path: path.join(dist, 'assets', path.basename(pathname)) });
    }
    if (pathname.endsWith('/query') || pathname.endsWith('/query_range')) {
      const discovery = searchParams.get('query')?.startsWith('count by');
      const result = discovery ? [{ metric: { model_name: 'archive' }, value: [now, '0'] }] : [];
      const resultType = pathname.endsWith('/query') ? 'vector' : 'matrix';
      return route.fulfill({ json: { status: 'success', data: { resultType, result } } });
    }
    const response = await api(pathname, request);
    if (response) return route.fulfill(response);
    errors.push(`Unexpected ${request.method()} ${pathname}`);
    return route.abort();
  });
  await page.goto('http://localhost/');
  await expect(page.locator('#model')).toHaveValue('archive');
  if (process.env.CHECK_PROXY !== '1') {
    await button(page, '填写认证').click();
    await page.locator('.settings-field input').fill('Bearer local-fixture');
    await button(page, '应用设置').click();
  }
  return page;
}

test('polling respects Retry-After across tab changes and resets backoff after recovery', async t => {
  const task = {
    replay_id: 'poll-task', source_model: 'archive', target_model: 'gray',
    start_time: now - 600, end_time: now - 300, status: 'running',
    request_count: 10, sent_count: 8, completed_count: 3
  };
  let polls = 0;
  const page = await dashboard(t, (pathname, request) => {
    if (pathname === '/api/replays/active') return { json: { active: true, task } };
    if (pathname !== '/api/replays/poll-task' || request.method() !== 'GET') return;
    switch (++polls) {
      case 1: return { status: 429, headers: { 'Retry-After': '8' }, json: { error: 'busy' } };
      case 2: return { status: 503, json: { error: 'offline' } };
      case 3: return { json: { ...task, completed_count: 6 } };
      case 4: return { status: 503, json: { error: 'temporary' } };
      default: return { json: { ...task, status: 'succeeded', sent_count: 10, completed_count: 10 } };
    }
  });
  const progress = page.getByRole('progressbar');
  const error = page.locator('.replay-progress-error');
  const hide = hidden => page.evaluate(value => {
    Object.defineProperty(document, 'hidden', { configurable: true, value });
    document.dispatchEvent(new Event('visibilitychange'));
  }, hidden);
  await expect(error).toContainText('HTTP 429');
  await expect(progress).toHaveAttribute('aria-valuenow', '3');
  await hide(true);
  await page.clock.runFor(4000);
  await hide(false);
  await page.clock.runFor(3999);
  assert.equal(polls, 1);
  await expect(error).toContainText('HTTP 429');
  await page.clock.runFor(1);
  await expect(error).toContainText('offline');
  await page.clock.runFor(9999);
  assert.equal(polls, 2, 'second consecutive failure waits ten seconds');
  await page.clock.runFor(1);
  await expect(progress).toHaveAttribute('aria-valuenow', '6');
  await expect(error).toHaveCount(0);

  await page.clock.runFor(1999);
  assert.equal(polls, 3, 'normal polling waits the full two seconds after recovery');
  await hide(true);
  await page.clock.runFor(1001);
  assert.equal(polls, 3, 'a poll due while the tab is hidden must not send a request');
  await hide(false);
  await expect(error).toContainText('temporary');
  assert.equal(polls, 4, 'showing the tab immediately resumes the overdue poll');
  await expect(progress).toHaveAttribute('aria-valuenow', '6');
  await page.clock.runFor(4999);
  assert.equal(polls, 4, 'a success resets the next backoff to five seconds');
  await page.clock.runFor(1);
  await expect(progress).toHaveAttribute('aria-valuenow', '10');
  await expect(page.locator('.replay-panel .badge')).toHaveText('已完成');
  await hide(true);
  await hide(false);
  await page.clock.runFor(10000);
  assert.equal(polls, 5, 'a completed task must stay stopped after the tab is shown');
});

test('a late target list cannot invalidate the new selection or change the confirmed replay', async t => {
  let release;
  const firstList = new Promise(resolve => { release = resolve; });
  let lists = 0;
  const creates = [];
  const page = await dashboard(t, async (pathname, request) => {
    if (pathname === '/api/replays/active') return { json: { active: false, task: null } };
    if (pathname === '/api/models') {
      if (++lists === 1) {
        await firstList;
        return { json: { target_models: ['old-target'] } };
      }
      return { json: { target_models: ['gray-v2', 'gray-v3'] } };
    }
    if (pathname === '/api/replays' && request.method() === 'POST') {
      creates.push(request.postDataJSON());
      return { json: { replay_id: 'new-selection', status: 'succeeded', request_count: 0 } };
    }
  });
  t.after(() => release());
  await page.getByLabel('开始时间', { exact: true }).fill('2026-01-01T07:40:05');
  await page.getByLabel('结束时间', { exact: true }).fill('2026-01-01T07:55:10');
  await page.locator('#replay-speed').selectOption('0.5');
  await button(page, '选择打流目标').click();
  await expect.poll(() => lists).toBe(1);
  await button(page, '关闭').click();
  await button(page, '选择打流目标').click();
  await button(page, 'gray-v3').click();
  await button(page, '确认回放').click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toContainText('gray-v3');
  const finished = page.waitForEvent('requestfinished', req => req.url().endsWith('/api/models'));
  release();
  await finished;
  await page.clock.runFor(32);
  await expect(dialog).toContainText('gray-v3');
  assert.equal(creates.length, 0);
  await button(page, '开始回放').click();
  await expect(page.locator('.replay-actions code')).toHaveText('new-selection');
  assert.equal(lists, 2);
  assert.deepEqual(creates, [{
    source_model: 'archive', target_model: 'gray-v3', speed: 0.5,
    start_time: now - 1195, end_time: now - 290
  }]);
});
