import assert from 'node:assert/strict';
import { afterEach, test } from 'node:test';
import { JSDOM } from 'jsdom';
import { loadSource } from './load-source.mjs';

const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/admin' });
Object.assign(globalThis, {
  window: dom.window, document: dom.window.document, navigator: dom.window.navigator,
  HTMLElement: dom.window.HTMLElement, Node: dom.window.Node,
});
const React = await import('react');
const { act, cleanup, fireEvent, render, waitFor, within } = await import('@testing-library/react');
const { SummaryQualityPanel } = loadSource('admin-summary-quality.tsx');
const { AdminSection } = loadSource('admin.tsx');
const { getSummaryQuality, getSummaryQualitySnapshot } = loadSource('api.ts');
const { onSessionExpired } = loadSource('http.ts');
const originalFetch = globalThis.fetch;
afterEach(() => { cleanup(); globalThis.fetch = originalFetch; });

const base = '/api/admin/summary-quality';
const item = id => ({
  id, title: `Снимок встречи ${id}`, created_at: '2026-12-04T09:30:00Z', source_type: 'audio',
  duration_seconds: 1800, model: 'MiniMax-M3', app_version: '1.1.11', prompt_version: 7,
  context_tokens: 98304, output_tokens: 8192, summary_preview: `Краткий обзор встречи ${id}.`,
});
const snapshot = (id, changes = {}) => ({ ...item(id), result: {
  title: `Протокол встречи ${id}`, language: 'ru', date_hint: '4 декабря 2026', participants: ['Анна', 'Борис'],
  summary: `Подробное саммари встречи ${id}.`, decisions: ['Запустить пилот'], key_points: ['Открыт вопрос бюджета'],
  decision_sources: [{ decision: 'Запустить пилот', turns: [1] }],
  action_items: [{ task: 'Подготовить план', assignee: 'Анна', due: 'К пятнице', priority: 'high', source_turns: [2] }],
  mom: { agenda: [{ topic: 'Подготовка пилота', discussion: 'Обсудили сроки и ресурсы.', outcome: 'Согласовали порядок работы.' }],
    next_meeting: 'В понедельник' },
}, ...changes });
const listing = (...ids) => ({ limit: 30, items: ids.map(item) });

function mockApi(handler) {
  globalThis.fetch = async (url, options) => {
    assert.ok(url.startsWith(base), `unexpected endpoint: ${url}`);
    assert.equal(options.credentials, 'include');
    assert.equal(options.cache, 'no-store');
    assert.ok(options.signal instanceof AbortSignal);
    return handler(url, options);
  };
}

test('admin tab shows the latest 30 snapshots and the complete read-only generated document', async () => {
  const calls = [];
  mockApi(url => {
    calls.push(url);
    return Response.json(url === base ? listing(...Array.from({ length: 30 }, (_, i) => 30 - i)) : snapshot(30));
  });
  const view = render(React.createElement(AdminSection, {
    auth: { configured: true, authenticated: true, username: 'admin' }, health: null,
    tab: 'summary-quality', onTab() {}, onAuth() {}, onHealth() {},
  }));
  assert.ok(view.getByRole('button', { name: 'Качество саммари' }).classList.contains('active'));
  await view.findByRole('heading', { name: 'Протокол встречи 30' });
  const list = within(view.getByRole('navigation', { name: 'Снимки генераций' }));
  assert.equal(list.getAllByRole('button').length, 30);
  assert.equal(list.getAllByRole('button')[0].getAttribute('aria-pressed'), 'true');
  const doc = within(view.getByRole('region', { name: 'Сохранённый протокол' }));
  for (const text of ['Подробное саммари встречи 30.', 'Запустить пилот', 'Открыт вопрос бюджета',
    'Подготовить план', 'К пятнице', 'Обсудили сроки и ресурсы.', 'В понедельник', 'MiniMax-M3']) {
    assert.ok(doc.getByText(text));
  }
  assert.match(doc.getByText(/Версии/).parentElement.textContent, /MoM 1\.1\.11 · промпт 7/);
  assert.ok(doc.getByText('Параметры генерации'));
  assert.match(doc.getByText(/Контекст:/).textContent.replace(/\s/g, ''), /Контекст:98304токенов/);
  assert.deepEqual(calls, [base, `${base}/30`]);
  assert.equal(view.queryByRole('button', { name: /Редактировать|Отправить|Реплика/ }), null);
  assert.equal(view.container.querySelector('audio,video,input[type="range"]'), null);
  assert.ok(view.getByText(/История сохраняется при удалении встреч/));
});

