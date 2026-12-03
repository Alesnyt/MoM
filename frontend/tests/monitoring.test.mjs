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
const { cleanup, fireEvent, render, within } = await import('@testing-library/react');
const { default: App } = loadSource('App.tsx');
const originalFetch = globalThis.fetch;
afterEach(() => { cleanup(); globalThis.fetch = originalFetch; });

test('admin opens on the live monitoring tab and polling stops when leaving', async () => {
  const health = { ffmpeg: true, openai: { configured: false } };
  let monitoringSignal;
  let requests = 0;
  globalThis.fetch = async (url, options) => {
    if (url === '/api/auth/status') return Response.json({ configured: true, authenticated: true });
    if (url === '/api/session') return Response.json({ authenticated: false });
    if (url === '/api/health' || url === '/api/settings') return Response.json(health);
    if (url === '/api/admin/diagnostics?days=7') return Response.json({
      available: true, days: 7, retention_days: 14, runs: 0, completed: 0, interrupted: 0, errors: 0,
      active: 0, stages: {}, recent_runs: [],
    });
    assert.equal(url, '/api/admin/monitoring');
    monitoringSignal = options.signal;
    if (++requests > 1) return new Response('', { status: 503 });
    return Response.json({
      sampled_at: '2026-11-09T13:00:00Z',
      queue: { active: 1, limit: 4, waiting: 2, review: 3, jobs: [
        { id: 'abcd0123-more', status: 'transcribing', progress: 67 },
      ] },
      resources: { cpu_percent: 145, rss_bytes: 1024 ** 3, process_count: 2 },
      disk: { ok: true, free_bytes: 1024 ** 3, total_bytes: 10 * 1024 ** 3, recordings_bytes: 0, min_free_bytes: 0 },
      performance: { stages: { protocol: { samples: 4, median_seconds: 2, p95_seconds: 7 } }, finished: 4, errors: 1 },
    });
  };
  const view = render(React.createElement(App));
  assert.ok(await view.findByRole('heading', { name: 'Мониторинг' }));
  assert.ok(await view.findByText('1 из 4'));
  assert.ok(view.getByText('145%'));
  const performance = view.getByRole('table', { name: 'Скорость и ошибки' });
  assert.ok(within(performance).getByText('7 с'));
  assert.ok(view.getByText(/1 из 4 \(25%\)/));
  const jobs = view.getByRole('table', { name: 'Активные задачи' });
  assert.ok(within(jobs).getByText('Расшифровка'));
  assert.equal(within(jobs).getByRole('progressbar', { name: 'Прогресс задачи abcd0123' }).value, 67);

  fireEvent.click(view.getByRole('button', { name: 'LLM' }));
  assert.equal(monitoringSignal.aborted, true);
  assert.equal(requests, 1);
  fireEvent.click(view.getByRole('button', { name: 'Мониторинг' }));
  assert.ok(await view.findByText(/Не удалось обновить мониторинг/));
  assert.equal(view.queryByRole('table'), null);
});


test('diagnostics shows provider refusal and token counts even after successful recovery', async () => {
  const { MonitoringPanel } = loadSource('monitoring.tsx');
  globalThis.fetch = async (url) => {
    if (url === '/api/admin/monitoring') return new Response('', { status: 503 });
    assert.equal(url, '/api/admin/diagnostics?days=7');
    return Response.json({
      available: true, days: 7, retention_days: 14, runs: 1, completed: 1,
      interrupted: 0, errors: 0, active: 0, stages: {},
      recent_runs: [{
        run: 'run-001', meeting: 'meeting-001', phase: 'protocol', status: 'done',
        started_at: '2026-11-09T13:00:00Z', elapsed_seconds: 60, audio_seconds: 300,
        asr_rtf: null, llm_calls: 3, peak_rss_bytes: 1024 ** 3,
        last_llm_failure: { failure_reason: 'generation_truncated', limit_side: 'output',
          prompt_tokens: 32576, completion_tokens: 8192, max_tokens: 8192,
          configured_context_tokens: 98304, http_status: 200 },
        last_llm_event_failure: { event: 'validation', validation_code: 'invalid_json',
          estimated_input_tokens: 42, max_tokens: 8192 },
      }],
    });
  };
  const view = render(React.createElement(MonitoringPanel));
  const summary = await view.findByText('Последние запуски');
  summary.closest('details').open = true;
  const history = view.getByRole('table', { name: 'История обработок' });
  assert.ok(within(history).getByText('Обрезана генерация'));
  assert.ok(within(history).getByText('Ответ не прошёл разбор JSON'));
  assert.ok(within(history).getByText(/Вход:.*API.*Выход:.*HTTP 200/));
  assert.ok(within(history).getByText(/Вход: 42 \(оценка\)/));
  assert.ok(within(history).getByText('Готово'));
});
