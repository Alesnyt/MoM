"""Retained quality recordings participate in backup, restore and disk accounting."""
from __future__ import annotations

from contextlib import closing
import json
import shutil
import sqlite3

import pytest

from backend import backup, config, disk, mail, retention, store, summary_quality
from tests.protocol_schema_fixtures import complete_protocol


@pytest.fixture
def saved_recording(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(config, "UPLOAD_DIR", data / "uploads")
    monkeypatch.setattr(config, "AUDIO_DIR", data / "audio")
    monkeypatch.setattr(config, "WHISPER_DIR", data / "whisper")
    monkeypatch.setattr(config, "DB_PATH", data / "mom.db")
    monkeypatch.setattr(store, "DB_PATH", data / "mom.db")
    store.init_db()
    owner = store.create_user("recording-backup@example.test", "unused", 10)
    meeting = store.create_meeting("quality-video", "Встреча", "Исходная запись.mp4", owner["id"])
    original = config.UPLOAD_DIR / "quality-video.mp4"
    payload = b"\x00\x00\x00\x18ftypmp42\xff\x00original video bytes"
    original.write_bytes(payload)
    mail.complete_protocol(meeting, result=complete_protocol())
    snapshot = summary_quality.list_snapshots()[0]
    assert snapshot["recording"]["available"]
    assert store.delete_meeting(meeting["id"])
    assert retention.cleanup_recording(meeting["id"])
    assert not original.exists()
    disk.invalidate_recordings()
    yield snapshot, payload
    disk.invalidate_recordings()


def test_backup_restores_original_after_source_meeting_and_upload_are_deleted(saved_recording, tmp_path, monkeypatch):
    snapshot, payload = saved_recording
    source = backup.create_snapshot(tmp_path / "backup")
    checked = backup.verify_snapshot(source)
    assert checked["ok"] and checked["meetings"] == 0
    manifest = json.loads((source / "manifest.json").read_text())
    assert "summary_quality_recordings" in manifest["includes"]
    retained = [path for path in manifest["sha256"] if path.startswith("summary_quality_recordings/")]
    assert len(retained) == 1
    assert (source / retained[0]).read_bytes() == payload
    assert (source / retained[0]).stat().st_mode & 0o777 == 0o600

    restored = backup.restore_snapshot(source, tmp_path / "restored")
    assert backup.verify_snapshot(restored)["ok"]
    assert (restored / retained[0]).read_bytes() == payload
    monkeypatch.setattr(config, "DATA_DIR", restored)
    monkeypatch.setattr(config, "UPLOAD_DIR", restored / "uploads")
    monkeypatch.setattr(config, "AUDIO_DIR", restored / "audio")
    monkeypatch.setattr(config, "WHISPER_DIR", restored / "whisper")
    monkeypatch.setattr(config, "DB_PATH", restored / "mom.db")
    monkeypatch.setattr(store, "DB_PATH", restored / "mom.db")
    store.init_db()
    current = summary_quality.get_snapshot(snapshot["id"])
    assert current["recording"] == snapshot["recording"]
    assert disk._recordings_bytes() == len(payload)


def test_backup_check_detects_missing_quality_recording_without_manifest_checksums(saved_recording, tmp_path):
    snapshot, _ = saved_recording
    source = backup.create_snapshot(tmp_path / "backup")
    manifest = json.loads((source / "manifest.json").read_text())
    manifest.pop("sha256")
    (source / "manifest.json").write_text(json.dumps(manifest))
    assert backup.verify_snapshot(source)["ok"]
    shutil.rmtree(source / "summary_quality_recordings")
    checked = backup.verify_snapshot(source)
    assert not checked["ok"]
    assert f"Нет записи саммари {snapshot['id']}" in checked["file_errors"]


@pytest.mark.parametrize("field,value,message", [
    ("recording_key", "../../private", "Некорректная ссылка"),
    ("recording_size_bytes", -1, "Неверный размер"),
    ("recording_size_bytes", 99999, "Неверный размер"),
])
def test_backup_checks_recording_reference_and_size(saved_recording, tmp_path, field, value, message):
    source = backup.create_snapshot(tmp_path / "backup")
    with closing(sqlite3.connect(source / "mom.db")) as connection, connection:
        connection.execute(f"UPDATE summary_quality SET {field}=?", (value,))
    checked = backup.verify_snapshot(source)
    assert not checked["ok"]
    assert any(message in error for error in checked["file_errors"])


@pytest.mark.parametrize("shared_inode", [True, False])
def test_disk_counts_retained_files_without_double_counting_hardlinks(tmp_path, monkeypatch, shared_inode):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "AUDIO_DIR", tmp_path / "audio")
    config.UPLOAD_DIR.mkdir()
    config.AUDIO_DIR.mkdir()
    archive = tmp_path / "summary_quality_recordings"
    archive.mkdir()
    original = config.UPLOAD_DIR / "meeting.mp4"
    original.write_bytes(b"original content")
    retained = archive / "retained.bin"
    if shared_inode:
        retained.hardlink_to(original)
    else:
        shutil.copy2(original, retained)
    disk.invalidate_recordings()
    assert disk._recordings_bytes() == len(b"original content") * (1 if shared_inode else 2)
    retention.purge_files("meeting")
    assert disk._recordings_bytes() == len(b"original content")
    retained.unlink()
    disk.invalidate_recordings()
    assert disk._recordings_bytes() == 0