test('unauthenticated admin section does not mount the snapshot panel or request private data', () => {
  globalThis.fetch = () => assert.fail('private snapshots must not load before admin authentication');
  const view = render(React.createElement(AdminSection, {
    auth: { configured: true, authenticated: false }, health: null,
    tab: 'summary-quality', onTab() {}, onAuth() {}, onHealth() {},
  }));
  assert.ok(view.getByRole('button', { name: 'Войти' }));
  assert.equal(view.queryByRole('region', { name: 'Снимки качества саммари' }), null);
  assert.equal(view.queryByRole('link', { name: 'Скачать запись' }), null);
});

for (const [filename, size, formattedSize] of [
  ['Совещание.wav', 1536, '1.5 КБ'],
  ['Большая встреча.mp4', 2 * 1024 ** 3, '2 ГБ'],
]) {
  test(`original ${filename} uses a native authenticated download without a blob`, async () => {
    const calls = [];
    const saved = snapshot(1, { recording: { available: true, filename, size_bytes: size } });
    mockApi(url => {
      calls.push(url);
      assert.ok(url === base || url === `${base}/1`, 'the recording must not be fetched into JavaScript');
      return Response.json(url === base ? listing(1) : saved);
    });
    const originalObjectUrl = URL.createObjectURL;
    let blobCalls = 0;
    URL.createObjectURL = () => { blobCalls++; throw new Error('recordings must not use blob URLs'); };
    try {
      const view = render(React.createElement(SummaryQualityPanel));
      const link = await view.findByRole('link', { name: 'Скачать запись' });
      assert.equal(link.getAttribute('href'), `${base}/1/recording`);
      assert.equal(new URL(link.href).origin, window.location.origin);
      assert.equal(link.getAttribute('download'), '');
      assert.ok(view.getByText(filename));
      assert.match(link.parentElement.textContent, new RegExp(formattedSize.replace('.', '\\.')));
      // JSDOM cannot perform browser downloads; cancel only the navigation.
      link.addEventListener('click', event => event.preventDefault(), { once: true });
      await act(async () => fireEvent.click(link));
      assert.deepEqual(calls, [base, `${base}/1`]);
      assert.equal(blobCalls, 0);
      assert.equal(view.container.querySelector('audio,video'), null);
    } finally { URL.createObjectURL = originalObjectUrl; }
  });
}

test('a text transcript explains that no recording exists even if inconsistent file metadata arrives', async () => {
  const saved = snapshot(1, { source_type: 'text', duration_seconds: null,
    recording: { available: true, filename: 'Не показывать.mp4', size_bytes: 2048 } });
  mockApi(url => Response.json(url === base ? listing(1) : saved));
  const view = render(React.createElement(SummaryQualityPanel));
  await view.findByText('Встреча создана из текста — исходной записи нет.');
  assert.equal(view.queryByRole('link', { name: 'Скачать запись' }), null);
  assert.equal(view.queryByText('Не показывать.mp4'), null);
  assert.ok(view.getByRole('heading', { name: 'Протокол встречи 1' }));
});

for (const [kind, recording] of [
  ['legacy response', undefined],
  ['missing original', { available: false, filename: null, size_bytes: null }],
]) {
  test(`${kind} keeps the protocol visible and explains unavailable recording`, async () => {
    mockApi(url => Response.json(url === base ? listing(1) : snapshot(1, { recording })));
    const view = render(React.createElement(SummaryQualityPanel));
    await view.findByText('Исходный файл для этого снимка недоступен.');
    assert.equal(view.queryByRole('link', { name: 'Скачать запись' }), null);
    assert.ok(view.getByRole('heading', { name: 'Протокол встречи 1' }));
  });
}

