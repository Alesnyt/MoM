"""Original bytes follow quality-snapshot references, independently of meetings."""
from __future__ import annotations

import errno
import hashlib
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from backend import config, control, mail, retention, store, summary_quality
from backend import summary_quality_recordings as recordings


@pytest.fixture
def owner(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "AUDIO_DIR", tmp_path / "audio")
    monkeypatch.setattr(config, "WHISPER_DIR", tmp_path / "whisper")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "mom.db")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "mom.db")
    store.init_db()
    return store.create_user("quality-original@example.test", "unused", archive_limit=100)


def original(owner, mid="original", *, filename="Встреча 01 (исходник).webm", payload=b"original\x00video\xffbytes", present=True):
    row = store.create_meeting(mid, "Meeting", filename, owner["id"])
    path = config.UPLOAD_DIR / (mid + Path(filename).suffix.lower())
    if present:
        path.write_bytes(payload)
    return row, path, payload


def publish(row):
    mail.complete_protocol(row, result={"title": "Generated", "summary": "Confirmed summary"})
    return summary_quality.list_snapshots()[0]


def archive_file(mid):
    return recordings.directory() / (hashlib.sha256(mid.encode()).hexdigest() + ".bin")


def read(snapshot):
    opened = summary_quality.open_recording(snapshot["id"])
    assert opened is not None
    with opened.stream:
        return opened.stream.read(), opened.filename, opened.size_bytes


def test_exact_original_bytes_and_name_are_retained_privately(owner):
    row, source, payload = original(owner)
    item = publish(row)
    assert item["recording"] == {"available": True, "filename": row["filename"], "size_bytes": len(payload)}
    assert read(item) == (payload, row["filename"], len(payload))
    assert archive_file(row["id"]).stat().st_ino == source.stat().st_ino
    assert recordings.directory().stat().st_mode & 0o777 == 0o700
    assert archive_file(row["id"]).stat().st_mode & 0o777 == 0o600
    detail = summary_quality.get_snapshot(item["id"])
    assert detail["recording"] == item["recording"]
    assert not ({"recording_key", "meeting_id", "path"} & detail.keys())


@pytest.mark.parametrize("delete_profile", [False, True])
def test_repeat_generation_and_meeting_or_profile_deletion_keep_one_original(owner, delete_profile):
    row, source, payload = original(owner)
    first, second = publish(row), publish(row)
    assert first["id"] != second["id"]
    assert list(recordings.directory().glob("*.bin")) == [archive_file(row["id"])]
    if delete_profile:
        assert store.delete_user(owner["id"]) == [row["id"]]
    else:
        assert store.delete_meeting(row["id"])
    assert retention.cleanup_recording(row["id"])
    assert not source.exists()
    assert read(first)[0] == read(second)[0] == payload


def test_last_reference_eviction_removes_archive_copy_but_open_download_survives(owner):
    row, source, payload = original(owner)
    first = publish(row)
    second = publish(row)
    other, _, _ = original(owner, "other")
    for _ in range(29):
        publish(other)
    assert summary_quality.get_snapshot(first["id"]) is None
    assert read(second)[0] == payload
    opened = summary_quality.open_recording(second["id"])
    assert opened is not None
    publish(other)
    assert summary_quality.open_recording(second["id"]) is None
    assert not archive_file(row["id"]).exists()
    assert source.read_bytes() == payload  # quality pruning does not delete the user's upload
    with opened.stream:
        assert opened.stream.read() == payload
    assert len(summary_quality.list_snapshots()) == 30


def test_copy_fallback_preserves_bytes_and_never_holds_sqlite_writer(owner, monkeypatch):
    row, source, payload = original(owner, payload=bytes(range(256)) * 8192)
    copied = []
    real_copy = recordings._copy_original

    def copy(input_file, destination):
        with sqlite3.connect(store.DB_PATH, timeout=.05) as independent:
            independent.execute("BEGIN IMMEDIATE")
            independent.execute("ROLLBACK")
        copied.append(destination)
        return real_copy(input_file, destination)

    def no_links(*args, **kwargs):
        raise OSError(errno.EXDEV, "different filesystem")

    monkeypatch.setattr(recordings.os, "link", no_links)
    monkeypatch.setattr(recordings, "_copy_original", copy)
    first = publish(row)
    publish(row)
    assert len(copied) == 1
    assert archive_file(row["id"]).stat().st_ino != source.stat().st_ino
    assert read(first)[0] == payload


