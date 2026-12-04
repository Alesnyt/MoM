"""Private original uploads retained by the bounded summary-quality archive."""
from __future__ import annotations

import hashlib
import heapq
import errno
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator

from . import config, disk

log = logging.getLogger("mom.summary_quality")
DIRECTORY_NAME = "summary_quality_recordings"
CLEANUP_BATCH = 100
_LOCKS = tuple(threading.RLock() for _ in range(64))
_SCAN_LOCK = threading.Lock()
_SCAN_DIRECTORY = ""
_SCAN_AFTER = ""
_KEY = re.compile(r"[a-f0-9]{64}")
_MEETING = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SUFFIXES = {".webm", ".mkv", ".mp4", ".mp3", ".wav", ".m4a", ".ogg"}


@dataclass(frozen=True)
class PreparedRecording:
    key: str
    filename: str
    size_bytes: int


@dataclass(frozen=True)
class OpenedRecording:
    stream: BinaryIO
    filename: str
    size_bytes: int


def directory() -> Path:
    return config.DATA_DIR / DIRECTORY_NAME


def safe_filename(value: str | None) -> str:
    # Imported/legacy metadata can contain a Windows or POSIX path. Preserve
    # the Unicode basename, never expose directories or header control bytes.
    name = (value or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in name if unicodedata.category(char) not in {"Cc", "Cf", "Cs"}).strip()
    return name if name and name not in {".", ".."} else "recording"


def _lock(key: str):
    return _LOCKS[int(key[:8], 16) % len(_LOCKS)]


def _root_exists() -> bool:
    try:
        return stat.S_ISDIR(directory().lstat().st_mode)
    except OSError:
        return False


def _ensure_directory() -> None:
    directory().mkdir(mode=0o700, parents=True, exist_ok=True)
    if not _root_exists():
        raise OSError("Quality recordings directory is not a regular directory")
    directory().chmod(0o700)


def _unavailable_path(exc: OSError) -> bool:
    # An absent path or a rejected symlink is different from an original that
    # still exists but cannot be read because access/I/O is temporarily broken.
    return isinstance(exc, (FileNotFoundError, NotADirectoryError)) or exc.errno == errno.ELOOP


def _open_regular(path: Path, *, strict: bool = False) -> BinaryIO | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        if strict and not _unavailable_path(exc):
            raise
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            return None
        return os.fdopen(descriptor, "rb")
    except OSError as exc:
        os.close(descriptor)
        if strict and not _unavailable_path(exc):
            raise
        return None
    except BaseException:
        os.close(descriptor)
        raise


def _source(meeting_id: str, filename: str | None) -> tuple[Path, BinaryIO] | None:
    if not _MEETING.fullmatch(meeting_id):
        return None
    suffix = Path(filename or "").suffix.lower()
    if suffix in _SUFFIXES:
        path = config.UPLOAD_DIR / f"{meeting_id}{suffix}"
        stream = _open_regular(path, strict=True)
        if stream is not None:
            return path, stream
    try:
        with os.scandir(config.UPLOAD_DIR) as entries:
            for entry in entries:
                if entry.name.startswith(meeting_id + ".") and Path(entry.name).suffix.lower() in _SUFFIXES:
                    path = Path(entry.path)
                    stream = _open_regular(path, strict=True)
                    if stream is not None:
                        return path, stream
    except OSError as exc:
        if not _unavailable_path(exc):
            raise
    return None


def _copy_original(source: BinaryIO, destination: Path) -> None:
    # Called only outside SQLite transactions; memory use stays independent
    # of a multi-gigabyte upload. The already-open FD also survives unlink.
    with destination.open("xb") as output:
        os.chmod(destination, 0o600)
        shutil.copyfileobj(source, output, length=1024 * 1024)
        output.flush()
        os.fsync(output.fileno())