test('recording filenames are plain text and cannot change the download destination', async () => {
  const filename = '<img src=x onerror=alert(1)> ../../чужой файл.mp4';
  mockApi(url => Response.json(url === base ? listing(1) : snapshot(1, {
    recording: { available: true, filename, size_bytes: 1024 },
  })));
  const view = render(React.createElement(SummaryQualityPanel));
  const link = await view.findByRole('link', { name: 'Скачать запись' });
  assert.ok(view.getByText(filename));
  assert.equal(link.getAttribute('href'), `${base}/1/recording`);
  assert.equal(view.container.querySelector('img,script,iframe'), null);
});

test('an available recording with unknown name and size has a usable fallback without inventing zero bytes', async () => {
  mockApi(url => Response.json(url === base ? listing(1) : snapshot(1, {
    recording: { available: true, filename: null, size_bytes: null },
  })));
  const view = render(React.createElement(SummaryQualityPanel));
  const link = await view.findByRole('link', { name: 'Скачать запись' });
  assert.ok(view.getByText('Файл записи'));
  assert.doesNotMatch(link.parentElement.textContent, /0 Б/);
});

test('empty history explains that collection begins with new successful generations after the update', async () => {
  const calls = [];
  mockApi(url => { calls.push(url); return Response.json(listing()); });
  const view = render(React.createElement(SummaryQualityPanel));
  await view.findByText(/Снимков пока нет/);
  assert.ok(view.getByText(/после обновления MoM/));
  assert.ok(view.getByText(/Уже готовые протоколы автоматически в историю не добавляются/));
  assert.deepEqual(calls, [base]);
  assert.equal(view.queryByRole('region', { name: 'Сохранённый протокол' }), null);
});

test('failed list loading can be retried and the error disappears on success', async () => {
  let lists = 0;
  mockApi(url => url !== base ? Response.json(snapshot(1)) : ++lists === 1
    ? Response.json({ detail: 'Хранилище временно недоступно' }, { status: 503 }) : Response.json(listing(1)));
  const view = render(React.createElement(SummaryQualityPanel));
  await view.findByText('Хранилище временно недоступно');
  fireEvent.click(view.getByRole('button', { name: 'Повторить загрузку списка' }));
  await view.findByRole('heading', { name: 'Протокол встречи 1' });
  assert.equal(lists, 2);
  assert.equal(view.queryByText('Хранилище временно недоступно'), null);
});

test('an individual snapshot failure can be retried without losing the list', async () => {
  let details = 0;
  mockApi(url => url === base ? Response.json(listing(1, 2)) : ++details === 1
    ? Response.json({ detail: 'Снимок временно недоступен' }, { status: 503 }) : Response.json(snapshot(1)));
  const view = render(React.createElement(SummaryQualityPanel));
  await view.findByText('Снимок временно недоступен');
  assert.equal(within(view.getByRole('navigation', { name: 'Снимки генераций' })).getAllByRole('button').length, 2);
  fireEvent.click(view.getByRole('button', { name: 'Повторить загрузку снимка' }));
  await view.findByRole('heading', { name: 'Протокол встречи 1' });
  assert.equal(details, 2);
});

