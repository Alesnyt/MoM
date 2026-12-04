"""The quality archive is a bounded, immutable record of committed generations."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from backend import background, build_info, config, control, mail, prompts, store, summary_quality
from tests.protocol_schema_fixtures import complete_protocol as generated_result


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "AUDIO_DIR", tmp_path / "audio")
    monkeypatch.setattr(config, "WHISPER_DIR", tmp_path / "whisper")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "mom.db")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "mom.db")
    monkeypatch.setattr(config, "OPENAI_MODEL", "quality-test-model")
    monkeypatch.setattr(config, "PROTOCOL_MODEL_LIMITS", "")
    monkeypatch.setattr(config, "PROTOCOL_CONTEXT_TOKENS", 8192)
    monkeypatch.setattr(config, "PROTOCOL_OUTPUT_TOKENS", 1024)
    store.init_db()
    return store.create_user("quality-owner@example.test", "unused", archive_limit=100)


def meeting(owner, meeting_id="meeting"):
    store.create_meeting(meeting_id, "Исходное название", "recording.wav", owner["id"])
    store.update_meeting(meeting_id, duration_seconds=15, language="ru", transcript="Приватная расшифровка")
    return store.get_meeting(meeting_id)


def publish(row, summary="Согласовали план."):
    result = generated_result({"title": "Итоги встречи", "summary": summary})
    mail.complete_protocol(row, title=result["title"], result=result)
    return result


def test_global_last_thirty_have_deterministic_order_even_with_equal_timestamps(archive, monkeypatch):
    monkeypatch.setattr(store, "utc_now", lambda: "2026-12-04T12:00:00+00:00")
    other = store.create_user("other-quality@example.test", "unused", archive_limit=100)
    for index in range(35):
        publish(meeting(archive if index % 2 else other, f"meeting-{index}"), f"Итог {index}")
    rows = summary_quality.list_snapshots()
    assert len(rows) == summary_quality.MAX_SNAPSHOTS == 30
    assert [row["id"] for row in rows] == list(range(35, 5, -1))
    assert [row["summary_preview"] for row in rows] == [f"Итог {index}" for index in range(34, 4, -1)]
    assert summary_quality.get_snapshot(5) is None
    assert all(row["created_at"] == "2026-12-04T12:00:00+00:00" for row in rows)
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM summary_quality").fetchone()[0] == 30


def test_concurrent_publications_keep_exact_global_cap_and_survive_reinitialization(archive, monkeypatch):
    monkeypatch.setattr(store, "utc_now", lambda: "2026-12-04T12:00:00+00:00")
    rows = [meeting(archive, f"parallel-{index}") for index in range(40)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda row: publish(row, row["id"]), rows))
    snapshots = summary_quality.list_snapshots()
    assert [row["id"] for row in snapshots] == list(range(40, 10, -1))
    assert len({row["summary_preview"] for row in snapshots}) == 30
    store.init_db()
    assert summary_quality.list_snapshots() == snapshots


def test_each_successful_rerun_is_a_new_generation_even_when_text_is_identical(archive):
    row = meeting(archive)
    publish(row)
    store.queue_reprocessing(store.get_meeting(row["id"]), resume_transcript=True)
    publish(store.get_meeting(row["id"]))
    snapshots = summary_quality.list_snapshots()
    assert [item["id"] for item in snapshots] == [2, 1]
    assert snapshots[0]["summary_preview"] == snapshots[1]["summary_preview"]


def test_manual_changes_meeting_retention_and_profile_deletion_do_not_modify_snapshot(archive):
    row = meeting(archive)
    publish(row)
    snapshot_id = summary_quality.list_snapshots()[0]["id"]
    original = summary_quality.get_snapshot(snapshot_id)
    store.update_meeting(row["id"], title="Ручное название", transcript="Другой исходный текст",
                         result={"title": "Ручное название", "summary": "Полностью новая ручная версия", "edited_manually": True})
    assert summary_quality.get_snapshot(snapshot_id) == original
    assert store.delete_meeting(row["id"])
    assert store.delete_user(archive["id"]) == []
    assert summary_quality.get_snapshot(snapshot_id) == original
    assert summary_quality.list_snapshots()[0]["id"] == snapshot_id


def test_user_archive_pruning_leaves_quality_snapshots_independent(archive):
    with store.connect() as conn:
        conn.execute("UPDATE users SET archive_limit=1 WHERE id=?", (archive["id"],))
    first = meeting(archive, "first")
    publish(first, "Первое саммари")
    publish(meeting(archive, "second"), "Второе саммари")
    assert store.get_meeting(first["id"]) is None
    assert [row["summary_preview"] for row in summary_quality.list_snapshots()] == ["Второе саммари", "Первое саммари"]


def test_failed_publication_rolls_back_quality_insert_and_retains_last_good_version(archive, monkeypatch):
    row = meeting(archive)
    original = publish(row, "Успешная предыдущая версия")
    snapshots = summary_quality.list_snapshots()
    store.queue_reprocessing(store.get_meeting(row["id"]), resume_transcript=True)

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("publication preparation failed")

    monkeypatch.setattr(store, "prune_user_meetings", fail)
    with pytest.raises(sqlite3.OperationalError):
        publish(store.get_meeting(row["id"]), "Неопубликованная новая версия")
    assert summary_quality.list_snapshots() == snapshots
    store.finish_processing_error(row["id"], status_message="Не удалось", error="Ошибка сохранения")
    assert store.get_meeting(row["id"])["result"] == original
    assert summary_quality.list_snapshots() == snapshots


def test_stopped_failed_and_deleted_meetings_do_not_create_ghost_snapshots(archive):
    row = meeting(archive)
    try:
        control.request_stop(row["id"], restart=False)
        with pytest.raises(control.ProcessingStopped):
            publish(row)
    finally:
        control.release(row["id"])
    store.finish_processing_error(row["id"], status_message="Ошибка модели", error="Ошибка")
    assert summary_quality.list_snapshots() == []
    assert store.delete_meeting(row["id"])
    publish(row)
    assert summary_quality.list_snapshots() == []


@pytest.mark.parametrize("result", [None, {}, {"summary": ""}, {"summary": " \n "},
    {"summary": None}, {"summary": "Правка", "edited_manually": True},
    {"summary": "Неверный формат", "action_items": "not a list"}])
def test_empty_invalid_or_manual_results_are_not_quality_generations(archive, result):
    row = meeting(archive)
    mail.complete_protocol(row, result=result)
    assert summary_quality.list_snapshots() == []


def test_quality_document_uses_typed_allowlist_and_preview_is_bounded(archive):
    row = meeting(archive)
    private = "DO-NOT-COPY-TRANSCRIPT-OR-SECRET"
    result = generated_result({"summary": "Первое предложение.\n" + "Продолжение " * 100,
        "transcript": private, "api_key": private, "audio_path": private,
        "action_items": [{"task": "Подготовить отчёт", "raw_transcript": private}],
        "mom": {"agenda": [{"topic": "Отчёт", "discussion": "Обсудили требования", "outcome": "", "audio": private}],
                "next_meeting": None, "transcript": private}})
    metadata = {**summary_quality.capture_metadata(row), "api_key": private, "base_url": private}
    mail.complete_protocol(row, result=result, quality_metadata=metadata)
    item = summary_quality.list_snapshots()[0]
    detail = summary_quality.get_snapshot(item["id"])
    assert set(item) == {"id", "created_at", "title", "source_type", "duration_seconds", "model", "app_version",
                         "prompt_version", "context_tokens", "output_tokens", "summary_preview", "recording"}
    assert "result" not in item and len(item["summary_preview"]) == 240 and "\n" not in item["summary_preview"]
    assert detail["result"]["summary"] == result["summary"]
    assert private not in json.dumps(detail)
    with store.connect() as conn:
        stored = dict(conn.execute("SELECT * FROM summary_quality").fetchone())
    assert private not in json.dumps(stored)


def test_generation_metadata_uses_frozen_settings_across_worker_thread(archive, monkeypatch):
    row = meeting(archive)
    settings = {"version": 7, "protocol_prompt": "old prompt", "name_review_prompt": "names", "name_review_enabled": True}
    monkeypatch.setattr(build_info, "app_version", lambda: "1.2.3")

    async def run():
        with config.model_settings_scope(), prompts.settings_scope(settings):
            monkeypatch.setattr(config, "OPENAI_MODEL", "changed-while-running")
            monkeypatch.setattr(config, "PROTOCOL_CONTEXT_TOKENS", 16384)
            monkeypatch.setattr(config, "PROTOCOL_OUTPUT_TOKENS", 2048)
            store.save_llm_settings({**settings, "protocol_prompt": "new prompt"}, "admin")
            await background.run_sync(mail.complete_protocol, row, result=generated_result())

    asyncio.run(run())
    item = summary_quality.list_snapshots()[0]
    assert item["model"] == "quality-test-model"
    assert item["prompt_version"] == 7
    assert (item["context_tokens"], item["output_tokens"]) == (8192, 1024)
    assert item["app_version"] == "1.2.3"


def test_metadata_is_captured_before_acquiring_publication_writer_lock(archive, monkeypatch):
    row = meeting(archive)
    capture = summary_quality.capture_metadata

    def unlocked(meeting):
        with sqlite3.connect(store.DB_PATH, timeout=0.05) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
        return capture(meeting)

    monkeypatch.setattr(summary_quality, "capture_metadata", unlocked)
    publish(row)
    assert len(summary_quality.list_snapshots()) == 1


def test_snapshot_reads_actual_published_source_and_duration(archive):
    row = meeting(archive)
    metadata = summary_quality.capture_metadata(row)
    mail.complete_protocol(row, quality_metadata=metadata, result=generated_result(),
                           duration_seconds=42, transcript_segments={"source_type": "text"})
    item = summary_quality.list_snapshots()[0]
    assert item["source_type"] == "text" and item["duration_seconds"] == 42


def test_initialization_does_not_backfill_or_change_old_documents(archive):
    row = meeting(archive)
    store.update_meeting(row["id"], status="done", result={"summary": "Исторический результат"})
    original = store.get_meeting(row["id"])
    store.init_db()
    assert store.get_meeting(row["id"]) == original
    assert summary_quality.list_snapshots() == []


def test_public_build_version_falls_back_when_package_manifest_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    assert build_info.app_version() == "unknown"
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend/package.json").write_text('{"version":"1.2.3"}', encoding="utf-8")
    assert build_info.app_version() == "1.2.3"


@pytest.mark.parametrize("snapshot_id", [-1, 0, 2**63 - 1, 2**63, 10**100])
def test_missing_or_out_of_sqlite_range_id_returns_none(archive, snapshot_id):
    assert summary_quality.get_snapshot(snapshot_id) is None
