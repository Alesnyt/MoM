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
const { act, cleanup, fireEvent, render, waitFor } = await import('@testing-library/react');
const { AdminSection } = loadSource('admin.tsx');
const originalFetch = globalThis.fetch;
const health = { ffmpeg: true, openai: { configured: true, connected: true, chat_model: 'openai/gpt-5', asr_model: 'local-whisper' } };

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
});

function renderSettings(onHealth = () => {}) {
  return render(React.createElement(AdminSection, {
    auth: { configured: true, authenticated: true },
    health, tab: 'llm', onTab() {}, onAuth() {}, onHealth,
  }));
}

test('searches anywhere in model names and keeps selection until a model is chosen', async () => {
  const models = ['openai/gpt-5', 'google/gemini-flash', 'google/gemini-flash-lite', 'anthropic/claude-sonnet'];
  let catalogRequests = 0;
  const saves = [];
  globalThis.fetch = async (url, options) => {
    if (url === '/api/settings/chat-models') {
      catalogRequests++;
      return Response.json({ models });
    }
    if (url === '/api/settings/verify') return Response.json(health);
    assert.equal(url, '/api/settings/models');
    saves.push(JSON.parse(options.body));
    return Response.json(health);
  };
  const view = renderSettings();
  const search = await view.findByRole('searchbox', { name: 'Поиск модели' });
  const select = view.getByRole('combobox', { name: 'Модель чата' });
  const selectableModels = () => Array.from(select.options).filter((item) => !item.disabled).map((item) => item.value);
  assert.deepEqual(selectableModels(), models);

  fireEvent.change(search, { target: { value: '  FLASH  ' } });
  assert.deepEqual(selectableModels(), ['google/gemini-flash', 'google/gemini-flash-lite']);
  assert.equal(select.value, 'openai/gpt-5');
  assert.equal(fireEvent.keyDown(search, { key: 'Enter' }), false);
  assert.deepEqual(saves, []);

  fireEvent.change(select, { target: { value: 'google/gemini-flash-lite' } });
  fireEvent.change(search, { target: { value: 'not-in-catalog' } });
  assert.match(view.getByRole('status').textContent, /Модели не найдены/);
  assert.equal(select.disabled, true);
  assert.equal(select.value, 'google/gemini-flash-lite');
  fireEvent.change(search, { target: { value: '' } });
  assert.deepEqual(selectableModels(), models);
  assert.equal(catalogRequests, 1);
  fireEvent.click(view.getByRole('button', { name: 'Сохранить и проверить модель' }));
  await waitFor(() => assert.deepEqual(saves, [{ chat_model: 'google/gemini-flash-lite' }]));
});

test('keeps manual entry when the provider has no catalog', async () => {
  globalThis.fetch = async () => Response.json({ models: [], manual: true });
  const view = renderSettings();
  await view.findByText(/Каталог моделей недоступен/);
  const field = view.getByRole('textbox', { name: 'Модель чата' });
  assert.equal(field.value, 'openai/gpt-5');
  fireEvent.change(field, { target: { value: 'provider/custom-model' } });
  assert.equal(field.value, 'provider/custom-model');
  assert.equal(view.queryByRole('searchbox'), null);
});

test('cancel unlocks verification immediately and ignores an old result during a retry', async () => {
  const checks = [];
  const applied = [];
  globalThis.fetch = async (url, options) => {
    if (url === '/api/settings/chat-models') return Response.json({ models: ['openai/gpt-5'] });
    assert.equal(url, '/api/settings/verify');
    return new Promise((finish) => checks.push({ signal: options.signal, finish }));
  };
  const view = renderSettings((next) => applied.push(next));
  await view.findByRole('searchbox');
  const verify = () => view.getByRole('button', { name: 'Проверить подключение' });
  fireEvent.click(verify());
  fireEvent.click(view.getByRole('button', { name: 'Отменить проверку' }));
  assert.equal(checks[0].signal.aborted, true);
  assert.equal(verify().disabled, false);
  assert.ok(view.getByText('Проверка отменена.'));
  fireEvent.click(verify());

  await act(async () => checks[0].finish(Response.json({ ...health, stale: true })));
  assert.deepEqual(applied, []);
  assert.ok(view.getByRole('button', { name: 'Отменить проверку' }));
  assert.equal(checks[1].signal.aborted, false);
  await act(async () => checks[1].finish(Response.json(health)));
  assert.deepEqual(applied, [health]);
  assert.equal(verify().disabled, false);
  assert.equal(view.queryByRole('alert'), null);
});