test('switching snapshots aborts the old detail request and ignores its late response', async () => {
  let finishOld, oldSignal, newSignal, listSignal;
  mockApi((url, options) => {
    if (url === base) { listSignal = options.signal; return Response.json(listing(1, 2)); }
    if (url === `${base}/1`) {
      oldSignal = options.signal;
      return new Promise(resolve => { finishOld = resolve; });
    }
    newSignal = options.signal;
    return Response.json(snapshot(2, {
      recording: { available: true, filename: 'Новая запись.mp4', size_bytes: 2048 },
    }));
  });
  const view = render(React.createElement(SummaryQualityPanel));
  await waitFor(() => assert.ok(finishOld));
  fireEvent.click(view.getByRole('button', { name: /^Снимок встречи 2/ }));
  await view.findByRole('heading', { name: 'Протокол встречи 2' });
  assert.equal(oldSignal.aborted, true);
  await act(async () => finishOld(Response.json(snapshot(1, {
    recording: { available: true, filename: 'Старая запись.wav', size_bytes: 1024 },
  }))));
  assert.equal(view.queryByRole('heading', { name: 'Протокол встречи 1' }), null);
  assert.equal(view.getByRole('link', { name: 'Скачать запись' }).getAttribute('href'), `${base}/2/recording`);
  assert.equal(view.queryByText('Старая запись.wav'), null);
  view.unmount();
  assert.equal(newSignal.aborted, true);
  assert.equal(listSignal.aborted, true);
});

test('the previous recording link disappears while another snapshot is loading', async () => {
  let finish;
  mockApi(url => {
    if (url === base) return Response.json(listing(1, 2));
    if (url === `${base}/1`) return Response.json(snapshot(1, {
      recording: { available: true, filename: 'Первая запись.wav', size_bytes: 1024 },
    }));
    return new Promise(resolve => { finish = resolve; });
  });
  const view = render(React.createElement(SummaryQualityPanel));
  await view.findByRole('link', { name: 'Скачать запись' });
  fireEvent.click(view.getByRole('button', { name: /^Снимок встречи 2/ }));
  await waitFor(() => assert.ok(finish));
  assert.equal(view.queryByRole('link', { name: 'Скачать запись' }), null);
  await act(async () => finish(Response.json(snapshot(2, {
    recording: { available: true, filename: 'Вторая запись.wav', size_bytes: 2048 },
  }))));
  assert.equal(view.getByRole('link', { name: 'Скачать запись' }).getAttribute('href'), `${base}/2/recording`);
});

test('logging out unmounts the panel and aborts a pending private detail request', async () => {
  let detailSignal, finish;
  mockApi((url, options) => {
    if (url === base) return Response.json(listing(1));
    detailSignal = options.signal;
    return new Promise(resolve => { finish = resolve; });
  });
  const props = { auth: { configured: true, authenticated: true }, health: null,
    tab: 'summary-quality', onTab() {}, onAuth() {}, onHealth() {} };
  const view = render(React.createElement(AdminSection, props));
  await waitFor(() => assert.ok(finish));
  view.rerender(React.createElement(AdminSection, { ...props, auth: { configured: true, authenticated: false } }));
  assert.equal(detailSignal.aborted, true);
  await act(async () => finish(Response.json(snapshot(1))));
  assert.ok(view.getByRole('button', { name: 'Войти' }));
  assert.equal(view.queryByRole('heading', { name: 'Протокол встречи 1' }), null);
});

test('closing the panel aborts a still pending list load', async () => {
  let signal, finish;
  mockApi((_, options) => {
    signal = options.signal;
    return new Promise(resolve => { finish = resolve; });
  });
  const view = render(React.createElement(SummaryQualityPanel));
  await waitFor(() => assert.ok(finish));
  view.unmount();
  assert.equal(signal.aborted, true);
  await act(async () => finish(Response.json(listing(1))));
});

test('an evicted detail returns a useful 404 state and refresh selects a retained snapshot', async () => {
  let lists = 0;
  mockApi(url => {
    if (url === base) return Response.json(++lists === 1 ? listing(1, 2) : listing(2));
    if (url === `${base}/1`) return Response.json({ detail: 'Снимок не найден' }, { status: 404 });
    return Response.json(snapshot(2));
  });
  const view = render(React.createElement(SummaryQualityPanel));
  await view.findByText(/Этот снимок уже вытеснен новыми результатами/);
  fireEvent.click(view.getByRole('button', { name: 'Обновить доступные снимки' }));
  await view.findByRole('heading', { name: 'Протокол встречи 2' });
  assert.equal(view.queryByRole('button', { name: /^Снимок встречи 1/ }), null);
  assert.equal(view.queryByText(/Этот снимок уже вытеснен/), null);
});

