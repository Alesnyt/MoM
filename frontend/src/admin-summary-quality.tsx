import { useEffect, useState } from "react";
import { ApiError, getSummaryQuality, getSummaryQualitySnapshot } from "./api";
import { formatBytes, formatDate } from "./format";
import { Minutes } from "./meeting";
import { isProtocolResult } from "./protocol";
import type { SummaryQualityList, SummaryQualitySnapshot } from "./types";

type DetailState =
  | { id: number; status: "loading" }
  | { id: number; status: "ready"; snapshot: SummaryQualitySnapshot }
  | { id: number; status: "error"; message: string; evicted: boolean };

function denied(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 401 || error.status === 403);
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

export function SummaryQualityPanel() {
  const [list, setList] = useState<SummaryQualityList | null>(null);
  const [listLoading, setListLoading] = useState(true);
  const [listError, setListError] = useState<string | null>(null);
  const [listAttempt, setListAttempt] = useState(0);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [detail, setDetail] = useState<DetailState | null>(null);
  const [detailAttempt, setDetailAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setListLoading(true);
    setListError(null);
    getSummaryQuality(controller.signal).then((next) => {
      if (controller.signal.aborted) return;
      if (!next || !Array.isArray(next.items)) throw new Error("Не удалось прочитать список снимков.");
      setList(next);
      setSelectedId((current) => next.items.some((item) => item.id === current)
        ? current : next.items[0]?.id ?? null);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      setListError(errorMessage(error, "Не удалось загрузить снимки."));
      if (denied(error)) {
        setList(null);
        setSelectedId(null);
        setDetail(null);
      }
    }).finally(() => {
      if (!controller.signal.aborted) setListLoading(false);
    });
    return () => controller.abort();
  }, [listAttempt]);

  useEffect(() => {
    if (selectedId === null) {
      setDetail(null);
      return;
    }
    const controller = new AbortController();
    setDetail({ id: selectedId, status: "loading" });
    getSummaryQualitySnapshot(selectedId, controller.signal).then((snapshot) => {
      if (controller.signal.aborted) return;
      if (!snapshot || snapshot.id !== selectedId || !isProtocolResult(snapshot.result)) {
        throw new Error("Не удалось прочитать сохранённый протокол.");
      }
      setDetail({ id: selectedId, status: "ready", snapshot });
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (denied(error)) {
        setList(null);
        setSelectedId(null);
        setDetail(null);
        setListError(errorMessage(error, "Нужен вход администратора."));
        return;
      }
      const evicted = error instanceof ApiError && error.status === 404;
      setDetail({ id: selectedId, status: "error", evicted,
        message: evicted
          ? "Этот снимок уже вытеснен новыми результатами. Обновите список, чтобы выбрать доступный снимок."
          : errorMessage(error, "Не удалось загрузить снимок.") });
    });
    return () => controller.abort();
  }, [selectedId, detailAttempt]);

  function refresh() { setListAttempt((value) => value + 1); }
  const current = detail?.id === selectedId ? detail : null;

  return <section className="summary-quality" aria-label="Снимки качества саммари">
    <div className="summary-quality-toolbar">
      <p className="progress-hint">Последние 30 успешных генераций до ручных правок. Новые результаты вытесняют самые старые.
        История сохраняется при удалении встреч.</p>
      <div className="summary-quality-controls">
        {list && <span className="status-pill">Снимков: {list.items.length} / {list.limit}</span>}
        <button className="ghost" type="button" onClick={refresh} disabled={listLoading}>
          {listLoading ? "Загружаю список…" : "Обновить список"}
        </button>
      </div>
    </div>
    {listError && <div className="banner" role="alert">{listError}{" "}
      <button className="ghost" type="button" onClick={refresh} disabled={listLoading}>Повторить загрузку списка</button>
    </div>}
    {listLoading && !list && <p role="status">Загружаю снимки…</p>}
    {list?.items.length === 0 && <p className="empty-note" role="status">
      Снимков пока нет. Здесь появятся новые успешные генерации после обновления MoM.
      Уже готовые протоколы автоматически в историю не добавляются.
    </p>}
    {list && list.items.length > 0 && <div className="summary-quality-layout">
      <nav className="summary-quality-list" aria-label="Снимки генераций">
        <ul>{list.items.map((item) => <li key={item.id}>
          <button type="button" className={`summary-quality-item${item.id === selectedId ? " active" : ""}`}
            aria-pressed={item.id === selectedId} onClick={() => setSelectedId(item.id)}>
            <strong>{item.title}</strong>
            <span className="summary-quality-date"><time dateTime={item.created_at}>{formatDate(item.created_at)}</time>
              {" · "}MoM {item.app_version}</span>
            <span className="summary-quality-model">{item.model} · промпт {item.prompt_version}</span>
            {item.summary_preview && <span className="summary-quality-preview">{item.summary_preview}</span>}
          </button>
        </li>)}</ul>
      </nav>
      <section className="summary-quality-detail" aria-label="Сохранённый протокол"
        aria-busy={selectedId !== null && (!current || current.status === "loading")}>
        {selectedId !== null && (!current || current.status === "loading") && <p role="status">Загружаю снимок…</p>}
        {current?.status === "error" && <div className="banner" role="alert">{current.message}{" "}
          <button type="button" className="ghost"
            onClick={current.evicted ? refresh : () => setDetailAttempt((value) => value + 1)}
            disabled={current.evicted && listLoading}>
            {current.evicted ? "Обновить доступные снимки" : "Повторить загрузку снимка"}
          </button>
        </div>}
        {current?.status === "ready" && <>
          <SnapshotMetadata snapshot={current.snapshot} />
          <Minutes meeting={current.snapshot} result={current.snapshot.result} />
        </>}
      </section>
    </div>}
  </section>;
}