def _prepare(meeting_id: str, filename: str | None) -> PreparedRecording | None:
    key = hashlib.sha256(meeting_id.encode()).hexdigest()
    if _root_exists():
        existing = _open_regular(directory() / (key + ".bin"))
        if existing is not None:
            with existing:
                return PreparedRecording(key, safe_filename(filename), os.fstat(existing.fileno()).st_size)
    try:
        original = _source(meeting_id, filename)
    except OSError:
        log.warning("Original upload is temporarily unreadable; quality capture will be retried")
        return None
    if original is None:
        return None
    path, source = original
    temporary = directory() / f"{key}.{uuid.uuid4().hex}.tmp"
    try:
        with source:
            _ensure_directory()
            before = os.fstat(source.fileno())
            try:
                os.link(path, temporary, follow_symlinks=False)
                linked = temporary.lstat()
                if not stat.S_ISREG(linked.st_mode) or (linked.st_dev, linked.st_ino) != (before.st_dev, before.st_ino):
                    temporary.unlink()
                    raise OSError("Original changed while preparing its archive link")
                temporary.chmod(0o600)
            except OSError:
                temporary.unlink(missing_ok=True)
                _copy_original(source, temporary)
            if temporary.stat().st_size != before.st_size:
                raise OSError("Original size changed while preparing its archive copy")
            os.replace(temporary, directory() / (key + ".bin"))
            disk.invalidate_recordings()
            return PreparedRecording(key, safe_filename(filename or ("recording" + path.suffix.lower())), before.st_size)
    except OSError:
        log.warning("Original upload could not be retained for summary quality")
        return None
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _referenced(connection: sqlite3.Connection, key: str) -> bool:
    return connection.execute("SELECT 1 FROM summary_quality WHERE recording_key=? LIMIT 1", (key,)).fetchone() is not None


def schedule_cleanup(connection: sqlite3.Connection, keys) -> None:
    connection.executemany(
        "INSERT OR IGNORE INTO summary_quality_recording_cleanup(recording_key) VALUES (?)",
        [(key,) for key in keys if isinstance(key, str) and _KEY.fullmatch(key)],
    )


@contextmanager
def prepare_recording(meeting_id: str, *, filename: str | None = None, legacy: bool = False) -> Iterator[PreparedRecording | None]:
    from . import store

    key = hashlib.sha256(meeting_id.encode()).hexdigest()
    with _lock(key):
        if not legacy:
            with store.connect() as connection:
                row = connection.execute("SELECT filename, segments_json FROM meetings WHERE id=?", (meeting_id,)).fetchone()
            if row is None:
                yield None
                return
            import json
            document = json.loads(row["segments_json"]) if row["segments_json"] else {}
            if document.get("source_type") == "text":
                yield None
                return
            filename = row["filename"]
        prepared = _prepare(meeting_id, filename)
        try:
            # Keep the per-key reservation until publication commits or rolls
            # back. Cleanup takes the same lock, always before opening SQLite.
            yield prepared
        finally:
            if prepared is not None:
                try:
                    with store.connect() as connection:
                        connection.execute("BEGIN IMMEDIATE")
                        if not _referenced(connection, prepared.key):
                            schedule_cleanup(connection, [prepared.key])
                except sqlite3.Error:
                    # Startup/periodic reconciliation also discovers files
                    # prepared immediately before a crash or database failure.
                    log.warning("Quality recording cleanup will be retried")


def recording_info(row) -> dict:
    missing = {"available": False, "filename": None, "size_bytes": None}
    if "source_type" in row.keys() and row["source_type"] != "audio":
        return missing
    key, filename, size = row["recording_key"], row["recording_filename"], row["recording_size_bytes"]
    if not isinstance(key, str) or not _KEY.fullmatch(key) or not filename or type(size) is not int or size < 0 or not _root_exists():
        return missing
    try:
        item = (directory() / (key + ".bin")).lstat()
        if not stat.S_ISREG(item.st_mode) or item.st_size != size:
            return missing
    except OSError:
        return missing
    return {"available": True, "filename": safe_filename(filename), "size_bytes": size}


def open_recording(snapshot_id: int) -> OpenedRecording | None:
    from . import store

    if type(snapshot_id) is not int or not 0 < snapshot_id <= 2**63 - 1:
        return None
    def read():
        with store.connect() as connection:
            return connection.execute(
                "SELECT recording_key, recording_filename, recording_size_bytes FROM summary_quality WHERE id=? AND source_type='audio'",
                (snapshot_id,),
            ).fetchone()
    row = read()
    if row is None or not isinstance(row["recording_key"], str) or not _KEY.fullmatch(row["recording_key"]):
        return None
    with _lock(row["recording_key"]):
        row = read()  # Eviction may have happened while waiting for preparation.
        if row is None or not recording_info(row)["available"]:
            return None
        stream = _open_regular(directory() / (row["recording_key"] + ".bin"))
        if stream is None:
            return None
        size = os.fstat(stream.fileno()).st_size
        if size != row["recording_size_bytes"]:
            stream.close()
            return None
        return OpenedRecording(stream, safe_filename(row["recording_filename"]), size)


def _backfill(meeting_id: str, filename: str | None) -> bool:
    from . import store

    with prepare_recording(meeting_id, filename=filename, legacy=True) as prepared:
        if prepared is not None:
            with store.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """UPDATE summary_quality SET recording_key=?, recording_filename=?, recording_size_bytes=?
                       WHERE meeting_id=? AND source_type='audio' AND recording_key IS NULL""",
                    (prepared.key, prepared.filename, prepared.size_bytes, meeting_id),
                )
            return True
    # If a transient copy failure occurred, ordinary upload cleanup must retry
    # later rather than delete the last surviving source of a retained summary.
    original = _source(meeting_id, filename)
    if original is not None:
        original[1].close()
        return False
    return True


