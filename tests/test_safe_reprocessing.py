"""Last-good publication recovery uses real SQLite transactions, without models."""
from __future__ import annotations

import asyncio
import json

import pytest

from backend import config, control, mail, pipeline, store, worker


@pytest.fixture
def published(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "AUDIO_DIR", tmp_path / "audio")
    monkeypatch.setattr(config, "WHISPER_DIR", tmp_path / "whisper")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "mom.db")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "mom.db")
    monkeypatch.setattr(pipeline, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(pipeline, "AUDIO_DIR", tmp_path / "audio")
    store.init_db()
    user = store.create_user("rebuild@example.test", "unused", archive_limit=10)
    store.create_meeting("published", "Сохранённая встреча", "recording.wav", user["id"])
    result = {"title": "Сохранённая встреча", "summary": "Решение подтверждено.",
              "decisions": ["Сохранить архив"], "action_items": [], "key_points": []}
    document = {"speakers": [{"id": "S1", "name": "Анна"}],
                "segments": [{"speaker": "S1", "text": "Сохранить архив", "start": 0, "end": 10}],
                "name_review": {"status": "done"}, "source_type": "audio"}
    # Preserve byte-for-byte result identity, including legacy formatting.
    store.update_meeting("published", status="done", progress=100,
                         result_json=json.dumps(result, ensure_ascii=False, indent=2),
                         transcript="Анна: Сохранить архив", transcript_segments=document,
                         duration_seconds=10, language="ru")
    yield store.get_meeting("published")
    control.release("published")


def snapshot_count():
    with store.connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM meeting_reprocessing_snapshot").fetchone()[0]


def assert_publication_restored(expected):
    actual = store.get_meeting(expected["id"])
    for field in ("title", "transcript", "language", "duration_seconds", "speakers", "segments",
                  "name_review", "result", "result_revision"):
        assert actual[field] == expected[field], field
    assert actual["status"] == "done" and actual["progress"] == 100
    assert actual["error"]
    assert snapshot_count() == 0


@pytest.mark.parametrize("resume_transcript", [False, True])
def test_failed_rebuild_restores_exact_published_content(published, resume_transcript):
    store.queue_reprocessing(published, resume_transcript=resume_transcript)
    assert snapshot_count() == 1
    working = store.get_meeting(published["id"])
    assert working["transcript"] == (published["transcript"] if resume_transcript else None)
    assert working["result"] is None
    store.update_meeting(published["id"], status="analyzing", title="Рабочая версия",
                         transcript="Рабочий текст", language="en", duration_seconds=20,
                         transcript_segments={"speakers": [], "segments": []})
    store.finish_processing_error(published["id"], status_message="Обработка не удалась", error="Сбой модели")
    assert_publication_restored(published)


def test_snapshot_survives_review_server_restart_and_active_restart(published):
    store.queue_reprocessing(published)
    store.update_meeting(published["id"], status="review", transcript="Новая расшифровка")
    assert store.queue_review_protocol(published["id"])
    assert store.claim_next_meeting(1) == published["id"]
    store.init_db()
    assert store.requeue_interrupted_meetings() == 1
    assert store.claim_next_meeting(1) == published["id"]
    control.request_stop(published["id"], restart=True)
    control.finish(published["id"])
    assert snapshot_count() == 1
    assert store.get_meeting(published["id"])["status"] == "queued"
    control.request_stop(published["id"], restart=False)
    control.finish(published["id"])
    assert_publication_restored(published)


def test_manual_rebuild_restores_transcript_as_well_as_protocol(published):
    store.update_meeting(published["id"], result={**published["result"], "edited_manually": True})
    manual = store.get_meeting(published["id"])
    store.queue_reprocessing(manual)
    assert store.get_meeting(published["id"])["result_revision"] == manual["result_revision"]
    store.update_meeting(published["id"], transcript="Неправильное имя после автокоррекции",
                         transcript_segments={"speakers": [{"id": "S1", "name": "Другое имя"}]})
    # An active restart must not snapshot the modified working transcript.
    store.queue_reprocessing(store.get_meeting(published["id"]))
    store.finish_processing_error(published["id"], status_message="Остановлено", error="Обработка остановлена")
    assert_publication_restored(manual)


def test_speaker_reassignment_rebuild_restores_previous_matching_protocol(published):
    from backend import main

    edited = {"speakers": [{"id": "S1", "name": "Денис"}],
              "segments": [{"speaker": "S1", "text": "Изменённая расшифровка", "start": 0, "end": 10}]}
    with store.edit_meeting(published["id"]) as (connection, _):
        main._save_segments(connection, published["id"], edited, None, rebuild=True)
    assert store.get_meeting(published["id"])["status"] == "queued"
    store.finish_processing_error(published["id"], status_message="Не удалось", error="Ошибка модели")
    assert_publication_restored(published)


def test_pipeline_model_failure_restores_published_version(published, monkeypatch):
    monkeypatch.setattr(config, "get_api_key", lambda: "test-key")
    monkeypatch.setattr(pipeline, "make_client", lambda key: object())

    async def review(client, document, **kwargs):
        return document

    async def fail(*args, **kwargs):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(pipeline, "review_names", review)
    monkeypatch.setattr(pipeline, "_analyze_with_heartbeat", fail)
    store.queue_reprocessing(published, resume_transcript=True)
    assert store.claim_next_meeting(1) == published["id"]
    asyncio.run(pipeline._process_meeting(published["id"]))
    assert_publication_restored(published)


def test_missing_source_after_full_retry_restores_published_version(published, monkeypatch):
    monkeypatch.setattr(config, "get_api_key", lambda: "test-key")
    monkeypatch.setattr(pipeline, "make_client", lambda key: object())
    store.queue_reprocessing(published)
    assert store.claim_next_meeting(1) == published["id"]
    asyncio.run(pipeline._process_meeting(published["id"]))
    assert_publication_restored(published)


def test_success_publishes_working_version_and_discards_snapshot(published):
    store.queue_reprocessing(published)
    store.update_meeting(published["id"], status="analyzing", transcript="Новая расшифровка")
    replacement = {**published["result"], "summary": "Новое подтверждённое решение"}
    mail.complete_protocol(published, result=replacement)
    completed = store.get_meeting(published["id"])
    assert completed["status"] == "done" and completed["result"] == replacement
    assert completed["transcript"] == "Новая расшифровка"
    assert completed["result_revision"] != published["result_revision"]
    assert snapshot_count() == 0


def test_failed_publication_transaction_keeps_recovery_snapshot(published, monkeypatch):
    store.queue_reprocessing(published)
    store.update_meeting(published["id"], status="analyzing", transcript="Рабочая расшифровка")

    def fail(*args, **kwargs):
        raise OSError("database commit preparation failed")

    monkeypatch.setattr(store, "prune_user_meetings", fail)
    with pytest.raises(OSError):
        mail.complete_protocol(published, result={**published["result"], "summary": "Рабочий протокол"})
    assert snapshot_count() == 1
    store.finish_processing_error(published["id"], status_message="Ошибка сохранения", error="Не удалось сохранить")
    assert_publication_restored(published)


def test_postcommit_cleanup_failure_does_not_downgrade_publication(published, monkeypatch):
    store.queue_reprocessing(published, resume_transcript=True)

    def fail(*args, **kwargs):
        raise OSError("cleanup or audit unavailable")

    monkeypatch.setattr(mail.retention, "remove_pruned", fail)
    replacement = {**published["result"], "summary": "Успешно сохранённый протокол"}
    mail.complete_protocol(published, result=replacement)
    actual = store.get_meeting(published["id"])
    assert actual["status"] == "done" and actual["error"] is None
    assert actual["result"] == replacement
    assert snapshot_count() == 0


def test_delete_cascades_recovery_data(published):
    store.queue_reprocessing(published)
    assert snapshot_count() == 1
    assert store.delete_meeting(published["id"])
    assert snapshot_count() == 0


def test_archive_limit_keeps_just_completed_old_meeting(published, monkeypatch):
    with store.connect() as conn:
        conn.execute("UPDATE users SET archive_limit=1 WHERE id=?", (published["user_id"],))
        conn.execute("UPDATE meetings SET created_at='2000-01-01T00:00:00+00:00' WHERE id=?", (published["id"],))
    store.create_meeting("newer", "Новая встреча", "newer.wav", published["user_id"])
    store.update_meeting("newer", status="done", result=published["result"])
    removed = []
    monkeypatch.setattr(mail.retention, "remove_pruned", removed.extend)
    store.queue_reprocessing(published, resume_transcript=True)
    mail.complete_protocol(published, result={**published["result"], "summary": "Пересобран"})
    assert store.get_meeting(published["id"])["status"] == "done"
    assert store.get_meeting("newer") is None
    assert [row["id"] for row in removed] == ["newer"]
    assert len(store.list_meetings(published["user_id"])) == 1


def test_worker_retention_preserves_restored_old_publication(published, monkeypatch):
    with store.connect() as conn:
        conn.execute("UPDATE users SET archive_limit=1 WHERE id=?", (published["user_id"],))
        conn.execute("UPDATE meetings SET created_at='2000-01-01T00:00:00+00:00' WHERE id=?", (published["id"],))
    store.create_meeting("newer", "Новая встреча", "newer.wav", published["user_id"])
    store.update_meeting("newer", status="done", result=published["result"])
    store.queue_reprocessing(published, resume_transcript=True)

    async def failure(meeting_id):
        store.finish_processing_error(meeting_id, status_message="Не удалось", error="Ошибка модели")

    monkeypatch.setattr(worker, "process_meeting", failure)
    monkeypatch.setattr(mail.retention, "remove_pruned", lambda *args, **kwargs: None)
    asyncio.run(worker._run_job_scoped(published["id"]))
    assert_publication_restored(published)
    assert store.get_meeting("newer") is None


def test_first_attempt_failure_has_no_snapshot_and_stays_error(published):
    store.create_meeting("first", "Первая попытка", "first.wav", published["user_id"])
    store.update_meeting("first", status="analyzing", transcript="Готовая расшифровка")
    store.finish_processing_error("first", status_message="Не удалось", error="Сбой")
    assert store.get_meeting("first")["status"] == "error"
    store.queue_reprocessing(store.get_meeting("first"), resume_transcript=True)
    assert store.get_meeting("first")["transcript"] == "Готовая расшифровка"
    assert snapshot_count() == 0
