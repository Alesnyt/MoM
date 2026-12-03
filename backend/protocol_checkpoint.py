"""Private durable recovery cache. Never export its content as diagnostics."""
from __future__ import annotations

import hashlib
import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from . import config, store
from .background import run_sync

log = logging.getLogger("mom.protocol_checkpoint")
_current: ContextVar[str | None] = ContextVar("protocol_checkpoint_meeting", default=None)
MAX_ENTRIES = 512
MAX_BYTES = 16 * 1024 * 1024
MAX_ENTRY_BYTES = 1024 * 1024
CACHE_VERSION = 1


@contextmanager
def meeting_scope(meeting_id: str):
    token = _current.set(meeting_id)
    try:
        yield
    finally:
        _current.reset(token)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


class Checkpoint:
    def __init__(self, meeting_id: str | None, generation: str = ""):
        self.meeting_id = meeting_id
        self.generation = generation

    def _prepare(self) -> None:
        with store.connect() as conn:
            conn.execute("DELETE FROM protocol_checkpoints WHERE meeting_id=? AND generation<>?",
                         (self.meeting_id, self.generation))

    def _load(self, key: str) -> dict | None:
        with store.connect() as conn:
            row = conn.execute(
                "SELECT payload FROM protocol_checkpoints WHERE meeting_id=? AND generation=? AND request_key=?",
                (self.meeting_id, self.generation, key),
            ).fetchone()
        if not row:
            return None
        value = json.loads(row["payload"])
        if isinstance(value, dict) and value.get("state") in {"result", "output_split", "context_split"}:
            return value
        return None

    def _save(self, key: str, value: dict) -> None:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        size = len(payload.encode("utf-8"))
        if size > MAX_ENTRY_BYTES:
            return
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # A deleted or already published meeting cannot acquire new recovery data.
            row = conn.execute("SELECT status FROM meetings WHERE id=?", (self.meeting_id,)).fetchone()
            if not row or row["status"] != "analyzing":
                return
            count, used = conn.execute(
                """SELECT count(*), coalesce(sum(length(CAST(payload AS BLOB))), 0)
                   FROM protocol_checkpoints WHERE meeting_id=? AND
                   NOT (generation=? AND request_key=?)""",
                (self.meeting_id, self.generation, key),
            ).fetchone()
            if count >= MAX_ENTRIES or used + size > MAX_BYTES:
                return
            conn.execute(
                """INSERT INTO protocol_checkpoints(meeting_id,generation,request_key,payload)
                   VALUES(?,?,?,?) ON CONFLICT(meeting_id,generation,request_key)
                   DO UPDATE SET payload=excluded.payload""",
                (self.meeting_id, self.generation, key, payload),
            )

    async def get(self, phase: str, prompt: str) -> dict | None:
        if not self.meeting_id:
            return None
        try:
            return await run_sync(self._load, _digest([phase, prompt]))
        except Exception:
            log.warning("Не удалось прочитать промежуточный протокол")
            return None

    async def put(self, phase: str, prompt: str, value: dict) -> None:
        if not self.meeting_id:
            return
        try:
            await run_sync(self._save, _digest([phase, prompt]), value)
        except Exception:
            # Recovery cache is advisory; a successful model reply can still
            # be published if writing a checkpoint is temporarily unavailable.
            log.warning("Не удалось сохранить промежуточный протокол")


async def open_checkpoint(transcript: str, title: str | None, system_prompt: str,
                          roster: str, budget: int, output_tokens: int) -> Checkpoint:
    meeting_id = _current.get()
    if not meeting_id:
        return Checkpoint(None)
    try:
        generation = _digest([
            CACHE_VERSION, transcript, title, system_prompt, roster, budget, output_tokens,
            config.get_protocol_limits().context_tokens, config.get_chat_model(), config.get_base_url(),
            config.detect_provider(),
        ])
        cache = Checkpoint(meeting_id, generation)
        await run_sync(cache._prepare)
        return cache
    except Exception:
        log.warning("Не удалось открыть промежуточные протоколы")
        return Checkpoint(None)