test('cancelling a new key check leaves the already saved key in place', async () => {
  const applied = [];
  const saved = { ...health, openai: { ...health.openai, connected: false, hint: 'sk-demo…1234' } };
  let signal;
  globalThis.fetch = async (url, options) => {
    if (url === '/api/settings/chat-models') return Response.json({ models: ['openai/gpt-5'] });
    if (url === '/api/settings?verify=false') {
      assert.deepEqual(JSON.parse(options.body), { openai_api_key: 'sk-demo-test-key-00001234' });
      return Response.json(saved);
    }
    assert.equal(url, '/api/settings/verify');
    signal = options.signal;
    return new Promise((_, reject) => signal.addEventListener('abort', () => reject(signal.reason), { once: true }));
  };
  const view = renderSettings((next) => applied.push(next));
  await view.findByRole('searchbox');
  const field = view.getByPlaceholderText(/^sk-ws/);
  fireEvent.change(field, { target: { value: 'sk-demo-test-key-00001234' } });
  fireEvent.click(view.getByRole('button', { name: 'Сохранить и проверить' }));
  const cancel = await view.findByRole('button', { name: 'Отменить проверку' });
  assert.deepEqual(applied, [saved]);
  assert.equal(field.value, '');
  await act(async () => fireEvent.click(cancel));
  assert.equal(signal.aborted, true);
  assert.ok(view.getByText('Проверка отменена. Ключ сохранён.'));
  assert.equal(view.queryByRole('alert'), null);
});

test('chooses the single speech model, tests the draft and saves separate credentials', async () => {
  const speech = { base_url: 'https://speech.example/v1', api_key: 'speech-secret', model: 'gigaam-v3-local' };
  const requests = [];
  globalThis.fetch = async (url, options) => {
    const draft = JSON.parse(options.body);
    requests.push([url, draft]);
    if (url.endsWith('/models')) return Response.json({ models: ['gigaam-v3-local'] });
    if (url.endsWith('/test')) return Response.json({ ok: true });
    return Response.json({ ...health, asr: { engine: 'remote-api', base_url: speech.base_url, model: speech.model, key_set: true } });
  };
  const view = render(React.createElement(AdminSection, {
    auth: { configured: true, authenticated: true }, health, tab: 'asr', onTab() {}, onAuth() {}, onHealth() {},
  }));
  fireEvent.click(view.getByRole('button', { name: /Свой API/ }));
  fireEvent.change(view.getByLabelText('Адрес API расшифровки'), { target: { value: speech.base_url } });
  fireEvent.change(view.getByLabelText('Bearer-ключ'), { target: { value: speech.api_key } });
  fireEvent.click(view.getByRole('button', { name: 'Загрузить модели' }));
  const model = await view.findByRole('combobox', { name: 'Модель расшифровки' });
  assert.equal(model.value, speech.model);
  fireEvent.click(view.getByRole('button', { name: 'Проверить модель' }));
  await view.findByText('Модель приняла тестовый аудиофайл.');
  fireEvent.click(view.getByRole('button', { name: 'Сохранить расшифровку' }));
  await view.findByText('Настройки расшифровки сохранены.');
  assert.equal(view.getByLabelText('Bearer-ключ').value, '');
  assert.deepEqual(requests, [
    ['/api/settings/asr/models', { ...speech, model: '' }],
    ['/api/settings/asr/test', speech],
    ['/api/settings/asr', { engine: 'remote-api', ...speech }],
  ]);
});


test('optional protocol limits persist for saved model, keep draft on refresh and reset for another model', async () => {
  const first = { profile_id: 'a'.repeat(64), model: 'openai/gpt-5', context_override: null, output_override: null,
    context_tokens: 98304, output_tokens: 8192, default_context_tokens: 98304, default_output_tokens: 8192,
    tokenizer_configured: false };
  const requests = [];
  const initial = { ...health, protocol_limits: first };
  const props = { auth: { configured: true, authenticated: true }, health: initial, tab: 'llm',
    onTab() {}, onAuth() {}, onHealth() {} };
  globalThis.fetch = async (url, options) => {
    if (url === '/api/settings/chat-models') return Response.json({ models: ['openai/gpt-5'] });
    assert.equal(url, '/api/settings/protocol-limits');
    requests.push(JSON.parse(options.body));
    return Response.json(initial);
  };
  const view = render(React.createElement(AdminSection, props));
  const context = view.getByLabelText('Контекстное окно, токенов');
  const output = view.getByLabelText('Максимум выходных токенов');
  assert.equal(context.value, '');
  assert.equal(output.value, '');
  fireEvent.change(context, { target: { value: '196608' } });
  view.rerender(React.createElement(AdminSection, { ...props, health: { ...initial, protocol_limits: { ...first } } }));
  assert.equal(context.value, '196608');
  fireEvent.change(output, { target: { value: '32768' } });
  fireEvent.click(view.getByRole('button', { name: 'Сохранить лимиты' }));
  await waitFor(() => assert.deepEqual(requests[0], { profile_id: first.profile_id, context_tokens: 196608, output_tokens: 32768 }));
  await waitFor(() => assert.equal(view.getByRole('button', { name: 'Сохранить лимиты' }).disabled, false));
  const next = { ...first, profile_id: 'b'.repeat(64), model: 'another-model', context_override: 32768, output_override: null };
  view.rerender(React.createElement(AdminSection, { ...props, health: { ...initial, protocol_limits: next } }));
  assert.equal(context.value, '32768');
  assert.equal(output.value, '');
  fireEvent.click(view.getByRole('button', { name: 'Сбросить поля' }));
  fireEvent.click(view.getByRole('button', { name: 'Сохранить лимиты' }));
  await waitFor(() => assert.deepEqual(requests[1], { profile_id: next.profile_id, context_tokens: null, output_tokens: null }));
});
