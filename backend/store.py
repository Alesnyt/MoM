from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
from typing import Any, Iterator

import stat
import time

from .config import DB_PATH, ensure_dirs, get_max_jobs, restrict_path
from .performance import record_timing
from .protocol_text import deduplicate

STATUSES = (
    "queued",
    "extracting",
    "transcribing",
    "analyzing",
    "review",
    "done",
    "error",
)


class MeetingOwnerMissing(ValueError):
    """The profile disappeared while a recording or transcript was uploaded."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    ensure_dirs()
    # WAL persists in the database; connection-specific pragmas stay in connect().
    with closing(sqlite3.connect(DB_PATH, timeout=30)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    restrict_path(DB_PATH, stat.S_IRUSR | stat.S_IWUSR)
    with connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meetings (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                filename TEXT NOT NULL,
                status TEXT NOT NULL,
                status_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                duration_seconds REAL,
                language TEXT,
                transcript TEXT,
                result_json TEXT,
                error TEXT,
                progress INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(meetings)").fetchall()}
        if "progress" not in columns:
            conn.execute("ALTER TABLE meetings ADD COLUMN progress INTEGER NOT NULL DEFAULT 0")
        if "processing_attempt" not in columns:
            conn.execute("ALTER TABLE meetings ADD COLUMN processing_attempt INTEGER NOT NULL DEFAULT 0")
        if "user_id" not in columns:
            conn.execute("ALTER TABLE meetings ADD COLUMN user_id TEXT")
        if "queued_at" not in columns:
            conn.execute("ALTER TABLE meetings ADD COLUMN queued_at TEXT")
            conn.execute("UPDATE meetings SET queued_at = created_at WHERE queued_at IS NULL")
        if "calendar_json" not in columns:
            conn.execute("ALTER TABLE meetings ADD COLUMN calendar_json TEXT")
        if "segments_json" not in columns:
            conn.execute("ALTER TABLE meetings ADD COLUMN segments_json TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_meetings_queue ON meetings(status, queued_at)")
        # Private, bounded, per-meeting recovery data. No change to existing
        # meeting rows or API payloads; older releases can ignore this table.
        conn.execute("""CREATE TABLE IF NOT EXISTS protocol_checkpoints (
            meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
            generation TEXT NOT NULL,
            request_key TEXT NOT NULL,
            payload TEXT NOT NULL,
            PRIMARY KEY(meeting_id, generation, request_key)
        )""")
        # A rebuild works on the meeting row, but may not destroy the last
        # published version. Keep its exact stored bytes until publication or
        # rollback; this also survives worker and server restarts.
        conn.execute("""CREATE TABLE IF NOT EXISTS meeting_reprocessing_snapshot (
            meeting_id TEXT PRIMARY KEY REFERENCES meetings(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            duration_seconds REAL,
            language TEXT,
            transcript TEXT,
            segments_json TEXT,
            result_json TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS processing_requests (
            meeting_id TEXT PRIMARY KEY REFERENCES meetings(id) ON DELETE CASCADE,
            action TEXT NOT NULL CHECK(action IN ('stop', 'restart')),
            attempt INTEGER NOT NULL
        )""")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                archive_limit INTEGER NOT NULL DEFAULT 5,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_meetings_user ON meetings(user_id, created_at)")
        # Keep cleanup independent of the meeting row: deleting that row must
        # never lose the only record of files that still need to be removed.
        conn.execute("""CREATE TABLE IF NOT EXISTS recording_cleanup (
            meeting_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            due_at REAL NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT ''
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_recording_cleanup_due ON recording_cleanup(due_at)")
        conn.execute("""CREATE TABLE IF NOT EXISTS protocol_mail (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
            recipient TEXT NOT NULL,
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            due_at REAL NOT NULL DEFAULT 0,
            UNIQUE(meeting_id, recipient)
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_protocol_mail_due ON protocol_mail(state, due_at)")
        conn.execute("""CREATE TABLE IF NOT EXISTS protocol_mail_format (
            meeting_id TEXT PRIMARY KEY REFERENCES meetings(id) ON DELETE CASCADE,
            html TEXT NOT NULL,
            filename TEXT NOT NULL,
            docx BLOB NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS protocol_send_requests (
            meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
            request_id TEXT NOT NULL,
            revision TEXT NOT NULL,
            recipients_hash TEXT NOT NULL,
            PRIMARY KEY(meeting_id, request_id)
        )""")
        user_columns = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "auth_mode" not in user_columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN auth_mode TEXT NOT NULL DEFAULT 'local'"
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                username TEXT,
                user_id TEXT,
                email TEXT,
                expires REAL NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rate_hits (
                key TEXT NOT NULL,
                at REAL NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rate_hits ON rate_hits(key, at)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_events_id ON audit_events(id)")
        conn.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        conn.execute("""CREATE TABLE IF NOT EXISTS llm_settings (
            version INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            actor TEXT NOT NULL,
            payload TEXT NOT NULL
        )""")

        from .summary_quality import init_schema as init_summary_quality
        init_summary_quality(conn)
        from .glossary import init_schema
        init_schema(conn)
        from .term_discovery import init_schema as init_discovery, regroup_existing
        init_discovery(conn)

    regroup_existing()
    # Linking/copying legacy originals must never hold the schema writer lock.
    from .summary_quality import recover_recordings
    recover_recordings()

def get_app_setting(key: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT payload FROM app_settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row["payload"]) if row else None


def set_app_setting(key: str, payload: dict) -> None:
    with connect() as conn:
        conn.execute("INSERT INTO app_settings (key, payload) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET payload=excluded.payload",
                     (key, json.dumps(payload, ensure_ascii=False)))


def get_llm_settings() -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT version, payload FROM llm_settings ORDER BY version DESC LIMIT 1").fetchone()
    return {**json.loads(row["payload"]), "version": row["version"]} if row else None


def save_llm_settings(payload: dict, actor: str) -> int:
    with connect() as conn:
        cursor = conn.execute(
            "INSERT INTO llm_settings (created_at, actor, payload) VALUES (?, ?, ?)",
            (utc_now(), actor, json.dumps(payload, ensure_ascii=False)),
        )
        return int(cursor.lastrowid)


def create_meeting(meeting_id: str, title: str, filename: str, user_id: str, *, calendar_context: dict | None = None) -> dict[str, Any]:
    now = utc_now()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_meeting_owner(conn, user_id)
        conn.execute(
            """
            INSERT INTO meetings (
                id, title, filename, status, status_message, created_at, queued_at, user_id, calendar_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                meeting_id,
                title,
                filename,
                "queued",
                "Файл принят, обработка в очереди",
                now,
                now,
                user_id,
                json.dumps(calendar_context, ensure_ascii=False) if calendar_context else None,
            ),
        )
    refresh_queue_messages()
    meeting = get_meeting(meeting_id)
    if not meeting:
        # Profile deletion may win immediately after INSERT commits; its
        # cleanup entry is already durable, and the HTTP layer returns 401.
        raise MeetingOwnerMissing("Профиль удалён во время загрузки")
    return meeting


def create_text_meeting(meeting_id: str, title: str, filename: str, user_id: str, document: dict, *, calendar_context: dict | None = None) -> dict:
    """Publish review + transcript atomically; never expose an ASR queue job."""
    from .speakers import render_transcript

    now = utc_now()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_meeting_owner(conn, user_id)
        conn.execute(
            """INSERT INTO meetings
               (id, title, filename, user_id, status, status_message, created_at,
                queued_at, progress, transcript, segments_json, calendar_json)
               VALUES (?, ?, ?, ?, 'review', 'Транскрипт импортирован. Проверьте спикеров', ?, ?, 85, ?, ?, ?)""",
            (meeting_id, title, filename, user_id, now, now,
             render_transcript(document), json.dumps(document, ensure_ascii=False),
             json.dumps(calendar_context, ensure_ascii=False) if calendar_context else None),
        )
    meeting = get_meeting(meeting_id)
    if not meeting:
        raise MeetingOwnerMissing("Профиль удалён во время загрузки")
    return meeting


def _check_meeting_owner(conn: sqlite3.Connection, user_id: str) -> None:
    # Use the same write transaction as INSERT and delete_user. An earlier
    # successful HTTP authentication does not guarantee the owner still exists.
    if not conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone():
        raise MeetingOwnerMissing("Профиль удалён во время загрузки")


def update_meeting(meeting_id: str, *, connection: sqlite3.Connection | None = None, **fields: Any) -> None:
    if not fields:
        return
    allowed = {
        "title",
        "status",
        "status_message",
        "duration_seconds",
        "language",
        "transcript",
        "result_json",
        "error",
        "progress",
        "queued_at",
        "segments_json",
    }
    sets = []
    values: list[Any] = []
    for key, value in fields.items():
        if key == "result":
            key = "result_json"
            value = json.dumps(value, ensure_ascii=False) if value is not None else None
        if key == "transcript_segments":
            key = "segments_json"
            value = json.dumps(value, ensure_ascii=False) if value is not None else None
        if key not in allowed:
            raise ValueError(f"Unknown field: {key}")
        sets.append(f"{key} = ?")
        values.append(value)
    values.append(meeting_id)
    with (connect() if connection is None else nullcontext(connection)) as conn:
        conn.execute(f"UPDATE meetings SET {', '.join(sets)} WHERE id = ?", values)


def is_manual_protocol(result: object) -> bool:
    return isinstance(result, dict) and result.get("edited_manually") is True


def snapshot_for_reprocessing(meeting_id: str, *, connection: sqlite3.Connection) -> None:
    """Protect the last publication in the transaction that starts a rebuild."""
    # A restart of an already running rebuild must keep the original
    # publication, not replace it with partially processed working data.
    connection.execute(
        """INSERT OR IGNORE INTO meeting_reprocessing_snapshot
           (meeting_id, title, duration_seconds, language, transcript, segments_json, result_json)
           SELECT id, title, duration_seconds, language, transcript, segments_json, result_json
           FROM meetings WHERE id=? AND result_json IS NOT NULL""",
        (meeting_id,),
    )


def queue_reprocessing(meeting: dict, *, connection: sqlite3.Connection | None = None,
                       resume_transcript: bool = False) -> None:
    with (connect() if connection is None else nullcontext(connection)) as conn:
        if connection is None:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM meetings WHERE id=?", (meeting["id"],)).fetchone()
        if row is None:
            return
        snapshot_for_reprocessing(meeting["id"], connection=conn)
        meeting = _serialize(row)
        manual = is_manual_protocol(meeting.get("result"))
        keep = (manual or meeting.get("source_type") == "text" or resume_transcript) and bool((meeting.get("transcript") or "").strip())
        fields = {} if keep else {"transcript": None, "transcript_segments": None, "language": None}
        if not manual:
            fields["result"] = None
        # Explicit rebuild starts fresh. An error retry with the same saved
        # transcript may reuse validated intermediate protocol results.
        if not resume_transcript or not keep:
            conn.execute("DELETE FROM protocol_checkpoints WHERE meeting_id=?", (meeting["id"],))
        update_meeting(
            meeting["id"], connection=conn, **fields, status="queued", error=None,
            status_message="Продолжаю с готовой расшифровки" if keep else "Повторная обработка в очереди",
            progress=88 if keep else 0, queued_at=utc_now(),
        )
        conn.execute("DELETE FROM processing_requests WHERE meeting_id=?", (meeting["id"],))


def finish_processing_error(meeting_id: str, *, status_message: str, error: str,
                            progress: int | None = None, connection: sqlite3.Connection | None = None) -> None:
    """Restore the last published version after a failed or stopped rebuild."""
    with (connect() if connection is None else nullcontext(connection)) as conn:
        if connection is None:
            conn.execute("BEGIN IMMEDIATE")
        snapshot = conn.execute(
            "SELECT * FROM meeting_reprocessing_snapshot WHERE meeting_id=?", (meeting_id,),
        ).fetchone()
        if snapshot is not None:
            conn.execute(
                """UPDATE meetings SET title=?, duration_seconds=?, language=?, transcript=?,
                   segments_json=?, result_json=?, status='done', progress=100,
                   status_message=?, error=? WHERE id=?""",
                (snapshot["title"], snapshot["duration_seconds"], snapshot["language"],
                 snapshot["transcript"], snapshot["segments_json"], snapshot["result_json"],
                 status_message, error, meeting_id),
            )
            conn.execute("DELETE FROM meeting_reprocessing_snapshot WHERE meeting_id=?", (meeting_id,))
            conn.execute("DELETE FROM protocol_checkpoints WHERE meeting_id=?", (meeting_id,))
            return
        row = conn.execute("SELECT result_json FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
        previous = json.loads(row["result_json"]) if row and row["result_json"] else None
        saved = is_manual_protocol(previous)
        fields = {} if progress is None else {"progress": progress}
        if saved:
            fields["progress"] = 100
        update_meeting(meeting_id, connection=conn, **fields, status="done" if saved else "error",
                       status_message=status_message, error=error)


def get_recording_info(meeting_id: str) -> dict | None:
    # The media player does not need the transcript or generated protocol.
    with connect() as conn:
        row = conn.execute(
            "SELECT id, user_id, filename, status FROM meetings WHERE id = ?", (meeting_id,),
        ).fetchone()
    return dict(row) if row else None


def get_meeting(meeting_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(f"SELECT meetings.*, {_MAIL_PENDING} FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
    if not row:
        return None
    return attach_queue_info([_serialize(row, body=True)])[0]


@contextmanager
def edit_meeting(meeting_id: str) -> Iterator[tuple[sqlite3.Connection, dict | None]]:
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
        yield conn, _serialize(row) if row else None


def queue_review_protocol(meeting_id: str, *, connection: sqlite3.Connection | None = None) -> bool:
    """Claim the reviewed transcript for protocol generation."""
    with (connect() if connection is None else nullcontext(connection)) as conn:
        cursor = conn.execute(
            """UPDATE meetings SET status='queued', status_message='Собираю протокол',
               error=NULL, result_json=NULL, progress=88, queued_at=?
               WHERE id=? AND status='review'""",
            (utc_now(), meeting_id),
        )
        if cursor.rowcount == 1:
            conn.execute("DELETE FROM protocol_checkpoints WHERE meeting_id=?", (meeting_id,))
            return True
        return False


_MAIL_PENDING = """CASE WHEN meetings.status = 'done' THEN EXISTS(SELECT 1 FROM protocol_mail
    WHERE meeting_id = meetings.id AND state IN ('pending', 'sending')) ELSE 0 END AS mail_pending"""


_LIST_COLUMNS = f"""
    id, title, filename, status, status_message, created_at,
    duration_seconds, language, error, progress, queued_at, user_id,
    NULL AS transcript, NULL AS result_json, {_MAIL_PENDING}
"""


def list_meetings(user_id: str | None = None, *, body: bool = False) -> list[dict[str, Any]]:
    with connect() as conn:
        if body:
            if user_id:
                rows = conn.execute(
                    "SELECT * FROM meetings WHERE user_id = ? ORDER BY created_at DESC, rowid DESC",
                    (user_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM meetings ORDER BY created_at DESC"
                ).fetchall()
        elif user_id:
            rows = conn.execute(
                f"SELECT {_LIST_COLUMNS} FROM meetings WHERE user_id = ? ORDER BY created_at DESC, rowid DESC",
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {_LIST_COLUMNS} FROM meetings ORDER BY created_at DESC"
            ).fetchall()
    return attach_queue_info([_serialize(row, body=body) for row in rows])


ACTIVE_STATUSES = {"queued", "extracting", "transcribing", "analyzing"}


def prune_user_meetings(user_id: str, *, connection: sqlite3.Connection | None = None,
                        protect_id: str | None = None) -> list[dict[str, str]]:
    with (connect() if connection is None else nullcontext(connection)) as conn:
        if connection is None:
            conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT archive_limit FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            return []
        expired = conn.execute(
            """SELECT id, title FROM (
                   SELECT id, title, status, processing_attempt FROM meetings
                   WHERE user_id = ? AND status IN ('done', 'error')
                   ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END,
                            created_at DESC, rowid DESC LIMIT -1 OFFSET ?
               ) AS expired WHERE (status = 'error' OR NOT EXISTS (
                   SELECT 1 FROM protocol_mail WHERE meeting_id = expired.id AND state IN ('pending', 'sending')
               )) AND NOT EXISTS (
                   SELECT 1 FROM processing_requests
                   WHERE meeting_id=expired.id AND attempt=expired.processing_attempt
               )""",
            (user_id, protect_id, max(1, int(user["archive_limit"]))),
        ).fetchall()
        _enqueue_recording_cleanup(conn, [row["id"] for row in expired])
        conn.executemany("DELETE FROM meetings WHERE id = ?", [(row["id"],) for row in expired])
        return [dict(row) for row in expired]


def queue_wait_message(ahead: int) -> str:
    if ahead <= 0:
        return "Следующая в очереди"
    return f"В очереди, впереди {ahead} {_meetings_word(ahead)}"


def _meetings_word(count: int) -> str:
    n = abs(count) % 100
    if 11 <= n <= 14:
        return "встреч"
    last = n % 10
    if last == 1:
        return "встреча"
    if 2 <= last <= 4:
        return "встречи"
    return "встреч"


def queue_stats() -> dict[str, int]:
    with connect() as conn:
        active = conn.execute(
            """
            SELECT COUNT(*) AS n FROM meetings
            WHERE status IN ('extracting', 'transcribing', 'analyzing')
            """
        ).fetchone()["n"]
        waiting = conn.execute(
            "SELECT COUNT(*) AS n FROM meetings WHERE status = 'queued'"
        ).fetchone()["n"]
    return {"active": int(active), "waiting": int(waiting), "limit": get_max_jobs()}


def queue_monitoring() -> dict[str, Any]:
    with connect() as conn:
        conn.execute("BEGIN")
        counts = dict(conn.execute(
            "SELECT status, COUNT(*) FROM meetings WHERE status IN ('queued', 'review') GROUP BY status"
        ).fetchall())
        oldest = conn.execute(
            "SELECT MIN(COALESCE(queued_at, created_at)) FROM meetings WHERE status = 'queued'",
        ).fetchone()[0]
        jobs = conn.execute(
            """SELECT id, status, progress FROM meetings
               WHERE status IN ('extracting', 'transcribing', 'analyzing')
               ORDER BY queued_at, id"""
        ).fetchall()
    return {
        "active": len(jobs),
        "waiting": counts.get("queued", 0),
        "review": counts.get("review", 0),
        "limit": get_max_jobs(),
        "oldest_wait_seconds": _seconds_since(oldest) if oldest else None,
        "jobs": [dict(job) for job in jobs],
    }


def _seconds_since(stamp: str) -> float:
    try:
        value = datetime.fromisoformat(stamp)
        return max(0, time.time() - value.replace(tzinfo=value.tzinfo or timezone.utc).timestamp())
    except ValueError:
        return 0


def attach_queue_info(meetings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not any(item.get("status") == "queued" for item in meetings):
        for item in meetings:
            item["queue_ahead"] = 0
        return meetings
    with connect() as conn:
        active = conn.execute(
            """
            SELECT COUNT(*) AS n FROM meetings
            WHERE status IN ('extracting', 'transcribing', 'analyzing')
            """
        ).fetchone()["n"]
        queued = conn.execute(
            """
            SELECT id FROM meetings
            WHERE status = 'queued'
            ORDER BY COALESCE(queued_at, created_at) ASC, id ASC
            """
        ).fetchall()
    order = {row["id"]: index for index, row in enumerate(queued)}
    active_n = int(active)
    for item in meetings:
        if item.get("status") == "queued" and item["id"] in order:
            item["queue_ahead"] = active_n + order[item["id"]]
            item["status_message"] = queue_wait_message(item["queue_ahead"])
        else:
            item["queue_ahead"] = 0
    return meetings


def refresh_queue_messages() -> None:
    with connect() as conn:
        active = conn.execute(
            """
            SELECT COUNT(*) AS n FROM meetings
            WHERE status IN ('extracting', 'transcribing', 'analyzing')
            """
        ).fetchone()["n"]
        rows = conn.execute(
            """
            SELECT id, status_message FROM meetings
            WHERE status = 'queued'
            ORDER BY COALESCE(queued_at, created_at) ASC, id ASC
            """
        ).fetchall()
        for index, row in enumerate(rows):
            message = queue_wait_message(int(active) + index)
            if row["status_message"] != message:
                conn.execute(
                    "UPDATE meetings SET status_message = ? WHERE id = ? AND status = 'queued'",
                    (message, row["id"]),
                )


def claim_next_meeting(max_jobs: int, *, exclude_ids: tuple[str, ...] = ()) -> str | None:
    # Jobs finishing cleanup can already be queued again by the user, but still
    # own their files and cancellation state until their worker task exits.
    excluded = set(exclude_ids)
    limit = max(1, int(max_jobs))
    ensure_dirs()
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    chosen: str | None = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        running = conn.execute(
            """
            SELECT id, user_id FROM meetings
            WHERE status IN ('extracting', 'transcribing', 'analyzing')
            """
        ).fetchall()
        if len(running) >= limit:
            conn.execute("COMMIT")
            return None
        busy_users = {row["user_id"] for row in running if row["user_id"]}
        queued = conn.execute(
            """
            SELECT id, user_id, COALESCE(queued_at, created_at) AS entered FROM meetings
            WHERE status = 'queued'
            ORDER BY COALESCE(queued_at, created_at) ASC, id ASC
            """
        ).fetchall()
        queued = [row for row in queued if row["id"] not in excluded]
        for row in queued:
            if row["user_id"] and row["user_id"] in busy_users:
                continue
            selected = row
            chosen = selected["id"]
            break
        if not chosen and queued:
            selected = queued[0]
            chosen = selected["id"]
        if not chosen:
            conn.execute("COMMIT")
            return None
        cursor = conn.execute(
            """
            UPDATE meetings
            SET status = 'extracting',
                processing_attempt = processing_attempt + 1,
                status_message = 'Начинаю обработку',
                progress = 1,
                error = NULL
            WHERE id = ? AND status = 'queued'
            """,
            (chosen,),
        )
        if cursor.rowcount != 1:
            conn.execute("COMMIT")
            return None
        conn.execute("DELETE FROM processing_requests WHERE meeting_id=?", (chosen,))
        conn.execute("COMMIT")
        record_timing("queue_wait", _seconds_since(selected["entered"]))
        return chosen
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
        restrict_path(DB_PATH, stat.S_IRUSR | stat.S_IWUSR)


def request_processing_action(connection: sqlite3.Connection, meeting_id: str, action: str) -> None:
    """Persist the latest command for the currently claimed processing attempt."""
    if action not in {"stop", "restart"}:
        raise ValueError("Unknown processing action")
    connection.execute(
        """INSERT INTO processing_requests (meeting_id, action, attempt)
           SELECT id, ?, processing_attempt FROM meetings WHERE id=?
           ON CONFLICT(meeting_id) DO UPDATE SET action=excluded.action, attempt=excluded.attempt""",
        (action, meeting_id),
    )


def processing_request(connection: sqlite3.Connection, meeting_id: str) -> str | None:
    row = connection.execute(
        """SELECT action FROM processing_requests JOIN meetings
           ON meetings.id=meeting_id AND meetings.processing_attempt=attempt
           WHERE meeting_id=?""", (meeting_id,),
    ).fetchone()
    return row["action"] if row else None


def apply_processing_request(connection: sqlite3.Connection, meeting: dict, action: str) -> None:
    """Acknowledge a command and its row transition in one writer transaction."""
    meeting_id = meeting["id"]
    if action == "restart":
        queue_reprocessing(meeting, connection=connection)
    elif action == "stop":
        if meeting["status"] == "done":
            # An error path can already have restored the last good snapshot
            # before this acknowledgement. Never downgrade that publication.
            update_meeting(meeting_id, connection=connection, status_message="Остановлено",
                           error="Обработка остановлена", progress=100)
        else:
            finish_processing_error(meeting_id, connection=connection, status_message="Остановлено",
                                    error="Обработка остановлена", progress=0)
    else:
        raise ValueError("Unknown processing action")
    connection.execute("DELETE FROM processing_requests WHERE meeting_id=?", (meeting_id,))


def requeue_interrupted_meetings() -> int:
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        commands = conn.execute(
            """SELECT meetings.*, processing_requests.action AS processing_action
               FROM meetings JOIN processing_requests ON meetings.id=meeting_id
               AND meetings.processing_attempt=attempt""",
        ).fetchall()
        restarted = 0
        for row in commands:
            action = row["processing_action"]
            apply_processing_request(conn, _serialize(row), action)
            restarted += action == "restart"
        # Commands from an earlier attempt cannot apply to a newer generation.
        conn.execute("DELETE FROM processing_requests")
        cursor = conn.execute(
            """
            UPDATE meetings
            SET status = 'queued',
                status_message = 'В очереди после перезапуска сервера',
                progress = 0,
                error = NULL
            WHERE status IN ('extracting', 'transcribing', 'analyzing')
            """
        )
        count = cursor.rowcount + restarted
    refresh_queue_messages()
    return count


def rate_allow(key: str, window: float, limit: int) -> bool:
    now = time.time()
    cutoff = now - float(window)
    cap = max(1, int(limit))
    with connect() as conn:
        conn.execute("DELETE FROM rate_hits WHERE at < ?", (cutoff,))
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM rate_hits WHERE key = ? AND at >= ?",
            (key, cutoff),
        ).fetchone()["n"]
        if int(n) >= cap:
            return False
        conn.execute("INSERT INTO rate_hits (key, at) VALUES (?, ?)", (key, now))
    return True


def delete_user(user_id: str) -> list[str] | None:
    with connect() as conn:
        # Serialize the active-job check with worker claims and meeting edits.
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            return None
        rows = conn.execute(
            "SELECT id, status FROM meetings WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        if any(row["status"] in {"extracting", "transcribing", "analyzing"} for row in rows):
            raise ValueError("active")
        ids = [row["id"] for row in rows]
        _enqueue_recording_cleanup(conn, ids)
        conn.execute("DELETE FROM meetings WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return ids


def delete_meeting(meeting_id: str, *, connection: sqlite3.Connection | None = None) -> bool:
    with (connect() if connection is None else nullcontext(connection)) as conn:
        if connection is None:
            conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM meetings WHERE id = ?", (meeting_id,)).fetchone():
            return False
        _enqueue_recording_cleanup(conn, [meeting_id])
        cursor = conn.execute("DELETE FROM meetings WHERE id = ?", (meeting_id,))
        return cursor.rowcount > 0


def _enqueue_recording_cleanup(conn: sqlite3.Connection, meeting_ids: list[str]) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO recording_cleanup (meeting_id, created_at) VALUES (?, ?)",
        [(meeting_id, utc_now()) for meeting_id in meeting_ids],
    )


def enqueue_recording_cleanup(meeting_id: str) -> None:
    """Durably discard an upload that was never registered as a meeting."""
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM meetings WHERE id = ?", (meeting_id,)).fetchone():
            raise ValueError("Нельзя очистить файлы существующей встречи")
        _enqueue_recording_cleanup(conn, [meeting_id])


def pending_recording_cleanup(*, limit: int = 100) -> list[str]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT meeting_id FROM recording_cleanup WHERE due_at <= ? "
            "ORDER BY due_at, created_at, meeting_id LIMIT ?",
            (time.time(), limit),
        ).fetchall()
    return [row["meeting_id"] for row in rows]


def recording_cleanup_pending(meeting_id: str) -> bool:
    with connect() as conn:
        return conn.execute(
            "SELECT 1 FROM recording_cleanup WHERE meeting_id = ?", (meeting_id,),
        ).fetchone() is not None


def complete_recording_cleanup(meeting_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM recording_cleanup WHERE meeting_id = ?", (meeting_id,))


def retry_recording_cleanup(meeting_id: str, error: str) -> None:
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT attempts FROM recording_cleanup WHERE meeting_id = ?", (meeting_id,),
        ).fetchone()
        if row is None:
            return
        attempts = int(row["attempts"]) + 1
        delay = min(3600, 30 * 2 ** min(attempts - 1, 7))
        conn.execute(
            "UPDATE recording_cleanup SET attempts = ?, due_at = ?, last_error = ? WHERE meeting_id = ?",
            (attempts, time.time() + delay, error[:1000], meeting_id),
        )


def _serialize(row: sqlite3.Row, *, body: bool = True) -> dict[str, Any]:
    data = dict(row)
    data.pop("processing_attempt", None)
    data.pop("processing_action", None)
    raw = data.pop("result_json", None)
    raw_segments = data.pop("segments_json", None)
    raw_calendar = data.pop("calendar_json", None)
    if body:
        data["calendar_context"] = json.loads(raw_calendar) if raw_calendar else None
    data["progress"] = int(data.get("progress") or 0)
    if "mail_pending" in data:
        data["mail_pending"] = bool(data["mail_pending"])
    data["user_id"] = data.get("user_id")
    if body:
        data["result_revision"] = hashlib.sha256(raw.encode()).hexdigest() if raw else None
        result = json.loads(raw) if raw else None
        if isinstance(result, dict) and not result.get("edited_manually"):
            result = deduplicate(result)
        data["result"] = result
        parsed = json.loads(raw_segments) if raw_segments else {}
        data["speakers"] = parsed.get("speakers") or []
        data["segments"] = parsed.get("segments") or []
        data["diarization_note"] = parsed.get("note")
        data["name_review"] = parsed.get("name_review")
        data["corporate_context"] = parsed.get("corporate_context")
        data["source_type"] = parsed.get("source_type", "audio")
    else:
        data.pop("transcript", None)
        data["transcript"] = None
        data["result"] = None
        data["speakers"] = None
        data["segments"] = None
        data["diarization_note"] = None
    return data


def _serialize_user(row: sqlite3.Row, meeting_count: int | None = None) -> dict[str, Any]:
    data = {
        "id": row["id"],
        "email": row["email"],
        "archive_limit": int(row["archive_limit"]),
        "auth_mode": (row["auth_mode"] if "auth_mode" in row.keys() else None) or "local",
        "created_at": row["created_at"],
    }
    if meeting_count is not None:
        data["meeting_count"] = meeting_count
    return data


def create_user(
    email: str,
    password_hash: str,
    archive_limit: int = 5,
    auth_mode: str = "local",
) -> dict[str, Any]:
    user_id = uuid.uuid4().hex
    created = utc_now()
    limit = max(1, min(100, int(archive_limit)))
    mode = auth_mode if auth_mode in {"local", "ldap"} else "local"
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO users (id, email, password_hash, archive_limit, created_at, auth_mode)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, email, password_hash, limit, created, mode),
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _serialize_user(row, 0)


def search_user_emails(query: str, limit: int = 40) -> list[dict[str, str]]:
    """Bounded suggestions without loading accounts or counting their meetings."""
    needle = query.strip().lower()
    with connect() as conn:
        rows = conn.execute(
            "SELECT email FROM users WHERE instr(lower(email), ?) > 0 OR ? = '' "
            "ORDER BY CASE WHEN lower(email) = ? THEN 0 "
            "WHEN instr(lower(email), ?) = 1 THEN 1 ELSE 2 END, lower(email) LIMIT ?",
            (needle, needle, needle, needle, max(1, min(40, limit))),
        ).fetchall()
    return [dict(row) for row in rows]


def list_users() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY created_at DESC").fetchall()
        counts = {
            item["user_id"]: item["n"]
            for item in conn.execute(
                "SELECT user_id, COUNT(*) AS n FROM meetings WHERE status IN ('done', 'error') GROUP BY user_id"
            )
        }
    return [_serialize_user(row, counts.get(row["id"], 0)) for row in rows]


def get_user(user_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            return None
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM meetings WHERE user_id = ? AND status IN ('done', 'error')", (user_id,)
        ).fetchone()["n"]
    return _serialize_user(row, count)


def get_user_by_email(email: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not row:
        return None
    return get_user(row["id"])


def get_user_auth(email: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not row:
        return None
    return {
        "id": row["id"],
        "email": row["email"],
        "password_hash": row["password_hash"],
        "auth_mode": (row["auth_mode"] if "auth_mode" in row.keys() else None) or "local",
    }


def update_user(user_id: str, **fields: Any) -> dict[str, Any] | None:
    allowed = {"password_hash", "archive_limit", "auth_mode"}
    sets = []
    values: list[Any] = []
    for key, value in fields.items():
        if key not in allowed:
            raise ValueError(f"Unknown field: {key}")
        if key == "archive_limit":
            value = max(1, min(100, int(value)))
        if key == "auth_mode" and value not in {"local", "ldap"}:
            raise ValueError("Unknown auth mode")
        sets.append(f"{key} = ?")
        values.append(value)
    if not sets:
        return get_user(user_id)
    values.append(user_id)
    with connect() as conn:
        conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = ?", values)
    return get_user(user_id)


def session_id(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def put_session(
    token: str,
    kind: str,
    *,
    expires: float,
    username: str | None = None,
    user_id: str | None = None,
    email: str | None = None,
) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO sessions (token, kind, username, user_id, email, expires)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (session_id(token), kind, username, user_id, email, expires),
        )


def get_session_row(token: str) -> dict[str, Any] | None:
    now = time.time()
    stored = session_id(token)
    with connect() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE token = ?", (stored,)).fetchone()
    # Never accept the stored hash as a bearer token. Legacy plaintext sessions
    # intentionally require a new login and expire through the normal cleanup.
    if not row or float(row["expires"]) <= now:
        return None
    return dict(row)


def purge_expired_sessions() -> int:
    with connect() as conn:
        return conn.execute("DELETE FROM sessions WHERE expires <= ?", (time.time(),)).rowcount


def drop_session_token(token: str) -> None:
    stored = session_id(token)
    with connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (stored,))


def drop_sessions_for_user(user_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


AUDIT_KEEP = 2000


def _audit_text(value: str, limit: int) -> str:
    return " ".join((value or "").split())[:limit]


def record_audit(actor: str, action: str, target: str = "", detail: str = "") -> None:
    action_text = _audit_text(action, 80)
    if not action_text:
        return
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO audit_events (at, actor, action, target, detail)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                utc_now(),
                _audit_text(actor, 200) or "система",
                action_text,
                _audit_text(target, 200),
                _audit_text(detail, 500),
            ),
        )
        conn.execute(
            """
            DELETE FROM audit_events
            WHERE id NOT IN (
                SELECT id FROM audit_events ORDER BY id DESC LIMIT ?
            )
            """,
            (AUDIT_KEEP,),
        )


def list_audit(limit: int = 200) -> list[dict[str, Any]]:
    size = max(1, min(int(limit), AUDIT_KEEP))
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT id, at, actor, action, target, detail
            FROM audit_events
            ORDER BY id DESC
            LIMIT ?
            """,
            (size,),
        ).fetchall()
    return [dict(row) for row in rows]