def preserve_before_upload_cleanup(meeting_id: str) -> bool:
    from . import store

    with store.connect() as connection:
        row = connection.execute(
            "SELECT recording_filename FROM summary_quality WHERE meeting_id=? AND source_type='audio' AND recording_key IS NULL LIMIT 1",
            (meeting_id,),
        ).fetchone()
    try:
        return row is None or _backfill(meeting_id, row["recording_filename"])
    except OSError:
        # A failed read cannot prove that the original is absent. Keep the
        # ordinary cleanup task pending until a later capture succeeds.
        return False


def _cleanup_key(key: str) -> None:
    from . import store

    lock = _lock(key)
    if not lock.acquire(blocking=False):
        return
    try:
        with store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            referenced = _referenced(connection, key)
        try:
            try:
                root = directory().lstat()
            except FileNotFoundError:
                root = None
            if root is not None:
                if not stat.S_ISDIR(root.st_mode):
                    raise OSError("Quality recordings directory is not a regular directory")
                if not referenced:
                    (directory() / (key + ".bin")).unlink(missing_ok=True)
                for temporary in directory().glob(key + ".*.tmp"):
                    temporary.unlink(missing_ok=True)
                disk.invalidate_recordings()
        except OSError:
            with store.connect() as connection:
                connection.execute(
                    """UPDATE summary_quality_recording_cleanup SET attempts=attempts+1,
                       due_at=? + min(3600, 30 * (1 << min(attempts, 7))) WHERE recording_key=?""", (time.time(), key),
                )
            log.warning("Quality recording removal will be retried")
            return
        with store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # A last-reference prune may have committed while we removed old
            # temporary files. Keep its cleanup request if the bin was retained.
            if not referenced or _referenced(connection, key):
                connection.execute("DELETE FROM summary_quality_recording_cleanup WHERE recording_key=?", (key,))
    finally:
        lock.release()


def cleanup_recordings(*, discover: bool = False) -> None:
    from . import store

    if discover and _root_exists():
        # Discover only canonical app-owned names, including interrupted copies.
        # The number processed per maintenance pass is bounded.
        global _SCAN_DIRECTORY, _SCAN_AFTER
        with _SCAN_LOCK:
            current_directory = str(directory())
            after = _SCAN_AFTER if _SCAN_DIRECTORY == current_directory else ""
            def owned(name):
                return bool(re.fullmatch(r"[a-f0-9]{64}(?:\.bin|\.[a-f0-9]{32}\.tmp)", name))
            try:
                with os.scandir(directory()) as entries:
                    names = heapq.nsmallest(CLEANUP_BATCH, (entry.name for entry in entries if entry.name > after and owned(entry.name)))
            except OSError:
                log.warning("Quality recording discovery will be retried")
                names = []
            else:
                _SCAN_DIRECTORY = current_directory
                _SCAN_AFTER = names[-1] if names else ""
        keys = {name.split(".", 1)[0] for name in names}
        with store.connect() as connection:
            referenced = {row[0] for row in connection.execute("SELECT DISTINCT recording_key FROM summary_quality WHERE recording_key IS NOT NULL")}
            temporary_keys = {name.split(".", 1)[0] for name in names if name.endswith(".tmp")}
            schedule_cleanup(connection, keys - referenced | temporary_keys)
    with store.connect() as connection:
        rows = connection.execute(
            "SELECT recording_key FROM summary_quality_recording_cleanup WHERE due_at<=? ORDER BY due_at, recording_key LIMIT ?",
            (time.time(), CLEANUP_BATCH),
        ).fetchall()
    for row in rows:
        key = row["recording_key"]
        if isinstance(key, str) and _KEY.fullmatch(key):
            _cleanup_key(key)


def recover_recordings(*, limit: int = 30) -> None:
    from . import store

    with store.connect() as connection:
        rows = connection.execute(
            """SELECT q.meeting_id, coalesce(q.recording_filename, m.filename) AS filename
               FROM summary_quality q LEFT JOIN meetings m ON m.id=q.meeting_id
               WHERE q.source_type='audio' AND q.recording_key IS NULL
               GROUP BY q.meeting_id ORDER BY max(q.id) DESC LIMIT ?""", (limit,),
        ).fetchall()
    for row in rows:
        try:
            _backfill(row["meeting_id"], row["filename"])
        except OSError:
            log.warning("Original upload recovery will be retried")
    cleanup_recordings(discover=True)
