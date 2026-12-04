from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openai import APIConnectionError, APIStatusError, APITimeoutError

from . import diagnostics, disk, remote_asr, store, protocol_checkpoint, protocol_quality, llm_failure
from .background import run_sync
from .name_review import review_names
from .analyze import (
    analyze_long_transcript,
    ProtocolContextLimit,
    ProtocolOutputLimit,
    make_client,
    local_asr_slot,
    merge_transcripts,
    transcribe_file,
)
from . import prompts, config, corporate_context, calendar_service
from .audio import AudioError, extract_audio_async, extract_wav, format_duration, split_audio_async
from .config import AUDIO_DIR, CHUNK_SECONDS, MAX_WHISPER_BYTES, UPLOAD_DIR
from .mail import complete_protocol
from .diarize import DiarizeUnavailable, apply_diarization, available as diarization_available, diarize_turns
from . import control
from .gigaam_asr import transcribe_spans
from .logctx import meeting_scope
from .performance import record_outcome, stage_timer
from .speakers import assign_speakers, render_transcript, speaker_spans

log = logging.getLogger("mom.pipeline")


class EmptyTranscript(RuntimeError):
    pass


def _failure_code(exc: Exception, stage: str) -> str:
    if isinstance(exc, llm_failure.ModelResponseError):
        return exc.kind
    if isinstance(exc, protocol_quality.ProtocolQualityError):
        return "quality_review"
    if isinstance(exc, ProtocolOutputLimit):
        return "output_limit"
    if isinstance(exc, ProtocolContextLimit):
        return "context_limit"
    if isinstance(exc, EmptyTranscript):
        return "empty_transcript"
    if isinstance(exc, sqlite3.Error):
        return "storage_error"
    if isinstance(exc, json.JSONDecodeError):
        return "invalid_json"
    if isinstance(exc, (AudioError, remote_asr.AsrServiceError)):
        return "audio_error"
    if isinstance(exc, disk.DiskError):
        return "disk_space"
    if isinstance(exc, (APITimeoutError, TimeoutError)):
        return "timeout"
    if isinstance(exc, APIConnectionError):
        return "connection"
    if isinstance(exc, APIStatusError):
        return llm_failure.classify_exception(exc)["error_kind"]
    if isinstance(exc, MemoryError):
        return "memory_error"
    if isinstance(exc, OSError):
        return "storage_error" if stage in {"transcript_save", "result_save"} else "io_error"
    if isinstance(exc, ValueError):
        return "invalid_result" if stage == "protocol" else "invalid_data"
    return "other"


def _note_failure(stage: str, code: str) -> None:
    try:
        diagnostics.record_failure(stage, code)
    except Exception:
        log.debug("Performance error category unavailable")


class _Progress:
    def __init__(self, meeting_id: str) -> None:
        self.meeting_id = meeting_id
        self._lock = threading.Lock()
        self.last_pct = -1
        self.last_t = 0.0
        self.last_message = ""

    def set(self, percent: int, message: str, status: str | None = None, force: bool = False) -> None:
        with self._lock:
            if control.is_stopped(self.meeting_id):
                raise control.ProcessingStopped()
            percent = max(self.last_pct, 0, min(100, int(percent)))
            now = time.monotonic()
            if (
                not force
                and percent < self.last_pct + 1
                and now - self.last_t < 0.7
                and message == self.last_message
            ):
                return
            fields: dict[str, Any] = {"progress": percent, "status_message": message}
            if status:
                fields["status"] = status
            store.update_meeting(self.meeting_id, **fields)

            self.last_pct = percent
            self.last_t = now
            self.last_message = message


def _clock(seconds: int) -> str:
    total = max(0, int(seconds))
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