def test_copy_can_finish_from_open_source_after_upload_is_unlinked(owner, monkeypatch):
    row, source, payload = original(owner)

    def removed_before_link(*args, **kwargs):
        source.unlink(missing_ok=True)
        raise FileNotFoundError("concurrent original cleanup")

    monkeypatch.setattr(recordings.os, "link", removed_before_link)
    assert read(publish(row))[0] == payload
    assert not source.exists()


def test_parallel_publications_keep_exact_cap_and_all_retained_files(owner):
    rows = [original(owner, f"parallel-{index}")[0] for index in range(40)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(publish, rows))
    summary_quality.recover_recordings()
    snapshots = summary_quality.list_snapshots()
    assert len(snapshots) == 30
    assert all(item["recording"]["available"] for item in snapshots)
    assert len(list(recordings.directory().glob("*.bin"))) == 30
    for item in snapshots:
        assert read(item)[0] == b"original\x00video\xffbytes"


def test_prepared_source_cannot_be_unlinked_between_prepare_and_publication(owner, monkeypatch):
    row, _, payload = original(owner, "reserved")
    other, _, _ = original(owner, "other")
    assert recordings._lock(hashlib.sha256(row["id"].encode()).hexdigest()) is not recordings._lock(hashlib.sha256(other["id"].encode()).hexdigest())
    first = publish(row)
    for _ in range(29):
        publish(other)
    prepared, release = threading.Event(), threading.Event()
    real_prepare = recordings._prepare

    def paused(mid, filename):
        value = real_prepare(mid, filename)
        if mid == row["id"]:
            prepared.set()
            assert release.wait(3)
        return value

    monkeypatch.setattr(recordings, "_prepare", paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(publish, row)
        assert prepared.wait(3)
        publish(other)  # prunes the old last reference while its source is reserved
        assert summary_quality.get_snapshot(first["id"]) is None
        assert archive_file(row["id"]).exists()
        release.set()
        latest = future.result(timeout=3)
    assert read(latest)[0] == payload
    assert all(item["recording"]["available"] for item in summary_quality.list_snapshots())


def test_failed_publication_removes_prepared_orphan_without_touching_original(owner, monkeypatch):
    row, source, payload = original(owner)

    def fail(*args, **kwargs):
        raise OSError("publication rolled back")

    monkeypatch.setattr(store, "prune_user_meetings", fail)
    with pytest.raises(OSError):
        publish(row)
    assert summary_quality.list_snapshots() == []
    assert not archive_file(row["id"]).exists()
    assert source.read_bytes() == payload


def test_stopped_generation_does_not_leave_a_source_without_snapshot(owner):
    row, source, payload = original(owner)
    control.request_stop(row["id"], restart=False)
    try:
        with pytest.raises(control.ProcessingStopped):
            publish(row)
    finally:
        control.release(row["id"])
    assert summary_quality.list_snapshots() == []
    assert not archive_file(row["id"]).exists()
    assert source.read_bytes() == payload


def test_missing_and_text_originals_do_not_fail_generation(owner):
    row, _, _ = original(owner, present=False)
    missing = publish(row)
    assert missing["recording"] == {"available": False, "filename": None, "size_bytes": None}
    assert summary_quality.open_recording(missing["id"]) is None
    text, _, _ = original(owner, "text")
    store.update_meeting(text["id"], transcript_segments={"source_type": "text"})
    snapshot = publish(text)
    assert snapshot["source_type"] == "text" and not snapshot["recording"]["available"]
    assert summary_quality.open_recording(snapshot["id"]) is None
    assert not archive_file(text["id"]).exists()


def test_startup_backfills_legacy_schema_without_changing_summary(owner):
    row, source, payload = original(owner, present=False)
    item = publish(row)
    with store.connect() as connection:
        raw = connection.execute("SELECT result_json, created_at FROM summary_quality").fetchone()
        connection.execute("DROP INDEX idx_summary_quality_recording")
        for column in ("recording_key", "recording_filename", "recording_size_bytes"):
            connection.execute(f"ALTER TABLE summary_quality DROP COLUMN {column}")
        connection.execute("DROP TABLE summary_quality_recording_cleanup")
    source.write_bytes(payload)
    store.init_db()
    assert read(item) == (payload, row["filename"], len(payload))
    with store.connect() as connection:
        assert tuple(connection.execute("SELECT result_json, created_at FROM summary_quality").fetchone()) == tuple(raw)


def test_legacy_orphan_original_is_preserved_before_normal_upload_cleanup(owner):
    row, source, payload = original(owner, present=False)
    item = publish(row)
    with store.connect() as connection:
        connection.execute("UPDATE summary_quality SET recording_filename=NULL")
    source.write_bytes(payload)
    store.delete_meeting(row["id"])
    assert retention.cleanup_recording(row["id"])
    assert not source.exists()
    assert read(item) == (payload, "recording.webm", len(payload))


def test_copy_failure_delays_original_purge_and_retries_later(owner, monkeypatch):
    row, source, payload = original(owner, present=False)
    item = publish(row)
    source.write_bytes(payload)
    store.delete_meeting(row["id"])
    with monkeypatch.context() as temporary:
        def fail(*args, **kwargs):
            raise OSError(errno.ENOSPC, "full disk")
        temporary.setattr(recordings.os, "link", fail)
        temporary.setattr(recordings, "_copy_original", fail)
        assert not retention.cleanup_recording(row["id"])
    assert source.read_bytes() == payload
    assert store.recording_cleanup_pending(row["id"])
    assert retention.cleanup_recording(row["id"])
    assert not source.exists()
    assert read(item)[0] == payload


@pytest.mark.parametrize("error", [errno.EACCES, errno.EIO, errno.EMFILE])
def test_temporary_source_open_error_never_acknowledges_or_purges_original(owner, monkeypatch, error):
    row, source, payload = original(owner, present=False)
    item = publish(row)
    source.write_bytes(payload)
    store.delete_meeting(row["id"])
    actual_open = os.open
    with monkeypatch.context() as temporary:
        def failed_open(path, *args, **kwargs):
            if Path(path) == source:
                raise OSError(error, "temporary source read failure")
            return actual_open(path, *args, **kwargs)
        temporary.setattr(recordings.os, "open", failed_open)
        assert not retention.cleanup_recording(row["id"])
    assert source.read_bytes() == payload
    assert store.recording_cleanup_pending(row["id"])
    assert retention.cleanup_recording(row["id"])
    assert not source.exists()
    assert read(item)[0] == payload


@pytest.mark.parametrize("error", [errno.EACCES, errno.EIO])
def test_temporary_source_listing_error_keeps_original_for_retry(owner, monkeypatch, error):
    row, source, payload = original(owner, present=False)
    item = publish(row)
    with store.connect() as connection:
        connection.execute("UPDATE summary_quality SET recording_filename=NULL")
    source.write_bytes(payload)
    store.delete_meeting(row["id"])
    actual_scan = os.scandir
    with monkeypatch.context() as temporary:
        def failed_scan(path):
            if Path(path) == config.UPLOAD_DIR:
                raise OSError(error, "temporary directory access failure")
            return actual_scan(path)
        temporary.setattr(recordings.os, "scandir", failed_scan)
        assert not retention.cleanup_recording(row["id"])
    assert source.read_bytes() == payload
    assert store.recording_cleanup_pending(row["id"])
    assert retention.cleanup_recording(row["id"])
    assert read(item)[0] == payload


@pytest.mark.parametrize("error", [errno.EACCES, errno.EIO])
def test_source_read_failure_does_not_fail_publication_or_startup_backfill(owner, monkeypatch, error):
    row, source, payload = original(owner)
    actual_open = os.open
    with monkeypatch.context() as temporary:
        def failed_open(path, *args, **kwargs):
            if Path(path) == source:
                raise OSError(error, "temporary source read failure")
            return actual_open(path, *args, **kwargs)
        temporary.setattr(recordings.os, "open", failed_open)
        item = publish(row)
        assert not item["recording"]["available"]
        assert store.get_meeting(row["id"])["status"] == "done"
        store.init_db()
        assert not summary_quality.get_snapshot(item["id"])["recording"]["available"]
    assert source.read_bytes() == payload
    store.init_db()
    assert read(item)[0] == payload


@pytest.mark.parametrize("error", [errno.EACCES, errno.EIO])
def test_archive_scan_failure_does_not_block_startup_and_retries_same_page(owner, monkeypatch, error):
    row, _, payload = original(owner)
    item = publish(row)
    orphan = recordings.directory() / ("f" * 64 + ".bin")
    orphan.write_bytes(b"prepared before a crash")
    cursor = "a" * 64 + ".bin"
    monkeypatch.setattr(recordings, "_SCAN_DIRECTORY", str(recordings.directory()))
    monkeypatch.setattr(recordings, "_SCAN_AFTER", cursor)
    actual_scan = os.scandir
    with monkeypatch.context() as temporary:
        def failed_scan(path):
            if Path(path) == recordings.directory():
                raise OSError(error, "temporary archive listing failure")
            return actual_scan(path)
        temporary.setattr(recordings.os, "scandir", failed_scan)
        store.init_db()
        assert recordings._SCAN_AFTER == cursor
        assert orphan.exists()
        assert read(item)[0] == payload
    summary_quality.recover_recordings()
    assert not orphan.exists()
    assert read(item)[0] == payload


def test_startup_recovers_orphan_bin_and_interrupted_temp_files(owner):
    recordings.directory().mkdir(mode=0o700)
    key = "a" * 64
    (recordings.directory() / (key + ".bin")).write_bytes(b"uncommitted original")
    (recordings.directory() / (key + "." + "b" * 32 + ".tmp")).write_bytes(b"interrupted copy")
    store.init_db()
    assert list(recordings.directory().iterdir()) == []


def test_cleanup_failure_is_durable_and_retried_without_deleting_live_sources(owner, monkeypatch):
    row, source, payload = original(owner)
    item = publish(row)
    key = hashlib.sha256(row["id"].encode()).hexdigest()
    with store.connect() as connection:
        connection.execute("DELETE FROM summary_quality WHERE id=?", (item["id"],))
        recordings.schedule_cleanup(connection, [key])
    unlink = Path.unlink
    with monkeypatch.context() as temporary:
        def denied(path, *args, **kwargs):
            if path == archive_file(row["id"]):
                raise PermissionError("temporary filesystem failure")
            return unlink(path, *args, **kwargs)
        temporary.setattr(Path, "unlink", denied)
        summary_quality.cleanup_recordings()
    with store.connect() as connection:
        pending = connection.execute("SELECT attempts, due_at FROM summary_quality_recording_cleanup").fetchone()
        assert pending["attempts"] == 1 and pending["due_at"] > 0
        connection.execute("UPDATE summary_quality_recording_cleanup SET due_at=0")
    summary_quality.cleanup_recordings()
    assert not archive_file(row["id"]).exists()
    assert source.read_bytes() == payload


def test_archive_and_upload_symlinks_are_never_served_or_copied(owner, tmp_path):
    row, source, _ = original(owner, present=False)
    outside = tmp_path / "outside-secret"
    outside.write_bytes(b"secret")
    source.symlink_to(outside)
    assert not publish(row)["recording"]["available"]
    source.unlink()
    source.write_bytes(b"original")
    item = publish(row)
    archive_file(row["id"]).unlink()
    archive_file(row["id"]).symlink_to(outside)
    assert summary_quality.open_recording(item["id"]) is None
    assert not summary_quality.get_snapshot(item["id"])["recording"]["available"]
    assert outside.read_bytes() == b"secret"
