"""Keep provider details in the administrative connection view only."""
from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from backend import config, keys, main, store


PRIVATE_MODEL = "/srv/models/private-project/financial-finetune"
PRIVATE_URL = "https://private-provider.invalid/v1"
PRIVATE_KEY = "sk-private-connection-test-key"
PRIVATE_MESSAGE = f"Provider detail: {PRIVATE_MODEL} at {PRIVATE_URL}"


@pytest.fixture
def connection(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_API_KEY", PRIVATE_KEY)
    monkeypatch.setattr(config, "OPENAI_BASE_URL", PRIVATE_URL)
    monkeypatch.setattr(config, "OPENAI_MODEL", PRIVATE_MODEL)
    monkeypatch.setattr(config, "WHISPER_MODEL", "private-asr-model")
    monkeypatch.setattr(keys, "_status", {})


def set_status(**fields):
    keys._status.update(
        connection=keys._connection_id(config.get_api_key(), config.get_base_url(), config.get_chat_model()),
        message=PRIVATE_MESSAGE,
        **fields,
    )


@pytest.mark.parametrize("configured, fields, message", [
    (False, {}, "Ключ не задан"),
    (True, {}, "Подключение ещё не проверено"),
    (True, {"connected": True}, "Модель подключена"),
    (True, {"denied_models": [PRIVATE_MODEL]}, "Выбранная модель недоступна этому ключу"),
    (True, {"auth_rejected": True}, "Ключ не принят"),
    (True, {"rate_limited": True}, "Провайдер ограничил запросы. Повторите проверку позже."),
    (True, {"checked_at": "2026-12-04T12:00:00+00:00"}, "Нет связи с провайдером"),
])
def test_public_messages_are_safe_for_every_connection_state(connection, monkeypatch, configured, fields, message):
    if not configured:
        monkeypatch.setattr(config, "OPENAI_API_KEY", "")
    else:
        set_status(**fields)
    admin_before = keys.snapshot()

    public = keys.public_snapshot()

    assert public["message"] == message
    assert public["model_unavailable"] is bool(admin_before["denied_models"])
    for field in ("configured", "connected", "auth_rejected", "rate_limited", "checked_at", "provider", "provider_label"):
        assert public[field] == admin_before[field]
    for field in ("chat_model", "asr_model", "base_url", "hint"):
        assert public[field] is None
    assert public["denied_models"] == []
    serialized = json.dumps(public)
    assert all(value not in serialized for value in (PRIVATE_MODEL, PRIVATE_URL, PRIVATE_KEY, "private-asr-model"))
    assert keys.snapshot() == admin_before
    if configured:
        assert admin_before["message"] == PRIVATE_MESSAGE


@pytest.fixture
def api(connection, tmp_path, monkeypatch):
    for name in ("DATA_DIR", "UPLOAD_DIR", "AUDIO_DIR", "WHISPER_DIR"):
        monkeypatch.setattr(config, name, tmp_path / name.lower())
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "mom.db")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "mom.db")
    monkeypatch.setattr(main.app, "dependency_overrides", {})
    monkeypatch.setattr(main.worker, "snapshot", lambda: {"ok": True, "services": []})
    monkeypatch.setattr(main.worker, "notify_work", lambda: None)
    monkeypatch.setattr(main.disk, "has_room", lambda: True)
    monkeypatch.setattr(main, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(main.processing_readiness, "transcription_status", lambda: {"ready": True, "message": ""})
    store.init_db()
    user = store.create_user("connection-owner@example.test", "unused")
    store.put_session("connection-user", "user", user_id=user["id"], email=user["email"], expires=time.time() + 3600)
    store.put_session("connection-admin", "admin", username="admin", expires=time.time() + 3600)
    # Exercise the real HTTP/auth stack without starting background services.
    client = TestClient(main.app)
    try:
        yield client, user
    finally:
        client.close()


def test_anonymous_health_hides_successful_model_probe_details_while_admin_keeps_them(api, monkeypatch):
    client, _ = api
    ping = AsyncMock()
    monkeypatch.setattr(keys, "_ping", ping)
    asyncio.run(keys.verify_key())
    ping.assert_awaited_once()

    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json()["openai"]["connected"] is True
    assert all(value not in response.text for value in (PRIVATE_MODEL, PRIVATE_URL, PRIVATE_KEY, "private-asr-model"))
    client.cookies.set("mom_admin", "connection-admin")
    admin = client.get("/api/settings")
    assert admin.status_code == 200
    assert admin.json()["openai"]["chat_model"] == PRIVATE_MODEL
    assert PRIVATE_MODEL in admin.json()["openai"]["message"]
    assert admin.json()["openai"]["base_url"] == PRIVATE_URL


@pytest.mark.parametrize("action, initial_status", [("protocol", "review"), ("retry", "error"), ("restart", "queued")])
@pytest.mark.parametrize("connected", [False, True])
def test_user_protocol_actions_check_one_public_status_without_exposing_private_models(api, monkeypatch, action, initial_status, connected):
    client, user = api
    meeting = store.create_text_meeting("connection-meeting", "Встреча", "source.txt", user["id"], {
        "source_type": "text", "speakers": [],
        "segments": [{"speaker": "unknown", "text": "Обсудили план.", "start": None, "end": None}],
    })
    store.update_meeting(meeting["id"], status=initial_status)
    set_status(connected=connected, denied_models=[] if connected else [PRIVATE_MODEL])
    public_status = Mock(wraps=keys.public_snapshot)
    monkeypatch.setattr(keys, "public_snapshot", public_status)
    client.cookies.set("mom_user", "connection-user")

    response = client.post(f"/api/meetings/{meeting['id']}/{action}")

    public_status.assert_called_once_with()
    assert response.status_code == (200 if connected else 400)
    assert all(value not in response.text for value in (PRIVATE_MODEL, PRIVATE_URL, PRIVATE_KEY))
    if connected:
        assert response.json()["status"] == "queued"
    else:
        assert response.json()["detail"] == "Выбранная модель недоступна этому ключу"
        assert store.get_meeting(meeting["id"])["status"] == initial_status
    assert keys.snapshot()["message"] == PRIVATE_MESSAGE