async def _analyze_with_heartbeat(
    client, transcript: str, title: str, progress: _Progress, prefix: str,
    participant_roles: list[dict[str, str]] | None = None,
    corporate_terms: list[dict] | None = None,
    meeting_context: dict | None = None,
):
    start = time.monotonic()
    stop = asyncio.Event()

    def report(percent: int, message: str) -> None:
        try:
            progress.set(percent, message, status="analyzing", force=True)
        except control.ProcessingStopped:
            raise
        except Exception:
            # Progress is advisory; the final result still requires a durable
            # write. A transient timer write must not discard a paid LLM reply.
            log.warning("Не удалось обновить прогресс протокола", exc_info=True)

    async def beat() -> None:
        while not stop.is_set():
            elapsed = int(time.monotonic() - start)
            creep = min(8, elapsed // 20)
            try:
                await run_sync(report, 88 + creep, f"{prefix} · {_clock(elapsed)}")
            except control.ProcessingStopped:
                return
            try:
                await asyncio.wait_for(stop.wait(), 3.0)
            except TimeoutError:
                continue

    task = asyncio.create_task(beat())
    try:
        def on_part(index: int, total: int) -> None:
            elapsed = int(time.monotonic() - start)
            base = 88 + int((index - 1) / max(1, total) * 10)
            report(min(97, base), f"{config.chat_label()}: часть {index} из {total} · {_clock(elapsed)}")

        return await analyze_long_transcript(client, transcript, title, on_part=on_part, participant_roles=participant_roles,
                                             **({"corporate_terms": corporate_terms} if corporate_terms else {}),
                                             **({"meeting_context": meeting_context} if meeting_context else {}))
    finally:
        stop.set()
        await task


def has_saved_transcript(meeting: dict) -> bool:
    return bool((meeting.get("transcript") or "").strip())


def _complete_transcription(meeting_id: str, *, transcript: str, document: dict, language: str | None) -> None:
    # A stop may commit after the last in-memory check while ASR's save waits
    # for SQLite. Never expose review (and accept a new protocol run) before
    # that older command has been acknowledged.
    with store.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if control.pending(connection, meeting_id):
            raise control.ProcessingStopped()
        store.update_meeting(
            meeting_id, connection=connection, transcript=transcript,
            transcript_segments=document, language=language, status="review",
            status_message="Расшифровка готова. Разметьте спикеров или соберите протокол.",
            progress=100, error=None,
        )


async def process_meeting(meeting_id: str) -> None:
    settings = await run_sync(prompts.snapshot)
    with meeting_scope(meeting_id), config.model_settings_scope(), prompts.settings_scope(settings):
        meeting = await run_sync(store.get_meeting, meeting_id) or {}
        phase = "protocol" if has_saved_transcript(meeting) else "audio"
        captured = []

        def begin():
            try:
                captured.append(diagnostics.begin_run(
                    meeting_id, phase, queue_wait_seconds=_queue_wait(meeting),
                    audio_seconds=meeting.get("duration_seconds"),
                ))
            except Exception:
                log.warning("Performance diagnostics unavailable")

        try:
            await run_sync(begin)
        except asyncio.CancelledError:
            # run_sync waits for its thread even on cancellation. Keep the
            # created trace reachable so it cannot remain active indefinitely.
            if captured:
                await run_sync(_finish_diagnostics, captured[0], "interrupted", None)
            raise
        run = captured[0] if captured else None
        with diagnostics.run_scope(run):
            await _process_with_diagnostics(meeting_id, run)


def _queue_wait(meeting: dict) -> float | None:
    try:
        queued = datetime.fromisoformat(meeting.get("queued_at") or meeting["created_at"])
        if queued.tzinfo is None:
            queued = queued.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - queued).total_seconds())
    except (KeyError, TypeError, ValueError):
        return None


