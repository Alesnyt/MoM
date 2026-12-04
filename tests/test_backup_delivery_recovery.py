"""Restored outboxes require a new confirmation, never replay an old delivery."""
from __future__ import annotations

import json
import sqlite3

import pytest

from backend import backup, config, mail, main, store
from backend.api_schemas import ProtocolSendIn
from tests.protocol_schema_fixtures import complete_protocol


@pytest.fixture
def saved(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(config, "UPLOAD_DIR", data / "uploads")
    monkeypatch.setattr(config, "AUDIO_DIR", data / "audio")
    monkeypatch.setattr(config, "WHISPER_DIR", data / "whisper")
    monkeypatch.setattr(config, "DB_PATH", data / "mom.db")
    monkeypatch.setattr(store, "DB_PATH", data / "mom.db")
    monkeypatch.setattr(config, "smtp_configured", lambda: True)
    store.init_db()
    owner = store.create_user("backup@example.test", "unused", 10)
    store.create_meeting("restore-mail", "Meeting", "audio.wav", owner["id"])
    (config.UPLOAD_DIR / "restore-mail.wav").write_bytes(b"original")
    store.update_meeting("restore-mail", status="done", result=complete_protocol({"summary": "Published summary"}))
    row = store.get_meeting("restore-mail")
    actor = {"user_id": owner["id"], "email": owner["email"]}
    request = ProtocolSendIn(revision=row["result_revision"], request_id="1" * 32,
                             recipients=[owner["email"]])
    main.confirm_protocol_mail(row["id"], request, actor)
    return row, actor, request


@pytest.mark.parametrize("state", ["pending", "sending"])
@pytest.mark.parametrize("legacy", [False, True])
def test_restore_holds_outbox_and_preserves_source_snapshot(saved, tmp_path, monkeypatch, state, legacy):
    row, actor, request = saved
    with store.connect() as connection:
        connection.execute("UPDATE protocol_mail SET state=?, due_at=0", (state,))
    source = backup.create_snapshot(tmp_path / "snapshot")
    if legacy:
        manifest = json.loads((source / "manifest.json").read_text())
        manifest.pop("sha256")
        (source / "manifest.json").write_text(json.dumps(manifest))
    original_db = (source / "mom.db").read_bytes()
    original_manifest = (source / "manifest.json").read_bytes()
    restored = backup.restore_snapshot(source, tmp_path / "restored")
    assert backup.verify_snapshot(restored)["ok"]
    assert (source / "mom.db").read_bytes() == original_db
    assert (source / "manifest.json").read_bytes() == original_manifest
    assert json.loads((restored / "manifest.json").read_text())["mail_held_on_restore"] == 1
    monkeypatch.setattr(config, "DB_PATH", restored / "mom.db")
    monkeypatch.setattr(store, "DB_PATH", restored / "mom.db")
    with store.connect() as connection:
        assert tuple(connection.execute("SELECT state, subject, body FROM protocol_mail").fetchone()) == ("unknown", "", "")
        assert connection.execute("SELECT count(*) FROM protocol_mail_format").fetchone()[0] == 0
    assert "проверьте доставку" in store.get_meeting(row["id"])["status_message"]
    sends = []
    monkeypatch.setattr(mail, "send_mail", lambda *args, **kwargs: sends.append(kwargs) or {})
    assert mail.deliver_pending() is False
    # Retrying the old confirmation is still idempotent. A new explicit
    # confirmation can send the current protocol after delivery is checked.
    main.confirm_protocol_mail(row["id"], request, actor)
    assert mail.deliver_pending() is False
    main.confirm_protocol_mail(row["id"], request.model_copy(update={"request_id": "2" * 32}), actor)
    assert mail.deliver_pending() is True
    assert len(sends) == 1


def test_restore_does_not_repeat_message_delivered_after_snapshot(saved, tmp_path, monkeypatch):
    snapshot = backup.create_snapshot(tmp_path / "snapshot")
    sends = []
    monkeypatch.setattr(mail, "send_mail", lambda *args, **kwargs: sends.append(kwargs["message_id"]) or {})
    assert mail.deliver_pending() is True
    restored = backup.restore_snapshot(snapshot, tmp_path / "restored")
    monkeypatch.setattr(config, "DB_PATH", restored / "mom.db")
    monkeypatch.setattr(store, "DB_PATH", restored / "mom.db")
    assert mail.deliver_pending() is False
    assert len(sends) == 1


def test_restore_keeps_terminal_delivery_states_and_legacy_snapshots(saved, tmp_path):
    row, _, _ = saved
    with store.connect() as connection:
        connection.execute("UPDATE protocol_mail SET state='sent', subject='', body=''")
        connection.executemany(
            "INSERT INTO protocol_mail (meeting_id, recipient, subject, body, state) VALUES (?, ?, '', '', ?)",
            [(row["id"], "failed@example.test", "failed"), (row["id"], "unknown@example.test", "unknown")],
        )
    snapshot = backup.create_snapshot(tmp_path / "snapshot")
    # Legacy snapshots without checksums stay supported.
    manifest = json.loads((snapshot / "manifest.json").read_text())
    manifest.pop("sha256")
    (snapshot / "manifest.json").write_text(json.dumps(manifest))
    restored = backup.restore_snapshot(snapshot, tmp_path / "restored")
    assert backup.verify_snapshot(restored)["ok"]
    with sqlite3.connect(restored / "mom.db") as connection:
        assert connection.execute("SELECT state FROM protocol_mail ORDER BY id").fetchall() == [("sent",), ("failed",), ("unknown",)]
    assert "mail_held_on_restore" not in json.loads((restored / "manifest.json").read_text())
