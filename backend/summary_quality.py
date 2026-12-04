"""Immutable generated protocols for the administrator's bounded quality archive.

This archive deliberately outlives the corresponding meeting. It contains the
published generated document and allowlisted generation metadata, never input
recordings, transcripts, service addresses, prompts or credentials.
"""
from __future__ import annotations

import json
import math
import sqlite3

from . import build_info, config

MAX_SNAPSHOTS = 30
PREVIEW_CHARS = 240
_PUBLIC_COLUMNS = (
    "id", "created_at", "title", "source_type", "duration_seconds", "model", "app_version",
    "prompt_version", "context_tokens", "output_tokens",
)


def init_schema(connection: sqlite3.Connection) -> None:
    # No FK to meetings/users: ordinary archive retention and profile deletion
    # must not turn the quality archive into a view of the user's current data.
    connection.execute("""CREATE TABLE IF NOT EXISTS summary_quality (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        meeting_id TEXT NOT NULL,
        title TEXT NOT NULL,
        source_type TEXT NOT NULL CHECK(source_type IN ('audio', 'text')),
        duration_seconds REAL,
        model TEXT NOT NULL,
        app_version TEXT NOT NULL,
        prompt_version INTEGER NOT NULL,
        context_tokens INTEGER NOT NULL,
        output_tokens INTEGER NOT NULL,
        summary_preview TEXT NOT NULL,
        result_json TEXT NOT NULL
    )""")
    _prune(connection)


def _prune(connection: sqlite3.Connection) -> None:
    # Publication holds BEGIN IMMEDIATE. The monotonically increasing ID
    # gives a total commit order even when timestamps tie or clocks change.
    connection.execute(
        "DELETE FROM summary_quality WHERE id NOT IN "
        "(SELECT id FROM summary_quality ORDER BY id DESC LIMIT ?)", (MAX_SNAPSHOTS,),
    )


def _duration(value) -> float | None:
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _preview(summary: str) -> str:
    text = " ".join(summary.split())
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS - 1] + "…"


def capture_metadata(meeting: dict) -> dict:
    """Capture the task's frozen settings before acquiring the SQLite writer lock."""
    from . import prompts

    settings = prompts.snapshot()
    limits = config.get_protocol_limits()
    return {
        "source_type": "text" if meeting.get("source_type") == "text" else "audio",
        "duration_seconds": _duration(meeting.get("duration_seconds")),
        "model": config.get_chat_model(),
        "app_version": build_info.app_version(),
        "prompt_version": settings["version"],
        "context_tokens": limits.context_tokens,
        "output_tokens": limits.output_tokens,
    }


def record_snapshot(connection: sqlite3.Connection, meeting_id: str, metadata: dict) -> None:
    """Record only the actual published row, within its publication transaction."""
    from pydantic import ValidationError
    from .analyze import StoredProtocolResult
    from .store import utc_now

    row = connection.execute(
        "SELECT title, duration_seconds, segments_json, result_json FROM meetings WHERE id=? AND status='done'",
        (meeting_id,),
    ).fetchone()
    if row is None or not row["result_json"]:
        return
    try:
        result = json.loads(row["result_json"])
        if (not isinstance(result, dict) or result.get("edited_manually") is True
                or not isinstance(result.get("summary"), str) or not result["summary"].strip()):
            return
        # The existing typed document model also strips unknown nested fields.
        # Never copy arbitrary keys from model output into this separate store.
        result = StoredProtocolResult.model_validate(result).model_dump()
    except (json.JSONDecodeError, TypeError, ValidationError):
        return
    segments = json.loads(row["segments_json"]) if row["segments_json"] else {}
    source_type = "text" if segments.get("source_type") == "text" else "audio"
    connection.execute(
        """INSERT INTO summary_quality
           (created_at, meeting_id, title, source_type, duration_seconds, model, app_version,
            prompt_version, context_tokens, output_tokens, summary_preview, result_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (utc_now(), meeting_id, row["title"], source_type, _duration(row["duration_seconds"]),
         metadata["model"], metadata["app_version"], metadata["prompt_version"],
         metadata["context_tokens"], metadata["output_tokens"], _preview(result["summary"]),
         json.dumps(result, ensure_ascii=False)),
    )
    _prune(connection)


def _serialize(row: sqlite3.Row, *, detail: bool) -> dict:
    item = {key: row[key] for key in _PUBLIC_COLUMNS}
    item["summary_preview"] = row["summary_preview"]
    if detail:
        item["result"] = json.loads(row["result_json"])
    return item


def list_snapshots() -> list[dict]:
    from . import store

    with store.connect() as connection:
        columns = ", ".join((*_PUBLIC_COLUMNS, "summary_preview"))
        rows = connection.execute(f"SELECT {columns} FROM summary_quality ORDER BY id DESC LIMIT ?", (MAX_SNAPSHOTS,)).fetchall()
    return [_serialize(row, detail=False) for row in rows]


def get_snapshot(snapshot_id: int) -> dict | None:
    from . import store

    if type(snapshot_id) is not int or not 0 < snapshot_id <= 2**63 - 1:
        return None
    with store.connect() as connection:
        columns = ", ".join((*_PUBLIC_COLUMNS, "summary_preview", "result_json"))
        row = connection.execute(f"SELECT {columns} FROM summary_quality WHERE id=?", (snapshot_id,)).fetchone()
    return _serialize(row, detail=True) if row else None