async def _sample_diagnostics(run, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await run_sync(diagnostics.sample_run, run)
        except Exception:
            log.debug("Performance resource sample unavailable")
        try:
            await asyncio.wait_for(stop.wait(), timeout=5)
        except TimeoutError:
            pass


def _finish_diagnostics(run, status: str, audio_seconds: float | None) -> None:
    if run is None:
        return
    try:
        diagnostics.sample_run(run)
    except Exception:
        log.debug("Performance resource sample unavailable")
    try:
        diagnostics.finish_run(run, status=status, audio_seconds=audio_seconds)
    except Exception:
        log.warning("Performance diagnostics completion unavailable")


async def _process_with_diagnostics(meeting_id: str, run) -> None:
    stop = asyncio.Event()
    sampler = asyncio.create_task(_sample_diagnostics(run, stop)) if run is not None else None
    started = time.perf_counter()
    outcome = "interrupted"
    current: dict = {}
    try:
        await _process_meeting(meeting_id)
        try:
            current = await run_sync(store.get_meeting, meeting_id) or {}
        except Exception:
            # A diagnostic read must not overwrite a successfully saved meeting
            # with a worker error if the database is temporarily unavailable.
            log.warning("Performance final status unavailable")
        if control.is_stopped(meeting_id) or current.get("status_message") == "Остановлено":
            outcome = "cancelled"
        else:
            outcome = "error" if current.get("error") else current.get("status", "unknown")
    except asyncio.CancelledError:
        outcome = "interrupted"
        raise
    except Exception as exc:
        outcome = "error"
        _note_failure("worker", _failure_code(exc, "worker"))
        raise
    finally:
        stop.set()
        try:
            if sampler is not None:
                await sampler
        finally:
            # Final sampling/persistence is off the event loop and remains
            # independent of the main database, including cancellation paths.
            await run_sync(_finish_diagnostics, run, outcome, current.get("duration_seconds"))
            log.info(
                "timing stage=total seconds=%.3f status=%s audio_seconds=%s",
                time.perf_counter() - started, current.get("status", outcome),
                current.get("duration_seconds"),
            )


async def _process_meeting(meeting_id: str) -> None:
    meeting = await run_sync(store.get_meeting, meeting_id)
    if not meeting:
        log.warning("Встреча не найдена")
        return
    asr_model = config.get_asr_model()
    resume = has_saved_transcript(meeting)
    # Local ASR and the independent speech API do not use the LLM connection.
    # Require that connection only for protocol generation or shared-provider ASR.
    needs_client = resume or not (config.is_local_asr(asr_model) or asr_model == config.REMOTE_ASR)
    api_key = config.get_api_key()
    if needs_client and not api_key:
        _note_failure("setup", "missing_key")
        await run_sync(store.finish_processing_error,
            meeting_id,
            status_message="Нет ключа OpenAI",
            error="Сохраните ключ в разделе «Администрирование»",
        )
        return

    with stage_timer("context_load"):
        context = await run_sync(corporate_context.for_meeting, meeting)
    calendar_context = meeting.get("calendar_context")
    calendar_hint = calendar_service.search_text(calendar_context)
    use_wav = config.is_local_asr(asr_model) or asr_model == config.REMOTE_ASR
    audio_path = AUDIO_DIR / f"{meeting_id}{'.wav' if use_wav else '.mp3'}"
    client = make_client(api_key) if needs_client else None
    progress = _Progress(meeting_id)
    step = "setup"
    log.info("старт file=%s resume=%s", meeting.get("filename") or "", resume)

    try:
        if resume:
            transcript = meeting["transcript"].strip()
            step = "protocol"
            log.info("шаг: протокол, расшифровка уже сохранена, символов %s", len(transcript))
            await run_sync(progress.set, 88, "Продолжаю с готовой расшифровки", status="analyzing", force=True)
        else:
            src = UPLOAD_DIR / f"{meeting_id}{Path(meeting['filename']).suffix.lower() or '.webm'}"
            if not src.exists():
                src = next(UPLOAD_DIR.glob(f"{meeting_id}.*"), None)
            if not src or not src.exists():
                _note_failure("audio_prepare", "missing_recording")
                await run_sync(store.finish_processing_error,
                    meeting_id,
                    status_message="Исходный файл не найден",
                    error="Запись исчезла с диска до начала обработки",
                )
                return
            step = "audio_prepare"
            log.info("шаг: извлечение %s", src.name)
            try:
                await run_sync(disk.ensure_space)
            except disk.DiskError as exc:
                _note_failure("audio_prepare", "disk_space")
                log.warning("нет места: %s", exc)
                await run_sync(store.finish_processing_error,
                    meeting_id,
                    status_message="Не хватает места на диске",
                    error=str(exc),
                )
                return
            await run_sync(progress.set, 5, "Извлекаю звуковую дорожку", status="extracting", force=True)
            with stage_timer("audio_prepare"):
                if use_wav:
                    duration = await run_sync(extract_wav, src, audio_path)
                else:
                    duration = await extract_audio_async(src, audio_path)
            await run_sync(store.update_meeting, meeting_id, duration_seconds=duration)
            await run_sync(progress.set, 15, "Аудио готово, запускаю расшифровку", status="transcribing", force=True)

            voiced = None
            payload: dict = {"language": meeting.get("language")}
            known_turns: list | None = None
            known_note: str | None = None
            if config.is_gigaam_asr(asr_model) and await run_sync(diarization_available):
                step = "diarization"
                log.info("шаг: спикеры до расшифровки")
                await run_sync(progress.set, 20, "Размечаю спикеров", status="transcribing", force=True)
                try:
                    async with local_asr_slot():
                        with stage_timer("diarization"):
                            known_turns = await run_sync(diarize_turns, audio_path, prepared=audio_path)
                except DiarizeUnavailable as exc:
                    known_turns = []
                    known_note = str(exc)
                    log.info("Спикеры не размечены: %s", exc)
                except Exception:
                    known_turns = []
                    known_note = (
                        "Не удалось разметить спикеров. Реплики собраны в одного, имя можно задать вручную."
                    )
                    log.exception("Разметка спикеров не удалась")
                if control.is_stopped(meeting_id):
                    raise control.ProcessingStopped()
                spans = speaker_spans(known_turns or [])
                if spans:
                    step = "asr"
                    log.info("шаг: расшифровка по голосам, реплик %s", len(spans))
                    await run_sync(progress.set, 30, "Расшифровываю реплики по голосам", status="transcribing", force=True)

                    def on_slice(pct: int, message: str) -> None:
                        progress.set(30 + int(max(0, min(100, pct)) * 0.55), message, status="transcribing")

                    async with local_asr_slot():
                        with stage_timer("asr"):
                            payload = await run_sync(
                                transcribe_spans,
                                audio_path,
                                spans,
                                meeting.get("language"),
                                on_slice,
                            )
                    if control.is_stopped(meeting_id):
                        raise control.ProcessingStopped()
                    voiced = assign_speakers(payload.get("segments") or [], known_turns or [])
                    voiced["note"] = known_note
                    voiced["text"] = render_transcript(voiced)
            if voiced is None:
                step = "asr"
                log.info("шаг: расшифровка model=%s", asr_model)
                hints = await run_sync(context.hotwords, meeting["title"] + "\n" + calendar_hint)
                payload = await _transcribe(client, audio_path, meeting_id, duration, progress, asr_model=asr_model,
                                            **({"hotwords": hints} if hints else {}))
                if known_turns is not None:
                    voiced = assign_speakers(payload.get("segments") or [], known_turns)
                    voiced["note"] = known_note
                    voiced["text"] = render_transcript(voiced)
                else:
                    step = "diarization"
                    log.info("шаг: спикеры")
                    await run_sync(progress.set, 86, "Размечаю спикеров", status="transcribing", force=True)
                    async with local_asr_slot():
                        with stage_timer("diarization"):
                            voiced = await run_sync(
                                apply_diarization,
                                audio_path,
                                payload,
                                lambda message: progress.set(86, message, status="transcribing", force=True),
                                prepared=audio_path if use_wav else None,
                            )
            step = "context_apply"
            with stage_timer("context_apply"):
                voiced = await run_sync(context.apply, voiced)
            step = "transcript_validate"
            with stage_timer("transcript_validate"):
                transcript = (render_transcript(voiced) if voiced.get("segments") else voiced.get("text") or "").strip()
                if not transcript:
                    raise EmptyTranscript("Транскрипт пустой — в записи нет распознанной речи")
            # Cancellation can arrive while ASR/diarization runs in a thread.
            # Never publish a completed transcript after its owner stopped the job.
            if control.is_stopped(meeting_id):
                raise control.ProcessingStopped()

            step = "transcript_save"
            with stage_timer("transcript_save"):
                await run_sync(_complete_transcription,
                    meeting_id,
                    transcript=transcript,
                    document={
                        "speakers": voiced.get("speakers") or [],
                        "segments": voiced.get("segments") or [],
                        "note": voiced.get("note"),
                        "corporate_context": voiced.get("corporate_context"),
                    },
                    language=payload.get("language"),
                )
            log.info("шаг: проверка спикеров")
            return
        step = "name_review"
        document = {
            "speakers": meeting.get("speakers") or [],
            "segments": meeting.get("segments") or [],
            "note": meeting.get("diarization_note"),
            "source_type": meeting.get("source_type", "audio"),
            "name_review": meeting.get("name_review"),
            "corporate_context": meeting.get("corporate_context"),
        }
        if document["segments"]:
            with stage_timer("name_review"):
                document = await review_names(
                    client, document,
                    on_progress=lambda message: progress.set(88, message, status="analyzing", force=True),
                )
            if control.is_stopped(meeting_id):
                raise control.ProcessingStopped()
            transcript = render_transcript(document)
            step = "transcript_save"
            with stage_timer("transcript_save"):
                await run_sync(store.update_meeting, meeting_id, transcript=transcript, transcript_segments=document)
        step = "protocol"
        prefix = f"{config.chat_label()} пишет протокол"
        await run_sync(progress.set, 88, f"{prefix} · 0:00", status="analyzing", force=True)
        log.info("шаг: протокол model=%s", config.get_chat_model())
        protocol_input = render_transcript(document, numbered=True) if document["segments"] else transcript
        roles = [{"name": speaker["name"], "job_title": speaker["job_title"]}
                 for speaker in document["speakers"] if speaker.get("job_title")]
        terms = await run_sync(context.select, protocol_input + "\n" + calendar_hint)
        document["corporate_context"] = {"revision": context.revision, "entries": terms}
        await run_sync(store.update_meeting, meeting_id, transcript_segments=document)
        with protocol_checkpoint.meeting_scope(meeting_id), stage_timer("protocol"):
            result = await _analyze_with_heartbeat(client, protocol_input, meeting["title"], progress, prefix, roles,
                                                   **({"corporate_terms": terms} if terms else {}),
                                                   **({"meeting_context": calendar_context} if calendar_context else {}))
        # A cloud LLM request cannot always be interrupted immediately. Ignore
        # its late response when the user has requested stop/restart.
        if control.is_stopped(meeting_id):
            raise control.ProcessingStopped()
        title = meeting["title"] if calendar_context else (result.get("title") or meeting["title"]).strip() or meeting["title"]
        result["title"] = title
        step = "result_save"
        with stage_timer("result_save"):
            await run_sync(complete_protocol,
                {**meeting, "speakers": document["speakers"]},
                title=title,
                result=result,
                language=result.get("language") or meeting.get("language"),
            )
        record_outcome("done")
        log.info("готово")
    except control.ProcessingStopped:
        await run_sync(control.finish, meeting_id)
        return
    except Exception as exc:  # noqa: BLE001 — surface a short phrase; log the rest
        if control.is_stopped(meeting_id):
            await run_sync(control.finish, meeting_id)
            return
        code = _failure_code(exc, step)
        _note_failure(step, code)
        if step in {"protocol", "name_review"} or isinstance(exc, (APIStatusError, APIConnectionError)):
            # Provider messages may echo the transcript or credentials. The
            # structured LLM trace carries the safe failure reason and counts.
            log.error("Встреча остановилась на шаге %s: code=%s", step, code)
        else:
            log.exception("Встреча остановилась на шаге «%s»", step)
        await run_sync(store.finish_processing_error,
            meeting_id,
            status_message="Обработка не удалась",
            error=public_error(exc),
        )
    finally:
        disk.invalidate_recordings()
        # Close the per-meeting HTTP connection pool on success, error and stop.
        close = getattr(client, "close", None)
        try:
            if close is not None:
                await close()
        except Exception:
            log.warning("Не удалось закрыть клиент LLM", exc_info=True)
        if use_wav and not resume:
            try:
                await run_sync(audio_path.unlink, missing_ok=True)
                disk.invalidate_recordings()
            except OSError:
                log.warning("Не удалось удалить временный WAV %s", audio_path.name, exc_info=True)


async def _transcribe(
    client, audio_path: Path, meeting_id: str, duration: float, progress: _Progress,
    *, asr_model: str | None = None, hotwords: str = "",
) -> dict:
    asr_model = asr_model or config.get_asr_model()

    def on_asr(pct: int, message: str) -> None:
        overall = 16 + int(max(0, min(100, pct)) * 0.70)
        progress.set(overall, message, status="transcribing")

    if config.is_local_asr(asr_model):
        await run_sync(progress.set,
            16,
            f"Расшифровываю локально ({config.asr_engine_label(asr_model)})",
            status="transcribing",
            force=True,
        )
        return await transcribe_file(
            client,
            audio_path,
            asr_model,
            duration=duration,
            on_progress=on_asr,
            **({"hotwords": hotwords} if hotwords else {}),
        )

    with stage_timer("asr_cloud"):
        if asr_model == config.REMOTE_ASR:
            async with remote_asr.connect(config.get_asr_connection()) as service:
                return await _transcribe_parts(service.transcribe, audio_path, meeting_id, progress,
                                               MAX_WHISPER_BYTES, CHUNK_SECONDS)

        async def recognize(path: Path) -> dict:
            if path == audio_path:
                return await transcribe_file(client, path, asr_model, duration=duration, on_progress=on_asr)
            return await transcribe_file(client, path, asr_model)

        qwen = config.is_qwen()
        return await _transcribe_parts(recognize, audio_path, meeting_id, progress,
                                       2 * 1024 * 1024 if qwen else MAX_WHISPER_BYTES,
                                       2 * 60 if qwen else CHUNK_SECONDS)


async def _transcribe_parts(recognize, audio_path: Path, meeting_id: str, progress: _Progress,
                            limit: int, chunk_seconds: int) -> dict:
    if (await run_sync(audio_path.stat)).st_size <= limit:
        return await recognize(audio_path)
    chunks_dir = AUDIO_DIR / f"{meeting_id}_chunks"
    try:
        chunks = await split_audio_async(audio_path, chunks_dir, chunk_seconds)
        merged = []
        for index, (offset, chunk) in enumerate(chunks):
            base = 16 + int(index / max(1, len(chunks)) * 70)
            await run_sync(progress.set,
                base,
                f"Расшифровываю фрагмент {index + 1} из {len(chunks)}",
                status="transcribing",
                force=True,
            )
            merged.append((float(offset), await recognize(chunk)))
        return merge_transcripts(merged)
    finally:
        await run_sync(shutil.rmtree, chunks_dir, ignore_errors=True)


def public_error(exc: BaseException) -> str:
    if isinstance(exc, (ProtocolOutputLimit, ProtocolContextLimit, protocol_quality.ProtocolQualityError, llm_failure.ModelResponseError)):
        return str(exc)
    if isinstance(exc, (APIStatusError, APIConnectionError, APITimeoutError)):
        failure = llm_failure.classify_exception(exc)
        return llm_failure.public_message(failure["error_kind"], failure["failure_reason"])
    if isinstance(exc, EmptyTranscript):
        return "В записи нет распознанной речи"
    if isinstance(exc, sqlite3.Error):
        return "Не удалось сохранить или прочитать данные встречи. Повторите обработку."
    if isinstance(exc, (AudioError, remote_asr.AsrServiceError)):
        return str(exc) or "Не удалось обработать аудио"
    text = str(exc)
    lowered = text.lower()
    if "пуст" in lowered or "empty" in lowered:
        return "В записи нет распознанной речи"
    if "401" in text or "403" in text or "authentication" in lowered or "api key" in lowered:
        return "Провайдер отклонил запрос. Проверьте ключ в админке."
    if "timeout" in lowered or "timed out" in lowered:
        return "Сервер не ответил вовремя. Повторите обработку."
    if "429" in text or "rate" in lowered:
        return "Провайдер временно ограничил запросы. Повторите позже."
    return "Обработка не удалась. Подробности в журнале сервера."