function SnapshotMetadata({ snapshot }: { snapshot: SummaryQualitySnapshot }) {
  return <div className="summary-quality-metadata">
    <p className="eyebrow">Снимок #{snapshot.id}</p>
    <dl>
      <div><dt>Сформирован</dt><dd><time dateTime={snapshot.created_at}>{formatDate(snapshot.created_at)}</time></dd></div>
      <div><dt>Модель</dt><dd>{snapshot.model}</dd></div>
      <div><dt>Версии</dt><dd>MoM {snapshot.app_version} · промпт {snapshot.prompt_version}</dd></div>
    </dl>
    <SnapshotRecording snapshot={snapshot} />
    <details>
      <summary>Параметры генерации</summary>
      <p>Контекст: {snapshot.context_tokens.toLocaleString("ru-RU")} токенов ·
        лимит ответа: {snapshot.output_tokens.toLocaleString("ru-RU")} токенов ·
        источник: {snapshot.source_type === "text" ? "текст" : "аудио/видеозапись"}.</p>
    </details>
  </div>;
}

function SnapshotRecording({ snapshot }: { snapshot: SummaryQualitySnapshot }) {
  const recording = snapshot.recording;
  const available = snapshot.source_type === "audio" && recording?.available === true;
  const filename = typeof recording?.filename === "string" && recording.filename.trim()
    ? recording.filename : "Файл записи";
  const size = typeof recording?.size_bytes === "number" && Number.isFinite(recording.size_bytes)
    && recording.size_bytes >= 0 ? formatBytes(recording.size_bytes) : null;

  return <div className="summary-quality-recording">
    <div className="summary-quality-recording-info">
      <p className="summary-quality-recording-label">Исходная запись</p>
      {available ? <p className="summary-quality-recording-name">{filename}
        {size && <span className="summary-quality-recording-size"> · {size}</span>}
      </p> : <p className="summary-quality-recording-note">
        {snapshot.source_type === "text"
          ? "Встреча создана из текста — исходной записи нет."
          : "Исходный файл для этого снимка недоступен."}
      </p>}
    </div>
    {available && <a className="ghost summary-quality-download"
      href={`/api/admin/summary-quality/${snapshot.id}/recording`} download>Скачать запись</a>}
  </div>;
}