test('refresh preserves the selected retained snapshot when a newer one appears', async () => {
  let lists = 0;
  mockApi(url => {
    if (url === base) return Response.json(++lists === 1 ? listing(1, 2) : listing(3, 1, 2));
    return Response.json(snapshot(Number(url.split('/').at(-1))));
  });
  const view = render(React.createElement(SummaryQualityPanel));
  await view.findByRole('heading', { name: 'Протокол встречи 1' });
  fireEvent.click(view.getByRole('button', { name: /^Снимок встречи 2/ }));
  await view.findByRole('heading', { name: 'Протокол встречи 2' });
  fireEvent.click(view.getByRole('button', { name: 'Обновить список' }));
  await view.findByRole('button', { name: /^Снимок встречи 3/ });
  assert.equal(view.getByRole('button', { name: /^Снимок встречи 2/ }).getAttribute('aria-pressed'), 'true');
  assert.ok(view.getByRole('heading', { name: 'Протокол встречи 2' }));
});

test('both API reads expire the admin session on 401 without treating error JSON as a snapshot', async () => {
  const expired = [];
  const unsubscribe = onSessionExpired(scope => expired.push(scope));
  mockApi(() => Response.json({ detail: 'Нужен вход администратора' }, { status: 401 }));
  try {
    await assert.rejects(getSummaryQuality(new AbortController().signal), error => error.status === 401);
    await assert.rejects(getSummaryQualitySnapshot(1, new AbortController().signal), error => error.status === 401);
    assert.deepEqual(expired, ['admin', 'admin']);
  } finally { unsubscribe(); }
});

test('a denied refresh clears the previously loaded private content', async () => {
  let lists = 0;
  mockApi(url => url !== base ? Response.json(snapshot(1, {
    recording: { available: true, filename: 'Запись.wav', size_bytes: 1024 },
  })) : ++lists === 1 ? Response.json(listing(1))
    : Response.json({ detail: 'Нужен вход администратора' }, { status: 401 }));
  const view = render(React.createElement(SummaryQualityPanel));
  await view.findByRole('heading', { name: 'Протокол встречи 1' });
  assert.ok(view.getByRole('link', { name: 'Скачать запись' }));
  fireEvent.click(view.getByRole('button', { name: 'Обновить список' }));
  await view.findByText('Нужен вход администратора');
  assert.equal(view.queryByRole('heading', { name: 'Протокол встречи 1' }), null);
  assert.equal(view.queryByRole('navigation', { name: 'Снимки генераций' }), null);
  assert.equal(view.queryByRole('link', { name: 'Скачать запись' }), null);
});

test('the shared document renderer escapes model HTML and does not enable external links or images', async () => {
  const unsafe = snapshot(1);
  unsafe.result.summary_format = 'markdown';
  unsafe.result.summary = '# Итоги\n\n**Проверено**\n\n<script>alert(1)</script>\n\n![Картинка](https://external.invalid/pixel)\n\n[Открыть](javascript:alert(1))';
  unsafe.result.decisions = ['<img src=x onerror=alert(1)>'];
  mockApi(url => Response.json(url === base ? listing(1) : unsafe));
  const view = render(React.createElement(SummaryQualityPanel));
  await view.findByRole('heading', { name: 'Протокол встречи 1' });
  const doc = view.getByRole('region', { name: 'Сохранённый протокол' });
  assert.equal(doc.querySelector('script,img,iframe,a[href]'), null);
  assert.equal(doc.querySelector('strong').textContent, 'Проверено');
  assert.match(doc.textContent, /<script>alert\(1\)<\/script>/);
  assert.match(doc.textContent, /<img src=x onerror=alert\(1\)>/);
});

test('malformed stored result is reported instead of reaching the document renderer', async () => {
  mockApi(url => Response.json(url === base ? listing(1) : snapshot(1, { result: { summary: {} } })));
  const view = render(React.createElement(SummaryQualityPanel));
  await view.findByText('Не удалось прочитать сохранённый протокол.');
  assert.equal(view.container.querySelector('.paper'), null);
});
